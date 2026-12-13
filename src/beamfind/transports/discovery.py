"""Finding USBTMC instruments in sysfs, and opening them (Design 5.1, 5.2).

Device numbers change when devices re-enumerate, so an instrument is found by its
USB VID:PID and serial number every time it is opened, never by a remembered
``/dev/usbtmcN``. A driver may serve several product IDs, so one search covers them
all. The kernel lays sysfs out like this, for the 2230 on hub port 4::

    class/usbmisc/usbtmc1                  -> a link to the class device below
    devices/.../usb1/1-8/1-8.4/            the USB device: idVendor, idProduct, serial
    devices/.../usb1/1-8/1-8.4/1-8.4:1.0/  its interface: usb488_*, ep_*
        usbmisc/usbtmc1/device             -> ../../../1-8.4:1.0

Instruments are matched on VID:PID and serial only. The AFG has no product string,
so ``product`` is never read.

The ``1-8.4`` in those names is the device's USB path. Kernel log lines name it, so
``is_on_path`` and ``is_hub_line`` pick out the lines about one instrument and its
hub.
"""

import errno
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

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
    """More than one device matches, so which instrument is meant is unknown."""


def find_usbtmc(
    vid: str,
    pids: Iterable[str],
    usb_serial: str | None,
    sysfs_root: Path = Path("/sys"),
    dev_root: Path = Path("/dev"),
) -> DeviceNode | None:
    """The usbtmc node of the one device with this VID, any of these PIDs, and this
    serial number.

    IDs compare case-insensitively, the serial exactly; ``usb_serial=None`` matches
    any serial. Returns None if nothing matches; raises DiscoveryError if more does,
    across all the PIDs (the same serial under two of them is ambiguous too).
    """
    pids = _pid_tuple(pids)
    wanted_vid = vid.strip().lower()
    wanted_pids = {pid.strip().lower() for pid in pids}
    matches = []
    for entry in sorted((sysfs_root / "class" / "usbmisc").glob("usbtmc*")):
        usb_device = (entry / "device").resolve().parent
        found_vid = _read_attribute(usb_device / "idVendor")
        found_pid = _read_attribute(usb_device / "idProduct")
        if found_vid is None or found_vid.lower() != wanted_vid:
            continue
        if found_pid is None or found_pid.lower() not in wanted_pids:
            continue
        found_serial = _read_attribute(usb_device / "serial")
        if usb_serial is not None and found_serial != usb_serial.strip():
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
