"""What the restart check makes of a load's input."""

from contextlib import asynccontextmanager
from functools import partial

import anyio
import pytest

from beamfind import daemon
from tests.instruments.test_owon_oel import ADAPTER
from tests.load.conformance import load_rig
from tests.test_server import settle, text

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


async def test_the_users_input_stays_on_through_a_restart(tmp_path):
    async with restartable(tmp_path) as (r, stop):
        r.turn_on()
        restarted = await r.tool("bench_restart")
        assert not restarted.is_error, text(restarted)
        said = "load: INPUT is on and isn't Beamfind's. The restart leaves it as it is."
        assert restarted.structured_content["left"] == [said] and stop.is_set()
        # One read, and the panel is handed straight back with the input as it was.
        assert r.sent == [ADAPTER.remote, ADAPTER.input, ADAPTER.local]
        assert r.sim.input_on and not ADAPTER.is_remote(r.sim)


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
    await settle(r.app)  # the panel is handed back behind it


@pytest.mark.parametrize(
    "arrange", [user_has_the_panel, a_stop_waits, set_aside, not_supported]
)
async def test_an_input_that_cannot_be_read_blocks_a_restart_if_beamfind_turned_it_on(
    tmp_path, monkeypatch, arrange
):
    """Without that only a load that's set aside does."""
    async with restartable(tmp_path) as (r, stop):
        await arrange(r, monkeypatch)
        r.mark()
        answer = await daemon.idle_answer(r.app, drain=False)
        aside = "load_input_off or bench_safe ends that" in str(answer)
        assert aside is not answer["idle"] and aside is (arrange is set_aside)
        assert aside or "INPUT is unknown" in str(answer["left"])
        r.state.begin(["INPUT"], r.clock.wall())
        said = await refusal(r, stop)
        assert "Beamfind turned INPUT on at" in said and "Ask the user" in said
        assert r.sent == []
        monkeypatch.undo()
