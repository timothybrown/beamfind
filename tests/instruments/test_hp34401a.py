"""HP's 34401A, whose driver was written from its manual, over its simulator behind a pretend
adapter. The guard that keeps it out of current is the 34461A's too, and tested there."""

from types import SimpleNamespace

import pytest
from meter.conformance import NETWORK_CHECKS, meter_rig, meter_unit, run_conformance

from beamfind.instruments.base import ToolError, check_driver
from beamfind.instruments.hp34401a import HP34401A, HPConfigureArgs
from beamfind.sim.hp34401a import IDENTITY, Sim34401A
from beamfind.transports.base import AmbiguousIO

pytestmark = pytest.mark.anyio

FAMILY = HP34401A
LOCAL = "until its LOCAL key is pressed"
PANEL = SimpleNamespace(
    in_remote=lambda sim: sim.remote,
    take_back=lambda sim: sim.local(),
    change=lambda sim: sim.panel(function="RES"),
    setting="DETector:BANDwidth 3",
    other_setting="INPut:IMPedance:AUTO ON",
    query="DATA:POINts?",
)


def rig_for(tmp_path):
    return meter_rig(FAMILY, Sim34401A, tmp_path)


def configure(rig, **args):
    return rig.driver.configure(rig.call, HPConfigureArgs(**args))


def notes(result) -> str:
    return " ".join(getattr(result, "notes", getattr(result, "__notes__", ())))


def acted(lines: list[str]) -> list[str]:
    return [line for line in lines if not line.endswith("?") or line == "READ?"]


@pytest.mark.parametrize("check", NETWORK_CHECKS)
async def test_conformance(check, tmp_path):
    check_driver(FAMILY)
    await run_conformance(FAMILY, Sim34401A, tmp_path=tmp_path, panel=PANEL, only=check)


@pytest.mark.parametrize("header", ["READ", "FUNC", "SYST:VERS", "TRIG:DEL"])
@pytest.mark.parametrize("unread", ["whole", "alone", "stray", "gone"])
async def test_an_old_reply_is_never_taken_for_a_new_one(tmp_path, unread, header):
    """A reply that came too late waits in the meter for the next question."""
    async with rig_for(tmp_path) as rig:
        sim = rig.sim
        sim.unread, sim.running, sim.signal["VOLT:DC"] = unread, False, 5.0
        # Another program's, from before the first call on the connection.
        sim.hear(b"TRIG:DEL?\n", True)
        assert (await rig.read()).readings[0].value == 5
        sim.late[header] = 25.0
        with pytest.raises(AmbiguousIO):
            await rig.read()
        sim.signal["VOLT:DC"] = 7.0
        rig.clock.sleep(30)
        values = []
        for _ in range(4):
            try:
                result = await rig.read()
            except ToolError as refused:
                assert "SYST" not in str(refused) and not values, refused
                continue
            assert "-410" not in notes(result) and "-420" not in notes(result)
            values.append(result.readings[0].value)
        assert set(values) == {7.0} and len(values) >= 3
        # What another program leaves between two calls spoils no answer and no hold.
        rig.hold = "held"
        await rig.read()
        sim.hear(b"FUNC?\n", True)
        assert (await rig.query("RES:RANG?")).reply.strip() == "+1.00000000E+03"
        sim.hear(b"TRIG:DEL?\n", True)
        assert (await rig.read()).readings[0].value == 7
        assert rig.worker.takeovers() == 0
        # A reply that lost its sign or its end on the way isn't a reading.
        for left in ("7.00000000E+00", "+7.0000", "+7.00000000E+0"):
            sim.garbled = {"READ": left}
            with pytest.raises(AmbiguousIO, match="isn't one reading"):
                await rig.read()


async def test_which_names_it_takes(tmp_path):
    """A 34461A can call itself a 34401A. It gives a serial number, and other revisions."""
    ours = FAMILY(meter_unit(FAMILY))
    for reply in (IDENTITY, "+" + IDENTITY, IDENTITY.replace("11-5-2", "4-1-1")):
        for identity in (FAMILY.found_identity(reply), ours.check_identity(reply)):
            assert identity.row.idn_model == "34401A" and identity.serial == "0"
            assert identity.firmware in ("11-5-2", "4-1-1") and identity.unconfirmed
    newer = "HEWLETT-PACKARD,34401A,1234567,A.03.03-03.15-03.03-00.52-04-01"
    odd = ("HEWLETT-PACKARD,34401A,0,A.03.03", "HEWLETT-PACKARD,34401A,7,11-5-2")
    for reply in (newer, *odd):
        for ask in (FAMILY.found_identity, ours.check_identity):
            with pytest.raises(ToolError, match="such as Keysight's 34461A") as refused:
                ask(reply)
            assert "choose 34461A as its SCPI ID" in refused.value.next_step
    others = ("FLUKE,45,1234567,1.0", "HP3456A,,,", "ARD,34401A,0,11-5-2", "+1.0E+00")
    for reply in (*others, "Keysight Technologies,34461A,1234567,A.03.03"):
        for ask in (FAMILY.found_identity, ours.check_identity):
            with pytest.raises(ToolError):
                ask(reply)
    async with meter_rig(FAMILY, Sim34401A, tmp_path, initialize=False) as rig:
        rig.sim.identity = IDENTITY.replace("11-5-2", "4-3-1")
        status = await rig.status()
        assert status.serial is None and status.firmware == "4-3-1"
        assert "interface firmware is 3" in notes(status)


@pytest.mark.parametrize("short,top_ac", [(True, 1000.0), (False, 750.0)])
@pytest.mark.parametrize(
    "function,name,limit,nplc,unit",
    [
        ("dc_volts", "VOLT:DC", 1000, 100, "V DC"),
        ("ac_volts", "VOLT:AC", 750, None, "V AC"),
        ("ohms_2w", "RES", 1e4, 0.02, "ohm"),
        ("ohms_4w", "FRES", 1e8, 1, "ohm"),
        ("frequency", "FREQ:VOLT", 750, None, "Hz"),
        ("continuity", "CONT", None, None, "ohm"),
        ("diode", "DIOD", None, None, "V DC"),
    ],
)
async def test_each_function_is_the_one_asked_for(
    tmp_path, function, name, limit, nplc, unit, short, top_ac
):
    """With a range and a speed of its own, however the meter names it. The slowest filter
    has AC volts wait 7 s."""
    async with rig_for(tmp_path) as rig:
        sim, own = rig.sim, name.removesuffix(":VOLT")
        sim.short, sim.top_ac, sim.running = short, top_ac, False
        sim.signal[own], sim.values["DET:BAND"] = 0.5, 3.0
        before = dict(sim.values)
        asked = {"range": limit, "nplc": nplc}
        asked = {k: v for k, v in asked.items() if v is not None}
        done = await configure(rig, function=function, **asked)
        assert done.stopped is None and sim.function == own
        changed = {k: v for k, v in sim.values.items() if v != before[k]}
        wanted = {f"{name}:RANG": limit, f"{name}:RANG:AUTO": False} if limit else {}
        wanted |= {f"{name}:NPLC": nplc} if nplc else {}
        assert changed == wanted
        [reading] = (await rig.read()).readings
        assert (reading.unit, reading.value, reading.range) == (unit, 0.5, limit)
        if limit is None:
            return
        if nplc:
            part = {0.02: 1e-4, 1: 3e-6, 100: 3e-7}[nplc]  # p. 57
            settled = await rig.read(mode="settled")
            assert settled.tolerance == pytest.approx(3 * part * limit)
        # Another value than asked for stops the call.
        sim.garbled = {f"{name}:RANG": "+1.00000000E+02"}
        wrong = await configure(rig, range=limit, trigger="immediate")
        assert "reads +1.00000000E+02, not" in wrong.stopped and wrong.sent == []


ON = {"CALC:STAT": True}


@pytest.mark.parametrize(
    "function,values,signal,validity,value,unit,said",
    [
        ("VOLT:DC", {}, 5.0, "ok", 5.0, "V DC", ""),
        ("RES", {}, 5e6, "ok", 5e6, "ohm", ""),  # its range moves, and the delay too
        ("VOLT:DC", {}, 1100.0, "overload", None, "V DC", "beyond the range"),
        ("DIOD", {}, 1.9, "overload", None, "V DC", "many LEDs"),
        ("CONT", {}, 9e9, "overload", None, "ohm", "an open circuit"),
        ("RES", ON | {"CALC:NULL:OFFS": 0.5}, 9.5, "ok", 9, "ohm", "takes 0.5 off"),
        ("RES", ON, 9.5, None, "loses nothing", None, "null may be waiting"),
        ("RES", ON | {"?": "?"}, 9, None, "which math is on", None, "null may be"),
        (
            "VOLT:AC",
            ON | {"CALC:FUNC": "DB"},
            1,
            None,
            "in volts then",
            None,
            "dB scal",
        ),
        (
            "VOLT:AC",
            ON | {"CALC:FUNC": "DB", "CALC:DB:REF": 2.0},
            0.7745967,
            "ok",
            -2.0,
            "dB",
            "less a stored value of 2 dBm, not",
        ),
        (
            "VOLT:DC",
            ON | {"CALC:FUNC": "DBM"},
            0.7745967,
            "ok",
            0,
            "dBm",
            "in dBm, into 600 ohms",
        ),
        ("FREQ", ON | {"CALC:FUNC": "AVER"}, 50, "ok", 50, "Hz", "Min-max is on"),
        ("RES", ON | {"CALC:FUNC": "LIM"}, 50, "ok", 50, "ohm", "limit test is on"),
    ],
)
async def test_what_a_number_means(
    tmp_path, function, values, signal, validity, value, unit, said
):
    async with rig_for(tmp_path) as rig:
        sim, sim_values = rig.sim, rig.sim.values
        await rig.status()
        sim.running, sim.function, sim.signal[function] = False, function, signal
        sim_values |= {k: v for k, v in values.items() if k != "?"}
        sim.garbled = {"CALC:FUNC": "?"} if "?" in values else {}
        rig.driver.forget()  # or it says that somebody chose this
        if validity is None:
            with pytest.raises(ToolError, match=said) as refused:
                await rig.read()
            assert value in refused.value.next_step  # what to do
            waits = "still wait" in notes(await rig.status())
            assert waits is (value == "loses nothing")
            assert acted(rig.lines) == []
            await rig.set("CALCulate:STATe OFF")
            assert (await rig.read()).readings[0].value == signal
            return
        result = await rig.read()
        [reading] = result.readings
        assert (reading.validity, reading.unit) == (validity, unit)
        assert reading.value == pytest.approx(value, abs=1e-6)
        assert said in notes(result) and len(result.notes) == 1 + bool(said)


async def test_only_the_user_gives_the_panel_back_and_nobody_reads_latest(tmp_path):
    async with rig_for(tmp_path) as rig:
        # The first question waits for the panel's own measurement, 8 s here.
        rig.sim.panel(function="FRES", FRES_NPLC=100.0)
        await rig.status()
        status = await rig.status()
        assert "The bench file says of the amps jack: nothing" in notes(status)
        assert "gives a 5 V pulse" in notes(status) and status.serial is None
        done = await configure(rig, function="ac_volts", range="auto")
        direct = await rig.query(PANEL.query)
        for result in (status, done, await rig.read(), direct):
            assert notes(result).count(LOCAL) == 1
        count = len(rig.lines)
        with pytest.raises(ToolError, match="gate time"):
            await rig.set("PER:APER 0.05")
        with pytest.raises(ToolError, match="nothing was sent") as refused:
            await rig.read(mode="latest")
        assert "meter_status has Beamfind's last reading" in refused.value.next_step
        rig.hold = "held"
        await rig.read()
        rig.hold = "free"
        rig.worker.request_hand_back()
        await rig.settle()
        assert acted(rig.lines[count:]) == ["READ?"] and rig.sim.remote
        assert not any(line.startswith("SYST") and "LOC" in line for line in rig.lines)
        assert not rig.sim.errors
