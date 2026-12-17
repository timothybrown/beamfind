"""Evidence for the on-screen warning belongs to the current connection."""

import pytest
import test_server as srv
from scope import test_capture
from scope.test_capture import STOP

pytestmark = pytest.mark.anyio
bench = test_capture.bench


async def tool(r, name, **args):
    out = await r.client.call_tool(name, args)
    r.observer.check(args, out, name)
    assert not out.is_error, srv.text(out)
    return out.structured_content


@pytest.mark.parametrize("lease_kept", [False, True])
async def test_configure_stopped_single(bench, lease_kept):
    async with bench() as r:
        if lease_kept:
            await tool(r, "scope_configure", run=True)
        r.quiet()
        r.sim.trigger_mode = "NORM"
        r.sim.press_single()
        await tool(r, "scope_configure", run=False)
        assert not r.sim.record.complete and not r.sim.running
        assert r.driver.stopped_single(r.worker.state.generation)


@pytest.mark.parametrize("path", ["scope_configure", "scope_setup_restore"])
@pytest.mark.parametrize("initial", ["single", "continuous", "stopped"])
async def test_only_an_interrupted_single_sets_warning(bench, path, initial):
    async with bench() as r:
        snapshot = await tool(r, "scope_setup_snapshot")
        r.quiet()
        r.sim.trigger_mode = "NORM"
        if initial == "single":
            r.sim.press_single()
            r.clock.sleep(2)
            assert r.sim.trigger_state == "READY"
        elif initial == "continuous":
            r.sim.press_run()
        if path == "scope_configure":
            await tool(r, path, run=False)
        else:
            await tool(r, path, setup_id=snapshot["setup"]["id"])
        assert not r.sim.running
        generation = r.worker.state.generation
        assert r.driver.stopped_single(generation) == (initial == "single")
        assert not r.driver.stopped_single(generation + 1)
        await r.call(timeout_s=0, if_no_trigger="force")
        assert not r.driver.stopped_single(generation)


async def test_configure_ignored_stop_does_not_record_a_stop(bench):
    async with bench() as r:
        r.quiet()
        r.sim.trigger_mode = "NORM"
        r.sim.press_single()
        r.tap.drop = lambda cmd: cmd == STOP
        out = await tool(r, "scope_configure", run=False)
        assert r.sim.running and out["run"]["accepted"] is True
        assert not r.driver.stopped_single(r.worker.state.generation)


@pytest.mark.parametrize(
    "path", ["scope_configure", "scope_setup_restore", "scope_capture"]
)
async def test_finished_during_save(bench, path):
    async with bench() as r:
        args = {"run": False}
        if path == "scope_setup_restore":
            snap = await tool(r, "scope_setup_snapshot")
            args = {"setup_id": snap["setup"]["id"]}
        r.sim.trigger_mode = "NORM"
        r.sim.press_single()
        r.clock.sleep(0.5)
        assert r.sim.running
        if path == "scope_capture":
            # No new completed acquisition to clear a mistaken warning.
            r.tap.drop = lambda cmd: cmd == test_capture.RUN
            await r.call(refusal=test_capture.NOT_NEW)
        else:
            await tool(r, path, **args)
        assert r.sim.record.complete and not r.events("stop")
        assert not r.driver.stopped_single(r.worker.state.generation)


@pytest.mark.parametrize(
    "path", ["scope_configure", "scope_setup_restore", "scope_capture"]
)
async def test_single_started_during_save(bench, path):
    async with bench() as r:
        args = {"run": False}
        if path == "scope_setup_restore":
            snap = await tool(r, "scope_setup_snapshot")
            args = {"setup_id": snap["setup"]["id"]}
        r.sim.trigger_mode = "NORM"
        r.quiet()
        r.after("SET?", r.sim.press_single)
        if path == "scope_capture":
            r.tap.drop = lambda cmd: cmd == test_capture.RUN
            await r.call(refusal=test_capture.NOT_NEW)
        else:
            await tool(r, path, **args)
        assert r.events("stop") and not r.sim.record.complete
        assert r.driver.stopped_single(r.worker.state.generation)
        stops = [
            i for i, cmd in enumerate(r.sent) if cmd == STOP or cmd.startswith("*RST;")
        ]
        assert len(stops) == (2 if path == "scope_capture" else 1)
        for i in stops:
            assert r.sent[i - 2 : i] == ["ACQuire:STOPAfter?", test_capture.STATE]
            assert r.sent.index("SET?") < i - 2
