"""The AFG2021's queued requests and open waveform replies (bench, 2026-12-13)."""

import errno
from pathlib import Path
from unittest.mock import Mock

import pytest
from conftest import FakeClock

from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import render
from beamfind.sim.kernel import SimKernelPort
from beamfind.sim.tek_afg import BENCH_RATE, SimTekAFG
from beamfind.transports.base import (
    AmbiguousIO,
    DeviceGone,
    ReplyContract,
    ReplyKind,
    TransportError,
)
from beamfind.transports.tek_afg import _SLOWEST_RATE, ResyncFailed, TekAFGTransport
from beamfind.transports.usbtmc import RawReadTimeout, StbMode

IDN = b"TEKTRONIX,AFG2021,1234567,SCPI:99.0 FV:1.1.9"
PROBE = b"*IDN?\n"
LINE = ReplyContract(ReplyKind.LINE, max_bytes=256)
WAVEFORM = "TRACe:DATA? EMEMory"
# Identity, OFF and its verifying read, after the resync's own budget.
TURN_OFF_S = 0.5


@pytest.fixture(autouse=True)
def no_status_byte(monkeypatch):
    """No resync reads READ_STB. The AFG's answer while a reply waits is
    unknown, the 2230 failed it with EIO, and a stalled one takes 5 s."""
    calls = []
    read_stb = SimKernelPort.read_stb

    def counted(port):
        calls.append(port)
        return read_stb(port)

    monkeypatch.setattr(SimKernelPort, "read_stb", counted)
    yield
    assert not calls, "the AFG transport read the status byte"


class Link:
    def __init__(self):
        self.clock = FakeClock()
        self.device = SimTekAFG(clock=self.clock.monotonic)
        self.transport = self.new_transport()

    def new_transport(self):
        """A fresh transport, as the worker makes for every open."""
        return TekAFGTransport(
            self.port_for_device,
            StbMode.NONE,
            clock=self.clock.monotonic,
            sleep=self.clock.sleep,
        )

    def port_for_device(self):
        self.port = SimKernelPort(
            self.device, clock=self.clock.monotonic, sleep=self.clock.sleep
        )
        return self.port

    @property
    def deadline(self):
        return self.clock.now + 10

    def ask(self, command):
        self.transport.send(command, self.deadline)
        return self.transport.receive(LINE, self.deadline)

    def stop_and_verify(self, deadline):
        assert self.device.output_on
        self.transport.send("OUTPut1 OFF", deadline)
        self.transport.send("OUTPut1?", deadline)
        assert self.transport.receive(LINE, deadline) == b"0"
        assert self.clock.now < deadline


def test_clear_resyncs_one_request_behind():
    link = Link()
    t = link.transport
    t.open()
    assert link.ask("*IDN?") == IDN
    link.device.panel_channel_on_off()
    # A query the bench saw get no answer. The fault leaves its read held.
    with pytest.raises(AmbiguousIO, match="ETIMEDOUT"):
        link.ask("MMEMory:CDIRectory?")
    assert link.device.requests_behind == 1 and t.poisoned
    port = link.port
    reads = port.read_calls
    status_reads = port.stb_calls
    first = len(port.writes)
    with pytest.raises(TransportError, match="needs recovery"):
        t.send("OUTPut1 OFF", link.deadline)
    assert link.device.output_on
    t.clear(link.deadline)
    assert not t.poisoned and link.device.requests_behind == 0
    assert port.read_calls == reads and port.clear_calls == 0
    assert port.stb_calls == status_reads
    t.send("OUTPut1 OFF", link.deadline)
    assert link.ask("OUTPut1?") == b"0"
    assert port.writes[first:] == [PROBE, PROBE, b"OUTPut1 OFF\n", b"OUTPut1?\n"]

    # A failed attributes ioctl after a complete transfer doesn't leave
    # another piece to request. A speculative read would wedge the link.
    port.fail_attributes_next = True
    with pytest.raises(AmbiguousIO, match="MSG_IN_ATTR"):
        link.ask("OUTPut1?")
    reads = port.read_calls
    t.clear(link.deadline)
    assert port.read_calls == reads
    assert link.ask("*IDN?") == IDN


def test_another_clear_never_requests_the_previous_probe(monkeypatch):
    link = Link()
    t = link.transport
    t.open()
    t.poison("connection state unknown")
    t.clear(link.deadline)
    assert link.port.read_calls == 0
    # Open's own request costs a probe. The clear needs only one.
    assert link.port.writes == [PROBE] * 3
    assert link.ask("*IDN?") == IDN

    # If collection failed, the late probe still belongs to raw bulk-IN.
    empty = RawReadTimeout(errno.ETIMEDOUT, "no bulk-IN data")
    fault = OSError(errno.EIO, "collection failed")
    raw = Mock(side_effect=[empty, fault, (b"TEK", False), empty, empty])
    monkeypatch.setattr(link.port, "read_raw", raw)
    with pytest.raises(TransportError, match="collection failed"):
        t.clear(link.deadline)
    reads = link.port.read_calls
    with pytest.raises(TransportError, match="before EOM"):
        t.clear(link.deadline)
    assert t.poisoned and link.port.read_calls == reads


def test_clear_resyncs_two_behind(monkeypatch):
    link = Link()
    t = link.transport
    t.open()
    port = link.port
    # Reproduce the two unanswered requests at the kernel, then an ordinary
    # query that gets the wrong tag. Reopening or a USBTMC clear wouldn't help.
    for _ in range(2):
        port.write(b"MMEMory:CDIRectory?\n")
        with pytest.raises(TimeoutError):
            port.read(256)
    with pytest.raises(AmbiguousIO, match="zero-length"):
        link.ask("*IDN?")
    assert link.device.requests_behind == 2
    first = len(port.writes)
    reads = port.read_calls
    read_raw = port.read_raw

    def second_has_only_a_header(size):
        data, eom = read_raw(size)
        # Run 1c counted 57 bytes on the first raw read and 12 on the second.
        return (b"" if port.write_calls == first + 2 else data), eom

    monkeypatch.setattr(port, "read_raw", second_has_only_a_header)
    t.clear(link.deadline)
    assert port.writes[first:] == [PROBE] * 3
    assert port.read_calls == reads and port.clear_calls == 0
    assert link.device.requests_behind == 0
    assert link.ask("*IDN?") == IDN


@pytest.mark.parametrize("query", ["OUTPut1?", "MMEMory:CDIRectory?"])
def test_clear_waits_for_delayed_line_replies(query):
    link = Link()
    t = link.transport
    t.open()
    assert link.ask("*IDN?") == IDN
    link.device.panel_channel_on_off()
    # Run 1's output read took 977 ms. Even the probe can be delayed
    # when the original query gets no answer at all.
    t.send("SOURce1:AM:STATe ON", link.deadline)
    t.send("SOURce1:FM:STATe ON", link.deadline)
    t.send(query, link.deadline)
    with pytest.raises(AmbiguousIO, match="ETIMEDOUT"):
        t.receive(LINE, link.clock.now + 0.1)
    assert link.device.requests_behind == 1
    t.clear(link.deadline)
    assert link.device.requests_behind == 0 and not link.device.reply_pending()
    t.send("OUTPut1 OFF", link.deadline)
    assert link.ask("OUTPut1?") == b"0"
    assert link.ask("*IDN?") == IDN


def test_clear_cannot_shorten_the_wait_for_a_delayed_probe():
    link = Link()
    t = link.transport
    t.open()
    t.send("SOURce1:AM:STATe ON", link.deadline)
    t.send("SOURce1:FM:STATe ON", link.deadline)
    t.send("MMEMory:CDIRectory?", link.deadline)
    with pytest.raises(AmbiguousIO):
        t.receive(LINE, link.clock.now + 0.1)
    with pytest.raises(TransportError, match="budget"):
        t.clear(link.clock.now + 0.75)
    assert t.poisoned and link.device.requests_behind == 1
    t.clear(link.deadline)
    assert link.ask("*IDN?") == IDN


def test_clear_after_a_short_off_write_leaves_time_to_retry():
    link = Link()
    t = link.transport
    t.open()
    assert link.ask("*IDN?") == IDN
    link.device.panel_channel_on_off()
    link.port.short_write_next = 0
    with pytest.raises(AmbiguousIO, match="short write"):
        t.send("OUTPut1 OFF", link.deadline)
    assert link.device.output_on and t.poisoned
    deadline = link.clock.now + 1
    first = len(link.port.writes)
    t.clear(deadline)
    link.stop_and_verify(deadline)
    assert link.port.writes[first:] == [PROBE, b"OUTPut1 OFF\n", b"OUTPut1?\n"]


@pytest.mark.parametrize("stop", ["deadline", "poll", "timeout", "unread"])
@pytest.mark.parametrize("query", ["OUTPut1?", WAVEFORM])
def test_clear_when_the_first_read_never_started(query, stop, monkeypatch):
    link = Link()
    t = link.transport
    t.open()
    assert link.ask("*IDN?") == IDN
    link.device.panel_channel_on_off()
    link.device.edit = (9000,) * 131072
    t.send(query, link.deadline)
    contract = LINE if query == "OUTPut1?" else ReplyContract(ReplyKind.BLOCK, 262153)
    port = link.port
    reads = port.read_calls
    if stop == "deadline":
        with pytest.raises(AmbiguousIO, match="deadline"):
            t.receive(contract, link.clock.now)
    elif stop != "unread":
        with monkeypatch.context() as patch:
            failure = Mock(side_effect=TimeoutError(errno.ETIMEDOUT, "before read"))
            if stop == "poll":
                t.stb_mode = StbMode.POLL
                patch.setattr(port, "read_stb", failure)
            else:
                patch.setattr(port, "set_timeout", failure)
            with pytest.raises(AmbiguousIO, match="before read"):
                t.receive(contract, link.deadline)
        t.stb_mode = StbMode.NONE
    assert port.read_calls == reads and not link.device.reply_open
    status = port.stb_calls
    first = len(port.writes)
    deadline = link.clock.now + (2 if stop == "deadline" else 0.8)
    t.clear(deadline)
    assert port.read_calls == reads and port.stb_calls == status
    assert port.writes[first:] == [PROBE]
    link.stop_and_verify(deadline)


@pytest.mark.parametrize("binary", [False, True])
def test_failed_write_without_a_read_leaves_time_to_stop(binary):
    link = Link()
    t = link.transport
    t.open()
    assert link.ask("*IDN?") == IDN
    link.device.panel_channel_on_off()
    link.port.short_write_next = 0
    with pytest.raises(AmbiguousIO, match="short write"):
        if binary:
            t.send_bytes(b"TRACe:DATA EMEMory,#14\x00\x00\x00\x01", link.deadline)
        else:
            t.send(WAVEFORM, link.deadline)
    deadline = link.clock.now + 0.8
    t.clear(deadline)
    link.stop_and_verify(deadline)


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("rate", [131072, 65536])
def test_clear_drains_a_slow_waveform_transfer(rate, split, monkeypatch):
    link = Link()
    t = link.transport
    t.open()
    assert link.ask("*IDN?") == IDN
    link.device.rate = rate
    link.device.panel_channel_on_off()
    t.send("TRACe:DEFine EMEMory,131072", link.deadline)
    t.send(WAVEFORM, link.deadline)
    if split:
        # The first transfer can fit while the next is still in flight.
        read = link.port.read
        monkeypatch.setattr(
            link.port, "read", lambda size: read(4096 if size > 262153 else size)
        )
    with pytest.raises(AmbiguousIO, match="ETIMEDOUT"):
        t.receive(ReplyContract(ReplyKind.BLOCK, 262153, 0.1), link.deadline)
    reads = link.port.read_calls
    first = link.port.write_calls
    assert link.device.reply_open
    deadline = link.clock.now + 5
    t.clear(deadline)
    assert link.port.read_calls == reads and link.port.write_calls == first + 1
    assert not link.device.reply_open and not link.device.requests_behind
    t.send("OUTPut1 OFF", deadline)
    assert link.ask("OUTPut1?") == b"0"


@pytest.mark.parametrize("accepted", [True, False])
@pytest.mark.parametrize("failure", ["first", "next", "drain"])
def test_clear_after_a_waveform_read_error(failure, accepted, monkeypatch):
    link = Link()
    t = link.transport
    t.open()
    assert link.ask("*IDN?") == IDN
    link.device.edit = (9000,) * 131072
    link.device.panel_channel_on_off()
    t.send(WAVEFORM, link.deadline)
    read = link.port.read
    first = True

    def failed_collection(size):
        nonlocal first
        if first and failure != "first":
            first = False
            data = read(8192)
            if failure == "drain":
                link.clock.sleep(0.2)  # expire between transfers
            return data
        # An I/O error alone cannot tell us if the request got through.
        if accepted:
            link.device.on_read_request(size)
        raise OSError(errno.EIO, "bulk-IN collection failed")

    with monkeypatch.context() as patch:
        patch.setattr(link.port, "read", failed_collection)
        if failure == "drain":
            with pytest.raises(AmbiguousIO, match="before EOM"):
                t.receive(ReplyContract(ReplyKind.BLOCK, 262153, 0.1), link.deadline)
            with pytest.raises(TransportError, match="EIO"):
                t.clear(link.deadline)
        else:
            with pytest.raises(AmbiguousIO, match="EIO"):
                t.receive(ReplyContract(ReplyKind.BLOCK, 262153), link.deadline)
    assert t.poisoned
    assert link.device.reply_open == (accepted or failure != "first")
    deadline = link.clock.now + 2
    t.clear(deadline)
    assert not link.device.reply_open and not link.device.requests_behind
    link.stop_and_verify(deadline)


@pytest.mark.parametrize("accepted", [True, False])
@pytest.mark.parametrize("waited", [False, True])
def test_retry_after_a_failed_raw_continuation(accepted, waited, monkeypatch):
    link = Link()
    t = link.transport
    t.open()
    assert link.ask("*IDN?") == IDN
    link.device.edit = (9000,) * 131072
    link.device.panel_channel_on_off()
    t.send(WAVEFORM, link.deadline)
    assert link.port.read(8192).startswith(b"#6262144")
    t.poison("lost the header")
    request = link.port.request_read

    def fail_request(size):
        if accepted:
            request(size)
        raise OSError(errno.EIO, "request failed")

    with monkeypatch.context() as patch:
        patch.setattr(link.port, "request_read", fail_request)
        with pytest.raises(TransportError, match="request failed"):
            t.clear(link.deadline)
    assert t.poisoned and link.device.reply_open
    if waited:
        link.clock.sleep(1)
    deadline = link.clock.now + (0.8 if accepted and waited else 2)
    t.clear(deadline)
    assert not link.device.reply_open and not link.device.requests_behind
    link.stop_and_verify(deadline)


def test_retry_keeps_a_waveform_still_in_flight_after_a_short_clear():
    link = Link()
    t = link.transport
    t.open()
    assert link.ask("*IDN?") == IDN
    link.device.rate = 65536
    link.device.edit = (9000,) * 131072
    link.device.panel_channel_on_off()
    t.send(WAVEFORM, link.deadline)
    with pytest.raises(AmbiguousIO, match="ETIMEDOUT"):
        t.receive(ReplyContract(ReplyKind.BLOCK, 262153, 0.1), link.deadline)
    with pytest.raises(TransportError):
        t.clear(link.clock.now + 1)
    assert t.poisoned and link.device.reply_open
    deadline = link.clock.now + 4
    t.clear(deadline)
    assert not link.device.reply_open and not link.device.requests_behind
    link.stop_and_verify(deadline)


@pytest.mark.parametrize("fault", ["lost", "failed_stop", "port"])
def test_clear_resumes_a_waveform_without_a_saved_header(fault):
    link = Link()
    t = link.transport
    t.open()
    assert link.ask("*IDN?") == IDN
    link.device.panel_channel_on_off()
    link.device.edit = (9000,) * 131072
    if fault == "port":
        link.port.write((WAVEFORM + "\n").encode("ascii"))
    else:
        t.send(WAVEFORM, link.deadline)
    assert link.port.read(8192).startswith(b"#6262144")
    if fault == "failed_stop":
        with pytest.raises(AmbiguousIO, match="ETIMEDOUT"):
            t.send("OUTPut1 OFF", link.clock.now + 0.1)
    else:
        t.poison("lost the first piece of the waveform")
    assert link.device.reply_open
    t.clear(link.clock.now + 5.5)
    assert not link.device.reply_open and not link.device.requests_behind
    t.send("OUTPut1 OFF", link.deadline)
    assert link.ask("OUTPut1?") == b"0"


def test_clear_reserves_time_for_status_before_requesting_a_continuation():
    link = Link()
    t = link.transport
    t.open()
    t.send(WAVEFORM, link.deadline)
    assert link.port.read(64).startswith(b"#42000")
    t.poison("stopped between transfers")
    link.device.panel_channel_on_off()
    # Too short to show that nothing is coming, but long enough to request
    # the rest of the reply and drain it, with no status byte read.
    deadline = link.clock.now + 2
    first = link.port.write_calls
    t.clear(deadline)
    assert link.port.write_calls == first + 1
    assert not link.device.reply_open and not link.device.requests_behind
    link.stop_and_verify(deadline)


def test_clear_drains_an_open_long_reply(monkeypatch):
    link = Link()
    t = link.transport
    t.open()
    t.send("TRACe:DEFine EMEMory,131072", link.deadline)
    t.send(WAVEFORM, link.deadline)
    with pytest.raises(AmbiguousIO, match="ETIMEDOUT"):
        t.receive(ReplyContract(ReplyKind.BLOCK, 262153, 0.1), link.deadline)
    assert t.poisoned and link.device.reply_open
    # The whole transfer is still coming for the timed-out request. A raw
    # drain consumes it. The kernel mustn't now discard the fresh identity.
    reads = link.port.read_calls
    writes = link.port.write_calls
    t.clear(link.deadline)
    assert not link.device.reply_open and not t.poisoned
    assert link.port.read_calls == reads
    assert link.port.write_calls == writes + 1
    assert link.ask("*IDN?") == IDN

    # A smaller request leaves more of the block to request through EOM.
    t.send(WAVEFORM, link.deadline)
    link.port.set_timeout(100)
    with pytest.raises(TimeoutError):
        link.port.read(65536)
    t.poison("lost part of a waveform")
    assert link.device.reply_open
    t.clear(link.deadline)
    assert not link.device.reply_open and link.device.requests_behind == 0
    assert link.ask("*IDN?") == IDN

    # Stop between ordinary reads. The already-read bytes count against
    # both the contract and the block's own length, even during recovery.
    link.device.panel_channel_on_off()
    t.send(WAVEFORM, link.deadline)
    read = link.port.read
    with monkeypatch.context() as patch:

        def first_piece(size):
            data = read(8192)
            link.clock.sleep(0.2)
            return data

        patch.setattr(link.port, "read", first_piece)
        with pytest.raises(AmbiguousIO, match="before EOM"):
            t.receive(ReplyContract(ReplyKind.BLOCK, 262153, 0.1), link.deadline)
    assert link.device.reply_open
    with monkeypatch.context() as patch:
        raw = Mock(wraps=link.port.read_raw)
        continuation = Mock(wraps=read)
        attributes = Mock(wraps=link.port.transfer_attributes)
        patch.setattr(link.port, "read_raw", raw)
        patch.setattr(link.port, "read", continuation)
        patch.setattr(link.port, "transfer_attributes", attributes)
        deadline = link.clock.now + 2
        t.clear(deadline)
        raw.assert_called_once()  # only the final empty probe
        continuation.assert_called_once_with(262153 - 8192)
        attributes.assert_called_once()  # EOM for the continuation
    link.stop_and_verify(deadline)
    assert link.ask("*IDN?") == IDN

    # A block that reaches its declared length without EOM can't authorize a probe.
    first = link.port.write_calls
    monkeypatch.setattr(link.port, "read_raw", lambda size: (b"#13abc\n", False))
    with pytest.raises(TransportError, match="length"):
        t.clear(link.deadline)
    assert t.poisoned and link.port.write_calls == first


@pytest.mark.parametrize("samples", [(9000,), (0x2331, 0x3300)])
def test_reopen_drains_samples_that_look_like_a_block_header(samples):
    # Both "#(" and "#13" can start a transfer of 14-bit samples.
    link = Link()
    link.device.edit = samples * (131072 // len(samples))
    old = link.port_for_device()
    old.write((WAVEFORM + "\n").encode("ascii"))
    assert old.read(8192).startswith(b"#6262144")
    old.close()
    link.device.panel_channel_on_off()

    t = link.transport
    t.open()
    assert not link.device.reply_open and link.port.writes == [PROBE]
    assert link.ask("*IDN?") == IDN
    t.send("OUTPut1 OFF", link.deadline)
    assert link.ask("OUTPut1?") == b"0"


def test_clear_rejects_an_excess_byte_in_place_of_a_block_lf(monkeypatch):
    link = Link()
    t = link.transport
    t.open()
    link.device.edit = (1, 2)
    t.send(WAVEFORM, link.deadline)
    read = link.port.read

    def interrupted_block(size):
        data = read(min(5, size))
        if data.startswith(b"#14"):
            link.clock.sleep(0.2)
            return data
        assert data == b"\x00\x02\n"
        return b"\x00\x02!"

    monkeypatch.setattr(link.port, "read", interrupted_block)
    with pytest.raises(AmbiguousIO, match="before EOM"):
        t.receive(ReplyContract(ReplyKind.BLOCK, 16, 0.1), link.deadline)
    writes = link.port.write_calls
    with pytest.raises(TransportError, match="length|LF"):
        t.clear(link.deadline)
    assert t.poisoned and link.port.write_calls == writes


@pytest.mark.parametrize("query", ["*IDN?", WAVEFORM])
def test_clear_drains_a_reply_past_its_contract_cap(query):
    link = Link()
    t = link.transport
    t.open()
    assert link.ask("*IDN?") == IDN
    link.device.edit = (9000,) * 131072
    link.device.panel_channel_on_off()
    t.send(query, link.deadline)
    # The contract's cap ends the read between transfers. The rest of the
    # reply is still owed, whatever cap the caller chose.
    with pytest.raises(AmbiguousIO, match="no end of message"):
        t.receive(ReplyContract(ReplyKind.LINE, max_bytes=16), link.deadline)
    assert link.device.reply_open
    first = len(link.port.writes)
    deadline = link.clock.now + 3
    t.clear(deadline)
    assert not link.device.reply_open and not link.device.requests_behind
    assert link.port.writes[first:] == [PROBE]
    link.stop_and_verify(deadline)


@pytest.mark.parametrize(
    "points,rate,cap,first",
    [
        (131072, BENCH_RATE, 4096, 1),
        # A 4096-byte tail at 16 kB/s: 250 ms, more than the first clear has.
        (4096, 16384, 4102, 0.7),
    ],
)
def test_a_retry_waits_for_the_rest_of_a_waveform_past_its_cap(
    points, rate, cap, first
):
    link = Link()
    t = link.transport
    t.open()
    assert link.ask("*IDN?") == IDN
    link.device.edit = (9000,) * points
    link.device.rate = rate
    link.device.panel_channel_on_off()
    t.send(WAVEFORM, link.deadline)
    with pytest.raises(AmbiguousIO, match="no end of message"):
        t.receive(ReplyContract(ReplyKind.BLOCK, cap), link.deadline)
    # The continuation's request asks for the rest of the block. A short
    # clear can't wait for all of it.
    with pytest.raises(ResyncFailed):
        t.clear(link.clock.now + first)
    assert t.poisoned and link.device.reply_open
    # Its retry waits on that request, whatever the contract's cap was.
    deadline = link.clock.now + 2
    t.clear(deadline)
    assert not link.device.reply_open and not link.device.requests_behind
    link.stop_and_verify(deadline)


def test_a_clear_that_never_reads_empty_stays_poisoned_within_its_budget(monkeypatch):
    link = Link()
    t = link.transport
    t.open()
    port = link.port

    def never_empty(size):
        assert t.poisoned
        link.clock.sleep(0.05)
        return IDN + b"\n", True

    monkeypatch.setattr(port, "read_raw", never_empty)
    for budget in (t.clear_budget_s, 0.75):
        start = link.clock.now
        deadline = start + (10 if budget == t.clear_budget_s else budget)
        with pytest.raises(TransportError, match="budget|deadline"):
            t.clear(deadline)
        assert link.clock.now - start <= budget + 0.001
        assert t.poisoned
        with pytest.raises(TransportError, match="needs recovery"):
            t.send("OUTPut1 OFF", link.deadline)
    assert port.read_calls == port.clear_calls == 0
    assert set(port.writes) == {PROBE}

    # A genuine empty read that arrives too late can't clear the poison.
    empty = RawReadTimeout(errno.ETIMEDOUT, "no bulk-IN data")
    deadline = link.clock.now + 2

    def late(size):
        if port.write_calls > before:
            link.clock.sleep(deadline - link.clock.now)
        raise empty

    before = port.write_calls
    monkeypatch.setattr(port, "read_raw", late)
    with pytest.raises(TransportError, match="budget"):
        t.clear(deadline)
    assert t.poisoned and port.write_calls == before + 1

    # Empty before the probe isn't enough. A failure collecting the probe,
    # a timeout with an unknown byte count or a cut reply must all stop it.
    for fault in (
        OSError(errno.EIO, "bulk-IN failed"),
        TimeoutError(errno.ETIMEDOUT, "unknown count"),
        (b"partial", False),
    ):
        monkeypatch.setattr(port, "read_raw", Mock(side_effect=[empty, fault, empty]))
        before = port.write_calls
        with pytest.raises(TransportError):
            t.clear(link.deadline)
        assert t.poisoned and port.write_calls == before + 1
        assert port.read_calls == 0


@pytest.mark.parametrize("rate", [131072, 65536, 50000, 48000])
@pytest.mark.parametrize("pending", [262153, 262144, 65536, None])
def test_open_collects_a_slow_transfer_requested_before_reopening(rate, pending):
    link = Link()
    link.device.rate = rate
    link.device.edit = (9000,) * 131072
    link.device.panel_channel_on_off()
    old = link.port_for_device()
    old.write((WAVEFORM + "\n").encode("ascii"))
    if pending is None:
        # The same status byte, but nothing will arrive without a request.
        assert old.read(8192).startswith(b"#6262144")
    else:
        old.set_timeout(100)
        with pytest.raises(TimeoutError):
            old.read(pending)
    old.close()

    t = link.transport
    deadline = link.clock.now + t.clear_budget_s
    t.open()
    assert not link.device.reply_open and not link.device.requests_behind
    assert link.port.read_calls == 0
    assert link.port.writes == [PROBE] * (1 if pending is None else 2)
    assert link.ask("*IDN?") == IDN
    link.stop_and_verify(deadline)


@pytest.mark.parametrize(
    "call,fault",
    [
        ("open", "never_empty"),
        ("open", "raw_eio"),
        ("open", "write_timeout"),
        ("open", "request_eio"),
        ("clear", "never_empty"),
        ("clear", "raw_eio"),
        ("clear", "write_timeout"),
        ("clear", "request_eio"),
        ("clear", "bad_block"),
    ],
)
def test_every_failed_resync_raises_resync_failed(call, fault, monkeypatch):
    # The worker tells a failed resync, which needs the panel, from a device
    # that is absent, which needs the cable.
    link = Link()
    t = link.transport
    opened = link.port_for_device

    def faulty_port():
        port = opened()
        if fault == "never_empty":

            def never_empty(size):
                link.clock.sleep(0.05)
                return IDN + b"\n", True

            monkeypatch.setattr(port, "read_raw", never_empty)
        elif fault == "raw_eio":
            failure = OSError(errno.EIO, "bulk-IN failed")
            monkeypatch.setattr(port, "read_raw", Mock(side_effect=failure))
        elif fault == "bad_block":
            monkeypatch.setattr(port, "read_raw", lambda size: (b"#(", False))
        elif fault == "request_eio":
            failure = OSError(errno.EIO, "request failed")
            monkeypatch.setattr(port, "request_read", Mock(side_effect=failure))
        return port

    if call == "clear":
        t.open()
        monkeypatch.setattr(t, "_port", faulty_port())
        if fault != "bad_block":
            # Leave the state unknown, so the resync must request a reply.
            t.send("*IDN?", link.deadline)
        t.poison("lost the reply")
    else:
        monkeypatch.setattr(t, "_open_port", faulty_port)
    if fault == "write_timeout":
        monkeypatch.setattr(link.device, "bulk_out_fault", lambda: errno.ETIMEDOUT)
    with pytest.raises(ResyncFailed):
        t.open() if call == "open" else t.clear(link.deadline)
    assert t.poisoned


@pytest.mark.parametrize("call", ["open", "clear"])
def test_a_device_gone_during_the_resync_is_reported_as_gone(call, monkeypatch):
    link = Link()
    t = link.transport
    if call == "clear":
        t.open()
        t.poison("connection state unknown")
    write = SimKernelPort.write

    def unplugged(port, data):
        link.device.gone = True
        return write(port, data)

    monkeypatch.setattr(SimKernelPort, "write", unplugged)
    with pytest.raises(DeviceGone) as raised:
        t.open() if call == "open" else t.clear(link.deadline)
    assert not isinstance(raised.value, ResyncFailed)
    assert t.poisoned


def test_open_budgets_for_a_stalled_status_read(monkeypatch):
    link = Link()
    t = link.transport

    def stalled():
        # The kernel's control timeout ignores the descriptor timeout.
        link.clock.sleep(5)
        raise TimeoutError(errno.ETIMEDOUT, "status byte stalled")

    monkeypatch.setattr(link.device, "stb", stalled)
    start = link.clock.now
    t.open()
    assert link.clock.now - start <= t.clear_budget_s
    assert link.port.stb_calls == 0 and not t.poisoned
    assert link.ask("*IDN?") == IDN


@pytest.mark.parametrize("status", ["stalls", "eio", "always_mav", "always_zero"])
@pytest.mark.parametrize("link_state", ["idle", "one_behind", "two_behind", "cut"])
def test_each_fresh_transport_resyncs_whatever_the_status_byte_does(
    status, link_state, monkeypatch
):
    # The worker makes a fresh transport for every open, so nothing a failed
    # one learned survives. None may depend on READ_STB, which could stall
    # for 5 s, fail, or report MAV wrongly either way.

    def stb():
        if status == "stalls":
            link.clock.sleep(5)
            raise TimeoutError(errno.ETIMEDOUT, "status byte stalled")
        if status == "eio":
            raise OSError(errno.EIO, "READ_STB failed")
        return 16 if status == "always_mav" else 0

    link = Link()
    link.device.edit = (9000,) * 131072
    link.device.panel_channel_on_off()
    monkeypatch.setattr(link.device, "stb", stb)
    old = link.port_for_device()
    behind = {"one_behind": 1, "two_behind": 2}.get(link_state, 0)
    for _ in range(behind):
        with pytest.raises(TimeoutError):
            old.read(256)
    if link_state == "cut":
        old.write((WAVEFORM + "\n").encode("ascii"))
        assert old.read(8192).startswith(b"#6262144")
    old.close()
    # The resync's own request comes back with the rest of a cut reply.
    # Otherwise it is left held, a probe spends it, and one more finds
    # nothing. Each held request costs one more probe.
    probes = 1 if link_state == "cut" else 2 + behind
    for attempt in range(2):
        link.transport = t = link.new_transport()
        start = link.clock.now
        t.open()
        assert link.port.stb_calls == 0 and link.port.read_calls == 0
        assert link.port.writes == [PROBE] * (probes if attempt == 0 else 2)
        assert not link.device.requests_behind and not link.device.reply_open
        assert link.ask("*IDN?") == IDN
        if not link.device.output_on:
            link.device.panel_channel_on_off()
        link.stop_and_verify(start + t.clear_budget_s + TURN_OFF_S)
        t.close()


def test_clear_collects_a_queued_reply_before_waiting_on_a_request():
    link = Link()
    t = link.transport
    t.open()
    assert link.ask("*IDN?") == IDN
    link.device.panel_channel_on_off()
    t.send("OUTPut1?", link.deadline)
    # A request outside the transport brings the reply to the endpoint.
    link.port.request_read(256)
    link.clock.sleep(0.02)
    t.poison("lost the reply")
    deadline = link.clock.now + 2
    t.clear(deadline)
    assert not link.device.requests_behind and not link.device.reply_open
    link.stop_and_verify(deadline)


def test_a_slow_read_request_leaves_the_whole_wait(monkeypatch):
    # The wait for a lost reply runs from when the request was accepted.
    link = Link()
    link.device.panel_channel_on_off()
    request = SimKernelPort.request_read

    def slow(port, size):
        link.clock.sleep(1)
        request(port, size)

    monkeypatch.setattr(SimKernelPort, "request_read", slow)
    for _ in range(2):
        link.transport = t = link.new_transport()
        start = link.clock.now
        t.open()
        assert not link.device.requests_behind
        assert link.ask("*IDN?") == IDN
        if not link.device.output_on:
            link.device.panel_channel_on_off()
        link.stop_and_verify(start + t.clear_budget_s + TURN_OFF_S)
        t.close()


@pytest.mark.parametrize("silent", [False, True], ids=["answers", "silent_probe"])
@pytest.mark.parametrize("delay", [0, 1], ids=["request_0s", "request_1s"])
@pytest.mark.parametrize(
    "rate", [BENCH_RATE, _SLOWEST_RATE], ids=["bench_rate", "slowest_rate"]
)
@pytest.mark.parametrize(
    "state",
    [
        "idle",
        "one_behind",
        "two_behind",
        "line",
        "cut_start",
        "cut_middle",
        "cut_tail",
    ],
)
def test_a_fresh_open_turns_off_or_fails_closed_then_recovers(
    state, rate, delay, silent, monkeypatch
):
    # Every cell, a fresh transport per open as the worker makes them: OFF
    # goes out and reads back within the budget and the turn-off, or the
    # open fails closed and the next one recovers once the fault has ended.
    # Only both faults at once, a slow request and a silent probe, may fail.
    link = Link()
    link.device.rate = rate
    link.device.edit = (9000,) * 131072
    link.device.panel_channel_on_off()
    old = link.port_for_device()
    old.set_timeout(20000)
    for _ in range({"one_behind": 1, "two_behind": 2}.get(state, 0)):
        with pytest.raises(TimeoutError):
            old.read(256)
    if state == "line":
        old.write(b"OUTPut1?\n")
    cut = {"cut_start": 8192, "cut_middle": 131072, "cut_tail": 262153 - 4096}
    if state in cut:
        old.write((WAVEFORM + "\n").encode("ascii"))
        assert len(old.read(cut[state])) == cut[state]
    old.close()

    request = SimKernelPort.request_read
    answer = link.device._q_idn
    probes = []

    def slow_request(port, size):
        link.clock.sleep(delay)
        request(port, size)

    def first_probe_silent(unit):
        probes.append(unit)
        return None if len(probes) == 1 else answer(unit)

    link.transport = t = link.new_transport()
    start = link.clock.now
    with monkeypatch.context() as fault:
        fault.setattr(SimKernelPort, "request_read", slow_request)
        if silent:
            fault.setattr(link.device, "_q_idn", first_probe_silent)
        try:
            t.open()
        except ResyncFailed:
            failed = True
        else:
            failed = False
    assert not failed or (delay and silent)
    if failed:
        # Closed: poisoned, the output as it was, and nothing more goes out.
        assert t.poisoned and link.device.output_on
        assert set(link.port.writes) <= {PROBE}
        assert link.clock.now - start <= t.clear_budget_s + 0.1
        with pytest.raises(TransportError, match="not open"):
            t.send("OUTPut1 OFF", link.deadline)
        link.transport = t = link.new_transport()
        start = link.clock.now
        t.open()
    assert link.ask("*IDN?") == IDN
    link.stop_and_verify(start + t.clear_budget_s + TURN_OFF_S)
    assert not link.device.requests_behind


UPLOAD = b"TRACe:DATA EMEMory,#42000" + b"\x00\x01" * 1000 + b"\n"
TEXT = b"SOURce1:FREQuency 2000\n"


def cut_next_write(monkeypatch, keep, fault):
    """The next write delivers its first ``keep`` bytes, then fails."""
    write = SimKernelPort.write

    def cut(port, data):
        monkeypatch.setattr(SimKernelPort, "write", write)
        port.short_write_next = keep
        written = write(port, data)
        if fault == "timeout":
            raise TimeoutError(errno.ETIMEDOUT, "the bulk-OUT transfer timed out")
        if fault == "eio":
            raise OSError(errno.EIO, "Input/output error")
        return written

    monkeypatch.setattr(SimKernelPort, "write", cut)


@pytest.mark.parametrize("fault", ["short", "timeout", "eio"])
def test_an_upload_cut_short_fails_closed_until_identity_answers(monkeypatch, fault):
    # The AFG may still be reading the declared block, so a probe it took as
    # data proves nothing: only an identity reply shows the link in step.
    link = Link()
    t = link.transport
    t.open()
    assert link.ask("*IDN?") == IDN
    link.device.panel_channel_on_off()  # another waveform plays
    cut_next_write(monkeypatch, 100, fault)
    with pytest.raises(AmbiguousIO):
        t.send_bytes(UPLOAD, link.deadline)
    mark = len(link.port.writes)
    with pytest.raises(ResyncFailed, match="upload"):
        t.clear(link.deadline)
    assert t.poisoned and link.device.output_on
    assert link.port.writes[mark:] == [PROBE]
    with pytest.raises(TransportError, match="not open|recovery"):
        t.send("OUTPut1 OFF", link.deadline)
    t.close()
    # Each fresh open, as the worker makes them, fails closed as well.
    for _ in range(2):
        link.transport = t = link.new_transport()
        start = link.clock.now
        with pytest.raises(ResyncFailed):
            t.open()
        assert link.clock.now - start <= t.clear_budget_s + 0.1
        assert set(link.port.writes) == {PROBE} and link.device.output_on


@pytest.mark.parametrize("fault", ["timeout", "eio"])
@pytest.mark.parametrize("message", [UPLOAD, TEXT], ids=["upload", "text"])
def test_a_write_fault_after_every_byte_still_resyncs(monkeypatch, message, fault):
    # A block that arrived whole answers the next probe with its identity.
    link = Link()
    t = link.transport
    t.open()
    assert link.ask("*IDN?") == IDN
    link.device.panel_channel_on_off()
    cut_next_write(monkeypatch, len(message), fault)
    with pytest.raises(AmbiguousIO):
        if message is UPLOAD:
            t.send_bytes(message, link.deadline)
        else:
            t.send(message.decode().strip(), link.deadline)
    deadline = link.clock.now + t.clear_budget_s
    t.clear(deadline)
    link.stop_and_verify(deadline + TURN_OFF_S)


@pytest.mark.parametrize("fault", ["short", "timeout", "eio"])
def test_a_text_write_cut_short_still_resyncs(monkeypatch, fault):
    link = Link()
    t = link.transport
    t.open()
    assert link.ask("*IDN?") == IDN
    link.device.panel_channel_on_off()
    cut_next_write(monkeypatch, 10, fault)
    with pytest.raises(AmbiguousIO):
        t.send(TEXT.decode().strip(), link.deadline)
    deadline = link.clock.now + t.clear_budget_s
    t.clear(deadline)
    link.stop_and_verify(deadline + TURN_OFF_S)


def test_open_resyncs_before_returning(monkeypatch):
    link = Link()
    old = link.port_for_device()
    with pytest.raises(TimeoutError):
        old.read(256)
    old.close()
    t = link.transport
    t.poison("the previous descriptor failed")

    def during_open():
        assert t.poisoned
        return link.clock.now

    with monkeypatch.context() as patch:
        patch.setattr(t, "_clock", during_open)
        t.open()
    # The held request, the resync's own, then nothing.
    assert link.port.writes == [PROBE] * 3
    assert not t.poisoned and link.device.requests_behind == 0
    assert link.port.read_calls == link.port.clear_calls == 0
    assert link.ask("*IDN?") == IDN
    assert link.device.errors[-1][0] == -410

    # A connection lost between two waveform transfers leaves the reply open
    # even though the endpoint has no transfer queued for the new descriptor.
    t.send("TRACe:DEFine EMEMory,131072", link.deadline)
    t.send(WAVEFORM, link.deadline)
    assert link.port.read(8192).startswith(b"#6262144")
    t.close()
    assert link.device.reply_open
    t.open()
    assert not link.device.reply_open
    assert link.port.writes == [PROBE]
    assert link.ask("*IDN?") == IDN

    t.close()
    monkeypatch.setattr(link.device, "bulk_out_fault", lambda: errno.ETIMEDOUT)
    with pytest.raises(TransportError, match="ETIMEDOUT"):
        t.open()
    assert t.poisoned and link.port.writes == []
    with pytest.raises(TransportError, match="not open"):
        t.send("OUTPut1 OFF", link.deadline)


def test_the_resync_query_is_the_catalogs_verified_idn_and_is_declared():
    catalog = load_catalog(
        Path(__file__).resolve().parents[2] / "catalogs/tek_afg.json"
    )
    query = catalog.entry("common.idn").query
    assert query.verified_on_bench and catalog.unverified(query) is None
    wire = render(query, {})
    link = Link()
    t = link.transport
    assert "resync" in t.clear_text.lower() and wire in t.clear_text
    # The largest reply at the slowest rate, a slow request and the probes.
    assert 7 < t.clear_budget_s <= 7.6
    t.open()
    t.clear(link.deadline)
    # Open's own request is left held, so its first probe spends it.
    assert link.port.writes == [(wire + "\n").encode("ascii")] * 3
    assert link.port.read_calls == link.port.clear_calls == 0
