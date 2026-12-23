"""What setup has asked, and one lock for each physical device.

``DeviceLocks`` keeps two callers off one device: setup asking it who it is, and a
worker opening it. A device is its USB path and its devnum, which the kernel gives anew
at each replug or power cycle, so nobody ever waits for another device.

``SetupRecord`` is ``setup-devices.json`` in the state folder, so it outlasts a restart.
It has one entry for each USB path, about the device that was asked there last. An entry
is about that device only while its IDs, serial and devnum are all the same: plugged in
again, it's a new device, and so it is once the computer has restarted, since the kernel
counts devices from the start again. The entry says ``asking`` from before the first byte
until it's known what came of it, whatever happens meanwhile, a crash included. Any entry
but ``found`` means that a USB instrument isn't asked again. A ``found`` one stands in for
asking: it's what that device said, and when (``answer``). A serial cable may be asked
through again whatever its entry says, and the entry is then the last try's.
"""

import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, model_validator

from beamfind.stores import PublishUncertain, write_json_atomic
from beamfind.transports.discovery import UsbDevice

log = logging.getLogger(__name__)

RECORD_FILE = "setup-devices.json"
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")  # another one after each start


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

    def busy(self, usb_path: str, devnum: int) -> bool:
        """Whether somebody has the device now."""
        with self._guard:
            lock = self._locks.get((usb_path, devnum))
        return lock is not None and lock.locked()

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
    """What came of asking ``device`` while the computer was on its ``boot``. ``driver``,
    ``reply`` and ``at`` are a found one's: the driver that knows it, its ``*IDN?`` reply
    as it was read and when that was, in seconds since the epoch. ``line`` has the line
    settings (``LINE_FIELDS``) that a serial port was asked with; its ``device`` is the
    cable. ``maker``, ``model`` and ``firmware`` are what one said that Beamfind
    can't use, without its serial."""

    device: UsbDevice
    boot: str
    outcome: Literal["asking", "unanswered", "not_usable", "found"]
    driver: str | None = None
    reply: str | None = None
    at: float | None = None
    line: dict[str, str | int] | None = None
    maker: str | None = None
    model: str | None = None
    firmware: str | None = None

    @model_validator(mode="after")
    def _found_is_whole(self) -> Self:
        if self.outcome == "found" and None in (self.driver, self.reply, self.at):
            raise ValueError("a found instrument has its driver, reply and time")
        return self


class _File(_Strict):
    version: Literal[1]
    devices: dict[str, Asked]  # by USB path


class SetupRecord:
    """Read and written whole each time, by setup's threads only: no worker, and so no
    turn-off, ever waits for it."""

    def __init__(self, state_dir: Path) -> None:
        self.path = state_dir / RECORD_FILE
        self._lock = threading.Lock()
        try:
            self._boot = BOOT_ID.read_text().strip()
        except OSError:  # not Linux: a replug is known by its devnum alone
            self._boot = ""

    def entry(self, device: UsbDevice, outcome: str, **more: Any) -> Asked:
        return Asked(device=device, boot=self._boot, outcome=outcome, **more)

    def bars(self, entry: Asked | None, device: UsbDevice) -> bool:
        """Whether ``entry`` says that ``device`` isn't asked again. Only two known boots
        that differ show that the computer has restarted."""
        if entry is None or entry.outcome == "found" or entry.device != device:
            return False
        return "" in (entry.boot, self._boot) or entry.boot == self._boot

    def read(self, device: UsbDevice) -> Asked | None:
        """The entry at ``device``'s USB path, which may be about another device
        (``bars``). It takes no lock, since the file is only ever replaced whole."""
        return self._read().get(device.usb_path)

    def answer(self, device: UsbDevice) -> Asked | None:
        """What ``device`` itself said since it was plugged in, or None. In doubt it's
        None, unlike ``bars``: it takes two known boots that are the same to show that the
        computer hasn't restarted since."""
        entry = self.read(device)
        if entry is None or (entry.outcome, entry.device) != ("found", device):
            return None
        return entry if self._boot and entry.boot == self._boot else None

    def begin(
        self,
        device: UsbDevice,
        still_there: Callable[[], object],
        *,
        again: bool = False,
    ) -> Asked | None:
        """Put ``asking`` on record for ``device``, synced, unless the entry there bars
        it. With ``again`` none does, as each try at a serial port has a yes of its own.
        Returns the entry that was there. ``still_there`` raises if the device has
        gone, so that a late call never takes the place of a newer device's entry. If ``asking`` can't be written and synced,
        what was there is put back, and OSError raised. RecordUnreadable, with nothing
        written, if the record can't be read."""
        with self._lock:
            before = self._read().get(device.usb_path)
            if not again and self.bars(before, device):
                return before
            still_there()
            try:
                self._write(device, self.entry(device, "asking"))
            except OSError:
                self._settle(device, before)
                raise
            return before

    def settle(self, device: UsbDevice, entry: Asked | None) -> None:
        """Put ``entry`` in place of ``device``'s ``asking``, or drop that for None. If
        another device was asked there since, its entry stays. OSError if it couldn't be
        written: ``asking`` stands."""
        with self._lock:
            self._settle(device, entry)

    def _settle(self, device: UsbDevice, entry: Asked | None) -> None:
        if self._read().get(device.usb_path) != self.entry(device, "asking"):
            return
        try:
            self._write(device, entry)
        except PublishUncertain as error:
            # It's there. What a power cut could bring back is ``asking``, which bars.
            log.warning("%s: %s", self.path, error)

    def _write(self, device: UsbDevice, entry: Asked | None) -> None:
        devices = self._read()
        devices.pop(device.usb_path, None)
        if entry is not None:
            devices[device.usb_path] = entry
        write_json_atomic(self.path, _File(version=1, devices=devices).model_dump())

    def _read(self) -> dict[str, Asked]:
        try:
            return _File.model_validate_json(self.path.read_bytes()).devices
        except FileNotFoundError:
            return {}
        except OSError as error:
            raise RecordUnreadable(error.strerror or str(error)) from error
        except ValueError as error:
            log.error("%s: %s", self.path, error)
            raise RecordUnreadable("it isn't what Beamfind writes there") from error
