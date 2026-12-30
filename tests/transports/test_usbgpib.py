"""The UsbGpib's link, on a simulated kernel port with a pretend adapter at its far end."""

import errno

import pytest

from beamfind.sim.kernel import SimKernelPort
from beamfind.sim.usbgpib import SimUsbGpib
from beamfind.transports.base import (
    AmbiguousIO,
    DeadlineExceeded,
    DeviceGone,
    NothingHeard,
    ReplyContract,
    ReplyKind,
    TransportError,
)
from beamfind.transports.usbgpib import UsbGpibTransport
from tests.conftest import FakeClock

REPLY = ReplyContract(ReplyKind.LINE, deadline_s=2.0)
OWN = ["!ver?", "!autoid?", "!addr 22", "!ver?"]


class Meter:
    """Answers each question with its number, ``delay_s`` after it came."""

    off, delay_s = False, 0.0

    def __init__(self, clock):
        self.clock, self.heard, self.out = clock, [], b""

    def hear(self, data, end):
        self.heard.append(data)
        self.out, self.at = b"%d\n" % len(self.heard), self.clock() + self.delay_s
        return 0

    def say(self, size, wait_s):
        after = max(0.0, self.at - self.clock()) if self.out else wait_s + 1
        if after > wait_s:
            return None
        said, self.out = self.out[:size], self.out[size:]
        return after, said, not self.out


def adapter(**how):
    clock = FakeClock(start=0)
    meter = Meter(clock.monotonic)
    # Another program has left the address of an instrument that was there before.
    sim = SimUsbGpib({22: meter}, clock=clock.monotonic, **how)
    sim.address = 9
    link = UsbGpibTransport(
        lambda: SimKernelPort(sim, clock.monotonic, clock.sleep),
        22,
        clock=clock.monotonic,
        sleep=clock.sleep,
    )
    return link, sim, meter, clock


@pytest.mark.parametrize(
    ("how", "refused"),
    [
        ({}, None),
        ({"abort_says": None}, None),
        (
            {"abort_says": errno.EAGAIN, "reset_s": 0.6},
            None,
        ),  # a status poll held it up
        ({"abort_says": errno.EPROTO}, "EPROTO"),
        ({"version": "V2.10"}, None),
        ({"version": "V2.4"}, "firmware V2.4"),
        ({"version": "?"}, "didn't give its firmware's version"),
        ({"autoid": "slow"}, "has AutoID on"),
    ],
)
def test_opening_sends_the_adapter_only_what_is_listed(how, refused):
    link, sim, meter, clock = adapter()
    for name, value in how.items():
        setattr(sim, name, value)
    if refused is None:
        for _ in range(2):  # again after a fault
            link.open()
            link.send("A?", clock.monotonic() + 10)
            link.receive(REPLY, clock.monotonic() + 10)
            link.close()
        assert {address for address, _ in sim.heard} == {22}
        assert sim.told[-5:] == [*OWN, "!ver?"]
    else:
        with pytest.raises(TransportError, match=refused):
            link.open()
        assert not meter.heard and link.opening_clear.error is not None
    assert {*sim.told} <= {*OWN} and not sim.clears


@pytest.mark.parametrize(
    ("how", "phase"),
    [
        ({"deaf_until": 20.0}, "write"),
        ({"deaf_until": 5.0}, None),  # busy for a moment
        ({"cuts": b"A?"}, "write"),
        ({"cuts": b"!ver?"}, "write"),
        ({"delay_s": 60.0}, "read"),
    ],
)
def test_what_was_given_up_never_comes_later(how, phase):
    link, sim, meter, clock = adapter()
    link.open()
    clock.sleep(4 - clock.monotonic())
    for name, value in how.items():
        setattr(meter if name == "delay_s" else sim, name, value)

    def ask():
        link.send("A?", clock.monotonic() + 10)
        return link.receive(REPLY, clock.monotonic() + 10)

    with pytest.raises(DeadlineExceeded):
        link.send("A?", clock.monotonic() + 0.05)
    assert not meter.heard
    if phase is None:
        assert ask() == b"1"
        return
    with pytest.raises(AmbiguousIO) as lost:
        ask()
    assert lost.value.phase == phase and link.poisoned
    link.close()
    before = len(meter.heard)
    assert before == (0 if "deaf_until" in how else 1)
    clock.sleep(100)
    sim._work()
    assert (
        len(meter.heard) == before
    )  # as a relay would close long after it was given up
    sim.unplugged, sim.connection, meter.delay_s = False, 1, 0.0
    link.open()
    assert ask() == b"%d" % (before + 1)  # and no old reply for the new one
    with pytest.raises(NothingHeard):
        link.listen(REPLY, clock.monotonic() + 10)
    meter.out, meter.at = b"7\n", clock.monotonic() + 1
    assert link.listen(REPLY, clock.monotonic() + 10) == b"7"
    assert ask() == b"%d" % (before + 2)
    for clear in (link.clear, link.clear_for_stop, link.read_stb):
        with pytest.raises(TransportError, match="nothing was sent"):
            clear(clock.monotonic() + 10)
    assert not sim.clears


def test_a_long_reply_comes_whole_or_not_at_all():
    link, sim, meter, clock = adapter()
    whole = bytes(range(256)) * 20
    block = ReplyContract(ReplyKind.BLOCK, deadline_s=5.0)
    link.open()
    link.send("CURV?", clock.monotonic() + 10)
    meter.out = b"#45120" + whole
    assert link.receive(block, clock.monotonic() + 10) == whole
    link.send("CURV?", clock.monotonic() + 10)
    meter.out, say = b"#45120" + whole, meter.say
    # The adapter's own status poll in the middle ends it, and the rest never comes.
    meter.say = lambda size, wait_s: (
        say(size, wait_s) if len(meter.out) > 3000 else None
    )
    with pytest.raises(AmbiguousIO):
        link.receive(block, clock.monotonic() + 10)
    sim.unplugged = True
    link.close()
    with pytest.raises(DeviceGone):
        link.open()
