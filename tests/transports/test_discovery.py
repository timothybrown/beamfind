import errno
import functools
import os
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import BULK, FakeSysfs

from beamfind.transports import discovery
from beamfind.transports.base import DeviceGone, TransportError
from beamfind.transports.discovery import (
    REAUTHORIZE_PAUSE_S,
    DeviceNode,
    DiscoveryError,
    SysfsUsb,
    UsbDevice,
    find_usb_device,
    find_usbtmc,
    hub_path,
    interface_caps,
    is_hub_line,
    is_on_path,
    open_usbtmc,
    reauthorize,
)
from beamfind.transports.usbtmc import StbMode, UsbtmcTransport

BULK_AND_INTERRUPT = BULK + (("83", "in", "Interrupt"),)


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


# USB devices by vendor, product and serial, and re-authorizing one (the scope's
# recovery after a hang: the kernel removes and re-creates the device's interfaces,
# so its usbtmc node, and keeps the device, its devnum and its sysfs path).

SCOPE = UsbDevice(usb_path="3-2.1", vid="0699", pid="03a4", serial="C000000", devnum=7)
SCOPE_PIDS = frozenset({"03a4", "0399"})


@pytest.fixture
def scope_bench(sysfs):
    """The bench's scope (devnum 7) and a 2230 on one hub."""
    sysfs.add(0, "3-2.1", vid="0699", pid="03a4", serial="C000000", devnum=7)
    sysfs.add(1, "3-2.2")  # the 2230
    return sysfs


@pytest.fixture
def writes(monkeypatch):
    """Every write to a device's ``authorized`` file, as (usb path, value), in order.
    The real write still happens."""
    log: list[tuple[str, str]] = []
    real = discovery._write_authorized

    def record(directory: Path, value: str) -> None:
        log.append((directory.name, value))
        real(directory, value)

    monkeypatch.setattr(discovery, "_write_authorized", record)
    return log


def test_finds_a_usb_device_by_vendor_product_set_and_serial(scope_bench):
    found = find_usb_device("0699", SCOPE_PIDS, "C000000", sysfs_root=scope_bench.root)
    assert found == SCOPE
    assert (
        find_usb_device(
            "0699", frozenset({"03A4"}), "C000000", sysfs_root=scope_bench.root
        )
        == SCOPE
    )  # IDs compare case-insensitively
    # The serial exactly; another product set; another vendor.
    for vid, pids, serial in (
        ("0699", SCOPE_PIDS, "c000000"),
        ("0699", frozenset({"0399"}), "C000000"),
        ("05e6", SCOPE_PIDS, "C000000"),
    ):
        assert find_usb_device(vid, pids, serial, sysfs_root=scope_bench.root) is None
    with pytest.raises(TypeError, match="pids"):
        find_usb_device("0699", "03a4", "C000000", sysfs_root=scope_bench.root)


def test_finds_a_usb_device_whose_node_is_gone(scope_bench):
    # Deauthorized, or its node closed and removed: the device itself is still found.
    scope_bench.remove_node(0, "3-2.1")
    found = find_usb_device("0699", SCOPE_PIDS, "C000000", sysfs_root=scope_bench.root)
    assert found == SCOPE
    assert SysfsUsb(scope_bench.root).has_node(SCOPE) is False
    scope_bench.add_node(0, "3-2.1")
    assert SysfsUsb(scope_bench.root).has_node(SCOPE) is True


def test_a_usb_device_is_found_by_serial_not_by_port(scope_bench):
    scope_bench.remove(0, "3-2.1")
    scope_bench.add(5, "3-2.4", vid="0699", pid="03a4", serial="C000000", devnum=12)
    found = find_usb_device("0699", SCOPE_PIDS, "C000000", sysfs_root=scope_bench.root)
    assert found == UsbDevice("3-2.4", "0699", "03a4", "C000000", 12)
    assert SysfsUsb(scope_bench.root).has_node(SCOPE) is False  # not on 3-2.1 now


def test_two_usb_devices_with_one_serial_are_ambiguous(scope_bench):
    scope_bench.add(2, "3-2.3", vid="0699", pid="0399", serial="C000000")
    with pytest.raises(DiscoveryError, match="3-2.1.*3-2.3"):
        find_usb_device("0699", SCOPE_PIDS, "C000000", sysfs_root=scope_bench.root)


def test_no_usb_devices_at_all(tmp_path):
    assert find_usb_device("0699", SCOPE_PIDS, "C000000", sysfs_root=tmp_path) is None


def test_reauthorize_writes_zero_then_one_after_identity_check(scope_bench, writes):
    seen = []

    def sleep(seconds):
        seen.append((seconds, scope_bench.attribute("3-2.1", "authorized")))

    reauthorize(SCOPE, sysfs_root=scope_bench.root, sleep=sleep)
    assert REAUTHORIZE_PAUSE_S == 2.0
    assert writes == [("3-2.1", "0"), ("3-2.1", "1")]
    assert seen == [(2.0, "0")]  # deauthorized for the whole pause
    assert scope_bench.attribute("3-2.1", "authorized") == "1"
    assert scope_bench.attribute("3-2.2", "authorized") == "1"  # the 2230 untouched


@pytest.mark.parametrize(
    "device",
    [
        replace(SCOPE, serial="C000001"),
        replace(SCOPE, pid="0399"),
        replace(SCOPE, vid="05e6"),
        replace(SCOPE, devnum=8),  # it re-enumerated since it was found
        replace(SCOPE, usb_path="3-2.9"),  # nothing there
    ],
    ids=["serial", "pid", "vid", "devnum", "gone"],
)
def test_reauthorize_refuses_a_mismatched_device(scope_bench, writes, device):
    with pytest.raises(DiscoveryError, match="nothing was written"):
        reauthorize(device, sysfs_root=scope_bench.root, sleep=lambda s: None)
    assert writes == []
    assert scope_bench.attribute("3-2.1", "authorized") == "1"


def test_a_pid_outside_the_set_is_never_found_so_never_reauthorized(scope_bench):
    found = find_usb_device(
        "0699", frozenset({"0399"}), "C000000", sysfs_root=scope_bench.root
    )
    assert found is None


def test_reauthorize_fails_if_device_replaced_during_wait(scope_bench, writes):
    def replaced(seconds):
        scope_bench.set_attribute("3-2.1", "serial", "C000099")

    with pytest.raises(DiscoveryError, match="C000099") as raised:
        reauthorize(SCOPE, sysfs_root=scope_bench.root, sleep=replaced)
    assert "written back" in str(raised.value)
    assert writes == [("3-2.1", "0"), ("3-2.1", "1")]
    assert scope_bench.attribute("3-2.1", "authorized") == "1"


def test_reauthorize_fails_if_device_vanished_during_wait(scope_bench, writes):
    def unplugged(seconds):
        scope_bench.remove(0, "3-2.1")

    with pytest.raises(DiscoveryError, match="gone"):
        reauthorize(SCOPE, sysfs_root=scope_bench.root, sleep=unplugged)
    assert writes == [("3-2.1", "0")]  # nothing to write back to


def test_an_interrupted_pause_still_writes_one_back(scope_bench, writes):
    def interrupted(seconds):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        reauthorize(SCOPE, sysfs_root=scope_bench.root, sleep=interrupted)
    assert writes == [("3-2.1", "0"), ("3-2.1", "1")]


def test_a_write_error_names_its_errno(scope_bench, monkeypatch):
    real_open = os.open

    def no_access(path, flags, *args, **kwargs):
        if Path(path).name == "authorized":
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", no_access)
    with pytest.raises(DiscoveryError, match="EACCES") as raised:
        reauthorize(SCOPE, sysfs_root=scope_bench.root, sleep=lambda s: None)
    assert "udev rule" in str(raised.value)
    assert scope_bench.attribute("3-2.1", "authorized") == "1"


@pytest.mark.parametrize("value", ["0", "1"], ids=["deauthorize", "start-up"])
def test_writes_stay_on_the_identity_checked_device(tmp_path, monkeypatch, value):
    """Another device takes the scope's USB path between the identity check and
    the write to ``authorized``: the write still reaches the device that was
    checked (its sysfs directory, held open), never the newcomer."""
    port = tmp_path / "bus" / "usb" / "devices" / "3-2.1"
    newcomer = tmp_path / "newcomer"
    for directory, vid, pid, serial, devnum in (
        (port, "0699", "03a4", "C000000", "7"),
        (newcomer, "05e6", "2230", "1234567", "8"),
    ):
        directory.mkdir(parents=True)
        for name, text in (
            ("idVendor", vid),
            ("idProduct", pid),
            ("serial", serial),
            ("devnum", devnum),
            ("authorized", "1"),
        ):
            (directory / name).write_text(text)
    newcomers = (newcomer / "authorized").stat().st_ino
    reached_newcomer = []
    real_open, real_write = os.open, os.write

    def swap_at_the_write(path, flags, *args, **kwargs):
        if (
            Path(path).name == "authorized"
            and flags & os.O_ACCMODE == os.O_WRONLY
            and newcomer.exists()
        ):
            port.rename(tmp_path / "unplugged")
            newcomer.rename(port)
        return real_open(path, flags, *args, **kwargs)

    def write(fd, data):
        if os.fstat(fd).st_ino == newcomers:
            reached_newcomer.append(data)
        return real_write(fd, data)

    monkeypatch.setattr(os, "open", swap_at_the_write)
    monkeypatch.setattr(os, "write", write)
    try:
        if value == "0":
            reauthorize(SCOPE, sysfs_root=tmp_path, sleep=lambda seconds: None)
        else:
            discovery.authorize(SCOPE, sysfs_root=tmp_path)
    except DiscoveryError:
        pass
    assert reached_newcomer == []


@pytest.fixture
def fail_ones(monkeypatch):
    """Every write of 1 to ``authorized`` fails, as without the udev rule."""
    real = discovery._write_authorized

    def write(directory, value: str) -> None:
        if value == "1":
            raise DiscoveryError(f"couldn't write 1 to {directory.name}: EACCES")
        real(directory, value)

    monkeypatch.setattr(discovery, "_write_authorized", write)


def test_a_failed_write_of_one_says_the_device_may_be_deauthorized(
    scope_bench, fail_ones
):
    with pytest.raises(DiscoveryError, match="may still be deauthorized") as raised:
        reauthorize(SCOPE, sysfs_root=scope_bench.root, sleep=lambda s: None)
    assert raised.value.deauthorized is True
    assert scope_bench.attribute("3-2.1", "authorized") == "0"
    with pytest.raises(DiscoveryError) as raised:
        discovery.authorize(SCOPE, sysfs_root=scope_bench.root)
    assert raised.value.deauthorized is True
    # Refused before any write, or with the device gone: nothing is left to restore.
    with pytest.raises(DiscoveryError) as raised:
        discovery.authorize(replace(SCOPE, devnum=8), sysfs_root=scope_bench.root)
    assert raised.value.deauthorized is False

    def unplugged(seconds):
        scope_bench.remove(0, "3-2.1")

    scope_bench.set_attribute("3-2.1", "authorized", "1")
    with pytest.raises(DiscoveryError, match="gone") as raised:
        reauthorize(SCOPE, sysfs_root=scope_bench.root, sleep=unplugged)
    assert raised.value.deauthorized is False


def test_a_failed_write_back_says_the_device_may_be_deauthorized(
    scope_bench, fail_ones
):
    def replaced(seconds):
        scope_bench.set_attribute("3-2.1", "serial", "C000099")

    with pytest.raises(DiscoveryError, match="writing 1 back failed") as raised:
        reauthorize(SCOPE, sysfs_root=scope_bench.root, sleep=replaced)
    assert raised.value.deauthorized is True


@pytest.mark.parametrize("ones_fail", [False, True], ids=["written back", "not"])
def test_a_failed_check_after_the_pause_writes_one_back_and_says_so(
    scope_bench, writes, monkeypatch, ones_fail
):
    """The identity check after the pause can't read the device: 1 is still written
    back, and the error says whether the device may be left deauthorized."""
    read_at = discovery._read_at

    def second_check_fails(directory, name):
        if writes == [("3-2.1", "0")]:
            raise OSError(errno.EIO, "the check after the pause couldn't read it")
        return read_at(directory, name)

    record = discovery._write_authorized  # the writes fixture's

    def write(directory, value: str) -> None:
        if ones_fail and value == "1":
            writes.append((directory.name, value))
            raise DiscoveryError(f"couldn't write 1 to {directory.name}: EACCES")
        record(directory, value)

    monkeypatch.setattr(discovery, "_read_at", second_check_fails)
    monkeypatch.setattr(discovery, "_write_authorized", write)
    with pytest.raises(DiscoveryError, match="couldn't read it") as raised:
        reauthorize(SCOPE, sysfs_root=scope_bench.root, sleep=lambda s: None)
    assert writes == [("3-2.1", "0"), ("3-2.1", "1")]
    assert raised.value.deauthorized is ones_fail
    assert scope_bench.attribute("3-2.1", "authorized") == ("0" if ones_fail else "1")


def test_device_at_reads_the_device_on_a_usb_path(scope_bench):
    usb = SysfsUsb(scope_bench.root)
    assert usb.device_at("3-2.1") == SCOPE
    assert usb.device_at("3-2.9") is None


def test_authorize_finishes_a_half_done_reauthorization(scope_bench, writes):
    usb = SysfsUsb(scope_bench.root)
    scope_bench.set_attribute("3-2.1", "authorized", "0")
    with pytest.raises(DiscoveryError, match="nothing was written"):
        usb.authorize(replace(SCOPE, serial="C000001"))
    assert writes == []
    usb.authorize(SCOPE)
    assert writes == [("3-2.1", "1")]
    assert scope_bench.attribute("3-2.1", "authorized") == "1"


def test_sysfs_usb_is_the_functions_on_its_root(scope_bench, writes):
    usb = SysfsUsb(scope_bench.root)
    assert usb.find("0699", SCOPE_PIDS, "C000000") == SCOPE
    pauses = []
    usb.reauthorize(SCOPE, sleep=pauses.append)
    assert pauses == [2.0]
    assert writes == [("3-2.1", "0"), ("3-2.1", "1")]


CABLE = {"vid": "0403", "pid": "6001", "usb_serial": "A1B2C3D4"}  # an FTDI cable
HUB_IDS = {"hub": ("05e3", "0610"), "root hub": ("1d6b", "0002")}


class FakeTtys(FakeSysfs):
    """A fake sysfs with the tty class, laid out as the kernel lays it out.

    A USB-serial converter's tty (``ttyUSBn``, from ftdi_sio or pl2303) sits below
    a port device, which sits below the cable's interface (``3-2.1:1.0/ttyUSB0``).
    A CDC ACM tty (``ttyACMn``) sits below the interface itself. Either way the USB
    device with the cable's IDs and serial is further up, and the hubs above it have
    IDs of their own. The tree also has a virtual console and an on-board port,
    neither of them USB.
    """

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        ttys = root / "class" / "tty"
        ttys.mkdir()
        console = root / "devices" / "virtual" / "tty" / "tty0"  # no device link
        console.mkdir(parents=True)
        (ttys / "tty0").symlink_to(os.path.relpath(console, ttys))
        port = root / "devices" / "platform" / "serial8250" / "tty" / "ttyS0"
        port.mkdir(parents=True)
        (port / "device").symlink_to("../../../serial8250")
        (ttys / "ttyS0").symlink_to(os.path.relpath(port, ttys))

    def add_cable(
        self,
        name: str,
        usb_path: str,
        vid: str = CABLE["vid"],
        pid: str = CABLE["pid"],
        serial: str | None = CABLE["usb_serial"],
    ) -> None:
        usb_dev = self._usb_dir(usb_path)
        usb_dev.mkdir(parents=True)
        for attribute, value in (("idVendor", vid), ("idProduct", pid)):
            (usb_dev / attribute).write_text(value + "\n")
        if serial is not None:
            (usb_dev / "serial").write_text(serial + "\n")
        for hub in usb_dev.parents:  # up to and including the root hub, usbN
            root_hub = hub.name.startswith("usb")
            hub_vid, hub_pid = HUB_IDS["root hub" if root_hub else "hub"]
            (hub / "idVendor").write_text(hub_vid + "\n")
            (hub / "idProduct").write_text(hub_pid + "\n")
            if root_hub:
                break
        interface = usb_dev / f"{usb_path}:1.0"
        device = interface if name.startswith("ttyACM") else interface / name
        class_device = device / "tty" / name
        class_device.mkdir(parents=True)
        (class_device / "device").symlink_to(os.path.relpath(device, class_device))
        entry = self.root / "class" / "tty" / name
        entry.symlink_to(os.path.relpath(class_device, entry.parent))

    def find_cable(self, vid: str, pid: str, usb_serial: str) -> DeviceNode | None:
        return discovery.find_serial(
            vid, pid, usb_serial, sysfs_root=self.root, dev_root=self.dev
        )


@pytest.fixture
def ttys(tmp_path):
    return FakeTtys(tmp_path / "sys")


def test_find_serial_matches_ids_and_serial(ttys):
    ttys.add_cable("ttyUSB0", "3-2.1", serial="B5C6D7E8")  # another FTDI cable
    ttys.add_cable("ttyUSB1", "3-2.3")
    # A node torn down mid-scan: its link leads nowhere, so it has no USB device.
    (ttys.root / "class" / "tty" / "ttyUSB2").symlink_to("../../devices/gone")
    assert ttys.find_cable(**CABLE) == DeviceNode(
        path=ttys.dev / "ttyUSB1",
        usb_path="3-2.3",
        vid="0403",
        pid="6001",
        usb_serial="A1B2C3D4",
    )


def test_find_serial_ids_compare_case_insensitively(ttys):
    ttys.add_cable("ttyUSB0", "3-2.1", vid="067b", pid="23a3")  # a PL2303 cable
    node = ttys.find_cable("067B", "23A3", "A1B2C3D4")
    assert node is not None
    assert (node.path, node.vid, node.pid) == (ttys.dev / "ttyUSB0", "067b", "23a3")
    assert ttys.find_cable("067b", "23a3", "a1b2c3d4") is None  # the serial is exact


def test_find_serial_two_matches_is_refused(ttys):
    ttys.add_cable("ttyUSB1", "3-2.2")
    ttys.add_cable("ttyUSB0", "3-2.1")  # a second cable with the same serial
    with pytest.raises(DiscoveryError, match="ttyUSB0 at 3-2.1.*ttyUSB1 at 3-2.2"):
        ttys.find_cable(**CABLE)


def test_find_serial_no_match_is_none(ttys, tmp_path):
    assert ttys.find_cable(**CABLE) is None  # nothing plugged in
    ttys.add_cable("ttyUSB0", "3-2.1")
    ttys.add_cable("ttyUSB1", "3-2.2", serial=None)
    assert ttys.find_cable("0403", "6001", "A1B2C3D") is None
    assert ttys.find_cable("0403", "6001", "B5C6D7E8") is None
    assert ttys.find_cable("0403", "6015", "A1B2C3D4") is None
    assert ttys.find_cable("067b", "6001", "A1B2C3D4") is None
    # A machine with no tty class at all.
    empty = tmp_path / "empty"
    empty.mkdir()
    assert discovery.find_serial(**CABLE, sysfs_root=empty) is None


def test_find_serial_refuses_a_blank_serial(ttys):
    ttys.add_cable("ttyUSB0", "3-2.1", serial=None)  # a cable with no serial
    for blank in ("", "  "):
        with pytest.raises(DiscoveryError) as raised:
            ttys.find_cable("0403", "6001", blank)
        assert str(raised.value) == (
            "the cable reports no USB serial number; use one that does, "
            "such as an FTDI cable"
        )


def test_find_serial_finds_ttyacm(ttys):
    ttys.add_cable("ttyACM0", "3-2.4", vid="2341", pid="0043")  # CDC ACM
    ttys.add_cable("ttyUSB0", "3-2.1", serial="B5C6D7E8")
    assert ttys.find_cable("2341", "0043", "A1B2C3D4") == DeviceNode(
        path=ttys.dev / "ttyACM0",
        usb_path="3-2.4",
        vid="2341",
        pid="0043",
        usb_serial="A1B2C3D4",
    )
