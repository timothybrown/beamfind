"""One lock for each physical device, which keeps two callers off it: setup asking it who
it is, and a worker opening it. A device is its USB path and its devnum, which the kernel
gives anew at each replug or power cycle, so nobody ever waits for another device.
"""

import threading
from collections.abc import Iterator
from contextlib import contextmanager


class DeviceLocks:
    """By USB path and devnum."""

    def __init__(self) -> None:
        self._guard = threading.Lock()  # held for a look-up only, never across I/O
        self._locks: dict[tuple[str, int], threading.Lock] = {}
        self._opened: dict[str, tuple[str, int]] = {}

    @contextmanager
    def held(
        self, usb_path: str, devnum: int, *, unit: str | None = None
    ) -> Iterator[None]:
        """Wait for the device and keep it. ``unit`` is the worker's that opens it."""
        key = (usb_path, devnum)
        with self._guard:
            lock = self._locks.setdefault(key, threading.Lock())
        with lock:
            if unit is not None:
                with self._guard:
                    self._opened[unit] = key
            yield

    def opened_by(self, usb_path: str, devnum: int) -> str | None:
        """The unit whose worker opened the device last of all it opened, if any."""
        key = (usb_path, devnum)
        with self._guard:
            return next((unit for unit, at in self._opened.items() if at == key), None)
