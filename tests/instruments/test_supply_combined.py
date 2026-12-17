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


@pytest.fixture
def managed(tmp_path):
    body = (
        raises.body("2230")
        .replace("amps = 0.5 }", "amps = 0.5, supply_volts_cap = true }")
        .replace(
            "volts = 30.0, amps = 0.1 }",
            "volts = 4.5, amps = 0.1, supply_volts_cap = true }",
        )
    )
    return write_bench(tmp_path, body)


async def combine(client, mode):
    return await client.call_tool("supply_configure", {"combine": mode})


def combines(sim):
    return [m for m in sim.received if m.startswith("INSTRUMENT:COMBINE:")]


async def test_configure_enters_series_and_reports_what_moved(bench, managed):
    async with bench(path=managed) as (app, sim, _, client):
        assert not app.registry.get("supply_configure").marked
        result = await combine(client, "series")
        assert not result.is_error, text(result)
        data = result.structured_content
        assert data["combine"] == "SERIES"
        notes = " ".join(data["notes"])
        assert "CH1's cap" in notes and "10 V" in notes
        assert "CH2's enable" in notes and "unknown" in notes
        assert combines(sim) == ["INSTRUMENT:COMBINE:SERIES"]
        assert sim.received[sim.received.index(combines(sim)[0]) - 1] == "OUTPUT?"
        assert sim.master is False


async def test_configure_refuses_a_combine_unless_everything_reads_off(bench):
    async with bench() as (_, sim, _, client):
        panel_on(sim, "CH3")
        result = await combine(client, "series")
        assert result.is_error and "CH3" in text(result)
        sim.panel_press_output()
        sim.garble_next("OUTPUT?")
        result = await combine(client, "series")
        assert result.is_error and "OUTPUT?" in text(result)
        assert not combines(sim)


async def test_leaving_a_mode_puts_the_caps_back(bench, managed):
    async with bench(path=managed) as (_, sim, _, client):
        assert raises.cap(sim, "CH1") == (5.5, True)
        assert raises.cap(sim, "CH2") == (4.5, True)
        entered = await combine(client, "series")
        assert not entered.is_error, text(entered)
        result = await combine(client, "off")
        assert not result.is_error, text(result)
        assert result.structured_content["combine"] == "NONE"
        assert raises.cap(sim, "CH1") == (5.5, True)
        assert raises.cap(sim, "CH2") == (4.5, True)


async def test_configure_keeps_an_unverified_voltage_unknown(bench, monkeypatch):
    async with bench() as (app, sim, _, client):
        sim.panel_combine("SERIES")
        reading = sim._reading

        def read(call, quantity, paired_measure=False):
            if sim.combine == "NONE" and quantity == "volts" and call.args == ("ALL",):
                return "?,0,0"
            return reading(call, quantity, paired_measure)

        monkeypatch.setattr(sim, "_reading", read)
        result = await client.call_tool(
            "supply_configure", {"combine": "off", "channels": {"CH3": {"volts": 2}}}
        )
        assert not result.is_error, text(result)
        assert sim.channels["CH3"].volts == 2
        assert result.structured_content["after"]["CH1"]["live"] == "unknown"
        state = app.workers["supply"].state
        for name in ("CH1", "V1+V2", "I1+I2"):
            assert state.snapshot["channels"][name]["live"] == "unknown"
        monkeypatch.setattr(sim, "_reading", reading)
        status = await client.call_tool("supply_status", {})
        assert not status.is_error, text(status)
        assert all(c["live"] == "off" for c in state.snapshot["channels"].values())


@pytest.mark.parametrize("reply", ["?#!", "Parallel"])
async def test_configure_rejects_a_final_mode_mismatch(
    bench, managed, monkeypatch, reply
):
    async with bench(path=managed) as (_, sim, _, client):
        sim.panel_combine("SERIES")
        mode = sim._combine

        def final_mode(call):
            actual = mode(call)
            return reply if sim.channels["CH3"].volts == 2 else actual

        monkeypatch.setattr(sim, "_combine", final_mode)
        result = await client.call_tool(
            "supply_configure", {"combine": "off", "channels": {"CH3": {"volts": 2}}}
        )
        assert result.is_error, text(result)
        error = text(result)
        assert "requested NONE" in error and f"read {reply!r}" in error
        assert "CH3" in error and "cap" in error and "stand" in error
        assert sim.combine == "NONE" and sim.channels["CH3"].volts == 2
        assert raises.cap(sim, "CH1") == (5.5, True)
        assert raises.cap(sim, "CH2") == (4.5, True)


async def test_series_from_parallel_is_refused(bench):
    async with bench() as (_, sim, _, client):
        sim.panel_combine("PARALLEL")
        result = await combine(client, "series")
        assert result.is_error and "leave parallel first" in text(result)
        assert not combines(sim)


async def test_off_leaves_track_and_series_from_track_is_refused(bench):
    async with bench() as (_, sim, _, client):
        sim.panel_combine("TRACK")
        result = await combine(client, "series")
        assert result.is_error and "TRACK" in text(result)
        result = await combine(client, "off")
        assert not result.is_error, text(result)
        assert result.structured_content["combine"] == "NONE"
        assert combines(sim) == ["INSTRUMENT:COMBINE:OFF"]


async def test_the_same_mode_sends_nothing(bench):
    async with bench() as (_, sim, _, client):
        sim.panel_combine("SERIES")
        result = await combine(client, "series")
        assert not result.is_error, text(result)
        assert "already" in text(result) and not combines(sim)


async def test_setup_save_is_refused_while_combined(bench):
    async with bench() as (_, sim, _, client):
        sim.panel_combine("SERIES")
        result = await client.call_tool("supply_setup_save", {"slot": 1})
        assert (
            result.is_error
            and "setup_save" in text(result)
            and "Series" in text(result)
        )
        assert "*SAV 1" not in sim.received


@pytest.mark.parametrize("layout", ["2220"])
async def test_a_2220_skips_the_selection_move_while_combined(bench):
    async with bench() as (_, sim, _, client):
        sim.panel_combine("SERIES")
        result = await combine(client, "off")
        assert not result.is_error, text(result)
        assert "selection move was skipped" in text(result)
        assert sim.combine == "NONE"


async def test_command_set_on_a_member_is_refused_while_combined(bench):
    async with bench() as (_, sim, _, client):
        sim.panel_combine("SERIES")

        async def send(command):
            return await client.call_tool(
                "command_set", {"unit": "supply", "command": command}
            )

        for command in ("VOLTAGE 5", "APPLY CH2,5,0.1"):
            refused = await send(command)
            assert refused.is_error and "V1+V2" in text(refused)
            assert "supply_configure" in text(refused) and "supply_set_live" in text(
                refused
            )
            assert command not in sim.received
        result = await send("APPLY CH3,3,0.1")
        assert not result.is_error, text(result)
        assert sim.channels["CH3"].volts == 3


async def test_paired_readback_keeps_ch3s_continuous_timer(bench):
    async with bench() as (app, sim, _, client):
        sim.panel_combine("SERIES")
        ch3 = sim.channels["CH3"]
        ch3.timer_on, ch3.timer_delay = True, 600
        panel_on(sim, "CH3")
        held = await client.call_tool(
            "command_set", {"unit": "supply", "command": "DISP:TEXT:CLE"}
        )
        assert not held.is_error, text(held)
        status = await client.call_tool("supply_status", {})
        assert not status.is_error and sim.remote
        mark = len(sim.received)
        for elapsed, volts, timer_s in [(100, 2, 300), (1, 3, 60)]:
            app.sleep(elapsed)
            change = await client.call_tool(
                "supply_set_live",
                {
                    "channel": "CH3",
                    "expect_before": {"volts": ch3.volts, "amps": ch3.amps},
                    "volts": volts,
                    "timer_s": timer_s,
                },
            )
            assert not change.is_error, text(change)
            assert ch3.volts == volts and sim.live() == {"CH3"}
        assert "INSTRUMENT:SELECT CH2" not in sim.received[mark:]
        assert 0 < ch3.timer_deadline - app.monotonic() <= 60


async def test_a_raise_while_combined_skips_the_members_caps(bench, managed):
    async with bench(path=managed) as (app, sim, _, client):
        sim.panel_combine("SERIES")
        mark = len(sim.sent)
        result = await raises.raise_to(app, client, {"CH3": {"volts": 4}})
        assert not result.is_error, text(result)
        assert raises.cap(sim, "CH3") == (4, True)
        for sent in sim.sent[mark:]:
            assert sent.text != "INSTRUMENT:SELECT CH2"
            if sent.text.startswith("VOLTAGE:LIMIT"):
                assert sent.channel == "CH3"
        notes = " ".join(result.structured_content["notes"])
        assert (
            "CH1" in notes and "5.5 V" in notes and "CH2" in notes and "4.5 V" in notes
        )
        assert "leaves" in notes
