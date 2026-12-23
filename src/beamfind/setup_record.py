"""What setup has asked, and one lock for each physical device.

``DeviceLocks`` keeps two callers off one device: setup asking it who it is, and a
worker opening it. A device is its USB path and its devnum, which the kernel gives anew
at each replug or power cycle, so nobody ever waits for another device.

``SetupRecord`` is ``setup-devices.json`` in the state folder, so it outlasts a restart.
It has one entry for each USB path, about the device that was asked there last. An entry
is about that device only while its IDs, serial and devnum are all the same: plugged in
again, it's a new device. The entry says ``unanswered`` from before the first byte until
a full answer is in, whatever happens meanwhile, a crash included. That and ``refused``
mean the device isn't asked again.
"""

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from beamfind.stores import write_json_atomic
from beamfind.transports.discovery import UsbDevice

RECORD_FILE = "setup-devices.json"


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


class RecordUnreadable(Exception):
    """The record is there and can't be read, so what it says isn't known."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class Asked(_Strict):
    """What came of asking ``device``. ``driver`` and ``reply`` are a found one's: the
    driver that knows it and its ``*IDN?`` reply as it was read."""

    device: UsbDevice
    outcome: Literal["unanswered", "refused", "found"]
    driver: str | None = None
    reply: str | None = None


class _File(_Strict):
    version: Literal[1] = 1
    devices: dict[str, Asked] = {}  # by USB path


class SetupRecord:
    """Read and written whole each time, by setup's threads only: no worker, and so no
    turn-off, ever waits for it."""

    def __init__(self, state_dir: Path) -> None:
        self.path = state_dir / RECORD_FILE
        self._lock = threading.Lock()

    def about(self, device: UsbDevice) -> Asked | None:
        """The entry about ``device``, or None. RecordUnreadable if that isn't known."""
        with self._lock:
            entry = self._read().devices.get(device.usb_path)
        return entry if entry is not None and entry.device == device else None

    def replace(self, usb_path: str, entry: Asked | None) -> None:
        """Put ``entry`` in place of the one for ``usb_path``, or drop that. The file is
        synced before this returns. OSError or RecordUnreadable if it couldn't be."""
        with self._lock:
            devices = dict(self._read().devices)
            devices.pop(usb_path, None)
            if entry is not None:
                devices[usb_path] = entry
            write_json_atomic(self.path, _File(devices=devices).model_dump())

    def _read(self) -> _File:
        try:
            return _File.model_validate_json(self.path.read_bytes())
        except FileNotFoundError:
            return _File()
        except (OSError, ValueError) as error:
            raise RecordUnreadable(f"{type(error).__name__}: {error}") from error
