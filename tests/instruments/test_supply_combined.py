import asyncio
import threading
import time
from unittest.mock import Mock

import pytest

from beamfind import daemon
from beamfind.config import ConfigError
from beamfind.instruments.keithley2230 import Keithley2230, _unit_layout
from beamfind.workers import OWN_ITEM_S, Authority, Health
from tests.instruments import test_supply_limits_raise as raises
from tests.instruments.test_keithley2230_base import wait_until
from tests.test_app_swap import write_bench
from tests.test_bench_tools import quarantine
from tests.test_command_tools import panel_on
from tests.test_server import connected, new_session, open_connection, settle, text

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("output_audit")]
session = raises.session
bench = raises.bench


@pytest.fixture
def layout():
    return "2230"


async def test_tool_descriptions_ask_for_the_combined_output_name(bench):
    async with bench() as (_, _, _, client):
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        descriptions = [tools["supply_set_live"].description]
        for tool, field in (
            ("configure", "channels"),
            ("preview_output_on", "channels"),
            ("output_on", "channels"),
            ("output_on", "expect"),
            ("output_off", "channels"),
            ("set_live", "channel"),
        ):
            schema = tools[f"supply_{tool}"].input_schema
            descriptions.append(schema["properties"][field].get("description", ""))
        for description in descriptions:
            assert "name the combined output" in description.lower()
            assert "V1+V2" in description and "I1+I2" in description
            assert (
                "CH1 means" in description
                and "CH2" in description
                and "only" in description
            )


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


@pytest.mark.parametrize("side", ["before", "after"])
@pytest.mark.parametrize("name", ["CH1", "V1+V2"])
async def test_raise_requires_an_explicit_line_in_each_table(bench, rows, side, name):
    if side == "after":
        key = f'"{name}"' if "+" in name else name
        rows.write_text(
            rows.read_text().replace(
                f"{key} = {{ volts", f"{key} = {{ high_voltage_v = 5, volts"
            )
        )
    async with bench(path=rows) as (app, sim, path, client):
        original = path.read_bytes()
        mark = len(sim.sent)
        before, after = raises.proposal(app, {name: {"high_voltage_v": 35}})
        assert before[name]["high_voltage_v"] == (30 if side == "before" else 5)
        incomplete = before if side == "before" else after
        del incomplete[name]["high_voltage_v"]
        result = await raises.call_raise(client, before, after)
        assert result.is_error and f"{name}.high_voltage_v" in text(result), text(
            result
        )
        raises.no_change(app, path, original)
        assert not raises.cap_writes(sim, mark)
        assert not setpoint_writes(sim, mark)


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
        assert off["V1+V2"] == off["I1+I2"] == "last_read_off"
        panel_on(sim, "CH2")
        live = await outputs()
        assert live["CH2"] == "on"
        assert live["V1+V2"] == live["I1+I2"] == "unknown"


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
        assert all(
            s.text in ("*IDN?", "SYSTEM:ERROR?", "INSTRUMENT:COMBINE?")
            for s in sim.sent[mark:]
        )


@pytest.fixture
def managed(tmp_path):
    body = (
        raises.body("2230")
        .replace(
            '"V1+V2" = { volts = 0, amps = 0 }', '"V1+V2" = { volts = 1, amps = 0.1 }'
        )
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


def setpoint_writes(sim, mark):
    return [
        (s.channel, s.text)
        for s in sim.sent[mark:]
        if s.text.startswith(("VOLTAGE ", "CURRENT "))
    ]


@pytest.mark.parametrize(
    "mode, output, limits, command, lowered",
    [
        (
            "series",
            "V1+V2",
            "volts = 6.001, amps = 1",
            "VOLTAGE 3",
            "3 V",
        ),
        (
            "parallel",
            "I1+I2",
            "volts = 5, amps = 0.151",
            "CURRENT 0.075",
            "0.075 A",
        ),
    ],
)
async def test_lower_both_members_before_combining(
    bench, tmp_path, mode, output, limits, command, lowered
):
    body = raises.body("2230").replace(
        f'"{output}" = {{ volts = 0, amps = 0 }}', f'"{output}" = {{ {limits} }}'
    )
    async with bench(path=write_bench(tmp_path, body)) as (_, sim, _, client):
        for name in ("CH1", "CH2"):
            sim.panel_set(name, volts=4, amps=0.1)
        mark = len(sim.sent)
        result = await enter(client, mode)
        wire = sim.sent[mark:]
        change = next(
            i
            for i, s in enumerate(wire)
            if s.text == f"INSTRUMENT:COMBINE:{mode.upper()}"
        )
        assert setpoint_writes(sim, mark) == [("CH1", command), ("CH2", command)]
        for name in ("CH1", "CH2"):
            write = next(
                i for i, s in enumerate(wire) if s.channel == name and s.text == command
            )
            assert any(
                s.channel == name and s.text == command.split()[0] + "?"
                for s in wire[write + 1 : change]
            )
        data = result.structured_content
        pair = data["after"]["CH1"]
        assert (pair["volts_set"], pair["amps_set"]) == (1, 0.1)
        notes = " ".join(n for n in data["notes"] if "lowered" in n)
        assert all(word in notes for word in ("CH1", "CH2", lowered, output))
        assert any(
            "before the combine" in n and "afterwards" in n for n in data["notes"]
        )


@pytest.mark.parametrize(
    "mode,row,limit,first",
    [
        (
            "series",
            "V1+V2",
            "volts = 0, amps = 0",
            (
                "Switching to series would reset V1+V2 to 1 V and 0.1 A,"
                " above its 0 V and 0 A limits."
            ),
        ),
        (
            "series",
            "V1+V2",
            "volts = 6, amps = 0.08",
            (
                "Switching to series would reset V1+V2 to 1 V and 0.1 A,"
                " above its 0.08 A limit."
            ),
        ),
        (
            "parallel",
            "I1+I2",
            "volts = 0.999, amps = 1",
            (
                "Switching to parallel would reset I1+I2 to 1 V and 0.1 A,"
                " above its 0.999 V limit."
            ),
        ),
        (
            "off",
            "CH1",
            "volts = 0.999, amps = 1",
            (
                "Leaving series would reset CH1 and CH2 to 1 V and 0.1 A each,"
                " above CH1's 0.999 V limit."
            ),
        ),
        (
            "off",
            "CH2",
            "volts = 6, amps = 0.0999999999",
            (
                "Leaving series would reset CH1 and CH2 to 1 V and 0.1 A each,"
                " above CH2's 0.0999999999 A limit."
            ),
        ),
    ],
)
async def test_refuse_mode_change_before_lowering_if_reset_exceeds_limits(
    bench, tmp_path, mode, row, limit, first
):
    key = f'"{row}"' if "+" in row else row
    body = raises.body("2230")
    old = next(line for line in body.splitlines() if line.startswith(key + " ="))
    path = write_bench(tmp_path, body.replace(old, f"{key} = {{ {limit} }}"))
    async with bench(path=path) as (_, sim, _, client):
        if mode == "off":
            sim.panel_combine("SERIES")
        sim.panel_set("CH1", volts=5, amps=0.2)
        mark = len(sim.sent)
        refused = await combine(client, mode)
        assert refused.is_error, text(refused)
        said = text(refused)
        # Plain words, as the owner asked (2026-12-19).
        assert said.startswith(first), said
        assert (
            "Raise that limit with supply_limits_raise, then try again."
            " bench_safe still turns the outputs off." in said
        ), said
        assert "unit" not in said and "still works" not in said, said
        assert not combines(sim) and not setpoint_writes(sim, mark)
        panel_on(sim, "CH1")
        stopped = await client.call_tool("supply_output_off", {"channels": ["CH1"]})
        assert not stopped.is_error and not sim.live(), text(stopped)


async def test_reset_refusal_with_an_unreadable_mode_names_independent_channels(
    bench, tmp_path
):
    body = raises.body("2230")
    old = next(line for line in body.splitlines() if line.startswith("CH2 ="))
    path = write_bench(tmp_path, body.replace(old, "CH2 = { volts = 6, amps = 0.05 }"))
    async with bench(path=path) as (_, sim, _, client):
        sim.panel_combine("SERIES")
        sim.garble_next("INSTRUMENT:COMBINE?")
        refused = await combine(client, "off")
        assert refused.is_error, text(refused)
        said = text(refused)
        assert "AttributeError" not in said and "?#!" not in said, said
        assert said.startswith(
            "Returning to independent channels would reset CH1 and CH2"
        ), said


async def test_reset_refusal_names_this_supplys_limits_tool(tmp_path, session):
    body = raises.body("2230").replace("units.supply", "units.aux")
    clock = raises.FakeClock()
    sim = raises.Sim2230(model="2230-30-1", clock=clock.monotonic)
    app = daemon.build_app(
        write_bench(tmp_path, body),
        drivers_dir=tmp_path / daemon.DRIVERS_FOLDER,
        simulate=True,
        sims={"aux": sim},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )
    async with (
        raises.running(app, session),
        connected(app, "legacy", session) as client,
    ):
        await settle(app)
        refused = await client.call_tool("aux_configure", {"combine": "series"})
        assert refused.is_error, text(refused)
        assert "aux_limits_raise" in text(refused), text(refused)


async def test_lower_only_the_members_that_feed_an_excess(bench, tmp_path):
    body = raises.body("2230").replace(
        '"V1+V2" = { volts = 0, amps = 0 }', '"V1+V2" = { volts = 6, amps = 0.1 }'
    )
    async with bench(path=write_bench(tmp_path, body)) as (_, sim, _, client):
        sim.panel_set("CH1", volts=5, amps=0.05)
        sim.panel_set("CH2", volts=2, amps=0.2)
        mark = len(sim.sent)
        result = await enter(client, "series")
        assert setpoint_writes(sim, mark) == [
            ("CH1", "VOLTAGE 3"),
            ("CH2", "CURRENT 0.1"),
        ]
        pair = result.structured_content["after"]["CH1"]
        assert (pair["volts_set"], pair["amps_set"]) == (1, 0.1)


async def test_lowering_itself_must_fit_the_row_in_force(bench, rows):
    async with bench(path=rows) as (_, sim, _, client):
        sim.panel_set("CH1", volts=30)
        sim.panel_set("CH2", volts=30)
        mark = len(sim.sent)
        await enter(client, "series")
        assert setpoint_writes(sim, mark) == [
            ("CH1", "VOLTAGE 5.5"),
            ("CH2", "VOLTAGE 22.5"),
        ]


async def test_no_lower_when_the_member_rating_already_bounds_the_exit(bench, tmp_path):
    body = (
        raises.body("2230")
        .replace("volts = 5.5", 'volts = "none"')
        .replace(
            '"V1+V2" = { volts = 0, amps = 0 }', '"V1+V2" = { volts = 45, amps = 1 }'
        )
    )
    async with bench(path=write_bench(tmp_path, body)) as (_, sim, _, client):
        await enter(client, "series", {"V1+V2": {"volts": 45}})
        mark = len(sim.sent)
        result = await enter(client, "off")
        assert setpoint_writes(sim, mark) == []
        assert result.structured_content["after"]["CH2"]["volts_set"] == 1


async def test_lower_the_carrier_before_leaving_series(bench, managed):
    async with bench(path=managed) as (app, sim, _, client):
        raised = await raises.raise_to(app, client, {"V1+V2": {"volts": 30, "amps": 1}})
        assert not raised.is_error, text(raised)
        await enter(client, "series", {"V1+V2": {"volts": 30, "amps": 0.5}})
        mark = len(sim.sent)
        result = await enter(client, "off")
        wire = [s.text for s in sim.sent[mark:]]
        assert setpoint_writes(sim, mark) == [
            ("CH1", "VOLTAGE 4.5"),
            ("CH1", "CURRENT 0.1"),
        ]
        assert wire.index("VOLTAGE 4.5") < wire.index("INSTRUMENT:COMBINE:OFF")
        assert wire.index("CURRENT 0.1") < wire.index("INSTRUMENT:COMBINE:OFF")
        data = result.structured_content
        assert data["before"]["CH1"]["volts_set"] == 30
        assert data["after"]["CH2"]["volts_set"] == 1
        assert data["after"]["CH2"]["amps_set"] == 0.1
        assert any("lowered CH1" in n and "CH2" in n for n in data["notes"])


async def test_combine_that_fits_keeps_the_wire_sequence(bench, tmp_path):
    body = raises.body("2230").replace(
        '"V1+V2" = { volts = 0, amps = 0 }', '"V1+V2" = { volts = 6, amps = 0.1 }'
    )
    async with bench(path=write_bench(tmp_path, body)) as (_, sim, _, client):
        sim.panel_set("CH1", volts=5)
        mark = len(sim.received)
        await enter(client, "series")

        def select(name):
            return [f"INSTRUMENT:SELECT {name}", "INSTRUMENT:SELECT?"]

        def read(name):
            return [
                *select(name),
                "VOLTAGE?",
                "CURRENT?",
                "OUTPUT:ENABLE?",
                "CHANNEL:OUTPUT?",
                "VOLTAGE:LIMIT?",
                "VOLTAGE:LIMIT:STATE?",
                "OUTPUT:TIMER?",
                "OUTPUT:TIMER:DELAY?",
            ]

        measure = ["MEASURE:VOLTAGE? ALL", "MEASURE:CURRENT? ALL"]
        assert sim.received[mark:] == [
            "SYSTEM:REMOTE",
            "SYSTEM:ERROR?",
            "INSTRUMENT:COMBINE?",
            "*CLS",
            "SYSTEM:ERROR?",
            "INSTRUMENT:SELECT?",
            *select("CH3"),
            *select("CH1"),
            "OUTPUT?",
            *read("CH1"),
            *read("CH2"),
            *read("CH3"),
            *measure,
            "OUTPUT?",
            "INSTRUMENT:COMBINE:SERIES",
            "INSTRUMENT:COMBINE?",
            "SYSTEM:ERROR?",
            "OUTPUT?",
            *read("CH1"),
            *read("CH3"),
            *measure,
            *select("CH1"),
            "SYSTEM:ERROR?",
        ]


@pytest.mark.parametrize("fault", ["unreadable", "ignored"])
async def test_refuse_combine_without_verified_setpoints(bench, managed, fault):
    async with bench(path=managed) as (_, sim, _, client):
        if fault == "unreadable":
            sim.garble_next("VOLTAGE?")
        else:
            sim.ignore_next("VOLTAGE ")
        result = await combine(client, "series")
        assert result.is_error, text(result)
        assert not combines(sim)
        message = text(result)
        assert (
            "combine refused" in message and "CH1" in message and "voltage" in message
        )
        assert 'supply_configure(combine="off")' in message
        assert "bench_safe still turns the outputs off" in message


async def test_configure_enters_series_and_reports_what_moved(bench, managed):
    async with bench(path=managed) as (app, sim, _, client):
        assert not app.registry.get("supply_configure").marked
        sim.leave_voltage("CH3", 5)  # it isn't joined, and it's off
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


@pytest.mark.parametrize(
    ("fault", "asked", "refused"),
    [
        ("master unread", "CH2", True),
        ("master unread", "CH3", True),
        ("master unread", None, False),
        ("selection failed", "CH2", True),
        ("selection failed", "CH3", False),
        ("lit", "CH2", True),
        ("lit", "CH3", True),
        ("only CH3 lit", "CH3", True),
        ("selection failed, CH3 lit", "CH3", True),
    ],
)
async def test_a_cap_check_that_doesnt_read_off_replaces_the_earlier_off(
    bench, managed, fault, asked, refused
):
    """Leaving series reads every output off. CH2's cap check then reads its
    switches again, and the settings asked for go by that, as the result does."""
    async with bench(path=managed) as (app, sim, _, client):
        await enter(client, "series")

        def spoil(timeout):
            if "lit" in fault:
                sim.panel_enable("CH2", fault == "lit")
                sim.panel_enable("CH3", True)
                sim.panel_press_output()
            if fault == "master unread":
                sim.garble_next("OUTPUT?")
            elif "selection failed" in fault:
                sim.garble_next("INSTRUMENT:SELECT?")
            return True

        def ch1_done(timeout):
            sim.hold_next("INSTRUMENT:SELECT CH2").wait = spoil
            return True

        sim.hold_next("VOLTAGE:LIMIT:STATE ON").wait = ch1_done
        mark = len(sim.sent)
        channels = {} if asked is None else {asked: {"volts": 2}}
        result = await client.call_tool(
            "supply_configure", {"combine": "off", "channels": channels}
        )
        assert result.is_error == refused, text(result)
        written = [] if refused or asked is None else [(asked, "VOLTAGE 2")]
        assert setpoint_writes(sim, mark) == written
        cached = app.workers["supply"].state.snapshot["channels"]
        if (refused or asked is None) and fault != "only CH3 lit":
            assert cached["CH2"]["live"] != "off"
        if fault != "selection failed":  # CH3's off went by the master too
            assert cached["CH3"]["live"] != "off"
        if asked is None:
            assert result.structured_content["after"]["CH2"]["live"] == "unknown"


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
        sim.leave_voltage("CH1", 3.7)  # nothing is joined or parted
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
                "command_set", {"instrument": "supply", "command": command}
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


@pytest.mark.parametrize(
    "mode,pair,volts", [("series", "V1+V2", 35), ("parallel", "I1+I2", 8)]
)
@pytest.mark.parametrize(
    "delayed,change_at,timer_s",
    [
        (False, 22.25, 240),
        (True, 22.25, 240),
        (True, 22.25, 1),
        (True, 22.25, 2),
        (True, 22.5, 1),
    ],
)
async def test_held_pair_counts_from_output_on(
    bench, rows, monkeypatch, mode, pair, volts, delayed, change_at, timer_s
):
    async with bench(path=rows) as (app, sim, _, client):
        # Only the settle sleep advances the clock during each call.
        sim.reply_delay_s["MEASURE"] = 0
        monkeypatch.setattr(
            "beamfind.instruments.keithley2230.time", Mock(wraps=time, time=app.wall)
        )
        reserved = await client.call_tool(
            "bench_reserve",
            {
                "instruments": ["supply"],
                "minutes": 10,
                "purpose": "timer",
                "label": "sweep",
            },
        )
        assert not reserved.is_error, text(reserved)
        before = {"volts": 5, "amps": 0.05}
        await enter(client, mode, {pair: before})
        if delayed:
            # Exercise a master that first confirms ON at the settled read.
            master = sim._master

            def read_master(call):
                reply = master(call)
                if reply == "1":
                    monkeypatch.setattr(sim, "_master", master)
                    return "0"
                return reply

            monkeypatch.setattr(sim, "_master", read_master)
        on = await turn_on(client, {pair: (5, 0.05)}, timer_s=300)
        assert not on.is_error and sim.remote, text(on)
        carrier = sim.channels["CH1"]
        start = carrier.timer_start
        assert app.monotonic() - start == 0.5
        app.sleep(change_at - 0.5)
        preview = await client.call_tool(
            "supply_preview_output_on",
            {"channels": [pair], "proposed": {pair: {"volts": volts, "amps": 0.05}}},
        )
        assert not preview.is_error and sim.remote, text(preview)
        change = app.monotonic()
        mark = len(sim.sent)
        result = await client.call_tool(
            "supply_set_live",
            {
                "channel": pair,
                "volts": volts,
                "expect_before": before,
                "timer_s": timer_s,
                "high_voltage": preview.structured_content["high_voltage"],
            },
        )
        if timer_s == 1 and change_at == 22.25:
            assert result.is_error, text(result)
            assert "shortest that keeps it on now is 2" in text(result)
            assert carrier.timer_delay == 300 and carrier.volts == 5
            assert not setpoint_writes(sim, mark)
            assert not any(
                s.text.startswith("OUTPUT:TIMER ")
                or s.text.startswith("OUTPUT:TIMER:DELAY ")
                for s in sim.sent[mark:]
            )
            return
        assert not result.is_error, text(result)
        notes = " ".join(result.structured_content["notes"])
        if timer_s == 1:
            # The delay still had half a second left at the write.
            assert carrier.timer_delay == 23 and carrier.volts == volts
            return
        if delayed:
            assert "from when this service confirmed the output on" in notes, notes
            assert "may fire up to 0.5 s sooner" in notes
            assert "when this service turned it on" not in notes
        else:
            assert "when this service turned it on" in notes, notes
            assert "may fire sooner" not in notes
        delay = (21 if delayed else 22) + timer_s
        assert carrier.timer_start == start
        assert carrier.timer_delay == delay
        assert carrier.timer_deadline == start + delay <= change + timer_s
        wall_start = app.wall() - (app.monotonic() - start)
        assert result.structured_content["due_by"] == wall_start + delay + (
            0.5 if delayed else 0
        )


async def test_paired_readback_keeps_ch3s_continuous_timer(bench):
    async with bench() as (app, sim, _, client):
        sim.panel_combine("SERIES")
        ch3 = sim.channels["CH3"]
        ch3.timer_on, ch3.timer_delay = True, 600
        panel_on(sim, "CH3")
        held = await client.call_tool(
            "command_set", {"instrument": "supply", "command": "DISP:TEXT:CLE"}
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


# Task 4: the combined output in its own mode.


@pytest.fixture
def rows(tmp_path):
    body = (
        raises.body("2230")
        .replace(
            '"V1+V2" = { volts = 0, amps = 0 }', '"V1+V2" = { volts = 45, amps = 1 }'
        )
        .replace(
            '"I1+I2" = { volts = 0, amps = 0 }', '"I1+I2" = { volts = 12, amps = 2.5 }'
        )
    )
    return write_bench(tmp_path, body)


async def enter(client, mode, channels=None):
    arguments = {"combine": mode} | ({"channels": channels} if channels else {})
    result = await client.call_tool("supply_configure", arguments)
    assert not result.is_error, text(result)
    return result


async def turn_on(client, expect, channels=None, timer_s=600):
    return await client.call_tool(
        "supply_output_on",
        {
            "channels": list(expect) if channels is None else channels,
            "expect": {n: {"volts": v, "amps": a} for n, (v, a) in expect.items()},
            "timer_s": timer_s,
        },
    )


async def live_series(client, volts=25, amps=0.5):
    await enter(client, "series", {"V1+V2": {"volts": volts, "amps": amps}})
    result = await turn_on(client, {"V1+V2": (volts, amps)})
    assert not result.is_error, text(result)
    return result


def enable_0(sim):
    return [m for m in sim.received if m == "OUTPUT:ENABLE 0"]


@pytest.mark.parametrize("recheck", [False, True], ids=["lower", "raise recheck"])
async def test_combined_limits_yield_to_a_stop_before_reading_the_mode(
    bench, rows, monkeypatch, recheck
):
    async with bench(path=rows) as (app, sim, path, client):
        panel_on(sim, "CH1")
        assert sim.combine == "NONE" and sim.live() == {"CH1"}
        before = path.read_bytes()
        worker = app.workers["supply"]
        driver = app.drivers["supply"]
        read_mode = driver.read_mode
        held, release = threading.Event(), threading.Event()
        reads = 0

        def pause(ctx):
            nonlocal reads
            reads += 1
            if reads == (2 if recheck else 1):
                held.set()
                assert release.wait(5)
            return read_mode(ctx)

        monkeypatch.setattr(driver, "read_mode", pause)
        change = asyncio.create_task(
            raises.raise_to(app, client, {"V1+V2": {"volts": 50}})
            if recheck
            else client.call_tool(raises.LOWER, {"limits": {"V1+V2": {"volts": 40}}})
        )
        try:
            await wait_until(held.is_set)
            mark = len(sim.received)
            stop = asyncio.create_task(client.call_tool("supply_output_off", {}))
            await wait_until(worker._turn_off_waiting)
        finally:
            release.set()
        changed, stopped = await asyncio.gather(change, stop)
        assert not stopped.is_error and not sim.live(), text(stopped)
        assert changed.is_error and "turn-off was waiting" in text(changed), text(
            changed
        )
        wire = sim.received[mark:]
        # Only the stop's own framing reads the mode before OUTPUT OFF.
        assert wire[: wire.index("OUTPUT OFF")].count("INSTRUMENT:COMBINE?") == 1
        assert path.read_bytes() == before
        if recheck:
            assert raises.raise_op(app)["status"] == "failed"
        else:
            assert not app.journal.operations()


async def test_changed_combined_limits_must_fit_the_live_carrier(bench, rows):
    async with bench(path=rows) as (app, sim, path, client):
        await live_series(client)
        mark = len(sim.received)
        before = path.read_bytes()
        lower = await client.call_tool(
            raises.LOWER, {"limits": {"V1+V2": {"volts": 10}}}
        )
        assert lower.is_error and "V1+V2's setpoint of 25 V" in text(lower)
        assert path.read_bytes() == before

        lower = await client.call_tool(
            raises.LOWER, {"limits": {"V1+V2": {"volts": 25}}}
        )
        assert not lower.is_error, text(lower)
        sim.panel_set("CH1", volts=28)
        raised = await raises.raise_to(app, client, {"V1+V2": {"volts": 26}})
        assert raised.is_error and "V1+V2's setpoint of 28 V" in text(raised)
        sim.garble_next("CURRENT?")
        unread = await raises.raise_to(app, client, {"V1+V2": {"volts": 30}})
        assert unread.is_error and "amps setpoint couldn't be read" in text(unread)
        assert app.drivers["supply"].ceilings("V1+V2").volts == 25
        raised = await raises.raise_to(app, client, {"V1+V2": {"volts": 30}})
        assert not raised.is_error, text(raised)
        assert not any(m.startswith("VOLTAGE:LIMIT") for m in sim.received[mark:])


async def test_a_lower_of_a_joined_pair_not_known_off_says_how_to_go_on(bench, rows):
    """While the master is on, a joined pair isn't off by CH1's own switch."""
    async with bench(path=rows) as (_, sim, _, client):
        await enter(client, "series", {"V1+V2": {"volts": 5}})
        sim.panel_press_output()
        assert sim.master
        args = {"limits": {"V1+V2": {"volts": 6}}}
        refused = await client.call_tool(raises.LOWER, args)
        assert refused.is_error and "V1+V2's output reads unknown" in text(refused)
        assert "turn it off with supply_output_off" in text(refused)
        off = await client.call_tool("supply_output_off", {})
        assert set(off.structured_content["outputs"].values()) == {"off"}
        lower = await client.call_tool(raises.LOWER, args)
        assert not lower.is_error, text(lower)


async def test_v1v2_turns_on_through_the_commit_with_its_own_row(bench, rows):
    async with bench(path=rows) as (app, sim, _, client):
        await enter(client, "series", {"V1+V2": {"volts": 25, "amps": 0.5}})
        refused = await client.call_tool(
            "supply_configure", {"channels": {"V1+V2": {"volts": 46}}}
        )
        assert refused.is_error and "45" in text(refused)
        preview = await client.call_tool(
            "supply_preview_output_on", {"channels": ["V1+V2"]}
        )
        assert not preview.is_error, text(preview)
        assert preview.structured_content["will_go_live"] == ["V1+V2"]
        result = await turn_on(client, {"V1+V2": (25, 0.5)})
        assert not result.is_error, text(result)
        assert result.structured_content["live"]["V1+V2"] == "on"
        assert app.journal.operations()[-1]["values"] == {
            "V1+V2": {"volts": 25, "amps": 0.5}
        }
        ch1 = sim.channels["CH1"]
        assert ch1.enabled and ch1.timer_on and ch1.timer_delay == 600
        assert sim.combine == "SERIES" and sim.master


async def test_ch1_means_v1v2_while_combined(bench, rows):
    async with bench(path=rows) as (app, sim, _, client):
        await enter(client, "series")
        preview = await client.call_tool(
            "supply_preview_output_on", {"channels": ["CH1"]}
        )
        assert preview.structured_content["will_go_live"] == ["V1+V2"]
        changed = await client.call_tool(
            "supply_configure", {"channels": {"CH1": {"volts": 25, "amps": 0.5}}}
        )
        assert not changed.is_error, text(changed)
        assert sim.channels["CH1"].volts == 25
        refused = await client.call_tool(
            "supply_configure", {"channels": {"CH1": {"volts": 46}}}
        )
        assert refused.is_error and "45" in text(refused)
        result = await turn_on(client, {"CH1": (25, 0.5)})
        assert not result.is_error, text(result)
        assert set(app.journal.operations()[-1]["values"]) == {"V1+V2"}
        assert "CH1 (V1+V2, series)" in text(result)

        stopped = await client.call_tool("supply_output_off", {"channels": ["CH1"]})
        assert not stopped.is_error, text(stopped)
        points = {"CH1": {"volts": 40, "amps": 0.5}}
        changed = await client.call_tool("supply_configure", {"channels": points})
        assert not changed.is_error, text(changed)
        result = await client.call_tool(
            "supply_output_on",
            {
                "channels": ["CH1"],
                "expect": points,
                "timer_s": 600,
                "high_voltage": "CH1 (V1+V2, series): 40 V, above your 30 V high-voltage line",
            },
        )
        assert not result.is_error, text(result)
        assert result.structured_content["live"]["V1+V2"] == "on"
        assert app.journal.operations()[-1]["values"] == {"V1+V2": points["CH1"]}


@pytest.mark.parametrize("name", ["CH1", "V1+V2"])
async def test_configure_refuses_a_pair_with_only_ch2_live(bench, rows, name):
    async with bench(path=rows) as (app, sim, _, client):
        assert not any(sim.channels[ch].enabled for ch in ("CH1", "CH2"))
        await enter(client, "series")
        released = await client.call_tool("bench_release", {"instruments": ["supply"]})
        assert not released.is_error, text(released)
        await settle(app)
        sim.panel_press_output()
        assert sim.live() == {"CH2"}
        mark = len(sim.sent)
        result = await client.call_tool(
            "supply_configure", {"channels": {name: {"volts": 35}}}
        )
        assert result.is_error, text(result)
        assert not setpoint_writes(sim, mark)
        assert "V1+V2" in text(result)
        snap = app.workers["supply"].state.snapshot
        assert snap["channels"]["V1+V2"]["live"] == "unknown"
        assert sim.live() == {"CH2"}


async def test_configure_reports_the_pairs_own_readback(bench, rows):
    async with bench(path=rows) as (_, sim, _, client):
        await enter(client, "series")

        def written(timeout):
            # The mode after the readback's measurement can't be read.
            measured = sim.hold_next("MEASURE:VOLTAGE? ALL")
            measured.wait = lambda _: sim.garble_next("INSTRUMENT:COMBINE?") or True
            return True

        sim.hold_next("VOLTAGE 35").wait = written
        result = await client.call_tool(
            "supply_configure", {"channels": {"CH1": {"volts": 35}}}
        )
        assert not result.is_error, text(result)
        assert result.structured_content["before"]["V1+V2"]["live"] == "off"
        assert result.structured_content["after"]["V1+V2"]["live"] == "unknown"


async def test_a_ch3_only_turn_on_is_refused_while_paired(bench, rows):
    # Entering series may leave CH2 enabled, which can't be read while paired:
    # the master would turn it on with CH3.
    async with bench(path=rows) as (_, sim, _, client):
        await enter(client, "series")
        ch3 = sim.channels["CH3"]
        result = await turn_on(client, {"CH3": (ch3.volts, ch3.amps)})
        assert result.is_error and "include V1+V2" in text(result), text(result)
        assert "OUTPUT ON" not in sim.received and sim.live() == set()


async def test_ch2_is_refused_while_combined(bench, rows):
    async with bench(path=rows) as (_, sim, _, client):
        await enter(client, "series")
        mark = len(sim.received)
        why = "CH2 is part of V1+V2 while the supply is in series; use CH1"
        for tool, arguments in (
            ("supply_output_on", {"channels": ["CH2"], "expect": {}, "timer_s": 60}),
            ("supply_configure", {"channels": {"CH2": {"volts": 1}}}),
            (
                "supply_set_live",
                {
                    "channel": "CH2",
                    "volts": 1,
                    "expect_before": {"volts": 0, "amps": 0},
                    "timer_s": 60,
                },
            ),
        ):
            result = await client.call_tool(tool, arguments)
            assert result.is_error and why in text(result), (tool, text(result))
        framing = ("INSTRUMENT:SELECT", "SYST", "*CLS", "DISP")
        written = [
            m
            for m in sim.received[mark:]
            if not m.endswith("?") and not m.startswith(framing)
        ]
        assert written == []


async def test_direct_sets_reaching_a_member_are_refused_while_combined(bench, rows):
    # The hold restores CH1 even if the simulator lets the panel select CH3.
    async with bench(path=rows) as (_, sim, _, client):
        await enter(client, "series")
        sim.panel_select("CH3")
        mark = len(sim.received)
        for command, why in (
            ("VOLT 0.5", "Direct sets on CH1 are refused"),
            ("APPL CH2,0.5,0.1", "Direct sets on CH2 are refused"),
        ):
            result = await client.call_tool(
                "command_set", {"instrument": "supply", "command": command}
            )
            assert result.is_error and why in text(result), text(result)
        sent = sim.received[mark:]
        assert not [m for m in sent if m.startswith(("VOLT", "APPL")) and "?" not in m]


async def test_bare_sets_require_a_verified_ch3_while_combined(bench):
    async with bench() as (app, sim, _, client):

        async def send(command):
            return await client.call_tool(
                "command_set", {"instrument": "supply", "command": command}
            )

        sim.panel_combine("SERIES")
        sim.panel_select("CH2")
        panel_on(sim, "CH2")
        status = await client.call_tool("supply_status", {})
        assert "wasn't restored to CH2" in text(status) and sim.selected == "CH3"
        refused = await send("VOLT 0")
        assert refused.is_error and "VOLTAGE 0" not in sim.received
        await settle(app)

        sim.panel_select("CH1")
        member = await send("CURR:STEP 0.1")
        assert member.is_error and "Direct sets on CH1" in text(member), text(member)
        await settle(app)
        sim.panel_select("CH3")
        for command in ("VOLT 0.5", "CURR 0.2", "VOLT:STEP 0.1", "CURR:STEP 0.05"):
            result = await send(command)
            assert not result.is_error, text(result)
        ch3 = sim.channels["CH3"]
        assert (ch3.volts, ch3.amps, ch3.volts_step, ch3.amps_step) == (
            0.5,
            0.2,
            0.1,
            0.05,
        )
        assert (await send("VOLT 4")).is_error
        panel_on(sim, "CH3")
        assert (await send("VOLT 1")).is_error and ch3.volts == 0.5


async def test_turning_off_ch2_while_combined_turns_the_pair_off(bench, rows):
    async with bench(path=rows) as (_, sim, _, client):
        await live_series(client)
        mark = len(sim.received)
        result = await client.call_tool("supply_output_off", {"channels": ["CH2"]})
        assert not result.is_error, text(result)
        assert "OUTPUT OFF" in sim.received[mark:] and not enable_0(sim)
        outputs = result.structured_content["outputs"]
        assert outputs["V1+V2"] == outputs["CH1"] == outputs["CH2"] == "off"
        assert sim.live() == set() and sim.combine == "SERIES"


async def test_disabling_the_pair_is_refused_and_never_sends_enable_0(bench, rows):
    async with bench(path=rows) as (_, sim, _, client):
        await enter(client, "series")
        for name in ("V1+V2", "CH1"):
            result = await client.call_tool(
                "supply_configure", {"channels": {name: {"enabled": False}}}
            )
            assert result.is_error and "out of series" in text(result)
        assert not enable_0(sim) and sim.combine == "SERIES"


@pytest.mark.parametrize("case", ["off", "error, then on", "enabled before and on"])
async def test_a_stopped_turn_on_never_clears_the_carriers_enable(bench, rows, case):
    # The panel's Output key with the enable held, on a carrier enabled before the
    # call; or at the enable's readback, before the error drain stops the call.
    async with bench(path=rows) as (_, sim, _, client):
        await enter(client, "series", {"V1+V2": {"volts": 25, "amps": 0.5}})
        if case.startswith("enabled before"):
            sim.panel_enable("CH1", True)
        else:
            sim.error_on_next("OUTPUT:ENABLE 1", -200, "Execution error")
        release = sim.hold_next("OUTPUT:ENABLE 1")
        task = asyncio.create_task(turn_on(client, {"V1+V2": (25, 0.5)}))
        await wait_until(lambda: sim.received[-1:] == ["OUTPUT:ENABLE 1"])
        if case == "error, then on":
            readback = sim.hold_next("OUTPUT:ENABLE?")
            release.set()
            await wait_until(lambda: sim.received[-1:] == ["OUTPUT:ENABLE?"])
            release = readback
        if case != "off":
            sim.panel_press_output()
        release.set()
        result = await task
        assert result.is_error
        said = text(result)
        if case == "off":
            assert "V1+V2 is left enabled with the master off" in said, said
            assert sim.channels["CH1"].enabled and not sim.master
        else:
            assert "whole supply off, verified off" in said, said
            assert not sim.master and sim.live() == set()
        assert sim.combine == "SERIES" and not enable_0(sim)


@pytest.mark.parametrize("member", ["CH1", "CH2"])
async def test_failed_member_cap_blocks_a_pair_until_restored(bench, rows, member):
    rows.write_text(
        rows.read_text().replace(
            f"{member} = {{ volts =", f"{member} = {{ supply_volts_cap = true, volts ="
        )
    )
    async with bench(path=rows) as (app, sim, _, client):
        await enter(client, "parallel")
        sim.ignore_next("VOLTAGE:LIMIT:STATE ON")
        left = await enter(client, "off")
        assert f"{member}'s managed cap" in text(left)
        assert not sim.channels[member].vlimit_on
        points = {"V1+V2": {"volts": 5, "amps": 0.1}}
        await enter(client, "series", points)
        # A paired carrier cap cannot confirm even CH1's independent cap.
        sim.panel_set_vlimit("CH1", 5, True)
        mark = len(sim.sent)
        result = await turn_on(client, {"V1+V2": (5, 0.1)})
        assert result.is_error and f"{member}'s cap" in text(result), text(result)
        assert not any(
            s.text.startswith(
                ("OUTPUT:TIMER ", "OUTPUT:TIMER:DELAY ", "OUTPUT:ENABLE ", "OUTPUT ON")
            )
            for s in sim.sent[mark:]
        )
        assert not raises.cap_writes(sim, mark)
        assert not app.journal.operations()
        await enter(client, "off")
        assert sim.channels[member].vlimit_on
        await enter(client, "series", points)
        result = await turn_on(client, {"V1+V2": (5, 0.1)})
        assert not result.is_error, text(result)


@pytest.mark.parametrize("overtaken", [False, True])
async def test_a_failed_ch3_cap_stops_a_pair_enabled_before_preparation(
    bench, rows, overtaken
):
    """With a stop waiting too: it never holds up the put-back's own OUTPUT OFF."""
    async with bench(path=rows) as (app, sim, _, client):
        await enter(client, "series", {"V1+V2": {"volts": 25, "amps": 0.5}})
        sim.panel_enable("CH1", True)
        sim.panel_set_vlimit("CH3", 5, False)
        assert not sim.master
        mark = len(sim.received)
        release = sim.hold_next("VOLTAGE:LIMIT 3.6")
        task = asyncio.create_task(turn_on(client, {"V1+V2": (25, 0.5)}))
        await wait_until(lambda: sim.received[-1:] == ["VOLTAGE:LIMIT 3.6"])
        sim.panel_press_output()
        assert "CH1" in sim.live()
        if overtaken:
            app.workers["supply"].begin_safe()
        else:
            sim.garble_next("VOLTAGE:LIMIT?")
        release.set()
        result = await task
        said = text(result)
        why = "a stop ran after this" if overtaken else "CH3's cap read back"
        assert result.is_error and why in said, said
        wire = sim.received[mark:]
        assert "OUTPUT OFF" in wire and not sim.master and not sim.live(), said
        assert "whole supply off, verified off" in said, said
        assert sim.combine == "SERIES" and sim.channels["CH1"].enabled
        assert "OUTPUT ON" not in wire and not enable_0(sim)
        assert not app.journal.operations()


async def test_a_lost_enable_reply_leaves_the_paired_master_unknown(bench, rows):
    async with bench(path=rows) as (app, sim, _, client):
        await enter(client, "series", {"V1+V2": {"volts": 25, "amps": 0.5}})
        sim.panel_enable("CH1", True)
        release = sim.hold_next("OUTPUT:ENABLE 1")
        task = asyncio.create_task(turn_on(client, {"V1+V2": (25, 0.5)}))
        await wait_until(lambda: sim.received[-1:] == ["OUTPUT:ENABLE 1"])
        sim.panel_press_output()
        sim.ignore_next("OUTPUT:ENABLE?")
        release.set()
        result = await task
        assert result.is_error and sim.master and "CH1" in sim.live()
        assert sim.received[-1] == "OUTPUT:ENABLE?"
        assert "OUTPUT ON" not in sim.received and not enable_0(sim)
        assert not app.journal.operations()
        said = text(result)
        assert "master off" not in said and "master read off" not in said, said
        assert "V1+V2 may be live" in said and "master is unknown" in said, said
        assert "couldn't send or verify OUTPUT OFF" in said, said
        assert "bench_safe still turns the outputs off" in said, said


async def test_a_paired_put_back_stop_is_verified_before_it_is_claimed(bench, rows):
    async with bench(path=rows) as (app, sim, _, client):
        await enter(client, "series", {"V1+V2": {"volts": 25, "amps": 0.5}})
        sim.panel_enable("CH1", True)
        release = sim.hold_next("OUTPUT:ENABLE 1")
        task = asyncio.create_task(turn_on(client, {"V1+V2": (25, 0.5)}))
        await wait_until(lambda: sim.received[-1:] == ["OUTPUT:ENABLE 1"])
        sim.panel_press_output()
        off = sim.hold_next("OUTPUT OFF")
        off.wait = lambda timeout: sim.garble_next("OUTPUT?") or True
        release.set()
        said = text(await task)
        assert "couldn't verify it off (CH1 reads unknown" in said, said
        assert "verified off" not in said and not sim.master
        snapshot = app.workers["supply"].state.snapshot
        assert snapshot["channels"]["V1+V2"]["live"] == "unknown"


async def test_set_live_moves_v1v2_and_keeps_series(bench, rows):
    async with bench(path=rows) as (app, sim, _, client):
        await live_series(client)
        mark = len(sim.received)
        result = await client.call_tool(
            "supply_set_live",
            {
                "channel": "V1+V2",
                "volts": 28,
                "expect_before": {"volts": 25, "amps": 0.5},
                "timer_s": 300,
            },
        )
        assert not result.is_error, text(result)
        assert sim.channels["CH1"].volts == 28 and sim.combine == "SERIES"
        assert app.journal.operations()[-1]["values"] == {
            "V1+V2": {"volts": 28, "amps": 0.5}
        }
        assert "INSTRUMENT:SELECT CH2" not in sim.received[mark:]


async def test_set_live_keeps_the_deadline_when_only_the_carrier_reads_off(bench, rows):
    async with bench(path=rows) as (app, sim, _, client):
        await enter(client, "series", {"V1+V2": {"volts": 5}})
        ch3 = sim.channels["CH3"]
        on = await turn_on(client, {"V1+V2": (5, 0.1), "CH3": (ch3.volts, ch3.amps)})
        assert not on.is_error, text(on)
        release = sim.hold_next("VOLTAGE 6")
        change = asyncio.create_task(
            client.call_tool(
                "supply_set_live",
                {
                    "channel": "V1+V2",
                    "expect_before": {"volts": 5, "amps": 0.1},
                    "volts": 6,
                    "timer_s": 2,
                },
            )
        )
        try:
            await wait_until(lambda: sim.received[-1:] == ["VOLTAGE 6"])
            app.sleep(3)
        finally:
            release.set()
        result = await change
        assert not result.is_error, text(result)
        assert sim.live() == {"CH3"}
        data = result.structured_content
        outcome = app.journal.operations()[-1]["outcome_detail"]
        assert data["after"]["live"] == outcome["live"] == "unknown"
        assert data["due_by"] is not None and data["due_by"] == outcome["due_by"]
        assert "nothing is due" not in text(result)


async def test_a_panel_uncombine_during_set_live_refuses_before_the_commit(bench, rows):
    # V1+V2's 25 V would otherwise go to an independent CH1, whose row is 5.5 V.
    async with bench(path=rows) as (app, sim, _, client):
        await live_series(client, volts=5)
        done = len(app.journal.operations())
        release = sim.hold_next("OUTPUT:TIMER?")
        task = asyncio.create_task(
            client.call_tool(
                "supply_set_live",
                {
                    "channel": "V1+V2",
                    "volts": 25,
                    "expect_before": {"volts": 5, "amps": 0.5},
                    "timer_s": 300,
                },
            )
        )
        await wait_until(lambda: sim.received[-1:] == ["OUTPUT:TIMER?"])
        sim.panel_combine("NONE")
        release.set()
        result = await task
        assert result.is_error and "V1+V2 needs the supply in series" in text(result)
        assert sim.channels["CH1"].volts == 5
        assert len(app.journal.operations()) == done


@pytest.mark.parametrize(
    "mode,pair,volts,amps", [("series", "V1+V2", 45, 1), ("parallel", "I1+I2", 12, 2.5)]
)
async def test_status_uses_the_active_limits_only_on_the_carrier(
    bench, rows, mode, pair, volts, amps
):
    async with bench(path=rows) as (_, _, _, client):

        async def limits():
            status = await client.call_tool("supply_status", {})
            assert not status.is_error, text(status)
            channels = status.structured_content["channels"]
            return {name: row["limits"] for name, row in channels.items()}

        independent = await limits()
        await enter(client, mode)
        paired = await limits()
        assert (paired[pair]["volts"], paired[pair]["amps"]) == (volts, amps)
        assert paired["CH1"] == paired[pair] != independent["CH1"]
        assert paired["CH2"] == independent["CH2"]
        assert paired["CH3"] == independent["CH3"]
        await enter(client, "off")
        assert await limits() == independent


async def test_status_shows_the_combined_output(bench, rows):
    async with bench(path=rows) as (_, _sim, _, client):
        await enter(client, "series", {"V1+V2": {"volts": 25, "amps": 0.5}})
        status = await client.call_tool("supply_status", {})
        assert not status.is_error, text(status)
        channels = status.structured_content["channels"]
        pair = channels["V1+V2"]
        # CH2 has no state bits while paired: off by the master and ALL (§8).
        assert (pair["volts_set"], pair["amps_set"]) == (25, 0.5)
        assert pair["live"] == channels["CH2"]["live"] == "off"
        assert channels["CH1"]["live"] == "off"
        assert pair["limits"]["volts"] == 45
        for name in ("CH1", "CH2"):
            assert channels[name]["part_of"] == "CH1 (V1+V2, series)"
        assert channels["CH3"]["part_of"] is None
        result = await turn_on(client, {"V1+V2": (25, 0.5)})
        assert not result.is_error, text(result)
        status = await client.call_tool("supply_status", {})
        live = status.structured_content["channels"]
        assert live["V1+V2"]["live"] == "on" and live["CH2"]["live"] == "unknown"


async def test_bench_status_names_the_live_pair_without_a_timer(bench, rows):
    async with bench(path=rows) as (_, _, _, client):
        await enter(client, "series", {"V1+V2": {"volts": 5}})
        on = await turn_on(client, {"V1+V2": (5, 0.1)}, timer_s="none")
        assert not on.is_error, text(on)
        for refresh in (False, True):
            if refresh:
                status = await client.call_tool("supply_status", {})
                assert status.structured_content["channels"]["V1+V2"]["no_timer"]
            bench_status = await client.call_tool("bench_status", {})
            unit = bench_status.structured_content["units"][0]
            assert set(unit["no_timer"]) == {"CH1", "V1+V2"}


async def idle_snapshot(app):
    return await app.workers["supply"].submit(
        app.drivers["supply"].idle_snapshot,
        label="idle",
        authority=Authority(None, "idle", "none"),
        writes=False,
        deadline_s=OWN_ITEM_S,
    )


@pytest.mark.parametrize("tool", ["status", "idle", "configure", "same mode"])
@pytest.mark.parametrize("fault", ["changed mode", "unread mode"])
async def test_a_pair_reads_off_only_in_the_same_mode(
    bench, rows, monkeypatch, tool, fault
):
    async with bench(path=rows) as (app, sim, _, client):
        await enter(client, "series")
        if tool == "idle":
            released = await client.call_tool(
                "bench_release", {"instruments": ["supply"]}
            )
            assert not released.is_error, text(released)
            await settle(app)
        reading = sim._reading

        def read(call, quantity, paired_measure=False):
            if quantity == "volts" and call.args == ("ALL",):
                if fault == "changed mode":
                    sim.panel_combine("PARALLEL")
                else:
                    sim.garble_next("INSTRUMENT:COMBINE?")
            return reading(call, quantity, paired_measure)

        monkeypatch.setattr(sim, "_reading", read)
        mark = len(sim.sent)
        if tool in ("configure", "same mode"):
            result = await client.call_tool(
                "supply_configure",
                {"channels": {"V1+V2": {"amps": 0.2}}}
                | ({"combine": "series"} if tool == "same mode" else {}),
            )
            assert result.is_error, text(result)
            assert not setpoint_writes(sim, mark)
            return
        if tool == "status":
            status = await client.call_tool("supply_status", {})
            assert not status.is_error, text(status)
            channels = status.structured_content["channels"]
        else:
            channels = (await idle_snapshot(app))["channels"]
        for name in ("CH1", "CH2", "V1+V2"):
            assert channels[name]["live"] == "unknown"


async def test_idle_yields_the_second_mode_read_to_a_stop(bench, rows):
    async with bench(path=rows) as (app, sim, _, client):
        await enter(client, "series")
        released = await client.call_tool("bench_release", {"instruments": ["supply"]})
        assert not released.is_error, text(released)
        await settle(app)
        release = sim.hold_next("MEASURE:VOLTAGE? ALL")
        idle = asyncio.create_task(idle_snapshot(app))
        try:
            await wait_until(lambda: sim.received[-1:] == ["MEASURE:VOLTAGE? ALL"])
            mark = len(sim.received)
            stop = asyncio.create_task(client.call_tool("supply_output_off", {}))
            await wait_until(app.workers["supply"]._turn_off_waiting)
        finally:
            release.set()
        snap, result = await asyncio.gather(idle, stop)
        assert not result.is_error, text(result)
        assert snap["channels"]["CH2"]["live"] == "unknown"
        wire = sim.received[mark:]
        assert wire[: wire.index("OUTPUT OFF")].count("INSTRUMENT:COMBINE?") == 1


async def test_an_off_combined_supply_reads_idle(bench, rows):
    async with bench(path=rows) as (app, sim, _, client):
        await enter(client, "series", {"V1+V2": {"volts": 25, "amps": 0.5}})
        released = await client.call_tool("bench_release", {"instruments": ["supply"]})
        assert not released.is_error, text(released)
        await settle(app)
        snapshot = await idle_snapshot(app)
        assert snapshot is not None
        assert "MEASURE:VOLTAGE? ALL" in sim.received[-6:]
        lives = {n: c["live"] for n, c in snapshot["channels"].items()}
        assert lives == dict.fromkeys(lives, "off"), lives


async def test_idle_resolves_ch2_after_the_pair_timer_expires(bench, rows):
    """Voltage left on the pair, or a voltage that wasn't read, keeps nothing busy."""
    async with bench(path=rows) as (app, sim, _, client):
        await enter(client, "series", {"V1+V2": {"volts": 5}})
        sim.garble_next("MEASURE:VOLTAGE? ALL")
        on = await turn_on(client, {"V1+V2": (5, 0.1)}, timer_s=5)
        assert not on.is_error, text(on)
        sim.leave_voltage("CH1", 3.7)
        app.sleep(6)
        released = await client.call_tool("bench_release", {"instruments": ["supply"]})
        assert not released.is_error, text(released)
        await settle(app)
        assert not sim.live() and not sim.master
        mark = len(sim.received)
        assert await daemon.idle_answer(app, drain=True) == {"idle": True}
        snap = app.workers["supply"].state.snapshot
        assert "MEASURE:VOLTAGE? ALL" in sim.received[mark:]
        assert all(c["live"] == "off" for c in snap["channels"].values())
        assert not app.drivers["supply"].busy_reasons(app.workers["supply"].state)


@pytest.mark.parametrize("mode,pair", [("series", "V1+V2"), ("parallel", "I1+I2")])
@pytest.mark.parametrize("block", ["lease", "drain", "quarantine"])
async def test_combined_name_stop_goes_through_every_block(
    bench, rows, session, mode, pair, block
):
    async with bench(path=rows) as (app, sim, _, client):
        await enter(client, mode, {pair: {"volts": 5, "amps": 0.1}})
        on = await turn_on(client, {pair: (5, 0.1)})
        assert not on.is_error, text(on)
        worker = app.workers["supply"]
        if block == "drain":
            app.draining = True
            worker.drain()
        elif block == "quarantine":
            await quarantine(app, client)
        assert sim.live() == {"CH1", "CH2"}
        mark, clears = len(sim.received), sim.clears
        args = {"channels": [pair]}
        if block == "lease":
            [lease] = app.leases.snapshot()
            assert lease["holder_id"] == session.public_id
            other = new_session("session B")
            await open_connection(app, other)
            try:
                async with connected(app, "legacy", other) as stopper:
                    result = await stopper.call_tool("supply_output_off", args)
            finally:
                await app.lease_call(
                    app.leases.connection_closed, other.token, other.connection_id
                )
            assert app.leases.snapshot() == [lease]
        else:
            result = await client.call_tool("supply_output_off", args)
        assert not result.is_error, text(result)
        outputs = result.structured_content["outputs"]
        assert outputs[pair] == outputs["CH1"] == outputs["CH2"] == "off"
        sent = sim.received[mark:]
        assert "INSTRUMENT:COMBINE?" in sent[sent.index("OUTPUT OFF") + 1 :]
        assert not sim.master and not sim.live()
        if block == "quarantine":
            assert sim.clears > clears
            assert sent[0] == "*IDN?"
            assert worker.state.health is Health.OK


@pytest.mark.parametrize("mode,pair", [("series", "V1+V2"), ("parallel", "I1+I2")])
@pytest.mark.parametrize("route", ["quarantine", "replug"])
async def test_combined_stop_identity_refusal_names_bench_safe(
    bench, rows, mode, pair, route
):
    async with bench(path=rows) as (app, sim, _, client):
        await enter(client, mode, {pair: {"volts": 5, "amps": 0.1}})
        on = await turn_on(client, {pair: (5, 0.1)})
        assert not on.is_error, text(on)
        if route == "quarantine":
            await quarantine(app, client)
        else:
            sim.gone = True
            sim.gone = False
        mark, clears = len(sim.received), sim.clears
        sim.garble_next("*IDN?")
        result = await client.call_tool("supply_output_off", {"channels": [pair]})
        assert result.is_error and "*IDN? read" in text(result), text(result)
        if route == "quarantine":
            assert sim.clears > clears
        assert sim.received[mark:] == ["*IDN?"]
        assert sim.live() == {"CH1", "CH2"}
        assert "Try bench_safe" in text(result)
        safe = await client.call_tool("bench_safe")
        assert not safe.is_error and safe.structured_content["all_off"], text(safe)
        assert not sim.live()


async def test_turning_off_v1v2_works_in_any_mode(bench, rows):
    async with bench(path=rows) as (_, sim, _, client):
        for names in (["V1+V2"], ["V1+V2", "CH3"]):
            await live_series(client)
            mark = len(sim.received)
            result = await client.call_tool("supply_output_off", {"channels": names})
            assert not result.is_error, text(result)
            assert "OUTPUT OFF" in sim.received[mark:] and not enable_0(sim)
            outputs = result.structured_content["outputs"]
            assert {outputs[n] for n in ("V1+V2", "CH1", "CH2", "CH3")} == {"off"}
            assert "isn't a channel" not in text(result)
        sim.panel_combine("NONE")
        panel_on(sim, "CH1", "CH2")
        result = await client.call_tool("supply_output_off", {"channels": ["V1+V2"]})
        assert not result.is_error, text(result)
        outputs = result.structured_content["outputs"]
        assert outputs["CH1"] == outputs["CH2"] == "off"


async def test_a_panel_uncombine_after_the_preview_refuses_the_turn_on(bench, rows):
    async with bench(path=rows) as (_, sim, _, client):
        await enter(client, "series", {"V1+V2": {"volts": 25, "amps": 0.5}})
        preview = await client.call_tool(
            "supply_preview_output_on", {"channels": ["V1+V2"]}
        )
        assert preview.structured_content["will_go_live"] == ["V1+V2"]
        sim.panel_combine("NONE")
        result = await turn_on(client, {"V1+V2": (25, 0.5)})
        assert result.is_error and "V1+V2 needs the supply in series" in text(result)
        assert "OUTPUT ON" not in sim.received
        assert "OUTPUT:ENABLE 1" not in sim.received


async def test_independent_ch1_keeps_its_own_limit(bench, rows):
    async with bench(path=rows) as (_, sim, _, client):
        refused = await client.call_tool(
            "supply_configure", {"channels": {"CH1": {"volts": 8}}}
        )
        assert refused.is_error and "5.5" in text(refused)
        sim.panel_set("CH1", volts=8)
        result = await turn_on(client, {"CH1": (8, sim.channels["CH1"].amps)})
        assert result.is_error and "5.5" in text(result)
        assert "OUTPUT ON" not in sim.received


async def test_preview_warns_only_when_the_carrier_cap_reads_off(bench, rows):
    async with bench(path=rows) as (_, sim, _, client):
        await enter(client, "series")

        async def preview():
            result = await client.call_tool(
                "supply_preview_output_on", {"channels": ["CH1"]}
            )
            assert not result.is_error, text(result)
            return result.structured_content

        warning = (
            "CH1 (V1+V2, series) has no cap in the supply: only Beamfind's 45 V"
            " limit and your approval bound it"
        )
        assert warning in (await preview())["notes"]
        sim.panel_set_vlimit("CH1", 11, True)
        assert warning not in (await preview())["notes"]
        sim.garble_next("VOLTAGE:LIMIT:STATE?")
        unread = await preview()
        assert warning not in unread["notes"]
        assert "V1+V2's cap couldn't be read" in unread["blocked"]


async def test_a_summed_carrier_cap_binds_v1v2(bench, tmp_path):
    body = (
        raises.body("2230")
        .replace("amps = 0.5 }", "amps = 0.5, supply_volts_cap = true }")
        .replace(
            "volts = 30.0, amps = 0.1 }",
            "volts = 5.5, amps = 0.1, supply_volts_cap = true }",
        )
        .replace(
            '"V1+V2" = { volts = 0, amps = 0 }', '"V1+V2" = { volts = 45, amps = 1 }'
        )
    )
    async with bench(path=write_bench(tmp_path, body)) as (_, sim, _, client):
        await enter(client, "series")
        assert sim.channels["CH1"].vlimit == 11
        sim.panel_set_vlimit("CH1", 11.0, True)
        refused = await client.call_tool(
            "supply_configure", {"channels": {"V1+V2": {"volts": 12}}}
        )
        assert refused.is_error and "above its cap" in text(refused)
        assert "11" in text(refused) and sim.channels["CH1"].volts < 12
        sim.panel_set("CH1", volts=11)
        mark = len(sim.received)
        refused = await turn_on(client, {"V1+V2": (12, sim.channels["CH1"].amps)})
        assert refused.is_error
        assert "CH1 (V1+V2, series): 12 V is above its cap on the 2230, 11.0 V" in text(
            refused
        )
        assert not [
            m
            for m in sim.received[mark:]
            if "?" not in m
            and not m.startswith(("*CLS", "SYSTEM:", "INSTRUMENT:SELECT "))
        ]


async def test_i1i2_turns_on_in_parallel(bench, rows):
    async with bench(path=rows) as (app, sim, _, client):
        await enter(client, "parallel", {"I1+I2": {"volts": 5, "amps": 2}})
        result = await turn_on(client, {"I1+I2": (5, 2)})
        assert not result.is_error, text(result)
        assert result.structured_content["live"]["I1+I2"] == "on"
        assert app.journal.operations()[-1]["values"] == {
            "I1+I2": {"volts": 5, "amps": 2}
        }
        assert sim.combine == "PARALLEL" and sim.channels["CH1"].amps == 2


@pytest.mark.parametrize("channels", [["V1+V2"], ["CH1"], ["CH2"], None])
async def test_the_mode_read_after_a_turn_off_is_reported(bench, rows, channels):
    async with bench(path=rows) as (_, sim, _, client):
        await live_series(client)
        release = sim.hold_next("OUTPUT OFF")
        task = asyncio.create_task(
            client.call_tool("supply_output_off", {"channels": channels})
        )
        await wait_until(lambda: sim.received[-1:] == ["OUTPUT OFF"])
        sim.panel_combine("NONE")
        release.set()
        result = await task
        assert not result.is_error, text(result)
        assert not sim.master and not enable_0(sim)
        assert "the supply now reads NONE (independent), not SERIES" in text(result)


async def test_ch3_only_stop_reports_a_mode_change(bench, rows):
    async with bench(path=rows) as (_, sim, _, client):
        await enter(client, "series")
        panel_on(sim, "CH3")
        mark = len(sim.received)
        release = sim.hold_next("CHANNEL:OUTPUT OFF")
        task = asyncio.create_task(
            client.call_tool("supply_output_off", {"channels": ["CH3"]})
        )
        try:
            await wait_until(lambda: sim.received[-1:] == ["CHANNEL:OUTPUT OFF"])
            sim.panel_combine("NONE")
        finally:
            release.set()
        result = await task
        assert not result.is_error, text(result)
        assert "CH3" not in sim.live() and "OUTPUT OFF" not in sim.received[mark:]
        assert "the supply now reads NONE (independent), not SERIES" in text(result)


async def test_carrier_readings_are_judged_by_the_combined_row(bench, rows):
    # 8 V exceeds CH1's 5.5 V limit but fits V1+V2's 45 V limit.
    async with bench(path=rows) as (_, sim, _, client):
        result = await enter(client, "series", {"V1+V2": {"volts": 8}})
        assert sim.channels["CH1"].volts == 8
        assert "CH1 (V1+V2, series)" in text(result)
        status = await client.call_tool("supply_status", {})
        notices = " ".join(status.structured_content["notices"])
        assert "8 V, is above" not in notices, notices
