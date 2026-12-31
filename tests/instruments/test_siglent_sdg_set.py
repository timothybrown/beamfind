"""Siglent's SDG generators, set and turned on. The generator check judges every test, each
channel by a log in its own words (``sdg_log``), and ``sdg_rig`` ends with that."""

import math
from dataclasses import replace
from functools import partial
from itertools import takewhile

import pytest

from beamfind.sim.siglent_sdg import AM, BURST, FM, MODELS, SWEEP
from tests.instruments.test_siglent_sdg import OFF, PORTS, sdg_rig
from tests.scope.test_with_generator import stop_when

pytestmark = pytest.mark.anyio


of = dict  # the settings that somebody asks for, or finds


def sent(r):
    """The settings and switchings since the last look. No question is needless."""
    found = [message for message in r.tap.received if "?" not in message]
    assert "*OPC?" not in r.tap.received
    r.tap.received.clear()
    return found


async def approved(r, tool, **given):
    """What the preview proposes, as the user would see it."""
    found = await r.call(f"gen_preview_{tool}", **given)
    assert found.data["arguments"], found.text
    return found.data["arguments"]


async def turned_on(r, *channels, **given):
    given = await approved(r, "output_on", channels=list(channels), **given)
    found = await r.call("gen_output_on", **given)
    assert found.data["outputs"] == dict.fromkeys(channels, "on"), found.text
    r.tap.received.clear()


FAST = of(frequency=40e6, amplitude=10.0)
SLOW, TURNED, UP = of(shape="PULSE"), of(inverted=True), of(offset=1.0)
PULSE = of(shape="PULSE", frequency=1e7, width=5e-8)
SPIKE = of(frequency=1e6, pulse_width=1e-7, pulse_trailing=1e-8)
SPIKES = "WIDTH,0.0000001 FRQ,1000000 FALL,0.00000001"
DC = of(shape="DC", dc=-3.0, load=50, amplitude=20.0)
LOGIC = of(shape="square", high=3.3, low=0.0)
LOGICS = "LOAD,HZ WVTP,SQUARE HLEV,3.3 LLEV,0"
EDGY, SHORTER = PULSE | of(rise=2e-8), "RISE,0.00000001 WIDTH,0.00000002"
ONCE = of(sweep=True, sweep_start=100.0, sweep_stop=1e4, sweep_time=0.5)
ONCE |= of(sweep_spacing="logarithmic", sweep_mode="manual")
ONCES = "STOP,10000 START,100 TRSR,MAN SWMD,LOG TIME,0.5"
SWEPT, WIDE = of(mode=SWEEP), of(sweep=True, sweep_stop=9e3)
RAMPS = "WVTP,RAMP STATE,ON STOP,9000"
OTHER = of(sweep_source="EXT", sweep_direction="DOWN")
OTHERS = "LOAD,50 STATE,ON TRSR,INT DIR,UP START,9 STOP,99"
HIGH, SINE = SWEPT | of(sweep_stop=25e6), of(shape="sine")
ENDS = "WVTP,SINE FRQ,1000 AMP,15"
UPWARDS = of(sweep_source="INT", sweep_direction="UP", frequency=54.0)
EACH, FIVE = of(mode=BURST), of(burst=True, burst_cycles=5)
TEN, MANUAL = EACH | of(burst_cycles=10, burst_period=0.02), of(burst_source="MAN")
AGAIN = of(burst_gated=True, burst_source="EXT", burst_cycles=None, phase=90.0)
LATE, MANY = of(burst_count=50, burst_delay=100.0), of(burst=True, burst_cycles=10**6)
AGAINS = "LOAD,50 STATE,ON GATE_NCYC,NCYC TIME,1 TRSR,MAN COUNT,1 DLAY,0 STPS,0"
AGAINS += " TRSR,INT"
WAITS, TIMED = of(sweep_source="MAN"), of(trigger_source="timer")
ASKED, PLAIN = of(trigger_source="manual"), of(burst_mode="triggered")
FASTER = of(frequency=1e4, burst_cycles=100, trigger_timer=0.0101)
SLOWER = of(frequency=100.0, burst_cycles=9, trigger_timer=0.1)
LONG, KEPT = EACH | MANUAL | of(burst_cycles=100), of(burst_period=0.01)
ITSELF = of(trigger_source="timer", trigger_timer=0.0011, burst_cycles=1)
CHANGED = "STATE,OFF STATE,ON TRSR,MAN STPS,0"
RADIO = of(mode=FM, frequency=1e4, fm_deviation=5e3, fm_frequency=1e3)
LEFT = of(modulation=FM, fm_source="EXT")
NOISY, NOISYS = of(modulation=FM, fm_shape="NOISE"), "STATE,ON FM,MDSP,SINE FM,FRQ,50"
FASTER_FM, LOUD = RADIO | of(frequency=19e6, fm_deviation=2e6), "WVTP,SQUARE AMP,15"
HIGHER = RADIO | of(frequency=18e6, amplitude=20.0)
VARY = of(fm=True, fm_shape="ramp", fm_deviation=200.0, fm_frequency=50.0)
VARIES = "STATE,ON FM FM,MDSP,UPRAMP FM,FRQ,50 FM,DEVI,200"
SETTINGS = [
    ("CH1", {}, of(amplitude=20.0), "AMP,20", of(amplitude=20)),
    ("CH1", {}, of(amplitude=12.345702), "AMP,12.345702", {}),  # it shows six digits
    # What it holds is for the open output, twice what 50 ohms get.
    ("CH2", {}, of(amplitude=10.0), "LOAD,50 AMP,10", of(amplitude=20)),
    ("CH2", of(load=75), of(offset=1.0), "LOAD,50 OFST,1", of(offset=2)),
    ("CH1", of(load=50), {}, "LOAD,HZ", of(amplitude=4, load=None)),
    ("CH1", DC, LOGIC, LOGICS, of(amplitude=3.3, offset=1.65)),
    ("CH1", {}, of(shape="dc", offset=5.0), "WVTP,DC OFST,5", of(dc=5, offset=0)),
    ("CH2", DC, of(offset=-5.0), "OFST,-5", of(dc=-10)),
    # The levels go first above 20 MHz, and the frequency below.
    ("CH1", of(amplitude=20.0), FAST, "AMP,10 FRQ,40000000", FAST),
    ("CH1", FAST, of(amplitude=20.0, frequency=0.001), "FRQ,0.001 AMP,20", {}),
    ("CH1", of(offset=8.0), of(amplitude=20.0, offset=0.0), "OFST,0 AMP,20", {}),
    ("CH1", {}, of(phase=-math.pi / 2), "PHSE,270", of(phase=270)),
    ("CH1", {}, of(shape="ramp", ramp_symmetry=0.0), "WVTP,RAMP SYM,0", {}),
    ("CH1", {}, of(shape="pulse") | SPIKE, f"WVTP,PULSE {SPIKES}", {}),
    ("CH1", PULSE, of(frequency=1.0, pulse_width=0.5), "FRQ,1 WIDTH,0.5", {}),
    ("CH1", EDGY, of(pulse_width=2e-8, pulse_leading=1e-8), SHORTER, of(rise=1e-8)),
    ("CH1", PULSE, of(pulse_delay=1e-9), "DLY,0.000000001", of(delay=1e-9)),
    ("CH1", SLOW, of(frequency=25e6, pulse_duty=50.0), "FRQ,25000000 DUTY,50", {}),
    ("CH1", TURNED, of(offset=1.0, polarity="normal"), "PLRT,NOR OFST,1", {}),
    ("CH1", UP, of(polarity="inverted", offset=0.0), "OFST,0 PLRT,INVT", {}),
    ("CH1", {}, ONCE, f"STATE,ON {ONCES}", of(sweep_stop=1e4, sweep_source="MAN")),
    ("CH2", OTHER, of(sweep=True, sweep_start=9.0, sweep_stop=99.0), OTHERS, UPWARDS),
    ("CH1", SLOW, of(shape="ramp") | WIDE, RAMPS, of(sweep_stop=9e3)),
    ("CH1", SWEPT, of(sweep_stop=3e7, amplitude=10.0), "AMP,10 STOP,30000000", {}),
    ("CH1", SWEPT | FAST, of(sweep=False, frequency=9.0), "STATE,OFF FRQ,9", {}),
    ("CH1", SWEPT, of(shape="square"), "WVTP,SQUARE", of(mode=None)),
    ("CH1", HIGH, of(frequency=1e3, amplitude=15.0) | SINE, ENDS, of(mode=None)),
    ("CH1", HIGH, of(sweep=False, amplitude=15.0), "STATE,OFF AMP,15", {}),
    ("CH1", {}, of(shape="dc", sweep=False), "WVTP,DC STATE,OFF", {}),
    # What starts it isn't left as it was last used: a sweep runs, and a burst waits.
    ("CH1", WAITS, WIDE, "STATE,ON TRSR,INT STOP,9000", of(sweep_source="INT")),
    ("CH1", SWEPT | WAITS, WIDE, "STATE,ON STOP,9000", WAITS),
    ("CH1", {}, FIVE, "STATE,ON TRSR,MAN STPS,0 TIME,5", MANUAL),
    ("CH1", TEN, FIVE, "STATE,ON TIME,5", of(burst_source="INT")),
    ("CH2", AGAIN | LATE, TIMED | of(burst=True), AGAINS, of(phase=0.0, burst_count=1)),
    ("CH1", {}, MANY, "STATE,ON TRSR,MAN STPS,0 TIME,1000000", {}),
    ("CH1", TEN | MANUAL | LATE, of(burst_cycles=2), "TIME,2", LATE),
    ("CH1", SLOW | MANUAL, of(burst=True) | PLAIN, "STATE,ON GATE_NCYC,NCYC", EACH),
    # The timer fits the cycles at every step, or the generator would lengthen it for good.
    ("CH1", TEN, FASTER, "FRQ,10000 TIME,100 PRD,0.0101", {}),
    ("CH1", TEN, SLOWER, "PRD,0.1 TIME,9 FRQ,100", {}),
    ("CH1", TEN | MANUAL, ITSELF, "TIME,1 TRSR,INT PRD,0.0011", {}),
    ("CH1", LONG, TIMED | of(burst_cycles=5), "TIME,5 TRSR,INT", KEPT),
    ("CH1", LONG, TIMED | of(frequency=1e5), "FRQ,100000 TRSR,INT", KEPT),
    ("CH1", TEN, of(burst=False, frequency=9.0), "STATE,OFF FRQ,9", {}),
    ("CH1", TEN, of(shape="ramp", frequency=9.0), "WVTP,RAMP FRQ,9", of(mode=None)),
    # Either one's OFF would end the other.
    ("CH1", SWEPT, of(burst=True, sweep=False), CHANGED, EACH),
    ("CH1", TEN, WIDE | of(burst=False), "STATE,OFF STATE,ON STOP,9000", SWEPT),
    ("CH1", TEN, of(sweep=False, burst_cycles=2), "TIME,2", EACH),
    # FM comes on as AM, or from outside, if that was its last use.
    ("CH1", {}, VARY, VARIES, of(mode=FM)),
    ("CH1", LEFT, of(fm=True), "STATE,ON FM,SRC,INT", of(fm_source="INT")),
    ("CH1", NOISY, of(fm=True, fm_frequency=50.0), NOISYS, of(fm_shape="SINE")),
    # The deviation is no more than the frequency at every step.
    ("CH1", RADIO, of(frequency=2e3, fm_deviation=1e3), "FM,DEVI,1000 FRQ,2000", {}),
    ("CH1", RADIO, of(fm_deviation=15e3, frequency=2e4), "FRQ,20000 FM,DEVI,15000", {}),
    ("CH1", HIGHER, of(fm_deviation=3e6, amplitude=9.0), "AMP,9 FM,DEVI,3000000", {}),
    ("CH1", FASTER_FM, of(shape="square", amplitude=15.0), LOUD, of(mode=None)),
    ("CH1", SWEPT, of(sweep=False, fm=True), "STATE,OFF STATE,ON FM", of(mode=FM)),
    ("CH1", RADIO, of(burst=False, fm_deviation=9.0), "FM,DEVI,9", of(mode=FM)),
    ("CH1", RADIO, of(fm=False), "STATE,OFF", {}),
]


@pytest.mark.parametrize("name,panel,change,messages,holds", SETTINGS)
async def test_settings_go_out_one_by_one_and_read_back(
    tmp_path, monkeypatch, name, panel, change, messages, holds
):
    async with sdg_rig(tmp_path, monkeypatch) as r:
        r.sim.panel_set(name, **panel)
        [other] = r.sim.channels.keys() - {name}
        before = vars(r.sim.channels[other]).copy()
        found = await r.call("gen_configure", channel=name, **change)
        assert not found.error and found.data["unexpected"] == [], found.text
        assert [m.split()[1] for m in sent(r)] == messages.split()
        held, settings = vars(r.sim.channels[name]), found.data["after"]["settings"]
        mode = holds.get("mode", held["mode"])
        ended = "The new waveform ended CH1's" in found.text
        assert held["mode"] == mode and ended is ("mode" in holds and mode is None)
        holds = {key: value for key, value in holds.items() if key != "mode"}
        assert {key: held[key] for key in holds} == pytest.approx(holds)
        asked = change | ({"phase": 1.5 * math.pi} if "phase" in change else {})
        assert {key: settings[key] for key in asked} == pytest.approx(asked)
        assert vars(r.sim.channels[other]) == before
        assert not [event for event in r.sim.log if event.kind == "lost"]


@pytest.mark.parametrize("model", MODELS)
async def test_each_model_takes_what_its_data_sheet_has(tmp_path, monkeypatch, model):
    can = MODELS[model]
    async with sdg_rig(tmp_path, monkeypatch, model=model) as r:

        async def edge(fits, past, name="CH1"):
            found = await r.call("gen_configure", channel=name, **fits)
            assert not found.error, found.text
            sent(r)
            found = await r.call("gen_configure", channel=name, **past)
            assert found.error and sent(r) == [], found.text

        await r.call("gen_configure", channel="CH1", amplitude=1.0)
        for shape in ("sine", "SQUARE", "Ramp", "Pulse"):  # however it's spelled
            top = can.top(shape.upper())
            duty = of(pulse_duty=50.0) if shape == "Pulse" else {}
            await edge(of(shape=shape, frequency=top) | duty, of(frequency=top * 1.001))
        edges = of(pulse_leading=can.edge, pulse_trailing=can.edge)
        width = of(pulse_width=can.width)
        await edge(of(frequency=1e6) | width | edges, of(pulse_width=can.width * 0.99))
        await edge({}, of(pulse_leading=can.edge * 0.99))
        most = of(shape="sine", frequency=can.halves, amplitude=20.0)
        await edge(most, of(frequency=can.halves + 1))
        await edge(of(frequency=can.halves + 1, amplitude=10.0), of(offset=0.1))
        least = 0.001 if "SDG1" in model else 0.002  # at 50 ohms
        await edge(of(amplitude=least), of(amplitude=least * 0.9), "CH2")
        rate = 2e4 if "SDG1" in model else 1e6
        moved = of(frequency=3e6, fm=True, fm_frequency=rate, fm_shape="SQUARE")
        await edge(moved, of(fm_frequency=rate * 1.001), "CH2")


HALVED = "above 20 MHz, not 15 Vpp"
REFUSED = [
    ("CH1", {}, of(amplitude=16.0, offset=2.1), "±10 V at High Z, not 10.1"),
    ("CH2", {}, of(amplitude=10.1), "0.002 to 10 Vpp at 50 Ω, not 10.1"),
    ("CH2", {}, of(shape="dc", offset=5.1), "±5 V at 50 Ω, not 5.1 V"),
    ("CH1", {}, of(high=1.0, low=1.0), "not 0 Vpp"),
    ("CH1", {}, of(shape="dc", amplitude=1.0), "The shape dc has no amplitude"),
    ("CH1", PULSE, of(phase=1.0), "The shape pulse has no phase"),
    ("CH1", {}, of(shape="square", pulse_duty=20.0), 'shape="pulse" with pulse_duty'),
    ("CH1", PULSE, of(pulse_width=2e-8, pulse_duty=9.0), "Give only one"),
    ("CH1", SLOW, of(frequency=1e4), "each. Give a pulse_width that fits."),
    ("CH1", PULSE, of(pulse_trailing=8e-8), "doesn't fit a period of 1e-07"),
    ("CH1", PULSE, of(pulse_delay=1.1e-7), "up to one period"),
    ("CH1", TURNED, UP, "can't have an offset here"),
    ("CH1", TURNED, of(shape="dc"), "can't have an offset here"),
    ("CH1", {}, of(am=True), "can't set am on this generator. It leaves other mod"),
    ("CH1", {}, of(shape="user1"), "only sine, square, ramp, pulse and dc"),
    ("CH1", {}, of(pulse_period=1e-3), "Give the frequency."),
    ("CH1", {}, of(phase=1.0), "Choose Phase-locked"),
    ("CH1", {}, of(shape="pulse", frequency=1e7), "Only the shape was set."),
    ("CH1", {}, of(sweep=True, sweep_start=2e3), "Only the sweep was set."),
    ("CH1", {}, of(sweep_stop=9.0), "Give sweep=True with sweep_stop"),
    ("CH1", SWEPT, of(shape="ramp", sweep_stop=9.0), "Give sweep=True with sweep_stop"),
    ("CH1", SWEPT, of(frequency=9.0), "Give sweep_start and sweep_stop, or"),
    ("CH1", SWEPT, of(sweep_start=1501.0), "1501 Hz is above 1500 Hz"),
    ("CH1", SWEPT, of(sweep_center=9.0), "Give sweep_start and sweep_stop."),
    ("CH1", {}, WIDE | of(shape="ramp", sweep_stop=2e6), "up to 1000000 Hz, not 2"),
    ("CH1", SLOW, of(sweep=True), "The shape pulse has no sweep"),
    ("CH1", of(amplitude=15.0), WIDE | of(sweep_stop=3e7), "above 20 MHz, not 15"),
    ("CH1", {}, FIVE | TIMED | of(trigger_timer=1e-3), "at least 0.005001 s"),
    ("CH1", {}, FIVE | of(trigger_timer=1.0), 'Give trigger_source="timer" too'),
    ("CH1", TEN, FIVE | SINE | of(trigger_timer=1.0), 'trigger_source="timer" too'),
    ("CH1", TEN, of(trigger_timer=0.01), "at least 0.01001 s"),
    ("CH1", TEN, of(burst_cycles=20), "20 cycles at 1000 Hz"),
    ("CH1", TEN, of(frequency=400.0), "10 cycles at 400 Hz"),
    ("CH1", TEN, of(frequency=0.001), "at least 0.002 Hz"),
    ("CH1", TEN, of(phase=1.0), "A burst starts at phase 0"),
    ("CH1", TEN | MANUAL, of(trigger_timer=1.0), 'Give trigger_source="timer" too'),
    ("CH1", TEN, of(sweep=True), "Give sweep=False with burst=True, or burst=False"),
    ("CH1", SWEPT, FIVE, "Only one of sweep, burst and fm can be on"),
    ("CH1", {}, WIDE | FIVE, "Only one of sweep, burst and fm can be on"),
    ("CH1", RADIO, of(burst=True), "Give burst=False with fm=True, or fm=False"),
    ("CH1", RADIO, of(fm_deviation=10001.0), "fm_deviation goes up to 10000 Hz, not 1"),
    ("CH1", RADIO, of(frequency=4e3), "fm_deviation goes up to 4000 Hz, not 5000"),
    ("CH1", HIGHER, of(shape="ramp") | VARY, "up to 0 Hz, not 200 Hz"),
    ("CH1", RADIO, of(fm_frequency=2e4), "fm_frequency goes up to 10000 Hz, not 2"),
    ("CH1", of(amplitude=15.0, frequency=15e6), of(fm=True, fm_deviation=6e6), HALVED),
    ("CH1", HIGHER, of(fm_deviation=3e6), "above 20 MHz, not 20 Vpp"),
    ("CH1", {}, of(fm_deviation=9.0), "Give fm=True with fm_deviation, since FM"),
    ("CH1", SLOW, of(fm=True), "The shape pulse has no FM"),
    ("CH1", RADIO, of(fm_source="external"), "only internal"),
    ("CH1", {}, of(trigger_timer=1.0), "Give burst=True with trigger_timer"),
    ("CH1", {}, FIVE | of(shape="dc"), "The shape dc has no burst"),
    ("CH1", TEN, of(trigger_source="external"), "only timer and manual"),
    ("CH1", TEN, of(burst_mode="gated"), "only triggered"),
    ("CH1", TEN, of(burst_cycles="infinite"), "only a number"),
    ("CH1", TEN, of(burst_delay=1.0), "Leave it out"),
    ("CH1", TEN, of(burst_idle="low"), "can't set burst_idle on this generator. Leave"),
]


@pytest.mark.parametrize("name,panel,change,why", REFUSED)
async def test_what_it_would_cut_off_or_hasnt_got_is_refused_first(
    tmp_path, monkeypatch, name, panel, change, why
):
    async with sdg_rig(tmp_path, monkeypatch) as r:
        r.sim.phase_locked = "Phase-locked" not in why
        r.sim.panel_set(name, **panel)
        await r.call("gen_configure", channel=name)  # its load
        sent(r)
        before = vars(r.sim.channels[name]).copy()
        found = await r.call("gen_configure", channel=name, **change)
        assert found.error and why in found.text, found.text
        only = ["C1:BSWV WVTP,PULSE"] if "Only the shape" in why else []
        only += ["C1:SWWV STATE,ON"] * ("Only the sweep" in why)
        assert sent(r) == only and (only or vars(r.sim.channels[name]) == before)


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("read", [8.0, 6.0])
async def test_a_setting_it_lost_or_cut_off_is_told(tmp_path, monkeypatch, read, live):
    async with sdg_rig(tmp_path, monkeypatch) as r:
        await r.call("gen_configure", channel="CH1", amplitude=8.0)
        if live:
            await turned_on(r, "CH1")
        sent(r)
        r.tap.drop = lambda message: read == 8 and message == "C1:BSWV AMP,7"
        r.sim._peak = lambda channel: 3.0
        found = await r.call("gen_configure", channel="CH1", amplitude=7.0, phase=1.0)
        assert found.error and f"read {read}" in found.text, found.text
        assert sent(r) == ["C1:BSWV AMP,7"]


TURN_ONS = [
    # What a load of 75 or 50 ohms showed doesn't change what an open one gets.
    (of(load=75, amplitude=6.0, offset=1.0), None, of(CH1=(-2, 4))),
    (of(shape="DC", dc=5.0, load=50), None, of(CH1=(5, 5))),
    (None, of(amplitude=6.0, offset=2.0), of(CH2=(-0.5, 2.5))),
    (None, of(shape="DC", dc=-10.0, load=75), of(CH2=(-5, -5))),
    (of(amplitude=0.2, offset=4.16334e-17), None, of(CH1=(-0.1, 0.1))),
    (TURNED, of(load=50), of(CH1=(-2, 2), CH2=(-1, 1))),
    (PULSE, FAST, of(CH1=(-2, 2), CH2=(-2.5, 2.5))),
]


@pytest.mark.parametrize("end", ["stop", "timer"])
@pytest.mark.parametrize("first,second,peaks", TURN_ONS)
async def test_turn_on_with_the_levels_that_the_load_gets(
    tmp_path, monkeypatch, first, second, peaks, end
):
    async with sdg_rig(tmp_path, monkeypatch) as r:
        for name in peaks:
            r.sim.panel_set(name, **{"CH1": first, "CH2": second}[name])
            assert not (await r.call("gen_configure", channel=name)).error
        found = await r.call("gen_preview_output_on", channels=list(peaks), timer_s=60)
        shown = {name: (p["low"], p["high"]) for name, p in found.data["peaks"].items()}
        assert shown == {name: pytest.approx(p, abs=2e-4) for name, p in peaks.items()}
        assert "Only Beamfind limits" in found.text and "shape and" not in found.text
        assert "00000" not in str(found.data["arguments"]["expect"]), found.text
        r.tap.received.clear()
        await r.call("gen_output_on", **found.data["arguments"])
        # Each is read on before the next one goes out.
        ons = [f"C{name[2]}:OUTP{what}" for name in peaks for what in (" ON", "?")]
        assert r.tap.received[r.tap.received.index(ons[0]) :] == ons
        assert {name for name, ch in r.sim.channels.items() if ch.on} == set(peaks)
        await (r.call("gen_output_off") if end == "stop" else r.wait(60))
        assert not any(channel.on for channel in r.sim.channels.values())


def couple(r, how):
    """Somebody at the panel, or an answer that doesn't say."""
    if isinstance(how, dict):
        r.sim.panel_set("CH1", **how)
    elif how == "tracking":
        r.sim.panel_track()
    elif how == "unread":
        r.tap.rewrite = lambda q: (lambda _: b"COUP\n") if q == "COUP?" else None
    elif how == "CH2 combined":
        r.sim.panel_set("CH2", combined=True)
    else:
        r.sim.coupled = frozenset({how})


COUPLED = ["tracking", "frequency", "amplitude", "phase", "CH2 combined", "unread"]
FOUND = [of(mode=AM), SWEPT | OTHER, of(harmonics=True), EACH | of(burst_source="EXT")]
FOUND += [EACH | of(burst_gated=True), EACH | MANUAL | of(burst_cycles=None)]
FOUND += [RADIO | of(fm_source="EXT")]
FOUND += [of(shape="NOISE"), of(inverted=True, offset=1.0), of(combined=True)]
SINCE = [of(amplitude=6.0), of(load=50, amplitude=9.0), of(frequency=2e3), of(on=True)]
SINCE += [SWEPT, EACH, RADIO]


@pytest.mark.parametrize("since", [*COUPLED, *FOUND, *SINCE], ids=str)
async def test_a_change_since_the_preview_stops_it(tmp_path, monkeypatch, since):
    async with sdg_rig(tmp_path, monkeypatch) as r:
        given = await approved(r, "output_on", channels=["CH1"])
        couple(r, since)
        found = await r.call("gen_output_on", **given)
        assert found.error and "C1:OUTP ON" not in sent(r), found.text


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("how", [*COUPLED, *FOUND], ids=str)
async def test_what_is_found_on_stops_every_setting(tmp_path, monkeypatch, how, live):
    """Also not the load, which the panel changed here. A turn-off asks for none of it."""
    async with sdg_rig(tmp_path, monkeypatch) as r:
        change = of(channel="CH1", change=of(amplitude=3.0))
        calls = [("gen_configure", {}), ("gen_configure", of(amplitude=3.0))]
        if live:
            await turned_on(r, "CH1")
            calls += [("gen_set_live", await approved(r, "set_live", **change))]
        couple(r, how)
        r.sim.panel_set("CH1", load=50)
        r.tap.received.clear()
        tool = "gen_preview_set_live" if live else "gen_preview_output_on"
        found = await r.call(tool, **(change if live else of(channels=["CH1"])))
        blocked = found.data["blocked"][0]
        assert found.data["arguments"] is None
        for tool, given in calls:
            found = await r.call(tool, **of(channel="CH1") | given)
            assert found.error
            for said in (blocked, found.text):
                assert "depend on each other" in said or "aren't known" in said, said
        assert sent(r) == []
        found = await r.call("gen_output_off")
        assert found.data["outputs"] == {"CH1": "off", "CH2": "off"}
        assert "COUP?" not in r.tap.received and r.tap.received[:2] == OFF


@pytest.mark.parametrize("how", ["lost", "protection", "unread"])
async def test_the_second_on_waits_for_the_first(tmp_path, monkeypatch, how):
    async with sdg_rig(tmp_path, monkeypatch) as r:
        await r.call("gen_configure", channel="CH2")
        given = await approved(r, "output_on")

        def after(message):
            if message == "C1:OUTP ON" and how == "protection":
                r.sim.overload("CH1")
            elif message == "C1:OUTP ON" and how == "unread":
                r.tap.rewrite = lambda asked: lambda _: b"C1:OUTP\n"

        r.tap.after = after
        r.tap.drop = lambda message: how == "lost" and message == "C1:OUTP ON"
        # Somebody's own turn-on of CH2 comes without an approval to change it.
        r.tap.before = lambda sent: sent == "C1:OUTP ON" and r.sim.panel_output("CH2")
        sent(r)
        found = await r.call("gen_output_on", **given)
        assert sent(r) == ["C1:OUTP ON"]
        assert "CH2 wasn't turned on: CH1 didn't read on" in found.text, found.text
        r.tap.rewrite = None
        found = await r.call("gen_configure", channel="CH2", amplitude=1.0)
        assert "no current approval" in found.text and sent(r) == []


LIVE = [
    # The other way round it would reach 2.7 V on the way.
    (of(amplitude=3.4, offset=0.5), of(amplitude=4.4, offset=0.0), "OFST,0 AMP,4.4"),
    ({}, of(high=2.0, low=1.0), "HLEV,2 LLEV,1"),
    ({}, of(frequency=40e6, phase=math.pi), "FRQ,40000000 PHSE,180"),
    (of(shape="DC", dc=2.0), of(offset=-2.0), "OFST,-2"),
    (of(shape="RAMP"), of(ramp_symmetry=10.0), "SYM,10"),
    (SLOW, SPIKE, SPIKES),
    (PULSE, of(frequency=1e6, pulse_duty=30.0), "FRQ,1000000 DUTY,30"),
    (SLOW, of(frequency=1e6, pulse_duty=20.0), "Give pulse_width in place of pulse_"),
    ({}, of(shape="Square"), "Turn CH1 off to change its shape"),
    ({}, of(polarity="inverted"), "Turn CH1 off to change its polarity"),
    ({}, of(amplitude=5.0), "within CH1's approved range"),
    (SWEPT, of(sweep_start=2e3, sweep_stop=3e3), "STOP,3000 START,2000"),
    (SWEPT, of(sweep_time=2.0, sweep_spacing="logarithmic"), "SWMD,LOG TIME,2"),
    (SWEPT, of(sweep=False), "Turn CH1 off to change its sweep"),
    ({}, WIDE, "Turn CH1 off to change its sweep"),
    (SWEPT, of(frequency=9.0), "Give sweep_start and sweep_stop, or"),
    (TEN, of(burst_cycles=2, trigger_timer=0.003), "TIME,2 PRD,0.003"),
    (RADIO, of(fm_deviation=6e3, fm_frequency=9e2), "FM,FRQ,900 FM,DEVI,6000"),
    (RADIO, of(fm=False), "Turn CH1 off to change its fm"),
    ({}, of(fm=True), "Turn CH1 off to change its fm"),
    (RADIO, of(fm_shape="square"), "Turn CH1 off to change its fm_shape"),
    (RADIO, of(frequency=4e3), "fm_deviation goes up to 4000 Hz"),
    (TEN, of(burst=False), "Turn CH1 off to change its burst"),
    ({}, FIVE, "Turn CH1 off to change its burst"),
    (TEN, ASKED, "Turn CH1 off to change its trigger_source"),
    (TEN, of(frequency=400.0), "10 cycles at 400 Hz"),
]


@pytest.mark.parametrize("panel,change,said", LIVE)
async def test_live_changes_stay_approved(tmp_path, monkeypatch, panel, change, said):
    async with sdg_rig(tmp_path, monkeypatch) as r:
        r.sim.panel_set("CH1", **panel)
        await turned_on(r, "CH1", envelope=of(CH1=of(high=2.2, low=-2.2)))
        r.sim.panel_output("CH2")
        other = vars(r.sim.channels["CH2"]).copy()
        found = await r.call("gen_configure", channel="CH1", **change)
        if found.error:
            assert said in found.text and sent(r) == [], found.text
            again = await r.call("gen_preview_set_live", channel="CH1", change=change)
            assert (said in again.text) is ("approved" not in said)
        else:
            assert [m.split()[1] for m in sent(r)] == said.split()
            read = found.data["after"]["settings"]
            assert {key: read[key] for key in change} == pytest.approx(change)
        assert vars(r.sim.channels["CH2"]) == other
        # One stop is enough, though its OFF is lost behind a setting that still runs.
        r.sim.handle(b"C1:BSWV FRQ,2000")
        assert not (await r.call("gen_output_off", channels=["CH1"])).error
        assert not r.sim.channels["CH1"].on


FOR_ONE = "bursts for one trigger, delayed by "
UNSURE = f"an unknown number of {FOR_ONE}an unknown time, 4 Vpp"
STRANGE = "sine 10 kHz, FM 5 kHz at an unknown frequency (unknown shape), 4 Vpp"
ODD = "sine, sweep 500 Hz to 1.5 kHz in an unknown time, unknown spacing, unknown direction, "


@pytest.mark.parametrize(
    "panel,odd,words,change",
    [
        (SWEPT, "TIME,1S TIME,1 LINE LINEAR UP Up", ODD, of(sweep_time=1.0)),
        (TEN, "02S 02", "10 cycles at an unknown interval, ", of(trigger_timer=0.02)),
        (RADIO, "1000HZ 1KHZ MDSP,SINE MDSP,SIN", STRANGE, of(fm_frequency=1e3)),
        (TEN | MANUAL | LATE, "", f"request, 50 {FOR_ONE}100 s, 4 Vpp", None),
        (TEN | MANUAL | LATE, ",50 ,? 100S 100", UNSURE, None),
    ],
)
async def test_what_the_levels_dont_hang_on_can_be_unknown(
    tmp_path, monkeypatch, panel, odd, words, change
):
    async with sdg_rig(tmp_path, monkeypatch) as r:
        r.sim.panel_set("CH1", **panel)
        odd = odd.encode().split()

        def other(data):
            for old, new in zip(odd[::2], odd[1::2], strict=True):
                data = data.replace(old, new)
            return data

        r.tap.rewrite = lambda asked: other if "WV?" in asked else None
        given = await approved(r, "output_on", channels=["CH1"])
        assert words in given["expect"]["CH1"]
        await turned_on(r, "CH1")
        found = await r.call("gen_configure", channel="CH1", amplitude=3.0)
        assert not found.error, found.text
        gen, settings = r.app.drivers["gen"], found.data["after"]["settings"]
        settings |= of(polarity=None, offset=1.0)
        for why in (
            gen.peaks_unknown(settings),
            gen.level_problem(of(amplitude=1.0), settings, "sine"),
        ):
            assert "the polarity couldn't be read" in why
        if change:
            found = await r.call("gen_configure", channel="CH1", **change)
            assert found.error and "did not read back" in found.text, found.text


HALF = of(amplitude=8.0, offset=4.0)
STALE = HALF | of(sweep_stop=3e7)
FAR = HALF | of(modulation=FM, frequency=19e6, fm_deviation=2e6)


@pytest.mark.parametrize(
    "panel,change,said",
    [
        (STALE, WIDE, "As the sweep came on, CH1's levels changed to 3 V to 5 V."),
        (STALE, WIDE | of(offset=0.0), "changed to -1 V to 1 V. Set them again."),
        (STALE, WIDE | of(high=8.0, low=0.0), None),
        (HALF, WIDE, None),
        (HALF, FIVE, "As the burst came on, CH1's levels changed to 3.5 V to 4.5 V."),
        (HALF, FIVE | of(amplitude=6.0), None),
        (FAR, of(fm=True), "As FM came on, CH1's levels changed to 3 V to 5 V."),
    ],
)
async def test_levels_that_change_as_a_sweep_or_burst_comes_on_are_told(
    tmp_path, monkeypatch, panel, change, said
):
    async with sdg_rig(tmp_path, monkeypatch) as r:
        r.sim.panel_set("CH1", **panel)
        r.tap.after = lambda sent: (
            sent == "C1:BTWV STATE,ON" and r.sim.panel_set("CH1", amplitude=1.0)
        )
        found = await r.call("gen_configure", channel="CH1", **change)
        assert not found.error and (said or "") in found.text, found.text
        assert ("levels changed" in found.text) is bool(said)


CLOCK = of(shape="pulse", frequency=1e4, high=3.3, low=0.0) | FIVE | ASKED
CLOCK |= of(pulse_duty=50.0)
SWEEPS = "sine, sweep 100 Hz to 10 kHz in 0.5 s on request, logarithmic, 4 Vpp, offset"
SWEEPS += " 0 V: peaks −2 V to +2 V at High Z"
CLOCKS = "pulse 10 kHz, 5 cycles on request, 3.3 Vpp, offset 1.65 V: peaks +0 V to"
CLOCKS += " +3.3 V at High Z"
PULSES = "frequency, symmetry, burst and pulse"


@pytest.mark.parametrize(
    "mode,asked,words,itself,mine",
    [
        (SWEEP, ONCE, SWEEPS, "in 0.5 s, ", "phase, symmetry and sweep"),
        (BURST, CLOCK, CLOCKS, ", 5 cycles every 0.01 s, ", PULSES),
    ],
)
async def test_a_sweep_or_burst_is_approved_in_words_and_sent_on_request(
    tmp_path, monkeypatch, mode, asked, words, itself, mine
):
    async with sdg_rig(tmp_path, monkeypatch) as r:
        one, name = r.sim.channels["CH1"], "sweep" if mode == SWEEP else "burst"
        found = await r.call("gen_trigger", channel="CH1")
        assert "no sweep or burst that waits" in found.text and sent(r) == []
        await r.call("gen_configure", channel="CH1", **asked)
        sent(r)
        given = await approved(r, "output_on", channels=["CH1"])
        assert given["expect"]["CH1"] == words
        assert f"High Z, levels, {mine} settings may change" in given["notes"][1]
        rests = "Between bursts CH1 stands still at one level of its signal,"
        rests += " which can be its highest."
        assert (rests in given["notes"]) is (mode == BURST)
        # The same, but by itself.
        r.sim.panel_set("CH1", **{f"{name}_source": "INT"})
        assert (await r.call("gen_output_on", **given)).error and not one.on
        by_itself = await approved(r, "output_on", channels=["CH1"])
        assert itself in by_itself["expect"]["CH1"]
        found = await r.call("gen_trigger", channel="CH1")
        assert f"has a {name}, but not one that waits" in found.text and sent(r) == []
        r.sim.panel_set("CH1", **{f"{name}_source": "MAN"})
        r.sim.panel_output("CH1")  # not by this session, so its sweep isn't either
        found = await r.call("gen_trigger", channel="CH1")
        assert "no current approval" in found.text and sent(r) == []
        r.sim.panel_output("CH1")
        found = await r.call("gen_output_on", **given)
        assert not found.error and (rests in found.text) is (mode == BURST)
        # The other channel's isn't ours.
        r.sim.panel_set("CH2", mode=mode, on=True, **{f"{name}_source": "MAN"})
        sent(r)
        r.sim.triggers_both = True
        for cut in (b",ON\n", b"\n", b",O\n"):  # TRDUCH, which can't be read then
            r.tap.rewrite = lambda asked, cut=cut: (
                lambda data: data.replace(b",ON\n", cut)
            )
            found = await r.call("gen_trigger", channel="CH1")
            assert "may start both of gen's channels" in found.text and sent(r) == []
        r.sim.triggers_both, r.tap.rewrite = False, None
        assert not (await r.call("gen_trigger", channel="CH1")).error
        assert sent(r) == [f"C1:{mode[0]} MTRIG"] and one.on
        assert (one.sweeps, one.bursts) == ((1, 0) if mode == SWEEP else (0, 1))


async def test_fm_is_approved_in_words_and_stays_inside_its_approval(
    tmp_path, monkeypatch
):
    async with sdg_rig(tmp_path, monkeypatch) as r:
        change = of(frequency=10.7e6, fm=True, fm_deviation=75e3, fm_frequency=1e3)
        await r.call("gen_configure", channel="CH1", **change)
        await r.call("gen_configure", channel="CH2")
        given = await approved(r, "output_on")  # each channel has a list of its own
        assert given["expect"]["CH1"].startswith("sine 10.7 MHz, FM 75 kHz at 1 kHz, 4")
        lists = "phase, symmetry and FM", "phase, symmetry and pulse"
        for note, mine in zip(given["notes"][1::2], lists, strict=False):
            assert f"levels, frequency, {mine} settings may change" in note
        r.sim.panel_set("CH1", fm_deviation=5e3)
        assert (await r.call("gen_output_on", **given)).error
        r.sim.panel_set("CH1", fm_deviation=75e3)
        assert not (await r.call("gen_output_on", **given)).error
        sent(r)
        r.tap.drop = lambda message: message == "C1:MDWV FM,DEVI,50000"
        found = await r.call("gen_configure", channel="CH1", fm_deviation=5e4)
        assert found.error and "read 75000.0" in found.text, found.text


SLOWLY = of(sweep_time=2.0, sweep_spacing="logarithmic"), "sweep_spacing", "SWMD,LOG"
OFTEN = of(burst_cycles=9, trigger_timer=0.0095), "trigger_timer", "TIME,9 PRD,0.0095"


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize(
    "panel,change,name,messages,then",
    [(SWEPT, *SLOWLY, of(mode=None)), (TEN, *OFTEN, of(burst_cycles=12))],
)
async def test_what_somebody_undoes_of_a_sweep_or_burst_is_told(
    tmp_path, monkeypatch, live, panel, change, name, messages, then
):
    """What's sent of one that's off is thrown away without a word, and a timer that's too
    short for the cycles gets longer."""
    async with sdg_rig(tmp_path, monkeypatch) as r:
        r.sim.panel_set("CH1", **panel)
        if live:
            await turned_on(r, "CH1")
        last = messages.split()[-1]
        r.tap.before = lambda sent: last in sent and r.sim.panel_set("CH1", **then)
        found = await r.call("gen_configure", channel="CH1", **change)
        assert found.error and f"{name} " in found.text, found.text
        assert [m.split()[1] for m in sent(r)] == messages.split()


async def test_a_new_approval_for_one_channel_leaves_the_other(tmp_path, monkeypatch):
    async with sdg_rig(tmp_path, monkeypatch) as r:
        await r.call("gen_configure", channel="CH2")
        room = dict.fromkeys(("CH1", "CH2"), of(high=2.2, low=-2.2))
        await turned_on(r, "CH1", "CH2", envelope=room, timer_s=600)
        before = {n: dict(p) for n, p in r.app.drivers["gen"].unit.limits.items()}
        after = before | of(CH1=of(high=10.0, low=-10.0, load="high_z"))
        line = (await r.call("gen_status", after=after)).data["change"]
        await r.call("gen_limits_raise", before=before, after=after, change=line)
        change = of(channel="CH1", change=of(amplitude=12.0))
        given = await approved(r, "set_live", **change, timer_s=60)
        found = await r.call("gen_set_live", **given)
        assert not found.error and sent(r) == ["C1:BSWV AMP,12"], found.text
        # Above 20 MHz it would halve that without a word.
        fast = of(frequency=30e6)
        for tool, given in (("configure", fast), ("preview_set_live", of(change=fast))):
            found = await r.call(f"gen_{tool}", **of(channel="CH1") | given)
            assert "at High Z above 20 MHz" in found.text and sent(r) == [], found.text
        assert not (await r.call("gen_configure", channel="CH2", offset=0.1)).error
        await r.wait(60)
        assert not r.sim.channels["CH1"].on and r.sim.channels["CH2"].on
        assert not (await r.call("gen_configure", channel="CH2", offset=0.0)).error


def armed(submit, fn, *, authority, **how):
    return submit(fn, authority=replace(authority, route="arming"), **how)


UNREAD = (
    "Beamfind can't read whether CH1's harmonics are on, which would go past these levels."
    " Check the generator's screen first: Waveforms > Sine > Harmonic."
)


@pytest.mark.parametrize("port", PORTS)
async def test_harmonics_that_cant_be_read_are_named_each_time(
    tmp_path, monkeypatch, port
):
    """One firmware may have no answer to that question, and then the link is lost. That's
    remembered for it alone, and a link that drops later costs no running output."""
    async with sdg_rig(tmp_path, monkeypatch, port=port) as r:

        async def away():
            if port == "usb":
                r.sim.connection += 1  # unplugged, and back before the next call
            else:
                r.reached(False)
                assert (await r.call("gen_status")).error
                r.reached(True)

        r.sim.panel_set("CH1", harmonics=True)
        odd = lambda q: (lambda _: b"C1:HARM\n") if "HARM" in q else None
        r.tap.rewrite = odd  # which doesn't count as an answer
        found = await r.call("gen_configure", channel="CH1", amplitude=2.0)
        assert "since harmonics couldn't be read" in found.text, found.text
        # One that has answered it knows the question, so later its answer was lost.
        r.tap.rewrite = None
        assert "harmonics are on" in (await r.call("gen_status")).text
        r.tap.drop = lambda message: "HARM" in message
        found = await r.call("gen_status")
        assert found.error and "goes on without it" not in found.text, found.text
        assert not (await r.call("gen_output_off")).error
        # The next firmware never answers it.
        monkeypatch.setitem(
            MODELS, r.sim.model, replace(MODELS[r.sim.model], firmware="9.9")
        )
        await away()
        found = await r.call("gen_status")
        assert found.error and "After gen_output_off, Beamfind goes on" in found.text
        assert not (await r.call("gen_output_off")).error
        await r.call("gen_configure", channel="CH2", shape="dc", offset=1.0)
        r.tap.received.clear()
        found = await r.call("gen_configure", channel="CH1", amplitude=3.0)
        assert found.data["after"]["settings"]["harmonics"] is None, found.text
        change = of(channel="CH1", change=of(amplitude=4.0))
        for tool, asked in (("output_on", {}), ("set_live", change)):
            found = await r.call("gen_status")
            assert found.data["notices"].count(UNREAD) == 1, found.text
            given = await approved(r, tool, **asked)
            assert [line for line in given["notes"] if "harmonics" in line] == [UNREAD]
            with monkeypatch.context() as grant:  # an armed call shows no notes
                submit = r.app.workers["gen"].submit
                grant.setattr(r.app.workers["gen"], "submit", partial(armed, submit))
                found = await r.call(f"gen_{tool}", **given)
                assert f"Use gen_{tool} without the grant" in found.text, found.text
            assert not (await r.call(f"gen_{tool}", **given)).error
            await away()
        assert not (await r.call("gen_status")).error and r.sim.channels["CH1"].on
        assert not (await r.call("gen_output_off")).error
        r.tap.rewrite = lambda asked: lambda data: data.replace(b"STATE", b"STAGE")
        found = await r.call("gen_configure", channel="CH1", amplitude=2.0)
        assert "since modulation couldn't be read" in found.text, found.text
        assert "C1:HARM?" not in r.tap.received


# Newer firmware has added words before. What goes out all the same, or why it doesn't.
WORDS = [
    ({}, "PHSE,0", "PHASE,0", of(amplitude=3.0), "AMP,3"),
    ({}, "STATE,OFF", "STATE,OFF,NEW,1", of(offset=0.5), "OFST,0.5"),
    ({}, "PCOUP,OFF", "PCOUP,NEW", of(frequency=2000.0), "FRQ,2000"),
    ({}, "PHSE", "NEW", of(phase=1.0), "phase could not be read back"),
    (SLOW, "WIDTH", "WID", of(amplitude=3.0, pulse_delay=1e-4), "AMP,3 DLY,0.0001"),
    (SLOW, "WIDTH", "WID", of(frequency=2e3, pulse_duty=20.0), "FRQ,2000 DUTY,20"),
    (SLOW, "WIDTH", "WID", of(frequency=2e3), "couldn't read pulse_width, so it can't"),
    (SLOW, "RISE", "RIS", of(pulse_width=1e-4), "couldn't read pulse_leading, so it"),
]


@pytest.mark.parametrize("panel,old,new,change,said", WORDS)
async def test_words_that_the_guide_hasnt_got_stop_only_what_needs_them(
    tmp_path, monkeypatch, panel, old, new, change, said
):
    async with sdg_rig(tmp_path, monkeypatch) as r:
        r.sim.panel_set("CH1", **panel)
        words = old.encode(), new.encode()
        r.tap.rewrite = lambda asked: lambda data: data.replace(*words)
        found = await r.call("gen_configure", channel="CH1", **change)
        if found.error:
            assert said in found.text, found.text
            assert len(sent(r)) == ("phase" in change)
            return
        assert [m.split()[1] for m in sent(r)] == said.split(), found.text
        given = await approved(r, "output_on", channels=["CH1"])
        assert "The rest counts" not in str(given)  # nothing new in the approval
        await turned_on(r, "CH1")


@pytest.mark.parametrize(
    "tool", ["status", "preview_output_on", "preview_set_live", "configure"]
)
async def test_a_call_that_reads_gives_way_to_a_stop(tmp_path, monkeypatch, tool):
    async with sdg_rig(tmp_path, monkeypatch) as r:
        await turned_on(r, "CH1", timer_s=600)
        given = {
            "status": {},
            "preview_output_on": {"channels": ["CH1"]},
            "preview_set_live": {"channel": "CH1", "change": {"frequency": 1100}},
            "configure": {"channel": "CH1", "frequency": 1100},
        }[tool]
        await r.call(f"gen_{tool}", **given)
        sent = r.tap.received[:]
        r.tap.received.clear()
        half = len([*takewhile(lambda text: "?" in text, sent)]) // 2
        stop, stopped = stop_when(
            r.app, r.call, lambda: len(r.tap.received) == half, "gen_output_off"
        )
        r.tap.after = lambda text: stop()
        found = await r.call(f"gen_{tool}", **given)
        assert found.error and "A turn-off went first" in found.text, found.text
        assert (await stopped()).data["outputs"] == {"CH1": "off", "CH2": "off"}
        assert r.tap.received[: half + 1] == [*sent[:half], OFF[0]]
