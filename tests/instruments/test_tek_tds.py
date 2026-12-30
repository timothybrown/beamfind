"""Tektronix's TDS 784C and its kin through the server, the real transport and a pretend
adapter, with the simulated scope behind it."""

import base64
import struct
import zlib
from contextlib import asynccontextmanager
from datetime import date

import numpy as np
import pytest
import test_server as srv
from conftest import FakeClock

from beamfind import app as app_module
from beamfind.app import App
from beamfind.capture_tools import _load_waveform
from beamfind.config import BenchConfig, UnitConfig
from beamfind.instruments.loader import load_drivers
from beamfind.instruments.tek_tds import TekTDS
from beamfind.scope.bitmap import png_of
from beamfind.sim.tek_tds import Signal, SimTekTDS
from beamfind.sim.usbgpib import SimUsbGpib
from beamfind.sim.vxi11 import SimAnswerer, SimGateway

pytestmark = pytest.mark.anyio
SERIAL, LINK = "0123456789ABCDEF", "gpib0,4"


@pytest.fixture(name="bench")
def tds_bench(tmp_path, monkeypatch):
    @asynccontextmanager
    async def start(change=lambda sim: None, model="TDS 784C", usb=False):
        way = {"address": "192.0.2.10", "gateway_serial": SERIAL}
        if usb:
            way = {"usb_serial": "GPIB_04_0123456789ABCDEF0123"}
        unit = UnitConfig(
            name="scope",
            driver=TekTDS.model,
            link=LINK,
            **way,
            wiring={},
            wiring_date=date(2026, 12, 25),
            unconfirmed=True,
        )
        drivers = load_drivers(None) | {TekTDS.model: TekTDS}
        monkeypatch.setattr(app_module, "load_drivers", lambda folder: drivers)
        clock = FakeClock()
        sim = SimTekTDS(clock=clock.monotonic, model=model)
        sim.signals["CH1"] = Signal("sine", 0.5, 1000.0)
        clock.sleep(1)
        change(sim)
        says = SimAnswerer({b"*IDN?\n": f"ACME,Adapter,{SERIAL},1.0\n".encode()})
        server = SimGateway(
            {"inst0": says, LINK: sim}, clock=clock.monotonic, sleep=clock.sleep
        )
        if usb:
            server = SimUsbGpib({4: sim}, clock=clock.monotonic)
        app = App(
            BenchConfig(units={"scope": unit}, state_dir=tmp_path),
            simulate=True,
            sims={"scope": server},
            monotonic=clock.monotonic,
            sleep=clock.sleep,
            wall=clock.wall,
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
                yield call, sim, app, clock

    return start


def fields(out, *names):
    status = out.structured_content
    for name in names:
        status = status[name]
    return status


async def test_status_says_what_the_scope_has_and_what_it_couldnt_read(bench):
    """What only the TDS has is there: the 50 ohms, the trigger's place in percent, who
    chooses the holdoff, a level that reads as a word, and modes that Beamfind never sets."""

    def panel(sim):
        for header, value in (
            ("CH1:IMPedance", "FIFty"),
            ("CH1:BANdwidth", "TWOfifty"),
            ("ACQuire:MODe", "HIRes"),
            ("HORizontal:TRIGger:POSition", "20"),
            ("TRIGger:MAIn:LEVel", "-1.3"),
            ("DISplay:MODe", "INStavu"),
        ):
            sim.turn(header, value)
        sim.probes["CH1"] = 10

    async with bench(panel) as (call, sim, _, _):
        out = await call("status")
        ch1 = fields(out, "channels", "CH1")
        shown = [ch1[k] for k in ("impedance", "bandwidth_limit", "probe_ratio")]
        assert shown == ["50ohm", "250mhz", 10] and "probe_type" not in ch1
        assert fields(out, "timebase") == {
            "seconds_per_div": 1e-3,
            "record_length_nominal": 500,
            "record_length_actual": 500,
            "trigger_percent": 20,
        }
        trigger = fields(out, "trigger")
        assert (trigger["level_v"], trigger["holdoff_by"]) == (-1.3, "default")
        assert fields(out, "acquisition", "mode") == "high_resolution"
        assert fields(out, "trigger_state") == "instavu"
        assert not any("set" in m.lower() and "?" not in m for m in sim.received[4:])
        # What isn't in any known form is unread, and not left out.
        sim.settings |= {"CH1:IMPedance": "?", "TRIGger:MAIn:HOLDOff:BY": "?"}
        out = await call("status")
        assert fields(out, "channels", "CH1")["impedance"] is None
        assert fields(out, "trigger")["holdoff_by"] is None


async def test_configure_shows_what_the_scope_made_of_it(bench):
    async with bench() as (call, sim, _, _):
        out = await call(
            "configure",
            channels={
                "CH1": {"volts_per_div": 0.1, "offset_v": 0.2, "position_div": -4.766},
                "CH2": {"enabled": True, "bandwidth_limit": "250mhz", "coupling": "ac"},
            },
            timebase={
                "seconds_per_div": 1e-8,
                "record_length": 500_000,
                "trigger_percent": 20,
            },
            trigger={"source": "CH2", "level_v": 0.1, "holdoff_s": 1e-3},
            acquisition={"mode": "average", "averages": 100},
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
            "CH1": {"volts_per_div": 0.1, "offset_v": 0.2, "position_div": -4.76},
            "CH2": {"enabled": True, "bandwidth_limit": "250mhz", "coupling": "ac"},
            # The scope changed both without an error. The length is what Average can have.
            "timebase": {
                "seconds_per_div": 12.5e-9,
                "record_length": 50_000,
                "trigger_percent": 20,
            },
            "trigger": {
                "type": "edge",
                "source": "CH2",
                "level_v": 0.1,
                "holdoff_s": 1e-3,
            },
            "acquisition": {"mode": "average", "averages": 100},
        }
        # The holdoff's time counts, and nothing touched the inputs' resistance.
        assert fields(await call("status"), "trigger")["holdoff_by"] == "time"
        assert not [m for m in sim.received if "IMP" in m.upper() and "?" not in m]


@pytest.mark.parametrize(
    "args,why",
    [
        ({"timebase": {"delay_s": 0}}, "trigger_percent"),
        ({"timebase": {"record_length": 1000 + 1}}, "record length must be 500 or"),
        ({"trigger": {"holdoff_s": 100e-9}}, "from 2.5e-07 to 12 s"),
        ({"acquisition": {"averages": 10_001}}, "from 2 to 10000"),
        ({"channels": {"CH1": {"probe_ratio": 10}}}, "no command sets it"),
        ({"channels": {"CH1": {"offset_v": 11}}}, "±10.0 V at the scope input"),
        ({"trigger": {"level_v": 0.1}}, "The source is aux"),
    ],
)
async def test_what_it_cant_have_is_refused_before_any_change(bench, args, why):
    aux = "TRIGger:MAIn:EDGE:SOUrce", "AUXiliary"
    async with bench(lambda sim: sim.turn(*aux)) as (call, sim, _, _):
        before = dict(sim.settings)
        assert why in await call("configure", fails=True, **args)
        assert sim.settings == before


async def test_a_direct_command_is_checked_and_shows_the_setting_around_it(bench):
    async with bench() as (call, *_):

        async def send(command, fails=False):
            out = await call.client.call_tool(
                "command_set", {"instrument": "scope", "command": command}
            )
            assert out.is_error is fails, srv.text(out)
            return srv.text(out) if fails else out.structured_content

        shown = await send("ACQuire:REPEt OFF")
        assert (shown["before"], shown["after"]) == (
            {"ACQuire:REPEt?": "1"},
            {"ACQuire:REPEt?": "0"},
        )
        assert "±10.0 V" in await send("CH1:OFFSet 11", fails=True)
        said = await send("CH1:IMPedance FIFty", fails=True)
        assert "scope_configure, which asks for the highest voltage" in said


async def test_the_50_ohms_go_on_for_a_voltage_that_they_take(bench):
    """And a scale that only 1 megohm has goes out after it. The coupling is its own."""
    async with bench() as (call, sim, _, _):
        on = {"impedance": "50ohm", "coupling": "ac"}
        for volts in ({}, {"max_v": 5.1}):
            bad = {"CH1": on | volts}
            assert "max_v" in await call("configure", fails=True, channels=bad)
        assert sim.settings["CH1:IMPedance"] == "MEG"
        sim.turn("CH1:SCAle", "5")
        out = await call("configure", channels={"CH1": on | {"max_v": 5}})
        assert fields(out, "channels", "CH1")["impedance"]["accepted"] == "50ohm"
        assert "max_v" not in fields(out, "channels", "CH1")
        assert "CH1's volts per division: 1 V" in fields(out, "notes")[-1]
        await call("configure", channels={"CH1": {"coupling": "dc"}})
        assert sim.settings["CH1:IMPedance"] == "FIFTY"
        off = {"impedance": "1Mohm", "volts_per_div": 5, "offset_v": 60}
        out = fields(await call("configure", channels={"CH1": off}), "channels", "CH1")
        assert {k: v["accepted"] for k, v in out.items()} == off


def pixels(png):
    """A PNG's size, colors and rows, read as any viewer does."""
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    at, parts = 8, {}
    while at < len(png):
        size, kind = struct.unpack_from(">I4s", png, at)
        data = png[at + 8 : at + 8 + size]
        assert (
            zlib.crc32(kind + data) == struct.unpack_from(">I", png, at + 8 + size)[0]
        )
        parts[kind], at = data, at + 12 + size
    wide, high = struct.unpack_from(">II", parts[b"IHDR"])
    rows = zlib.decompress(parts[b"IDAT"])
    line = 1 + wide * parts[b"IHDR"][8] // 8
    assert len(rows) == line * high and not any(rows[::line])
    return wide, high, parts[b"PLTE"], rows


@pytest.mark.parametrize("model", ["TDS 784C", "TDS 540C"])
async def test_the_screenshot_is_the_scopes_bitmap_and_its_settings_go_back(
    bench, monkeypatch, model
):
    """Even while a Single waits, which goes on waiting. The 540C is black and white, and
    knows no palette."""

    def waits(sim):
        sim.signals["CH1"] = Signal()
        sim.turn("TRIGger:MAIn:MODe", "NORMal")
        for command in ("STATE STOP", "STOPAfter SEQuence", "STATE RUN"):
            sim.turn(*f"ACQuire:{command}".split())

    async with bench(waits, model=model) as (call, sim, _, _):
        before = dict(sim.settings)
        monkeypatch.setattr(
            sim, "_trigger_state", lambda *_: "PARTIAL"
        )  # a delay's events
        out = await call("screenshot")
        assert fields(out, "trigger_state") == "triggered"
        image = next(c for c in out.content if c.type == "image")
        wide, high, colors, rows = pixels(base64.b64decode(image.data))
        assert (wide, high) == (640, 480)
        assert sim.settings.items() ^ before.items() == set()
        assert fields(out, "running") is True
        changed = {"port", "format", "layout"}
        if model == "TDS 784C":
            # The simulator's columns have the colors 0 to 255, each blue n, green n / 2.
            assert rows[1:301] == bytes(n % 256 for n in range(300))
            assert colors[3 * 200 : 3 * 200 + 3] == bytes((55, 100, 200))
            changed.add("palette")
        else:
            assert rows[1:81] == b"\xf0" * 80 and colors == bytes(3) + b"\xff" * 3
        assert set(fields(out, "put_back")) == changed


async def test_a_picture_setting_that_doesnt_go_back_is_said(bench, monkeypatch):
    async with bench() as (call, sim, _, _):
        change = sim._change

        def stuck(name, value):
            if (name, value) != ("HARDCopy:PORT", "RS232"):
                change(name, value)

        monkeypatch.setattr(sim, "_change", stuck)
        why = await call("screenshot", fails=True)
        assert "couldn't confirm the original image settings were restored" in why


def test_a_bitmap_thats_cut_short_or_of_another_kind_is_refused():
    whole = struct.pack("<2sIHHI", b"BM", 0, 0, 0, 1078)
    whole += struct.pack("<IiiHHIIiiII", 40, 5, 2, 1, 8, 0, 0, 0, 0, 0, 0)
    # A row of 5 points takes 8 bytes, and the lowest row comes first.
    whole += bytes(1024) + b"abcde---" + b"fghij---"
    assert pixels(png_of(whole))[3] == b"\0fghij\0abcde"
    for bad in (whole[:-1], b"%!PS", whole[:28] + b"\x18" + whole[29:]):
        with pytest.raises(ValueError):
            png_of(bad)


@pytest.mark.parametrize("model,taken", [("TDS 540C", True), ("TDS 644B", False)])
async def test_only_the_models_with_the_same_commands(bench, model, taken):
    async with bench(model=model) as (call, sim, _, _):
        out = await call("status", fails=not taken)
        assert (fields(out, "model") == model) if taken else (model in out)
        if not taken:
            assert set(sim.received) == {"*IDN?"}


# Recordings


def recorded(app, out, ch):
    """What Beamfind kept, as times and volts."""
    store = app.capture_store
    kept = _load_waveform(store, store.get(out.structured_content["capture_id"]), ch)
    return kept.times(), kept.volts()


@pytest.mark.parametrize("percent,points", [(20, 500), (80, 5000)])
@pytest.mark.parametrize("usb", [False, True])
@pytest.mark.parametrize("mode,step", [("SAMple", 1.0), ("AVErage", 1 / 256)])
async def test_a_recording_has_the_signals_volts_at_their_times(
    bench, mode, step, percent, points, usb
):
    """Two channels, each with an offset and a position of its own. The trigger is where the
    first one rises through 0 V, and that's time 0. Another program left its own encoding and
    short names behind."""

    def panel(sim):
        sim.signals["CH2"] = Signal("sine", 0.05, 250.0)
        for header, value in (
            ("ACQuire:MODe", mode),
            ("DATa:ENCdg", "SRIbinary"),
            ("VERBose", "OFF"),
            ("HORizontal:RECORDLength", str(points)),
            ("HORizontal:TRIGger:POSition", str(percent)),
            ("CH1:OFFSet", "0.1"),
            ("CH1:POSition", "-1.5"),
            ("CH2:SCAle", "0.02"),
            ("CH2:POSition", "1"),
            ("SELect:CH2", "ON"),
        ):
            sim.turn(header, value)

    async with bench(panel, usb=usb) as (call, sim, app, _):
        out = await call("capture", channels=["CH1", "CH2"])
        record = sim.records[-1]
        truth = record.at + record.times()
        for ch, volts, hertz, code in (
            ("CH1", 0.5, 1000, 0.2 / 25),
            ("CH2", 0.05, 250, 0.02 / 25),
        ):
            times, kept = recorded(app, out, ch)
            assert len(times) == points
            assert np.allclose(times, record.times(), atol=1e-9)
            assert times[0] <= -0.99 * percent / 100 * points / 50 * 1e-3
            wanted = volts * np.sin(2 * np.pi * hertz * truth)
            assert np.abs(kept - wanted).max() <= 0.51 * step * code
            assert fields(out, "summaries", ch)["clipped"] == 0
        assert "delay_s" not in fields(out, "settings", "timebase")
        # And once more, when no setup is saved first.
        sim.turn("VERBose", "OFF")
        await call("capture", channels=["CH1"])


async def test_each_capture_is_a_new_record_however_fast(bench):
    """Every other one is over within RUN's own message, with a count of 1 as before."""
    async with bench(lambda s: s.turn("HORizontal:MAIn:SCAle", "1E-6")) as r:
        call, sim, _, _ = r
        sim.signals["CH1"] = Signal("sine", 0.5, 1e5)
        for stop_after in ("RUNSTop", "SEQuence") * 2:
            sim.turn("ACQuire:STOPAfter", stop_after)
            before = len(sim.records)
            await call("capture", channels=["CH1"])
            assert len(sim.records) > before
            # RUN/STOP at the panel does what it did.
            assert sim.settings["ACQuire:STOPAfter"] == stop_after.upper()


DEEP = (("HORizontal:RECORDLength", "50000"),)  # a hundred screens
SHOW = tuple((f"SELect:CH{n}", "ON") for n in (2, 3))


@pytest.mark.parametrize("tool", ["capture", "arm"])
@pytest.mark.parametrize(
    "model,turns,why",
    [
        ("TDS 784C", [("DISplay:MODe", "INStavu")], "a Single never ends"),
        ("TDS 784C", [("HORizontal:FASTframe:STATE", "ON")], "FastFrame is on"),
        ("TDS 784C", [("HORizontal:EXTDACQ", "ON")], "extended acquisition"),
        ("TDS 784C", [("HORizontal:MODe", "DELAYEd")], "delayed time base"),
        ("TDS 784C", [("HORizontal:FITtoscreen", "ON")], "Fit to Screen is on"),
        (
            "TDS 784C",
            [("ACQuire:MODe", "ENVelope")],
            "acquisition mode read 'ENVELOPE'",
        ),
        ("TDS 784C", [("HORizontal:MAIn:SCAle", "5E-9")], "below 12.5 ns"),
        ("TDS 784C", [*SHOW, ("HORizontal:MAIn:SCAle", "25E-9")], "below 50 ns"),
        ("TDS 540C", [("HORizontal:MAIn:SCAle", "12.5E-9")], "below 25 ns"),
        ("TDS 784C", [*DEEP, ("HORizontal:MAIn:SCAle", "0.5")], "over the 120 s limit"),
        ("TDS 754C", [*SHOW, ("HORizontal:MAIn:SCAle", "25E-9")], "below 50 ns"),
    ],
)
async def test_what_wouldnt_be_one_record_is_refused_before_anything_changes(
    bench, model, turns, why, tool
):
    async with bench(model=model) as (call, sim, _, _):
        for turn in turns:
            sim.turn(*turn)
        before = dict(sim.settings)
        assert why in await call(tool, fails=True, channels=["CH1"])
        assert sim.settings == before and "ACQuire:STATE RUN" not in sim.received


async def test_a_fast_record_with_the_points_between_worked_out(bench):
    """With Repetitive Signal off one acquisition is a record at any time per division."""
    async with bench(lambda s: s.turn("HORizontal:MAIn:SCAle", "5E-9")) as r:
        call, sim, _, _ = r
        sim.signals["CH1"] = Signal("sine", 0.5, 1e7)
        await call("capture", fails=True, channels=["CH1"])
        sim.turn("ACQuire:REPEt", "OFF")
        out = await call("capture", channels=["CH1"])
        assert fields(out, "summaries", "CH1")["dt"] == pytest.approx(0.1e-9)
        assert "1e-10 s apart" in str(fields(out, "notes"))
        assert "samples every 2.5e-10 s" in str(fields(out, "notes"))
        sim.turn("HORizontal:MAIn:SCAle", "12.5E-9")
        out = await call("capture", channels=["CH1"])
        assert "s apart" not in str(fields(out, "notes"))
        # It goes by the channels that will be on.
        sim.turn("ACQuire:REPEt", "ON")
        why = await call("capture", fails=True, channels=["CH1", "CH2"])
        assert "with 2 channels on" in why and "below 25 ns" in why


async def test_a_read_from_the_screen_gives_that_record_whatever_was_set_since(bench):
    """The volts and times are its own. A channel that it doesn't have, and a record length
    or a mode that it wasn't made with, are refused."""
    async with bench() as (call, sim, app, _):
        first = await call("capture", channels=["CH1"])
        screen = {"channels": ["CH1"], "record": "on_screen"}
        for turns, says in (
            (
                [("CH1:SCAle", "1"), ("HORizontal:MAIn:SCAle", "1E-4")],
                "The settings shown are the scope's now",
            ),
            ([("CH1:POSition", "2"), ("CH1:OFFSet", "0.5")], "count reads 0"),
        ):
            for turn in turns:
                sim.turn(*turn)
            again = await call("capture", **screen)
            assert says in str(fields(again, "warnings"))
            for one, two in zip(
                recorded(app, first, "CH1"), recorded(app, again, "CH1"), strict=True
            ):
                assert np.array_equal(one, two)
        await call("capture", channels=["CH1"])
        sim.turn("SELect:CH2", "ON")
        both = screen | {"channels": ["CH1", "CH2"]}
        assert "or isn't part of it" in await call("capture", fails=True, **both)
        sim.turn(
            "CH1:POSition", "1"
        )  # the count is 0 now, and CH1 still has its record
        assert "or isn't part of it" in await call("capture", fails=True, **both)
        why = await call("capture", fails=True, **screen | {"channels": ["CH2"]})
        assert "or CH2 was turned on after it, or CH2 was off the scale" in why
        sim.turn("HORizontal:FASTframe:STATE", "ON")
        assert "aren't one record" in await call("capture", fails=True, **screen)
        sim.turn("HORizontal:FASTframe:STATE", "OFF")
        sim.turn("HORizontal:RECORDLength", "1000")
        assert "has 500 points" in await call("capture", fails=True, **screen)


@pytest.mark.parametrize("mode", ["SAMple", "AVErage"])
async def test_a_signal_below_the_screen_is_a_clipped_recording(bench, mode):
    """Its samples look like those of a channel that isn't in the record. In a new capture
    the channel was on, so they count as clipped. From the screen nobody can tell."""

    def low(sim):
        sim.signals |= {"CH1": Signal("dc", -3.0), "CH2": Signal("sine", 0.5, 1000.0)}
        sim.turn("ACQuire:MODe", mode)
        sim.turn("SELect:CH2", "ON")
        sim.turn("TRIGger:MAIn:EDGE:SOUrce", "CH2")

    async with bench(low) as (call, _, _, _):
        out = await call("capture", channels=["CH1"])
        assert fields(out, "summaries", "CH1")["clipped"] == 500
        assert "or the channel was off as the record was taken" in srv.text(out)
        why = await call("capture", fails=True, channels=["CH1"], record="on_screen")
        assert "off the scale throughout in it, or isn't part of it" in why
        assert "new capture" in why and "back on the screen" in why


@pytest.mark.parametrize("usb", [False, True])
async def test_an_armed_scope_gives_its_record_to_the_fetch(bench, usb):
    async with bench(lambda s: s.signals.update(CH1=Signal()), usb=usb) as (
        call,
        sim,
        app,
        clock,
    ):
        await call("arm", channels=["CH1"])
        sim.signals["CH1"] = Signal("sine", 0.5, 1000.0)
        clock.sleep(1)
        sim.turn("HORizontal:MODe", "INTENSIFied")  # which records the same
        out = await call("fetch")
        assert fields(out, "trigger") == "triggered"
        assert np.ptp(recorded(app, out, "CH1")[1]) == pytest.approx(1, abs=0.02)
        assert sim.settings["TRIGger:MAIn:MODe"] == "AUTO"
        assert sim.settings["ACQuire:STOPAfter"] == "RUNSTOP"


@pytest.mark.parametrize("tool", ["capture", "arm"])
async def test_a_record_that_more_channels_make_shorter_isnt_started(bench, tool):
    """It would be refused in the end, and the transient would be lost."""
    length = "HORizontal:RECORDLength", "250000"
    async with bench(lambda s: s.turn(*length)) as (call, sim, _, _):
        sim.signals["CH1"] = Signal()
        three = {"channels": ["CH1", "CH2", "CH3"]}
        assert "from 250000 to 130000" in await call(tool, fails=True, **three)
        assert "ACQuire:STATE RUN" not in sim.received
        await call("arm", **three)


async def test_a_new_scale_that_moves_the_trigger_level_says_so(bench):
    async with bench(lambda s: s.turn("TRIGger:MAIn:LEVel", "0.25")) as r:
        out = await r[0]("configure", channels={"CH1": {"volts_per_div": 0.5}})
        assert "changed from 0.25 V to 0.24 V" in str(fields(out, "notes"))


async def test_a_lost_reply_says_what_the_trigger_mode_was(bench):
    """Nothing more is sent then, so it stays at normal, which the next call would take
    for the user's."""
    async with bench() as (call, sim, _, _):
        hear = sim.hear

        def deaf(data, end):
            heard = hear(data, end)
            if b"WAVFrm?" in data:
                sim._reply = None
            return heard

        sim.hear = deaf
        why = await call("capture", fails=True, channels=["CH1"])
        assert sim.settings["TRIGger:MAIn:MODe"] == "NORMAL"
        assert "trigger mode was auto" in why and "scope_configure" in why


async def test_nothing_starts_if_the_position_cant_be_read(bench):
    """Writing it again is what sets the count to 0, and a guess would move the trace."""
    async with bench() as (call, sim, _, _):
        sim.settings["CH1:POSition"] = "?"
        why = await call("capture", fails=True, channels=["CH2"])
        assert "couldn't read CH1's position" in why
        assert sim.settings["CH1:POSition"] == "?"
        assert "ACQuire:STATE RUN" not in sim.received


async def test_a_slow_scope_still_has_the_time(bench, monkeypatch):
    """At its worst on the bench: 40 ms an answer over Wi-Fi, 5.5 s for the setup, and 5.3 s
    after each channel that's turned on."""

    def slow(sim):
        sim.reply_s = 0.04

    monkeypatch.setattr("beamfind.sim.tek_tds.SETUP_S", 5.5)
    every = ["CH1", "CH2", "CH3", "CH4"]
    async with bench(slow) as (call, _, _, _):
        out = await call("capture", channels=every, timeout_s=0, if_no_trigger="force")
        assert fields(out, "channels_turned_on") == every[1:]


@pytest.mark.parametrize(
    "old,new,why",
    [
        (b'"Ch1,', b'"Ch2,', "says that it is 'Ch2,"),
        (b" 500 points", b" 5000 points", "has 5000 points"),
        (b"Sample mode", b"Pk Detect mode", "Pk detect mode"),
        (b"PT_FMT Y", b"PT_FMT ENV", "Beamfind reads Sample"),
        (b"BYT_NR 1;", b"BYT_NR 2;", "BYT_NR 2, not 1"),
        (b"NR_PT 500", b"NR_PT 499", "499 points of 1 bytes"),
        (b";:CURVE #3500", b";:CURVE #3501", "declares 501 bytes"),
        (b"XINCR", b"XWHAT", "its fields are"),
        (b"PT_OFF 250", b"PT_OFF ?", "when its first point was"),
        (b'YUNIT "Volts"', b'YUNIT "Amps"', 'YUNIT isn\'t "Volts"'),
    ],
)
async def test_a_transfer_that_isnt_the_record_asked_for_isnt_kept(
    bench, monkeypatch, old, new, why
):
    async with bench() as (call, sim, app, _):
        given = sim._wavfrm

        def spoiled(*args):
            reply = given(*args)
            assert old in reply
            return reply.replace(old, new, 1)

        monkeypatch.setattr(sim, "_wavfrm", spoiled)
        assert why in await call("capture", fails=True, channels=["CH1"])
        assert app.capture_store.list() == []


async def test_a_restore_sends_what_differs_and_names_what_it_never_sends(bench):
    """An input's 50 ohms go off, and never on. A scale moves the trigger's level, so that goes last."""

    def panel(sim):  # the level reads as TTL
        sim.turn("TRIGger:MAIn:LEVel", "1.4")
        sim.turn("TRIGger:MAIn:TYPe", "PULse")
        sim.turn("VERBose", "OFF")
        sim.turn("CH4:IMPedance", "FIFty")

    async with bench(panel) as r:
        call, sim, _, _ = r
        kept = dict(sim.settings)
        saved = fields(await call("setup_snapshot"), "setup", "id")
        for turn in (
            ("CH1:SCAle", "2"),
            ("CH1:OFFSet", "9"),
            ("SELect:CH3", "ON"),
            ("ACQuire:MODe", "AVErage"),
            ("HORizontal:RECORDLength", "50000"),
            ("DISplay:MODe", "INStavu"),
            ("CH2:IMPedance", "FIFty"),
            ("CH4:IMPedance", "MEG"),
            ("TRIGger:MAIn:TYPe", "EDGE"),
        ):
            sim.turn(*turn)
        sim.received.clear()
        out = await call("setup_restore", setup_id=saved)
        after = dict(sim.settings)
        inputs = [each.pop("CH4:IMPedance") for each in (after, kept)]
        assert inputs == ["MEG", "FIFTY"]
        its_own = {"VERBose": 0}
        assert after | its_own == kept | its_own
        assert fields(out, "running") is False
        notes = str(fields(out, "notes"))
        assert "CH4:IMPEDANCE (MEG, saved as FIFTY)" in notes
        assert "scope_configure switches an input's 50 ohms on" in notes
        assert "CH2 went from 50 ohms" in notes and "CH4 went" not in notes
        assert not [c for c in fields(out, "changed") if "not read" in c.values()]
        sent = [text for text in sim.received if "?" not in text]
        assert len(set(sent)) < 15
        assert [m for m in sent if "IMP" in m.upper()] == ["CH2:IMPedance MEG"]
