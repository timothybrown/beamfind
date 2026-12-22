"""Finding USBTMC instruments in sysfs, and opening them (Design 5.1, 5.2).

Device numbers change when devices re-enumerate, so an instrument is found by its
USB VID:PID and serial number every time it is opened, never by a remembered
``/dev/usbtmcN``. A driver may serve several product IDs, so one search covers them
all. The kernel lays sysfs out like this, for the 2230 on hub port 4::

    class/usbmisc/usbtmc1                  -> a link to the class device below
    devices/.../usb1/1-8/1-8.4/            the USB device: idVendor, idProduct, serial
    devices/.../usb1/1-8/1-8.4/1-8.4:1.0/  its interface: usb488_*, ep_*
        usbmisc/usbtmc1/device             -> ../../../1-8.4:1.0

Instruments are matched on VID:PID and serial only. Only ``list_usbtmc`` reads
the optional product string for display.

The ``1-8.4`` in those names is the device's USB path. Kernel log lines name it, so
``is_on_path`` and ``is_hub_line`` pick out the lines about one instrument and its
hub.

**USB devices and re-authorizing them** (the scope's recovery after a hang).
``find_usb_device`` finds the USB device itself under ``bus/usb/devices/``, with its
``devnum``, whether or not its usbtmc node is there. Writing 0 then 1 to its
``authorized`` file (``reauthorize``) makes the kernel remove the device's
configuration and set it again: its interfaces, and with them its usbtmc node, are
removed and re-created, while the device keeps its devnum and sysfs path
(``authorized_store`` in ``drivers/usb/core/sysfs.c`` calls ``usb_deauthorize_device``
or ``usb_authorize_device``). A replug or power cycle gives a new devnum.
``SysfsUsb`` is the worker's access to all of it.
"""

import errno
import os
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from beamfind.transports.base import DeviceGone, TransportError
from beamfind.transports.usbtmc import (
    FdKernelPort,
    KernelPort,
    StbMode,
    UsbtmcTransport,
)


@dataclass(frozen=True)
class DeviceNode:
    path: Path  # /dev/usbtmcN
    usb_path: str  # the USB device's sysfs name, such as "1-8.4"
    vid: str
    pid: str
    usb_serial: str  # "" when the device has no serial number


class DiscoveryError(Exception):
    """A device couldn't be identified unambiguously in sysfs, or a
    USB device couldn't be re-authorized, or authorized again. ``deauthorized``
    says the device may be left deauthorized: a write of 1 to it failed."""

    def __init__(self, message: str, *, deauthorized: bool = False) -> None:
        super().__init__(message)
        self.deauthorized = deauthorized


def serial_matches(found: str | None, usb_serial: str) -> bool:
    """Whether a device's serial number, as sysfs gives it (None if it has none),
    is the bench file's: exactly, once the bench file's has the whitespace round it
    removed. Every check of a device's serial uses this one rule."""
    return found == usb_serial.strip()


def _usbtmc_entries(sysfs_root: Path) -> list[Path]:
    return sorted((sysfs_root / "class" / "usbmisc").glob("usbtmc*"))


@dataclass(frozen=True)
class ScannedNode:
    node: str
    usb_path: str
    vid: str
    pid: str
    usb_serial: str
    manufacturer: str
    product: str


_SCAN_ATTRIBUTES = {
    "idVendor": "vendor ID",
    "idProduct": "product ID",
    "serial": "USB serial number",
    "manufacturer": "manufacturer",
    "product": "product name",
}


def _scan_attributes(device: Path, node: str, notes: list[str]) -> ScannedNode | None:
    """Keep partial information for display only. Opening uses _read_attribute."""
    values = {}
    missing = []
    for attribute, label in _SCAN_ATTRIBUTES.items():
        try:
            values[attribute] = (device / attribute).read_text().strip()
        except OSError, UnicodeError:
            values[attribute] = ""
            missing.append(label)
    if len(missing) == len(_SCAN_ATTRIBUTES):
        return None
    if missing:
        notes.append(f"Couldn't read {', '.join(missing)} for {node}.")
    return ScannedNode(
        node=node,
        usb_path=device.name,
        vid=values["idVendor"],
        pid=values["idProduct"],
        usb_serial=values["serial"],
        manufacturer=values["manufacturer"],
        product=values["product"],
    )


def list_usbtmc(
    sysfs_root: Path, dev_root: Path = Path("/dev"), *, notes: list[str] | None = None
) -> list[ScannedNode]:
    """List USBTMC instruments from sysfs alone, reporting gaps in ``notes``."""
    if notes is None:
        notes = []
    devices = []
    for entry in _usbtmc_entries(sysfs_root):
        node = str(dev_root / entry.name)
        try:
            device = (entry / "device").resolve(strict=True).parent
        except OSError, UnicodeError:
            scanned = None
        else:
            scanned = _scan_attributes(device, node, notes)
        if scanned is None:
            notes.append(f"Skipped {node} because its details couldn't be read.")
        else:
            devices.append(scanned)
    return devices


def find_usbtmc(
    vid: str,
    pids: Iterable[str],
    usb_serial: str | None,
    sysfs_root: Path = Path("/sys"),
    dev_root: Path = Path("/dev"),
) -> DeviceNode | None:
    """The usbtmc node of the one device with this VID, any of these PIDs, and this
    serial number.

    IDs compare case-insensitively, the serial as ``serial_matches`` does;
    ``usb_serial=None`` matches any serial. Returns None if nothing matches; raises
    DiscoveryError if more does, across all the PIDs (the same serial under two of
    them is ambiguous too).
    """
    pids = _pid_tuple(pids)
    wanted_vid = vid.strip().lower()
    wanted_pids = {pid.strip().lower() for pid in pids}
    matches = []
    for entry in _usbtmc_entries(sysfs_root):
        usb_device = (entry / "device").resolve().parent
        found_vid = _read_attribute(usb_device / "idVendor")
        found_pid = _read_attribute(usb_device / "idProduct")
        if found_vid is None or found_vid.lower() != wanted_vid:
            continue
        if found_pid is None or found_pid.lower() not in wanted_pids:
            continue
        found_serial = _read_attribute(usb_device / "serial")
        if usb_serial is not None and not serial_matches(found_serial, usb_serial):
            continue
        node = DeviceNode(
            path=dev_root / entry.name,
            usb_path=usb_device.name,
            vid=found_vid,
            pid=found_pid,
            usb_serial=found_serial or "",
        )
        matches.append(node)
    if len(matches) > 1:
        found = ", ".join(f"{m.path} at {m.usb_path}" for m in matches)
        raise DiscoveryError(
            f"{len(matches)} USBTMC devices match {_ids(vid, pids)} serial"
            f" {usb_serial!r}: {found}"
        )
    return matches[0] if matches else None


def _pid_tuple(pids: Iterable[str]) -> tuple[str, ...]:
    """``pids`` as a tuple; a single string is refused, since it would iterate as its
    characters."""
    if isinstance(pids, str):
        raise TypeError(
            f"pids is a collection of product IDs, not one string: {pids!r}"
        )
    return tuple(pids)


def _ids(vid: str, pids: tuple[str, ...]) -> str:
    """``05e6:2230``, or ``05e6:2230/2220`` for several product IDs."""
    return f"{vid}:{'/'.join(pids)}"


def interface_caps(node: DeviceNode, sysfs_root: Path = Path("/sys")) -> dict:
    """The USB488 capabilities of the node's interface, and whether it has an
    interrupt-IN endpoint (with one, the kernel's READ_STB waits for the device's
    notification).

    Raises DeviceGone if the node is gone or now belongs to another USB device.
    """
    entry = sysfs_root / "class" / "usbmisc" / node.path.name / "device"
    try:
        interface = entry.resolve(strict=True)
    except FileNotFoundError:
        raise DeviceGone(f"{node.path} is gone from sysfs") from None
    if interface.parent.name != node.usb_path:
        raise DeviceGone(
            f"{node.path} is now on {interface.parent.name}, not {node.usb_path}"
        )
    return {
        "usb488_interface_capabilities": _read_decimal(
            interface / "usb488_interface_capabilities"
        ),
        "usb488_device_capabilities": _read_decimal(
            interface / "usb488_device_capabilities"
        ),
        "interrupt_in": any(
            (endpoint / "direction").read_text().strip() == "in"
            and (endpoint / "type").read_text().strip() == "Interrupt"
            for endpoint in interface.glob("ep_*")
            if endpoint.is_dir()
        ),
    }


def open_usbtmc(
    vid: str, pids: tuple[str, ...], usb_serial: str, stb_mode: StbMode
) -> UsbtmcTransport:
    """Find the instrument now, under any of ``pids``, and return an unopened
    transport to it, which keeps the device found (``device``).

    Its ``open()`` opens the node found here. Call this afresh for every open, so
    a re-enumerated device is found on its new node; never reopen a closed one.
    """
    pids = _pid_tuple(pids)
    node = find_usbtmc(vid, pids, usb_serial)
    if node is None:
        raise DeviceGone(
            f"no USBTMC device {_ids(vid, pids)} with serial {usb_serial!r}"
        )

    def open_port() -> KernelPort:
        try:
            return FdKernelPort(node.path)
        except PermissionError as error:
            if error.errno != errno.EACCES:
                raise
            # Design 5.1: the user manager gets the group only when it restarts.
            raise TransportError(
                f"no access to {node.path}: "
                "the service's user lacks group testgear, or its systemd manager started"
                " before the user joined it"
                " (reboot; or, with lingering off, log out fully)"
            ) from error

    return UsbtmcTransport(
        open_port, stb_mode, usb_path=node.usb_path, node=str(node.path), device=node
    )


def is_on_path(line: str, usb_path: str) -> bool:
    """Whether a kernel log line names the device at ``usb_path``, one of its
    interfaces (``1-8.4:1.0``) or a device below it (``1-8.4.1``), but not a
    sibling (``1-8.40``).

    It also keeps the lines of the hub port the device is plugged into, which the
    kernel names ``<hub>-port<N>`` (``usb 1-8-port4: Cannot enable. Maybe the USB
    cable is bad?``): they explain glitches and re-enumerations. A device on a root
    port has no hub path, so there is no port name to match.
    """
    hub = hub_path(usb_path)
    port = f"{hub}-port{usb_path.rpartition('.')[2]}" if hub is not None else None
    return any(
        token == usb_path
        or token.startswith((usb_path + ":", usb_path + "."))
        or (port is not None and (token == port or token.startswith(port + ":")))
        for token in line.split()
    )


def hub_path(usb_path: str) -> str | None:
    """The USB path of the hub the device hangs off, or None for a root port."""
    hub, dot, _ = usb_path.rpartition(".")
    return hub if dot else None


def is_hub_line(line: str, hub: str) -> bool:
    """Whether a kernel log line is the hub's own (``hub 1-8:1.0: over-current``),
    not one about another device below it."""
    return any(token == hub or token.startswith(hub + ":") for token in line.split())


# How long a re-authorization leaves the device deauthorized: the bench's pause
# (2026-12-13), which recovered every hang it was tried on.
REAUTHORIZE_PAUSE_S = 2.0


@dataclass(frozen=True)
class UsbDevice:
    """A USB device as found in sysfs (``find_usb_device``). ``devnum`` is the
    kernel's number for it on its bus: a replug or power cycle gives a new one, and
    re-authorizing it doesn't."""

    usb_path: str  # its sysfs name, such as "1-8.1"
    vid: str
    pid: str
    serial: str  # "" when the device has no serial number
    devnum: int


def find_usb_device(
    vid: str,
    pids: Iterable[str],
    usb_serial: str,
    sysfs_root: Path = Path("/sys"),
) -> UsbDevice | None:
    """The one USB device with this VID, any of these PIDs, and this serial number,
    wherever it is plugged in, whether or not its usbtmc node is there (it isn't
    while the device is deauthorized).

    IDs compare case-insensitively, the serial as ``serial_matches`` does. Returns
    None if nothing matches; raises DiscoveryError if more does.
    """
    pids = _pid_tuple(pids)
    wanted_vid = vid.strip().lower()
    wanted_pids = {pid.strip().lower() for pid in pids}
    matches = []
    for entry in sorted((sysfs_root / "bus" / "usb" / "devices").glob("*")):
        if ":" in entry.name:  # an interface, not a device
            continue
        device = _read_usb_device(entry)
        if (
            device is not None
            and device.vid.lower() == wanted_vid
            and device.pid.lower() in wanted_pids
            and serial_matches(device.serial, usb_serial)
        ):
            matches.append(device)
    if len(matches) > 1:
        found = ", ".join(m.usb_path for m in matches)
        raise DiscoveryError(
            f"{len(matches)} USB devices match {_ids(vid, pids)} serial"
            f" {usb_serial!r}: {found}"
        )
    return matches[0] if matches else None


def reauthorize(
    device: UsbDevice,
    *,
    sysfs_root: Path = Path("/sys"),
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Deauthorize the device, pause ``REAUTHORIZE_PAUSE_S``, and authorize it again,
    which resets its link: the kernel re-creates its interfaces and usbtmc node.

    It opens the device's sysfs directory once and reads and writes only through
    it, so every write reaches the device it checked: another device that takes the
    USB path meanwhile has a directory of its own. First the device must still be
    ``device`` (its vendor, product, serial and devnum): otherwise DiscoveryError,
    with nothing written. After the pause it must still be: if it vanished or was
    replaced, DiscoveryError, and ``authorized`` is still written back to 1 if it's
    there. So is it if the pause, or the check after it, fails. A write that fails
    raises DiscoveryError naming its errno; if it was the 1 (or the write back),
    ``deauthorized`` says the device may be left deauthorized.
    """
    with _opened(sysfs_root, device) as directory:
        problem = _not_the_device(device, directory)
        if problem is not None:
            raise DiscoveryError(
                f"refused to re-authorize {device.usb_path}: {problem}; nothing was"
                " written"
            )
        assert directory is not None
        _write_authorized(directory, "0")
        try:
            sleep(REAUTHORIZE_PAUSE_S)
            problem = _not_the_device(device, directory)
        except Exception as error:
            back, restored = _write_back(directory)
            raise DiscoveryError(
                f"{device.usb_path} couldn't be checked after the pause ({error});"
                f" {back}",
                deauthorized=not restored,
            ) from error
        except BaseException:
            _write_back(directory)
            raise
        if problem is None:
            _write_one(directory, device)
            return
        back, restored = _write_back(directory)
        raise DiscoveryError(
            f"{device.usb_path} changed while deauthorized: {problem}; {back}",
            deauthorized=not restored,
        )


def authorize(device: UsbDevice, *, sysfs_root: Path = Path("/sys")) -> None:
    """Write 1 to the device's ``authorized`` file, after the identity check
    ``reauthorize`` makes first, through the same held directory: a
    re-authorization the last run started and didn't finish. DiscoveryError, with
    nothing written, if the device there isn't ``device``; or naming its errno, if
    the write fails, with ``deauthorized`` set."""
    with _opened(sysfs_root, device) as directory:
        problem = _not_the_device(device, directory)
        if problem is not None:
            raise DiscoveryError(
                f"refused to authorize {device.usb_path}: {problem}; nothing was"
                " written"
            )
        assert directory is not None
        _write_one(directory, device)


class UsbAccess(Protocol):
    """The worker's access to its unit's USB device: ``SysfsUsb`` on the lab
    machine, or a simulated device's own in simulate mode (``beamfind.sim.usb``).
    A simulated one has ``simulated = True``: the worker then leaves a
    re-authorization an earlier run left half done for the real service."""

    def find(
        self, vid: str, pids: Iterable[str], usb_serial: str
    ) -> UsbDevice | None: ...

    def device_at(self, usb_path: str) -> UsbDevice | None: ...

    def has_node(self, device: UsbDevice) -> bool: ...

    def reauthorize(
        self, device: UsbDevice, *, sleep: Callable[[float], None]
    ) -> None: ...

    def authorize(self, device: UsbDevice) -> None: ...


@dataclass(frozen=True)
class SysfsUsb:
    """The worker's access to its unit's USB device, in the sysfs at ``root``
    (``/sys``, or a test's tree): find it, read the device on a USB path, see
    whether its usbtmc node is there, re-authorize it, and finish a
    re-authorization the last run left half done."""

    root: Path

    def find(self, vid: str, pids: Iterable[str], usb_serial: str) -> UsbDevice | None:
        return find_usb_device(vid, pids, usb_serial, sysfs_root=self.root)

    def device_at(self, usb_path: str) -> UsbDevice | None:
        """The USB device on ``usb_path`` now, or None if there's none. A read that
        fails otherwise raises OSError."""
        return _read_usb_device(self.root / "bus" / "usb" / "devices" / usb_path)

    def has_node(self, device: UsbDevice) -> bool:
        """Whether ``device`` is still at its USB path and a usbtmc node is on it."""
        if _read_usb_device(_usb_directory(self.root, device)) != device:
            return False
        return any(
            (entry / "device").resolve().parent.name == device.usb_path
            for entry in (self.root / "class" / "usbmisc").glob("usbtmc*")
        )

    def reauthorize(self, device: UsbDevice, *, sleep: Callable[[float], None]) -> None:
        reauthorize(device, sysfs_root=self.root, sleep=sleep)

    def authorize(self, device: UsbDevice) -> None:
        authorize(device, sysfs_root=self.root)


@dataclass(frozen=True)
class _DeviceDirectory:
    """A USB device's sysfs directory, held open (``_opened``). Reads and writes
    through ``fd`` reach the device that was there when it was opened, even after
    another takes its USB path: a new device gets a new directory. ``name`` is the
    USB path."""

    path: Path
    fd: int

    @property
    def name(self) -> str:
        return self.path.name


@contextmanager
def _opened(sysfs_root: Path, device: UsbDevice) -> Iterator[_DeviceDirectory | None]:
    """The device's sysfs directory, held open while the block runs; None if
    nothing is at its USB path."""
    path = _usb_directory(sysfs_root, device)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as error:
        if error.errno in (errno.ENOENT, errno.ENODEV, errno.ENOTDIR):
            yield None
            return
        raise
    try:
        yield _DeviceDirectory(path, fd)
    finally:
        os.close(fd)


def _usb_directory(sysfs_root: Path, device: UsbDevice) -> Path:
    return sysfs_root / "bus" / "usb" / "devices" / device.usb_path


def _read_usb_device(directory: Path) -> UsbDevice | None:
    """The USB device whose sysfs directory this is, or None if it has no vendor,
    product or devnum, or vanished mid-read."""
    return _usb_device(directory.name, lambda name: _read_attribute(directory / name))


def _usb_device(usb_path: str, read: Callable[[str], str | None]) -> UsbDevice | None:
    """The USB device on ``usb_path`` from its attributes, as ``read`` gives them
    (None for one that's absent): None if it has no vendor, product or devnum."""
    vid = read("idVendor")
    pid = read("idProduct")
    devnum = read("devnum")
    if vid is None or pid is None or devnum is None:
        return None
    serial = read("serial")
    return UsbDevice(
        usb_path=usb_path,
        vid=vid,
        pid=pid,
        serial=serial or "",
        devnum=int(devnum, 10),
    )


def _read_at(directory: _DeviceDirectory, name: str) -> str | None:
    """An attribute in a held directory, stripped; None if it's absent, or the
    device has gone."""
    try:
        fd = os.open(name, os.O_RDONLY, dir_fd=directory.fd)
        try:
            data = os.read(fd, 4096)
        finally:
            os.close(fd)
    except OSError as error:
        if error.errno in (errno.ENOENT, errno.ENODEV):
            return None
        raise
    return data.decode("utf-8", "replace").strip()


def _not_the_device(
    device: UsbDevice, directory: _DeviceDirectory | None
) -> str | None:
    """Why the device in the held ``directory`` isn't ``device`` now, or None if it
    is."""
    found = None
    if directory is not None:
        found = _usb_device(directory.name, lambda name: _read_at(directory, name))
    if found is None:
        where = (
            directory.path if directory is not None else f"USB path {device.usb_path}"
        )
        return f"it is gone from {where}"
    for what, wanted, now in (
        ("vendor ID", device.vid.lower(), found.vid.lower()),
        ("product ID", device.pid.lower(), found.pid.lower()),
        ("serial", device.serial, found.serial),
        ("devnum", device.devnum, found.devnum),
    ):
        if now != wanted:
            return f"its {what} is {now!r}, not {wanted!r}"
    return None


def _write_authorized(directory: _DeviceDirectory, value: str) -> None:
    """Write ``value`` to the held device's ``authorized`` file, never creating
    it."""
    path = directory.path / "authorized"
    try:
        fd = os.open("authorized", os.O_WRONLY, dir_fd=directory.fd)
        try:
            os.write(fd, value.encode())
        finally:
            os.close(fd)
    except OSError as error:
        name = errno.errorcode.get(error.errno or 0, str(error.errno))
        hint = (
            ": the service's group can write it only with Beamfind's udev rule"
            " installed"
            if error.errno in (errno.EACCES, errno.EPERM)
            else ""
        )
        raise DiscoveryError(
            f"couldn't write {value} to {path}: {name} ({error.strerror}){hint}"
        ) from error


def _write_one(directory: _DeviceDirectory, device: UsbDevice) -> None:
    """Authorize the held device; a failure says it may still be deauthorized."""
    try:
        _write_authorized(directory, "1")
    except DiscoveryError as error:
        raise DiscoveryError(
            f"{error}; {device.usb_path} may still be deauthorized",
            deauthorized=True,
        ) from error


def _write_back(directory: _DeviceDirectory) -> tuple[str, bool]:
    """Authorize the held device again if its file is there, as the clean-up of a
    re-authorization that went wrong: what happened, in words, and whether the
    device is authorized or gone (False: it may still be deauthorized)."""
    try:
        os.stat("authorized", dir_fd=directory.fd)
    except FileNotFoundError:
        return "its authorized file is gone, so nothing was written back", True
    except OSError:
        pass  # try the write, which says what is wrong
    try:
        _write_authorized(directory, "1")
    except DiscoveryError as error:
        text = (
            f"writing 1 back failed too: {error}; {directory.name} may still be"
            " deauthorized"
        )
        return text, False
    return "authorized was written back to 1", True


def _read_attribute(path: Path) -> str | None:
    """A sysfs attribute, stripped; None if it's absent, or vanished mid-scan."""
    try:
        return path.read_text().strip()
    except OSError as error:
        if error.errno in (errno.ENOENT, errno.ENODEV):
            return None
        raise


def _read_decimal(path: Path) -> int:
    return int(path.read_text().strip(), 10)


def find_serial(
    vid: str,
    pid: str,
    usb_serial: str | None = None,
    *,
    usb_port: str | None = None,
    sysfs_root: Path = Path("/sys"),
    dev_root: Path = Path("/dev"),
) -> DeviceNode | None:
    """The tty node of a cable with these USB IDs and either a serial or a port.

    The IDs and serial are the cable's, not the instrument's on its far end. Only
    ``ttyUSB*`` and ``ttyACM*`` nodes are looked at. A tty's ``device`` sits below
    the cable's USB device (``3-2.1/3-2.1:1.0/ttyUSB0`` for ftdi_sio,
    ``3-2.1/3-2.1:1.0`` for cdc_acm), so the nearest directory above it with an
    ``idVendor`` is the cable. IDs compare case-insensitively, the serial exactly.

    A serial search returns None if nothing matches. A port search requires exactly
    one node at that port and reports what was there on failure. Neither search
    accepts multiple nodes, even on the same cable.
    """
    if usb_port is not None:
        if usb_serial:
            raise DiscoveryError("give exactly one of usb_serial and usb_port")
        return _serial_at_port(vid, pid, usb_port, sysfs_root, dev_root)
    wanted_serial = (usb_serial or "").strip()
    if not wanted_serial:
        raise DiscoveryError(
            "the cable reports no USB serial number; use one that does, "
            "such as an FTDI cable"
        )
    wanted_vid, wanted_pid = vid.strip().lower(), pid.strip().lower()
    matches = []
    for entry, usb_device in _serial_devices(sysfs_root):
        found_vid = _read_attribute(usb_device / "idVendor")
        found_pid = _read_attribute(usb_device / "idProduct")
        if found_vid is None or found_vid.lower() != wanted_vid:
            continue
        if found_pid is None or found_pid.lower() != wanted_pid:
            continue
        found_serial = _read_attribute(usb_device / "serial")
        if found_serial != wanted_serial:
            continue
        node = DeviceNode(
            path=dev_root / entry.name,
            usb_path=usb_device.name,
            vid=found_vid,
            pid=found_pid,
            usb_serial=found_serial,
        )
        matches.append(node)
    if len(matches) > 1:
        found = ", ".join(f"{m.path} at {m.usb_path}" for m in matches)
        raise DiscoveryError(
            f"{len(matches)} serial nodes match {vid}:{pid} serial {usb_serial!r}: "
            f"{found}"
        )
    return matches[0] if matches else None


def _serial_devices(sysfs_root: Path) -> Iterator[tuple[Path, Path]]:
    ttys = sysfs_root / "class" / "tty"
    for entry in sorted([*ttys.glob("ttyUSB*"), *ttys.glob("ttyACM*")]):
        device = _usb_device_above(entry / "device")
        if device is not None:
            yield entry, device


def _serial_at_port(
    vid: str, pid: str, port: str, sysfs_root: Path, dev_root: Path
) -> DeviceNode:
    absent = f"USB-serial cable {vid}:{pid} is not plugged in at {port}."
    try:
        nodes = []
        device = None
        for entry, parent in _serial_devices(sysfs_root):
            if parent.name == port:
                device = parent
                nodes.append(dev_root / entry.name)
        if device is None:
            # A device without a tty may still have USB IDs to report.
            bus = sysfs_root / "bus" / "usb" / "devices"
            device = next((d for d in bus.glob("*") if d.name == port), None)
            if device is None:
                raise DiscoveryError(f"{absent} No USB device was found there.")
        found_vid = _read_attribute(device / "idVendor") or "unknown"
        found_pid = _read_attribute(device / "idProduct") or "unknown"
        if (
            found_vid.lower() != vid.strip().lower()
            or found_pid.lower() != pid.strip().lower()
            or len(nodes) != 1
        ):
            found = ", ".join(map(str, nodes)) or "no serial nodes"
            raise DiscoveryError(
                f"{absent} Found {found_vid}:{found_pid} with {found}."
            )
    except (OSError, UnicodeError) as error:
        raise DiscoveryError(
            f"{absent} Couldn't read the USB details. {error}"
        ) from error

    # The port and IDs already identify the cable. Its serial is for display.
    try:
        serial = _read_attribute(device / "serial") or ""
    except OSError, UnicodeError:
        serial = ""
    return DeviceNode(nodes[0], port, found_vid, found_pid, serial)


def _usb_device_above(device: Path) -> Path | None:
    """The nearest directory at or above where ``device`` points that has an
    ``idVendor``: the USB device a tty belongs to. None if there's none."""
    resolved = device.resolve()
    for directory in (resolved, *resolved.parents):
        if (directory / "idVendor").is_file():
            return directory
    return None
