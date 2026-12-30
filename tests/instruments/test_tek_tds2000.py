"""Tektronix's TDS1000B to TBS1000B through the server, the real transport and a simulated
USB port, with the simulated scope behind it."""

from contextlib import asynccontextmanager
from datetime import date

import numpy as np
import pytest
import test_server as srv
from conftest import FakeClock

from beamfind.app import App
from beamfind.capture_tools import _load_waveform
from beamfind.config import BenchConfig, UnitConfig
from beamfind.instruments.tek_tds2000 import CURRENT_PROBE, TekTDS2000
from beamfind.sim.tek_tds2000 import Signal, SimTDS2000

pytestmark = pytest.mark.anyio
SERIAL = "C012345"


@pytest.fixture(name="bench")
def tds2000_bench(tmp_path):
    @asynccontextmanager
    async def start(change=lambda sim: None, model="TDS 2024B"):
        unit = UnitConfig(
            name="scope",
            driver=TekTDS2000.model,
            usb_serial=SERIAL,
            instrument_serial=SERIAL,
            wiring={},
            wiring_date=date(2026, 12, 25),
            unconfirmed=True,
        )
        clock = FakeClock()
        sim = SimTDS2000(clock=clock.monotonic, model=model, serial=SERIAL)
        sim.signals["CH1"] = Signal("sine", 2.0, 1000.0)
        clock.sleep(1)
        change(sim)
        app = App(
            BenchConfig(units={"scope": unit}, state_dir=tmp_path),
            simulate=True,
            sims={"scope": sim},
            monotonic=clock.monotonic,
            sleep=clock.sleep,
            hand_back_poll_s=None,
        )
        session = srv.new_session()
        async with srv.running(app, session):
            await srv.settle(app)
            async with srv.connected(app, "2026-07-28", session) as client:

                async def call(tool, fails=False, **args):
                    out = await client.call_tool(f"scope_{tool}", args)
                    assert out.is_error is fails, srv.text(out)
                    return srv.text(out) if fails else out

                call.client = client
                yield call, sim, app

    return start


def panel(**settings):
    """Somebody's hand at the scope: each header with _ in place of its colons."""

    def turn(sim):
        for header, value in settings.items():
            sim.turn(header.replace("_", ":"), value)

    return turn


def fields(out, *names):
    status = out.structured_content
    for name in names:
        status = status[name]
    return status


def sets(sim):
    return [m for m in sim.received if "?" not in m]


async def test_status_says_what_the_scope_has_and_what_it_couldnt_read(bench):
    change = panel(
        CH1_INVert="ON",
        CH1_BANdwidth="ON",
        CH2_YUNit='"A"',
        TRIGger_MAIn_EDGE_SOUrce="EXT5",
        ACQuire_MODe="PEAKdetect",
        HORizontal_MAIn_SCAle="0.25",
        HORizontal_MAIn_POSition="0.5",
    )
    async with bench(change) as (call, sim, _):
        out = await call("status")
        ch1 = fields(out, "channels", "CH1")
        assert ch1 == {
            "enabled": True,
            "volts_per_div": 1,
            "position_div": 0,
            "coupling": "dc",
            "probe_ratio": 10,
            "bandwidth_limit": "20mhz",
            "inverted": True,
            "unit": "V",
        }
        assert fields(out, "channels", "CH2")["unit"] == "A"
        assert fields(out, "timebase")["seconds_per_div"] == 0.25
        assert fields(out, "timebase")["delay_s"] == 0.5
        assert fields(out, "trigger")["source"] == "ext5"
        assert fields(out, "acquisition")["mode"] == "peak_detect"
        assert fields(out, "trigger_state") == "scan"
        assert sets(sim)[-1].startswith("VERB") and len(sets(sim)) <= 4
        sim.settings |= {"CH1:YUNit": '"dB"', "CH1:COUPling": "?"}
        panel(TRIGger_MAIn_EDGE_SOUrce="CH1")(sim)
        out = await call("status")
        ch1 = fields(out, "channels", "CH1")
        assert [ch1["unit"], ch1["coupling"]] == [None, None]
        # So nothing is given or taken as volts, but for a voltage probe's ratio.
        assert [ch1["volts_per_div"], ch1["probe_ratio"]] == [None, 10]
        assert fields(out, "trigger")["level_v"] is None
        await call("configure", channels={"CH1": {"probe_ratio": 100}})
        volts = {"CH1": {"volts_per_div": 0.2}}
        assert "not be read" in await call("configure", fails=True, channels=volts)


async def test_configure_shows_what_the_scope_made_of_it(bench):
    async with bench() as (call, sim, _):
        out = await call(
            "configure",
            channels={
                "CH1": {"probe_ratio": 100, "volts_per_div": 5, "position_div": 6.234},
                "CH2": {"enabled": True, "bandwidth_limit": "20mhz", "coupling": "ac"},
            },
            timebase={"seconds_per_div": 2e-6, "delay_s": 5e-6},
            trigger={"source": "line", "holdoff_s": 1e-3, "slope": "falling"},
            acquisition={"mode": "average", "averages": 64},
        )
        accepted = {
            name: {k: v["accepted"] for k, v in fields(out, *path).items()}
            for name, path in {
                "CH1": ("channels", "CH1"),
                "CH2": ("channels", "CH2"),
                "timebase": ("timebase",),
                "trigger": ("trigger",),
                "acquisition": ("acquisition",),
            }.items()
        }
        assert accepted == {
            "CH1": {"probe_ratio": 100, "volts_per_div": 5, "position_div": 6.24},
            "CH2": {"enabled": True, "bandwidth_limit": "20mhz", "coupling": "ac"},
            "timebase": {"seconds_per_div": 2.5e-6, "delay_s": 5e-6},
            "trigger": {
                "type": "edge",
                "source": "line",
                "holdoff_s": 1e-3,
                "slope": "falling",
            },
            "acquisition": {"mode": "average", "averages": 64},
        }
        # What goes along with a probe's ratio is said.
        out = await call("configure", channels={"CH1": {"probe_ratio": 10}})
        assert "CH1's scale is 0.5 V a division" in srv.text(out)
        # In amps nothing is given as volts, and the result says why, once.
        panel(CH1_YUNit='"A"', TRIGger_MAIn_EDGE_SOUrce="CH1")(sim)
        out = await call("configure", channels={"CH1": {"probe_ratio": 100}})
        assert fields(out, "notes") == [CURRENT_PROBE.format(ch="CH1")]
        out = await call("status")
        ch1, trigger = fields(out, "channels", "CH1"), fields(out, "trigger")
        volts = ch1["volts_per_div"], ch1["probe_ratio"], trigger["level_v"]
        assert volts == (None, None, None) and ch1["unit"] == "A"


@pytest.mark.parametrize(
    "args,why",
    [
        ({"channels": {"CH1": {"offset_v": 0}}}, "position_div moves its trace"),
        ({"channels": {"CH1": {"position_div": 1001}}}, "from -1000 to 1000"),
        (
            {"channels": {"CH1": {"probe_ratio": 5}}},
            "one of 1, 10, 20, 50, 100, 500, 1000",
        ),
        ({"channels": {"CH3": {"enabled": True}}}, "this model has 2 channels"),
        ({"channels": {"CH1": {"bandwidth_limit": "250mhz"}}}, "one of 20mhz, full"),
        ({"timebase": {"trigger_percent": 50}}, "takes timebase.delay_s"),
        ({"timebase": {"record_length": 5000}}, "record length must be 2500"),
        ({"timebase": {"seconds_per_div": 1e-9}}, "must be in 5e-09 to 50"),
        ({"trigger": {"holdoff_s": 100e-9}}, "from 5e-07 to 10 s"),
        ({"acquisition": {"averages": 10}}, "one of 4, 16, 64, 128"),
        ({"trigger": {"level_v": 0.1}}, "The source is ext"),
        ({"channels": {"CH2": {"volts_per_div": 1}}}, "CH2 is set to A"),
        ({"channels": {"CH2": {"scale_per_div": 1}}}, "CH2 is set to A"),
        ({"channels": {"CH1": {"inverted": True}}}, "doesn't set inverted"),
        ({"trigger": {"source": "CH2", "level_v": 0.1}}, "CH2 is set to A"),
    ],
)
async def test_what_it_cant_have_is_refused_before_any_change(bench, args, why):
    source = panel(TRIGger_MAIn_EDGE_SOUrce="EXT", CH2_YUNit='"A"')
    async with bench(source, model="TDS 2012C") as (call, sim, _):
        before = dict(sim.settings)
        with_more = args | {
            "channels": {"CH2": {"enabled": True}} | args.get("channels", {})
        }
        assert why in await call("configure", fails=True, **with_more)
        changed = {name for name in before if sim.settings[name] != before[name]}
        assert changed <= {"HEADer"}  # Beamfind's own on every connection


def recorded(app, out, ch):
    """What Beamfind kept, as times and volts."""
    store = app.capture_store
    kept = _load_waveform(store, store.get(out.structured_content["capture_id"]), ch)
    return kept.times(), kept.volts()


@pytest.mark.parametrize("delay", ["0", "2E-3", "-1E-3"])
@pytest.mark.parametrize("mode", ["SAMple", "AVErage"])
async def test_a_recording_has_the_signals_volts_at_their_times(bench, mode, delay):
    """The trigger is where the first channel rises through 0 V, and that's time 0. Another
    program left its own encoding, half a record and short names behind."""

    def change(sim):
        sim.busy_s = 2.0  # and until then it sends the record before
        sim.signals["CH2"] = Signal("sine", 0.5, 250.0)
        panel(
            ACQuire_MODe=mode,
            DATa_ENCdg="SRIbinary",
            DATa_STOP="100",
            HORizontal_MAIn_POSition=delay,
            CH1_POSition="-1.52",
            CH2_SCAle="0.2",
            CH2_POSition="1",
            CH2_INVert="ON",
            SELect_CH2="ON",
            VERBose="OFF",
        )(sim)

    async with bench(change) as (call, sim, app):
        out = await call("capture", channels=["CH1", "CH2"])
        record = sim.records[-1]
        truth = record.at + record.times()
        for ch, volts, hertz, code in (
            ("CH1", 2, 1000, 1 / 25),
            ("CH2", -0.5, 250, 0.2 / 25),
        ):
            times, kept = recorded(app, out, ch)
            assert np.allclose(times, record.times(), atol=1e-9) and len(times) == 2500
            wanted = volts * np.sin(2 * np.pi * hertz * truth)
            assert np.abs(kept - wanted).max() <= 0.51 * code
        assert srv.text(out).count("is inverted at the scope") == 1
        # The user's settings are as they were, and it runs again if it did.
        assert sim.settings["CH1:POSition"] == -1.52
        assert sim.settings["TRIGger:MAIn:MODe"] == "AUTO"


@pytest.mark.parametrize("zeroes_by", ["change", "write", "nothing"])
async def test_each_capture_is_a_new_record_however_fast(bench, zeroes_by):
    """Each is over before the first look at the count, which is 1 as before. If nothing sets
    the count to 0 at a stopped scope, which the manual doesn't quite say, none is started."""
    fast = panel(HORizontal_MAIn_SCAle="1E-7", TRIGger_MAIn_MODe="NORMal")
    async with bench(fast) as (call, sim, _):
        sim.signals["CH1"] = Signal("sine", 2.0, 1e6)
        sim.run_s = (0.25,)
        sim.zeroes_by = zeroes_by
        for stop_after in ("RUNSTop", "SEQuence", "RUNSTop"):
            sim.turn("ACQuire:STOPAfter", stop_after)
            if zeroes_by == "nothing":
                sim.press_single()
                before = len(sim.records)
                said = await call("capture", channels=["CH1"], fails=True)
                assert "didn't go to 0 before the start" in said
                assert len(sim.records) <= before + 1 and not sim.running
                continue
            before = len(sim.records)
            out = await call("capture", channels=["CH1"])
            taken = [
                r
                for r in sim.records[before:]
                if r.settings["ACQuire:STOPAfter"] == "SEQUENCE"
            ]
            assert len(taken) == 1 and "worked out the points" in srv.text(out)


@pytest.mark.parametrize(
    "change,why,model",
    [
        ({}, "doesn't know CH1's volts", "TDS 2024B"),
        ({"DISplay_FORMat": "XY"}, "shows XY", "TDS 2024B"),
        ({"HORizontal_VIEW": "WINDOW"}, "a window of the record", "TDS 1012B"),
        ({"ACQuire_MODe": "PEAKdetect"}, "requires Sample or Average", "TDS 2024B"),
        ({"CH1_YUNit": '"A"'}, 'CH1:YUNit "V"', "TBS 1052B-EDU"),
    ],
)
async def test_a_record_it_cant_read_right_is_refused(bench, change, why, model):
    async with bench(panel(**change), model=model) as (call, sim, app):
        sim.unscaled = not change
        assert why in await call("capture", channels=["CH1"], fails=True)
        assert not app.capture_store.list() and 113 not in sim.events + sim.told
        # The record on the screen stays, but for what only a new one could tell.
        assert not change or sim.records[-1].settings["ACQuire:STOPAfter"] == "RUNSTOP"
        # A TBS1000B has no window, and isn't asked about one.
        assert model[:3] == "TDS" or "HORizontal:VIEW?" not in sim.received


def took_a_single(**settings):
    """The scope with a record that somebody took in normal mode with these settings."""

    def change(sim):
        panel(TRIGger_MAIn_MODe="NORMal", **settings)(sim)
        sim.press_single()
        sim._clock.__self__.sleep(5)
        assert not sim.running

    return change


async def test_a_record_isnt_told_by_what_is_set_now(bench):
    """Nor does the scope say whether it was inverted."""
    async with bench(took_a_single()) as (call, sim, app):
        panel(CH1_YUNit='"A"', CH1_SCAle="5")(sim)
        out = await call("capture", channels=["CH1"], record="on_screen")
        times, volts = recorded(app, out, "CH1")
        assert np.allclose(times, sim.records[-1].times()) and volts.max() > 1.9
        kept = app.capture_store.get(fields(out, "capture_id")).channels["CH1"]
        assert (kept.settings["unit"], kept.settings["inverted"]) == ("V", None)
        window = await call.client.call_tool(
            "capture_window",
            {"capture_id": fields(out, "capture_id"), "channel": "CH1"}
            | {"start_s": 0, "stop_s": 1e-4},
        )
        for said in (out, window):
            assert "doesn't say whether the channel was inverted" in srv.text(said)


@pytest.mark.parametrize(
    "made,since,channel,why",
    [
        # In amps, though the channel is on volts again
        ({"CH1_YUNit": '"A"'}, {"CH1_YUNit": '"V"'}, "CH1", "reads volts alone"),
        ({}, {"SELect_CH2": "ON"}, "CH2", "CH2 is off the scale throughout in it"),
    ],
    ids=["amps", "a channel turned on since"],
)
async def test_a_screen_it_cant_read_right_is_refused(bench, made, since, channel, why):
    async with bench(took_a_single(**made)) as (call, sim, app):
        panel(**since)(sim)
        said = await call("capture", channels=[channel], record="on_screen", fails=True)
        assert why in said and not app.capture_store.list()


async def test_points_from_scan_mode_are_never_read(bench):
    """A division of them isn't valid, whatever the trigger's mode is later. A new record
    has no such part, and can be read again while the scope has its count."""

    def scanned(sim):
        panel(TRIGger_MAIn_MODe="AUTO", HORizontal_MAIn_SCAle="0.1")(sim)
        sim._clock.__self__.sleep(5)
        sim.press_run_stop()
        sim.turn("TRIGger:MAIn:MODe", "NORMal")

    async with bench(scanned) as (call, _, app):
        why = await call("capture", channels=["CH1"], record="on_screen", fails=True)
        assert "may be from scan mode" in why
        for record in ("new", "on_screen"):
            out = await call("capture", channels=["CH1"], record=record)
            assert np.abs(recorded(app, out, "CH1")[1][1000:1250]).max() > 1.9


async def test_a_setup_goes_back_with_the_probe_and_what_hangs_on_it(bench):
    async with bench(panel(CH1_POSition="2", TRIGger_MAIn_LEVel="1.5")) as (
        call,
        sim,
        _,
    ):
        before = dict(sim.settings)
        sim.bare_setup = True
        kept = fields(await call("setup_snapshot"), "setup", "id")
        panel(
            CH1_PRObe="1",
            CH1_SCAle="0.02",
            CH1_YUNit='"A"',
            HORizontal_MAIn_SCAle="1E-6",
            HORizontal_MAIn_POSition="2E-5",
            TRIGger_MAIn_EDGE_SOUrce="ACLINE",
            SELect_CH2="ON",
        )(sim)
        out = await call("setup_restore", setup_id=kept)
        assert "still differ" not in srv.text(out)
        was = {c["setting"]: c["before"] for c in fields(out, "changed")}
        assert was["CH1.volts_per_div"] == "doesn't apply"  # it was in amps
        changed = {k for k in before if before[k] != sim.settings[k]}
        assert changed <= {"HEADer", "ACQuire:STOPAfter"}


async def test_the_screenshot_is_the_scopes_bitmap_and_its_settings_go_back(bench):
    async with bench() as (call, sim, _):
        out = await call("screenshot")
        image = next(c for c in out.content if c.type == "image")
        assert image.mimeType == "image/png" if hasattr(image, "mimeType") else image
        assert set(fields(out, "put_back")) == {"format", "layout"}
        assert sim.settings["HARDCopy:FORMat"] == "JPEG"
        assert sim.settings["HARDCopy:LAYout"] == "LANDSCAPE"
