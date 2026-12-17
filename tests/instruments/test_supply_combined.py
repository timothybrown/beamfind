import pytest

from beamfind.config import ConfigError
from beamfind.instruments.keithley2230 import Keithley2230, _unit_layout
from tests.instruments import test_supply_limits_raise as raises
from tests.test_app_swap import write_bench
from tests.test_command_tools import panel_on
from tests.test_server import text

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("output_audit")]
session = raises.session
bench = raises.bench


@pytest.fixture
def layout():
    return "2230"


def test_a_bench_file_without_the_combined_rows_is_refused(unit_config):
    unit = unit_config()
    unit.limits = {k: v for k, v in unit.limits.items() if k.startswith("CH")}
    with pytest.raises(ConfigError) as error:
        _unit_layout(unit)
    assert '"V1+V2" = { volts = 0, amps = 0 }' in str(error.value)


def test_a_cap_on_a_combined_row_is_refused(unit_config):
    driver = Keithley2230(unit_config())
    problem = driver.check_policy(
        "V1+V2", {"volts": 45, "amps": 1, "supply_volts_cap": True}
    )
    assert "V1+V2.supply_volts_cap" in problem


def test_a_combined_row_above_its_rating_is_refused_at_startup(unit_config):
    unit = unit_config()
    unit.limits["V1+V2"] = {"volts": 61, "amps": 1}
    unit.limits["I1+I2"] = {"volts": 0, "amps": 0}
    with pytest.raises(ConfigError, match=r"units\.supply\.limits\.V1\+V2\.volts"):
        Keithley2230(unit)


async def test_a_raise_works_with_the_combined_rows_present(bench):
    async with bench() as (app, _sim, _path, client):
        before, after = raises.proposal(app, {"CH1": {"volts": 12}})
        assert set(before) == set(after) == {"CH1", "CH2", "CH3", "V1+V2", "I1+I2"}
        for name in ("V1+V2", "I1+I2"):
            assert "supply_volts_cap" not in before[name]
            assert "supply_volts_cap" not in after[name]
        result = await raises.call_raise(client, before, after)
        assert not result.is_error, text(result)
        assert app.drivers["supply"].ceilings("CH1").volts == 12
        assert app.journal.operations()[-1]["route"] == "prompt"


def test_high_voltage_v_defaults_to_30(unit_config):
    unit = unit_config()
    unit.limits["V1+V2"] = {"volts": 45, "amps": 1, "high_voltage_v": "none"}
    unit.limits["I1+I2"] = {"volts": 0, "amps": 0}
    driver = Keithley2230(unit)
    assert driver.high_voltage_v("CH1") == 30
    assert driver.high_voltage_v("V1+V2") == 60


async def test_combined_rows_report_off_only_when_both_members_are(bench):
    async with bench() as (_app, sim, _path, client):

        async def outputs():
            status = await client.call_tool("supply_status", {})
            assert not status.is_error, text(status)
            result = await client.call_tool("bench_status", {})
            return result.structured_content["units"][0]["outputs"]

        off = await outputs()
        assert off["V1+V2"] == off["I1+I2"] == "off"
        panel_on(sim, "CH2")
        live = await outputs()
        assert live["CH2"] == "on"
        assert live["V1+V2"] == live["I1+I2"] == "unknown"


async def test_series_is_unknown_when_the_second_voltage_is_unreadable(
    bench, monkeypatch
):
    async with bench() as (app, sim, _path, client):
        sim.panel_combine("SERIES")
        reading = sim._reading

        def read(call, quantity, paired_measure=False):
            if quantity == "volts" and call.args == ("ALL",):
                return "0,?,0"
            return reading(call, quantity, paired_measure)

        monkeypatch.setattr(sim, "_reading", read)
        stopped = await client.call_tool("bench_safe", {})
        assert not stopped.is_error, text(stopped)
        report = stopped.structured_content
        outputs = report["units"]["supply"]["outputs"]
        assert outputs["CH1"] == "off" and outputs["CH2"] == "unknown"
        assert outputs["V1+V2"] == "unknown" and not report["all_off"]
        snapshot = app.workers["supply"].state.snapshot
        assert snapshot["master"] is False
        assert snapshot["channels"]["V1+V2"]["live"] == "unknown"
        status = await client.call_tool("bench_status", {})
        assert status.structured_content["units"][0]["outputs"] == outputs


async def test_lower_and_raise_take_a_combined_row(bench, tmp_path):
    body = raises.body("2230").replace(
        '"V1+V2" = { volts = 0, amps = 0 }', '"V1+V2" = { volts = 45, amps = 1 }'
    )
    async with bench(path=write_bench(tmp_path, body)) as (app, sim, _path, client):
        driver = app.drivers["supply"]
        mark = len(sim.sent)
        limits = {"V1+V2": {"volts": 40}, "CH1": {"high_voltage_v": 20}}
        assert not app.registry.get(raises.LOWER).marked
        result = await client.call_tool(raises.LOWER, {"limits": limits})
        assert not result.is_error, text(result)
        assert driver.ceilings("V1+V2").volts == 40
        assert driver.high_voltage_v("CH1") == 20
        result = await raises.raise_to(app, client, {"V1+V2": {"volts": 45}})
        assert not result.is_error, text(result)
        assert driver.ceilings("V1+V2").volts == 45
        assert all(s.text in ("*IDN?", "SYSTEM:ERROR?") for s in sim.sent[mark:])
