"""Rigol's DG800 and DG900 generators over their simulator: what differs from the DG1000Z, on
that one's bench and with its log."""

import re
from functools import partial

import pytest
from dg1000z_log import DG1000ZLog

from beamfind.instruments.rigol_dg800 import RigolDG800
from beamfind.sim.rigol_dg800 import BURSTS, MODELS, SimRigolDG800
from tests.instruments import test_siglent_sdg as siglent
from tests.instruments.test_rigol_dg1000z import FIVE, FIVES, SOURCE, says, told
from tests.instruments.test_siglent_sdg_set import approved, of, sent, turned_on

pytestmark = pytest.mark.anyio
NAMED = re.compile(r"Rigol Technologies,DG[89]\d\d,([^,]+),([^,]+)")


class DG800Log(DG1000ZLog):
    named = NAMED

    def hides_more(self, state, told):
        return bool(self.sim.advanced) or DG1000ZLog.hides_more(state, told)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    own = {"BENCH": siglent.BENCH.replace("siglent_sdg", RigolDG800.model)}
    own |= {"SDGLog": DG800Log, "SimSiglentSDG": SimRigolDG800}
    for name, value in own.items():
        monkeypatch.setattr(siglent, name, value)
    return partial(siglent.sdg_rig, tmp_path, monkeypatch)


RAMPS = of(mode="MOD", mod_type="FM", fm_shape="NRAMP")
ANSWERS = [
    ({}, "nothing", "", {"output": "off", "polarity": "normal", "shape": "sine"}),
    ({}, ":OUTPut1?", "OF", {"output": "unknown"}),
    (of(inverted=True), "nothing", "", {"polarity": "inverted"}),
    (RAMPS, "nothing", "", {"fm_shape": "negative_ramp"}),
    # Two answers that don't name the same waveform, and one that names none.
    ({}, "1:FUNCtion?", "PULS", {"shape": None, "peaks": None}),
    ({}, "1:FUNCtion?", "sin ", {"shape": None, "advanced_waveform": None}),
    ({}, "1:FUNCtion:SEQuence?", "2", {"shape": None, "advanced_waveform": None}),
    ({}, "1:FUNCtion?", "SINC", {"shape": None, "peaks": None}),  # a stored one
    (of(harmonics=True), "1:FUNCtion?", "HARM", {"shape": "sine", "peaks": None}),
    (of(shape="ARB"), "1:FUNCtion?", "PRBS", {"advanced_waveform": True}),
    # One on the other channel, which is on this one as well.
    ({}, "2:APPLy?", '"PRBS,DEF,DEF,1.0E+00,DEF"', {"shape": None, "peaks": None}),
]


@pytest.mark.parametrize("panel,question,answer,known", ANSWERS)
async def test_the_switch_alone_says_off_and_both_names_have_to_agree(
    rig, panel, question, answer, known
):
    async with rig() as r:
        r.sim.panel_set("CH1", **panel)
        says(r, question, answer)
        one = (await r.call("gen_status")).data["channels"]["CH1"]
        assert {name: (one["settings"] | one)[name] for name in known} == known
        assert ":OUTPut1:MODE?" not in r.tap.received
        found = await r.call("command_query", instrument="gen", command=":OUTPut1?")
        assert not found.error and r.live()["CH1"] == one["output"], found.text


MOVES = [("coupled", {what}, f"({what} coupling)") for what in ("phase", "amplitude")]
MOVES += [("tracking", "INVERTED", "(tracking)")]
MOVES += [("triggers_both", True, "(trigger coupling)")]
MOVES += [
    ("advanced", which, "an advanced waveform") for which in ("SEQ", "PRBS", "RS232")
]
LOOSE = [("COUPling2:TRIgger", "2"), ("SOURce2:FUNCtion?", "?"), ("COUPling1?", "OFF")]


@pytest.mark.parametrize("name,value,said", MOVES + [(None, one, "") for one in LOOSE])
async def test_nothing_goes_out_while_a_channel_can_change_the_other(
    rig, name, value, said
):
    """An advanced waveform is always on both. A stop goes all the same."""
    async with rig() as r:
        await r.call("gen_configure", channel="CH2")  # its load
        given = await approved(r, "output_on", channels=["CH1"])
        await turned_on(r, "CH2")
        if name is None:
            says(r, *value)
            said = "couldn't read whether gen's channels depend on each other"
        else:
            r.sim.panel_track(value) if name == "tracking" else setattr(
                r.sim, name, value
            )
        sent(r)
        for tool, args in (
            ("gen_output_on", given),
            ("gen_configure", {"channel": "CH1", "phase": 1.0}),
            ("gen_configure", {"channel": "CH2", "phase": 1.0}),
        ):
            found = await r.call(tool, **args)
            assert found.error and said in found.text and not sent(r), found.text
        status = (await r.call("gen_status")).data
        assert said in str(status["notices"])
        if name == "advanced":
            assert {c["peaks"] for c in status["channels"].values()} == {None}
        found = await r.call("gen_output_off")
        assert found.data["outputs"] == {"CH1": "off", "CH2": "off"}


CH2 = 'CH2 = {{ high = 2.5, low = "none", load = 50 }}\n'


# Whether the option for CH2 is there, and whether the bench file has it.
@pytest.mark.parametrize("second,both", [(False, False), (True, False), (True, True)])
async def test_a_second_channel_counts_once_the_bench_file_has_it(
    rig, monkeypatch, second, both
):
    if not both:
        monkeypatch.setattr(siglent, "BENCH", siglent.BENCH.replace(CH2, ""))
    async with rig(model="DG811", second=second) as r:
        lacks = second and not both
        first = (await r.call("bench_safe")).data["units"]["gen"]["cannot_switch"]
        assert ("if Rigol's option" in str(first)) is not both  # not asked yet
        r.tap.received.clear()
        found = await r.call("gen_configure", channel="CH1", phase=1.0)
        asked = [m for m in r.tap.received if "COUPling" in m or "TRACK" in m]
        assert bool(asked) is both  # one channel by itself needs none of that
        assert found.error is lacks and bool(told(r)) is not lacks, found.text
        assert ("Give CH2 limits there as well" in found.text) is lacks
        if not lacks:
            await turned_on(r, "CH1")
        if both:
            await r.call("gen_configure", channel="CH2")
            await turned_on(r, "CH2")
        unit = (await r.call("bench_safe")).data["units"]["gen"]
        assert unit["outputs"] == dict.fromkeys(("CH1", "CH2")[: 1 + both], "off")
        assert ("CH2 of gen" in str(unit["cannot_switch"])) is lacks


HELD = [of(shape="PULSE", hold=hold) for hold in ("WIDT", "DUTY")]
QUICK, HALF = of(frequency=1e6), of(frequency=1e6, pulse_duty=50.0)
RAMPED = f"FUNCtion RAMP; BURSt ON; {SOURCE} MANUAL; BURSt:IDLE CENTER"
SETTINGS = [
    *((held, HALF, "FREQuency 1000000; PULSe:DCYCle 50") for held in HELD),
    *((held, QUICK | of(pulse_width=1e-7), "FREQuency 1000000; PULSe:WIDTh 0.0000001")
      for held in HELD),
    *((held, QUICK, "FREQuency 1000000") for held in HELD),
    (HELD[0], of(frequency=5e6, pulse_duty=95.0), "doesn't fit a period of 2e-07 s"),
    (HELD[0], of(pulse_leading=8e-9), "PULSe:TRANsition 0.000000008"),
    # Its edges fit the width that comes of the frequency.
    (HELD[1] | of(frequency=1e6, width=5e-7), of(frequency=1e3, pulse_leading=1e-6),
     "FREQuency 1000; PULSe:TRANsition 0.000001"),
    (HELD[1], of(frequency=1e6, pulse_leading=1e-6), "Only the frequency was set"),
    (of(frequency=5e7), of(shape="ramp", burst=True), RAMPED),
    ({}, FIVE | of(frequency=3e7),
     f"BURSt ON; {SOURCE} MANUAL; FREQuency 30000000; {FIVES} CENTER"),
    ({}, FIVE | of(frequency=3.1e7), "A burst's signal goes up to 30000000 Hz"),
    ({}, of(sweep=True, sweep_stop=1e8, amplitude=2.0),
     "SWEep:STATe ON; VOLTage 2; FREQuency:STOP 100000000"),
    (of(load=50), of(amplitude=0.001), "LOAD INF; The amplitude goes from 0.002"),
]  # fmt: skip


@pytest.mark.parametrize("panel,change,said", SETTINGS)
async def test_a_pulse_goes_by_its_frequency_first(rig, panel, change, said):
    """Whichever of its width and its duty cycle it keeps, since it can't be asked."""
    async with rig(model="DG992") as r:
        r.sim.panel_set("CH1", **panel)
        found = await r.call("gen_configure", channel="CH1", **change)
        if found.error:
            assert said.split("; ")[-1] in found.text, found.text
            return
        assert told(r) == said and found.data["unexpected"] == [], found.text
        read = found.data["after"]["settings"]
        near = {n: v if isinstance(v, str) else pytest.approx(v, rel=1e-6)
                for n, v in change.items()}  # fmt: skip
        assert {n: read[n] for n in change} == near


LIVE = [
    (of(width=1e-5), of(frequency=1e4), "FREQuency 10000"),
    (of(width=5e-4), of(frequency=1e4), "Turn CH1 off for that."),
    (of(width=2e-8), of(frequency=1e5), "Turn CH1 off for that."),
    (
        of(width=1e-5),
        of(frequency=1e4, pulse_duty=50.0),
        "Give the frequency by itself",
    ),
    (of(width=1e-5), of(pulse_duty=50.0), "PULSe:DCYCle 50"),
]


@pytest.mark.parametrize("panel,change,said", LIVE)
async def test_a_live_pulse_fits_whatever_it_keeps(rig, panel, change, said):
    async with rig() as r:
        r.sim.panel_set("CH1", shape="PULSE", **panel)
        await turned_on(r, "CH1")
        found = await r.call("gen_configure", channel="CH1", **change)
        assert (said in found.text) if found.error else (told(r) == said), found.text


@pytest.mark.parametrize("model", MODELS)
async def test_each_model_goes_to_its_highest_frequency_and_levels(
    rig, monkeypatch, model
):
    """By either form of its firmware, and with a prompt that says what to leave alone."""
    old = 'CH1 = {{ high = 5.0, low = -5.0, load = "high_z" }}'
    new = siglent.BENCH.replace(
        old, 'CH1 = {{ high = "none", low = "none", load = 50 }}'
    )
    single = model.endswith("1")
    monkeypatch.setattr(siglent, "BENCH", new.replace(CH2, "") if single else new)
    async with rig(model=model) as r:
        says(r, "*IDN?", f"Rigol Technologies,{model},1234567,01.00.01")
        for shape in ("square", "ramp", "sine"):
            top = MODELS[model].top(shape.upper())
            most = 10.0 / (1 + (top > 10e6)) / (1 + (top > 30e6))
            most = 1.0 if top > 60e6 else most
            fits = of(shape=shape, frequency=top, amplitude=most)
            found = await r.call("gen_configure", channel="CH1", **fits)
            assert not found.error and found.data["unexpected"] == [], found.text
            sent(r)
            for past in (of(frequency=top * 1.001), of(amplitude=most * 1.01)):
                found = await r.call("gen_configure", channel="CH1", **past)
                assert found.error and not sent(r), found.text
        least = await r.call("gen_configure", channel="CH1", amplitude=0.001)
        assert not least.error, least.text
        given = await approved(r, "output_on", channels=["CH1"])
        assert "Leave both channels' waveforms alone" in given["notes"][-1]
        assert not (await r.call("gen_output_on", **given)).error
        change = of(frequency=min(top, BURSTS[model]) * 0.99)
        found = await r.call("gen_configure", channel="CH1", **change)
        assert found.error is (top > 30e6 >= change["frequency"]), found.text


@pytest.mark.parametrize("stop", ["gen_output_off", "bench_safe"])
@pytest.mark.parametrize("before", ["", "waveform", "advanced"])
async def test_a_stop_sends_its_offs_first(rig, stop, before):
    async with rig(port="usb") as r:
        for channel in r.sim.channels.values():
            channel.on = True
        r.sim.advanced = "PRBS" if before == "advanced" else None
        r.tap.received.clear()
        if before == "waveform":
            r.sim.handle(b":SOUR1:FUNC SQU")
        found = await r.call(stop)
        assert r.tap.received[:2] == [":OUTPut1 OFF", ":OUTPut2 OFF"]
        assert r.live() == siglent.said_of(found) == {"CH1": "off", "CH2": "off"}
