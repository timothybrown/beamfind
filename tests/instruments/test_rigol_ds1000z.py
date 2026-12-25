"""The Rigol DS1000Z family on the type of scope that doesn't count its records, over its
simulated scope, through the server. ``scope_truth`` judges what a read of the screen
says by what the simulator knows of it."""

import json
import re
from contextlib import asynccontextmanager

import pytest
import test_server as srv
from conftest import FakeClock
from scope.conformance import CHECKS, DeviceTap, run_conformance
from scope_truth import Claim, ClaimedChannel, Judge

from beamfind import app as app_module
from beamfind.app import App
from beamfind.capture_tools import _load_waveform
from beamfind.config import BenchConfig
from beamfind.instruments._rigol_ds1000z import RigolDS1000Z
from beamfind.instruments.base import ToolError
from beamfind.instruments.loader import load_drivers
from beamfind.sim.rigol_ds1000z import Answers, Signal, SimRigolDS1000Z

pytestmark = pytest.mark.anyio
DATA = ":WAVeform:DATA?"


@pytest.fixture(name="bench")
def rigol_bench(tmp_path, unit_config, monkeypatch):
    @asynccontextmanager
    async def start(**answers):
        unit = unit_config(
            name="scope",
            driver=RigolDS1000Z.model,
            usb_serial="1234567",
            instrument_serial="1234567",
            limits={},
            wiring={},
            unconfirmed=True,
        )
        drivers = load_drivers(None) | {RigolDS1000Z.model: RigolDS1000Z}
        monkeypatch.setattr(app_module, "load_drivers", lambda folder: drivers)
        clock = FakeClock()
        answers = Answers(**({"recovers_by": "reopen"} | answers))
        sim = SimRigolDS1000Z(clock=clock.monotonic, answers=answers)
        sim.reply_delay_s = 0.001
        tap = DeviceTap(sim)
        app = App(
            BenchConfig(units={"scope": unit}, state_dir=tmp_path),
            simulate=True,
            sims={"scope": tap},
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
                    out = await client.call_tool(tool, args)
                    assert out.is_error is fails, srv.text(out)
                    return srv.text(out) if fails else out.structured_content

                yield call, sim, tap, app, clock

    return start


def make_sim(*, clock, serial):
    """Its status is current: how the tools wait for a late one is tested below."""
    answers = Answers(stale_s=0.0, recovers_by="reopen")
    return SimRigolDS1000Z(serial=serial, clock=clock, answers=answers)


@pytest.mark.parametrize("check", list(CHECKS))
async def test_conformance(check, tmp_path):
    await run_conformance(
        RigolDS1000Z,
        make_sim,
        tmp_path=tmp_path,
        only=check,
        channel_off=lambda sim, ch: sim.panel_set(f"CHAN{ch[2:]}", on=False),
        error_read=(":SYSTem:ERRor?",),
        learn_add=lambda text, added: text + added,
    )


@pytest.mark.parametrize(
    "name,taken",
    [
        ("DS1054Z", "DS1054Z"),
        ("DS1104Z", "DS1104Z"),
        ("DS1074Z Plus", "DS1074Z Plus"),
        ("DS1104Z-PLUS", "DS1104Z Plus"),
        ("DS1104Z-S Plus", ToolError("signal generator")),
        ("ds1074z-s-plus", ToolError("signal generator")),
        ("DS1074Z", ToolError("only as a DS1074Z Plus")),
        ("MSO1104Z", ToolError("no digital channels")),
        ("DS1202Z-E", ToolError("isn't one this driver lists")),
    ],
)
def test_only_the_guides_models_without_a_generator(unit_config, name, taken):
    driver = RigolDS1000Z(unit_config(name="scope", driver="rigol_ds1000z", limits={}))
    reply = f"RIGOL TECHNOLOGIES,{name},{driver.unit.instrument_serial},00.04.03.SP2"
    if isinstance(taken, str):
        assert driver.check_identity(reply).row.idn_model == taken
        return
    with pytest.raises(ToolError, match=str(taken)):
        driver.check_identity(reply)


async def test_an_amps_channel_and_an_inverted_one_say_so_everywhere(bench):
    async with bench() as (call, sim, tap, _, clock):
        assert tap.received == ["*IDN?"]  # nothing more until somebody's first call
        sim.panel_set("CHAN1", unit="AMP", invert=True)
        sim.locked, sim.errors[:] = True, [-113]
        sim.put("CHAN1", Signal("square", 2.0, 0.0, hz=1e5))
        clock.sleep(1)
        status = await call("scope_status")
        assert "The scope had this error from before: -113" in str(status["notes"])
        assert "keys at the scope's panel are locked" in str(status["notices"])
        assert sim.locked and all("?" in message for message in tap.received)
        assert "CH1's numbers are in A, not in volts." in status["notices"]
        assert any("CH1 is inverted" in notice for notice in status["notices"])
        assert "triggered" not in json.dumps(status) and status["scope_says"] == "TD"
        assert "CH1's scale_per_div can't be 3 A" in await call(
            "scope_configure", fails=True, channels={"CH1": {"scale_per_div": 3.0}}
        )
        out = await call("scope_configure", channels={"CH1": {"offset": 0.5}})
        assert out["settings"]["CH1 offset"]["accepted"] == 0.5
        assert "CH1's numbers are in A, not in volts." in out["notes"]
        clock.sleep(1)
        screen = await call("scope_capture", record="on_screen")
        assert "CH1's numbers are in A, not in volts." in screen["notes"]
        named = {"capture_id": screen["capture_id"]}
        info = await call("capture_info", **named)
        window = await call(
            "capture_window", **named, channel="CH1", start_s=-1, stop_s=1
        )
        numbers = screen["channels"]["CH1"]
        kept = info["channels"]["CH1"]
        for said in (status["channels"]["CH1"], numbers, kept):
            assert (said["unit"], said["inverted"]) == ("A", True)
        assert window["unit"] == "A" and "opposite sign" in window["notes"][0]
        # What a read of the store works out is what the read itself gave.
        assert (numbers["min"], numbers["max"]) == pytest.approx((-2, 0), abs=0.05)
        assert min(window["buckets"]["min"]) == pytest.approx(numbers["min"])
        assert all(kept["summary"][n] == numbers[n] for n in ("min", "max", "clipped"))
        shown = json.dumps([status["channels"]["CH1"], numbers, out, window])
        assert "volts_" not in shown and '"volts"' not in shown and " V" not in shown
        assert kept["summary"]["volts_per_div"] is kept["summary"]["offset_v"] is None


def channel(**settings):
    return {"channels": {"CH1": settings}}


# What is so before, what is asked, and what the refusal says or what else changes.
@pytest.mark.parametrize(
    "before,asked,found",
    [
        ({}, channel(probe_ratio=3.0), "nearest it can be: 2 and 5"),
        ({}, channel(scale_per_div=0.3), "nearest it can be: 0.2 V and 0.5 V"),
        ({"fine": True}, channel(scale_per_div=0.3), {}),
        ({}, channel(scale_per_div=200.0), "10X probe, it goes from 0.01 V to 100 V"),
        ({}, channel(scale_per_div=100.0), {}),
        ({}, channel(probe_ratio=1.0, scale_per_div=0.01), {}),
        ({}, channel(probe_ratio=1.0, scale_per_div=20.0), "from 0.001 V to 10 V"),
        ({}, channel(offset=20.0), {"trigger level": (0.0, -15.0)}),
        ({}, channel(offset=20.5), "1 V per division, it goes from -20 V to 20 V"),
        ({}, channel(offset=1000.0, scale_per_div=5.0), None),
        ({}, channel(offset=20.0, probe_ratio=1.0), "0.1 V per division, it goes from -2 V"),
        (
            {"offset": 10.0, "level": -9.0},
            channel(probe_ratio=1.0),
            {
                "CH1 scale_per_div": (1.0, 0.1),
                "CH1 offset": (10.0, 1.0),
                "trigger level": (-9.0, -0.9),
            },
        ),
        ({}, {"timebase": {"seconds_per_div": 3e-3}}, "0.002 s and 0.005 s"),
        ({}, {"timebase": {"seconds_per_div": 5e-9}}, None),
        ({}, {"timebase": {"record_length": 120_000}}, None),
        ({}, {"timebase": {"record_length": 1_200_000}}, "120000 with one channel on"),
        (
            {},
            channel(enabled=True)
            | {"timebase": {"record_length": 60_000}},
            "12000 or 120000 with one channel on",
        ),
        (
            {},
            {"channels": {"CH2": {"enabled": True}}, "timebase": {"record_length": 60_000}},
            None,
        ),
        ({}, {"timebase": {"offset_s": 1.5}}, "running, it goes from -0.006 s to 1 s"),
        ({}, {"timebase": {"offset_s": 1.5, "seconds_per_div": 0.2}}, None),
        ({"stopped": True}, {"timebase": {"offset_s": 1.005}}, {}),
        ({"offset": 1.0}, {"trigger": {"level": 4.5}}, "from -6 V to 4 V"),
        ({"offset": 1.0}, {"trigger": {"level": -6.0}}, {}),
        ({}, {"trigger": {"level": 8.0}} | channel(scale_per_div=2.0), {}),
        ({}, {"trigger": {"source": "line", "level": 1.0}}, "a channel as its source"),
        ({}, {"trigger": {"holdoff_s": 1e-9}}, "1.6e-08 s to 10 s"),
        ({"type": "PULS"}, {"trigger": {"level": 1.0}}, "so name one"),
        (
            {"type": "PULS"},
            {"trigger": {"source": "CH1", "slope": "either", "level": 1.0}},
            None,
        ),
        ({"stopped": True}, {"trigger": {"mode": "normal"}}, {"running": (False, True)}),
        ({"stopped": True}, {"run": True}, {}),
        ({}, {"run": False}, {}),
        ({}, {"acquisition": {"mode": "peak"}}, {}),
    ],
)  # fmt: skip
async def test_a_setting_is_checked_read_back_and_what_it_drags_along(
    bench, before, asked, found
):
    async with bench() as (call, sim, tap, _, clock):
        sim.panel_set(time_scale=1e-3)
        if before.get("fine"):
            sim.panel_set("CHAN1", vernier=True)
        if "offset" in before:
            sim.panel_set("CHAN1", offset=before["offset"])
        if "level" in before:
            sim.panel_set(level=before["level"])
        if "type" in before:
            sim.panel_set(trigger_type=before["type"])
        if before.get("stopped"):
            sim.panel_run_stop()
        clock.sleep(2)
        if isinstance(found, str):
            assert found in await call("scope_configure", fails=True, **asked)
            assert all("?" in message for message in tap.received)
            return
        out = await call("scope_configure", **asked)
        assert out["settings"] and all(
            setting["requested"] == pytest.approx(setting["accepted"])
            for setting in out["settings"].values()
        )
        if found is not None:
            assert {
                name: (change["before"], change["after"])
                for name, change in out["also_changed"].items()
                if name != "timebase sample_rate_hz"
            } == {name: pytest.approx(change) for name, change in found.items()}


async def test_a_set_that_the_scope_didnt_take_is_an_error_with_both_values(bench):
    async with bench() as (call, sim, tap, _, clock):
        tap.drop = lambda message: message.startswith(":CHANnel1:SCALe ")
        said = await call(
            "scope_configure", fails=True, channels={"CH1": {"scale_per_div": 0.5}}
        )
        assert "CH1 scale_per_div reads 1 V, and 0.5 V was asked for" in said
        tap.drop = None
        sim.panel_run_stop()  # and then a new record length waits for the next start
        clock.sleep(2)
        length = {"timebase": {"record_length": 12_000}}
        said = await call("scope_configure", fails=True, **length)
        assert "reads auto, and 12000 was asked for" in said and "run true" in said
        out = await call("scope_configure", run=True, **length)
        assert out["settings"]["timebase record_length"]["accepted"] == 12_000
        # What the first of these sets decides the range of the second.
        later = {"timebase": {"seconds_per_div": 1e-3, "offset_s": 1.5}}
        said = await call("scope_configure", fails=True, **later)
        assert (
            "it goes from -0.006 s to 1 s" in said and "sent before the failure" in said
        )
        assert not any(m.startswith(":TIMebase:OFFSet ") for m in tap.received)
        # A level only goes with a channel, and may get no answer without one.
        await call("scope_configure", trigger={"source": "line"})
        mark = len(tap.received)
        await call("scope_status")
        assert ":TRIGger:EDGe:LEVel?" not in tap.received[mark:]
        # Or CH1's points would pass for CH2's.
        await call("scope_configure", channels={"CH2": {"enabled": True}})
        tap.drop = lambda message: re.match(r":WAVeform:SOURce \D+2", message)
        said = await call("scope_capture", fails=True, record="on_screen")
        assert "didn't take the waveform's source" in said


def turn(sim, scale=2.0):
    sim.panel_set("CHAN1", scale=scale)


# What somebody does just before the scope is asked for a channel's points, by how many
# times it was asked, what the result says first, and which channels it has.
@pytest.mark.parametrize(
    "answers,runs,acts,first,has",
    [
        ({}, False, {}, "The scope read as stopped before and after", "CH1 CH2"),
        ({"line_feed": False}, False, {}, "The scope read as stopped", "CH1 CH2"),
        ({}, True, {}, "The scope ran while it was read", "CH1 CH2"),
        ({}, False, {1: turn}, "CH1 scale_per_div from 1 V to 2 V", "CH1 CH2"),
        (
            {},
            False,
            {1: turn, 2: lambda sim: turn(sim, 5.0)},
            "CH1 is left out: somebody was changing it",
            "CH2",
        ),
        (
            {},  # its status still reads as stopped, and the second channel is newer
            False,
            {2: lambda sim: (sim.panel_run_stop(), sim.clock.__self__.sleep(0.5))},
            "unless somebody started the scope",
            "CH1 CH2",
        ),
        (
            {"missing_channel": "noise"},
            False,
            {0: lambda sim: sim.panel_set("CHAN3", on=True)},
            "CH3 is left out: its numbers don't fit its scale",
            "CH1 CH2",
        ),
        ({}, False, {0: lambda sim: sim.panel_set(zoom=True)}, "its zoom is on", None),
        ({}, False, {0: lambda sim: sim.panel_set(time_mode="XY")}, "mode is XY", None),
        (
            {"missing_channel": "empty"},
            False,
            {0: lambda sim: sim.panel_set("CHAN3", on=True)},
            "CH3's points came as 0 bytes",
            None,
        ),
    ],
)
async def test_the_screens_points_are_one_record_or_the_result_says_they_may_not_be(
    bench, answers, runs, acts, first, has
):
    async with bench(**answers) as (call, sim, tap, app, clock):
        sim.panel_set("CHAN2", on=True)
        sim.panel_set(time_scale=1e-3)
        # The first goes off the screen at both ends, and no two records look alike.
        sim.put("CHAN1", Signal("sine", 7.0, -7.0, hz=130, noise=3))
        sim.put("CHAN2", Signal("square", 2.0, 0.0, hz=333, noise=3))
        clock.sleep(2)
        if not runs:
            sim.panel_run_stop()
        clock.sleep(2)
        await call("scope_status")  # the first result begins with the notice
        if 0 in acts:
            acts[0](sim)
        asked = 0

        def before(message):
            nonlocal asked
            if message == DATA:
                asked += 1
                if asked in acts:
                    acts[asked](sim)

        tap.before = before
        began = clock.now
        if has is None:
            assert first in await call("scope_capture", fails=True, record="on_screen")
            assert app.capture_store.list() == []
            return
        out = await call("scope_capture", record="on_screen")
        assert first in out["notes"][0]
        assert any("How old it is and what triggered it" in n for n in out["notes"])
        assert not re.search(r"\b(new|captured)\b", json.dumps(out), re.IGNORECASE)
        assert " ".join(out["channels"]) == has
        with app.capture_store.reader(out["capture_id"]) as record:
            waves = {
                ch: _load_waveform(app.capture_store, record, ch)
                for ch in out["channels"]
            }
            assert record.notes == out["notes"]
        claim = Claim(
            about=tuple(f"CHAN{ch[2:]}" for ch in waves),
            channels={
                f"CHAN{ch[2:]}": ClaimedChannel(wf.volts(), wf.t0, wf.dt)
                for ch, wf in waves.items()
            },
            screen=True,
        )
        wrong = Judge().judge(sim, began, claim)
        several = "samples: they are of several records"
        if first.startswith("unless somebody"):
            assert wrong == [several]  # so the word that they may be is needed
        elif "different moments" in str(out["notes"]):
            assert wrong in ([], [several])
        else:
            assert wrong == []
        if "CH1" in waves and 1 not in acts:
            ends = (waves["CH1"].codes == -128) | (waves["CH1"].codes == 127)
            assert 0 < ends.sum() == out["channels"]["CH1"]["clipped"]
            window = await call(
                "capture_window",
                capture_id=out["capture_id"],
                channel="CH1",
                start_s=-1,
                stop_s=1,
                max_points=1200,
            )
            assert window["mode"] == "screen"
            assert window["volts"].count(None) == ends.sum()


async def test_a_picture_that_is_cut_off_or_spoiled_is_an_error(bench):
    async with bench() as (call, _, tap, _, _):
        out = await call("scope_screenshot")
        assert (out["running"], out["trigger_state"]) == (True, "unknown")
        size = out["bytes"]
        for spoil in (
            lambda png: png[:-12],  # its last part
            lambda png: png[: size // 2],
            lambda png: png[:60] + bytes([png[60] ^ 1]) + png[61:],
        ):

            def rewrite(message, spoil=spoil):
                def spoiled(reply):
                    digits = int(reply[1:2])
                    png = spoil(reply[2 + digits :].removesuffix(b"\n"))
                    return b"#9%09d%s\n" % (len(png), png)

                return spoiled if message.startswith(":DISPlay:DATA?") else None

            tap.rewrite = rewrite
            said = await call("scope_screenshot", fails=True)
            assert "broken or cut off" in said


async def test_a_lost_reply_at_any_step_keeps_nothing_and_the_next_call_works(bench):
    async with bench() as (call, sim, tap, app, _):
        state = app.workers["scope"].state
        await call("scope_status")
        calls = {
            "scope_capture": {"record": "on_screen"},
            "scope_configure": {"run": False},
            "scope_screenshot": {},
        }
        for tool, args in calls.items():
            mark = len(tap.received)
            await call(tool, **args)
            kept = len(app.capture_store.list())
            for lost in dict.fromkeys(m for m in tap.received[mark:] if "?" in m):
                tap.drop = lambda message, lost=lost: message == lost
                said = await call(tool, fails=lost != ":SYSTem:ERRor?", **args)
                if lost != ":SYSTem:ERRor?":
                    assert tap.received[-1] == lost and "switch it off and on" in said
                    assert len(app.capture_store.list()) == kept
                assert state.health == "absent"
                tap.drop, mark = None, len(tap.received)
                assert (await call("scope_status"))["health"] == "ok"
                assert tap.received[mark] == "*IDN?"
                kept = len(app.capture_store.list())
        assert not any(event.kind == "clear" for event in sim.log)
