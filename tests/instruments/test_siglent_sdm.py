"""Siglent's SDM meters, whose driver was written from their guide, over their simulator. The
guard against a function that can't be read, the waits for a trigger and the comparison after a
reading are the 34461A's too, and tested there."""

from functools import partial
from types import SimpleNamespace

import pytest
from meter.conformance import (
    USBTMC_CHECKS,
    meter_rig,
    meter_unit,
    run_conformance,
)

from beamfind.first_contact import known_from
from beamfind.instruments.base import ToolError, check_driver
from beamfind.instruments.siglent_sdg import SiglentSDG
from beamfind.instruments.siglent_sdm import SDMMeasureArgs, SiglentSDM
from beamfind.sim.siglent_sdm import SimSiglentSDM
from beamfind.transports.base import AmbiguousIO
from beamfind.workers import Health
from tests.conftest import FakeClock
from tests.test_bench_identify import Bus, identify
from tests.test_benchfile import write_bench
from tests.test_own_port import ENTRY, bench, on_a_port
from tests.test_server import text
from tests.test_setup_tools import edit, edited, served

pytestmark = pytest.mark.anyio

SHIFT = "its display stands still, until its Shift key is pressed"
PANEL = SimpleNamespace(
    in_remote=lambda sim: sim.remote,
    take_back=lambda sim: sim.local(),
    change=lambda sim: sim.panel(function="RES"),
    setting="VOLTage:DC:IMPedance 10G",
    other_setting="CONTinuity:THReshold:VALue 20",
    query="CONFigure?",
)


def rig_for(tmp_path, model="SDM3055"):
    return meter_rig(SiglentSDM, partial(SimSiglentSDM, model), tmp_path)


def configure(rig, count=0, **args):
    return rig.driver.measure(rig.call, SDMMeasureArgs(count=count, **args))


def notes(result) -> str:
    return " ".join(result.notes)


def acted(lines: list[str]) -> list[str]:
    """What did more than ask: each setting and each measurement. An SDM4000A's panel is
    given back too."""
    kept = [line for line in lines if not line.endswith("?") or line == "READ?"]
    return [line for line in kept if line != "SYSTem:LOCal"]


@pytest.mark.parametrize("check", USBTMC_CHECKS)
async def test_conformance(check, tmp_path):
    check_driver(SiglentSDM)
    await run_conformance(
        SiglentSDM, SimSiglentSDM, tmp_path=tmp_path, panel=PANEL, only=check
    )


async def test_setup_tells_it_from_a_generator_and_adds_it_only_with_a_yes(
    tmp_path, monkeypatch
):
    """An SDM3055 and an SDG can have the same USB ID. So the scan names both, and one
    question tells. The other IDs of an SDM3055 are no generator's."""
    bus = Bus(tmp_path, monkeypatch)
    meter, other = SimSiglentSDM(serial="7000001"), SimSiglentSDM(serial="7000002")
    other.identity = other.identity.replace("SDM3055", "SDM3055X-E")
    sims = {"2-1": meter, "2-2": other}
    for minor, (path, sim) in enumerate(sims.items()):
        pid = ("ee38", "1201")[minor]
        bus.plug(minor, path, sim, vid="f4ec", pid=pid, serial=f"A{minor}")
    bus.plug(2, "2-3", SimSiglentSDM(), vid="f4ec", pid="1999", serial="A2")
    async with served(write_bench(tmp_path)) as (app, client):
        app.scan_root = bus.root
        scanned = edited(await client.call_tool("bench_scan"))["devices"]
        assert {"SDM3055", "SDG2042X"} <= {*scanned[0]["models"]}
        assert "SDM3055" in scanned[1]["models"] and SiglentSDM.rows_for_pid("1206")
        assert "SDG2042X" not in scanned[1]["models"]
        assert "works by its own network port" in scanned[2]["note"]
        ours, theirs = await identify(client, *sims)
        assert theirs["add"] is None
        assert "Beamfind doesn't support the SDM3055X-E yet" in theirs["notes"][-1]
        entry = ours["add"] | {"wiring_date": "2026-12-27", "current_jack": "none"}
        entry |= {"wiring": dict.fromkeys(("volts", "current", "vm_comp"), "nothing")}
        yes = {"unconfirmed": True}
        await client.call_tool("bench_file_read")
        for wrong, why in (
            ({}, "nobody has confirmed"),
            (yes | {"current_jack": "3A"}, "use one of 10A, none"),
        ):
            assert why in text(await edit(client, "dmm", after=entry | wrong))
        edited(await edit(client, "dmm", after=entry | yes))
    assert entry["driver"] == "siglent_sdm"
    assert [sim.received for sim in sims.values()] == [["*IDN?"]] * 2


NAMES = {"SDM3045X": "sdm3045x", "SDM3055": "sdm3055", "SDM3055-SC": "sdm3055sc"}
NAMES |= {"SDM3065X": "sdm3065x", "SDM3065X-SC": "sdm3065xsc"}
NAMES |= {"SDM4055A": "sdm4055a", "SDM4055A-SC": "sdm4055asc"}
NAMES |= {"SDM4065A": "sdm4065a", "SDM4065A-SC": "sdm4065asc"}


async def test_which_names_it_takes():
    """An SDG can have the USB ID of an SDM3055, so setup asks once, for both drivers."""
    both = SiglentSDG, SiglentSDM
    assert "ee38" in {*SiglentSDG.pids()} & {*SiglentSDM.pids()}

    def found(model):
        return known_from(both, f"Siglent Technologies,{model},1234567,1.02.01.28")

    for model, profile in NAMES.items():
        assert found(model).driver is SiglentSDM
        identity = found(model).identity
        assert (identity.row.profile, identity.unconfirmed) == (profile, True)
    assert found("SDG2042X").driver is SiglentSDG
    assert found("SDM4065X") is None
    ours = SiglentSDM(meter_unit(SiglentSDM))
    for model in ("SDM3055X-E", "SDM3055A", "SDM4075A"):
        assert not found(model).identity.row.supported
        with pytest.raises(ToolError, match=f"doesn't support the {model} yet"):
            ours.check_identity(found(model).reply)


TWO = "0.2, 2, 20, 200"


@pytest.mark.parametrize(
    "model,low,megohms,nplc,part,wrong,right,amps_ac",
    # The last are the lowest and highest range for AC current, and what isn't one.
    [
        (
            "SDM3045X",
            6,
            6e6,
            1,
            1 / 6e4,
            (2, 100),
            ("0.6, 6, 60, 600", "0.3, 1 or 10"),
            (0.06, 6, (6e-3, 10)),
        ),
        (
            "SDM3055",
            2,
            2e6,
            10,
            5e-6,
            (6, 100),
            (TWO, "0.3, 1 or 10"),
            (0.02, 2, (2e-3, 10)),
        ),
        (
            "SDM3065X",
            2,
            1e6,
            0.5,
            None,
            (6, 0.3),
            (TWO, "10 or 100"),
            (0.02, 2, (2e-3, 10)),
        ),
        (
            "SDM4055A",
            2,
            2e6,
            10,
            5e-6,
            (6, 0.3),
            (TWO, "0.01, 1 or 10"),
            (0.02, 10, (2e-3, 3)),
        ),
        (
            "SDM4055A",
            2,
            2e6,
            0.01,
            None,
            (6, 100),
            (TWO, "0.01, 1 or 10"),
            (0.02, 10, (2e-3, 3)),
        ),
        (
            "SDM4065A",
            2,
            1e6,
            0.001,
            None,
            (6, 0.005),
            (TWO, "0.001, 0.01, 0.1, 1, 10 or 100"),
            (2e-4, 10, (2e-5, 3)),
        ),
    ],
)
async def test_each_model_has_its_own_ranges_and_speeds_and_each_function_its_unit(
    tmp_path, model, low, megohms, nplc, part, wrong, right, amps_ac
):
    async with rig_for(tmp_path, model) as rig:
        sim = rig.sim
        # Once an SDM4000A has its panel back, only its own last reading is there.
        sim.hertz, sim.running = 60, model.startswith("SDM40")
        for function, name, limit, speed, unit in (
            ("ac_volts", "VOLT:AC", 750, None, "V"),
            ("ohms_2w", "RES", megohms, nplc, "ohm"),
            ("ohms_4w", "FRES", 1e8, nplc, "ohm"),
            ("frequency", "FREQ", None, None, "Hz"),
            ("continuity", "CONT", None, None, "ohm"),
            ("diode", "DIOD", None, None, "V"),
            ("dc_current", "CURR", amps_ac[1], nplc, "A"),
            ("ac_current", "CURR:AC", amps_ac[1], None, "A"),
            ("dc_volts", "VOLT", low, nplc, "V"),
        ):
            sim.signal[name] = 0.5
            asked = {"range": limit, "nplc": speed}
            asked = {k: v for k, v in asked.items() if v is not None}
            done = await configure(rig, function=function, **asked)
            assert done.stopped is None and sim.function == name
            [fresh] = (await rig.read()).readings
            assert (fresh.unit, fresh.value, fresh.range) == (unit, 0.5, limit)
            [latest] = (await rig.read(mode="latest")).readings
            assert (latest.unit, latest.value) == (unit, 0.5)
            assert latest.may_be_arbitrarily_old
        if part is None:
            await rig.set("FREQ:APER 0.001")
            with pytest.raises(ToolError, match=f"how fine an {model}'s readings are"):
                await rig.read(mode="settled")
        else:
            settled = await rig.read(mode="settled")
            assert settled.settled and settled.tolerance == pytest.approx(
                3 * part * low
            )
        for args, takes in zip(({"range": wrong[0]}, {"nplc": wrong[1]}), right):
            count = len(rig.lines)
            with pytest.raises(ToolError, match=takes):
                await configure(rig, **args)
            assert acted(rig.lines[count:]) == []
        lowest, _, not_there = amps_ac
        done = await configure(rig, function="ac_current", range=lowest)
        assert done.stopped is None
        for amps in not_there:  # too low for AC, and on an SDM3000 the panel's alone
            with pytest.raises(
                ToolError, match=f"AC current can be auto, {lowest:g}, "
            ):
                await configure(rig, function="ac_current", range=amps)
        # What only the panel can choose keeps its unit, and its range can be set.
        sim.panel(function="CAP")
        sim.signal["CAP"] = 1e-6
        assert (await configure(rig, range=2e-6)).stopped is None
        [reading] = (await rig.read()).readings
        assert (reading.unit, reading.value, reading.range) == ("F", 1e-6, 2e-6)


@pytest.mark.parametrize(
    "function,values,signal,validity,value,unit,said",
    [
        ("VOLT", {}, 1.5, "ok", 1.5, "V", None),
        ("VOLT", {}, 1500.0, "overload", None, "V", "beyond the range"),
        ("DIOD", {}, 2.5, "overload", None, "V", "many LEDs"),
        ("CONT", {}, 2500.0, "overload", None, "ohm", "fixed 2 kohm range"),
        ("VOLT", {"READ": "+9.91000000E+37"}, 0, "no_data", None, "V", None),
        ("TEMP", {"UNIT:TEMP": "F"}, 70, "ok", 70, "°F", "the one connected"),
        (
            "PER",
            {"FREQ:NULL": True, "FREQ:NULL:VAL": 1},
            3,
            "ok",
            2,
            "s",
            "takes 1 off",
        ),
        ("CAP", {"CAP:NULL": True, "CAP:NULL:VAL": 0.01}, 0, "ok", -0.01, "F", "takes"),
        ("VOLT:AC", {"CALC:SCAL": True}, 0.7745967, "ok", 0, "dBm", "are in dBm, not"),
        ("VOLT", {"READ": "+1.5E+00,+1.6E+00"}, 0, None, None, None, None),
        ("VOLT", {"READ": "+1.5E+00 VDC"}, 0, None, None, None, None),
        ("VOLT", {"stored": [1.5, 1.6]}, 0, None, None, None, None),
    ],
)
async def test_what_a_number_means(
    tmp_path, function, values, signal, validity, value, unit, said
):
    async with rig_for(tmp_path) as rig:
        sim = rig.sim
        await rig.status()  # which takes the notes of a new connection
        sim.running, sim.function, sim.signal[function] = False, function, signal
        sim.stored = values.get("stored", [])
        sim.garbled = {k: v for k, v in values.items() if k == "READ"}
        sim.values |= {k: v for k, v in values.items() if k in sim.settings}
        rig.driver.forget()  # or it says that somebody chose this
        if validity is None:
            with pytest.raises(AmbiguousIO, match="isn't one reading"):
                await rig.read()
            assert rig.lines[-1] == "READ?" and rig.health is Health.ABSENT
            return
        result = await rig.read()
        [reading] = result.readings
        assert (reading.validity, reading.unit) == (validity, unit)
        assert reading.value == pytest.approx(value, abs=1e-6)
        assert (said or "") in notes(result) and len(result.notes) == 1 + bool(said)


@pytest.mark.parametrize(
    "model,function,card",
    [
        ("SDM3065X-SC", "VOLT", "ON"),
        ("SDM3055-SC", "VOLT", "1"),
        ("SDM3055-SC", "VOLT", "?"),
        ("SDM3065X-SC", "VOLT", "OFF"),
        ("SDM4065A-SC", "VOLT", "ON"),
        ("SDM3045X", "VOLT", None),
        ("SDM3055", "CURR", None),
    ],
)
async def test_nothing_is_set_or_measured_while_the_card_is_on(
    tmp_path, model, function, card
):
    """A channel's value isn't the input's. A meter without a card isn't asked for it."""
    async with rig_for(tmp_path, model) as rig:
        sim, current, on = rig.sim, function != "VOLT", card in ("ON", "1", "?")
        sim.panel(function=function)
        sim.scanning, sim.channel = card == "ON", 7.0
        sim.garbled = {"ROUT:SCAN": card} if card in ("1", "?") else {}
        status = await rig.status()
        assert ("scanner card is on" in notes(status)) is on
        now = status.settings
        assert now.range and now.null is False and now.scaling == "off"
        assert now.amps_terminals == ("10A" if current else None)
        calls = {
            "configure": lambda: configure(rig, range="auto"),
            "set": lambda: rig.set("CONT:THR:VAL 20"),
            "read": rig.read,
            "latest": lambda: rig.read(mode="latest"),
        }
        for call in calls.values():
            count = len(rig.lines)
            if on:
                with pytest.raises(ToolError, match="scanner card is on"):
                    await call()
                assert acted(rig.lines[count:]) == []
            else:
                await call()
            assert ("ROUTe:SCAN?" in rig.lines[count:]) is (card is not None)
        if card != "OFF":
            return
        # Somebody switches it on during a call: behind a setting, before a measurement and
        # during one.
        for entry, nth, call, went in (
            (
                "trigger.source",
                2,
                {"trigger": "immediate"},
                ["TRIGger:SOURce IMMEDIATE"],
            ),
            ("function", 1, None, []),
        ):
            sim.scanning, count = False, len(rig.lines)
            rig.after_reply(
                entry, lambda n, nth=nth: n == nth and setattr(sim, "scanning", True)
            )
            with pytest.raises(ToolError, match="scanner card is on"):
                await (configure(rig, **call) if call else rig.read())
            assert acted(rig.lines[count:]) == went
        sim.scanning = False
        rig.after_reply("read", lambda n: setattr(sim, "scanning", True))
        burst = await rig.read(mode="burst", count=3)
        assert burst.readings == [] and "scanner card is on" in burst.reason


@pytest.mark.parametrize("model", ["SDM4055A", "SDM4065A-SC", "SDM3065X"])
async def test_only_an_sdm4000a_gets_its_panel_back(tmp_path, model):
    """Its guide has the command (RM p. 65), and it has no Shift key."""
    newer = model.startswith("SDM40")
    async with rig_for(tmp_path, model) as rig:
        for call in (rig.status, rig.read, partial(configure, rig, nplc=10)):
            result = await call()
            assert rig.sim.remote is not newer, rig.lines
            assert (rig.lines[-1] == "SYSTem:LOCal") is newer
            assert ("Shift" in notes(result)) is not newer
        # It isn't given back if the function can't be read.
        rig.sim.garbled = {"FUNC": "?"}
        said = notes(await rig.status())
        assert rig.sim.remote and ("touch its screen" in said) is newer, said
        assert ("Shift" in said) is not newer
        # An older one that answers with the same serial number is none of that.
        serial = rig.unit.instrument_serial
        rig.sim.__init__("SDM3055", clock=rig.clock.monotonic, serial=serial)
        rig.sim.gone, rig.sim.gone = True, False
        said = notes(await rig.status())
        assert "Shift" in said and "gives a voltage pulse" in said, said


async def test_a_setting_that_did_not_take_ends_the_call_and_the_user_hears_of_shift(
    tmp_path,
):
    """Through the real service, by the meter's own network port."""
    port = on_a_port(FakeClock(), sim=SimSiglentSDM)
    entry = ENTRY.replace("keysight34461a", SiglentSDM.model)
    async with bench(tmp_path, entry, port) as b:
        sim, direct = b.meter.sim, {"instrument": "meter", "command": "VOLT:DC:IMP?"}
        asked = (("command_query", direct), ("meter_read", {}), ("meter_status", {}))
        for name, args in asked:
            result = await b.call(name, **args)
            assert SHIFT in str(result.structured_content["notes"]), text(result)
        assert SiglentSDM.unsure in text(result) and "keep Dual off" in text(result)
        assert "Front/Rear" not in text(result) and sim.remote
        sim.settings["VOLT:RANG"] = (1000.0, (200.0, 1000.0))  # none between is taken
        call = {"function": "dc_volts", "range": 20, "nplc": 1}
        done = (await b.call("meter_measure", **call)).structured_content
        assert "voltage.dc.range reads +2.00000000E-01, not 20" in done["stopped"]
        assert done["sent"] == ["function VOLT"] and sim.values["VOLT:NPLC"] == 10
        # Current on the second display is what Beamfind can't see, so the tools say it.
        for tool in (SiglentSDM.read, SiglentSDM.measure):
            said = " ".join(tool.__doc__.split())
            assert "have the user switch Dual off first" in said and len(said) < 2000
