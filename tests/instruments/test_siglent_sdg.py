"""Siglent's SDG generators on the generator class, over their simulator. So far Beamfind
only reads them and turns them off. The generator check judges every test that uses
``sdg_rig``, each channel by a log in its own words (``sdg_log``)."""

from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from sdg_log import SDGLog

from beamfind import app as app_module
from beamfind import daemon
from beamfind.instruments._siglent_sdg import SiglentSDG
from beamfind.instruments.loader import load_drivers
from beamfind.sim.siglent_sdg import AM, BURST, MODELS, SWEEP, SimSiglentSDG
from tests.conftest import FakeClock
from tests.scope.conformance import DeviceTap
from tests.test_benchfile import write_bench
from tests.test_server import connected, new_session, running, settle, text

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
    drivers = load_drivers(None) | {SiglentSDG.model: SiglentSDG}
    monkeypatch.setattr(app_module, "load_drivers", lambda folder: drivers)
    clock = FakeClock()
    sim = SimSiglentSDG(clock=clock.monotonic, **how)
    log = SDGLog(sim, "gen", serial="1234567", wall=clock.wall)
    tap = DeviceTap(sim)
    app = daemon.build_app(
        write_bench(tmp_path, BENCH.format(port=PORTS[port])),
        drivers_dir=tmp_path / "drivers",
        simulate=True,
        sims={"gen": tap},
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
            result = await client.call_tool(name, arguments)
            await settle(app)
            data = result.structured_content or {}
            log.reported(name, data)
            return SimpleNamespace(error=result.is_error, text=text(result), data=data)

        def live():
            channels = app.workers["gen"].state.snapshot["channels"]
            return {name: channel["live"] for name, channel in channels.items()}

        yield SimpleNamespace(app=app, sim=sim, tap=tap, call=call, live=live)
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
        assert "Aux In/Out on the rear panel (to scope trigger)" in found.text
        assert "Nobody has tried it on a real one" in found.text
        for name in r.sim.channels:
            r.sim.panel_output(name)
        r.tap.received.clear()
        # It can't be set yet, nor turned on, and a direct command only asks.
        for name, given, why in (
            ("gen_configure", {"channel": "CH2", "frequency": 2000.0}, "set this gen"),
            ("gen_configure", {"channel": "CH2"}, "can't set this generator yet"),
            ("command_set", {"command": "C2:BSWV FRQ,2000"}, "use gen_configure"),
            ("command_query", {"command": "C1:HARM?"}, "gen_status asks"),
        ):
            given |= {"instrument": "gen"} if "command" in name else {}
            found = await r.call(name, **given)
            assert found.error and why in found.text, found.text
        assert not [sent for sent in r.tap.received if "?" not in sent]
        found = await r.call("gen_output_off", channels=["CH1"])
        assert found.data["outputs"] == {"CH1": "off", "CH2": "on"}, found.text
        assert [sent for sent in r.tap.received if "?" not in sent] == ["C1:OUTP OFF"]


WAVE = "C1:BSWV WVTP,SINE,FRQ,1000HZ,PERI,0.001S,AMP,4V,OFST,0V,HLEV,2V"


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
        (f"{WAVE},LLEV,-2V,PHSE,90", {"shape": "sine", "phase": 1.570796}),
        (f"{WAVE},LLEV,-2V,PHSE,90".replace("C1", "C2"), {"shape": None}),
        (f"{WAVE},LLEV,-2V", {"shape": None, "amplitude": None}),
        (f"{WAVE},LLEV,-2,PHSE,0", {"shape": None, "amplitude": None}),
        (f"{WAVE},LLEV,-2V,PHSE,0,DITHER,1V", {"shape": None}),
        ("C1:MDWV AM,STATE,ON,MDSP,SINE,SRC,CH2,DEPTH,100,CARR", {"modulation": "am"}),
        ("C1:MDWV STATE,ON", {"modulation": None}),
        ("C2:SWWV STATE,OFF", {"sweep": None}),
        ("C1:HARM ,HARMSTATE,O", {"harmonics": None}),
        ("C1:CMBN", {"combined": None}),
    ],
)
async def test_only_a_whole_answer_for_the_channel_asked_counts(
    tmp_path, monkeypatch, answer, known
):
    async with sdg_rig(tmp_path, monkeypatch) as r:
        r.sim.panel_output("CH2")
        question = f"C1:{answer[3:7]}?"
        r.tap.rewrite = lambda asked: (
            (lambda data: answer.encode() + b"\n") if asked == question else None
        )
        found = await r.call("gen_status")
        channel = found.data["channels"]["CH1"]
        assert {
            key: channel[key] if key == "output" else channel["settings"][key]
            for key in known
        } == known, found.text
        odd = None in known.values() or "unknown" in known.values()
        assert (f"answered {question} with" in found.text) is odd
        if odd or "modulation" in known:
            assert channel["output"] != "off" or channel["peaks"] is None
        # The other channel's own answer still counts, and a direct one for either too.
        assert found.data["channels"]["CH2"]["output"] == "on"
        for query in ("C2:OUTP?", "C1:OUTP?"):
            await r.call("command_query", instrument="gen", command=query)
            assert r.live() == {"CH1": known.get("output", "off"), "CH2": "on"}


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
        ({"mode": SWEEP}, None, "a sweep is on", None),
        ({"mode": BURST}, None, "a burst is on", None),
        ({"shape": "NOISE"}, None, "how high noise goes", None),
        ({"shape": "ARB"}, None, "how high arb goes", None),
        ({"combined": True}, None, "other channel's signal", "CH1's Wave Combine"),
        ("CH2", (-2, 2), None, "CH2's Wave Combine"),
        ("tracking", (-2, 2), None, "tracking"),
        ("frequency", (-2, 2), None, "frequency coupling"),
        ("phase", (-2, 2), None, "phase coupling"),
        ("amplitude", (-2, 2), None, "amplitude coupling"),
        ("COUP TRACE,OFF,FCOUP,OFF", (-2, 2), None, "couldn't read whether"),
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
        external = (
            "mode" in panel and isinstance(panel, dict) and panel["mode"] == BURST
        )
        assert channel["external_inputs"]["burst"] is external
