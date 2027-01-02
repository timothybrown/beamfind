"""Siglent's SDG generators on the generator class, over their simulator: reading them and
turning them off. ``test_siglent_sdg_set`` has the rest. The generator check judges every
test that uses ``sdg_rig``, each channel by a log in its own words (``sdg_log``)."""

from contextlib import asynccontextmanager
from functools import partial
from itertools import count
from types import SimpleNamespace

import pytest
from sdg_log import SDGLog

from beamfind import daemon
from beamfind.sim.keysight33220a import SimKeysight33220A
from beamfind.sim.rigol_dg800 import SimRigolDG800
from beamfind.sim.rigol_dg1000z import SimRigolDG1000Z
from beamfind.sim.siglent_sdg import AM, BURST, FM, MODELS, SWEEP, SimSiglentSDG
from beamfind.sim.vxi11 import SimGateway, SimOnLink
from beamfind.transports.base import NotSent
from beamfind.transports.vxi11 import OWN_PORT
from tests.conftest import FakeClock
from tests.generator.test_timer import turn_on as start_timer
from tests.scope.conformance import DeviceTap
from tests.test_adapter_asks import reachable
from tests.test_bench_identify import Bus, identify
from tests.test_benchfile import write_bench
from tests.test_own_port import ADDRESS, on_a_port
from tests.test_server import (
    connected,
    new_session,
    running,
    settle,
    text,
    wait_for,
)
from tests.test_setup_tools import edit, edited, served, ways

pytestmark = pytest.mark.anyio

PORTS = {"network": 'address = "192.0.2.20"', "usb": 'usb_serial = "1234567"'}
BENCH = """
[units.gen]
driver = "siglent_sdg"
{port}
instrument_serial = "1234567"
unconfirmed = true
wiring_date = 2026-12-27

[units.gen.limits]
CH1 = {{ high = 5.0, low = -5.0, load = "high_z" }}
CH2 = {{ high = 2.5, low = "none", load = 50 }}

[units.gen.wiring]
CH1 = "scope CH1"
AUX_OUT = "scope trigger"
"""


@asynccontextmanager
async def sdg_rig(tmp_path, monkeypatch, *, port="network", **how):
    clock = FakeClock()
    sim = SimSiglentSDG(clock=clock.monotonic, **how)
    log = SDGLog(sim, "gen", serial="1234567", wall=clock.wall)
    tap = DeviceTap(sim)
    times = {"clock": clock.monotonic, "sleep": clock.sleep}
    server = SimGateway({OWN_PORT: SimOnLink(tap, **times)}, **times)
    app = daemon.build_app(
        write_bench(tmp_path, BENCH.format(port=PORTS[port])),
        drivers_dir=tmp_path / "drivers",
        simulate=True,
        sims={"gen": tap if port == "usb" else server},
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )
    attach = app._attach_drivers
    monkeypatch.setattr(app, "_attach_drivers", lambda: (attach(), log.watch(app)))
    session = new_session()
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)

        async def call(name, **arguments):
            if "notes" in arguments:
                named = arguments.get("channels") or [arguments["channel"]]
                log.approved(arguments["notes"], named)
            result = await client.call_tool(name, arguments)
            await settle(app)
            data = result.structured_content or {}
            log.reported(name, data)
            return SimpleNamespace(error=result.is_error, text=text(result), data=data)

        def live():
            channels = app.workers["gen"].state.snapshot["channels"]
            return {name: channel["live"] for name, channel in channels.items()}

        def timed(name, seconds):
            """Somebody turned it on at the panel, and Beamfind turns it off then."""
            sim.panel_output(name)
            book, op = app.drivers["gen"].timer, f"op {name}"
            detail = start_timer(book, op, seconds, channels=(name,)).detail()
            log.note("intent", op_id=op, effect="CONFIGURE", detail=detail)

        async def wait(seconds):
            """What comes due with that also finishes."""
            book = app.drivers["gen"].timer
            clock.sleep(seconds)
            book._changed()

            def finished():
                wake = book.next_wake()
                with book._lock:
                    claimed = any(one.in_flight for one in book._channels.values())
                return not claimed and (wake is None or wake > clock.now)

            await wait_for(finished)
            await settle(app)

        def reached(yes):
            """Whether its link is there. The generator goes on by itself."""
            sim.gone, server.reachable = not yes, yes
            if not yes:
                server.hang_up()

        yield SimpleNamespace(
            app=app, sim=sim, tap=tap, log=log, clock=clock, call=call, live=live,
            timed=timed, wait=wait, reached=reached, timer=app.drivers["gen"].timer,
        )  # fmt: skip
    findings = log.check()
    assert not findings, "\n".join(findings)


@pytest.mark.parametrize("port", PORTS)
@pytest.mark.parametrize("model", MODELS)
async def test_it_reads_each_model_over_both_links_and_turns_one_output_off(
    tmp_path, monkeypatch, model, port
):
    async with sdg_rig(tmp_path, monkeypatch, port=port, model=model) as r:
        # By itself it asks only who it is and whether an output is on.
        assert set(r.tap.received) <= {"*IDN?", "C1:OUTP?", "C2:OUTP?"}
        for shape in ("SINE", "SQUARE", "RAMP", "PULSE", "DC", "ARB", "NOISE"):
            r.sim.panel_set("CH1", shape=shape)
            found = await r.call("gen_status")
            assert not found.error and found.data["model"] == model, found.text
            settings = found.data["channels"]["CH1"]["settings"]
            assert settings["shape"] == shape.lower() and settings["load"] == "high_z"
        assert found.data["row"]["idn_model"] == model and not r.sim.stalled
        assert "As noted on 2026-12-27, it goes to: scope trigger." in found.text
        assert "We aren't sure yet whether its USB connection holds up" in found.text
        for name in r.sim.channels:
            r.sim.panel_output(name)
        r.tap.received.clear()
        for name, command, why in (  # a direct command only asks
            ("command_set", "C2:BSWV FRQ,2000", "use gen_configure"),
            ("command_query", "C1:HARM?", "gen_status asks"),
        ):
            found = await r.call(name, instrument="gen", command=command)
            assert found.error and why in found.text, found.text
        assert not [sent for sent in r.tap.received if "?" not in sent]
        found = await r.call("gen_output_off", channels=["CH1"])
        assert found.data["outputs"] == {"CH1": "off", "CH2": "on"}, found.text
        assert [sent for sent in r.tap.received if "?" not in sent] == ["C1:OUTP OFF"]


WAVE = "C1:BSWV WVTP,SINE,FRQ,1000HZ,PERI,0.001S,AMP,4V,OFST,0V,HLEV,2V"
VARIED = "C1:MDWV STATE,ON,FM,MDSP,SINE,SRC,INT,FRQ,100HZ,DEVI,200HZ"
OTHER = {"modulation": "fm", "fm": None}
GIVEN = "C1:BTWV STATE,ON,PRD,0.02S,STPS,0,TRSR,INT,TRMD,OFF,TIME,5,GATE_NCYC,NCYC"
SWEPT = "C1:SWWV STATE,ON,TIME,1S,STOP,4e+07HZ,START,1e-06HZ,TRSR,MAN,SWMD,LOG,DIR,UP"


@pytest.mark.parametrize(
    "answer,known",
    [
        ("C1:OUTP OFF,LOAD,HZ,PLRT,NOR", {"output": "off", "load": "high_z"}),
        (
            "C1:OUTP OFF,LOAD,75,POWERON_STATE,ON,PLRT,INVT",
            {"output": "off", "load": 75},
        ),
        ("C1:OUTP ON,LOAD,HZ,POWERON_STATE,OFF,PLRT,NOR", {"output": "on"}),
        # The other channel's, one cut off, and one with more or something else in it
        ("C2:OUTP OFF,LOAD,HZ,PLRT,NOR", {"output": "unknown", "load": None}),
        ("C1:OUTP OFF", {"output": "unknown", "load": None}),
        ("C1:OUTP OFF,LOAD,HZ", {"output": "unknown", "polarity": None}),
        ("C1:OUTP OFF,LOAD,HZ,NEW,1,PLRT,NOR", {"output": "unknown"}),
        ("C1:OUTP LOAD,HZ,POWERON_STATE,OFF,PLRT,NOR", {"output": "unknown"}),
        ("C1:OUTP OFF,STATE,ON,LOAD,HZ,PLRT,NOR", {"output": "unknown"}),
        ("C1:OUTP OF", {"output": "unknown"}),
        ("C1:OUTP OFFLINE,LOAD,HZ,PLRT,NOR", {"output": "unknown"}),
        ("C1:OUTP ", {"output": "unknown"}),
        (f"{WAVE},LLEV,-2V,PHSE,90", {"shape": "sine", "phase": 1.570796}),
        (f"{WAVE},LLEV,-2V,PHSE,0".replace("1000", "1E+03"), {"frequency": 1000}),
        (f"{WAVE},LLEV,-2V,PHSE,90".replace("C1", "C2"), {"shape": None}),
        (f"{WAVE},PHSE,0", {"shape": None, "amplitude": None}),
        (f"{WAVE},LLEV,-2,PHSE,0", {"shape": None, "amplitude": None}),
        (f"{WAVE},LLEV,-2V,PHSE,0,AMP,8V", {"shape": None, "amplitude": None}),
        # What the levels don't hang on is unknown by itself.
        (f"{WAVE},LLEV,-2V", {"amplitude": 4, "phase": None, "note": "no phase that"}),
        (f"{WAVE},LLEV,-2V,PHSE,0,DITHER,1V", {"phase": 0, "note": "DITHER,1V in"}),
        (f"{WAVE},LLEV,-2V,NEW,PHSE,0", {"phase": 0, "low": -2, "note": "NEW in"}),
        # A new one that's on may do something that the levels don't show.
        (f"{WAVE},LLEV,-2V,PHSE,0,DITHER,ON", {"shape": None, "amplitude": None}),
        # One that ran into the other channel's, a second one behind a blank, and none
        (f"C1:BSWV WVTP,SINE,C2{WAVE[2:]},LLEV,-2V,PHSE,0", {"shape": None}),
        (f"{WAVE},LLEV,-2V,PHSE,0, AMP,8V", {"shape": None, "amplitude": None}),
        (f"{WAVE},LLEV,-2V,PHSE,0".replace(",", ", "), {"phase": 0, "low": -2}),
        ("C1:MDWV AM,STATE,ON,MDSP,SINE,SRC,CH2,DEPTH,100,CARR", {"modulation": "am"}),
        ("C1:MDWV STATE,ON", {"modulation": None}),
        (f"{VARIED},CARR,W", {"fm": True, "fm_deviation": 200.0}),
        (f"{VARIED},CARR,W".replace("STATE,ON,FM", "FM,STATE,ON"), {"fm": True}),
        (f"{VARIED},CARR,W".replace("SINE", "SINC").replace("100", ""), {"fm": True}),
        (f"{VARIED},CARR,W".replace("FM", "AM"), {"modulation": "am", "fm": False}),
        (f"{VARIED},CARR,W".replace("INT", "CH2"), OTHER),
        (f"{VARIED},CARR,W".replace("200HZ", "200"), OTHER),
        (f"{VARIED},DEVI,9HZ,CARR,W", OTHER),
        (f"{VARIED},NEW,ON,CARR,W", OTHER),
        (f"{VARIED},CARR,NEW,ON", OTHER),
        (f"{VARIED},NEW,1,CARR,W", {"fm": True, "note": "NEW,1"}),
        (VARIED, OTHER),
        ("C1:MDWV STATE,OFF,NEW,1", {"modulation": False}),
        ("C1:MDWV STATE,OFFSET,1", {"modulation": None}),
        ("C1:MDWV STATE,OFF,NEW,ON", {"modulation": None}),
        ("C1:SWWV STATE,OFF,NEW, ON", {"sweep": None}),
        ("C1:BTWV STATE,OFF,STATE,O", {"burst": None}),
        ("C1:SWWV STATE,OFF,NEW,1", {"sweep": False}),
        ("C1:BTWV STATE,OFF,NEW,1", {"burst": False}),
        ("C1:CMBN OFF, ON", {"combined": None}),
        ("C1:CMBN OFF,C2:CMBN OFF", {"combined": None}),
        ("C1:CMBN OFF,NEW,1", {"combined": False}),
        ("C2:SWWV STATE,OFF", {"sweep": None}),
        (f"{SWEPT},SYM,1.2e-47,CARR,W", {"sweep_stop": 4e7, "sweep_mode": "manual"}),
        (f"{SWEPT},CARR,W".replace("DIR,UP", "DIR,"), {"sweep_mode": "manual"}),
        (f"{SWEPT},CARR,W".replace("MAN", "BUS"), {"sweep": None}),
        (f"{SWEPT},CARR,W".replace("4e+07HZ", "40MHZ"), {"sweep": None}),
        (SWEPT, {"sweep": None}),
        (f"{SWEPT},TRMD,ON,CARR,W", {"sweep_stop": 4e7}),
        (f"{SWEPT},NEW,CARR,W", {"sweep_stop": 4e7, "note": "NEW in"}),
        (f"{SWEPT},CARR,W,NEW,ON", {"sweep": None}),
        (f"{SWEPT},STOP,9HZ,CARR,W", {"sweep": None}),
        (f"{SWEPT},STATE,O,CARR,W", {"sweep": None}),
        (f"{GIVEN},CARR,W", {"burst_cycles": 5, "trigger_timer": 0.02}),
        (f"{GIVEN},CARR,W".replace("02S,", "02,"), {"burst_cycles": 5}),
        (f"{GIVEN},COUNTER,50,DLAY,9S,CARR,W", {"burst_count": 50, "burst_delay": 9.0}),
        (f"{GIVEN},DLAY,6.78035e-07S,CARR,W", {"burst_delay": 0.0}),
        (f"{GIVEN},CARR,W".replace("INT", "BUS"), {"burst": None}),
        (f"{GIVEN},CARR,W".replace("C,NCYC", "C,N"), {"burst": None}),
        (f"{GIVEN},CARR,W".replace("TIME,5", "TIME,5e3"), {"burst": None}),
        (GIVEN, {"burst": None}),
        (f"{GIVEN},NEW,1,CARR,W", {"burst_cycles": 5, "note": "NEW,1 in"}),
        (f"{GIVEN},NEW, ON,CARR,W", {"burst": None}),
        (f"{GIVEN},TRSR,EXT,CARR,W", {"burst": None}),
        (f"{GIVEN},COUNTER,5,COUNTER,1,CARR,W", {"burst_cycles": 5, "note": "no bur"}),
        ("C1:BTWV STATE,ON,PLRT,POS,NEW,ON,CARR,W", {"burst": None}),
        ("C1:BTWV STATE,ON,PLRT,POS,CARR,W", {"burst_mode": "gated"}),  # noise
        ("C1:HARM ,HARMSTATE,O", {"harmonics": None}),
        ("C1:CMBN", {"combined": None}),
    ],
)
async def test_only_a_whole_answer_for_the_channel_asked_counts(
    tmp_path, monkeypatch, answer, known
):
    async with sdg_rig(tmp_path, monkeypatch) as r:
        r.sim.panel_output("CH2")
        question, known = f"C1:{answer[3:7]}?", dict(known)
        note = known.pop("note", "")
        r.tap.rewrite = lambda asked: (
            (lambda data: answer.encode() + b"\n") if asked == question else None
        )
        found = await r.call("gen_status")
        channel = found.data["channels"]["CH1"]
        assert {
            key: channel[key] if key == "output" else channel["settings"][key]
            for key in known
        } == known, found.text
        odd = not note and known != OTHER
        odd = odd and not {None, "unknown"}.isdisjoint(known.values())
        assert (f"answered {question} with" in found.text) is odd, found.text
        assert not note or f"answer to {question} has {note}" in found.text, found.text
        if odd or known.get("modulation"):
            assert channel["output"] != "off" or channel["peaks"] is None
        # The other channel's own answer still counts, and a direct one for either too,
        # which says nothing of the other.
        assert found.data["channels"]["CH2"]["output"] == "on"
        own = known.get("output", "off")
        for query, live in (
            ("C2:OUTP?", {"CH1": "unknown", "CH2": "on"}),
            ("C1:OUTP?", {"CH1": own, "CH2": "unknown"}),
        ):
            await r.call("command_query", instrument="gen", command=query)
            assert r.live() == live


@pytest.mark.parametrize("newer", [False, True])
@pytest.mark.parametrize(
    "panel,peaks,why,coupled",
    [
        ({}, (-2, 2), None, None),
        ({"load": 50}, (-2, 2), None, None),
        ({"load": 75, "offset": 1.0}, (-1, 3), None, None),
        ({"shape": "DC", "dc": 1.5}, (1.5, 1.5), None, None),
        ({"shape": "DC", "dc": -3.0, "load": 50}, (-3, -3), None, None),
        ({"inverted": True}, (-2, 2), None, None),
        ({"inverted": True, "offset": 1.0}, None, "inverted with an offset", None),
        ({"harmonics": True}, None, "harmonics are on", None),
        ({"mode": AM}, None, "modulation is on", None),
        ({"mode": SWEEP}, (-2, 2), None, None),
        ({"mode": SWEEP, "sweep_source": "EXT"}, None, "a sweep is on that a", None),
        ({"mode": FM}, (-2, 2), None, None),
        ({"mode": FM, "fm_source": "EXT"}, None, "modulation is on", None),
        ({"mode": BURST}, (-2, 2), None, None),
        ({"mode": BURST, "burst_source": "EXT"}, None, "a signal at the rear", None),
        ({"mode": BURST, "burst_gated": True}, None, "as a gate is open", None),
        ({"mode": BURST, "burst_cycles": None}, None, "that never ends", None),
        ({"shape": "NOISE"}, None, "how high noise goes", None),
        ({"shape": "ARB"}, None, "how high arb goes", None),
        ({"combined": True}, None, "other channel's signal", "CH1's Wave Combine"),
        ("CH2", (-2, 2), None, "CH2's Wave Combine"),
        ("tracking", (-2, 2), None, "tracking"),
        ("frequency", (-2, 2), None, "frequency coupling"),
        ("phase", (-2, 2), None, "phase coupling"),
        ("amplitude", (-2, 2), None, "amplitude coupling"),
        ("COUP TRACE,OFF,FCOUP,OFF", (-2, 2), None, "couldn't read whether"),
        ("COUP TRACE,OFF,FCOUP,OFF,PCOUP,ACOUP,OFF,TRDUCH,ON", (-2, 2), None, None),
        ("COUP TRACE,OFF,FCOUP,OFF,ACOUP,OFF,NEW,ON", (-2, 2), None, "couldn't read"),
        ("COUP TRACE,OFF,FCOUP,OFF,PCOUP,O,PCOUP,ON,ACOUP,OFF", (-2, 2), None, "read"),
        ("COUP TRACE,OFF,FCOUP,OFF,PCOUP, ON,ACOUP,OFF", (-2, 2), None, "phase"),
    ],
)
async def test_peaks_and_what_couples_the_channels(
    tmp_path, monkeypatch, panel, peaks, why, coupled, newer
):
    async with sdg_rig(tmp_path, monkeypatch, newer=newer) as r:
        if isinstance(panel, dict):
            r.sim.panel_set("CH1", **panel)
        elif panel == "CH2":
            r.sim.panel_set("CH2", combined=True)
        elif panel == "tracking":
            r.sim.panel_track()
        elif panel.startswith("COUP"):
            r.tap.rewrite = lambda asked: (
                (lambda data: panel.encode() + b"\n") if asked == "COUP?" else None
            )
        else:
            r.sim.coupled = frozenset({panel})
        found = await r.call("gen_status")
        assert not found.error, found.text
        channel = found.data["channels"]["CH1"]
        assert why is None or why in channel["peaks_reason"], channel["peaks_reason"]
        shown = channel["nominal_peaks"]
        assert (shown and (shown["low"], shown["high"])) == (
            peaks and pytest.approx(peaks, abs=1e-3)
        )
        assert (channel["peaks"] is None) is (peaks is None)
        about = [n for n in found.data["notices"] if "depend on each other" in n]
        assert len(about) == (coupled is not None) and (
            not about or coupled in about[0]
        )
        external = isinstance(panel, dict) and panel.get("burst_source") == "EXT"
        assert channel["external_inputs"]["burst"] is external


OFF = ["C1:OUTP OFF", "C2:OUTP OFF"]
READ = ["C1:OUTP?", "C2:OUTP?"]


def said_of(found):
    """Each output as a stop reports it."""
    return found.data.get("outputs") or found.data["units"]["gen"]["outputs"]


@pytest.mark.parametrize("port", PORTS)
@pytest.mark.parametrize("stop", ["gen_output_off", "bench_safe"])
@pytest.mark.parametrize("behind", [None, "C1:BSWV FRQ,2000", "C2:OUTP ON"])
async def test_both_outputs_go_off_though_an_off_can_get_lost(
    tmp_path, monkeypatch, port, stop, behind
):
    """The first is lost behind something that still runs, and the second comes later."""
    async with sdg_rig(tmp_path, monkeypatch, port=port) as r:
        for name in r.sim.channels:
            r.sim.panel_output(name)
        assert not (await r.call("gen_status")).error
        r.tap.received.clear()
        if behind:
            r.sim.handle(behind.encode())
        found = await r.call(stop)
        assert said_of(found) == {"CH1": "off", "CH2": "off"}, found.text
        assert not any(channel.on for channel in r.sim.channels.values())
        again = [*OFF[:1], *READ[:1]] if behind else []
        # Without a question before them, and then only what's still on.
        assert r.tap.received == [*OFF, *READ, *again]
        lost = [event.detail for event in r.sim.log if event.kind == "lost"]
        assert lost == (OFF[:1] if behind else [])


def no_answers(r):
    r.tap.drop = lambda sent: sent.endswith("?")


def one_lost_answer(r):
    left = [READ[0]]
    r.tap.drop = lambda sent: sent in left and not left.remove(sent)


def odd_answers(r):
    """With one more thing in them, as newer firmware once added POWERON_STATE."""
    r.tap.rewrite = lambda sent: lambda data: data.replace(b",PLRT", b",NEW,1,PLRT")


def no_first_off(r):
    """The port takes nothing of CH1's first OFF."""
    driver, left = r.app.drivers["gen"], ["CH1"]
    send_off = driver.send_off

    def refused(ctx, channel):
        if channel in left:
            left.remove(channel)
            raise NotSent("another program has the port")
        send_off(ctx, channel)

    driver.send_off = refused


def lost_link(r):
    """In the pause behind CH1's first OFF, for as long as the test says."""
    r.app.drivers["gen"].sleep = lambda seconds: r.reached(False)


def deaf_ch2(r):
    r.tap.drop = lambda sent: sent == OFF[1]


FAULTS = [no_answers, one_lost_answer, odd_answers, no_first_off, lost_link, deaf_ch2]


@pytest.mark.parametrize("port", PORTS)
@pytest.mark.parametrize(
    "stop,fault",
    [(stop, fault) for stop in ("gen_output_off", "bench_safe") for fault in FAULTS[:3]]
    + [("both timers", fault) for fault in FAULTS],
)
async def test_ch2_goes_off_whatever_happens_to_ch1(
    tmp_path, monkeypatch, port, stop, fault
):
    """A second OFF goes only to one that reads on, so the first mustn't get lost. Only
    its own reading then ends a channel's timer."""
    async with sdg_rig(tmp_path, monkeypatch, port=port) as r:
        for name in r.sim.channels:
            r.timed(name, 60)
        assert not (await r.call("gen_status")).error
        fault(r)
        began = r.clock.now + 60 * (stop == "both timers")
        if stop == "both timers":
            await r.wait(60)
        else:
            await r.call(stop)
        if fault in (lost_link, deaf_ch2):  # what CH1 reads says nothing of CH2
            assert r.sim.channels["CH2"].on and r.timer.view("CH2")
            r.app.drivers["gen"].sleep, r.tap.drop = r.clock.sleep, None
            r.tap.received.clear()
            r.reached(True)
            began = r.clock.now + 11
            await r.wait(11)
            assert next(sent for sent in r.tap.received if "OFF" in sent) == OFF[1]
        assert not any(channel.on for channel in r.sim.channels.values())
        [went] = [e.t for e in r.sim.log if e.new is False and e.channel == "CH2"]
        assert went < began + 1
        if fault in (no_answers, odd_answers):
            assert r.live() == {"CH1": "unknown", "CH2": "unknown"}
            assert r.timer.view("CH1") and r.timer.view("CH2")
        await r.wait(0)  # over a network the stop goes on: that try ends unanswered
        r.tap.drop = r.tap.rewrite = None
        for seconds in (60, 11):  # the first stop on a new link ends no timer
            await r.wait(seconds)
        assert r.live() == {"CH1": "off", "CH2": "off"}
        assert r.timer.view("CH1") is r.timer.view("CH2") is None


@pytest.mark.parametrize(
    "answer,said,more",
    [
        (None, "on", [OFF[1], READ[1]]),
        ("C2:OUTP OFF", "unknown", []),
        ("C1:OUTP OFF,LOAD,HZ,PLRT,NOR", "unknown", []),
        # A lost answer ends that connection. The stop's own second try is on a new one.
        ("lost", "unknown", ["*IDN?", *OFF, *READ]),
    ],
)
async def test_only_an_output_that_reads_on_gets_one_more_off(
    tmp_path, monkeypatch, answer, said, more
):
    async with sdg_rig(tmp_path, monkeypatch, port="usb") as r:
        for name in r.sim.channels:
            r.sim.panel_output(name)
        assert not (await r.call("gen_status")).error
        r.tap.received.clear()
        never = [OFF[1], *[READ[1]] * (answer == "lost")]
        r.tap.drop = never.__contains__  # CH2 stays on
        if answer:
            r.tap.rewrite = lambda asked: (
                (lambda data: answer.encode() + b"\n") if asked == READ[1] else None
            )
        found = await r.call("gen_output_off")
        assert r.tap.received == [*OFF, *READ, *more], found.text
        assert found.error or said_of(found) == {"CH1": "off", "CH2": said}
        assert found.error is (answer == "lost") and r.live()["CH2"] == said


@pytest.mark.parametrize("stop", ["its own stop", "its timer"])
async def test_a_stop_of_one_output_leaves_the_other_and_its_timer(
    tmp_path, monkeypatch, stop
):
    async with sdg_rig(tmp_path, monkeypatch) as r:
        r.timed("CH1", 60)
        r.timed("CH2", 100)
        r.tap.received.clear()
        if stop == "its timer":
            await r.wait(60)
        else:
            assert (
                said_of(await r.call("gen_output_off", channels=["CH1"]))["CH2"] == "on"
            )
        assert [m for m in r.tap.received if "?" not in m] == OFF[:1]
        assert r.sim.channels["CH2"].on and not r.sim.channels["CH1"].on
        assert r.timer.view("CH1") is None and r.timer.view("CH2")
        # The other one goes at its own time, though its OFF is lost behind a setting.
        r.tap.received.clear()
        r.tap.before = lambda sent: (
            r.sim.handle(b"C1:BSWV FRQ,2000")
            if sent == OFF[1] and r.tap.received.count(sent) == 1
            else None
        )
        await r.wait(100)
        assert not r.sim.channels["CH2"].on and r.timer.view("CH2") is None
        assert r.tap.received.count(OFF[1]) == 2 and OFF[0] not in r.tap.received


@pytest.mark.parametrize("port", PORTS)
async def test_timers_that_find_no_link_turn_both_off_once_it_is_back(
    tmp_path, monkeypatch, port
):
    async with sdg_rig(tmp_path, monkeypatch, port=port) as r:
        r.timed("CH1", 60)
        r.timed("CH2", 70)
        r.log.note("unreachable", until=r.clock.wall() + 120)
        r.reached(False)
        await r.wait(60)
        found = await r.call("gen_output_off")
        assert "off" not in str(found.data.get("outputs")), found.text
        await r.wait(60)
        assert all(channel.on for channel in r.sim.channels.values())
        r.reached(True)
        r.tap.received.clear()
        await r.wait(11)
        assert not any(channel.on for channel in r.sim.channels.values())
        assert r.timer.view("CH1") is r.timer.view("CH2") is None
        assert r.live() == {"CH1": "off", "CH2": "off"}
        assert r.tap.received[0] == "*IDN?"


@pytest.mark.parametrize(
    "name,given,then",
    [
        ("gen_status", {}, "on"),
        ("gen_preview_output_on", {"channels": ["CH1"]}, "on"),
        ("gen_limits_lower", {"limits": {"CH1": {"high": 4.0}}}, "on"),
        ("gen_output_off", {"channels": ["CH1"]}, "on"),
        ("command_query", {"instrument": "gen", "command": "C1:OUTP?"}, "unknown"),
        ("command_query", {"instrument": "gen", "command": "*IDN?"}, "off"),
        ("bench_status", {}, "off"),
    ],
)
async def test_an_old_off_is_never_shown_as_a_new_one(
    tmp_path, monkeypatch, name, given, then
):
    """Somebody pressed CH2's key since. A call that reads no output leaves both readings
    with their old time, which the log goes by."""
    async with sdg_rig(tmp_path, monkeypatch) as r:
        await r.call("gen_status")
        assert r.live() == {"CH1": "off", "CH2": "off"}
        r.clock.sleep(5)
        r.sim.panel_output("CH2")
        r.clock.sleep(5)
        found = await r.call(name, **given)
        assert not found.error and r.live() == {"CH1": "off", "CH2": then}, found.text
        await r.call("bench_status")


FAMILIES = [
    ("siglent_sdg", SimSiglentSDG, "SDG1032X", "f4ec", "ee38"),
    ("rigol_dg1000z", SimRigolDG1000Z, "DG1032Z", "1ab1", "0642"),
    ("rigol_dg800", SimRigolDG800, "DG822", "1ab1", "0643"),
    ("rigol_dg800", SimRigolDG800, "DG992", "1ab1", "0642"),  # as Rigol's guide has it
    ("keysight33220a", SimKeysight33220A, "33210A", "0957", "1507"),
]


@pytest.mark.parametrize("port", PORTS)
@pytest.mark.parametrize("driver,simulator,model,vid,pid", FAMILIES)
async def test_setup_asks_it_once_and_adds_it_only_with_a_yes(
    tmp_path, monkeypatch, port, driver, simulator, model, vid, pid
):
    """By USB, any Siglent can have any of its three IDs."""
    behind = on_a_port(FakeClock(), "1234567", partial(simulator, model))
    bus, sim = Bus(tmp_path, monkeypatch), behind.meter.sim
    async with served(write_bench(tmp_path)) as (app, client):
        app.scan_root = bus.root
        if port == "usb":
            sim = simulator(model, clock=count().__next__)
            bus.plug(0, "2-1", sim, vid=vid, pid=pid, serial="A1")
            [asked] = await identify(client, "2-1")
        else:
            reachable(monkeypatch, behind, app)
            rows = ways(edited(await client.call_tool("bench_scan")))
            way = next(
                row
                for row in rows
                if (row["driver"], row["connects_by"]) == (driver, "network")
                and "adapter" not in row["sends"]
            )
            call = {"address": ADDRESS, "driver": driver}
            call |= {name: way[name] for name in ("sends", "note")}
            asked = edited(await client.call_tool("bench_identify_network", call))
        assert asked["outcome"] == "identified" and model in asked["model"], asked
        assert "nobody has confirmed" in str(asked["notes"])
        assert asked["serial"] == asked["add"]["instrument_serial"]
        both = ("CH1", "CH2")[: 1 + (driver != "keysight33220a")]
        assert asked["channels"] == [*both]
        range_ = {"high": 1, "low": -1, "load": "high_z"}
        entry = asked["add"] | {"wiring_date": "2026-12-27"}
        entry |= {"limits": dict.fromkeys(both, range_)}
        entry |= {"wiring": dict.fromkeys(both, "nothing")}
        read = {"proposed": {name: entry[name] for name in ("driver", "limits")}}
        shown = edited(await client.call_tool("bench_file_read", read))["shown"]
        refused = await edit(client, "gen", after=entry, shown=shown)
        assert "nobody has confirmed" in text(refused), text(refused)
        entry |= {"unconfirmed": True}
        edited(await edit(client, "gen", after=entry, shown=shown))
        assert [event.detail for event in sim.log] == ["*IDN?"]
