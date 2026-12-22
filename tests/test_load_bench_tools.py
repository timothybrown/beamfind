"""The service's part in stopping a load: draining, refusals and bench_safe's report."""

import inspect

import pytest

from beamfind import bench_tools
from beamfind.server import RESTARTING
from beamfind.workers import Health
from tests.instruments.test_owon_oel import ADAPTER
from tests.load.conformance import load_rig
from tests.test_server import connected, text


@pytest.fixture
async def load(tmp_path):
    async with load_rig(ADAPTER, tmp_path) as rig:
        yield rig


@pytest.mark.anyio
async def test_input_off_sends_inp_0_while_the_service_drains(load):
    ADAPTER.on_off(load.sim)
    await load.reserve(load.other)  # past a lease too, as bench_safe goes
    load.app.draining = True
    load.worker.drain()
    load.mark()

    # Only the turn-off gets through, and only with its own arguments.
    refused = await load.tool("load_configure")
    assert refused.is_error and text(refused) == RESTARTING
    refused = await load.tool("load_input_off", channels=["INPUT"])
    assert refused.is_error and "bench_safe" in text(refused)
    assert load.sent == [] and load.sim.input_on

    result = await load.tool("load_input_off")
    assert not result.is_error, text(result)
    assert "INP 0" in load.sent and not load.sim.input_on
    assert result.structured_content["outputs"] == {"INPUT": "off"}

    # One that fails here still names the way past it.
    load.tap.answers["INP?"] = [b""]
    failed = await load.tool("load_input_off")
    assert failed.is_error and "bench_safe" in text(failed)
    assert ADAPTER.panel_stop in text(failed)


@pytest.mark.anyio
async def test_a_refused_input_off_points_to_bench_safe(load):
    ADAPTER.on_off(load.sim)
    # At any other time the turn-off is an ordinary call: a lease refuses it.
    await load.reserve(load.other)
    load.mark()
    refused = await load.tool("load_input_off")
    assert refused.is_error and "bench_safe" in text(refused)
    assert load.sent == []

    # So does a load set aside after a fault, whoever holds it.
    await load.quarantine()
    load.mark()
    refused = await load.tool("load_input_off", load.other)
    assert refused.is_error and "bench_safe" in text(refused)
    assert ADAPTER.panel_stop in text(refused)
    assert load.sent == [] and load.state.health is Health.QUARANTINED

    safe = await load.tool("bench_safe")
    assert safe.structured_content["all_off"] and not load.sim.input_on


@pytest.mark.anyio
async def test_the_bench_tools_ask_the_driver_not_its_class(load, monkeypatch):
    assert "isinstance(driver" not in inspect.getsource(bench_tools)

    # bench_status's notices come from the same policies as its limits.
    shown = []

    def notices(driver, *, policies=None):
        shown.append(policies)
        return ["a limits notice"]

    monkeypatch.setattr(type(load.driver), "limit_notices", notices)
    status = (await load.tool("bench_status")).structured_content["units"][0]
    assert "a limits notice" in status["notices"]
    assert shown == [status["limits"]]
    assert status["outputs"] == {"INPUT": "off"}

    # A proposed limit is shown for approval exactly as it was given.
    limits = {"INPUT": {"volts": 30, "amps": 2.000001, "watts": 30}}
    read = await load.tool(
        "bench_file_read", proposed={"driver": "owon_oel", "limits": limits}
    )
    assert "INPUT up to 30 V, 2.000001 A and 30 W" in text(read)

    # A load bench_safe couldn't reach is reported with its own panel stop, and
    # with whatever its driver says no turn-off reaches. The driver's own note about
    # the lost link is left out here, so only the hook can give that stop.
    monkeypatch.setattr(
        type(load.driver), "fixed_outputs", lambda driver: {"AUX": "AUX stays live."}
    )
    monkeypatch.setattr(type(load.driver), "on_link_failure", lambda driver, ctx: None)
    load.sim.gone = True
    safe = (await load.tool("bench_safe")).structured_content
    report = safe["units"]["load"]
    assert not safe["all_off"] and report["outputs"] == {"INPUT": "unknown"}
    assert report["cannot_switch"] == ["AUX stays live."]
    [stop] = [note for note in report["notes"] if ADAPTER.panel_stop in note]
    assert stop.startswith("If load's output may be on")


@pytest.mark.anyio
async def test_the_server_marks_only_the_loads_energizing_tools(load):
    async with connected(load.app, "legacy", load.session) as client:
        tools = {
            tool.name: tool.meta or {} for tool in (await client.list_tools()).tools
        }
    asks = "anthropic/requiresUserInteraction"
    mine = {name: meta for name, meta in tools.items() if name.startswith("load_")}
    assert len(mine) == 7
    for name, meta in mine.items():
        energizes = name in ("load_input_on", "load_limits_raise")
        assert meta.get(asks) is (True if energizes else None), name
