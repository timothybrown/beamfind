"""A simulated device's USB link, for the worker's recovery in simulate mode.

On the lab machine the worker reaches a unit's USB device through ``SysfsUsb``: it
finds the device, reads the device on a USB path, sees whether its usbtmc node is
there, re-authorizes it, and finishes a re-authorization the last run left half
done. ``SimUsb`` gives it the same five calls for one simulated device, so a
simulated unit that leaves a quarantine by re-enumeration (the scope) can recover
in simulate mode. It never reads or writes the real ``/sys``: it reads only the
simulated device.

What it models, and how:

- **The device** sits at one USB path (``SIM_USB_PATH``) with the vendor ID, the
  product ID and the USB serial it is given (the unit's driver and bench file), and
  a devnum. It is absent while the simulated device is unplugged (``gone``), and
  then has no node either.
- **A new devnum** whenever the simulated device has started a USB connection the
  seam didn't start itself: a replug or a power cycle. The simulated device counts
  its connections (``connection``), and the seam compares that count with the one
  it last accounted for each time it is asked.
- **Re-authorizing** (``reauthorize``) checks that the device is still the one the
  worker found, pauses ``REAUTHORIZE_PAUSE_S`` on the worker's sleep, checks again,
  and then calls the simulated device's own ``reauthorize`` with the identity it
  checked: a new connection, on the same USB path and devnum, as the kernel keeps
  them. A device that changed meanwhile is refused, and nothing is re-authorized.
- **Authorizing** again at start-up (``authorize``) checks the same identity and
  does nothing more: the simulated device is never left deauthorized. The worker
  doesn't call it: it says it is simulated (``simulated``), so a re-authorization
  the journal shows half done, which names a real device, is left for the real
  service.
- **The kernel log:** a simulated device has none (``kernel_lines``), and a fault's
  report says so.

Its assumptions are in ``SIM_ASSUMPTIONS``, each saying whether the bench has
settled it.
"""

import threading
from collections.abc import Callable, Iterable
from dataclasses import asdict
from typing import Protocol

from beamfind.transports.discovery import (
    REAUTHORIZE_PAUSE_S,
    DiscoveryError,
    UsbDevice,
    serial_matches,
)

SIM_USB_PATH = "1-1"  # where the simulated device sits
FIRST_DEVNUM = 2  # its devnum when the seam is made (1 is the root hub's)
NO_KERNEL_LOG = "a simulated device has no kernel log"

SIM_ASSUMPTIONS: list[str] = [
    (
        "Where it sits: the simulated device is at USB path 1-1, with the driver's"
        " vendor ID, the product ID of its model's row and the bench file's USB"
        " serial. Not yet settled on the bench."
    ),
    (
        "Re-authorizing: after the pause the device is back at once, as a new"
        " connection on the same USB path and devnum, with its usbtmc node. That a"
        " re-authorization keeps the path and devnum is from the kernel's sysfs"
        " code; that the scope comes back as a new connection was seen each time it"
        " was tried; the node's return at once is the sim's, where the kernel's"
        " comes a moment after the 1 is written. Not yet settled on the bench."
    ),
    (
        "Replugs and power cycles: each gives the device the next devnum, on the"
        " same USB path. Not yet settled on the bench."
    ),
]


class _Reauthorizable(Protocol):
    """A simulated device as the seam reads it: ``gone`` and ``connection`` (as
    every simulated device has, ``SimDevice``), and, to be re-authorized, a
    ``reauthorize(identity)`` of its own."""

    gone: bool
    connection: int


def kernel_lines(usb_path: str, since_epoch: float) -> list[str]:
    """The worker's kernel log for a simulated unit: one line saying there is
    none. Nothing is read."""
    return [NO_KERNEL_LOG]


class SimUsb:
    """The worker's USB access (``SysfsUsb``'s calls) for one simulated device. See
    the module docstring."""

    # A simulated device's link: a re-authorization an earlier run left half done
    # names a real device, so the worker leaves it for the real service.
    simulated = True

    def __init__(
        self,
        device: _Reauthorizable,
        *,
        vid: str,
        pid: str,
        usb_serial: str,
        usb_path: str = SIM_USB_PATH,
    ) -> None:
        self.device = device
        self.vid = vid
        self.pid = pid
        self.serial = usb_serial.strip()  # as sysfs would give it
        self.usb_path = usb_path
        self._lock = threading.Lock()
        self._devnum = FIRST_DEVNUM
        self._seen = device.connection  # the connection last accounted for

    @property
    def current(self) -> UsbDevice | None:
        """The device as the kernel would list it now; None while unplugged."""
        with self._lock:
            return self._current()

    def find(self, vid: str, pids: Iterable[str], usb_serial: str) -> UsbDevice | None:
        """The device, if it has this vendor ID, one of these product IDs and this
        serial (compared as ``find_usb_device`` compares them); otherwise None."""
        device = self.current
        if device is None:
            return None
        wanted = {pid.strip().lower() for pid in pids}
        if (
            device.vid.lower() == vid.strip().lower()
            and device.pid.lower() in wanted
            and serial_matches(device.serial, usb_serial)
        ):
            return device
        return None

    def device_at(self, usb_path: str) -> UsbDevice | None:
        """The device on ``usb_path`` now, or None if there's none."""
        device = self.current
        return device if device is not None and device.usb_path == usb_path else None

    def has_node(self, device: UsbDevice) -> bool:
        """Whether ``device`` is still there (the same path and devnum) with its
        usbtmc node: always, while it is plugged in."""
        return self.current == device

    def reauthorize(self, device: UsbDevice, *, sleep: Callable[[float], None]) -> None:
        """Re-authorize ``device``: check it, pause, check it again, then reset its
        link through the simulated device's ``reauthorize``, keeping its devnum.
        DiscoveryError, with nothing re-authorized, if it isn't ``device`` before
        or after the pause, or the simulated device can't be re-authorized."""
        reset = getattr(self.device, "reauthorize", None)
        if reset is None:
            raise DiscoveryError(
                f"refused to re-authorize {device.usb_path}: the simulated device"
                " can't be re-authorized; nothing was written"
            )
        problem = self._not(device)
        if problem is not None:
            raise DiscoveryError(
                f"refused to re-authorize {device.usb_path}: {problem}; nothing was"
                " written"
            )
        sleep(REAUTHORIZE_PAUSE_S)
        with self._lock:
            now = self._current()
            if now != device:
                raise DiscoveryError(
                    f"{device.usb_path} changed during the pause: {_why(device, now)};"
                    " it wasn't re-authorized"
                )
            reset(asdict(device))
            self._seen = self.device.connection  # the seam's own: the devnum stays

    def authorize(self, device: UsbDevice) -> None:
        """Finish a re-authorization an earlier run left half done: the identity
        check, and nothing more, since a simulated device is never left
        deauthorized. DiscoveryError, with nothing done, if it isn't ``device``."""
        problem = self._not(device)
        if problem is not None:
            raise DiscoveryError(
                f"refused to authorize {device.usb_path}: {problem}; nothing was"
                " written"
            )

    def _current(self) -> UsbDevice | None:
        """With the lock held: the device now, counting a connection the seam
        didn't start as a new devnum."""
        if self.device.gone:
            return None
        if self.device.connection != self._seen:
            self._seen = self.device.connection
            self._devnum += 1
        return UsbDevice(
            usb_path=self.usb_path,
            vid=self.vid,
            pid=self.pid,
            serial=self.serial,
            devnum=self._devnum,
        )

    def _not(self, device: UsbDevice) -> str | None:
        """Why the device now isn't ``device``, or None if it is."""
        now = self.current
        return None if now == device else _why(device, now)


def _why(device: UsbDevice, now: UsbDevice | None) -> str:
    if now is None:
        return "no device is there now"
    if now.usb_path != device.usb_path:
        return f"the device is at {now.usb_path}, not {device.usb_path}"
    return f"the device there is now devnum {now.devnum}, not {device.devnum}"
