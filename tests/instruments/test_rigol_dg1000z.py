"""Rigol's DG1000Z generators over their simulator, on the Siglent's bench. The generator
check judges every test, each channel by a log in its own words (``dg1000z_log``)."""

import re
from functools import partial

import pytest
from dg1000z_log import DG1000ZLog

from beamfind.instruments.rigol_dg1000z import RigolDG1000Z
from beamfind.sim.rigol_dg1000z import MODELS, SimRigolDG1000Z
from tests.instruments import test_siglent_sdg as siglent
from tests.instruments.test_siglent_sdg_set import approved, of, sent, turned_on

pytestmark = pytest.mark.anyio
LEVELS, WAVE = {"low": -2.5, "high": 2.5}, b":SOUR1:FUNC SQU"


@pytest.fixture
def rig(tmp_path, monkeypatch):
    own = {"BENCH": siglent.BENCH.replace("siglent_sdg", RigolDG1000Z.model)}
    own |= {"SDGLog": DG1000ZLog, "SimSiglentSDG": SimRigolDG1000Z}
    for name, value in own.items():
        monkeypatch.setattr(siglent, name, value)
    return partial(siglent.sdg_rig, tmp_path, monkeypatch)


DC = {"shape": "dc", "nominal_peaks": {"low": 1.0, "high": 1.0}}
CUT = {"shape": None, "amplitude": None, "peaks": None}
ANSWERS = [
    (":OUTPut1?", "OF", {"output": "unknown"}),
    (":OUTPut1?", "ON", {"output": "on", "nominal_peaks": LEVELS}),
    (":OUTPut1:MODE?", "GATED", {"output": "unknown", "gated": True}),
    (":OUTPut1:MODE?", "NORM", {"output": "unknown", "gated": None}),
    (":OUTPut1:LOAD?", "5.0", {"output": "off", "load": None, "peaks": None}),
    (":OUTPut1:LOAD?", "9.9e+37", {"load": "high_z"}),  # not as many digits
    (":OUTPut1:LOAD?", "1.000000E+0", {"load": None}),  # cut, or it would be 1 ohm
    (":OUTPut1:POLarity?", "INV", {"polarity": "inverted"}),
    (":OUTPut1:POLarity?", "NORM", {"polarity": "normal"}),
    (":SOURce1:APPLy?", '"DC,DEF,DEF,1.0000000E+00,DEF"', DC),
    (":SOURce1:APPLy?", '"DC,DEF,DEF,1.00000E+00,DEF"', CUT),  # a digit got lost
    (":SOURce1:VOLTage:HIGH?", "2.50000E+00", {"high": None}),
    (":SOURce1:VOLTage:UNIT?", "VRMS", {"unit": "Vrms", "peaks": None}),
    (":SOURce1:APPLy?", '"DC,DEF,DEF,1.000000E+00"', DC),  # an owner's
    (":SOURce1:APPLy?", '"DC,DEF,DEF,1.000000E+00,DEF"', DC),
    (":SOURce1:APPLy?", '"SIN,1.000000E+03,5.000000E+00,1.000000E+00"', CUT),
    (":SOURce1:APPLy?", '"DC,DEF,DEF,1.000000E+00,DEF', CUT),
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
        # The switch alone would call a gated output off, so nobody asks it alone.
        found = await r.call("command_query", instrument="gen", command=":OUTPut1?")
        assert found.error and "gen_status asks for both" in found.text, found.text


PAST = [("harmonics", True, "harmonics are on"), ("summed", True, "is added on top")]
PAST += [("mode", "MOD", " is on")]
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
        assert (one["nominal_peaks"], len(notices)) == (
            LEVELS if coupled else None,
            coupled,
        )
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


@pytest.mark.parametrize("stop", ["gen_output_off", "bench_safe"])
@pytest.mark.parametrize("then", ["", "it's lost at first", "the mode is unclear"])
async def test_a_stop_is_over_once_only_the_mode_keeps_an_output_unknown(
    rig, stop, then
):
    """It would go on for good, and keep the other output from being turned on."""
    async with rig() as r:
        r.sim.channels["CH1"].gated = True
        await r.call("gen_configure", channel="CH2")
        if then == "it's lost at first":
            r.reached(False)
            assert (await r.call("gen_status")).error
        elif then == "the mode is unclear":
            r.tap.rewrite = lambda sent: (
                (lambda reply: b"?\n") if ":MODE?" in sent else None
            )
        found = await r.call(stop)
        assert ("goes on trying" in f"{found.text}{found.data}") is bool(then)
        await r.wait(0)  # for a try that's under way
        r.reached(True)
        await r.wait(11)
        assert bool(r.timer.stopping()) is (then == "the mode is unclear")
        r.tap.rewrite = None
        await r.wait(11)
        seen = await r.call("gen_preview_output_on", channels=["CH2"])
        assert seen.data["arguments"] and r.live() == {"CH1": "unknown", "CH2": "off"}


MOVED = [("amplitude", 4.2, "expect must be"), ("on", True, "CH1 is on")]
MOVED += [("load", 50, "declared load"), ("combined", True, "depend on each other")]
MOVED += [("phase", 0, "")]


@pytest.mark.parametrize("name,value,why", MOVED)
async def test_a_turn_ons_pause_comes_first(tmp_path, monkeypatch, name, value, why):
    """On the Siglent, which asks for no pause itself."""
    async with siglent.sdg_rig(tmp_path, monkeypatch) as r:
        wide = {"CH1": {"high": 2.2, "low": -2.2}}
        given = await approved(r, "output_on", channels=["CH1"], envelope=wide)
        r.tap.received.clear()

        def pause(seconds):
            assert (seconds, r.tap.received) == (0.5, [])
            r.sim.panel_set("CH1", **{name: value})

        driver = r.app.drivers["gen"]
        driver.settle_s, driver.sleep = 0.5, pause
        found = await r.call("gen_output_on", **given)
        sent = [message for message in r.tap.received if "?" not in message]
        assert sent == ["C1:OUTP ON"] * (not why) and why in found.text


def told(r):
    """What was set since the last look, each without its channel."""
    return "; ".join(re.sub(r":[A-Z]+[a-z]+\d:?", "", one).strip() for one in sent(r))


ALIGN = (
    "Between CH1 and CH2 this phase is only certain once somebody presses Align Phase at"
    " the generator."
)


def says(r, part, answer):
    """The generator, to each question with that in it."""
    r.tap.rewrite = lambda asked: (
        (lambda data: answer.encode() + b"\n") if part in asked else None
    )


def put(r, panel):
    """What somebody set at the panel, and what the generator says with it."""
    says(r, *panel.get("says", ("nothing", "")))
    r.sim.panel_set("CH1", **{n: v for n, v in panel.items() if n != "says"})


FAST, PULSE = of(frequency=25e6, amplitude=10.0), of(shape="pulse", frequency=1e6)
WIDE, KEPT = of(shape="PULSE", hold="WIDT"), "PULSe:WIDTh 0.0000001"
SWEPT, OUTSIDE = of(mode="SWE"), of(sweep_source="EXT")
QUICK = of(sweep_stop=2e7, amplitude=10.0)
LEFT = of(sweep_hold=1.0, sweep_start_hold=2.0, sweep_return=500.0)
ONCE = of(sweep=True, sweep_start=5e3, sweep_stop=20.0, sweep_time=0.5)
ONCE |= of(sweep_spacing="logarithmic", sweep_mode="manual")
FIVE, SOURCE = of(burst=True, burst_cycles=5), "BURSt:TRIGger:SOURce"
FIVES = "BURSt:NCYCles 5; BURSt:IDLE"
TEN = of(mode="BURS", burst_cycles=10, burst_period=0.02)
GATED = of(burst_mode="GAT", burst_source="EXT")
LATE, TIMED = of(burst_delay=100.0, burst_phase=90.0), of(trigger_source="timer")
AGAINS = f"FUNCtion SQUARE; BURSt ON; BURSt:MODE TRIGGERED; {SOURCE} MANUAL;"
AGAINS += f" BURSt:TDELay 0; BURSt:PHASe 0; {SOURCE} INTERNAL; BURSt:IDLE BOTTOM"
MOST = of(frequency=1e6, burst_cycles=500_000, trigger_timer=0.500002)
MOSTS = "BURSt:INTernal:PERiod 0.500002; FREQuency 1000000; BURSt:NCYCles 500000"
RADIO = of(mode="MOD", mod_type="FM", frequency=1e4, fm_deviation=5e3, fm_frequency=1e3)
VARY = of(fm=True, fm_shape="ramp", fm_deviation=200.0, fm_frequency=50.0)
VARIES = "FM:STATe ON; FM:INTernal:FUNCtion RAMP; FM 200; FM:INTernal:FREQuency 50"
NOISY = of(fm_source="EXT", fm_shape="NOIS")
NOISYS = "FM:STATe ON; FM:SOURce INTERNAL; FM:INTernal:FUNCtion SINUSOID"
ONCES = "FREQuency:STARt 5000; FREQuency:STOP 20; SWEep:TRIGger:SOURce MANUAL;"
ONCES += " SWEep:SPACing LOGARITHMIC; SWEep:TIME 0.5"
ON, WAITS = "SWEep:STATe ON", "SWEep:HTIMe:STARt 0; SWEep:HTIMe 0; SWEep:RTIMe 0"
SETTINGS = [
    ({}, of(amplitude=20.0), "VOLTage 20"),
    ({}, of(amplitude=12.345), "VOLTage 12.345"),  # it holds four digits
    ({}, of(frequency=1234567.89), "FREQuency 1234567.89"),  # and shows seven
    ({}, of(shape="dc", offset=5.0), "FUNCtion DC; VOLTage:OFFSet 5"),
    ({}, of(high=3.3, low=0.0), "VOLTage:HIGH 3.3; VOLTage:LOW 0"),
    ({}, FAST | of(offset=5.0), "VOLTage:OFFSet 5; VOLTage 10; FREQuency 25000000"),
    (FAST, of(frequency=1e3, amplitude=20.0), "FREQuency 1000; VOLTage 20"),
    (FAST, of(high=6.6, low=0.0), "VOLTage:LOW 0; VOLTage:HIGH 6.6"),
    (FAST, of(high=0.0, low=-6.6), "VOLTage:HIGH 0; VOLTage:LOW -6.6"),
    (FAST, of(high=10.0, low=6.0), "would be 15 V apart, and the most here is 10 Vpp"),
    # Rounded up, this amplitude leaves less for the offset, which then turns positive.
    ({}, of(amplitude=12.346, offset=-3.827), "VOLTage:OFFSet -3.827; VOLTage 12.346"),
    (FAST, of(offset=5.1), "±10 V at High Z above 10 MHz, not 10.1 V"),
    (of(amplitude=2.0, offset=-8.0), of(amplitude=10.0), "±10 V at High Z, not 13 V"),
    (of(amplitude=2.0, offset=-8.0), of(amplitude=10.0, offset=0.0),
     "VOLTage:OFFSet 0; VOLTage 10"),
    (of(load=50, unit="VRMS"), of(amplitude=20.0), "LOAD INF; VOLTage:UNIT VPP; VOLTage 20"),
    ({}, PULSE | of(pulse_width=1e-7), f"FUNCtion PULSE; FREQuency 1000000; {KEPT}"),
    (WIDE, of(frequency=1e6, pulse_width=1e-7), f"{KEPT}; FREQuency 1000000"),
    (of(shape="PULSE"), of(frequency=1e4), "FREQuency 10000"),
    (WIDE, of(frequency=1e4), "A pulse 0.0005 s wide doesn't fit a period of 0.0001 s"),
    (WIDE | of(frequency=5e6, width=8e-8, rise=5e-8, fall=5e-8), of(frequency=1e7),
     "the gap behind it 3.2e-08 s. Give a pulse_width that fits."),
    ({}, of(pulse_hold="width"), "the one that's highlighted there stays"),
    (of(held=True), of(phase=1.0), "Set it to Auto under Utility > Channel Set"),
    (of(gated=True), of(phase=1.0), "Set the mode to Normal under Utility"),
    (of(inverted=True), of(amplitude=2.0), "VOLTage 2"),
    # What's left of an offset after a high of 0.1 V and a low of -0.1 V.
    (of(amplitude=0.2, offset=4.16334e-17), of(polarity="inverted", phase=1.0),
     "PHASe 57.2958; POLarity INVERTED"),
    (of(inverted=True), of(offset=1.0), "since nobody has checked where it goes"),
    (of(says=("POL", "INVERT")), of(offset=1.0), "since the polarity couldn't be read"),
    (of(says=("POL", "INVERT")), of(shape="dc"), "since the polarity couldn't be read"),
    (of(says=("POL", "INVERT")), of(amplitude=3.0), "VOLTage 3"),
    (of(says=("ERR", ' 0, "No error" ')), of(phase=1.0), "PHASe 57.2958"),
    (of(shape="PULSE", says=("DCYC", "HALF")), of(frequency=1e4), "read pulse_duty, so"),
    ({}, ONCE, f"{ON}; {ONCES}"),
    (OUTSIDE | LEFT, of(sweep=True), f"{ON}; SWEep:TRIGger:SOURce INTERNAL; {WAITS}"),
    # What the status shows of one that's on stays, and what it doesn't goes.
    (SWEPT | LEFT | of(sweep_source="MAN"), of(sweep=True), f"{ON}; {WAITS}"),
    (SWEPT | QUICK, of(shape="square", amplitude=20.0),
     "SWEep:STATe OFF; FUNCtion SQUARE; VOLTage 20"),
    (SWEPT | of(amplitude=20.0), QUICK, "VOLTage 10; FREQuency:STOP 20000000"),
    (SWEPT | QUICK, of(high=10.0, low=6.0), "would be 15 V apart, and the most here is 10"),
    (SWEPT | of(amplitude=15.0), of(sweep_start=2e7), "to 10 Vpp at High Z above 10 MHz"),
    (SWEPT | OUTSIDE, of(phase=1.0), "starts. Turn it off with the generator's Sweep key."),
    (SWEPT | of(says=("TRIGger:SOURce", "BUS")), of(phase=1.0), "sweep couldn't be read"),
    (SWEPT | of(says=("SWEep:TIME", "1")), of(phase=1.0), "PHASe 57.2958"),
    # The plain frequency from before counts once the sweep is off.
    (SWEPT | of(frequency=2e7, amplitude=10.0), of(sweep=False, high=6.0, low=0.0),
     "SWEep:STATe OFF; VOLTage:LOW 0; VOLTage:HIGH 6"),
    (of(says=("VOLTage:LOW", "-2.50000E+00")), of(sweep=True, high=2.0),
     f"{ON}; VOLTage:HIGH 2"),  # a level that wasn't read hasn't changed
    ({}, FIVE, f"BURSt ON; {SOURCE} MANUAL; {FIVES} CENTER"),
    (GATED | LATE, of(burst=True, shape="square") | TIMED, AGAINS),
    # It waits at the end that's nearer to 0 V, by the levels that it gets.
    (of(shape="SQUARE"), FIVE | of(high=0.0, low=-5.0),
     f"BURSt ON; {SOURCE} MANUAL; VOLTage:LOW -5; VOLTage:HIGH 0; {FIVES} TOP"),
    (TEN | LATE, of(burst_cycles=2, burst_idle="low"), "BURSt:NCYCles 2; BURSt:IDLE BOTTOM"),
    # The timer fits the cycles at every step.
    (TEN, MOST, MOSTS),
    (TEN | of(frequency=1e6, burst_cycles=500_000, burst_period=0.6),
     of(frequency=1e3, burst_cycles=5, trigger_timer=0.0051),
     "BURSt:NCYCles 5; FREQuency 1000; BURSt:INTernal:PERiod 0.0051"),
    (TEN, of(trigger_timer=0.0100015), "at least 0.01001 s, not 0.0100015 s"),
    (TEN, of(burst_cycles=500_001), "at most 500000 cycles, not 500001. Give fewer, or"),
    (TEN | of(burst_source="MAN", burst_cycles=10**6), TIMED, "cycles, not 1000000."),
    (TEN, of(shape="ramp"), "BURSt OFF; FUNCtion RAMP"),
    (TEN | GATED, of(offset=1.0), "gate is open. Turn it off with the generator's Burst key."),
    (TEN | of(burst_mode="INF", burst_source="MAN"), of(offset=1.0), "a burst is on that never"),
    (TEN | OUTSIDE | of(burst_source="EXT"), of(offset=1.0), "the rear panel starts. Turn"),
    (TEN | of(says=("BURSt:MODE", "NCYC")), of(offset=1.0), "burst couldn't be read"),
    (TEN | of(says=("BURSt:IDLE", "BOT")), of(burst_cycles=2), "BURSt:NCYCles 2"),
    ({}, of(burst_idle="low"), "Give burst=True with burst_idle, since the burst is off"),
    ({}, VARY, VARIES),
    (NOISY, of(fm=True), NOISYS),
    # An OFF for a mode that's off could end the one that just came on.
    ({}, of(sweep=False, burst=False, fm=True), "FM:STATe ON"),
    # The deviation is no more than the frequency at every step.
    (RADIO, of(frequency=2e3, fm_deviation=1e3), "FM 1000; FREQuency 2000"),
    (RADIO, of(fm_deviation=15e3, frequency=2e4), "FREQuency 20000; FM 15000"),
    (RADIO, of(fm_frequency=5e4), "FM:INTernal:FREQuency 50000"),  # above the signal's
    (RADIO | of(frequency=9e6, amplitude=15.0), of(fm_deviation=2e6), "above 10 MHz, not 15"),
    (RADIO, of(fm=False, frequency=9.0), "MOD OFF; FREQuency 9"),
    (RADIO, of(shape="square"), "MOD OFF; FUNCtion SQUARE"),
    # Only FM by its inner source is worked out, and only if its deviation was read.
    *((RADIO | kind, of(offset=1.0), "and AM may go past the levels that are shown. Turn it off")
      for kind in (of(mod_type="AM"), of(mod_type="PSK"), of(says=("MOD:TYPe", "2FSK")),
                   of(fm_source="EXT"), of(says=(":FM?", "5E+3")))),
    (RADIO | of(says=("FM:INTernal:FREQ", "1KHZ")), of(fm_deviation=100.0), "FM 100"),
    ({}, of(am=True), "can't set am on this generator. It leaves other modulation and noise"),
]  # fmt: skip


@pytest.mark.parametrize("panel,change,said", SETTINGS)
async def test_settings_go_out_in_an_order_that_cuts_nothing(rig, panel, change, said):
    async with rig() as r:
        put(r, panel)
        before = vars(r.sim.channels["CH1"]).copy()
        found = await r.call("gen_configure", channel="CH1", **change)
        if found.error:
            assert said in found.text and told(r) == "", found.text
            assert vars(r.sim.channels["CH1"]) == before
        else:
            assert told(r) == said and found.data["unexpected"] == [], found.text
            assert "e-17" not in found.text, found.text
            assert (ALIGN in found.data["notes"]) is ("phase" in change), found.text
            read = found.data["after"]["settings"]
            near = {n: v if type(v) is str else pytest.approx(v, rel=1e-3)
                    for n, v in change.items()}  # fmt: skip
            wrong = [n for n, value in near.items() if read[n] != value]
            notes = [n for n in found.data["notes"] if "a later setting moved it" in n]
            assert wrong == [note.split()[0] for note in notes], found.text
        assert not [e for e in r.sim.log if e.kind in ("lost", "unheard")]


TOPS = [*((model, 50) for model in MODELS), *(("DG1062Z", n) for n in (75, 600, 1))]


@pytest.mark.parametrize("model,ohms", TOPS)
async def test_each_waveform_goes_to_its_highest_frequency_and_levels(
    rig, monkeypatch, model, ohms
):
    old, part = 'high = 2.5, low = "none", load = 50', ohms / (ohms + 50)
    new = siglent.BENCH.replace(old, f'high = "none", low = "none", load = {ohms}')
    monkeypatch.setattr(siglent, "BENCH", new)
    narrow = of(pulse_duty=40.0, pulse_leading=1e-8, pulse_trailing=1e-8)
    async with rig(model=model) as r:
        for shape in ("sine", "square", "ramp", "pulse"):
            top = MODELS[model].top(shape.upper())
            most = 20.0 * part / (1 + (top > 10e6)) / (1 + (top > 30e6))
            most = int(most * 1000) / 1000  # none that it would round up
            fits = of(shape=shape, frequency=top, amplitude=most)
            fits |= narrow if shape == "pulse" else {}
            found = await r.call("gen_configure", channel="CH2", **fits)
            assert not found.error and found.data["unexpected"] == [], found.text
            sent(r)
            for past in (of(frequency=top * 1.001), of(amplitude=most * 1.01)):
                found = await r.call("gen_configure", channel="CH2", **past)
                assert found.error and not sent(r), found.text
        for highest in (
            of(shape="sine", frequency=1e3, amplitude=20.0 * part),
            of(shape="dc", offset=-10.0 * part),
        ):
            found = await r.call("gen_configure", channel="CH2", **highest)
            assert not found.error, found.text
            for held in ({}, of(amplitude=20.0, dc=-10.0)):  # which it needn't round
                r.sim.panel_set("CH2", **held)
                await turned_on(r, "CH2")
                await r.call("gen_output_off")


JUMPS = "once to -10 V on the way to -5 V. Turn CH1 off, set it, and turn it on again,"
JUMPS += " or leave that out to change the rest."
LIVE = [
    *((name, {}, {name: 0.5}, JUMPS) for name in ("amplitude", "offset", "high", "low")),
    ("DC", of(shape="DC", dc=1.0), of(offset=0.5), JUMPS),
    ("shape", {}, of(shape="square", phase=1.0), "Turn CH1 off to change its shape"),
    ("polarity", {}, of(polarity="inverted"), "Turn CH1 off to change its polarity"),
    ("sine", {}, of(frequency=1e7, phase=1.0), "FREQuency 10000000; PHASe 57.2958"),
    ("step", {}, of(frequency=1.1e7), "Going past 10 MHz can make this generator's output"),
    ("held duty", of(shape="PULSE"), of(frequency=1e6, pulse_duty=30.0),
     "PULSe:DCYCle 30; FREQuency 1000000"),
    ("short", of(shape="PULSE", width=1e-7), of(frequency=1e4),
     "Give a pulse_duty that fits."),
    ("as told", of(shape="PULSE", width=1e-7), of(frequency=1e4, pulse_duty=0.1),
     "PULSe:DCYCle 0.1; FREQuency 10000"),
    ("held width", WIDE, of(frequency=1e6, pulse_duty=30.0), "Give pulse_width in place"),
    ("too short", of(shape="PULSE"), of(frequency=1e6, pulse_width=5e-8),
     "Give pulse_duty in place of pulse_width, or turn CH1 off first."),
    ("not held", of(shape="PULSE"), of(frequency=2e3, pulse_width=1e-4),
     "pulse_width reads 5e-05 now, not 0.0001: a later setting moved it. Nothing more"),
    ("swept", SWEPT, of(sweep_stop=1e7, sweep_time=2.0),
     "FREQuency:STOP 10000000; SWEep:TIME 2"),
    ("to a step", SWEPT, of(sweep_start=1.1e7), "Going past 10 MHz can make this"),
    ("over it", SWEPT | of(sweep_start=1.2e7, sweep_stop=2e7),
     of(sweep_start=1e3, sweep_stop=2e3), "Going past 10 MHz can make this"),
    ("past it as before", SWEPT | QUICK, of(sweep_stop=1.5e7), "FREQuency:STOP 15000000"),
    ("sweep", {}, of(sweep=True), "Turn CH1 off to change its sweep"),
    ("source", SWEPT, of(sweep_mode="manual"), "Turn CH1 off to change its sweep_mode"),
    ("bursts", TEN, of(burst_cycles=2, trigger_timer=0.003),
     "BURSt:NCYCles 2; BURSt:INTernal:PERiod 0.003"),
    ("burst", {}, FIVE, "Turn CH1 off to change its burst"),
    ("starts", TEN, of(trigger_source="manual"), "Turn CH1 off to change its trigger_source"),
    ("waits", TEN, of(burst_idle="high"), "Turn CH1 off to change its burst_idle"),
    ("varied", RADIO, of(fm_deviation=6e3, fm_frequency=900.0),
     "FM:INTernal:FREQuency 900; FM 6000"),
    ("up to a step", RADIO | of(frequency=9.9e6), of(fm_deviation=2e5), "Going past 10 MHz"),
    ("FM", {}, of(fm=True), "Turn CH1 off to change its fm"),
    ("its shape", RADIO, of(fm_shape="square"), "Turn CH1 off to change its fm_shape"),
]  # fmt: skip


@pytest.mark.parametrize("name,panel,change,said", LIVE)
async def test_no_level_goes_out_while_it_is_on(rig, name, panel, change, said):
    async with rig() as r:
        r.sim.panel_set("CH1", **panel)
        await turned_on(r, "CH1")
        if name == "not held":  # if it doesn't keep what's highlighted after all
            r.tap.rewrite = lambda q: (lambda _: b"WIDT\n") if "HOLD" in q else None
        found = await r.call("gen_configure", channel="CH1", **change)
        assert (said in found.text) if found.error else (told(r) == said), found.text
        if name == "not held":
            return
        assert not sent(r)
        given = await r.call("gen_preview_set_live", channel="CH1", change=change)
        assert (said in given.text) is (given.data["arguments"] is None), given.text
        for how, why in (
            (of(load=50), "for another load"),
            (of(gated=True), "is Gated"),
        ):
            r.sim.panel_set("CH1", **how)  # not even what restores the levels' display
            for more in ({}, of(phase=0.5)):
                found = await r.call("gen_configure", channel="CH1", **more)
                assert why in found.text and not sent(r), found.text


CAVEAT = "A PA1011 amplifier on this output could give ten times these levels"
FOUND = [of(gated=True), of(held=True), of(summed=True), of(harmonics=True)]
FOUND += [of(mode="MOD"), of(unit="VRMS"), of(load=75), of(tracking="INVERTED")]
FOUND += [of(inverted=True, offset=0.1), of(coupled={"phase"}), of(frequency=5e3)]
FOUND += [of(says=("1:POL", "INVERT"))]
FOUND += [of(amplitude=4.0), SWEPT | OUTSIDE, TEN | GATED, RADIO | NOISY, None]


@pytest.mark.parametrize("pause", [False, True])
@pytest.mark.parametrize("found", FOUND, ids=str)
async def test_a_turn_on_goes_by_what_holds_after_its_pause(rig, found, pause):
    async with rig() as r:
        for name, volts in (("CH1", 9.0), ("CH2", 4.5)):  # both 9 Vpp when open
            signal = of(amplitude=volts, offset=0.2, shape="square")
            await r.call("gen_configure", channel=name, **signal)
        given = await approved(r, "output_on", timer_s=60)
        assert CAVEAT in given["notes"][-1] and "levels, freq" not in str(given)
        await r.call("gen_configure", channel="CH2", phase=0.0)  # right before it

        def change(seconds=0.5):
            r.clock.sleep(seconds)
            if found and found.keys() & {"tracking", "coupled"}:
                vars(r.sim).update(found)
            elif found and "says" in found:
                says(r, *found["says"])
            elif found:
                r.sim.panel_set("CH1", **found)

        if pause:
            r.app.drivers["gen"].sleep = change
        else:
            change(0)
        sent(r)
        answer = await r.call("gen_output_on", **given)
        r.app.drivers["gen"].sleep = r.clock.sleep
        assert answer.error is (found is not None), answer.text
        assert told(r) == ("" if found else "ON; ON")
        if found and not found.keys() & {"frequency", "amplitude"}:
            again = await r.call("gen_preview_output_on")
            assert again.data["arguments"] is None and again.data["blocked"], again.text
        await r.wait(60)
        assert not any(channel.on for channel in r.sim.channels.values())


BOTH = of(sweep=True, sweep_start=4e7, sweep_stop=1e3, sweep_mode="manual")
UPTO = of(sweep=True, sweep_stop=1e7, sweep_mode="manual")
ITS = "sine, sweep {} on request{}, 5 Vpp, offset 0 V: peaks −2.5 V to +2.5 V at High Z"
PASSES = "On its way CH1 passes 10 MHz and 30 MHz, where this generator's output may"
PASSES += " jump for a moment."
VARIED = "sine 10.0001 MHz, FM 200 Hz at 50 Hz (ramp), 5 Vpp, offset 0 V: peaks −2.5 V"
VARIED += " to +2.5 V at High Z"
IGNORED = "CH1 is off, and this generator does nothing with a trigger then."
CLOCK = of(shape="pulse", frequency=1e4, high=3.3, low=0.0, pulse_duty=50.0) | FIVE
CLOCKS = "pulse 10 kHz, 5 cycles on request, 3.3 Vpp, offset 1.65 V: peaks +0 V to"
CLOCKS += " +3.3 V at High Z"
WAVE_AT = "sine 1 kHz, 5 cycles on request, 5 Vpp, offset −1 V: peaks −3.5 V to +1.5 V"
WAVE_AT += " at High Z"
STRAIGHT = WAVE_AT.replace("−1 V: peaks −3.5 V to +1", "0 V: peaks −2.5 V to +2")
WAITS_AT = "By Rigol's guide, CH1 stands still at {} V between bursts."
ANY = "Between bursts CH1 stands still at one level of its signal, which can be its highest."
MODES = [
    (BOTH, {}, ITS.format("40 MHz to 1 kHz in 1 s", ", down"), PASSES),
    (UPTO, {}, ITS.format("100 Hz to 10 MHz in 1 s", ""), None),
    (VARY | of(frequency=10000100.0), {}, VARIED, PASSES.replace(" and 30 MHz", "")),
    (CLOCK, {}, CLOCKS, WAITS_AT.format("0")),
    (CLOCK | of(burst_idle="high"), {}, CLOCKS, WAITS_AT.format("3.3")),
    (FIVE | of(offset=-1.0), {}, WAVE_AT, WAITS_AT.format("−1")),
    # Set at the panel, or turned over, which the guide doesn't say more of.
    (CLOCK, of(burst_idle="FPT"), CLOCKS, ANY),
    # The voltage goes by what the peaks go by, not by an answer of its own.
    (CLOCK, of(says=("VOLTage:LOW", "3.300000E+00")), CLOCKS, WAITS_AT.format("0")),
    (FIVE | of(polarity="inverted"), {}, STRAIGHT, ANY),
]
OF = {  # each mode's header, what may change with it, and such a change
    "sweep": ("SWEep", "phase, symmetry and sweep", of(sweep_time=2.0)),
    "burst": ("BURSt", "frequency, symmetry, burst and pulse", of(burst_cycles=4)),
    "fm": (None, "frequency, phase, symmetry and FM", of(fm_deviation=100.0)),
}
LINES = "On its way", "By Rigol's guide", "Between bursts"


@pytest.mark.parametrize("asked,panel,words,line", MODES)
async def test_a_mode_is_approved_in_words_and_sent_on_request(
    rig, asked, panel, words, line
):
    async with rig(model="DG1062Z") as r:
        [mode] = asked.keys() & OF.keys()
        header, mine, change = OF[mode]
        found = await r.call("gen_trigger", channel="CH1")
        assert "CH1 has no sweep or burst that waits for a trigger." in found.text
        assert not sent(r)
        found = await r.call("gen_configure", channel="CH1", **asked)
        assert panel or header != "BURSt" or line in found.data["notes"], found.text
        if header == "BURSt":  # a level that wasn't read stops nothing here
            cut = found.data["after"]["settings"] | of(amplitude=None)
            assert r.app.drivers["gen"].rests("CH1", cut) == ANY
        put(r, panel)
        found = await r.call("gen_trigger", channel="CH1")
        assert IGNORED in found.text or not header, found.text
        given = await approved(r, "output_on", channels=["CH1"])
        assert given["expect"]["CH1"] == words
        assert f"High Z, {mine} settings may change without" in given["notes"][1]
        found = await r.call("gen_output_on", **given)
        live = await approved(r, "set_live", channel="CH1", change=change)
        for notes in (given["notes"], found.data["notes"], live["notes"]):
            assert [n for n in notes if n.startswith(LINES)] == [line] * bool(line)
        sent(r)
        found = await r.call("gen_trigger", channel="CH1")
        assert found.error is (not header) and IGNORED not in found.text, found.text
        assert sent(r) == [f":SOURce1:{header}:TRIGger"] * bool(header)
        ran = [(ch.sweeps, ch.bursts) for ch in r.sim.channels.values()]
        assert ran == [(header == "SWEep", header == "BURSt"), (0, 0)]


@pytest.mark.parametrize("live", [False, True])
async def test_firmware_that_cant_say_where_a_burst_waits_can_be_turned_off(rig, live):
    """Without an answer the connection is lost, and that's told with a way out."""
    async with rig() as r:
        r.sim.knows_idle = False
        if live:
            await turned_on(r, "CH1")
            r.sim.panel_set("CH1", mode="BURS")
            found = await r.call("gen_status")
        else:
            found = await r.call("gen_configure", channel="CH1", **FIVE)
        assert found.error, found.text
        assert "Turn the burst off at the generator, then use gen_output" in found.text
        found = await r.call("gen_output_off")
        assert found.data["outputs"] == {"CH1": "off", "CH2": "off"}, found.text
        r.sim.panel_set("CH1", mode=None)
        assert not (await r.call("gen_output_off")).error
        assert not (await r.call("gen_status")).error


UNDONE = " did not read back as requested."
LOST = [
    (LATE, of(burst=True), "TDELay 0", f"burst_delay{UNDONE}"),
    (LEFT, of(sweep=True), "RTIMe 0", f"sweep_return{UNDONE}"),
    (SWEPT, of(shape="square"), "STATe OFF", f"sweep{UNDONE}"),
    (NOISY, of(fm=True), "FUNCtion SINUSOID", f"fm_shape{UNDONE}"),
    (TEN | of(burst_idle="TOP"), of(burst_idle="low"), "IDLE BOTTOM", f"burst_idle{UNDONE}"),
    # The old stop leaves less for the levels, and one of them can't be read.
    (of(amplitude=15.0, sweep_stop=2e7, says=("VOLTage:LOW", "-7.50000E+00")),
     of(sweep=True), None, "As the sweep came on, CH1's levels changed to -5 V to 5 V."),
]  # fmt: skip


@pytest.mark.parametrize("panel,change,lost,said", LOST)
async def test_what_the_panel_left_on_is_undone_or_told(rig, panel, change, lost, said):
    async with rig() as r:
        put(r, panel)
        r.tap.drop = lambda message: lost and message.endswith(lost)
        found = await r.call("gen_configure", channel="CH1", **change)
        assert found.error is bool(lost) and said in found.text, found.text
        assert "stands still" not in found.text and sent(r)[-1].endswith(lost or "ON")
