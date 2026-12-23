"""Which requested cap a frozen service's explanations answer to."""

import asyncio
import threading

import pytest

from beamfind import daemon
from beamfind.config import load_bench
from tests.instruments import test_supply_limits_lower as lowers
from tests.instruments.test_supply_cap_targets import targets
from tests.instruments.test_supply_explanations import CH, LIVE, status
from tests.instruments.test_supply_limits_lower import fail_swap, lower, supply_notices
from tests.instruments.test_supply_limits_raise import optional_before_off, raise_to
from tests.test_server import connected, running, settle, text, wait_for

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("output_audit")]
bench, session = lowers.bench, lowers.session


@pytest.fixture(params=["2230"])
def layout(request):
    return request.param


def kept(lines):
    return [line for line in lines if line.startswith("CH1 cap ") and "tighter" in line]


async def reconnect(sim, client):
    mark = len(sim.received)
    sim.gone = True
    sim.gone = False
    lines = await status(client)
    assert "*IDN?" in sim.received[mark:]
    assert not any(s.startswith("VOLTAGE:LIMIT ") for s in sim.received[mark:])
    return lines


async def test_frozen_lower_still_waits_at_reconnect(bench, session, monkeypatch):
    """The running driver asks for 12 V. The lower asked for 3 V."""
    async with bench(audit=True, volts=12) as (old, sim, path, client):
        monkeypatch.setattr(old.drivers["supply"], "replace_unit", fail_swap)
        sim.panel_set_vlimit(CH, 12, True)
        sim.panel_enable(CH, True)
        sim.panel_on(CH)
        result = await lower(client, {CH: {"volts": 3}})
        assert result.is_error and old.frozen_reason and LIVE in text(result)
        assert load_bench(path).units["supply"].limits[CH]["volts"] == 3
        for lines in (await supply_notices(client), await status(client)):
            assert LIVE in lines and targets(lines) == ["3 V"]
        sim.panel_set_vlimit(CH, 5, True)
        lines = await reconnect(sim, client)
        # B0. The connect accepts 5 V, but it isn't tighter than the lower.
        assert not kept(lines) and targets(lines) == ["3 V"], lines
        assert LIVE in lines, lines
        off = await client.call_tool("supply_output_off", {})
        assert not off.is_error and not sim.master
        # Once a pair confirms the lower, a looser cap makes it wait again.
        for cap, waits in ((3, []), (5, ["3 V"])):
            sim.panel_set_vlimit(CH, cap, True)
            assert targets(await status(client)) == waits
    app = daemon.build_app(
        path,
        drivers_dir=path.parent / daemon.DRIVERS_FOLDER,
        simulate=True,
        sims={"supply": sim},
        monotonic=old.monotonic,
        sleep=old.sleep,
        wall=old.wall,
        hand_back_poll_s=None,
    )
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        assert not app.frozen_reason and sim.channels[CH].vlimit == 3
        lines = await status(client)
        assert LIVE not in lines and not targets(lines) and not kept(lines)
    sim.check_edges()


async def test_a_frozen_raise_keeps_the_limit_in_force(bench, monkeypatch):
    """The file now says 5 V, but a reconnect would still install 4 V."""
    async with bench(audit=True, volts=3) as (app, sim, _, client):
        sim.panel_set_vlimit(CH, 2, True)
        assert not (await raise_to(app, client, {CH: {"volts": 4}})).is_error
        monkeypatch.setattr(app.drivers["supply"], "replace_unit", fail_swap)
        result = await raise_to(app, client, {CH: {"volts": 5}})
        assert result.is_error and app.frozen_reason
        assert targets(await supply_notices(client)) == ["5 V"]  # as in the file
        data = (await client.call_tool("supply_status", {})).structured_content
        assert data["channels"][CH]["limits"]["volts"] == 4
        [step] = kept(data["notices"])
        assert "bench file's 4.0 V" in step and "lower its limit to 2 V" in step
        sim.panel_enable(CH, True)
        sim.panel_on(CH)
        sim.panel_set_vlimit(CH, 4.5, True)  # tight enough for 5 V, not for 4 V
        assert LIVE in await reconnect(sim, client)
        sim.panel_set_vlimit(CH, 2, True)  # not kept by a raise this time
        [line] = kept(await reconnect(sim, client))
        assert "bench file's 4.0 V" in line and "lower its limit" not in line


@pytest.mark.parametrize("refused", [True, False])
@pytest.mark.parametrize(
    "cap,active,waits,target",
    [
        (2, True, False, []),
        (3, True, False, []),
        (4, True, True, []),
        (5, True, True, []),
        (6, True, True, ["5 V"]),
        (2, False, True, ["5 V"]),
    ],
)
@pytest.mark.parametrize("layout", ["2230", "2220"])
async def test_frozen_raise_keeps_the_connect_bound(
    bench, layout, monkeypatch, refused, cap, active, waits, target
):
    """The connect still tries 3 V, even when a pair confirms the file's 5 V."""
    options = {} if refused else {"on_rename": fail_swap}
    async with bench(audit=True, volts=3, **options) as (app, sim, path, client):
        if refused:
            monkeypatch.setattr(app.drivers["supply"], "replace_unit", fail_swap)
        result = await raise_to(app, client, {CH: {"volts": 5}})
        assert result.is_error and app.frozen_reason
        assert load_bench(path).units["supply"].limits[CH]["volts"] == 5
        assert targets(await supply_notices(client)) == ["5 V"]
        sim.panel_set_vlimit(CH, cap, active)
        sim.panel_enable(CH, True)
        sim.panel_on(CH)
        for lines in (await reconnect(sim, client), await status(client)):
            assert targets(lines) == target, lines
            assert (LIVE in lines) == waits, lines
            expected = f"CH1 cap 2.0 V on the {layout} is tighter than the bench file's 3.0 V; kept"
            assert kept(lines) == ([expected] if active and cap == 2 else [])
        sim.panel_set_vlimit(CH, 3, True)
        lines = await status(client)
        assert LIVE not in lines and not kept(lines) and not targets(lines)


async def test_frozen_lower_yields_before_any_cap_work(bench, session, monkeypatch):
    async with bench(audit=True, volts=12) as (app, sim, path, client):
        sim.panel_set_vlimit(CH, 5, True)
        [previous] = kept(await reconnect(sim, client))
        monkeypatch.setattr(app.drivers["supply"], "replace_unit", fail_swap)
        commit = app.commit_bench
        release = threading.Event()

        def pause(*args):
            try:
                return commit(*args)
            finally:
                assert release.wait(10)

        monkeypatch.setattr(app, "commit_bench", pause)
        async with connected(app, "legacy", session) as other:
            change = asyncio.create_task(lower(client, {CH: {"volts": 3}}))
            try:
                await wait_for(lambda: app.frozen_reason)
                mark = len(sim.sent)
                stop = asyncio.create_task(other.call_tool("supply_output_off", {}))
                await wait_for(app.workers["supply"]._turn_off_waiting)
            finally:
                release.set()
            assert (await change).is_error and not (await stop).is_error
        assert optional_before_off(sim, mark) == []
        assert load_bench(path).units["supply"].limits[CH]["volts"] == 3
        assert not sim.master and sim.channels[CH].vlimit == 5
        views = (
            await supply_notices(client),
            await status(client),
            await reconnect(sim, client),
        )
        expected = (
            "CH1's cap wasn't installed: a turn-off was waiting, so the lower stopped"
            " once the bench file was written; it is installed at the next connection"
            " or output_on. The target for CH1 is 3 V"
        )
        for lines in views:
            assert targets(lines) == ["3 V"] and expected in lines
            assert previous not in lines and not kept(lines), lines
