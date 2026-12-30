"""Keithley's 2000, whose driver was written from its manual, over its simulator, behind a
pretend adapter or on a serial line. The guard against a function that can't be read is the
34461A's too, and tested there."""

from types import SimpleNamespace

import pytest
from meter.conformance import NETWORK_CHECKS, meter_rig, meter_unit, run_conformance

from beamfind.config import ConfigError
from beamfind.instruments.base import ToolError, check_driver
from beamfind.instruments.keithley2000 import K2000MeasureArgs, Keithley2000
from beamfind.sim.keithley2000 import IDENTITY, Sim2000, SimLine2000
from beamfind.transports.base import AmbiguousIO

pytestmark = pytest.mark.anyio

FAMILY = Keithley2000
PANEL = SimpleNamespace(
    in_remote=lambda sim: sim.remote is sim.by_bus,  # never over RS-232
    take_back=lambda sim: sim.local(),
    change=lambda sim: sim.panel(function="RES"),
    setting="VOLTage:AC:DETector:BANDwidth 3",
    other_setting="CONTinuity:THReshold 20",
    query="SYSTem:VERSion?",
)


def on_a_line(*, clock, serial, line_settings):
    """It doesn't hear the first line, and has the longest of the ends for a reply."""
    sim = SimLine2000(clock, line_settings)
    sim.deaf, sim.ends = 1, "\n\r"
    return sim


on_a_line.entry = {"baud": 1200, "unconfirmed": True}
LINKS = pytest.mark.parametrize("make_sim", [Sim2000, on_a_line])


def rig_for(tmp_path, make_sim=Sim2000, **how):
    return meter_rig(FAMILY, make_sim, tmp_path, **how)


def configure(rig, count=0, **args):
    return rig.driver.measure(rig.call, K2000MeasureArgs(count=count, **args))


def notes(result) -> str:
    return " ".join(getattr(result, "notes", getattr(result, "__notes__", ())))


def setters(lines: list[str]) -> list[str]:
    return [line for line in lines if not line.endswith("?")]


@LINKS
@pytest.mark.parametrize("check", NETWORK_CHECKS)
async def test_conformance(check, make_sim, tmp_path):
    check_driver(FAMILY)
    await run_conformance(FAMILY, make_sim, tmp_path=tmp_path, panel=PANEL, only=check)


def test_which_names_and_lines_it_takes():
    """In another language it answers everything with a reading."""
    ours = FAMILY(meter_unit(FAMILY))
    asks = (FAMILY.found_identity, ours.check_identity)
    printed = "KEITHLEY INSTRUMENTS INC., MODEL 2000, 1234567, B15/A02"  # p. 4-43
    for reply in (IDENTITY, printed):
        for ask in asks:
            identity = ask(reply)
            assert identity.serial == "1234567" and identity.unconfirmed
            assert identity.row.idn_model == "2000"
            assert identity.firmware.startswith("B15")
    for reply in ("NDCV+1.234567E+0", "+1.00012451E+01", "+1.23E+00VDC,0INTCHAN"):
        for ask in asks:
            with pytest.raises(ToolError, match="was a reading") as refused:
                ask(reply)
            assert "choose LANG: SCPI" in refused.value.next_step
    others = [IDENTITY.replace("2000", n) for n in ("2001", "2010", "2015", "2700")]
    for reply in (*others, "ACME,MODEL 2000,1234567,B15", "HEWLETT-PACKARD,34401A,0,1"):
        for ask in asks:
            with pytest.raises(ToolError):
                ask(reply)
    form = "always 8 data bits, no parity and 1 stop bit"
    for name, wrong, says in (
        ("stop_bits", 2, form),
        ("parity", "even", form),
        ("data_bits", 7, form),
        ("baud", 38400, form),
        ("baud", 600, "600 baud is too slow"),
    ):
        with pytest.raises(ConfigError, match=says):
            FAMILY(meter_unit(FAMILY, **on_a_line.entry | {name: wrong}))


@pytest.mark.parametrize(
    "function,name,limit,nplc,unit",
    [
        ("dc_volts", "VOLT:DC", 1000, 10, "V"),
        ("ac_volts", "VOLT:AC", 750, None, "V"),
        ("dc_current", "CURR:DC", 1, 10, "A"),
        ("ac_current", "CURR:AC", 1, None, "A"),
        ("ohms_2w", "RES", 1e4, 0.01, "ohm"),
        ("ohms_4w", "FRES", 1e8, 0.1, "ohm"),
        ("frequency", "FREQ", None, None, "Hz"),
        ("continuity", "CONT", None, None, "ohm"),
        ("diode", "DIOD", None, None, "V"),
    ],
)
async def test_each_function_is_the_one_asked_for(
    tmp_path, function, name, limit, nplc, unit
):
    """With a range and a speed of its own, and nothing else set."""
    async with rig_for(tmp_path) as rig:
        sim = rig.sim
        sim.signal[name], before, sim.rear = (
            0.5,
            dict(sim.values),
            unit in ("V", "Hz"),
        )
        asked = {"range": limit, "nplc": nplc}
        asked = {k: v for k, v in asked.items() if v is not None}
        done = await configure(rig, function=function, **asked)
        assert done.stopped is None and sim.function == name
        assert done.after.terminals == ("rear" if sim.rear else "front")
        changed = {k: v for k, v in sim.values.items() if v != before[k]}
        wanted = {f"{name}:RANG:AUTO": False} if limit else {}
        wanted |= {f"{name}:RANG": limit} if limit and before[f"{name}:RANG"] else {}
        wanted |= {f"{name}:NPLC": nplc} if nplc else {}
        assert changed == {k: v for k, v in wanted.items() if v != before[k]}
        [reading] = (await rig.read()).readings
        assert (reading.unit, reading.value) == (unit, 0.5)
        assert reading.range == limit
        if nplc:
            part = {0.01: 1e-4, 0.1: 1e-5, 10: 1e-6}[nplc]
            settled = await rig.read(mode="settled")
            assert settled.tolerance == pytest.approx(3 * part * limit)
        if function == "frequency":
            await rig.set("FREQ:APER 0.5")
            assert sim.values["FREQ:APER"] == 0.5
        if function == "ac_current":
            with pytest.raises(ToolError, match="can be auto, 1 or 3. No setting"):
                await configure(rig, range=0.1)
        if limit:
            auto = await configure(rig, range="auto")
            assert auto.stopped is None and sim.values[f"{name}:RANG:AUTO"]
            sim.garbled = {f"{name}:RANG": "+1.00000000E+02"}
            wrong = await configure(rig, range=limit, trigger="immediate")
            assert "reads +1.00000000E+02, not" in wrong.stopped and wrong.sent == []


@LINKS
@pytest.mark.parametrize(
    "function,values",
    [
        ("VOLT:DC", {}),  # as from the factory, with a moving filter of 10
        ("VOLT:DC", {"AVER:STAT": False}),
        ("VOLT:DC", {"AVER:COUN": 100, "NPLC": 0.1}),
        ("VOLT:DC", {"AVER:TCON": "REP", "AVER:COUN": 7}),
        ("VOLT:DC", {"AVER:TCON": "?"}),  # not read, and it's the moving one
        ("VOLT:AC", {"DET:BAND": 3.0}),
        ("CURR:DC", {}),
        ("CURR:AC", {"DET:BAND": 3.0}),
        ("RES", {"RANG": 1e8, "RANG:AUTO": False}),
        ("FRES", {"AVER:TCON": "REP", "AVER:COUN": 100}),
        ("TEMP", {"NPLC": 10.0}),
        ("FREQ", {}),
        ("PER", {"APER": 0.01}),
        ("DIOD", {}),
    ],
)
async def test_a_reading_holds_nothing_from_before_the_call(
    tmp_path, make_sim, function, values
):
    """Not a waiting one, nor one that was under way, nor what the filter still has."""
    async with rig_for(tmp_path, make_sim) as rig:
        sim = rig.sim
        sim.signal[function] = 0.5
        values = {f"{function}:{key}".replace(":", "_"): v for key, v in values.items()}
        sim.panel(function=function, **values)
        for i, away in enumerate((400.0, 0.0, 0.013, 3.3)):
            rig.clock.sleep(away)
            sim.signal[function] = value = 0.625 + i / 8
            start = len(rig.lines)
            result = await rig.read()
            assert result.readings[0].value == value, (i, result)
            assert setters(rig.since(start)) == []
            assert ("LOCAL key" in notes(result)) is sim.remote is sim.by_bus
        assert not {"READ?", "FETCh?", "DATA?"} & {*rig.lines}
        burst = await rig.read(mode="burst", count=3)
        assert [r.value for r in burst.readings] == [value] * 3 and not burst.partial
        assert not sim.errors and "-410" not in notes(burst)


@pytest.mark.parametrize(
    "values,says,step",
    [
        ({"INIT_CONT": False}, "continuous triggering is off", "immediate"),
        ({"TRIG_SOUR": "EXT"}, "trigger source is EXT", "immediate"),
        ({"HOLD_STAT": True}, "hold is on", "immediate"),
        (
            {"TRIG_DEL_AUTO": False, "TRIG_DEL": 9.0},
            "delay in seconds is 9",
            "immediate",
        ),
        ({"VOLT_DC_AVER_COUN": 100, "VOLT_DC_NPLC": 10.0}, "too long", "AVERage"),
        (
            {"function": "CURR:AC", "CURR_AC_DET_BAND": 3.0, "CURR_AC_AVER_COUN": 30},
            "too long",
            "AVERage",
        ),
        ({"VOLT_DC_AVER_STAT": "?"}, r"the filter \(unknown", "AVERage"),
        ({"function": "CURR:DC", "rear": True}, "INPUTS is rear", "Front/Rear"),
        ({"function": "CURR:DC", "rear": "?"}, "INPUTS is unknown", "Front/Rear"),
    ],
)
async def test_where_no_new_reading_can_come_none_is_asked_for(
    tmp_path, values, says, step
):
    """And after a lost reply, or from a meter without the command, no number comes."""
    async with rig_for(tmp_path) as rig:
        sim = rig.sim
        sim.signal["VOLT:DC"] = 5.0
        rig.clock.sleep(5)
        sim.rear = values.get("rear", False) is True
        sim.garbled = {"SYST:FRSW": "?"} if values.get("rear") == "?" else {}
        sim.panel(**{k: v for k, v in values.items() if k != "rear"})
        assert LOCAL in rig.worker.state.connection_notes
        with pytest.raises(ToolError, match=says) as refused:
            await rig.read()
        assert notes(refused.value).count("LOCAL key") == 1
        assert step in refused.value.next_step and "DATA:FRESh?" not in rig.lines
        assert setters(rig.lines) == []
        if step == "immediate":
            done = await configure(rig, trigger="immediate")
            assert done.stopped is None and "continuous ON" in done.sent
            assert (await rig.read()).readings[0].value == 5
            return
        sim.panel(function="VOLT:DC", **{k: v for k, v in GOOD.items() if k in values})
        for header in ("DATA:FRES", "FUNC"):
            sim.late[header] = 40.0
            with pytest.raises(AmbiguousIO, match="LOCAL key"):
                await rig.read()
            sim.signal["VOLT:DC"] += 1
            read = (await rig.read()).readings[0]
            assert read.value == sim.signal["VOLT:DC"]
        sim.fresh_known = False
        with pytest.raises(AmbiguousIO, match="doesn't know the command"):
            await rig.read()
        assert "-113" in notes(await rig.status())


LOCAL = FAMILY.not_given_back
GOOD = {"VOLT_DC_AVER_COUN": 10, "VOLT_DC_AVER_STAT": True}
DB, AC = "UNIT_VOLT_DC", "UNIT_VOLT_AC"


@pytest.mark.parametrize(
    "function,values,signal,validity,value,unit,said",
    [
        ("RES", {}, 1.1e7, "ok", 1.1e7, "ohm", "averages the last 10 "),
        ("RES", {"AVER_COUN": 100}, 5e6, "ok", 5e6, "ohm", "the last 100 "),  # 30 s
        ("RES", {"AVER_TCON": "REP"}, 50, "ok", 50, "ohm", "averages 10 new "),
        ("CONT", {}, 3, "ok", 3, "ohm", ""),
        (
            "RES",
            {"AVER_TCON": "?"},
            50,
            "ok",
            50,
            "ohm",
            "what the meter's filter does",
        ),
        ("CONT", {}, 9e9, "overload", None, "ohm", "an open circuit"),
        ("DIOD", {}, 3.1, "overload", None, "V", "some blue LEDs"),
        # Its range moves at once, or was up for this reading alone.
        ("VOLT:DC", {"then": {12: 0.05}}, 5, "ok", 5, "V", ""),
        ("VOLT:DC", {"then": {10: 5, 11: 0.05}}, 0.05, "ok", 0.545, "V", ""),
        ("VOLT:DC", {}, 1100, "overload", None, "V", "beyond the range"),
        ("RES", {"REF_STAT": True, "REF": -200}, 9, "ok", 209, "ohm", "takes -200 off"),
        ("VOLT:DC", {DB: "DB", f"{DB}_DB_REF": 0.1}, 1, "ok", 20, "dB", "0.1 volts"),
        ("VOLT:AC", {AC: "DBM"}, 0.273861, "ok", 0, "dBm", "75.0 ohms, not in volts"),
        ("VOLT:DC", {DB: "?"}, 1, "ok", 1, None, "couldn't read"),
        ("VOLT:DC", {"CALC_STAT": True}, 1, "ok", 1, "V", "shows another number"),
        ("FRES", {"FORM_ELEM": "READ,CHAN,UNIT"}, 7, "ok", 7, "ohm", ""),
        ("PER", {"FORM_ELEM": "READ,UNIT"}, 0.5, "ok", 0.5, "s", ""),
        ("TEMP", {"UNIT_TEMP": "K"}, 300, "ok", 300, "K", "probe set in the meter"),
    ],
)
async def test_what_a_number_means(
    tmp_path, function, values, signal, validity, value, unit, said
):
    async with rig_for(tmp_path) as rig:
        sim, own = rig.sim, ("REF", "AVER")
        sim.signal[function] = signal
        prefix, then = function.replace(":", "_"), values.get("then")
        if then:  # the 12th is the one that's given
            rig.after_reply(
                "fresh",
                lambda n: n in then and sim.signal.__setitem__(function, then[n]),
            )
        values = {
            f"{prefix}_{k}" if k[:4].strip("_") in own else k: v
            for k, v in values.items()
            if k != "then"
        }
        sim.panel(function=function, **values)
        result = await rig.read()
        [reading] = result.readings
        assert (reading.validity, reading.unit) == (validity, unit), result
        assert reading.value == pytest.approx(value, abs=1e-4)
        if then:
            assert reading.range is reading.range_code is reading.resolution is None
        assert function != "RES" or reading.range  # up to 120% of it
        assert said in notes(result) and "LOCAL key" in notes(result)
        plain = not any(k.endswith(("STAT", "DC", "AC")) for k in values)
        assert (reading.modifiers == 0) is (plain or "CALC_STAT" in values)
        # A reading in another function's unit isn't one of this one.
        sim.values["FORM:ELEM"] = "READ"
        sim.garbled = {"DATA:FRES": "+1.00000000E+00AAC"}
        wrong = await rig.read()
        assert wrong.readings == [] and "in AAC" in wrong.reason


# What a noisy cable, or a card that answers in another way, may give for channel 2.
DAMAGED = ("#", "", "(@,11)", "@11)", "(@11", "(@2:11)")


@pytest.mark.parametrize("state", ["INT", "EXT", "?", "closed", "pair", *DAMAGED])
async def test_no_relay_moves(tmp_path, state):
    """In a scan there's only the status, and with a channel closed the function stays."""
    scans = state in ("INT", "EXT", "?")
    async with rig_for(tmp_path) as rig:
        sim = rig.sim
        sim.card = state != "EXT"  # another box can scan without one
        sim.scan = state if scans else "NONE"
        sim.values["TRIG:SOUR"] = "TIM" if scans else "IMM"
        sim.closed = {11} if scans else {2, 7} if state == "pair" else {2, 11}
        if state in DAMAGED:
            sim.garbled = {"ROUT:MULT:CLOS:STAT": state}
        start = len(rig.lines)
        calls = (
            lambda: configure(rig, function="ohms_4w"),
            lambda: configure(rig, range=10),
            lambda: configure(rig, trigger="immediate"),
            lambda: rig.set("VOLT:DC:AVER:STAT OFF"),
            rig.read,
        )
        for i, call in enumerate(calls):
            if scans or i == 0:
                says = "gives only its status" if scans else "a channel closed"
                with pytest.raises(ToolError, match=says):
                    await call()
                assert setters(rig.since(start)) == []
            else:
                await call()
        assert "DATA:FRESh?" not in rig.lines or not scans
        status = await rig.status()
        assert ("Beamfind takes no reading" in notes(status)) is scans
        assert ("has channels closed" in notes(status)) is not scans
        assert not sim.moved and sim.function == "VOLT:DC"
        # The user ends it, and another function is fine again.
        sim.scan, sim.closed, sim.garbled = "NONE", {11}, {}
        sim.panel(TRIG_SOUR="IMM")
        done = await configure(rig, function="ohms_4w")
        assert done.stopped is None and sim.function == "FRES"
