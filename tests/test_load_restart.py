"""What the restart check makes of a load's input."""

from contextlib import asynccontextmanager
from functools import partial

import anyio
import pytest

from beamfind import daemon
from tests.instruments.test_owon_oel import ADAPTER
from tests.load.conformance import load_rig
from tests.test_server import text

pytestmark = pytest.mark.anyio


@asynccontextmanager
async def restartable(tmp_path):
    """A load at rest, its input read off at start-up, in a service that systemd
    would start again. Yields the rig and the event that a restart sets."""
    async with load_rig(ADAPTER, tmp_path) as r:
        stop, file = anyio.Event(), r.app.bench_file
        r.app.restart = partial(
            daemon.restart_if_idle, r.app, stop, file.path, r.app.drivers_dir
        )
        assert r.live == "off" and not ADAPTER.is_remote(r.sim)
        r.mark()
        yield r, stop


async def refusal(r, stop):
    """What a refused bench_restart says."""
    result = await r.tool("bench_restart")
    assert result.is_error, text(result)
    assert not r.app.draining and not stop.is_set()
    return text(result)


async def test_a_panel_turn_on_since_the_last_read_blocks_a_restart(tmp_path):
    async with restartable(tmp_path) as (r, stop):
        r.turn_on()
        assert "load INPUT last read on" in await refusal(r, stop)
        # One read, and the panel is handed straight back with the input as it was.
        assert r.sent == [ADAPTER.remote, ADAPTER.input, ADAPTER.local]
        assert r.sim.input_on and not ADAPTER.is_remote(r.sim)


@pytest.mark.parametrize("way_out", ["load_input_off", "bench_safe"])
async def test_a_restart_with_the_input_on_is_refused_as_busy_with_the_way_out(
    tmp_path, way_out
):
    async with restartable(tmp_path) as (r, stop):
        r.turn_on()
        [_, reason] = (await refusal(r, stop)).split("can't restart now: ")
        assert reason.startswith("load: load INPUT last read on") and way_out in reason
        # What it says to do works on an input turned on at the panel.
        assert not (await r.tool(way_out)).is_error and not r.sim.input_on
        await r.tool("bench_release", instruments=["load"])  # load_input_off's lease
        restarted = await r.tool("bench_restart")
        assert not restarted.is_error, text(restarted)
        assert r.app.draining and stop.is_set()


async def user_has_the_panel(r, patcher):
    """The stop found the takeover and read off. Then the user turned it on."""
    await r.hold()
    ADAPTER.take_panel(r.sim)
    assert not (await r.tool("load_input_off")).is_error and r.live == "off"
    r.turn_on()


async def a_stop_waits(r, patcher):
    patcher.setattr(r.worker, "_turn_off_waiting", lambda: True)


async def set_aside(r, patcher):
    await r.quarantine()


async def not_supported(r, patcher):
    await r.unplug()
    ADAPTER.other_model(r.sim)
    assert not (await r.tool("load_status")).is_error


async def read_on(r):
    r.turn_on()
    assert not (await r.tool("load_status")).is_error and r.live == "on"


async def switched_off_when_on(r, patcher):
    await read_on(r)
    ADAPTER.switch_off(r.sim)


async def unplugged_when_on(r, patcher):
    await read_on(r)
    r.sim.gone = True


@pytest.mark.parametrize(
    ("arrange", "sent", "way_out"),
    [
        (user_has_the_panel, [], "after bench_reclaim"),
        (a_stop_waits, [], "load_status"),
        (set_aside, [], "so only bench_safe turns it off"),
        (not_supported, [], "at the panel, the user can run beamfind restart --force"),
        (
            switched_off_when_on,
            [ADAPTER.remote, ADAPTER.input, ADAPTER.identify],
            "last read on",
        ),
        (unplugged_when_on, [], "last read on"),
    ],
)
async def test_an_input_that_cannot_be_read_blocks_a_restart(
    tmp_path, monkeypatch, arrange, sent, way_out
):
    async with restartable(tmp_path) as (r, stop):
        await arrange(r, monkeypatch)
        r.mark()
        started = r.clock.monotonic()
        for _ in range(2):  # the second time, an absent load isn't asked again
            said = await refusal(r, stop)
            assert "INPUT" in said and "unknown" in said and way_out in said
            assert r.sent == sent
        assert r.clock.monotonic() - started < 10
        monkeypatch.undo()
