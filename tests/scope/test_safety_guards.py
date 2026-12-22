"""Deterministic cases for scope mutations, each with its own observable failure."""

import contextlib

import pytest
import test_server as srv
import test_workers_reenumeration
from conftest import FakeClock, FakeSysfs
from scope import test_capture
from scope.test_arm_fetch import RECONNECTED, arm, tool
from scope.test_capture import COUNT, FORCING, NOT_NEW, RUN
from scope.test_capture_timelines import replay
from scope.test_on_screen import ZERO, panel_single, partial
from scope.test_watch import KEY, poll, stamp, triggered

from beamfind.scope.capture import wait_ready
from beamfind.sim.kernel import SimKernelPort
from beamfind.sim.tek_mso2000 import Signal, SimMSO2000
from beamfind.transports.base import AmbiguousIO, ReplyContract, ReplyKind
from beamfind.transports.discovery import DiscoveryError, UsbDevice, reauthorize
from beamfind.transports.usbtmc import StbMode, UsbtmcTransport

pytestmark = pytest.mark.anyio
bench = test_capture.bench
make_rig = test_workers_reenumeration.make_rig
SCREEN = {"record": "on_screen", "channels": ["CH4"]}


async def test_missing_reset(bench):
    async with bench() as r:
        r.reply(COUNT, b"1", when=lambda: RUN in r.sent)
        out = await r.client.call_tool("scope_capture", {"channels": ["CH4"]})
        assert out.is_error and NOT_NEW in srv.text(out)


def test_held_ready_is_still_stale_after_the_fill():
    seq = replay(0.1, False, [(0, "READY", 0), (0.6, "READY", 0)])
    assert seq.ready_wall is None


def test_stale_trig_does_not_beat_the_arm():
    seq = replay(0.001, False, [(0.2, "TRIG", 0)])
    result = wait_ready(seq, pretrigger_s=seq.pretrigger_s, deadline=seq.ctx.clock())
    assert not result.triggered_first


async def test_force_label(bench):
    async with bench() as r:
        r.quiet()
        out = await r.client.call_tool(
            "scope_capture", {"channels": ["CH4"], **FORCING}
        )
        assert out.structured_content["trigger"] == "forced"


async def test_early_trigger(bench):
    async with bench() as r:
        await arm(r)
        await triggered(r)
        await poll(r)
        stamp(r, r.clock.wall())
        out = await r.client.call_tool("scope_fetch", {})
        assert out.is_error and "this record doesn't show it" in srv.text(out)


async def test_watch_saw_a_second_single(bench):
    async with bench() as r:
        await arm(r)
        await triggered(r)
        r.sim.signals["CH4"] = Signal()
        r.sim.press_single()
        await poll(r)
        out = await r.client.call_tool("scope_fetch", {})
        assert out.is_error and "the arm's watch saw" in srv.text(out)


async def test_fetch_after_reconnect(bench):
    async with bench() as r:
        await arm(r)
        # Let fetch itself discover the change of generation.
        r.worker.cancel_background(KEY)
        r.sim.gone = True
        assert (await r.client.call_tool("scope_status", {})).is_error
        r.sim.gone = False
        assert not (await r.client.call_tool("scope_status", {})).is_error
        out = await r.client.call_tool("scope_fetch", {"timeout_s": 0})
        assert out.is_error and RECONNECTED in srv.text(out)


async def test_continuous_run_after_arm(bench):
    async with bench() as r:
        await arm(r)
        r.sim.press_stop()
        r.sim.press_run()
        out = await r.client.call_tool("scope_fetch", {"timeout_s": 0})
        assert out.is_error and "set to run continuously" in srv.text(out)


async def test_auto_at_settings_read(bench):
    async with bench() as r:
        r.reply(
            "TRIGger:A:MODe?", b"AUTO", when=lambda: RUN in r.sent and not r.sim.running
        )
        out = await r.client.call_tool("scope_capture", {"channels": ["CH4"]})
        assert out.is_error and "trigger mode was changed at the panel" in srv.text(out)


async def test_zero_count_warning(bench):
    async with bench() as r:
        panel_single(r)
        r.sim.turn("CH4:SCALE", "2")
        r.clock.sleep(1.1)
        out = await r.client.call_tool("scope_capture", SCREEN)
        assert ZERO in out.structured_content["warnings"]


async def test_off_channel_stays_off(bench):
    async with bench() as r:
        panel_single(r)
        out = await r.client.call_tool("scope_capture", dict(SCREEN, channels=["CH1"]))
        assert out.is_error and "CH1 is off" in srv.text(out)
        assert "CH1 is off, so its record can't be read" in srv.text(out)
        assert not r.sim.channels["CH1"].on


async def test_partial_average(bench):
    async with bench() as r:
        r.average()
        await tool(r, "scope_status")
        partial(r, 1)
        r.sim.press_stop()
        out = await r.client.call_tool("scope_capture", SCREEN)
        assert out.is_error and "partial Average" in srv.text(out)


async def test_write_during_arm(bench):
    async with bench() as r:
        await arm(r)
        out = await r.client.call_tool("scope_configure", {"run": True})
        assert out.is_error and "pending arm" in srv.text(out)


def test_identity_before_deauthorization(tmp_path):
    usb = FakeSysfs(tmp_path / "sys")
    usb.add(0, "3-2.1", vid="0699", pid="03a4", serial="C000000", devnum=7)
    wrong = UsbDevice(
        usb_path="3-2.1", vid="0699", pid="0399", serial="C000000", devnum=7
    )
    paused = []  # what it says once the 0 is written
    with contextlib.suppress(DiscoveryError):
        reauthorize(
            wrong,
            sysfs_root=usb.root,
            sleep=lambda s: paused.append(usb.attribute("3-2.1", "authorized")),
        )
    assert paused == []


def test_timeout_ends_reads():
    clock = FakeClock()
    sim = SimMSO2000(clock=clock.monotonic)
    port = SimKernelPort(sim, clock.monotonic, clock.sleep)
    transport = UsbtmcTransport(
        lambda: port, StbMode.NONE, clock=clock.monotonic, sleep=clock.sleep
    )
    transport.open()
    try:
        # SET? takes 3.22 s. Its late reply would arrive during a drain read.
        deadline = clock.monotonic() + 2
        transport.send("HEADer OFF", deadline)
        transport.send("SET?", deadline)
        with pytest.raises(AmbiguousIO):
            transport.receive(ReplyContract(ReplyKind.LINE), deadline)
        assert port.read_calls == 1
    finally:
        transport.close()


async def test_no_probe_after_failed_reauthorization(make_rig):
    rig = make_rig()
    rig.refuse_writes = True
    await rig.initialize()
    mark = len(rig.events)
    await rig.hang()
    assert rig.since(mark, "open") == []


async def test_identity_deadline_after_restore(bench):
    async with bench() as r:
        snapshot = await tool(r, "scope_setup_snapshot")
        mark = len(r.sim.log)
        out = await r.client.call_tool(
            "scope_setup_restore", {"setup_id": snapshot["setup"]["id"]}
        )
        identity = next(
            e.detail["seq"]
            for e in r.sim.log[mark:]
            if e.kind == "command" and e.detail["text"] == "*IDN?"
        )
        read = next(r for r in r.observer.history.reads if r.command == identity)
        assert read.timeout_s >= 30
        assert not out.is_error, srv.text(out)
