"""Rigol's DG1000Z generators, read and turned off, over their simulator. Nobody can choose
the driver yet, so the Siglent's bench runs it here, without the generator check's log."""

from functools import partial
from unittest.mock import MagicMock

import pytest

from beamfind import app as app_module
from beamfind.instruments._rigol_dg1000z import RigolDG1000Z
from beamfind.instruments.loader import load_drivers
from beamfind.sim.rigol_dg1000z import SimRigolDG1000Z
from tests.instruments import test_siglent_sdg as siglent
from tests.instruments.test_siglent_sdg_set import approved

pytestmark = pytest.mark.anyio
LEVELS, WAVE = {"low": -2.5, "high": 2.5}, b":SOUR1:FUNC SQU"


@pytest.fixture
def rig(tmp_path, monkeypatch):
    drivers = load_drivers(None) | {RigolDG1000Z.model: RigolDG1000Z}
    monkeypatch.setattr(app_module, "load_drivers", lambda folder: drivers)
    own = {"BENCH": siglent.BENCH.replace("siglent_sdg", RigolDG1000Z.model)}
    own["SDGLog"] = MagicMock(**{"return_value.check.return_value": []})
    for name, value in (own | {"SimSiglentSDG": SimRigolDG1000Z}).items():
        monkeypatch.setattr(siglent, name, value)
    return partial(siglent.sdg_rig, tmp_path, monkeypatch)


DC = {"shape": "dc", "peaks": {"low": 1.0, "high": 1.0}}
CUT = {"shape": None, "amplitude": None, "peaks": None}
ANSWERS = [
    (":OUTPut1?", "OF", {"output": "unknown"}),
    (":OUTPut1?", "ON", {"output": "on", "peaks": LEVELS}),
    (":OUTPut1:MODE?", "GATED", {"output": "unknown", "gated": True}),
    (":OUTPut1:MODE?", "NORM", {"output": "unknown", "gated": None}),
    (":OUTPut1:LOAD?", "5.0", {"output": "off", "load": None, "peaks": None}),
    (":SOURce1:VOLTage:UNIT?", "VRMS", {"unit": "Vrms", "peaks": None}),
    (":SOURce1:APPLy?", '"DC,DEF,DEF,1.000000E+00"', DC),  # an owner's
    (":SOURce1:APPLy?", '"DC,DEF,DEF,1.000000E+00,DEF"', DC),
    (":SOURce1:APPLy?", '"SIN,1.000000E+03,5.000000E+00,1.000000E+00"', CUT),
    (":SOURce1:APPLy?", '"SIN,1.000000E+03,5.000000E+00', CUT),
]


@pytest.mark.parametrize("question,answer,known", ANSWERS)
async def test_only_a_whole_answer_counts(rig, question, answer, known):
    async with rig() as r:
        r.sim.panel_set("CH2", on=True, frequency=2000.0, load=50)
        r.tap.rewrite = {question: lambda data: answer.encode() + b"\n"}.get
        found = await r.call("gen_status")
        one, two = (c["settings"] | c for c in found.data["channels"].values())
        assert {name: one[name] for name in known} == known, found.text
        assert (two["output"], two["frequency"], two["load"]) == ("on", 2000, 50)
        # The switch alone says on, and never off.
        await r.call("command_query", instrument="gen", command=":OUTPut1?")
        assert r.live()["CH1"] == ("on" if answer == "ON" else "unknown")


PAST = [("harmonics", True, "harmonics are on"), ("summed", True, "is added on top")]
PAST += [("mode", mode, " is on") for mode in ("MOD", "SWE", "BURS")]
PAST += [("shape", shape, "no answer says") for shape in ("NOISE", "ARB")]
PAST += [("held", True, "the range is on hold"), ("tracking", "INVERTED", "(tracking)")]
PAST += [("coupled", {what}, what) for what in ("frequency", "phase", "amplitude")]


@pytest.mark.parametrize("name,value,said", PAST)
async def test_what_goes_past_the_levels(rig, name, value, said):
    async with rig() as r:
        coupled = name in ("tracking", "coupled")
        setattr(r.sim if coupled else r.sim.channels["CH1"], name, value)
        found = (await r.call("gen_status")).data
        one = found["channels"]["CH1"]
        notices = [n for n in found["notices"] if "depend on each other" in n]
        assert (one["peaks"], len(notices)) == (LEVELS if coupled else None, coupled)
        assert said in (*notices, one["peaks_reason"])[0]


@pytest.mark.parametrize("port", siglent.PORTS)
@pytest.mark.parametrize("stop", ["gen_output_off", "bench_safe"])
@pytest.mark.parametrize("before", ["", "waveform", "lost question", "gated"])
async def test_a_stop_sends_its_offs_first_and_gets_through(rig, port, stop, before):
    async with rig(port=port) as r:
        for channel in r.sim.channels.values():
            channel.on = True
        r.sim.channels["CH1"].gated = before == "gated"
        if before == "lost question":
            r.tap.before = lambda sent: "COUP" in sent and r.sim.handle(WAVE)
            assert (await r.call("gen_status")).error
            r.tap.before = None
        r.tap.received.clear()
        if before == "waveform":
            r.sim.handle(WAVE)
        found = await r.call(stop)
        first = r.tap.received[before == "lost question" :][:2]  # behind its *IDN?
        assert first == [":OUTPut1 OFF", ":OUTPut2 OFF"]
        one = "unknown" if before == "gated" else "off"
        assert r.live() == siglent.said_of(found) == {"CH1": one, "CH2": "off"}
        assert ("Set the mode to Normal under Utility" in found.text) is (one != "off")
        r.sim.channels["CH1"].gated = False  # and then it's off without another stop
        await r.wait(11)
        await r.call("gen_status")
        assert r.live() == {"CH1": "off", "CH2": "off"}


MOVED = [("amplitude", 4.2, "expect must be"), ("on", True, "CH1 is on")]
MOVED += [("load", 50, "declared load"), ("combined", True, "depend on each other")]
MOVED += [("phase", 0, "")]


@pytest.mark.parametrize("name,value,why", MOVED)
async def test_a_turn_ons_pause_comes_first(tmp_path, monkeypatch, name, value, why):
    """On the Siglent, which asks for no pause itself."""
    async with siglent.sdg_rig(tmp_path, monkeypatch) as r:
        given = await approved(r, "output_on", channels=["CH1"])
        r.tap.received.clear()

        def pause(seconds):
            assert (seconds, r.tap.received) == (0.5, [])
            r.sim.panel_set("CH1", **{name: value})

        driver = r.app.drivers["gen"]
        driver.settle_s, driver.sleep = 0.5, pause
        found = await r.call("gen_output_on", **given)
        sent = [message for message in r.tap.received if "?" not in message]
        assert sent == ["C1:OUTP ON"] * (not why) and why in found.text
