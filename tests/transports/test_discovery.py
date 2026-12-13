import errno
import functools
import os
import shutil
from pathlib import Path

import pytest

from beamfind.transports import discovery
from beamfind.transports.base import DeviceGone, TransportError
from beamfind.transports.discovery import (
    DeviceNode,
    DiscoveryError,
    find_usbtmc,
    hub_path,
    interface_caps,
    is_hub_line,
    is_on_path,
    open_usbtmc,
)
from beamfind.transports.usbtmc import StbMode, UsbtmcTransport

BULK = (("81", "in", "Bulk"), ("02", "out", "Bulk"))
BULK_AND_INTERRUPT = BULK + (("83", "in", "Interrupt"),)


class FakeSysfs:
    """A sysfs tree under ``tmp_path``, laid out as the kernel lays it out.

    Each USB device sits below its hub (``usb3/3-2/3-2.2``), its interface below it
    (``3-2.2:1.0``), and the usbtmc class device below that. ``class/usbmisc/usbtmcN``
    and its ``device`` are relative links, as the kernel makes them.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self.dev = root.parent / "dev"
        (root / "class" / "usbmisc").mkdir(parents=True)

    def add(
        self,
        minor: int,
        usb_path: str,
        vid: str = "05e6",
        pid: str = "2230",
        serial: str | None = "1234567",
        product: str | None = "2230-30-1",
        caps: tuple[str, str] = ("4", "0"),
        endpoints=BULK,
    ) -> None:
        usb_dev = self._usb_dir(usb_path)
        usb_dev.mkdir(parents=True)
        attrs = {
            "idVendor": vid,
            "idProduct": pid,
            "serial": serial,
            "product": product,
        }
        for name, value in attrs.items():
            if value is not None:
                (usb_dev / name).write_text(value + "\n")
        interface = usb_dev / f"{usb_path}:1.0"
        interface.mkdir()
        (interface / "usb488_interface_capabilities").write_text(caps[0] + "\n")
        (interface / "usb488_device_capabilities").write_text(caps[1] + "\n")
        for address, direction, kind in endpoints:
            endpoint = interface / f"ep_{address}"
            endpoint.mkdir()
            (endpoint / "direction").write_text(direction + "\n")
            (endpoint / "type").write_text(kind + "\n")
        name = f"usbtmc{minor}"
        class_device = interface / "usbmisc" / name
        class_device.mkdir(parents=True)
        (class_device / "device").symlink_to(f"../../../{usb_path}:1.0")
        entry = self.root / "class" / "usbmisc" / name
        entry.symlink_to(os.path.relpath(class_device, entry.parent))

    def remove(self, minor: int, usb_path: str) -> None:
        """Unplug: the class link and the device's directory go."""
        (self.root / "class" / "usbmisc" / f"usbtmc{minor}").unlink()
        shutil.rmtree(self._usb_dir(usb_path))

    def _usb_dir(self, usb_path: str) -> Path:
        bus, ports = usb_path.split("-")
        first, *rest = ports.split(".")
        path = self.root / "devices" / "pci0000:00" / "0000:00:14.0" / f"usb{bus}"
        name = f"{bus}-{first}"
        path /= name
        for port in rest:
            name += f".{port}"
            path /= name
        return path

    def find(
        self, vid: str, pids: tuple[str, ...], usb_serial: str | None
    ) -> DeviceNode | None:
        return find_usbtmc(
            vid, pids, usb_serial, sysfs_root=self.root, dev_root=self.dev
        )


@pytest.fixture
def sysfs(tmp_path, monkeypatch):
    """A fake sysfs; open_usbtmc's discovery looks there, and at a fake /dev."""
    fake = FakeSysfs(tmp_path / "sys")
    monkeypatch.setattr(
        discovery,
        "find_usbtmc",
        functools.partial(find_usbtmc, sysfs_root=fake.root, dev_root=fake.dev),
    )
    return fake


@pytest.fixture
def bench(sysfs):
    """Three USBTMC instruments on one hub: a scope, a 2230 and a generator that
    reports no product string."""
    sysfs.add(0, "3-2.1", vid="0699", pid="03a4", serial="C000101", product="MSO2024B")
    sysfs.add(1, "3-2.2")  # the 2230
    sysfs.add(2, "3-2.3", vid="0699", pid="0349", serial="C000202", product=None)
    return sysfs


@pytest.fixture
def os_open_calls(sysfs, monkeypatch):
    """Every os.open of a node in the fake /dev. Each fails as a vanished node would,
    so nothing is opened; os.open of any other path works as usual."""
    calls = []
    real_open = os.open

    def fake_open(path, flags, *args, **kwargs):
        if Path(path).parent != sysfs.dev:
            return real_open(path, flags, *args, **kwargs)
        calls.append(Path(path))
        raise FileNotFoundError(errno.ENOENT, "No such file or directory", str(path))

    monkeypatch.setattr(os, "open", fake_open)
    return calls


def test_finds_by_vid_pid_serial(bench):
    node = bench.find("05e6", ("2230",), "1234567")
    assert node == DeviceNode(
        path=bench.dev / "usbtmc1",
        usb_path="3-2.2",
        vid="05e6",
        pid="2230",
        usb_serial="1234567",
    )
    # No serial asked for: VID:PID alone.
    assert bench.find("05e6", ("2230",), None) == node


def test_vid_case_insensitive(bench):
    node = bench.find("05E6", ("2230",), "1234567")
    assert node is not None and node.usb_path == "3-2.2"


def test_absent_returns_none(sysfs, tmp_path):
    assert sysfs.find("05e6", ("2230",), "1234567") is None  # nothing plugged in
    sysfs.add(1, "3-2.2")
    sysfs.add(2, "3-2.3", vid="0699", pid="0349", serial="C000202", product=None)
    assert sysfs.find("05e6", ("2230",), "123456") is None  # the serial is exact
    assert sysfs.find("0699", ("0349",), "c000202") is None
    assert sysfs.find("05e6", ("2231",), "1234567") is None
    assert sysfs.find("0699", ("0349",), "1234567") is None
    # A machine with no usbmisc class at all.
    empty = tmp_path / "empty"
    empty.mkdir()
    assert find_usbtmc("05e6", ("2230",), None, sysfs_root=empty) is None


def test_duplicate_serial_raises(bench):
    bench.add(3, "3-2.4")  # a second 2230 with the same serial
    with pytest.raises(DiscoveryError, match="usbtmc1.*usbtmc3"):
        bench.find("05e6", ("2230",), "1234567")


def test_finds_across_several_pids(sysfs):
    sysfs.add(1, "3-2.2", pid="2220", product="2220-30-1")
    node = sysfs.find("05e6", ("2230", "2220"), "1234567")
    assert node is not None and (node.pid, node.usb_path) == ("2220", "3-2.2")
    assert sysfs.find("05e6", ("2230",), "1234567") is None


def test_the_same_serial_under_two_pids_is_ambiguous(sysfs):
    sysfs.add(1, "3-2.2")
    sysfs.add(2, "3-2.3", pid="2220", product="2220-30-1")
    with pytest.raises(DiscoveryError, match="usbtmc1.*usbtmc2"):
        sysfs.find("05e6", ("2230", "2220"), "1234567")
    node = sysfs.find("05e6", ("2220",), "1234567")
    assert node is not None and node.usb_path == "3-2.3"


def test_a_bare_string_of_pids_is_refused(sysfs):
    # A str is an iterable of its characters: "2230" would search for 2, 2, 3, 0.
    sysfs.add(1, "3-2.2")
    with pytest.raises(TypeError, match="pids"):
        sysfs.find("05e6", "2230", "1234567")
    with pytest.raises(TypeError, match="pids"):
        open_usbtmc("05e6", "2230", "1234567", StbMode.NONE)


def test_device_without_product_string_is_found(bench):
    node = bench.find("0699", ("0349",), "C000202")
    assert node is not None
    assert (node.path, node.usb_path) == (bench.dev / "usbtmc2", "3-2.3")


def test_device_without_serial_matches_only_when_none_is_asked(sysfs):
    sysfs.add(1, "3-2.2", serial=None)
    assert sysfs.find("05e6", ("2230",), "1234567") is None
    node = sysfs.find("05e6", ("2230",), None)
    assert node is not None and node.usb_serial == ""


def test_interface_caps_are_decimal_and_find_the_interrupt_endpoint(sysfs):
    sysfs.add(1, "3-2.2", caps=("6", "15"), endpoints=BULK_AND_INTERRUPT)
    sysfs.add(2, "3-2.3", vid="0699", pid="0349", serial="C000202", endpoints=BULK)
    caps = interface_caps(
        sysfs.find("05e6", ("2230",), "1234567"), sysfs_root=sysfs.root
    )
    assert caps == {
        "usb488_interface_capabilities": 6,
        "usb488_device_capabilities": 15,
        "interrupt_in": True,
    }
    afg = interface_caps(
        sysfs.find("0699", ("0349",), "C000202"), sysfs_root=sysfs.root
    )
    assert afg["interrupt_in"] is False


def test_interface_caps_refuse_a_node_now_on_another_device(sysfs):
    sysfs.add(1, "3-2.2")
    node = sysfs.find("05e6", ("2230",), "1234567")
    sysfs.remove(1, "3-2.2")
    with pytest.raises(DeviceGone):
        interface_caps(node, sysfs_root=sysfs.root)
    # Re-enumeration gave usbtmc1 to the scope.
    sysfs.add(1, "3-2.1", vid="0699", pid="03a4", serial="C000101")
    with pytest.raises(DeviceGone, match="3-2.2"):
        interface_caps(node, sysfs_root=sysfs.root)


def test_eacces_message(bench, monkeypatch):
    def no_access(path, flags, *args, **kwargs):
        raise PermissionError(errno.EACCES, "Permission denied", str(path))

    transport = open_usbtmc("05e6", ("2230",), "1234567", StbMode.NONE)
    monkeypatch.setattr(os, "open", no_access)
    with pytest.raises(TransportError) as raised:
        transport.open()
    assert str(raised.value) == (
        f"no access to {bench.dev / 'usbtmc1'}: "
        "the service's user lacks group testgear, or its systemd manager started"
        " before the user joined it"
        " (reboot; or, with lingering off, log out fully)"
    )


def test_open_usbtmc_finds_but_does_not_open(bench, os_open_calls):
    transport = open_usbtmc("05e6", ("2230",), "1234567", StbMode.NONE)
    assert os_open_calls == []
    with pytest.raises(DeviceGone):  # the fake os.open finds no node
        transport.open()
    assert os_open_calls == [bench.dev / "usbtmc1"]
    with pytest.raises(DeviceGone, match="05e6:2230 with serial '7654321'"):
        open_usbtmc("05e6", ("2230",), "7654321", StbMode.NONE)
    assert len(os_open_calls) == 1


def test_open_usbtmc_finds_a_reenumerated_device_afresh(bench, os_open_calls):
    open_usbtmc("05e6", ("2230",), "1234567", StbMode.NONE)
    bench.remove(1, "3-2.2")
    bench.add(4, "3-2.2")  # replugged: the same device on a new node
    transport = open_usbtmc("05e6", ("2230",), "1234567", StbMode.NONE)
    with pytest.raises(DeviceGone):
        transport.open()
    assert os_open_calls == [bench.dev / "usbtmc4"]


def test_transport_carries_usb_path(bench):
    transport = open_usbtmc("0699", ("0349",), "C000202", StbMode.POLL)
    assert transport.usb_path == "3-2.3"
    assert transport.node == str(bench.dev / "usbtmc2")  # named in fault reports
    assert transport.stb_mode is StbMode.POLL


def test_transport_keeps_the_device_found(sysfs):
    sysfs.add(1, "3-2.2", pid="2220", product="2220-30-1")
    transport = open_usbtmc("05e6", ("2230", "2220"), "1234567", StbMode.NONE)
    assert transport.device.pid == "2220"
    assert transport.device == DeviceNode(
        path=sysfs.dev / "usbtmc1",
        usb_path="3-2.2",
        vid="05e6",
        pid="2220",
        usb_serial="1234567",
    )
    assert transport.node == str(transport.device.path)
    # Built without one, as many tests build it, a transport has none.
    assert UsbtmcTransport(lambda: None, StbMode.NONE).device is None


def test_path_segment_match():
    assert is_on_path("usb 3-2.20: x", "3-2.2") is False
    assert is_on_path("usb 3-2.2: x", "3-2.2") is True
    assert is_on_path("usb 3-2.2.1: x", "3-2.2") is True
    assert is_on_path("usbtmc 3-2.2:1.0: x", "3-2.2") is True
    assert is_on_path("usb 3-2.2 x", "3-2.2") is True
    assert is_on_path("usb 3-2: reset", "3-2.2") is False
    assert is_on_path("usb 13-2.2: x", "3-2.2") is False


def test_own_hub_port_lines_are_on_path():
    # The kernel names hub 3-2's port 2 "3-2-port2" (drivers/usb/core/port.c).
    cable = "usb 3-2-port2: Cannot enable. Maybe the USB cable is bad?"
    assert is_on_path(cable, "3-2.2") is True
    assert is_on_path("usb 3-2-port2: over-current condition", "3-2.2") is True
    assert is_on_path("usb 3-2-port20: over-current condition", "3-2.2") is False
    assert is_on_path("usb 3-2-port1: disabled by hub (EMI?)", "3-2.2") is False
    assert is_on_path("usb 3-2-port2: over-current condition", "3-2.2.1") is False
    # A device on a root port has no hub path, so no port name to match.
    assert is_on_path("usb 3-2: reset high-speed USB device", "3-2") is True
    assert is_on_path("usb 3-2-port2: over-current condition", "3-2") is False


def test_hub_path():
    assert hub_path("3-2.2") == "3-2"
    assert hub_path("3-2.2.1") == "3-2.2"
    assert hub_path("3-2") is None


def test_hub_line_excludes_siblings():
    assert is_hub_line("hub 3-2:1.0: over-current", "3-2") is True
    assert is_hub_line("usb 3-2: reset high-speed USB device", "3-2") is True
    assert is_hub_line("usb 3-2.1: reset", "3-2") is False
    assert is_hub_line("usb 3-20: new device", "3-2") is False
