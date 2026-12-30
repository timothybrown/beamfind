"""Keysight's 34461A and its sisters, whose driver was written from their manual, over its
simulator."""

from functools import partial
from types import SimpleNamespace

import pytest
from meter.conformance import (
    USBTMC_CHECKS,
    meter_rig,
    meter_unit,
    run_conformance,
)

from beamfind.catalog.model import load_catalog
from beamfind.command_tools import _prepared
from beamfind.effects import Effect
from beamfind.instruments._scpi_meter import SELECTS
from beamfind.instruments.base import ToolError
from beamfind.instruments.keysight34461a import (
    NOT_GIVEN_BACK,
    Keysight34461A,
    MeasureArgs,
)
from beamfind.meter.driver import AT_THE_REAR, MAY_HAVE_OPENED, WHICH_TERMINALS
from beamfind.sim.keysight34461a import Sim34461A
from beamfind.transports.base import AmbiguousIO
from beamfind.workers import Health
from tests.test_bench_identify import Bus, identify
from tests.test_benchfile_units import example_path
from tests.test_server import settle
from tests.test_setup_tools import edit, edited, served

pytestmark = pytest.mark.anyio

FAMILY = Keysight34461A
LOCAL = "SYSTem:LOCal"
REFUSED = "couldn't read which function"
PANEL = SimpleNamespace(
    in_remote=lambda sim: sim.remote,
    take_back=lambda sim: sim.local(),
    change=lambda sim: sim.panel(function="RES"),
    setting="VOLTage:AC:BANDwidth 3",
    other_setting="VOLTage:IMPedance:AUTO ON",
    query="SYSTem:LFRequency?",
)


def sim_of(model):
    """What makes this model, whose entry has the lead in the 3 A jack."""
    make = partial(Sim34461A, model=model)
    make.entry = {"current_jack": "3A"}
    return make


def rig_for(tmp_path, model=None, **options):
    make = Sim34461A if model is None else sim_of(model)
    return meter_rig(FAMILY, make, tmp_path, **options)


def configure(rig, count=0, **args):
    return rig.driver.measure(rig.call, MeasureArgs(count=count, **args))


def notes(result) -> str:
    return " ".join(getattr(result, "notes", getattr(result, "__notes__", ())))


async def refusal(call) -> ToolError | None:
    try:
        await call()
    except ToolError as refused:
        return refused
    return None


def acted(lines: list[str]) -> list[str]:
    """What did more than ask: each setting and each measurement."""
    return [line for line in lines if not line.endswith("?") or line == "READ?"]


@pytest.mark.parametrize("model", ["34460A", "34461A", "34465A"])
@pytest.mark.parametrize("check", USBTMC_CHECKS)
async def test_conformance(check, model, tmp_path):
    sim = sim_of(model)
    await run_conformance(FAMILY, sim, tmp_path=tmp_path, panel=PANEL, only=check)


@pytest.mark.parametrize(
    "model,has,lacks",
    [
        ("34460A", "CURR 3", "CURR 10|CURR 1e-5|CURR:AC 10|RES 1e9|NPLC 0.06"),
        ("34461A", "CURR 10|RES 1e8", "CURR 1e-5|FRES 1e9|NPLC 0.06"),
        ("34465A", "CURR 1e-6|CURR 1e-5|RES 1e9|NPLC 0.06", "CURR:AC 1e-5"),
        ("34470A", "CURR 1e-6|CURR 10|FRES 1e9|NPLC 0.06", "NPLC 0.001"),
    ],
)
async def test_each_model_has_its_own_ranges_speeds_and_jacks(
    tmp_path, model, has, lacks
):
    words = {name: word for word, name in SELECTS.items()}

    def asked(text):
        name, value = text.split()
        if name == "NPLC":
            return {"function": "dc_volts", "nplc": float(value)}
        return {"function": words[name], "range": float(value)}

    async with rig_for(tmp_path, model) as rig:
        await rig.status()  # by then the new connection's own hand-back is over
        for each in lacks.split("|"):
            start = len(rig.lines)
            with pytest.raises(ToolError, match=r"can be .*No setting was sent"):
                await configure(rig, **asked(each))
            assert acted(rig.lines[start:]) == [LOCAL]
        for each in has.split("|"):
            assert (await configure(rig, **asked(each))).stopped is None, each
        status = (await rig.status()).summary()
        small = model == "34460A"  # with one jack, and nothing at the rear
        assert ("Front/Rear" in status) is not small
        assert any("TERM" in line for line in rig.lines) is not small
    ours = FAMILY(meter_unit(FAMILY, current_jack="10A"))
    if small:
        with pytest.raises(ToolError, match="has no 10 A jack"):
            ours.check_identity(rig.sim.identity)
    else:
        assert ours.check_identity(rig.sim.identity).unconfirmed


@pytest.mark.parametrize(
    "model,nplc,step",
    [
        ("34460A", 10, 1e-4),
        ("34461A", 10, 1e-5),
        ("34465A", 0.06, 1.5e-5),
        ("34470A", 0.06, 5e-6),
    ],
)
async def test_what_a_last_digit_is_worth_goes_by_the_model(
    tmp_path, model, nplc, step
):
    """Exactly, since three steps are compared with it."""
    async with rig_for(tmp_path, model) as rig:
        rig.sim.running = False
        await configure(rig, function="dc_volts", range=10, nplc=nplc)
        assert (await rig.read()).readings[0].resolution == step


@pytest.mark.parametrize("answer", ['"CAP"', "VOLT"], ids=["another name", "no quotes"])
async def test_with_its_function_unread_nothing_is_set_and_nothing_measured(
    tmp_path, answer
):
    async with rig_for(tmp_path) as rig:
        await rig.status()  # by then the new connection's own hand-back is over
        start = len(rig.lines)
        rig.sim.local()
        rig.sim.garbled = {"FUNC": answer}
        calls = [
            lambda: configure(rig, function="dc_volts"),
            lambda: configure(rig, range=10),
            lambda: configure(rig, range="auto", nplc=1),
            lambda: configure(rig, trigger="immediate"),
            lambda: rig.set("VOLT:AC:BAND 3"),
            lambda: rig.set("VOLT:DC:NULL OFF"),
            lambda: rig.read(mode="fresh"),
            lambda: rig.read(mode="settled"),
            lambda: rig.read(mode="burst", count=2),
        ]
        for hold in ("free", "held"):
            rig.hold = hold
            for call in calls:
                refused = await refusal(call)
                assert refused is not None and REFUSED in refused.what
                assert "no change of function and no new" in refused.what
                assert NOT_GIVEN_BACK in notes(refused)
                assert ("bench_release" in refused.next_step) is (hold == "held")
        rig.hold = "free"
        status = await rig.status()
        [latest] = (await rig.read(mode="latest")).readings
        assert NOT_GIVEN_BACK in notes(status)
        assert latest.may_be_arbitrarily_old and latest.value is not None
        assert acted(rig.lines[start:]) == []


async def test_another_function_chosen_in_the_middle_ends_the_call(tmp_path):
    async with rig_for(tmp_path) as rig:

        def to_current(when):
            def act(n):
                if n == when:
                    rig.sim.function = "CURR"

            return act

        # Between two samples: the second one's settings have just been read.
        rig.after_reply("voltage.dc.null", to_current(3))
        burst = await rig.read(mode="burst", count=5)
        assert burst.partial and burst.samples == 2
        assert "function changed" in burst.reason and rig.lines.count("READ?") == 2
        # Here once the first setting has gone and has been read back.
        rig.sim.panel(function="VOLT")
        rig.after_reply("voltage.dc.range", to_current(2))
        with pytest.raises(ToolError, match="Somebody chose DC current") as refused:
            await configure(rig, range=10, nplc=1)
        assert "voltage" in notes(refused.value).lower()
        assert "VOLTage:DC:RANGe 10" in rig.lines and "VOLTage:NPLC 1" not in rig.lines
        # And here before any: leaving current would open its circuit without a word.
        rig.sim.panel(function="VOLT")
        rig.after_reply("voltage.dc.null", lambda n: rig.sim.panel(function="CURR"))
        with pytest.raises(ToolError, match="Somebody chose DC current"):
            await configure(rig, function="ohms_2w")
        assert rig.sim.function == "CURR"


@pytest.mark.parametrize(
    "change,said",
    [
        ({"function": "CURR"}, "function dc_volts -> dc_current"),
        ({"VOLT_NULL": True, "VOLT_NULL_VAL": 5.0}, "null False -> True"),
        ({"TRIG_DEL": 0.5}, "delay_s 0.2 -> 0.5"),
        ({"garbled": {"FUNC": "?"}}, "function dc_volts -> unknown"),
    ],
    ids=["current", "null", "delay", "unreadable"],
)
async def test_a_change_after_the_last_question_gives_no_number(tmp_path, change, said):
    """Nothing can stop it, but 0 V from a nulled or a current reading would mislead."""
    async with rig_for(tmp_path) as rig:
        if "TRIG_DEL" in change:  # one set by hand, not the meter's own
            rig.sim.values |= {"TRIG:DEL": 0.2, "TRIG:DEL:AUTO": False}
        await rig.status()
        rig.sim.running, rig.sim.signal["VOLT"] = False, 5.0
        count = len(rig.lines)
        change = dict(change)
        garbled = change.pop("garbled", {})

        def act(n):
            if n == 2:
                rig.sim.garbled = garbled
                rig.sim.panel(**change)

        rig.after_reply("function", act)
        result = await rig.read(mode="burst", count=3)
        assert result.partial and result.readings == [] and said in result.reason
        assert acted(rig.lines[count:])[0] == "READ?"
        assert rig.lines[count:].count("READ?") == 1
        if not garbled:  # the next call finds it too
            assert said in notes(await rig.status())
        # The same around the last setting, where only the function can show it.
        if change == {"function": "CURR"}:
            rig.sim.panel(function="VOLT")
            rig.after_reply("function", lambda n: n == 6 and rig.sim.panel(**change))
            done = await configure(rig, trigger="immediate")
            assert "function is now DC current, so somebody" in done.stopped
            # And a range that read back as asked, and then changed.
            rig.sim.panel(function="VOLT")
            again = lambda n: n == 2 and rig.sim.panel(VOLT_RANG=1.0)
            rig.after_reply("voltage.dc.range", again)
            done = await configure(rig, count=1, range=10)
            assert "range reads +1.0" in done.stopped and not done.readings
            # Or stayed the same number, but automatic.
            again = lambda n: n == 2 and rig.sim.panel(VOLT_RANG_AUTO=True)
            rig.after_reply("voltage.dc.range.auto", again)
            done = await configure(rig, count=1, range=10)
            assert "range.auto reads 1" in done.stopped and not done.readings
            # The text says why there's no reading, and a failure at the end what went.
            rig.after_reply("read", lambda n: n == 1 and rig.sim.panel(**change))
            assert said in (await configure(rig, count=1)).summary()
            rig.sim.panel(function="VOLT")
            rig.after_reply("read", lambda n: setattr(rig.sim, "lost", "SYST:ERR"))
            with pytest.raises(AmbiguousIO) as failed:
                await configure(rig, count=1, nplc=1)
            assert "VOLTage:NPLC 1" in notes(failed.value)
        elif garbled:  # and a number whose null can't be read says so
            rig.sim.garbled = {}
            later = {"VOLT:NULL": "?"}
            rig.after_reply("read", lambda n: setattr(rig.sim, "garbled", later))
            result = await rig.read()
            assert "couldn't read whether null" in notes(result)


@pytest.mark.parametrize(
    "function,name,limit,unit",
    [
        ("dc_volts", "VOLT", 10, "V"),
        ("ac_volts", "VOLT:AC", 100, "V"),
        ("dc_current", "CURR", 3, "A"),
        ("ac_current", "CURR:AC", 1, "A"),
        ("ohms_2w", "RES", 1e4, "ohm"),
        ("ohms_4w", "FRES", 1e5, "ohm"),
        ("frequency", "FREQ", None, "Hz"),
        ("continuity", "CONT", None, "ohm"),
        ("diode", "DIOD", None, "V"),
    ],
)
async def test_each_function_is_the_one_asked_for(
    tmp_path, function, name, limit, unit
):
    """DC volts in place of AC would show 0 V on live mains."""
    async with rig_for(tmp_path) as rig:
        rig.sim.running = False
        rig.sim.signal[name] = 0.5
        asked = {} if limit is None else {"range": limit}
        done = await configure(rig, function=function, **asked)
        assert done.stopped is None and rig.sim.function == name
        if limit is not None:
            header = {"FRES": "RES"}.get(name, name)
            assert rig.sim.values[f"{header}:RANG"] == limit
            null = {"FRES": "RES"}.get(name, name)  # shared, pp. 344 to 350
            rig.sim.values |= {f"{null}:NULL": True, f"{null}:NULL:VAL": 0.25}
            rig.driver.forget()  # or it says that somebody changed the null
        result = await rig.read()
        [reading] = result.readings
        assert (reading.unit, reading.value) == (unit, 0.5 if limit is None else 0.25)
        assert ("takes 0.25 off" in notes(result)) is (limit is not None)
        # Another range, and then another function: each can open an amps jack's circuit.
        for more in ({"range": "auto"}, {"function": "diode"})[limit is None :]:
            said = MAY_HAVE_OPENED in notes(await configure(rig, **more))
            assert said is name.startswith("CURR")
            if "range" in more:  # and not where nothing changes
                again = await configure(rig, **more)
                assert MAY_HAVE_OPENED not in notes(again)


@pytest.mark.parametrize(
    "lead,asked,rear,amps,said",
    [
        ("10A", {}, False, 10, ""),
        ("10A", {"range": "auto"}, False, 10, ""),
        (
            "10A",
            {"range": 1},
            False,
            1,
            "on its 3A jack, and by the bench file the lead",
        ),
        ("3A", {"range": 10}, False, 10, "on its 10A jack"),
        ("3A", {"range": "auto"}, False, None, ""),
        ("none", {"range": 3}, False, 3, "in no amps jack"),
        ("10A", {"range": "auto"}, True, None, "on its 3A jack"),
        ("3A", {"range": 10}, True, None, "at the front only"),
    ],
)
async def test_a_range_in_current_chooses_its_jack_and_another_ones_lead_is_named(
    tmp_path, lead, asked, rear, amps, said
):
    async with rig_for(tmp_path, unit=meter_unit(FAMILY, current_jack=lead)) as rig:
        sim = rig.sim
        await rig.status()
        sim.rear, sim.lead = rear, 10 if lead == "10A" else 3
        sim.signal["CURR"], sim.values["CURR:TERM"] = 0.5, 10 if lead == "3A" else 3
        if asked.get("range") == 10 and rear:
            with pytest.raises(ToolError, match=said):
                await configure(rig, function="dc_current", **asked)
            assert sim.function == "VOLT"
            sim.panel(function="CURR")
            with pytest.raises(ToolError, match=said):
                await rig.read()
            latest = await rig.read(mode="latest")
            assert "READ?" not in rig.lines and said in notes(latest)
            return
        done = await configure(rig, function="dc_current", **asked)
        assert done.stopped is None and MAY_HAVE_OPENED in notes(done)
        result = await rig.read()
        [reading] = result.readings
        assert reading.value == (0 if "on its" in said else 0.5)
        assert reading.range == (amps or sim.values["CURR:RANG"])
        sim.garbled = {"CURR:TERM": "?"}
        with pytest.raises(ToolError, match="couldn't read which amps jack"):
            await rig.read()
        assert said in notes(result) and ("by the bench file" in notes(result)) is bool(
            said
        )


# Each setting that can be sent: by the driver alone, or by command_set too.
OURS = """FUNCtion SYSTem:LOCal VOLTage:DC:RANGe VOLTage:DC:RANGe:AUTO VOLTage:NPLC
VOLTage:AC:RANGe VOLTage:AC:RANGe:AUTO RESistance:RANGe RESistance:RANGe:AUTO
RESistance:NPLC FRESistance:RANGe FRESistance:RANGe:AUTO FRESistance:NPLC
FREQuency:VOLTage:RANGe:AUTO 
PERiod:VOLTage:RANGe:AUTO CURRent:DC:RANGe CURRent:DC:RANGe:AUTO CURRent:DC:TERMinals
CURRent:NPLC CURRent:AC:RANGe CURRent:AC:RANGe:AUTO CURRent:AC:TERMinals TRIGger:SOURce
TRIGger:COUNt TRIGger:DELay:AUTO SAMPle:COUNt"""
DIRECT = """VOLTage:AC:BANDwidth VOLTage:IMPedance:AUTO FREQuency:APERture
FREQuency:RANGe:LOWer CALCulate:SCALe VOLTage:DC:NULL VOLTage:AC:NULL RESistance:NULL
FRESistance:NULL FREQuency:NULL PERiod:NULL TEMPerature:NULL CAPacitance:NULL CURRent:AC:BANDwidth
CURRent:DC:NULL CURRent:AC:NULL
FREQuency:VOLTage:RANGe PERiod:VOLTage:RANGe"""
ASKS = """*IDN? FUNCtion? ROUTe VOLTage RESistance FRESistance FREQuency PERiod TEMPerature
CAPacitance CURRent UNIT CALCulate TRIGger SAMPle DATA OUTPut SYSTem"""
NEVER = """MEAS:CURR:DC?|MEAS:VOLT:DC?|CONF:CURR:DC|CONF:VOLT:DC|FUNC "CURR"|FUNC "VOLT"
*RST|SYST:PRES|*RCL|MMEM:LOAD:STAT|MMEM:LOAD:PREF|MMEM:STAT:REC:AUTO ON|INIT|*TRG|READ?
CURR:DC:TERM 10|CURR:DC:RANG 1|CURR:AC:RANG:AUTO ON|CURR:DC:ZERO:AUTO ONCE|CURR:NPLC 1
FETC?|R?|TEST:ALL?|*TST?|SYST:LOCK:REQ?|SYST:LOC|SYST:SEC:IMM|CAL:ALL?|SYST:IDEN DEF
SYST:COMM:LAN:DHCP ON|SYST:LIC:DEL:ALL|TRIG:SOUR EXT|VOLT:DC:RANG 10|VOLT:DC:NULL ON"""


async def test_what_can_be_sent(tmp_path):
    sent: dict[tuple[str, bool], set[str]] = {}
    catalog = load_catalog(FAMILY.catalog_path())
    for entry in catalog.entries:
        for kind in ("set", "query"):
            form = getattr(entry, kind)
            if form and not (entry.refused or form.refused):
                assert form.effect in (Effect.PASSIVE, Effect.CONFIGURE)
                sent.setdefault((kind, bool(form.internal)), set()).add(form.wire)
    assert sent["set", True] == set(OURS.split())
    assert sent["set", False] == set(DIRECT.split())
    assert sent["query", True] == {"READ?", "SYSTem:ERRor?"}
    first = {wire.split(":")[0] for wire in sent["query", False]}
    assert first == set(ASKS.split())
    async with rig_for(tmp_path, "34465A") as rig:
        await rig.set("FREQ:APER 0.001")
    async with rig_for(tmp_path) as rig:
        for gate in (0.05, 0.001):  # the shorter one is for the two bigger models
            with pytest.raises(ToolError, match="gate time"):
                await rig.set(f"FREQ:APER {gate}")
        start = len(rig.lines)
        for name in ("VOLT:RAT", "TEMP", "CAP"):
            with pytest.raises(ToolError, match="never selects"):
                await rig.run(
                    lambda ctx, name=name: ctx.send("function", {"value": name}),
                    writes=True,
                )
        for command in NEVER.replace("\n", "|").split("|"):
            tool = "command_query" if command.endswith("?") else "command_set"
            with pytest.raises(ToolError, match="wasn't sent"):
                _prepared(tool, catalog, "meter", command, rig.driver, "k34461a", True)
        assert set(acted(rig.lines[start:])) <= {LOCAL}


async def test_which_names_it_takes(tmp_path, monkeypatch):
    """The four under their own names, two of them also under Agilent's. The refusals help,
    and an ID that's only probably one of these meters is named without being asked."""
    replies = {
        "2-1": "Keysight Technologies,34461A",
        "2-2": "Agilent Technologies,34461A",
        "2-3": "HEWLETT-PACKARD,34401A",
        "2-4": "Agilent Technologies,34410A",
    }
    bus, sims = Bus(tmp_path, monkeypatch), []
    for minor, (path, name) in enumerate(replies.items()):
        sim = Sim34461A(serial=f"700000{minor}")
        sim.identity = sim.identity.replace("Keysight Technologies,34461A", name)
        sims.append(sim)
        ids = {"vid": "2a8d", "pid": "1301", "serial": f"A{minor}", "product": ""}
        bus.plug(minor, path, sim, **ids)
    for minor, (vid, pid) in enumerate((("2a8d", "0201"), ("0957", "1a07")), 4):
        sims.append(Sim34461A())
        bus.plug(minor, f"3-{minor}", sims[-1], vid=vid, pid=pid, serial=f"B{minor}")
    async with served(example_path(tmp_path)) as (app, client):
        app.scan_root = bus.root
        await settle(app)
        new, old, hp, other = await identify(client, *replies)
        scanned = edited(await client.call_tool("bench_scan"))["devices"]
        wiring = {"volts": "nothing", "current": "nothing", "vm_comp": "nothing"}
        entry = {"unconfirmed": True, "wiring_date": "2026-12-24", "wiring": wiring}
        entry |= new["add"] | {"current_jack": "3A"}
        await client.call_tool("bench_file_read")
        added = edited(await edit(client, "dmm", after=entry))
    assert "current_jack" in str(added["changes"])
    for found in (new, old):
        assert found["add"]["driver"] == "keysight34461a"
        assert {"current_jack", "unconfirmed"} <= set(found["add_also_needs"])
    assert hp["outcome"] == "not_usable" and "34460A or 34461A can" in hp["reason"]
    assert "choose its own number as its SCPI ID" in hp["reason"]
    assert other["add"] is None and "34465A or 34470A can" in other["reason"]
    assert [found["driver"] for found in scanned[-2:]] == [None, None]
    said = {found["usb_path"]: found["note"] for found in scanned}
    assert "probably a Keysight 34470A" in said["3-4"]
    assert "probably an older 34461A" in said["3-5"]
    assert [sim.received for sim in sims] == [["*IDN?"]] * 4 + [[]] * 2


@pytest.mark.parametrize(
    "values,said",
    [
        ({"TRIG:SOUR": "EXT"}, "trigger source is EXT"),
        ({"TRIG:SOUR": "BUS"}, "trigger source is BUS"),
        ({"TRIG:COUN": 9.9e37}, "trigger count is without end"),
        ({"TRIG:COUN": 2.0}, "trigger count is 2"),
        ({"SAMP:COUN": 5}, "sample count is 5"),
        ({"TRIG:DEL": 3600.0, "TRIG:DEL:AUTO": False}, "delay in seconds is 3600"),
        ({"VOLT:NULL": True, "VOLT:NULL:VAL:AUTO": True}, "null may be waiting"),
        ({"CALC:SCAL": True, "CALC:SCAL:FUNC": "DB"}, "dB scaling may be waiting"),
        ({"CALC:SCAL": True, "CALC:SCAL:FUNC": "PCT"}, "scaling (percent) is on"),
        ({"CALC:SCAL": True, "CALC:SCAL:FUNC": "SCALe"}, "scaling (Mx-B) is on"),
    ],
)
async def test_nothing_is_measured_that_could_wait_or_move_the_zero(
    tmp_path, values, said
):
    async with rig_for(tmp_path, "34465A") as rig:
        rig.sim.running = False
        rig.sim.values |= values
        for mode in ("fresh", "settled", "burst"):
            with pytest.raises(ToolError, match="started no measurement") as refused:
                await rig.read(mode=mode)
        assert said in str(refused.value) and "READ?" not in rig.lines
        if "trigger" in str(refused.value.next_step):
            await configure(rig, trigger="immediate")
        else:
            await rig.set("VOLT:DC:NULL OFF" if "null" in said else "CALC:SCAL OFF")
        # A switch may answer in words, too.
        rig.sim.garbled = {
            "VOLT:NULL": "OFF",
            "CALC:SCAL": "OFF",
            "VOLT:RANG:AUTO": "ON",
        }
        assert (await configure(rig, range="auto")).stopped is None
        assert (await rig.read()).readings[0].value == 0
        assert rig.lines.count("READ?") == 1


@pytest.mark.parametrize(
    "function,values,signal,validity,value,unit,said",
    [
        ("VOLT", {}, 5.0, "ok", 5.0, "V", ""),
        ("RES", {}, 5e6, "ok", 5e6, "ohm", ""),  # its range moves, and the delay too
        ("FRES", {}, 5e6, "ok", 5e6, "ohm", ""),
        ("VOLT", {}, 1500.0, "overload", None, "V", "beyond the range"),
        ("DIOD", {}, 6.0, "overload", None, "V", "open"),
        ("CONT", {}, 9.9e37, "overload", None, "ohm", "fixed 1 kohm range"),
        ("FREQ", {}, 0.0, "ok", 0.0, "Hz", "found no signal"),
        ("TEMP", {"UNIT:TEMP": "F"}, 70.0, "ok", 70.0, "°F", "the one connected"),
        ("CAP", {}, 1e-4, "ok", 1e-4, "F", ""),  # chosen at the panel
        (
            "RES",
            {"RES:NULL": True, "RES:NULL:VAL": 0.5},
            100.5,
            "ok",
            100.0,
            "ohm",
            "takes 0.5 off each reading",
        ),
        ("VOLT", {"CALC:SCAL": True}, 0.0, "underload", None, "dBm", "out of bounds"),
        ("VOLT", {"CALC:SCAL": True}, 0.7745967, "ok", 0.0, "dBm", "are in dBm, not"),
    ],
)
async def test_what_a_number_means(
    tmp_path, function, values, signal, validity, value, unit, said
):
    async with rig_for(tmp_path, "34465A") as rig:
        await rig.status()  # which takes the notes of a new connection
        rig.sim.running = False
        rig.sim.values |= values
        rig.sim.signal[function] = signal
        rig.sim.function = function
        rig.driver.forget()  # or it says that somebody chose this
        result = await rig.read()
        [reading] = result.readings
        assert (reading.validity, reading.unit) == (validity, unit)
        assert reading.range is None or unit != "dBm"  # which would be one of volts
        assert reading.value == pytest.approx(value, abs=1e-6)
        assert said in notes(result) and bool(said) is bool(result.notes)
        # The number stays in the status when what made it what it is has been changed.
        rig.sim.values |= {"CALC:SCAL": False, "RES:NULL": False}
        shifted = values.keys() >= {"CALC:SCAL"} or values.keys() >= {"RES:NULL"}
        assert (
            "when the last reading was taken" in notes(await rig.status())
        ) is shifted


@pytest.mark.parametrize(
    "model,mode,answer,said",
    [
        ("34461A", "fresh", "REAR", [AT_THE_REAR]),
        ("34461A", "fresh", "?", [WHICH_TERMINALS]),
        ("34461A", "latest", "REAR", ["is at the rear now, but maybe wasn't"]),
        ("34460A", "fresh", "?", []),  # which has no such switch
    ],
)
async def test_a_reading_that_may_not_be_from_the_front_says_so(
    tmp_path, model, mode, answer, said
):
    async with rig_for(tmp_path, model) as rig:
        rig.sim.garbled = {"ROUT:TERM": answer}
        await rig.status()  # which takes the notes of a new connection
        found = (await rig.read(mode=mode)).notes
        assert len(found) == len(said) and all(map(str.__contains__, found, said))


@pytest.mark.parametrize(
    "function,scaling,reply,validity",
    [
        ("VOLT", None, "+5.0E+00 VDC", "ok"),
        ("VOLT", None, "+9.91000000E+37", "no_data"),
        ("VOLT", "DBM", "+2.2E+00 DBM", "ok"),
        ("CURR", None, "+2.0E-02 ADC", "ok"),
        ("TEMP", None, "+2.1E+01 C", "ok"),
        ("VOLT:RAT", None, "+1.0E+00", "ok"),
        ("VOLT", "DBM", "+2.2E+00 VDC", None),  # is that dBm or volts?
        (
            "VOLT",
            None,
            "+4.7E+01 OHM",
            None,
        ),  # from after somebody changed the function
        ("VOLT", None, "+0.0E+00 NO DATA", None),
        ("VOLT", None, "+5.0E+00 VDC,+6.0E+00 VDC", None),
        ("CURR:AC", None, "+5.0E+00 VDC", None),
        ("VOLT", "?", "+2.2E+00 VDC", None),  # and that may be dBm
        (None, "PCT", "+2.2E+00 VDC", None),  # which isn't volts
    ],
)
async def test_the_last_reading_counts_only_in_a_unit_that_fits(
    tmp_path, function, scaling, reply, validity
):
    async with rig_for(tmp_path) as rig:
        sim = rig.sim
        sim.function = function or "VOLT"
        sim.values["CALC:SCAL"] = scaling is not None
        sim.garbled = {"DATA:LAST": reply}
        sim.garbled |= {"CALC:SCAL": "?"} if scaling == "?" else {}
        if function is None:
            sim.garbled |= {"FUNC": "?", "CALC:SCAL:FUNC": scaling}
        rig.driver.forget()
        if validity is not None:
            [reading] = (await rig.read(mode="latest")).readings
            assert reading.validity == validity
            units = {"VDC": "V", "ADC": "A", "DBM": "dBm", "C": "°C"}
            given = reply.partition(" ")[2]
            assert not given or reading.unit == units[given]
            return
        with pytest.raises(ToolError, match="That isn't") as refused:
            await rig.read(mode="latest")
        again = 'mode "fresh"' if function else "look at the meter's display"
        assert again in refused.value.next_step
        assert rig.health is Health.OK
        assert "READ?" not in rig.lines


async def test_the_panel_is_given_back_unless_held_or_the_function_is_unread(
    tmp_path,
):
    async with rig_for(tmp_path) as rig:
        first = await rig.status()
        assert "may have put its panel in remote" in notes(first)
        assert "VM Comp connector (nothing) gives a 3.3 V pulse" in notes(first)
        assert first.remote == "unknown" and "3 A jack" not in notes(first)
        for call in (rig.status, rig.read, lambda: rig.query(PANEL.query)):
            await call()
            assert rig.lines[-1] == LOCAL and not rig.sim.remote
        rig.hold, given = "held", rig.lines.count(LOCAL)
        await configure(rig, function="ac_volts")
        await rig.read()
        assert rig.lines.count(LOCAL) == given and rig.worker.state.remote == "held"
        rig.hold = "free"
        rig.worker.request_hand_back()
        await rig.settle()
        assert rig.lines[-2:] == ["FUNCtion?", LOCAL]
        # With its function unread it stays, and Beamfind doesn't ask again by itself, which would
        # take the panel from whoever pressed Local.
        rig.sim.garbled = {"FUNC": "?"}
        await rig.status()
        count = len(rig.lines)
        rig.sim.local()
        for _ in range(3):
            rig.worker.request_hand_back()
            await rig.settle()
        assert rig.lines[count - 1] == "FUNCtion?" and len(rig.lines) == count
    lead = meter_unit(FAMILY, current_jack="3A")
    async with rig_for(tmp_path, unit=lead) as rig:
        assert "a lead in the 3 A jack" in notes(await rig.status())


@pytest.mark.parametrize(
    "args,meter,sent,said",
    [
        ({"function": "ac_volts", "range": 10, "count": 3}, {}, 2, None),
        ({"function": "ac_volts", "count": 0}, {}, 1, None),
        ({}, {}, 0, None),
        ({"nplc": 1, "trigger": "immediate"}, {"TRIG:SOUR": "EXT"}, 5, None),
        # No setting goes out if no reading can come, and no reading if one didn't take.
        ({"nplc": 1}, {"TRIG:SOUR": "EXT"}, None, "trigger source is EXT"),
        (
            {"function": "ac_volts", "range": 10},
            {"?": "VOLT:AC:RANG"},
            1,
            "reads ?, not",
        ),
        ({"range": 10}, {"?": "VOLT:RANG:AUTO"}, 0, "range.auto reads ?, not OFF"),
        (
            {"function": "dc_current", "range": 1e-6},
            {"?": "CURR:RANG:AUTO"},
            2,
            "range.auto reads ?, not OFF",
        ),
        # What waits in the new function shows only there, so the refusal has what went.
        (
            {"function": "ac_volts"},
            {"VOLT:AC:NULL": True, "VOLT:AC:NULL:VAL:AUTO": True},
            None,
            "null may be waiting",
        ),
    ],
)
async def test_measure_sets_the_meter_and_then_reads_it_in_one_call(
    tmp_path, args, meter, sent, said
):
    async with rig_for(tmp_path, "34465A") as rig:
        sim = rig.sim
        sim.running, sim.signal["VOLT:AC"], sim.signal["VOLT"] = False, 5.0, 5.0
        sim.values |= {k: v for k, v in meter.items() if k != "?"}
        sim.garbled = {meter["?"]: "?"} if "?" in meter else {}
        await rig.status()
        count = len(rig.lines)
        call = rig.driver.measure(rig.call, MeasureArgs(**args))
        if sent is None:
            with pytest.raises(ToolError, match=said) as refused:
                await call
            went = ['FUNCtion "VOLT:AC"'] if "function" in args else []
            assert acted(rig.lines[count:]) == [*went, LOCAL]
            told = "Settings sent before the failure" in notes(refused.value)
            assert told is bool(went)
            return
        result = await call
        assert len(result.sent) == sent, result.sent
        wanted = 0 if said else args.get("count", 1)
        assert [r.value for r in result.readings] == [5.0] * wanted
        assert rig.lines[count:].count("READ?") == wanted
        assert rig.lines[count:].count(LOCAL) == 1  # it's one call
        assert result.partial is bool(said) and (said or "") in (result.stopped or "")
        assert (said or "Set") in result.summary() or not sent or not wanted


async def test_after_a_lost_reply_nothing_more_goes_out(tmp_path):
    async with rig_for(tmp_path) as rig:
        rig.sim.lost = "READ"
        began = rig.clock.monotonic()
        with pytest.raises(AmbiguousIO):
            await rig.read()
        assert 20 <= rig.clock.monotonic() - began < 21
        assert rig.lines[-1] == "READ?" and rig.health is Health.ABSENT
        count = len(rig.lines)
        assert (await rig.read()).readings[0].value == 0
        assert rig.lines[count] == "*IDN?"
        # A reply that isn't one reading means the same.
        rig.sim.garbled = {"READ": "+1.0E+00,+2.0E+00"}
        with pytest.raises(AmbiguousIO, match="isn't one reading"):
            await rig.read()
        assert rig.lines[-1] == "READ?" and rig.health is Health.ABSENT


async def test_each_setting_and_error_is_read_back(tmp_path):
    async with rig_for(tmp_path) as rig:
        rig.sim.panel(TRIG_SOUR="EXT")
        rig.sim.errors.append('-113,"Undefined header"')
        done = await configure(
            rig, function="ohms_4w", range=1e4, nplc=100, trigger="immediate"
        )
        now = done.after
        assert done.stopped is None and done.before.function == "VOLT"
        assert (now.function, now.range, now.autorange) == ("FRES", 1e4, False)
        assert (now.nplc, now.trigger_source, now.auto_delay) == (100, "IMM", True)
        assert 'before this call: -113,"Undefined header"' in notes(done)
        rig.sim.signal["FRES"] = 5000.0
        settled = await rig.read(mode="settled")
        assert settled.settled and settled.readings[0].range == 1e4
        assert settled.tolerance == pytest.approx(3 * 3e-7 * 1e4)
        # Another value than asked for, or an error, stops the call.
        rig.sim.garbled = {"VOLT:RANG": "+1.00000000E+03"}
        wrong = await configure(rig, function="dc_volts", range=10, nplc=1)
        assert "reads +1.00000000E+03, not 10" in wrong.stopped
        assert wrong.sent == ["function VOLT"]
        rig.sim.garbled = {}
        conflict = '-221,"Settings conflict"'
        rig.after_reply(
            "voltage.dc.nplc", lambda n: rig.sim.errors.extend([conflict] * (n == 2))
        )
        failed = await configure(rig, nplc=1)
        assert "Settings conflict" in failed.stopped
        for args in (
            *({"range": 5}, {"nplc": 3}, {"function": "diode", "range": 10}),
            {"function": "frequency", "range": 10},
        ):
            count = len(rig.lines)
            with pytest.raises(ToolError, match="No setting was sent"):
                await configure(rig, **args)
            assert acted(rig.lines[count:]) == [LOCAL]
