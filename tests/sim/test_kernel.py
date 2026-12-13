"""SimKernelPort's optional device hook for a discarded late reply.

The kernel throws away a reply that answers a read which timed out (it carries an
old bTag), and on the scope that left the link hung (bench, 2026-12-13 13:36Z). A
simulated device that wants to know defines ``on_stale_discarded()``; one that
doesn't, such as Sim2230 or ScriptedDevice, sees exactly what it saw before.
"""

import pytest
from conftest import FakeClock, ScriptedDevice

from beamfind.sim.kernel import SimKernelPort


class HookedDevice(ScriptedDevice):
    """A ScriptedDevice that counts the late transfers its port threw away."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.discarded = 0

    def on_stale_discarded(self) -> None:
        self.discarded += 1


def test_discarding_a_late_reply_calls_the_device_hook():
    clock = FakeClock()
    dev = HookedDevice({b"MEAS?\n": [(b"1.5\n", True, 0.6)]}, clock=clock.monotonic)
    port = SimKernelPort(dev, clock=clock.monotonic)
    port.write(b"MEAS?\n")
    with pytest.raises(TimeoutError):
        port.read(100)  # the reply is still coming: it will be late
    assert dev.discarded == 0  # a timeout isn't a discard
    clock.sleep(1.0)
    assert port.read(100) == b""  # the late reply, thrown away
    assert dev.discarded == 1


def test_the_hook_runs_for_each_discarded_transfer():
    # A late reply of two transfers costs a read each, and each is a discard.
    clock = FakeClock()
    dev = HookedDevice(
        {b"SET?\n": [(b"*RST;", False, 0.6), (b"x\n", True, 0.6)]},
        clock=clock.monotonic,
    )
    port = SimKernelPort(dev, clock=clock.monotonic)
    port.write(b"SET?\n")
    with pytest.raises(TimeoutError):
        port.read(100)
    clock.sleep(1.0)
    assert port.read(100) == b""
    assert port.read(100) == b""
    assert dev.discarded == 2


def test_a_reply_read_in_time_is_not_a_discard():
    clock = FakeClock()
    dev = HookedDevice({b"*IDN?\n": [(b"ok\n", True, 0.2)]}, clock=clock.monotonic)
    port = SimKernelPort(dev, clock=clock.monotonic, sleep=clock.sleep)
    port.write(b"*IDN?\n")
    assert port.read(100) == b"ok\n"  # waited for it
    assert dev.discarded == 0


def test_a_device_without_the_hook_is_unchanged():
    clock = FakeClock()
    dev = ScriptedDevice({b"MEAS?\n": [(b"1.5\n", True, 0.6)]}, clock=clock.monotonic)
    assert not hasattr(dev, "on_stale_discarded")
    port = SimKernelPort(dev, clock=clock.monotonic)
    port.write(b"MEAS?\n")
    with pytest.raises(TimeoutError):
        port.read(100)
    clock.sleep(1.0)
    assert port.read(100) == b""
    assert not dev.stalled  # the discard alone doesn't wedge it
