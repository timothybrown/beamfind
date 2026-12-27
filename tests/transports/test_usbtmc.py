import errno
import fcntl
import os
import re
import signal
import struct
from time import monotonic

import pytest
from conftest import FakeClock, ScriptedDevice

from beamfind.instruments.base import Driver
from beamfind.sim.kernel import SimKernelPort
from beamfind.transports import usbtmc
from beamfind.transports.base import (
    AmbiguousIO,
    ContractViolation,
    DeadlineExceeded,
    DeviceGone,
    ReplyContract,
    ReplyKind,
    TransportError,
)
from beamfind.transports.open import Usbtmc
from beamfind.transports.usbtmc import (
    AUTO_ABORT,
    CLEAR,
    CLEAR_IN_HALT,
    CLEAR_OUT_HALT,
    MSG_IN_ATTR,
    READ_STB,
    SET_TIMEOUT,
    ClassRequestRefused,
    FdKernelPort,
    StbMode,
    UsbtmcTransport,
    _ioc,
    format_block,
)

LINE = ReplyContract(ReplyKind.LINE)


def make(script, stb_mode=StbMode.NONE, clock=None):
    """An open transport on a simulated port around a ScriptedDevice, on fake time."""
    clock = clock or FakeClock()
    dev = ScriptedDevice(script, clock=clock.monotonic)
    port = SimKernelPort(dev, clock=clock.monotonic)
    t = UsbtmcTransport(
        lambda: port, stb_mode, clock=clock.monotonic, sleep=clock.sleep
    )
    t.open()
    return t, port, dev, clock


def query(t, clock, command, contract=LINE):
    t.send(command, deadline=clock.monotonic() + 2)
    return t.receive(contract, deadline=clock.monotonic() + 2)


def test_ioctl_numbers():
    assert (
        SET_TIMEOUT,
        MSG_IN_ATTR,
        READ_STB,
        AUTO_ABORT,
        CLEAR,
        CLEAR_OUT_HALT,
        CLEAR_IN_HALT,
    ) == (0x40045B0A, 0x80015B18, 0x80015B12, 0x40015B19, 0x5B02, 0x5B06, 0x5B07)
    # _IOW(91, 10, __u32), _IOR(91, 24, __u8), _IO(91, 2), as linux/usb/tmc.h has them
    assert (_ioc(1, 10, 4), _ioc(2, 24, 1), _ioc(0, 2, 0)) == (
        SET_TIMEOUT,
        MSG_IN_ATTR,
        CLEAR,
    )


def test_one_transfer_is_one_read():
    dev = ScriptedDevice({b"SET?\n": [(b"A" * 9116 + b"\n", True)]})
    port = SimKernelPort(dev)
    t = UsbtmcTransport(lambda: port, StbMode.NONE)
    t.open()
    t.send("SET?", deadline=monotonic() + 2)
    contract = ReplyContract(ReplyKind.LINE, max_bytes=20000)
    assert len(t.receive(contract, deadline=monotonic() + 2)) == 9116
    assert port.read_calls == 1


def test_device_split_reply_reads_until_eom():
    # The scope's 9117-byte SET? came back in two transfers (Instruments, bench run 2).
    t, port, _, clock = make({b"SET?\n": [(b"A" * 4000, False), (b"B" * 5117, True)]})
    reply = query(t, clock, "SET?", ReplyContract(ReplyKind.BINARY, max_bytes=20000))
    assert reply == b"A" * 4000 + b"B" * 5117
    assert len(reply) == 9117
    assert port.read_calls == 2


@pytest.mark.parametrize("most", [None, 16_384])
def test_a_link_asks_for_no_more_at_once_than_its_family_allows(most):
    """However its transport is made. The line feed comes as a transfer of its own."""
    block = format_block(b"A" * 40_000)
    asked = []

    def port():
        device = ScriptedDevice({b"Q?\n": [(block, False), (b"\n", True)]})
        device.on_read_request = asked.append
        return SimKernelPort(device)

    link = Usbtmc(max_request=most)
    found = link._own(UsbtmcTransport(port, StbMode.NONE))
    for transport in (found, link.over(Driver, None, port)):
        asked.clear()
        transport.open()
        transport.send("Q?", deadline=monotonic() + 2)
        contract = ReplyContract(ReplyKind.BLOCK, max_bytes=50_000)
        assert transport.receive(contract, monotonic() + 2) == b"A" * 40_000
        assert asked[0] == (most or 50_001) and max(asked) == asked[0]


@pytest.mark.parametrize("paced", [True, False])
def test_a_link_with_pauses_keeps_them_and_a_stop_meanwhile_holds_a_message_back(paced):
    """However its transport is made. One without them never waits and never looks."""
    clock = FakeClock(start=0)
    times = {"clock": clock.monotonic, "sleep": clock.sleep}
    device = ScriptedDevice({b"Q?\n": [(b"7\n", True, 0.05)]}, clock.monotonic)

    def port():
        return SimKernelPort(device, **times)

    def look():
        looks.append(clock.now)
        raise RuntimeError("a stop")

    link = Usbtmc(after_reply_s=0.1, after_set_s=0.3) if paced else Usbtmc()
    found = link._own(UsbtmcTransport(port, StbMode.NONE, **times))
    for t in (found, link.over(Driver, None, port, **times)):
        sent, looks, began = [], [], clock.now
        t.open()
        for command in ("SET1", "Q?", "Q?", "SET2", "OUT0", "Q?"):
            if command in ("OUT0", "Q?"):  # a question before a stop isn't in a hurry
                t.hurry(asks=command == "Q?")
            t.send(command, clock.now + 9)
            sent.append(clock.now - began)
            if command == "Q?":
                assert t.receive(LINE, clock.now + 9) == b"7"
        # 0.3 s after the opening and each set, 0.1 s after a reply, also before a stop.
        after = (
            [0.3, 0.6, 0.75, 0.9, 1.0, 1.3] if paced else [0, 0, 0.05, 0.1, 0.1, 0.1]
        )
        assert sent == pytest.approx(after, abs=0.021)  # a read looks every 10 ms
        assert hasattr(t, "last_look") is paced  # the worker goes by that
        if paced:
            t.last_look = look
            with pytest.raises(RuntimeError):
                t.send("OUT1", clock.now + 9)
            assert looks == [pytest.approx(began + 1.45, abs=0.03)] and not t.poisoned
            t.send("OUT0", clock.now + 9)  # it was for the one message
            assert device.received[-1] == b"OUT0\n" and b"OUT1\n" not in device.received


def test_mav_polled_until_set():
    t, port, _, clock = make({b"MEAS?\n": [(b"1.5\n", True, 0.2)]}, StbMode.POLL)
    assert query(t, clock, "MEAS?") == b"1.5"
    assert port.stb_calls >= 4
    assert port.read_calls == 1


def test_mav_never_set_means_no_read():
    t, port, dev, clock = make({}, StbMode.POLL)
    polled_at = []
    read_stb = port.read_stb

    def stamped():
        polled_at.append(clock.monotonic())
        return read_stb()

    port.read_stb = stamped
    t.send("MEAS?", deadline=clock.monotonic() + 2)
    deadline = clock.monotonic() + 0.3
    with pytest.raises(AmbiguousIO, match="MAV") as caught:
        t.receive(LINE, deadline=deadline)
    assert (caught.value.phase, caught.value.command) == ("read", "MEAS?")
    assert caught.value.detail == "no reply: MAV never set"
    assert port.read_calls == 0
    assert t.poisoned
    assert not dev.stalled  # no read was issued, so nothing wedged it
    assert len(polled_at) >= 5
    assert all(at < deadline for at in polled_at)


def test_stb_timeout_is_ambiguous(monkeypatch):
    t, port, dev, clock = make({b"Q?\n": [(b"1\n", True)]}, StbMode.POLL)

    def no_answer():
        raise TimeoutError(errno.ETIMEDOUT, "READ_STB timed out")

    monkeypatch.setattr(dev, "stb", no_answer)
    t.send("Q?", deadline=clock.monotonic() + 2)
    with pytest.raises(AmbiguousIO) as caught:
        t.receive(LINE, deadline=clock.monotonic() + 2)
    assert caught.value.phase == "read"
    assert port.read_calls == 0
    assert t.poisoned


def test_timeout_poisons_send_and_receive():
    t, port, dev, clock = make({b"*IDN?\n": [(b"ok\n", True)]})
    t.send("BOGUS?", deadline=clock.monotonic() + 2)
    with pytest.raises(AmbiguousIO) as caught:
        t.receive(LINE, deadline=clock.monotonic() + 2)
    assert (caught.value.phase, caught.value.command) == ("read", "BOGUS?")
    assert t.poisoned
    assert dev.stalled  # the 2230's wedge: an unanswered read
    deadline = clock.monotonic() + 2
    with pytest.raises(TransportError, match="needs recovery"):
        t.send("*IDN?", deadline=deadline)
    with pytest.raises(TransportError, match="needs recovery"):
        t.receive(LINE, deadline=deadline)
    with pytest.raises(TransportError, match="needs recovery"):
        t.read_stb(deadline=deadline)
    assert (port.write_calls, port.read_calls, port.stb_calls) == (1, 1, 0)


def test_poison_refuses_io_with_its_reason_until_cleared():
    """A driver that can't make sense of a reply poisons the transport itself
    (``SequenceContext.poison``): it refuses all I/O, giving that reason, until a
    clear."""
    t, port, _, clock = make({b"*IDN?\n": [(b"ok\n", True)]})
    reason = "TRIG:STATE? read 'FOO', which isn't a known state"
    t.poison(reason)
    assert t.poisoned
    deadline = clock.monotonic() + 2
    with pytest.raises(TransportError, match=re.escape(f"needs recovery: {reason}")):
        t.send("*IDN?", deadline=deadline)
    assert port.write_calls == 0
    t.clear(deadline)
    assert not t.poisoned
    assert query(t, clock, "*IDN?") == b"ok"


def test_sim_late_reply_reads_empty():
    clock = FakeClock()
    dev = ScriptedDevice({b"MEAS?\n": [(b"1.5\n", True, 0.6)]}, clock=clock.monotonic)
    port = SimKernelPort(dev, clock=clock.monotonic)
    port.write(b"MEAS?\n")
    start = clock.monotonic()
    with pytest.raises(TimeoutError):
        port.read(100)  # the reply is still coming
    assert clock.monotonic() == start  # no sleep given: the read doesn't wait
    assert not dev.stalled
    clock.sleep(1.0)
    assert port.read(100) == b""  # the late reply, discarded like one with an old tag
    with pytest.raises(TimeoutError):
        port.read(100)  # it was consumed: nothing is ready or coming now
    assert dev.stalled


def test_sim_late_reply_survives_reopen():
    # The kernel keeps tags per device (usbtmc_device_data), and opening or closing a
    # descriptor never drains bulk-IN: after a reopen the device still answers the
    # request that timed out, and the next read returns nothing for it.
    clock = FakeClock()
    dev = ScriptedDevice(
        {b"MEAS?\n": [(b"1.5\n", True, 0.6)], b"*IDN?\n": [(b"ok\n", True)]},
        clock=clock.monotonic,
    )
    first = SimKernelPort(dev, clock=clock.monotonic)
    first.write(b"MEAS?\n")
    with pytest.raises(TimeoutError):
        first.read(100)
    first.close()
    clock.sleep(1.0)
    second = SimKernelPort(dev, clock=clock.monotonic)
    second.write(b"*IDN?\n")
    assert second.read(100) == b""


def test_late_reply_after_reopen_is_ambiguous_until_cleared():
    clock = FakeClock()
    dev = ScriptedDevice(
        {b"MEAS?\n": [(b"1.5\n", True, 0.6)], b"*IDN?\n": [(b"ok\n", True)]},
        clock=clock.monotonic,
    )
    t = UsbtmcTransport(
        lambda: SimKernelPort(dev, clock=clock.monotonic),
        StbMode.NONE,
        clock=clock.monotonic,
        sleep=clock.sleep,
    )
    t.open()
    with pytest.raises(AmbiguousIO):
        query(t, clock, "MEAS?")  # timed out while the reply was coming
    t.close()
    t.open()  # a clean transport, but not a clean kernel
    clock.sleep(1.0)
    with pytest.raises(AmbiguousIO, match="zero-length"):
        query(t, clock, "*IDN?")
    t.clear(deadline=clock.monotonic() + 2)  # only a clear resets the device
    assert query(t, clock, "*IDN?") == b"ok"


def test_failed_clear_keeps_the_late_reply(monkeypatch):
    clock = FakeClock()
    dev = ScriptedDevice({b"MEAS?\n": [(b"1.5\n", True, 0.6)]}, clock=clock.monotonic)
    port = SimKernelPort(dev, clock=clock.monotonic)
    port.write(b"MEAS?\n")
    with pytest.raises(TimeoutError):
        port.read(100)

    def control_request_times_out():
        raise TimeoutError(errno.ETIMEDOUT, "usb_control_msg returned -110")

    monkeypatch.setattr(dev, "clear", control_request_times_out)
    with pytest.raises(TimeoutError):
        port.clear()
    clock.sleep(1.0)
    assert port.read(100) == b""


def test_a_barred_transport_sends_no_class_request():
    """Barred (a scope's), a transport refuses a clear or a status-byte read before
    it reaches the port, and reads each reply at once rather than polling for MAV,
    whatever stb_mode it was built with."""
    t, port, _, clock = make({b"MEAS?\n": [(b"1.5\n", True)]}, StbMode.POLL)
    t.bar_class_requests("scope: no class requests")
    assert t.stb_mode is StbMode.NONE
    with pytest.raises(ValueError, match="can't be undone"):
        t.bar_class_requests("")
    for request in (t.clear, t.read_stb):
        with pytest.raises(ClassRequestRefused, match="no class requests.*nothing was"):
            request(clock.monotonic() + 2)
    assert query(t, clock, "MEAS?") == b"1.5"
    assert (port.stb_calls, port.clear_calls) == (0, 0)
    assert not t.poisoned
    # Unbarred, as for the supply, the same transport clears and polls as before.
    plain, plain_port, _, clock = make({b"MEAS?\n": [(b"1.5\n", True)]}, StbMode.POLL)
    assert query(plain, clock, "MEAS?") == b"1.5"
    plain.clear(clock.monotonic() + 2)
    assert plain_port.stb_calls >= 1 and plain_port.clear_calls == 1


def test_a_barred_transport_opens_only_a_port_the_guard_knows(monkeypatch, node):
    """Barred, a transport opens only a kernel port whose every path to the device
    this module knows, the real node's or the simulator's. Any other is closed
    unused and refused, and whoever barred it is told."""
    clock = FakeClock()
    closed: list[str] = []

    class OwnPort(SimKernelPort):
        def close(self) -> None:
            closed.append("closed")
            super().close()

    told: list[TransportError] = []
    barred = UsbtmcTransport(
        lambda: OwnPort(ScriptedDevice({}), clock=clock.monotonic),
        StbMode.NONE,
        clock=clock.monotonic,
        sleep=clock.sleep,
    )
    barred.bar_class_requests("scope: no class requests", told.append)
    with pytest.raises(usbtmc.ForeignTransport, match="OwnPort") as refused:
        barred.open()
    assert told == [refused.value]
    assert closed == ["closed"]
    # Its own close is the family's code, so the refusal doesn't claim it sent
    # nothing.
    assert "nothing was sent" not in str(refused.value)
    assert "own close may have done I/O" in str(refused.value)
    with pytest.raises(TransportError, match="not open"):
        barred.send("MEAS?", clock.monotonic() + 2)
    # The real node's port, and the simulator's, open as before.
    monkeypatch.setattr(fcntl, "ioctl", lambda *args, **kwargs: 0)
    for open_port in (
        lambda: FdKernelPort(node),
        lambda: SimKernelPort(ScriptedDevice({}), clock=clock.monotonic),
    ):
        t = UsbtmcTransport(open_port, StbMode.NONE)
        t.bar_class_requests("scope: no class requests")
        t.open()
        t.close()


def test_scripted_device_keeps_unread_replies():
    # Nothing but a clear takes back a reply the device has queued.
    dev = ScriptedDevice({b"A?\n": [(b"a\n", True)], b"B?\n": [(b"b\n", True)]})
    port = SimKernelPort(dev)
    port.write(b"A?\n")
    port.write(b"B?\n")
    assert port.read(100) == b"a\n"
    assert port.read(100) == b"b\n"


def test_sim_read_with_sleep_waits_for_a_coming_reply():
    clock = FakeClock()
    dev = ScriptedDevice({b"MEAS?\n": [(b"1.5\n", True, 0.3)]}, clock=clock.monotonic)
    port = SimKernelPort(dev, clock=clock.monotonic, sleep=clock.sleep)
    port.set_timeout(2000)
    port.write(b"MEAS?\n")
    start = clock.monotonic()
    assert port.read(100) == b"1.5\n"
    assert 0.3 <= clock.monotonic() - start < 0.32


def test_sim_unanswered_read_with_sleep_takes_the_timeout(monkeypatch):
    clock = FakeClock()
    dev = ScriptedDevice({}, clock=clock.monotonic)
    port = SimKernelPort(dev, clock=clock.monotonic, sleep=clock.sleep)
    wedged_at = []
    wedge = dev.on_unanswered_read

    def stamped():
        wedged_at.append(clock.monotonic())
        wedge()

    monkeypatch.setattr(dev, "on_unanswered_read", stamped)
    port.write(b"*OPT?\n")
    start = clock.monotonic()
    with pytest.raises(TimeoutError):
        port.read(100)  # a fresh descriptor has the kernel's default 5000 ms
    assert wedged_at == [pytest.approx(start + 5.0)]
    assert clock.monotonic() == pytest.approx(start + 5.0)
    port.set_timeout(1500)
    with pytest.raises(TimeoutError):
        port.read(100)
    assert clock.monotonic() == pytest.approx(start + 6.5)
    assert port.timeout_ms == 1500


def test_sim_read_with_sleep_times_out_on_a_slow_reply():
    clock = FakeClock()
    dev = ScriptedDevice({b"MEAS?\n": [(b"1.5\n", True, 3.0)]}, clock=clock.monotonic)
    port = SimKernelPort(dev, clock=clock.monotonic, sleep=clock.sleep)
    port.set_timeout(1000)
    port.write(b"MEAS?\n")
    start = clock.monotonic()
    with pytest.raises(TimeoutError):
        port.read(100)
    assert clock.monotonic() == pytest.approx(start + 1.0)
    assert not dev.stalled  # a reply was coming
    port.set_timeout(5000)
    assert port.read(100) == b""  # waits for it, then drops it as late
    assert clock.monotonic() == pytest.approx(start + 3.0, abs=0.011)


def test_blocking_sim_reads_through_the_transport():
    # With a sleep, StbMode.NONE works on a delayed reply, and the 2230's wedge
    # costs the whole timeout, as on the bench.
    clock = FakeClock()
    dev = ScriptedDevice({b"MEAS?\n": [(b"1.5\n", True, 0.6)]}, clock=clock.monotonic)
    t = UsbtmcTransport(
        lambda: SimKernelPort(dev, clock=clock.monotonic, sleep=clock.sleep),
        StbMode.NONE,
        clock=clock.monotonic,
        sleep=clock.sleep,
    )
    t.open()
    assert query(t, clock, "MEAS?") == b"1.5"
    start = clock.monotonic()
    with pytest.raises(AmbiguousIO):
        query(t, clock, "BOGUS?")
    assert clock.monotonic() == pytest.approx(start + 2.0)


def test_sim_device_honours_the_requested_size():
    dev = ScriptedDevice({b"Q?\n": [(b"0123456789", True)]})
    port = SimKernelPort(dev)
    port.write(b"Q?\n")
    assert port.read(4) == b"0123"
    assert port.transfer_attributes() & 1 == 0
    assert port.read(100) == b"456789"
    assert port.transfer_attributes() & 1 == 1


def test_empty_read_is_ambiguous():
    # The kernel returns 0 bytes for an empty transfer and for a late reply alike.
    t, _, _, clock = make({b"Q?\n": [(b"", True)]})
    with pytest.raises(AmbiguousIO, match="zero-length") as caught:
        query(t, clock, "Q?")
    assert caught.value.phase == "read"
    assert t.poisoned


def test_short_write_is_ambiguous_and_not_retried():
    t, port, _, clock = make({b"*IDN?\n": [(b"ok\n", True)]})
    port.short_write_next = 3
    with pytest.raises(AmbiguousIO) as caught:
        t.send("*IDN?", deadline=clock.monotonic() + 2)
    assert (caught.value.phase, caught.value.command) == ("write", "*IDN?")
    assert port.write_calls == 1
    assert port.writes == [b"*ID"]
    assert t.poisoned


def test_write_while_stalled_is_ambiguous_write():
    clock = FakeClock()
    dev = ScriptedDevice({b"*IDN?\n": [(b"ok\n", True)]}, clock=clock.monotonic)
    t = UsbtmcTransport(
        lambda: SimKernelPort(dev, clock=clock.monotonic),
        StbMode.NONE,
        clock=clock.monotonic,
        sleep=clock.sleep,
    )
    t.open()
    with pytest.raises(AmbiguousIO):
        query(t, clock, "*OPT?")  # the 2230 doesn't support it, so never answers
    assert dev.stalled
    t.close()
    t.open()  # reopening clears the transport's poison, not the device's wedge
    assert not t.poisoned
    with pytest.raises(AmbiguousIO, match="EPIPE") as caught:
        t.send("*IDN?", deadline=clock.monotonic() + 2)
    assert (caught.value.phase, caught.value.command) == ("write", "*IDN?")
    assert t.poisoned


def test_attribute_failure_is_ambiguous():
    t, port, _, clock = make({b"Q?\n": [(b"1\n", True)]})
    port.fail_attributes_next = True
    with pytest.raises(AmbiguousIO) as caught:
        query(t, clock, "Q?")
    assert caught.value.phase == "read"
    assert t.poisoned


def test_cap_reached_before_eom_is_ambiguous():
    t, port, _, clock = make({b"Q?\n": [(b"x" * 200, False)]})
    with pytest.raises(AmbiguousIO) as caught:
        query(t, clock, "Q?", ReplyContract(ReplyKind.BINARY, max_bytes=100))
    assert caught.value.phase == "read"
    assert port.read_calls == 1
    assert t.poisoned


def test_exact_cap_with_eom_is_fine():
    t, _, _, clock = make({b"Q?\n": [(b"x" * 100, True)]})
    reply = query(t, clock, "Q?", ReplyContract(ReplyKind.BINARY, max_bytes=100))
    assert reply == b"x" * 100
    assert not t.poisoned


def test_over_cap_with_eom_is_a_contract_violation():
    # Read to its end, so the descriptor is clean: too long, but not ambiguous.
    t, _, _, clock = make({b"Q?\n": [(b"x" * 101, True)]})
    with pytest.raises(ContractViolation):
        query(t, clock, "Q?", ReplyContract(ReplyKind.BINARY, max_bytes=100))
    assert not t.poisoned


def test_bad_block_is_a_contract_violation():
    t, _, _, clock = make(
        {b"DATA?\n": [(b"#15abc\n", True)], b"*IDN?\n": [(b"ok\n", True)]}
    )
    with pytest.raises(ContractViolation):
        query(t, clock, "DATA?", ReplyContract(ReplyKind.BLOCK))
    assert not t.poisoned
    assert query(t, clock, "*IDN?") == b"ok"


@pytest.mark.parametrize(
    "kind, raw, expected",
    [
        (ReplyKind.LINE, b"1.5\n", b"1.5"),
        (ReplyKind.LINE, b"a\n\n", b"a\n"),
        (ReplyKind.LINE, b"abc", b"abc"),
        (ReplyKind.BLOCK, b"#15abcde\n", b"abcde"),
        (ReplyKind.BLOCK, b"#15abcde", b"abcde"),
        (ReplyKind.BLOCK, b"#210" + bytes(range(10)), bytes(range(10))),
        (ReplyKind.BINARY, b"\x89PNG\r\n\x1a\n", b"\x89PNG\r\n\x1a\n"),
    ],
)
def test_replies_are_unwrapped_by_kind(kind, raw, expected):
    t, _, _, clock = make({b"Q?\n": [(raw, True)]})
    assert query(t, clock, "Q?", ReplyContract(kind)) == expected


@pytest.mark.parametrize(
    "raw",
    [
        b"15abcde\n",  # no '#'
        b"#05abcde\n",  # '#0' is the indefinite-length form
        b"#x5abcde\n",
        b"#2 5abcde\n",
        b"#15abcd",  # short
        b"#15abcdef",  # extra bytes
        b"#15abcde\r\n",
        b"#",
        b"#9",
    ],
)
def test_malformed_blocks_are_contract_violations(raw):
    t, _, _, clock = make({b"Q?\n": [(raw, True)]})
    with pytest.raises(ContractViolation):
        query(t, clock, "Q?", ReplyContract(ReplyKind.BLOCK))
    assert not t.poisoned


def test_none_contract_never_reads():
    t, port, _, clock = make({})
    t.send("OUTP OFF", deadline=clock.monotonic() + 2)
    with pytest.raises(ValueError):
        t.receive(ReplyContract(ReplyKind.NONE), deadline=clock.monotonic() + 2)
    assert port.read_calls == 0
    assert not t.poisoned


def test_prompt_contract_is_not_usbtmc():
    # The DMM's prompt protocol belongs to the serial transport.
    t, port, _, clock = make({b"Q?\n": [(b"1\n", True)]})
    t.send("Q?", deadline=clock.monotonic() + 2)
    with pytest.raises(ValueError):
        t.receive(ReplyContract(ReplyKind.PROMPT), deadline=clock.monotonic() + 2)
    assert port.read_calls == 0


def test_clear_unpoisons_and_failed_clear_does_not(monkeypatch):
    t, port, dev, clock = make({b"*IDN?\n": [(b"ok\n", True)]})
    with pytest.raises(AmbiguousIO):
        query(t, clock, "BOGUS?")
    t.clear(deadline=clock.monotonic() + 2)
    assert not t.poisoned
    assert not dev.stalled
    assert port.clear_calls == 1
    assert query(t, clock, "*IDN?") == b"ok"

    with pytest.raises(AmbiguousIO):
        query(t, clock, "BOGUS?")

    def control_request_times_out():
        raise TimeoutError(errno.ETIMEDOUT, "usb_control_msg returned -110")

    monkeypatch.setattr(dev, "clear", control_request_times_out)
    with pytest.raises(TransportError, match="clear") as caught:
        t.clear(deadline=clock.monotonic() + 2)
    assert not isinstance(caught.value, AmbiguousIO)
    assert t.poisoned
    with pytest.raises(TransportError, match="needs recovery"):
        t.send("*IDN?", deadline=clock.monotonic() + 2)


def test_failed_clear_poisons_a_clean_transport(monkeypatch):
    t, _, dev, clock = make({})

    def control_request_times_out():
        raise TimeoutError(errno.ETIMEDOUT, "usb_control_msg returned -110")

    monkeypatch.setattr(dev, "clear", control_request_times_out)
    with pytest.raises(TransportError):
        t.clear(deadline=clock.monotonic() + 2)
    assert t.poisoned  # what a half-done clear did to the device is unknown


def test_expired_deadline_sends_nothing():
    t, port, _, clock = make({})
    for deadline in (clock.monotonic(), clock.monotonic() - 1):
        with pytest.raises(DeadlineExceeded):
            t.send("*IDN?", deadline=deadline)
        with pytest.raises(DeadlineExceeded):
            t.read_stb(deadline=deadline)
        with pytest.raises(DeadlineExceeded):
            t.clear(deadline=deadline)
    assert (port.write_calls, port.stb_calls, port.clear_calls) == (0, 0, 0)
    assert port.ioctl_buffers == []
    assert not t.poisoned


@pytest.mark.parametrize("stb_mode", [StbMode.NONE, StbMode.POLL])
def test_receive_after_deadline_is_ambiguous_without_reading(stb_mode):
    # A reply is owed; leaving it unread leaves the descriptor in an unknown state.
    t, port, _, clock = make({b"Q?\n": [(b"1\n", True)]}, stb_mode)
    deadline = clock.monotonic() + 1
    t.send("Q?", deadline=deadline)
    clock.sleep(2)
    with pytest.raises(AmbiguousIO, match="deadline") as caught:
        t.receive(LINE, deadline=deadline)
    assert caught.value.phase == "read"
    assert (port.read_calls, port.stb_calls) == (0, 0)
    assert t.poisoned


def test_timeout_never_below_100ms():
    t, port, _, clock = make({b"Q?\n": [(b"1\n", True)]})
    t.send("Q?", deadline=clock.monotonic() + 0.05)
    assert port.ioctl_buffers[-1] == struct.pack("I", 100)
    t.receive(LINE, deadline=clock.monotonic() + 0.05)
    assert port.ioctl_buffers[-1] == struct.pack("I", 100)


def test_receive_deadline_is_the_earlier_one():
    t, port, _, clock = make({b"Q?\n": [(b"1\n", True)]})
    t.send("Q?", deadline=clock.monotonic() + 10)
    assert port.ioctl_buffers[-1] == struct.pack("I", 10000)
    contract = ReplyContract(ReplyKind.LINE, deadline_s=0.5)
    t.receive(contract, deadline=clock.monotonic() + 10)
    assert port.ioctl_buffers[-1] == struct.pack("I", 500)
    t.send("Q?", deadline=clock.monotonic() + 10)
    t.receive(contract, deadline=clock.monotonic() + 0.25)
    assert port.ioctl_buffers[-1] == struct.pack("I", 250)


def test_message_ends_with_lf():
    t, port, _, clock = make({})
    t.send("*IDN?", deadline=clock.monotonic() + 2)
    assert port.writes[-1] == b"*IDN?\n"


def test_non_ascii_command_is_refused_before_io():
    t, port, _, clock = make({})
    with pytest.raises(ValueError):
        t.send("VOLT 5 µV", deadline=clock.monotonic() + 2)
    assert port.write_calls == 0
    assert port.ioctl_buffers == []
    assert not t.poisoned


def test_closed_transport_refuses():
    clock = FakeClock()
    dev = ScriptedDevice({}, clock=clock.monotonic)
    t = UsbtmcTransport(lambda: SimKernelPort(dev), StbMode.NONE, clock=clock.monotonic)
    with pytest.raises(TransportError, match="not open"):
        t.send("*IDN?", deadline=clock.monotonic() + 2)
    t.open()
    with pytest.raises(TransportError, match="already open"):
        t.open()
    t.close()
    t.close()
    with pytest.raises(TransportError, match="not open"):
        t.clear(deadline=clock.monotonic() + 2)


def test_gone_device_raises_device_gone():
    dev = ScriptedDevice({b"*IDN?\n": [(b"ok\n", True)]})
    port = SimKernelPort(dev)
    dev.gone = True
    with pytest.raises(DeviceGone):
        SimKernelPort(dev)
    with pytest.raises(DeviceGone):
        port.read(10)
    with pytest.raises(DeviceGone):
        port.write(b"*IDN?\n")
    port.close()  # closing works on an unplugged device, as on a dead node
    dev.gone = False
    fresh = SimKernelPort(dev)
    fresh.write(b"*IDN?\n")
    assert fresh.read(10) == b"ok\n"


def test_replug_starts_a_fresh_device():
    # A replug re-enumerates: the kernel builds a new usbtmc_device_data, and the
    # bus reset loses what the device had queued, so no late reply is left.
    clock = FakeClock()
    dev = ScriptedDevice(
        {b"MEAS?\n": [(b"1.5\n", True, 0.6)], b"*IDN?\n": [(b"ok\n", True)]},
        clock=clock.monotonic,
    )
    old = SimKernelPort(dev, clock=clock.monotonic)
    old.write(b"MEAS?\n")
    with pytest.raises(TimeoutError):
        old.read(100)  # the reply is late, so it is stale
    dev.gone = True
    dev.gone = False  # no call saw it: the device itself records the replug
    clock.sleep(1.0)
    new = SimKernelPort(dev, clock=clock.monotonic)
    new.write(b"*IDN?\n")
    assert new.read(100) == b"ok\n"


def test_port_from_before_a_replug_stays_a_zombie():
    dev = ScriptedDevice({b"*IDN?\n": [(b"ok\n", True)]})
    old = SimKernelPort(dev)
    dev.gone = True
    dev.gone = False
    calls = [
        lambda: old.write(b"*IDN?\n"),
        lambda: old.read(10),
        lambda: old.transfer_attributes(),
        lambda: old.set_timeout(1000),
        lambda: old.read_stb(),
        lambda: old.clear(),
    ]
    for call in calls:
        with pytest.raises(DeviceGone):
            call()
    old.close()  # still works, as close() on a dead descriptor does
    new = SimKernelPort(dev)
    new.write(b"*IDN?\n")
    assert new.read(10) == b"ok\n"


def test_transport_reopened_after_a_replug_is_clean():
    clock = FakeClock()
    dev = ScriptedDevice(
        {b"MEAS?\n": [(b"1.5\n", True, 0.6)], b"*IDN?\n": [(b"ok\n", True)]},
        clock=clock.monotonic,
    )
    t = UsbtmcTransport(
        lambda: SimKernelPort(dev, clock=clock.monotonic),
        StbMode.NONE,
        clock=clock.monotonic,
        sleep=clock.sleep,
    )
    t.open()
    with pytest.raises(AmbiguousIO):
        query(t, clock, "MEAS?")
    dev.gone = True
    dev.gone = False
    with pytest.raises(DeviceGone):
        t.clear(deadline=clock.monotonic() + 2)  # the old descriptor is dead
    t.close()
    t.open()
    clock.sleep(1.0)
    assert query(t, clock, "*IDN?") == b"ok"


# FdKernelPort, on a regular file standing in for /dev/usbtmcN, with ioctls patched.


@pytest.fixture
def node(tmp_path):
    path = tmp_path / "usbtmc0"
    path.write_bytes(b"")
    return path


def test_fd_port_packs_ioctl_buffers(monkeypatch, node):
    calls = []

    def fake_ioctl(fd, request, arg=0, mutate_flag=True):
        calls.append((request, bytes(arg) if isinstance(arg, bytes) else arg))
        if request == READ_STB:
            arg[0] = 0x10
        elif request == MSG_IN_ATTR:
            arg[0] = 0x01
        return 0

    monkeypatch.setattr(fcntl, "ioctl", fake_ioctl)
    port = FdKernelPort(node)
    assert calls == [(AUTO_ABORT, b"\x00")]
    port.set_timeout(2000)
    assert calls[-1] == (SET_TIMEOUT, struct.pack("I", 2000))
    with pytest.raises(ValueError):
        port.set_timeout(99)
    assert len(calls) == 2
    assert port.read_stb() == 0x10
    assert port.transfer_attributes() == 0x01
    port.clear()
    for request, arg in calls[2:4]:
        assert isinstance(arg, bytearray) and len(arg) == 1  # mutated in place
    assert [request for request, _ in calls[2:]] == [READ_STB, MSG_IN_ATTR, CLEAR]
    assert calls[-1] == (CLEAR, 0)
    port.close()


def test_fd_port_second_open_refused(monkeypatch, node):
    monkeypatch.setattr(fcntl, "ioctl", lambda *args, **kwargs: 0)
    first = FdKernelPort(node)
    with pytest.raises(TransportError, match="in use"):
        FdKernelPort(node)
    first.close()
    FdKernelPort(node).close()  # the lock went with the descriptor


def test_fd_port_closes_fd_when_setup_fails(monkeypatch, node):
    opened, closed = [], []
    real_open, real_close = os.open, os.close

    def spy_open(*args, **kwargs):
        fd = real_open(*args, **kwargs)
        opened.append(fd)
        return fd

    def spy_close(fd):
        closed.append(fd)
        real_close(fd)

    def ioctl(fd, request, arg=0, mutate_flag=True):
        if request == AUTO_ABORT:
            raise OSError(errno.EIO, "I/O error")
        return 0

    monkeypatch.setattr(os, "open", spy_open)
    monkeypatch.setattr(os, "close", spy_close)
    monkeypatch.setattr(fcntl, "ioctl", ioctl)
    with pytest.raises(OSError):
        FdKernelPort(node)
    assert len(opened) == 1
    assert opened[0] in closed
    monkeypatch.setattr(fcntl, "ioctl", lambda *args, **kwargs: 0)
    FdKernelPort(node).close()  # the lock was released with it


@pytest.mark.parametrize(
    "code, raised",
    [
        (errno.ENODEV, DeviceGone),
        (errno.ENOENT, DeviceGone),
        (errno.ESHUTDOWN, DeviceGone),  # Python would make this a BrokenPipeError
        (errno.ETIMEDOUT, TimeoutError),
        (errno.EPIPE, BrokenPipeError),
    ],
)
def test_fd_port_maps_unplugged_errnos_to_device_gone(monkeypatch, node, code, raised):
    real_read = os.read

    def ioctl(fd, request, arg=0, mutate_flag=True):
        if request == READ_STB:
            raise OSError(code, os.strerror(code))
        return 0

    def read(fd, size):
        if size == 12345:
            raise OSError(code, os.strerror(code))
        return real_read(fd, size)

    monkeypatch.setattr(fcntl, "ioctl", ioctl)
    monkeypatch.setattr(os, "read", read)
    port = FdKernelPort(node)
    with pytest.raises(raised):
        port.read_stb()
    with pytest.raises(raised):
        port.read(12345)
    port.close()


def test_fd_port_blocks_signals_during_interruptible_calls(monkeypatch, node):
    # Linux 7.2.15 waits interruptibly while collecting a transfer longer than its
    # 4 KiB buffer, and in READ_STB with an interrupt endpoint. A signal there gives
    # EINTR, and Python retries the read: a second request mid-transfer.
    real_read = os.read
    masks = []

    def current_mask():
        return signal.pthread_sigmask(signal.SIG_BLOCK, [])

    def read(fd, size):
        masks.append(current_mask())
        return real_read(fd, size)

    def ioctl(fd, request, arg=0, mutate_flag=True):
        if request == READ_STB:
            masks.append(current_mask())
        return 0

    monkeypatch.setattr(os, "read", read)
    monkeypatch.setattr(fcntl, "ioctl", ioctl)
    before = current_mask()
    port = FdKernelPort(node)
    port.read(10)
    port.read_stb()
    port.close()
    assert len(masks) == 2
    for mask in masks:
        assert {signal.SIGINT, signal.SIGTERM, signal.SIGCHLD} <= mask
    assert current_mask() == before


def test_fd_port_missing_node_is_device_gone(tmp_path):
    with pytest.raises(DeviceGone):
        FdKernelPort(tmp_path / "usbtmc9")
