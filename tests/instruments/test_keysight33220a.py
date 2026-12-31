"""Keysight's 33210A and 33220A over their simulator, on the Siglent's bench. The generator
check judges every test by a log in its own words (``keysight_log``)."""

import pytest
from keysight_log import KeysightLog

from beamfind.instruments.keysight33220a import Keysight33220A
from beamfind.sim.keysight33220a import BURSTS, MODELS, SimKeysight33220A
from beamfind.sim.vxi11 import SimAnswerer, SimGateway
from tests.instruments import test_siglent_sdg as siglent
from tests.instruments.test_rigol_dg1000z import put
from tests.instruments.test_siglent_sdg_set import approved, of, sent, turned_on

pytestmark = pytest.mark.anyio
LINK, OWN = "gpib0,10", 'instrument_serial = "1234567"'
PORTS = {name: f"{how}\n{OWN}" for name, how in siglent.PORTS.items()}
PORTS["gpib"] = f'address = "192.0.2.20"\nlink = "{LINK}"\ngateway_serial = "7654321"'
BENCH = """
[units.gen]
driver = "keysight33220a"
{port}
unconfirmed = true
wiring_date = 2026-12-30

[units.gen.limits]
CH1 = {{ high = 5.0, low = -5.0, load = "high_z" }}

[units.gen.wiring]
SYNC = "scope trigger"
"""


def at_the_adapter(devices, **times):
    says = SimAnswerer({b"*IDN?\n": b"ACME,GPIB adapter,7654321,1.0\n"})
    return SimGateway({"inst0": says, LINK: devices["inst0"]}, **times)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    own = {"BENCH": BENCH, "PORTS": PORTS}
    own |= {"SDGLog": KeysightLog, "SimSiglentSDG": SimKeysight33220A}
    for name, value in own.items():
        monkeypatch.setattr(siglent, name, value)

    def start(port="network", **how):
        if port == "gpib":
            monkeypatch.setattr(siglent, "SimGateway", at_the_adapter)
        return siglent.sdg_rig(tmp_path, monkeypatch, port=port, **how)

    return start


DC = of(shape="dc", amplitude=0.0, offset=1.0, high=None)
CUT = of(shape=None, frequency=None, peaks=None)
OTHER, UNREAD = of(modulation="am", fm=False), of(modulation=None, fm=None, peaks=None)
ANSWERS = [
    ("OUTPut?", "1", of(output="on")),
    ("OUTPut?", "ON", of(output="unknown")),
    ("OUTPut?", "+1", of(output="unknown")),
    ("OUTPut:LOAD?", "9.9E+37", of(load="high_z")),
    ("OUTPut:LOAD?", "+4.9900000000000E+01", of(load=49.9)),
    ("OUTPut:LOAD?", "+7.5000000000000E+", of(load=None, peaks=None)),
    ("OUTPut:POLarity?", "INVERTED", of(polarity=None)),
    ("VOLTage:UNIT?", "VRMS", of(unit="Vrms", peaks=None)),
    ("FUNCtion?", "SINUSOID", CUT),
    ("FUNCtion?", "NOIS", of(shape="noise", peaks=None)),
    ("FREQuency?", "1000", CUT),
    ("VOLTage:LOW?", "-0.1", of(low=None, high=0.1)),
    ("AM:STATe?", "1", OTHER | of(peaks=None)),
    ("FM:STATe?", "ON", UNREAD),
    ("VOLTage:RANGe:AUTO?", "0", of(range_hold=True, peaks=None)),
    ("MEMory:STATe:RECall:AUTO?", "1", {}),
]


@pytest.mark.parametrize("question,answer,known", ANSWERS)
async def test_only_a_whole_answer_counts(rig, question, answer, known):
    async with rig() as r:
        r.sim.panel_set("CH1", load=None)
        r.tap.rewrite = {question: lambda data: answer.encode() + b"\n"}.get
        found = await r.call("gen_status")
        one = found.data["channels"]["CH1"]
        assert {name: (one["settings"] | one)[name] for name in known} == known
        assert found.data["power_on"] == ("last" if "RECall" in question else "default")
        assert (
            "Sync at the front (to scope trigger) may give logic pulses" in found.text
        )


Z, FAST = of(load=None), of(load=None, frequency=1e7)
BURST, FIVE = of(burst=True, frequency=1e3), of(burst=True, burst_cycles=5)
SWEPT, TEN = Z | of(mode="SWE"), Z | of(mode="BURS", burst_cycles=10, burst_period=0.02)
WAITS = of(sweep_source="MAN", burst_source="MAN")
OUTSIDE = of(sweep_source="EXT", burst_source="EXT")
LEFT = OUTSIDE | of(burst_cycles=None, burst_mode="GAT", burst_phase=90.0)
RADIO = Z | of(mode="MOD", mod_type="FM", frequency=1e4, fm_deviation=5e3)
ONCE = of(sweep=True, sweep_start=5e3, sweep_stop=20.0, sweep_mode="manual")
VARY = of(fm=True, fm_shape="negative_ramp", fm_deviation=200.0, fm_frequency=50.0)
VARIES = "FM:STATe ON; FM:INTernal:FUNCtion NRAMP; FM:DEViation 200"
PULSE, NARROW = Z | of(shape="PULSE"), of(pulse_width=1e-7, pulse_leading=2e-8)
NARROWS = "FUNCtion:PULSe:WIDTh 0.0000001; FUNCtion:PULSe:TRANsition 0.00000002"
BUS, IMM, ON = "TRIGger:SOURce BUS", "TRIGger:SOURce IMMEDIATE", "BURSt:STATe ON"
AGAIN = f"{ON}; BURSt:MODE TRIGGERED; {BUS}; BURSt:NCYCles 1; BURSt:PHASe 0"
ONCES = f"SWEep:STATe ON; {IMM}; FREQuency:STARt 5000; FREQuency:STOP 20; {BUS}"
SETTINGS = [
    (Z, of(amplitude=10.0), "VOLTage 10"),
    ({}, of(high=3.3, low=0.0), "OUTPut:LOAD INF; VOLTage:HIGH 3.3; VOLTage:LOW 0"),
    (of(unit="DBM"), of(frequency=1 / 3), "OUTPut:LOAD INF; VOLTage:UNIT VPP; FREQuency 0.333333"),
    (Z | of(offset=8.0), of(amplitude=20.0, offset=0.0), "VOLTage:OFFSet 0; VOLTage 20"),
    (Z | of(amplitude=20.0), of(amplitude=2.0, offset=9.0), "VOLTage 2; VOLTage:OFFSet 9"),
    (Z, of(amplitude=20.0, offset=0.1), "The signal's peaks can reach"),
    (Z, of(amplitude=0.01), "The amplitude goes from 0.02 to 20 Vpp at High Z, not 0.01"),
    (Z | of(shape="DC", offset=9.95), of(shape="sine", amplitude=4.0, offset=0.0),
     "FUNCtion SINUSOID; VOLTage:OFFSet 0; VOLTage 4"),
    (Z, of(phase=1.0), "Its phase is only for one with option 001."),
    (Z, of(pulse_trailing=1e-8), "Both edges of its pulse take the same time"),
    (Z | of(inverted=True), of(offset=1.0), "90 in place of 10."),
    (Z | of(held=True), of(offset=1.0), "Set Range to Auto under Utility > Output Setup"),
    (Z | of(shape="ARB"), of(offset=1.0), "no answer says how high arb goes"),
    # What it adjusts to a new waveform or frequency comes with an error, and is no refusal.
    (FAST, of(shape="ramp", frequency=5e3), "FUNCtion RAMP; FREQuency 5000"),
    (FAST, of(shape="pulse") | NARROW, f"FUNCtion PULSE; {NARROWS}"),
    (PULSE | of(frequency=1e6), of(frequency=5e6), "Give a pulse_"),
    (SWEPT, of(shape="pulse", pulse_width=1e-4, pulse_duty=50.0), "Give only one of them."),
    (FAST, of(shape="pulse", pulse_width=1.9e-7, pulse_leading=2e-8), "a period of 2e-07 s"),
    (PULSE, of(frequency=1e6) | NARROW, "FUNCtion:PULSe:WIDTh 0.0000001; FREQuency 1000000; FUNCtion:PULSe:TRANsition 0.00000002"),
    (PULSE | of(width=2e-7, rise=1e-7, fall=1e-7), of(pulse_width=3e-8, pulse_leading=1e-8),
     "FUNCtion:PULSe:TRANsition 0.00000001; FUNCtion:PULSe:WIDTh 0.00000003"),
    # A pulse has steps of 10 ns.
    (PULSE, of(pulse_width=1.055e-6), "FUNCtion:PULSe:WIDTh 0.000001055"),
    (PULSE | of(frequency=1e6), of(pulse_duty=33.3), "FUNCtion:PULSe:DCYCle 33.3"),
    (Z | of(shape="SQUARE", duty=70.0), of(frequency=1.5e7), "FREQuency 15000000"),
    (FAST, BURST, f"FREQuency 1000; {ON}; {BUS}"),
    (FAST, of(burst=True), "A burst's signal goes up to 6000000 Hz, not 10000000 Hz."),
    (TEN, of(frequency=0.002), "at least 0.002001 Hz, not 0.002 Hz"),
    (Z | LEFT, FIVE, f"{AGAIN}; BURSt:NCYCles 5"),
    (Z | LEFT, of(burst=True, trigger_source="timer"), f"{AGAIN}; {IMM}"),
    # Its period is still 10 ms as the timer comes back, and the generator lengthens it.
    (Z, of(burst=True, burst_cycles=100, trigger_source="timer", trigger_timer=0.5),
     f"{ON}; {BUS}; BURSt:NCYCles 100; {IMM}; BURSt:INTernal:PERiod 0.5"),
    (Z, of(sweep=True, sweep_start=1e3, sweep_stop=1e4, sweep_time=2.0),
     "SWEep:STATe ON; FREQuency:STOP 10000; FREQuency:STARt 1000; SWEep:TIME 2"),
    (Z | WAITS, of(sweep=True), f"SWEep:STATe ON; {IMM}"),
    (Z | WAITS, ONCE, ONCES),
    (SWEPT, of(shape="square"), "SWEep:STATe OFF; FUNCtion SQUARE"),
    (TEN, of(burst_cycles=50, frequency=1e4), "FREQuency 10000; BURSt:NCYCles 50"),
    (TEN, of(trigger_timer=0.01), "of at least 0.01001 s, not 0.01 s"),
    (Z, VARY, f"{VARIES}; FM:INTernal:FREQuency 50"),
    (RADIO | of(fm_source="EXT", fm_shape="USER", mode=None), of(fm=True),
     "FM:STATe ON; FM:SOURce INTERNAL; FM:INTernal:FUNCtion SINUSOID"),
    (RADIO, of(frequency=2e3, fm_deviation=1e3), "FM:DEViation 1000; FREQuency 2000"),
    *((Z | of(mode="MOD", mod_type=kind), of(offset=1.0), "modulation is on, and AM may go")
      for kind in ("AM", "PM", "FSK", "PWM")),
    (SWEPT | OUTSIDE, of(offset=1.0), "Turn it off with the generator's Sweep key"),
    (TEN | LEFT, of(offset=1.0), "gate is open. Turn it off with the generator's Burst key"),
]  # fmt: skip


@pytest.mark.parametrize("panel,change,said", SETTINGS)
async def test_settings_go_out_in_an_order_that_fits(rig, panel, change, said):
    async with rig() as r:
        put(r, panel)
        found = await r.call("gen_configure", channel="CH1", **change)
        if found.error:
            assert said in found.text and not sent(r), found.text
            return
        read = found.data["after"]["settings"]
        near = {n: v if isinstance(v, str) else pytest.approx(v, rel=0.01 if "pulse" in n else 1e-6)
                for n, v in change.items()}  # fmt: skip
        assert {n: read[n] for n in change} == near, found.data["notes"]
        assert ("; ".join(sent(r)), found.data["unexpected"]) == (said, []), found.text


ERRORS = [
    (of(frequency=2e3), -221, True),
    (of(sweep_stop=2e3), -221, True),
    (of(frequency=2e3), -222, False),
    (of(frequency=2e3), -113, False),
    (of(amplitude=0.1), -221, False),
    (of(sweep_time=2.0), -221, False),
]


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("change,code,goes_on", ERRORS)
async def test_only_what_it_fits_to_some_settings_is_no_error(
    rig, live, change, code, goes_on
):
    async with rig() as r:
        r.sim.panel_set(
            "CH1", load=None, mode="SWE" if "sweep" in str(change) else None
        )
        if live:
            await turned_on(r, "CH1")
        error = f'{code},"Data out of range; it says why"'
        r.tap.after = lambda text: "?" in text or r.sim.errors.append(error)
        found = await r.call("gen_configure", channel="CH1", **change)
        assert found.error is not goes_on and "it says why" in found.text, found.text
        r.tap.after = None
        again = await r.call("gen_configure", channel="CH1", **change)
        assert not again.error and "it says why" not in again.text, again.text


@pytest.mark.parametrize(
    "model,maker,port",
    [("33220A", "Agilent", "usb"), ("33210A", "Keysight", "network")],
)
async def test_any_waveform_becomes_any_other_up_to_its_limits(rig, model, maker, port):
    pid = {"33220A": "0407", "33210A": "1507"}[model]
    rows = Keysight33220A.rows_for_pid(pid)
    assert {row.idn_model for row in rows} == {model} and not rows[0].load_problem(49.9)
    async with rig(port=port, model=model, maker=maker) as r:
        shapes = ("sine", "square", "ramp", "pulse")
        for first in shapes:
            for then in (*shapes, "dc"):
                for shape in (first, then):
                    top = MODELS[model].top(shape.upper())
                    change = of(shape=shape, frequency=top, amplitude=10.0, offset=5.0)
                    if shape == "dc":
                        change = of(shape=shape, offset=-10.0)
                    found = await r.call("gen_configure", channel="CH1", **change)
                    assert not found.error, found.text
                    assert found.data["unexpected"] == [], found.text
                sent(r)
                past = [of(offset=10.1)]
                if then != "dc":
                    past = [of(frequency=top * 1.001), of(amplitude=10.1)]
                for one in past:
                    found = await r.call("gen_configure", channel="CH1", **one)
                    assert found.error and not sent(r), found.text
        for hz in (BURSTS[model] * 1.001, BURSTS[model]):
            burst = of(shape="sine", burst=True, frequency=hz)
            found = await r.call("gen_configure", channel="CH1", **burst)
            past = hz > BURSTS[model]
            assert found.error is past and bool(sent(r)) is not past, found.text
        for mode, shape in (("burst", "pulse"), ("fm", "ramp"), ("sweep", "ramp")):
            asked = {mode: True, "shape": shape, "frequency": 1e3}
            if mode == "sweep":
                del asked["frequency"]
            found = await r.call("gen_configure", channel="CH1", **asked)
            refused = model == "33210A" and mode != "sweep"
            assert found.error is refused and bool(sent(r)) is not refused, found.text
        assert not [entry for entry in r.sim.log if entry.kind == "unknown"]


LIVE = [
    ({}, of(amplitude=3.0, offset=0.5), "VOLTage 3; VOLTage:OFFSet 0.5"),
    ({}, of(high=1.5, low=-1.0), "VOLTage:HIGH 1.5; VOLTage:LOW -1"),
    ({}, of(amplitude=9.0), "within CH1's approved range"),
    ({}, of(shape="ramp"), "Turn CH1 off to change its shape"),
    ({}, of(polarity="inverted"), "Turn CH1 off to change its polarity"),
    ({}, of(sweep=True), "Turn CH1 off to change its sweep"),
    (of(shape="PULSE"), of(frequency=1e5), "Give a pulse_width"),
    (of(shape="PULSE", hold="DUTY"), of(frequency=1e5), "FREQuency 100000"),
    # It fits the square's duty cycle to where the frequency goes.
    (RADIO | of(shape="SQUARE", duty=70.0, frequency=9.9e6), of(fm_deviation=1.5e5),
     "FM:DEViation 150000"),
]  # fmt: skip


@pytest.mark.parametrize("panel,change,said", LIVE)
async def test_a_live_change_stays_inside_the_approval(rig, panel, change, said):
    async with rig() as r:
        r.sim.panel_set("CH1", **Z | of(amplitude=4.0) | panel)
        given = await approved(r, "output_on", channels=["CH1"])
        assert "there can be glitches for about a millisecond" in given["notes"][-1]
        assert "phase" not in given["notes"][1]
        assert not (await r.call("gen_output_on", **given)).error
        sent(r)
        found = await r.call("gen_configure", channel="CH1", **change)
        went = "; ".join(sent(r))
        assert (said in found.text and not went) if found.error else went == said, (
            found.text
        )


MODES = [
    (ONCE, "sine, sweep 5 kHz to 20 Hz in 1 s on request, down",
     "Between sweeps CH1 goes on with its signal at 5000 Hz."),
    (FIVE, "sine 1 kHz, 5 cycles on request", "CH1 stands still at one level of its signal"),
]  # fmt: skip


@pytest.mark.parametrize("change,words,line", MODES)
async def test_a_mode_on_request_is_approved_with_what_it_gives_meanwhile(
    rig, change, words, line
):
    async with rig() as r:
        r.sim.panel_set("CH1", load=None)
        assert "no sweep or burst" in (await r.call("gen_trigger", channel="CH1")).text
        await r.call("gen_configure", channel="CH1", **change)
        found = await r.call("gen_trigger", channel="CH1")
        assert "CH1 is off, so nothing of it comes out." in found.text, found.text
        given = await approved(r, "output_on", channels=["CH1"])
        assert words in given["expect"]["CH1"] and line in str(given["notes"])
        assert not (await r.call("gen_output_on", **given)).error
        sent(r)
        assert not (await r.call("gen_trigger", channel="CH1")).error
        one = r.sim.channels["CH1"]
        assert sent(r) == ["*TRG"] and one.sweeps + one.bursts == 1
        if "sweep" in change:  # the notes say what holds once it's changed
            later = await approved(
                r, "set_live", channel="CH1", change=of(sweep_start=500.0)
            )
            assert "at 500 Hz" in str(later["notes"]), later
            found = await r.call("gen_set_live", **later)
            assert not found.error, found.text


@pytest.mark.parametrize("port", PORTS)
@pytest.mark.parametrize("stop", ["gen_output_off", "bench_safe"])
@pytest.mark.parametrize("before", ["", "waveform", "sweep", "older firmware"])
async def test_a_stop_sends_its_off_first_and_gets_through(rig, port, stop, before):
    """Also behind a question that older firmware may not know, which loses the connection."""
    async with rig(port=port) as r:
        lost = before == "older firmware"
        r.sim.knows_hold = not lost
        shape, mode = "PULSE" if lost else "SINE", "SWE" if before == "sweep" else None
        r.sim.panel_set("CH1", shape=shape, mode=mode, **WAITS)
        r.sim.channels["CH1"].on = True
        if lost:
            found = await r.call("gen_status")
            assert found.error and "Choose another waveform at the gen" in found.text
        r.tap.received.clear()
        if before in ("waveform", "sweep"):
            r.sim.handle(b"FUNC SQU" if before == "waveform" else b"*TRG")
        found = await r.call(stop)
        first = next(m for m in r.tap.received if m != "*IDN?")
        assert first == "OUTPut OFF" and not r.sim.channels["CH1"].on
        assert r.live() == siglent.said_of(found) == {"CH1": "off"}, found.text


@pytest.mark.parametrize("happens", ["nothing", "a power cycle", "an odd answer"])
async def test_behind_an_adapter_a_power_cycle_ends_the_approval(rig, happens):
    """The adapter stays connected, and somebody turned the output on again. An answer that
    can't be read may have told of one."""
    cycled = happens != "nothing"
    async with rig(port="gpib") as r:
        r.sim.panel_set("CH1", load=None)
        await turned_on(r, "CH1")
        if happens == "an odd answer":
            r.tap.rewrite = {"*ESR?": lambda data: b"+\n"}.get
        if happens == "a power cycle":
            r.sim.mains(False)
            r.sim.mains(True)
            r.sim.panel_set("CH1", load=None, on=True)
        status = (await r.call("gen_status")).data["channels"]["CH1"]
        assert (status["cover"] is None) is cycled and status["output"] == "on"
        found = await r.call("gen_configure", channel="CH1", frequency=2e3)
        assert found.error is cycled and bool(sent(r)) is not cycled, found.text


@pytest.mark.parametrize("port", PORTS)
async def test_a_serial_number_of_zero_counts_only_where_something_else_does(
    rig, monkeypatch, port
):
    monkeypatch.setitem(
        PORTS, port, PORTS[port].replace(OWN, 'instrument_serial = "0"')
    )
    async with rig(port=port, serial="0") as r:
        found = await r.call("gen_status")
        assert found.error is (port == "network"), found.text
