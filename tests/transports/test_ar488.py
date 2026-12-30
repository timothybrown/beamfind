"""The AR488's link, on a simulated port with a pretend AR488 at its far end."""

import pytest

from beamfind.sim.ar488 import VERSION, SimAr488
from beamfind.sim.serial_port import SimSerialPort
from beamfind.sim.vxi11 import SimAnswerer
from beamfind.transports.ar488 import LINE, MOST, Ar488Transport
from beamfind.transports.base import (
    AmbiguousIO,
    DeviceGone,
    NothingHeard,
    ReplyContract,
    ReplyKind,
    TransportError,
)
from tests.conftest import FakeClock

REPLY = ReplyContract(ReplyKind.LINE, deadline_s=2.0)


class Meter(SimAnswerer):
    """``ends`` is whether its reply comes with the bus's end signal."""

    ends, off = True, False

    def hear(self, data, end):
        return 15 if self.off else super().hear(data, end)

    def say(self, size, wait_s):
        said = super().say(size, wait_s)
        return said and (*said[:2], self.ends)


def adapter(says=b"+1.5\n", wanted=None, **how):
    clock = FakeClock(start=0)
    meter, other = Meter({b"A?\n": says}), Meter({})
    sim = SimAr488({22: meter, 1: other}, **how)
    link = Ar488Transport(
        lambda: SimSerialPort(sim, LINE, clock=clock.monotonic, sleep=clock.sleep),
        22,
        serial=wanted,
        clock=clock.monotonic,
        sleep=clock.sleep,
    )
    return link, sim, meter, clock


@pytest.mark.parametrize(
    ("says", "ends", "delay", "expected"),
    [
        (b"+1.5\r\n", True, 0, b"+1.5\r"),
        (b"+1.2345255\n", True, 1.7, b"+1.2345255"),
        (b"+1.2345255", False, 0, AmbiguousIO),  # cut where it looks marked
        (b"+1.2345255", True, 0, AmbiguousIO),  # and with no line feed
        (b"+1.5\n", False, 0, AmbiguousIO),
        (b"+1.5\n+1.6\n", True, 0, AmbiguousIO),
        (f"+1.5\n255{VERSION}\r\n+1.6\n".encode(), True, 0, AmbiguousIO),
        (b"", True, 0, AmbiguousIO),
        (b"+1.5\n", True, 1.9, AmbiguousIO),  # too late for the version to follow it
    ],
)
def test_only_one_whole_line_is_an_answer(says, ends, delay, expected):
    link, sim, meter, clock = adapter(says)
    meter.ends, meter.delay_s = ends, delay
    link.open()
    link.send("A?", clock.monotonic() + 10)
    if isinstance(expected, bytes):
        assert link.receive(REPLY, clock.monotonic() + 10) == expected
        with pytest.raises(NothingHeard):  # and the link goes on
            link.listen(REPLY, clock.monotonic() + 10)
        sim.adds = b"+1.6\n255"  # what nobody asked for is no answer to the next one
        link.send("B", clock.monotonic() + 10)
        clock.sleep(0.1)
        with pytest.raises(DeviceGone, match="nobody asked for") as refused:
            link.send("A?", clock.monotonic() + 10)
        assert refused.value.write_not_started and meter.heard == [b"A?\n", b"B\n"]
        link.close()
        link.open()
        sim.adds = b"+1.6\n255"  # nor to the one that it came behind
        link.send("A?", clock.monotonic() + 10)
        clock.sleep(0.1)
        meter.delay_s = 60
        with pytest.raises(AmbiguousIO, match="nobody asked for"):
            link.receive(REPLY, clock.monotonic() + 10)
        return
    with pytest.raises(expected):
        link.receive(REPLY, clock.monotonic() + 10)
    with pytest.raises(TransportError, match="needs recovery"):
        link.send("A?", clock.monotonic() + 10)


@pytest.mark.parametrize(
    ("message", "how", "phase"),
    [
        ("++dcl", None, None),
        ("+" * MOST, None, None),
        ("A?", "off", "write"),
        ("A?", b"++read_tmo", "write"),  # pulled out after its first line, and later
        ("A?", b"A?\n++ver real\n", "write"),
        ("A?", b"++read eoi", "read"),
    ],
)
def test_a_message_goes_out_once_or_may_have(message, how, phase):
    link, sim, meter, clock = adapter()
    link.open()
    meter.off = sim.devices[1].off = how == "off"
    sim.unplugs = how if isinstance(how, bytes) else None

    def exchange():
        link.send(message, clock.monotonic() + 15)
        if phase:
            link.receive(REPLY, clock.monotonic() + 10)

    if phase is None:
        sim.set["addr"] = "1"  # it has restarted by itself, and nobody saw it
        exchange()
        assert meter.heard == [f"{message}\n".encode()]
        for bad in ("A" * (MOST + 1), "A\nB", "é", ""):
            with pytest.raises(ValueError):
                link.send(bad, clock.monotonic() + 15)
        sim.gone = True
        with pytest.raises(DeviceGone) as refused:  # before its first byte
            exchange()
        assert refused.value.write_not_started
        return
    with pytest.raises(AmbiguousIO) as lost:
        exchange()
    assert lost.value.phase == phase and link.poisoned
    assert getattr(lost.value, "nobody", False) is meter.off
    assert len(sim.heard) <= 1


@pytest.mark.parametrize("half", [b"", b"A?"])
def test_nothing_is_left_for_the_instrument_once_the_plug_was_out(half):
    """The board has its own power, so it still has half a line, and a stray byte comes."""
    link, sim, _, clock = adapter()
    link.open()
    sim.receive_bytes(half, clock.monotonic())
    sim.gone = True
    link.close()
    sim.gone = False
    link.open()
    assert sim.heard == []
    link.send("A?", clock.monotonic() + 10)
    assert link.receive(REPLY, clock.monotonic() + 10) == b"+1.5"


@pytest.mark.parametrize(
    ("how", "saved", "refused"),
    [
        ({}, {}, None),
        ({"restarts": False}, {"auto": "3", "eot_char": "10"}, None),
        ({"serial": "000000042"}, {}, None),
        ({"serial": "000000041"}, {}, "own serial number"),
        ({"version": "AR488 GPIB controller, ver. 0.52.26, 1/1/2024"}, {}, "Load a"),
        ({"version": "=>"}, {}, "no AR488 answered"),
        ({}, {"mode": "0"}, "as a device"),
    ],
)
def test_opening_sends_the_adapter_only_what_is_listed(how, saved, refused):
    link, sim, _, clock = adapter(wanted=how.get("serial") and "000000042", **how)
    sim.saved |= saved
    sim.set |= saved
    before = dict(sim.saved)
    if refused is None:
        for _ in range(2):  # again after a fault
            link.open()
            link.send("A?", clock.monotonic() + 10)
            assert link.receive(REPLY, clock.monotonic() + 10) == b"+1.5"
            link.close()
    else:
        with pytest.raises(TransportError, match=refused):
            link.open()
        assert not sim.heard
        if refused in ("Load a", "no AR488 answered"):
            assert {*sim.told} == {"++ver real"} and len(sim.told) <= 3
    names = {line.split()[0] for line in sim.told}
    own = "ver mode id addr auto eoi eos eot_char eot_enable idn srqauto flags"
    assert names <= {f"++{name}" for name in (*own.split(), "read_tmo_ms", "read")}
    assert "++mode 1" not in sim.told and sim.saved == before
    assert {address for address, _ in sim.heard} <= {22}
