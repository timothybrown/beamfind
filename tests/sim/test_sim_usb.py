"""SimUsb, a simulated device's USB link, and the App's use of it in simulate mode.

What the seam models follows the kernel where the bench hasn't spoken: a
re-authorization keeps the device's devnum and USB path (``drivers/usb/core/
sysfs.c``, as ``transports/discovery.py`` cites it), while a replug or power cycle
gives a new devnum. The bench showed the scope coming back from a
re-authorization as a new connection (docs/Instruments.md, 2026-12-13 13:10Z and
13:36Z). The rest is in the seam's SIM_ASSUMPTIONS, marked not yet settled.
"""

import builtins
import logging
import os
import re

import pytest
import test_server as srv
from conftest import INTERNAL, FakeClock, sim_assumptions
from scope.conformance import SERIAL, scope_unit

from beamfind.app import App
from beamfind.config import BenchConfig
from beamfind.instruments.tek_mso2000 import TekMSO2000Family
from beamfind.journal import Journal
from beamfind.kernlog import kernel_lines as real_kernel_lines
from beamfind.sim import usb as sim_usb
from beamfind.sim.tek_mso2000 import SimMSO2000
from beamfind.sim.usb import (
    FIRST_DEVNUM,
    NO_KERNEL_LOG,
    NODE_SETTLE_S,
    SIM_USB_PATH,
    SimUsb,
    kernel_lines,
)
from beamfind.transports.discovery import (
    REAUTHORIZE_PAUSE_S,
    DiscoveryError,
    SysfsUsb,
    UsbDevice,
)

SIM_ASSUMPTIONS = sim_assumptions("usb")

VID, PID = "0699", "03A4"  # the MSO2024B's row (Prog Table 1-2, p. 1-4)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def scope(clock) -> SimMSO2000:
    return SimMSO2000(serial=SERIAL, clock=clock.monotonic)


@pytest.fixture
def seam(scope, clock) -> SimUsb:
    return SimUsb(scope, vid=VID, pid=PID, usb_serial=SERIAL, clock=clock.monotonic)


def reauthorizations(scope: SimMSO2000) -> list:
    return [e for e in scope.log if e.kind == "reauthorize"]


def test_it_finds_the_device_by_its_ids_and_serial(seam):
    device = seam.find("0699", ["03a4", "0399"], SERIAL)
    assert device is not None
    assert (device.usb_path, device.vid, device.pid, device.serial) == (
        SIM_USB_PATH,
        VID,
        PID,
        SERIAL,
    )
    assert device.devnum == FIRST_DEVNUM
    assert seam.find("05e6", ["03a4"], SERIAL) is None
    assert seam.find("0699", ["0399"], SERIAL) is None
    assert seam.find("0699", ["03a4"], "C000001") is None
    assert seam.device_at(SIM_USB_PATH) == device
    assert seam.device_at("1-2") is None
    assert seam.has_node(device)


def test_an_unplugged_device_is_absent_and_comes_back_with_a_new_devnum(seam, scope):
    before = seam.current
    scope.gone = True
    assert seam.current is None
    assert seam.find("0699", ["03a4"], SERIAL) is None
    assert seam.device_at(SIM_USB_PATH) is None
    assert not seam.has_node(before)
    scope.gone = False
    after = seam.current
    assert after.devnum == before.devnum + 1
    assert not seam.has_node(before) and seam.has_node(after)


def test_a_power_cycle_gives_a_new_devnum(seam, scope):
    before = seam.current
    scope.power_cycle()
    after = seam.current
    assert after.devnum == before.devnum + 1
    assert after.usb_path == before.usb_path
    assert not seam.has_node(before)
    assert seam.current == after  # asked again, the same


def test_reauthorizing_resets_the_link_and_keeps_the_devnum(seam, scope):
    # The scope hangs on an unanswered read and stays hung through waiting and
    # reopening; re-authorizing brings it back as a new connection (bench
    # 2026-12-13 13:10Z and 13:36Z), on the same devnum (the kernel's sysfs code).
    scope.on_unanswered_read()
    assert scope.stalled
    device = seam.current
    connection = scope.connection
    slept: list[float] = []
    seam.reauthorize(device, sleep=slept.append)
    assert slept == [REAUTHORIZE_PAUSE_S]
    assert scope.connection == connection + 1
    assert not scope.stalled
    [event] = reauthorizations(scope)
    assert event.detail["identity"] == {
        "usb_path": SIM_USB_PATH,
        "vid": VID,
        "pid": PID,
        "serial": SERIAL,
        "devnum": device.devnum,
    }
    assert seam.current == device  # the same path and devnum


def test_the_node_is_gone_while_the_device_is_deauthorized(seam, scope, clock):
    # The stricter guess: no usbtmc node from the 0 written until a moment after
    # the 1, while the device stays on its path and devnum throughout.
    device = seam.current
    assert seam.has_node(device)
    seen: list[tuple[UsbDevice | None, bool]] = []

    def pause(seconds: float) -> None:
        seen.append((seam.current, seam.has_node(device)))
        clock.sleep(seconds)

    seam.reauthorize(device, sleep=pause)
    assert seen == [(device, False)]
    assert seam.current == device
    assert not seam.has_node(device)  # settling
    clock.sleep(NODE_SETTLE_S / 2)
    assert not seam.has_node(device)
    clock.sleep(NODE_SETTLE_S / 2)
    assert seam.has_node(device)


def test_a_reauthorization_that_leaves_it_hung_still_keeps_the_devnum():
    scope = SimMSO2000(serial=SERIAL, reauthorize_recovers=False)
    seam = SimUsb(scope, vid=VID, pid=PID, usb_serial=SERIAL)
    scope.on_unanswered_read()
    device = seam.current
    seam.reauthorize(device, sleep=lambda s: None)
    assert scope.stalled
    assert seam.current == device
    scope.power_cycle()
    assert seam.current.devnum == device.devnum + 1


def test_reauthorizing_another_device_is_refused_with_nothing_done(seam, scope):
    stale = seam.current
    scope.power_cycle()
    slept: list[float] = []
    with pytest.raises(DiscoveryError, match="nothing was written") as caught:
        seam.reauthorize(stale, sleep=slept.append)
    assert not caught.value.deauthorized
    assert slept == [] and reauthorizations(scope) == []


def test_a_device_that_changes_during_the_pause_isnt_reauthorized(seam, scope):
    device = seam.current
    seam.reauthorize(device, sleep=lambda s: scope.power_cycle())
    assert seam.has_node(seam.current) and seam.current != device
    with pytest.raises(DiscoveryError, match="gone") as caught:
        seam.reauthorize(seam.current, sleep=lambda s: setattr(scope, "gone", True))
    assert not caught.value.deauthorized
    assert reauthorizations(scope) == []


def test_a_device_without_reauthorize_is_refused():
    class NoReauthorize:
        gone = False
        connection = 0

    seam = SimUsb(NoReauthorize(), vid=VID, pid=PID, usb_serial=SERIAL)
    with pytest.raises(DiscoveryError, match="can't be re-authorized"):
        seam.reauthorize(seam.current, sleep=lambda s: None)


def test_authorize_checks_the_device_and_changes_nothing(seam, scope):
    device = seam.current
    connection = scope.connection
    seam.authorize(device)
    assert scope.connection == connection and reauthorizations(scope) == []
    scope.power_cycle()
    with pytest.raises(DiscoveryError, match="refused to authorize"):
        seam.authorize(device)


def test_the_seam_never_touches_the_filesystem(seam, scope, monkeypatch):
    """No call reads or writes a file: the real /sys is never reached."""

    def refused(*args, **kwargs):
        raise AssertionError(f"a file was opened: {args!r}")

    monkeypatch.setattr(builtins, "open", refused)
    monkeypatch.setattr(os, "open", refused)
    device = seam.find("0699", ["03a4"], SERIAL)
    seam.device_at(SIM_USB_PATH)
    seam.has_node(device)
    seam.reauthorize(device, sleep=lambda s: None)
    seam.authorize(seam.current)
    assert kernel_lines(SIM_USB_PATH, 0.0) == [NO_KERNEL_LOG]


SETTLED_BY = {
    "Where it sits:": None,
    "Re-authorizing:": None,
    "Replugs and power cycles:": None,
}


def test_sim_assumptions_name_what_settles_them():
    # The simulators' rule: each entry says once whether the bench has settled it,
    # and none names anything internal.
    found = {}
    for assumption in SIM_ASSUMPTIONS:
        keys = [key for key in SETTLED_BY if assumption.startswith(key)]
        assert len(keys) == 1, assumption
        settled = re.findall(r"Settled on the bench \(([^)]*)\)\.", assumption)
        unsettled = assumption.count("Not yet settled on the bench")
        assert len(settled) + unsettled == 1, assumption
        assert not INTERNAL.search(assumption), assumption
        assert keys[0] not in found, assumption
        found[keys[0]] = settled[0] if settled else None
    assert found == SETTLED_BY


# --- The App in simulate mode -------------------------------------------------------


@pytest.mark.anyio
async def test_a_simulated_scope_gets_the_simulated_usb_link(tmp_path):
    """Simulated, a unit that leaves a quarantine by re-enumeration gets a SimUsb
    around its simulated device, its transports carry the seam's USB path, and its
    kernel log is the simulated one; a supply, which leaves a quarantine through
    bench_safe, gets no USB access, as before. Nothing reads the real kernel log."""
    clock = FakeClock()
    scope = SimMSO2000(serial=SERIAL, clock=clock.monotonic)
    app = App(
        BenchConfig(
            units={
                **srv.example(tmp_path).units,
                "scope": scope_unit(TekMSO2000Family),
            },
            state_dir=tmp_path,
        ),
        simulate=True,
        sims={"supply": srv.sim_on(clock), "scope": scope},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )
    async with srv.running(app):
        await srv.settle(app)
        worker = app.workers["scope"]
        assert isinstance(worker._usb, SimUsb)
        assert not isinstance(worker._usb, SysfsUsb)
        assert worker._usb.device is scope
        assert (worker._usb.vid, worker._usb.pid) == ("0699", "03A4")
        assert worker._usb.serial == SERIAL
        assert worker._usb._clock == clock.monotonic  # the App's clock
        assert worker._usb_path == SIM_USB_PATH
        assert worker._recovery.link == worker._usb.current  # read as it opened
        assert worker._kernel_log is sim_usb.kernel_lines
        supply = app.workers["supply"]
        assert supply._usb is None
        assert supply._kernel_log is sim_usb.kernel_lines
        assert supply._kernel_log is not real_kernel_lines


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("usb_path", "devnum"),
    [("1-8.1", 41), (SIM_USB_PATH, FIRST_DEVNUM)],
    ids=["real-path", "sim-path"],
)
async def test_simulate_mode_leaves_a_pending_reauthorization_alone(
    tmp_path, caplog, usb_path, devnum
):
    """A re-authorization left half done names a real device, maybe still
    deauthorized: only the real service, with the real sysfs, can finish it. A
    simulated run on the same state directory leaves its record pending, writes
    nothing about it to the journal, and says in the log that it left it."""
    Journal(tmp_path).reauthorize_started(
        "scope", usb_path=usb_path, vid=VID, pid=PID, serial=SERIAL, devnum=devnum
    )
    clock = FakeClock()
    app = App(
        BenchConfig(units={"scope": scope_unit(TekMSO2000Family)}, state_dir=tmp_path),
        simulate=True,
        sims={"scope": SimMSO2000(serial=SERIAL, clock=clock.monotonic)},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )
    with caplog.at_level(logging.WARNING, logger="beamfind.workers"):
        async with srv.running(app):
            await srv.settle(app)
    pending = Journal(tmp_path).reauthorize_pending("scope")
    assert pending is not None and pending["usb_path"] == usb_path
    audit = (tmp_path / "audit.jsonl").read_text()
    assert "reauthorize_finished" not in audit
    assert "half done" not in audit  # no notice about it either
    assert "left it for the real service" in caplog.text
