"""Fluke's 8846A and its kin, whose driver was written from their manuals, over its simulator, on
a serial line or behind a pretend adapter. What it has from the 34401A's is tested there."""

from types import SimpleNamespace

import pytest
from meter.conformance import NETWORK_CHECKS, meter_rig, meter_unit, run_conformance

from beamfind.config import ConfigError
from beamfind.instruments.base import ToolError, check_driver
from beamfind.instruments.fluke8846a import Fluke8846A, FlukeMeasureArgs
from beamfind.sim.fluke8846a import Sim8846A, SimLine8846A

pytestmark = pytest.mark.anyio

FAMILY = Fluke8846A
PANEL = SimpleNamespace(
    in_remote=lambda sim: sim.remote,
    take_back=lambda sim: sim.local(),
    change=lambda sim: sim.panel(function="RES"),
    setting="DETector:BANDwidth 3",
    other_setting="INPut:IMPedance:AUTO ON",
    query="DATA:POINts?",
)


def on_a_line(*, clock, serial="1234567", line_settings=None, model="8846A"):
    return SimLine8846A(clock, line_settings, serial=serial, model=model)


on_a_line.entry = {
    "baud": 9600,
    "data_bits": 8,
    "parity": "none",
    "stop_bits": 1,
    "instrument_serial": "1234567",
    "current_jack": "400mA",
    "unconfirmed": True,
}


def on_gpib(*, clock, **_):
    return Sim8846A(clock)


on_gpib.entry = {"current_jack": "400mA"}


def rig_for(tmp_path, make_sim=on_a_line, **how):
    return meter_rig(FAMILY, make_sim, tmp_path, **how)


def configure(rig, count=0, **args):
    return rig.driver.measure(rig.call, FlukeMeasureArgs(count=count, **args))


def notes(result) -> str:
    return " ".join(result.notes)


def settings_sent(rig, start=0) -> list[str]:
    lines = [line for line in rig.lines[start:] if not line.endswith("?")]
    return [line for line in lines if not line.startswith("SYST")]


@pytest.mark.parametrize("make_sim", [on_a_line, on_gpib])
@pytest.mark.parametrize("check", NETWORK_CHECKS)
async def test_conformance(check, make_sim, tmp_path):
    check_driver(FAMILY)
    await run_conformance(FAMILY, make_sim, tmp_path=tmp_path, panel=PANEL, only=check)


async def test_which_names_and_lines_it_takes(tmp_path):
    """Each by its own number, whatever case the maker is in. Its other command set and a port
    set for a terminal are named, since the user can put them right."""
    ours = FAMILY(meter_unit(FAMILY, **on_a_line.entry))
    for model in ("8845A", "8846A", "DMM4040", "DMM4050"):
        name = on_a_line(clock=None, model=model).identity
        for reply in (name, "+" + name, name.replace("FLUKE,", "Fluke, ")):
            for identity in (FAMILY.found_identity(reply), ours.check_identity(reply)):
                assert (identity.row.idn_model, identity.serial) == (model, "1234567")
                assert identity.firmware == "08/02/10-11:53" and identity.unconfirmed
    name = on_a_line(clock=None).identity
    with pytest.raises(ToolError, match="expected '1234567', found '7654321'"):
        ours.check_identity(name.replace("1234567", "7654321"))
    for reply, says in (
        ("FLUKE, 45, 1234567, 1.0 D1.0", "set to that meter's commands"),
        (f"*IDN?\r{name}", "set for a terminal"),
        ("1>", "set for a terminal"),
        ("+1.0071E+21", "form of a Fluke 8842A's"),
        ("+1.00000000E+00", "so it's an old one"),
        ("FLUKE,8842A,0,V4.0", "isn't one this driver lists"),
        ("HEWLETT-PACKARD,34401A,0,11-5-2", "isn't one this driver lists"),
    ):
        for ask in (FAMILY.found_identity, ours.check_identity):
            with pytest.raises(ToolError, match=says):
                ask(reply)
    line = on_a_line.entry
    FAMILY(meter_unit(FAMILY, **line | {"baud": 115200, "stop_bits": 2}))
    for wrong in ({"baud": 300}, {"data_bits": 7}, {"stop_bits": 3}):
        with pytest.raises((ConfigError, ValueError)):
            FAMILY(meter_unit(FAMILY, **line | wrong))


@pytest.mark.parametrize(
    ("asked", "lead", "sent", "value", "said"),
    [
        ({"range": 0.4}, "400mA", "0.4", 0.02, ""),
        ({"range": 0.1}, "100mA", "0.1", 0.02, ""),
        ({"range": 0.4}, "100mA", None, None, "0.1 A on 100mA.*use the 1 A range"),
        ({"range": 1}, "10A", "1", 0.02, ""),
        ({"range": 3}, "10A", "3", 0.02, ""),
        # The bench file's lead is in the other jack, so there's nothing to measure.
        ({"range": 3}, "400mA", "", 0, "measures on its 10A jack, and by the bench"),
        ({"range": "auto"}, "400mA", None, None, "1, 3 or 10 A on 10A. By the bench"),
        ({}, "10A", None, None, "the lead is in 10A. No setting was sent"),
        ({"range": 1, "rear": True}, "10A", None, None, "is rear. No setting was"),
    ],
)
async def test_the_range_names_the_amps_jack(tmp_path, asked, lead, sent, value, said):
    unit = meter_unit(FAMILY, **on_a_line.entry | {"current_jack": lead})
    async with rig_for(tmp_path, unit=unit) as rig:
        sim, asked = rig.sim, dict(asked)
        sim.lead = "10A" if lead == "10A" else "400mA"  # two labels for one jack
        sim.signal["CURR:DC"] = 0.02
        sim.garbled = {"ROUT:TERM": '"REAR"' if asked.get("rear") else '"FRON"'}
        sim.rear = asked.pop("rear", False)
        call = configure(rig, 1, function="dc_current", **asked)
        if value is None:
            with pytest.raises(ToolError, match=said):
                await call
            assert settings_sent(rig) == []
            return
        done = await call
        assert done.readings[0].value == value and said in notes(done)
        assert "may have opened" in notes(done)
        if not sent:  # nor may it go unsaid where nothing is read
            assert said in notes(await configure(rig, function="dc_current", **asked))
        if sent:
            assert settings_sent(rig) == [
                'FUNCtion "CURR:DC"',
                "CURRent:DC:RANGe:AUTO OFF",
                f"CURRent:DC:RANGe {sent}",
            ]
        assert done.after.amps_terminals == (lead if sent else "10A")
        step = {0.1: 1e-7, 0.4: 1e-6, 1: 1e-6, 3: 1e-5}[asked["range"]]
        assert done.readings[0].resolution == step  # U p. 1-20


async def test_an_automatic_range_from_the_panel_may_move_to_the_other_jack(tmp_path):
    """That's no change by somebody else, and the note goes by where it ended."""
    async with rig_for(tmp_path, initialize=False) as rig:
        sim = rig.sim
        sim.panel(function="CURR:DC", CURR_DC_RANG_AUTO=True)
        sim.signal["CURR:DC"] = 0.02
        assert "measures on its" not in notes(await rig.read())
        rig.hold = "held"
        sim.signal["CURR:DC"] = 2.0
        result = await rig.read()
        assert result.readings[0].value == 2 and "on its 10A jack" in notes(result)
        # Within a burst it's there and back.
        came, measure = iter((0.02, 2.0, 2.0, 0.02)), sim._measure

        def moving():
            sim.signal["CURR:DC"] = next(came)
            return measure()

        sim._measure = moving
        burst = await rig.read(mode="burst", count=4)
        assert [r.range for r in burst.readings] == [0.1, 3, 3, 0.1]
        assert notes(burst).count("on its 10A jack") == 1
        await rig.status()
        assert rig.worker.takeovers() == 0


@pytest.mark.parametrize(
    ("model", "function", "limit", "name"),
    [
        ("8846A", "ac_volts", 1000, "VOLT:AC"),
        ("DMM4040", "ac_volts", 750, "VOLT:AC"),
        ("DMM4040", "ac_volts", 1000, None),
        ("8846A", "ohms_2w", 10, "RES"),
        ("8845A", "ohms_2w", 10, None),
        ("DMM4050", "ac_current", 1e-4, "CURR:AC"),
        ("8845A", "ac_current", 1e-4, None),
    ],
)
async def test_each_model_has_its_own_ranges(tmp_path, model, function, limit, name):
    def sim(**how):
        return on_a_line(**how, model=model)

    sim.entry = on_a_line.entry
    async with rig_for(tmp_path, sim) as rig:
        rig.sim.top_ac = 750.0 if limit == 750 else 1000.0
        call = configure(rig, 1, function=function, range=limit)
        if name is None:
            with pytest.raises(ToolError, match="No setting was sent"):
                await call
            assert settings_sent(rig) == []
            return
        done = await call
        assert done.stopped is None and rig.sim.values[f"{name}:RANG"] >= limit
        assert (done.after.range, done.readings[0].range) == (limit, limit)


LINEAR = {"CALC_KMAT_STAT": True, "CALC_KMAT_MMF": 2.0}


@pytest.mark.parametrize(
    ("function", "panel", "signal", "value", "said"),
    [
        ("VOLT:DC", LINEAR, 5.0, None, "mx+b is on"),
        ("TEMP:RTD", {"UNIT_TEMP": "F"}, 77.0, (77.0, "°F"), "the probe set"),
        ("CAP", {}, 1e-7, (1e-7, "F"), ""),
        ("DIOD", {}, 1.85, (1.85, "V"), ""),
        ("RES", {}, 9.9e37, (None, "ohm"), "beyond the range"),
        ("VOLT:DC", {}, 1.2345, (1.2345, "V"), ""),
    ],
)
async def test_what_a_number_means(tmp_path, function, panel, signal, value, said):
    async with rig_for(tmp_path, initialize=False) as rig:
        sim = rig.sim
        sim.panel(function=function, **panel)
        sim.signal[function] = signal
        if value is None:
            with pytest.raises(ToolError, match="mx.b is on") as refused:
                await rig.read()
            assert "CALCulate:KMATh:STATe OFF" in refused.value.next_step
            with pytest.raises(ToolError, match="mx.b is on"):
                await configure(rig, 1, function="ohms_2w", range=100)
            assert "READ?" not in rig.lines and settings_sent(rig) == []
            assert said in notes(await rig.status())
            await rig.set("CALCulate:KMATh:STATe OFF")
            assert (await rig.read()).readings[0].value == signal
            return
        # An overload may come without its sign (p. 39), and a reading shorter (p. 22).
        forms = {9.9e37: "9.90000000E+37", 1.2345: "+1.2345E+0"}
        if signal in forms:
            sim.garbled = {"READ": forms[signal]}
        result = await rig.read()
        assert (result.readings[0].value, result.readings[0].unit) == value
        assert said in notes(result)
        assert "Function: unknown" not in (await rig.status()).summary()


async def test_capacitance_goes_back_to_an_automatic_range(tmp_path):
    async with rig_for(tmp_path, initialize=False) as rig:
        rig.sim.panel(function="CAP", CAP_RANG_AUTO=False)
        done = await configure(rig, range="auto")
        assert done.stopped is None and done.after.autorange is True


async def test_a_change_of_function_waits_for_null_and_the_second_display(tmp_path):
    """Null goes on taking its value off here, and the meter refuses what doesn't fit its
    second display."""
    async with rig_for(tmp_path) as rig:
        sim = rig.sim
        sim.panel(CALC_FUNC="NULL", CALC_STAT=True, CALC_NULL_OFFS=0.5)
        rig.driver.forget()
        with pytest.raises(ToolError, match="would go on taking") as refused:
            await configure(rig, function="ohms_2w")
        assert "CALCulate:STATe OFF" in refused.value.next_step
        assert settings_sent(rig) == []
        await rig.set("CALCulate:STATe OFF")
        sim.second = True
        stopped = (await configure(rig, 1, function="ohms_2w")).stopped
        assert "press 2ND MEAS until it's off" in stopped
        sim.second = False
        done = await configure(rig, 1, function="ohms_2w", nplc=1)
        assert done.stopped is None and done.readings[0].resolution == 1e-5 * 10
