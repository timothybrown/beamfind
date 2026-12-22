"""Find a USB-serial cable at one sysfs port, even after a replug."""

import shutil

import pytest

from beamfind.transports import discovery
from beamfind.transports.discovery import DeviceNode, DiscoveryError, find_serial
from tests.transports.test_discovery import FakeTtys

PORT = "1-6.6"


@pytest.fixture
def ttys(tmp_path):
    return FakeTtys(tmp_path / "sys")


def find(ttys):
    return find_serial(
        "1a86", "7523", usb_port=PORT, sysfs_root=ttys.root, dev_root=ttys.dev
    )


def test_a_node_is_found_by_port_and_ids(ttys):
    ttys.add_cable("ttyUSB0", "1-6.5", "1a86", "7523", serial=None)
    ttys.add_cable("ttyUSB1", PORT, "1A86", "7523", serial=None)
    # An unreadable attribute on another port shouldn't matter.
    (ttys._usb_dir("1-6.5") / "idProduct").unlink()
    (ttys._usb_dir("1-6.5") / "idProduct").mkdir()
    assert find(ttys) == DeviceNode(ttys.dev / "ttyUSB1", PORT, "1A86", "7523", "")


def test_only_the_serial_is_optional_when_reading_a_port(ttys, monkeypatch):
    ttys.add_cable("ttyUSB0", PORT, "1a86", "7523", serial="1234567")
    assert find(ttys).usb_serial == "1234567"
    read = discovery._read_attribute

    def denied(path):
        if path.name == unreadable:
            raise PermissionError(path)
        return read(path)

    unreadable = "serial"
    monkeypatch.setattr(discovery, "_read_attribute", denied)
    assert find(ttys) == DeviceNode(ttys.dev / "ttyUSB0", PORT, "1a86", "7523", "")
    with pytest.raises(PermissionError):
        ttys.find_cable("1a86", "7523", "1234567")
    for unreadable in ("idVendor", "idProduct"):
        with pytest.raises(DiscoveryError, match="not plugged in"):
            find(ttys)


def test_wrong_ids_at_the_port_read_as_not_plugged_in(ttys):
    ttys.add_cable("ttyUSB0", "1-6.5", "1a86", "7523", serial=None)
    ttys.add_cable("ttyACM1", PORT, "0403", "7523", serial=None)
    for vid, pid in [("0403", "7523"), ("1a86", "6001")]:
        ttys.set_attribute(PORT, "idVendor", vid)
        ttys.set_attribute(PORT, "idProduct", pid)
        found, said = None, ""
        try:
            found = find(ttys)
        except DiscoveryError as refused:
            said = str(refused)
        assert found is None
        assert "not plugged in" in said and PORT in said and f"{vid}:{pid}" in said
        assert "ttyUSB0" not in said


def test_two_nodes_on_one_port_are_refused(ttys):
    ttys.add_cable("ttyUSB0", PORT, "1a86", "7523", serial=None)
    # Both tty class entries lead to the same USB device.
    (ttys.root / "class/tty/ttyUSB1").symlink_to("ttyUSB0")
    with pytest.raises(DiscoveryError, match="not plugged in") as refused:
        find(ttys)
    assert PORT in str(refused.value)
    assert "ttyUSB0" in str(refused.value) and "ttyUSB1" in str(refused.value)


def test_a_replug_on_the_same_port_finds_the_new_node(ttys):
    ttys.add_cable("ttyUSB0", PORT, "1a86", "7523", serial=None)
    assert find(ttys).path == ttys.dev / "ttyUSB0"
    (ttys.root / "class/tty/ttyUSB0").unlink()
    shutil.rmtree(ttys._usb_dir(PORT))
    with pytest.raises(DiscoveryError, match="not plugged in") as refused:
        find(ttys)
    assert PORT in str(refused.value)
    # A different USB device occupies the port without providing a tty.
    ttys.add(0, PORT, vid="1234", pid="5678", serial=None)
    with pytest.raises(
        DiscoveryError, match="not plugged in.*1234:5678.*no serial nodes"
    ):
        find(ttys)
    ttys.remove(0, PORT)
    ttys.add_cable("ttyUSB3", PORT, "1a86", "7523", serial=None)
    assert find(ttys).path == ttys.dev / "ttyUSB3"
