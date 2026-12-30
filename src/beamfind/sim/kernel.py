"""The kernel's usbtmc driver, simulated: what one descriptor sees (Design 15).

``SimKernelPort`` stands in for ``FdKernelPort`` around a simulated device, so tests
exercise the transport's real logic. What it models, and what it doesn't:

- **One request per read():** each ``read(size)`` returns up to ``size`` bytes of one
  device transfer, and ``transfer_attributes()`` then gives that transfer's EOM bit. A
  reply the device sends as one transfer comes back in one read, however long; one it
  splits needs a read per transfer. (The kernel's 4 KiB bulk buffer is internal: it
  collects a whole transfer in one call.)
  - The request carries the size (REQUEST_DEV_DEP_MSG_IN's TransferSize). A device
    may define ``on_read_request(size)``, and the port then calls it at the start of
    each read, before it waits, so a device that paces a long reply knows how big a
    transfer the read is waiting for.
- **Raw bulk-IN:** ``request_read(size)`` sends only a request. ``read_raw(size)``
  waits for a transfer the device has already been asked for. Only a device
  with ``raw_transfer(size)`` models this endpoint.
  A timeout adds no request and leaves the ordinary read's attributes alone.
- **The 2230's wedge:** a read with no reply ready or coming calls
  ``device.on_unanswered_read()`` and raises TimeoutError. A write while the device is
  stalled raises BrokenPipeError until ``clear()``. That is the 2230's behaviour on
  the bench, not a rule for every device.
  - A device may define ``bulk_out_fault()``, and the port then asks it how each
    write fares instead of reading ``stalled``: None delivers the message,
    ``errno.EPIPE`` fails it at once (a stalled endpoint), and ``errno.ETIMEDOUT``
    fails it with TimeoutError after the descriptor's timeout, as when the device
    never accepts the transfer (the scope's hung link, where the kernel logged
    "Unable to send data, error -110"). A failed write delivers nothing.
- **Late replies:** a read that times out while a reply is still coming leaves that
  reply stale. The next read consumes it and returns ``b""``, as the kernel does with
  a reply carrying an old tag. A stale reply of several transfers costs a read each.
  - A device may define ``on_stale_discarded()``, and the port then calls it for
    each transfer of a late reply it throws away (the scope hung at that point on
    the bench). A device without it, such as the 2230's, sees nothing.
  - The kernel keeps tags per device (``usbtmc_device_data``), and opening or closing
    a descriptor never drains bulk-IN. So the stale reply is the device's, shared by
    every port around it, and survives a reopen. Only a successful ``clear()`` drops
    it, or a replug.
  - A device that declares ``tracks_request_tags`` already discards mismatches
    in ``next_transfer``. Its late transfer can also be collected by a raw read,
    so the port mustn't mark the next ordinary transfer stale as well.
  - A device whose ``clear()`` returns False did nothing, so a late reply stays late.
    A device may define ``on_open()``, and each new port then calls it. True means that
    the device dropped its unread replies, the late one included.
- **Timeouts:** each port keeps its own, from ``set_timeout``; it starts at the
  kernel's 5000 ms.
  - Given a ``sleep``, a read waits as the kernel's does. It sleeps in steps of up
    to 10 ms while a reply is coming, until it is ready or the timeout has passed.
    An unanswered read sleeps the whole timeout before it gives up.
  - Without a ``sleep``, a read waits for nothing: a reply still coming times it out
    at once.
- **MSG_IN_ATTR** changes only when a read returns a transfer. A read that times out,
  or returns ``b""`` for a late reply, leaves the previous value, as the kernel's
  does. The kernel also sets it from a header whose transfer it then refuses as too
  long, or fails to read to the end; the simulator produces neither.
- **Unplugging:** while ``device.gone`` is set, constructing a port and every call on
  one but ``close()`` raise DeviceGone, as ENODEV does. The flag lives on the device,
  so it holds across the fresh port each open creates. ``close()`` always works, as
  closing a dead node does.
- **A replug is a new device.** The device counts its USB connections in
  ``device.connection``. A new value means it was unplugged or power-cycled and has
  re-enumerated, as the kernel sees it.
  - The kernel then builds a fresh ``usbtmc_device_data``, so the next port starts
    with no late reply.
  - A port opened on an earlier connection stays dead: it keeps raising DeviceGone
    after the device is back, as a descriptor on the old node does. Only a new port
    works.

Not modelled: the 12-byte header, ``bTag`` values, and ``io_mutex`` (one worker thread
per device never issues ioctls on a descriptor concurrently).
"""

import errno
import struct
import time
import weakref
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from beamfind.transports.base import DeviceGone
from beamfind.transports.usbtmc import EOM, MIN_TIMEOUT_MS, KernelPort, RawReadTimeout

DEFAULT_TIMEOUT_MS = 5000  # USBTMC_TIMEOUT: every descriptor starts with it
_WAIT_STEP_S = 0.01  # how often a waiting read looks for its reply


class SimDevice(Protocol):
    """A simulated instrument, as the simulated kernel port drives it.

    Optional, so not declared here (the module docstring says when the port calls
    them): ``on_stale_discarded()``, called when the port throws away a transfer of
    a late reply; ``bulk_out_fault() -> int | None``, asked how each write fares;
    ``on_read_request(size)``, told each read's size before it waits, and
    ``on_read_wait(seconds)``, how long that will be; ``on_open() -> bool``, called by each
    new port; and ``abort()`` and ``pulse()``, which only a UsbGpib gets."""

    gone: bool  # unplugged; tests set it, and clear it to plug the device back in
    # Wedged: the port's writes fail with EPIPE until clear(), unless the device
    # defines bulk_out_fault().
    stalled: bool
    # Counts USB connections: the device adds one each time it is unplugged or
    # power-cycled, and drops whatever it had queued for the host with it.
    connection: int

    def handle(self, message: bytes) -> None:
        """Take one message, exactly as written (LF included)."""
        ...

    def next_transfer(self, max_len: int) -> tuple[bytes, bool] | None:
        """The next transfer of a ready reply, at most ``max_len`` bytes, with its
        EOM bit; None when no reply is ready."""
        ...

    def reply_pending(self) -> bool:
        """A reply is coming, but isn't ready yet."""
        ...

    def on_unanswered_read(self) -> None:
        """A read found no reply ready or coming."""
        ...

    def clear(self) -> bool | None:
        """USBTMC INITIATE_CLEAR: drop pending output and recover from a stall. False
        means that it did neither."""
        ...

    def stb(self) -> int:
        """The status byte now; MAV (bit 4) while a reply is ready."""
        ...


@dataclass
class _DeviceData:
    """What the kernel keeps per device (``usbtmc_device_data``), not per descriptor:
    shared by every port around one device on one USB connection, and kept across
    reopens. A replug brings a fresh one."""

    connection: int  # the device's connection this belongs to
    stale: bool = False  # the device's next transfer answers a read that timed out


# Keyed by id(), so a device needn't be hashable, only weakly referenceable (as any
# ordinary class is); an entry goes when its device does.
_device_data: dict[int, _DeviceData] = {}


def _data_for(device: SimDevice) -> _DeviceData:
    key = id(device)
    data = _device_data.get(key)
    if data is None:
        weakref.finalize(device, _device_data.pop, key, None)
    if data is None or data.connection != device.connection:
        data = _device_data[key] = _DeviceData(device.connection)
    return data


class SimKernelPort(KernelPort):
    """A simulated usbtmc descriptor around ``device``.

    ``clock`` is the clock the device measures its replies on; tests pass both the
    same one. Given ``sleep`` (which must advance ``clock``), reads block as the
    kernel's do, up to ``timeout_ms``; without it they never wait. For tests:
    - ``read_calls``, ``write_calls``, ``stb_calls`` and ``clear_calls`` count calls
      made, including those that raised;
    - ``writes`` holds the bytes each write delivered to the device;
    - ``ioctl_buffers`` holds the packed argument of each ioctl that passes one in,
      as FdKernelPort packs it (here only SET_TIMEOUT's);
    - faults: ``short_write_next`` (the next write delivers only that many bytes) and
      ``fail_attributes_next`` (the next ``transfer_attributes()`` raises OSError).
    """

    def __init__(
        self,
        device: SimDevice,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self.device = device
        self._tracks_tags = getattr(device, "tracks_request_tags", False)
        self.clock = clock
        self.sleep = sleep
        self.timeout_ms = DEFAULT_TIMEOUT_MS
        self.read_calls = 0
        self.write_calls = 0
        self.stb_calls = 0
        self.clear_calls = 0
        self.writes: list[bytes] = []
        self.ioctl_buffers: list[bytes] = []
        self.short_write_next: int | None = None
        self.fail_attributes_next = False
        self._attributes = 0  # the last transfer's bmTransferAttributes
        self._closed = False
        if device.gone:
            raise DeviceGone("the simulated device is unplugged (ENODEV)")
        self._data = _data_for(device)
        opened = getattr(device, "on_open", None)
        if opened is not None and opened():
            self._data.stale = False

    def write(self, data: bytes) -> int:
        self.write_calls += 1
        self._check()
        fault = getattr(self.device, "bulk_out_fault", None)
        if fault is not None:
            code = fault()
        else:
            code = errno.EPIPE if self.device.stalled else None
        if code == errno.ETIMEDOUT:
            self._sleep_until(self.clock() + self.timeout_ms / 1000)
            raise TimeoutError(errno.ETIMEDOUT, "the bulk-OUT transfer timed out")
        if code == errno.EPIPE:
            raise BrokenPipeError(errno.EPIPE, "bulk-OUT endpoint stalled")
        if code is not None:
            raise ValueError(f"bulk_out_fault() gave {code}, not EPIPE or ETIMEDOUT")
        size = len(data)
        if self.short_write_next is not None:
            size = min(size, self.short_write_next)
            self.short_write_next = None
        delivered = bytes(data[:size])
        self.writes.append(delivered)
        self.device.handle(delivered)
        return size

    def read(self, size: int) -> bytes:
        self.read_calls += 1
        self._check()
        if (waits := getattr(self.device, "on_read_wait", None)) is not None:
            waits(self.timeout_ms / 1000)
        requested = getattr(self.device, "on_read_request", None)
        if requested is not None:
            requested(size)
        end = self.clock() + self.timeout_ms / 1000
        self._wait_while_coming(end)
        self._check()  # it can be unplugged, or power-cycled, during a wait
        transfer = self.device.next_transfer(size)
        if transfer is not None:
            data, eom = transfer
            if not data and self._tracks_tags:
                return b""  # discarded by the device, leave MSG_IN_ATTR alone
            if self._data.stale:
                self._data.stale = not eom
                discarded = getattr(self.device, "on_stale_discarded", None)
                if discarded is not None:
                    discarded()
                return b""
            self._attributes = EOM if eom else 0
            return data
        if self.device.reply_pending():
            self._data.stale = not self._tracks_tags
            raise TimeoutError(errno.ETIMEDOUT, "the reply didn't come in time")
        self._data.stale = False
        self._sleep_until(end)
        self._check()
        self.device.on_unanswered_read()
        raise TimeoutError(errno.ETIMEDOUT, "no reply")

    def request_read(self, size: int) -> None:
        self._check()
        requested = getattr(self.device, "on_read_request", None)
        if requested is None or not self._tracks_tags:
            raise OSError(errno.ENOTSUP, "device does not track read requests")
        requested(size)

    def read_raw(self, size: int) -> tuple[bytes, bool]:
        self._check()
        collect = getattr(self.device, "raw_transfer", None)
        if collect is None:
            raise OSError(errno.ENOTSUP, "device has no raw bulk-IN endpoint")
        end = self.clock() + self.timeout_ms / 1000
        self._wait_while_coming(end)
        self._check()
        transfer = collect(size)
        if transfer is not None:
            return transfer
        self._sleep_until(end)
        self._check()
        raise RawReadTimeout(errno.ETIMEDOUT, "no bulk-IN data")

    def transfer_attributes(self) -> int:
        self._check()
        if self.fail_attributes_next:
            self.fail_attributes_next = False
            raise OSError(errno.EIO, "MSG_IN_ATTR failed")
        return self._attributes

    def set_timeout(self, ms: int) -> None:
        self._check()
        if ms < MIN_TIMEOUT_MS:
            raise ValueError(f"timeout {ms} ms is below the kernel's {MIN_TIMEOUT_MS}")
        self.ioctl_buffers.append(struct.pack("I", ms))
        self.timeout_ms = ms

    def read_stb(self) -> int:
        self.stb_calls += 1
        self._check()
        return self.device.stb()

    def clear(self) -> None:
        self.clear_calls += 1
        self._check()
        if self.device.clear() is not False:
            self._data.stale = False

    def abort(self) -> None:
        """As Linux does it: an error can come back though the device did as asked."""
        self._check()
        if (code := self.device.abort()) is not None:  # type: ignore[attr-defined]
            raise OSError(code, "INITIATE_ABORT_BULK_IN")

    def pulse(self) -> None:
        self._check()
        self.device.pulse()  # type: ignore[attr-defined]

    def close(self) -> None:
        self._closed = True

    def _wait_while_coming(self, end: float) -> None:
        if self.sleep is None:
            return
        while self.device.reply_pending():
            remaining = end - self.clock()
            if remaining <= 0:
                return
            self.sleep(min(_WAIT_STEP_S, remaining))

    def _sleep_until(self, end: float) -> None:
        if self.sleep is not None and (remaining := end - self.clock()) > 0:
            self.sleep(remaining)

    def _check(self) -> None:
        if self._closed:
            raise OSError(errno.EBADF, "the port is closed")
        if self.device.gone:
            raise DeviceGone("the simulated device is unplugged (ENODEV)")
        if self.device.connection != self._data.connection:
            raise DeviceGone("the simulated device was replugged since (ENODEV)")
