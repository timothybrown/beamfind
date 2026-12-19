"""SimKernelPort's optional device hooks.

- The kernel throws away a reply that answers a read which timed out (it carries an
  old bTag), and on the scope that left the link hung (bench, 2026-12-13 13:36Z). A
  simulated device that wants to know defines ``on_stale_discarded()``.
- A hung scope took one more write, then let every write time out (``Unable to send
  data, error -110``, bench 2026-12-13 13:10Z and 13:36Z), where the 2230's
  endpoint stalled (EPIPE). A device that fails writes its own way defines
  ``bulk_out_fault()``.
- A read asks the device for a transfer of up to so many bytes (USBTMC's
  REQUEST_DEV_DEP_MSG_IN carries the size). A device that paces its replies, as the
  scope sends a waveform, defines ``on_read_request(size)`` to hear it.

A device that defines none of them, such as Sim2230 or ScriptedDevice, sees exactly
what it saw before.
"""

import errno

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


class FaultyDevice(ScriptedDevice):
    """A ScriptedDevice whose writes fare as ``faults`` says, one errno (or None)
    per write, in turn."""

    def __init__(self, faults: list[int | None], *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.faults = faults

    def bulk_out_fault(self) -> int | None:
        return self.faults.pop(0)


def test_a_write_the_device_times_out_takes_the_timeout_and_delivers_nothing():
    clock = FakeClock()
    dev = FaultyDevice([errno.ETIMEDOUT], {}, clock=clock.monotonic)
    port = SimKernelPort(dev, clock=clock.monotonic, sleep=clock.sleep)
    port.set_timeout(2000)
    start = clock.monotonic()
    with pytest.raises(TimeoutError) as raised:
        port.write(b"*IDN?\n")
    assert raised.value.errno == errno.ETIMEDOUT
    assert clock.monotonic() - start == pytest.approx(2.0)
    assert dev.received == [] and port.writes == []


def test_a_write_the_device_stalls_fails_at_once():
    clock = FakeClock()
    dev = FaultyDevice([errno.EPIPE], {}, clock=clock.monotonic)
    port = SimKernelPort(dev, clock=clock.monotonic, sleep=clock.sleep)
    start = clock.monotonic()
    with pytest.raises(BrokenPipeError):
        port.write(b"*IDN?\n")
    assert clock.monotonic() == start
    assert dev.received == []


def test_the_fault_hook_decides_instead_of_stalled():
    # A device with the hook is asked, not read for stalled: here it is stalled, yet
    # takes the write.
    clock = FakeClock()
    dev = FaultyDevice([None], {}, clock=clock.monotonic)
    dev.stalled = True
    port = SimKernelPort(dev, clock=clock.monotonic, sleep=clock.sleep)
    assert port.write(b"*IDN?\n") == 6
    assert dev.received == [b"*IDN?\n"]


def test_a_stalled_device_without_the_fault_hook_still_fails_with_epipe():
    clock = FakeClock()
    dev = ScriptedDevice({}, clock=clock.monotonic)
    assert not hasattr(dev, "bulk_out_fault")
    dev.stalled = True
    port = SimKernelPort(dev, clock=clock.monotonic, sleep=clock.sleep)
    with pytest.raises(BrokenPipeError):
        port.write(b"*IDN?\n")


class SizedDevice(ScriptedDevice):
    """A ScriptedDevice that notes the size each read asks for, and whether its reply
    was still coming then."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.requests: list[tuple[int, bool]] = []

    def on_read_request(self, size: int) -> None:
        self.requests.append((size, self.reply_pending()))


def test_each_read_tells_the_device_its_size_before_waiting():
    clock = FakeClock()
    dev = SizedDevice({b"WAVF?\n": [(b"abcdef\n", True, 0.5)]}, clock=clock.monotonic)
    port = SimKernelPort(dev, clock=clock.monotonic, sleep=clock.sleep)
    port.write(b"WAVF?\n")
    assert port.read(4) == b"abcd"
    assert port.read(100) == b"ef\n"
    assert dev.requests == [(4, True), (100, False)]


def test_a_read_that_times_out_or_finds_nothing_still_tells_its_size():
    clock = FakeClock()
    dev = SizedDevice({}, clock=clock.monotonic)
    port = SimKernelPort(dev, clock=clock.monotonic, sleep=clock.sleep)
    port.set_timeout(100)
    with pytest.raises(TimeoutError):
        port.read(64)
    assert dev.requests == [(64, False)]
