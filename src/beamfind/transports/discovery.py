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
import re
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from beamfind.config import USBGPIB_SERIAL
from beamfind.transports.base import (
    DeviceGone,
    NoAccess,
    TransportError,
    checked_open,
)
from beamfind.transports.usbgpib import AUTOID_ON, UsbGpibPort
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
    says the device may be left deauthorized: a write of 1 to it failed. ``nobody``
    is as a ``TransportError``'s: nothing at all is plugged in there."""

    nobody = False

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
    devnum: int | None  # as in UsbDevice; None if it couldn't be read


_SCAN_ATTRIBUTES = {
    "idVendor": "vendor ID",
    "idProduct": "product ID",
    "serial": "USB serial number",
    "manufacturer": "manufacturer",
    "product": "product name",
    "devnum": "device number",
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
        devnum=int(values["devnum"]) if values["devnum"].isdecimal() else None,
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
    serial number. A PID can have a VID of its own in front (``f4ec:1430``).

    IDs compare case-insensitively, the serial as ``serial_matches`` does;
    ``usb_serial=None`` matches any serial. Returns None if nothing matches; raises
    DiscoveryError if more does, across all the PIDs (the same serial under two of
    them is ambiguous too).
    """
    pids = _pid_tuple(pids)
    wanted = {_with_vid(vid, pid) for pid in pids}
    matches = []
    for entry in _usbtmc_entries(sysfs_root):
        usb_device = (entry / "device").resolve().parent
        found_vid = _read_attribute(usb_device / "idVendor")
        found_pid = _read_attribute(usb_device / "idProduct")
        if found_vid is None or found_pid is None:
            continue
        if _with_vid(found_vid, found_pid) not in wanted:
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


def _with_vid(vid: str, pid: str) -> str:
    """Both IDs as ``f4ec:1430``. A ``pid`` like that already has its own."""
    ids = pid if ":" in pid else f"{vid.strip()}:{pid.strip()}"
    return ids.strip().lower()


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


# A UsbGpib's USB IDs are those of a demonstration that others start from too, so its names
# and its own form of a serial number are looked at as well.
USBGPIB_IDS = ("03eb", "2065")


def usbgpib_problem(usb_serial: str) -> str | None:
    """Why Beamfind can't use a UsbGpib with this USB serial number, or None."""
    if re.fullmatch(r"GPIB_\d\d_[0-9A-F]{12}", usb_serial):
        return (
            f"this UsbGpib gives a short USB serial number, {usb_serial}, which another"
            " one can have too. Send it !string normal, as its manual says, and unplug it once"
        )
    if not USBGPIB_SERIAL.fullmatch(usb_serial):
        return f"{AUTOID_ON}. It's {usb_serial!r} now"
    return None


def check_usbgpib(node: DeviceNode, sysfs_root: Path = Path("/sys")) -> None:
    """Raise unless ``node`` is still the device found there, and a UsbGpib whose firmware
    takes commands of its own and whose AutoID is off, as far as USB shows it. Sends nothing."""
    entry = sysfs_root / "class" / "usbmisc" / node.path.name / "device"
    interface = entry.resolve()
    device = interface.parent
    now = (
        device.name,
        _read_attribute(device / "idVendor"),
        _read_attribute(device / "idProduct"),
        _read_attribute(device / "serial") or "",
    )
    if now != (node.usb_path, node.vid, node.pid, node.usb_serial):
        raise DeviceGone(f"{node.path} is no longer the device at {node.usb_path}")
    names = [_read_attribute(device / name) for name in ("manufacturer", "product")]
    if names != ["XyphroLabs", "GpibUsb"]:
        raise TransportError(f"{node.path} isn't a UsbGpib: it calls itself {names}")
    if problem := usbgpib_problem(node.usb_serial):
        raise TransportError(problem)
    # A capability that came with firmware V2.0, as its commands had before.
    if not int(_read_attribute(interface / "device_capabilities") or 0) & 1:
        raise TransportError(
            "this UsbGpib's firmware is older than V2.0. Load a newer one, as its manual says"
        )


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
    return usbtmc_transport(node, stb_mode)


def usbtmc_transport(
    node: DeviceNode,
    stb_mode: StbMode,
    check: Callable[[], None] | None = None,
    *,
    usbgpib: bool = False,
) -> UsbtmcTransport:
    """An unopened transport to ``node``, which it keeps (``device``). ``check`` runs
    each time it opens, before anything is sent (``checked_open``). ``usbgpib`` is for that
    adapter's own port."""

    def open_port() -> KernelPort:
        try:
            return (UsbGpibPort if usbgpib else FdKernelPort)(node.path)
        except PermissionError as error:
            if error.errno != errno.EACCES:
                raise
            raise NoAccess(
                f"no access to {node.path}: the service isn't allowed to open it. Run"
                " `~/.local/bin/beamfind doctor` on the lab machine, which says what to"
                " paste"
            ) from error

    return UsbtmcTransport(
        checked_open(open_port, check),
        stb_mode,
        usb_path=node.usb_path,
        node=str(node.path),
        device=node,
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


def usbtmc_on(
    device: UsbDevice, *, sysfs_root: Path = Path("/sys"), dev_root: Path = Path("/dev")
) -> DeviceNode:
    """The usbtmc node of ``device`` itself. DeviceGone if it isn't what's at its USB path
    now (its IDs, serial and devnum) or it has no node, and DiscoveryError if it has more
    than one. The device is read last, so a node found first was its own."""
    names = [
        entry.name
        for entry in _usbtmc_entries(sysfs_root)
        if (entry / "device").resolve().parent.name == device.usb_path
    ]
    return _one_node(device, names, "USBTMC node", sysfs_root, dev_root)


def serial_on(
    device: UsbDevice, *, sysfs_root: Path = Path("/sys"), dev_root: Path = Path("/dev")
) -> DeviceNode:
    """``usbtmc_on`` for the tty of ``device``, a USB-serial cable. One with several is
    refused as ``find_serial`` refuses it, since the bench file can't say which."""
    names = [
        entry.name
        for entry, cable in _serial_devices(sysfs_root)
        if cable.name == device.usb_path
    ]
    return _one_node(device, names, "serial port", sysfs_root, dev_root)


def _one_node(
    device: UsbDevice, names: list[str], kind: str, sysfs_root: Path, dev_root: Path
) -> DeviceNode:
    if _read_usb_device(_usb_directory(sysfs_root, device)) != device or not names:
        raise DeviceGone(
            f"USB path {device.usb_path} no longer has device {device.devnum} and its"
            f" {kind}"
        )
    if len(names) > 1:
        raise DiscoveryError(
            f"the device at {device.usb_path} has {len(names)} {kind}s"
        )
    return DeviceNode(
        dev_root / names[0], device.usb_path, device.vid, device.pid, device.serial
    )


def reauthorize(
    device: UsbDevice,
    *,
    sysfs_root: Path = Path("/sys"),
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Deauthorize the device, pause ``REAUTHORIZE_PAUSE_S``, and authorize it again,
    which resets its link: the kernel re-creates its interfaces and usbtmc node.

    The device at its USB path must still be ``device`` (its vendor, product, serial
    and devnum): otherwise DiscoveryError, with nothing written. Once the 0 is
    written the 1 follows, even if the pause fails. A write that fails raises
    DiscoveryError naming its errno; if it was the 1, ``deauthorized`` says the
    device may be left deauthorized.

    It isn't checked again after the pause. A device plugged in meanwhile starts
    authorized, so a 1 written to it changes nothing, and the worker looks for its
    own device before it opens anything.
    """
    directory = _checked_directory(device, sysfs_root, "re-authorize")
    _write_authorized(directory, "0")
    try:
        sleep(REAUTHORIZE_PAUSE_S)
    finally:
        _write_one(directory)


def authorize(device: UsbDevice, *, sysfs_root: Path = Path("/sys")) -> None:
    """Write 1 to the device's ``authorized`` file, after the identity check
    ``reauthorize`` makes first: a re-authorization the last run started and didn't
    finish. DiscoveryError, with nothing written, if the device there isn't
    ``device``; or naming its errno, if the write fails, as ``reauthorize`` does."""
    _write_one(_checked_directory(device, sysfs_root, "authorize"))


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


def _usb_directory(sysfs_root: Path, device: UsbDevice) -> Path:
    return sysfs_root / "bus" / "usb" / "devices" / device.usb_path


def _read_usb_device(directory: Path) -> UsbDevice | None:
    """The USB device whose sysfs directory this is, or None if it has no vendor,
    product or devnum, or vanished mid-read."""
    vid = _read_attribute(directory / "idVendor")
    pid = _read_attribute(directory / "idProduct")
    devnum = _read_attribute(directory / "devnum")
    if vid is None or pid is None or devnum is None:
        return None
    return UsbDevice(
        usb_path=directory.name,
        vid=vid,
        pid=pid,
        serial=_read_attribute(directory / "serial") or "",
        devnum=int(devnum, 10),
    )


def _checked_directory(device: UsbDevice, sysfs_root: Path, action: str) -> Path:
    """The sysfs directory at the device's USB path, if ``device`` is what's there
    now; otherwise DiscoveryError, refusing ``action``."""
    directory = _usb_directory(sysfs_root, device)
    found = _read_usb_device(directory)
    if found == device:
        return directory
    problem = f"it is gone from USB path {device.usb_path}"
    if found is not None:
        problem = next(
            f"its {what} is {now!r}, not {wanted!r}"
            for what, wanted, now in (
                ("vendor ID", device.vid, found.vid),
                ("product ID", device.pid, found.pid),
                ("serial", device.serial, found.serial),
                ("devnum", device.devnum, found.devnum),
            )
            if now != wanted
        )
    raise DiscoveryError(
        f"refused to {action} {device.usb_path}: {problem}; nothing was written"
    )


def _write_authorized(directory: Path, value: str) -> None:
    """Write ``value`` to the device's ``authorized`` file, never creating it."""
    path = directory / "authorized"
    try:
        fd = os.open(path, os.O_WRONLY)
        try:
            os.write(fd, value.encode())
        finally:
            os.close(fd)
    except OSError as error:
        name = errno.errorcode.get(error.errno or 0, str(error.errno))
        hint = (
            ": the service isn't allowed to. Run `~/.local/bin/beamfind doctor` on the"
            " lab machine, which says what to paste"
            if error.errno in (errno.EACCES, errno.EPERM)
            else ""
        )
        raise DiscoveryError(
            f"couldn't write {value} to {path}: {name} ({error.strerror}){hint}"
        ) from error


def _write_one(directory: Path) -> None:
    """Authorize the device. If the write fails, the device may still be
    deauthorized, unless it's gone: plugged in again, it starts authorized."""
    try:
        _write_authorized(directory, "1")
    except DiscoveryError as error:
        if not (directory / "authorized").exists():
            raise DiscoveryError(
                f"{directory.name} is gone, so 1 wasn't written to its authorized file"
            ) from error
        raise DiscoveryError(
            f"{error}; {directory.name} may still be deauthorized", deauthorized=True
        ) from error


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
                gone = DiscoveryError(f"{absent} No USB device was found there.")
                gone.nobody = True
                raise gone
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
