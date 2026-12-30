"""The Rigol DS1000Z family on the type of scope that doesn't count its records, over its
simulated scope, through the server. ``scope_truth`` judges what a read of the screen
says by what the simulator knows of it."""

import itertools
import json
import math
import re
from functools import partial
from unittest.mock import Mock

import pytest
from scope.conformance import CHECKS, run_conformance
from scope_bench import scope_bench, scope_unit
from scope_truth import Claim, ClaimedChannel, Judge

from beamfind.capture_tools import _load_waveform
from beamfind.instruments.base import ToolError
from beamfind.instruments.rigol_ds1000z import RigolDS1000Z, RigolDS1000ZS
from beamfind.scope.captures import SIGN_UNKNOWN
from beamfind.scope.uncounted import AGE
from beamfind.sim._scope_records import Signal
from beamfind.sim.rigol_ds1000z import Answers, SimRigolDS1000Z

pytestmark = pytest.mark.anyio
DATA = ":WAVeform:DATA?"


@pytest.fixture(name="bench")
def rigol_bench(tmp_path, unit_config, monkeypatch):
    def start(model="DS1054Z", **answers):
        answers = Answers(**({"recovers_by": "reopen"} | answers))
        return scope_bench(
            tmp_path,
            scope_unit(unit_config, RigolDS1000Z),
            RigolDS1000Z,
            lambda clock: SimRigolDS1000Z(model, clock=clock, answers=answers),
            monkeypatch,
        )

    return start


def make_sim(model, *, clock, serial):
    """Its status is current: how the tools wait for a late one is tested below. Its
    transport isn't the driver's own, and has no limit."""
    answers = Answers(stale_s=0.0, recovers_by="reopen", cut_after=math.inf)
    return SimRigolDS1000Z(model, serial=serial, clock=clock, answers=answers)


@pytest.mark.parametrize("family", [RigolDS1000Z, RigolDS1000ZS])
@pytest.mark.parametrize("check", list(CHECKS))
async def test_conformance(check, tmp_path, family):
    if family is RigolDS1000ZS and check == "waveform_read_is_marked_busy":
        pytest.skip("one with outputs mustn't be: test_with_generator.py")
    await run_conformance(
        family,
        partial(make_sim, family.models[1].idn_model),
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
        ("DS1104Z-S Plus", ToolError("its driver is rigol_ds1000z_s")),
        ("ds1074z-s-plus", ToolError("its driver is rigol_ds1000z_s")),
        ("DS1074Z", ToolError("only as a DS1074Z Plus")),
        ("MSO1104Z", ToolError("no digital channels")),
        ("DS1202Z-E", "DS1202Z-E"),
        ("DS1102Z-E", "DS1102Z-E"),
        ("DS1202Z", ToolError("isn't one this driver lists")),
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


async def test_one_with_two_channels_is_asked_only_what_it_answers(bench):
    """A question that gets no answer costs the connection."""
    async with bench("DS1202Z-E") as (call, sim, tap, _, _):
        sim.panel_set(source="EXT")
        status = await call("scope_status")
        assert [*status["channels"]] == ["CH1", "CH2"]
        trigger = status["trigger"]
        assert (trigger["source"], trigger["level"]) == ("external", None)
        missing = {"channels": ["CH3"], "record": "on_screen"}
        assert "no CH3" in await call("scope_capture", fails=True, **missing)
        ask = {"instrument": "scope", "command": ":CHANnel3:SCALe?"}
        assert "wasn't sent" in await call("command_query", fails=True, **ask)
        # A length that only four channels have: it leaves an error.
        length = {"timebase": {"record_length": 3000}}
        said = await call("scope_configure", fails=True, **length)
        assert "3000 was asked for" in said and sim.errors
        fast = await call("scope_configure", timebase={"seconds_per_div": 2e-9})
        assert fast["settings"]["timebase seconds_per_div"]["accepted"] == 2e-9
        out = await call("scope_capture", record="on_screen")
        assert out["channels"]["CH1"]["points"] == 1200
        assert tap.received.count("*IDN?") == 1 and sim.errors
        assert not any("nel3" in message for message in tap.received)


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
        sim.locked = False  # since then
        assert "are locked" not in str((await call("scope_status"))["notices"])
        assert "CH1's numbers are in A, not in volts." in status["notices"]
        assert any("CH1 is inverted" in notice for notice in status["notices"])
        assert "triggered" not in json.dumps(status) and status["scope_says"] == "TD"
        out = await call("scope_configure", channels={"CH1": {"scale_per_div": 3.0}})
        assert "3 A was asked for, and the scope took 2 A" in str(out["notes"])
        # A level is in its source's unit, also one that another setting moves.
        out = await call("scope_configure", trigger={"level": 0.25})
        assert out["settings"]["trigger level"]["unit"] == "A"
        assert "CH1's numbers are in A, not in volts." in out["notes"]
        out = await call("scope_configure", channels={"CH1": {"probe_ratio": 5.0}})
        assert out["also_changed"]["trigger level"]["unit"] == "A"
        await call("scope_configure", channels={"CH1": {"probe_ratio": 10.0}})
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
        tap.rewrite = lambda message: (
            (lambda _: b"?\n") if message == ":CHANnel1:INVert?" else None
        )
        unread = await call("scope_capture", record="on_screen")
        named = {"capture_id": unread["capture_id"], "channel": "CH1"}
        window = await call("capture_window", **named, start_s=-1, stop_s=1)
        assert SIGN_UNKNOWN in str(window["notes"])
        # What a read of the store works out is what the read itself gave.
        assert (numbers["min"], numbers["max"]) == pytest.approx((-2, 0), abs=0.1)
        assert min(window["buckets"]["min"]) == pytest.approx(numbers["min"])
        assert all(kept["summary"][n] == numbers[n] for n in ("min", "max", "clipped"))
        shown = json.dumps([status["channels"]["CH1"], numbers, out, window])
        assert "volts_" not in shown and '"volts"' not in shown and " V" not in shown
        assert kept["summary"]["volts_per_div"] is kept["summary"]["offset_v"] is None


def channel(**settings):
    return {"channels": {"CH1": settings}}


# What is so before, what is asked, and what the refusal says, or in a list what a note
# says, or what else changes.
@pytest.mark.parametrize(
    "before,asked,found",
    [
        ({}, channel(probe_ratio=3.0), "nearest it can be: 2 and 5"),
        ({}, channel(probe_ratio=10.000005), "can't be 10.000005"),
        ({}, channel(scale_per_div=0.3), ["0.3 V was asked for, and the scope took 0.2 V"]),
        ({}, channel(scale_per_div=0.5), {}),
        ({"fine": True}, channel(scale_per_div=0.3), {}),
        ({}, channel(scale_per_div=200.0), "200 V was asked for, and the scope took 1 V"),
        ({}, channel(scale_per_div=100.0), {}),
        ({}, channel(probe_ratio=2.0, scale_per_div=0.4), {}),
        ({}, channel(probe_ratio=2.0, scale_per_div=0.5), ["0.5 V was asked for, and the"]),
        ({}, channel(probe_ratio=1.0, scale_per_div=20.0), "the scope took 0.1 V"),
        ({}, channel(offset=20.0), {"trigger level": (0.0, -15.0)}),
        ({}, channel(offset=20.5), "20.5 V was asked for, and the scope took 0 V"),
        ({}, channel(offset=1000.0, scale_per_div=5.0), None),
        ({"reads": 0.32}, channel(offset=0.33), ["0.33 V was asked for, and the scope took"]),
        ({"reads": 0.32}, channel(offset=0.37), "0.37 V was asked for, and the scope took"),
        (
            {"offset": 10.0, "level": -9.0},
            channel(probe_ratio=1.0),
            {
                "CH1 scale_per_div": (1.0, 0.1),
                "CH1 offset": (10.0, 1.0),
                "trigger level": (-9.0, -0.9),
            },
        ),
        ({}, {"timebase": {"seconds_per_div": 3e-3}}, ["scope took 0.002 s"]),
        ({}, {"timebase": {"seconds_per_div": 5e-9}}, None),
        ({}, {"timebase": {"record_length": 1_200_000}}, None),
        ({}, {"timebase": {"record_length": 60_000}}, "and the scope took auto"),
        (
            {},
            {"channels": {"CH2": {"enabled": True}}, "timebase": {"record_length": 60_000}},
            None,
        ),
        ({}, {"timebase": {"offset_s": 1.5}}, "1.5 s was asked for, and the scope took 0 s"),
        ({}, {"timebase": {"offset_s": 1.5, "seconds_per_div": 0.2}}, None),
        ({"stopped": True}, {"timebase": {"offset_s": 1.005}}, {}),
        ({"offset": 1.0}, {"trigger": {"level": 4.5}}, "4.5 V was asked for"),
        ({"offset": 1.0}, {"trigger": {"level": -6.0}}, {}),
        ({}, {"trigger": {"level": 8.0}} | channel(scale_per_div=2.0), {}),
        ({}, {"trigger": {"source": "line", "level": 1.0}}, "and it can't be read"),
        ({}, {"trigger": {"holdoff_s": 1e-9}}, "below the minimum"),
        ({"type": "PULS"}, {"trigger": {"slope": "either", "level": 1.0}}, None),
        ({"stopped": True}, {"trigger": {"mode": "normal"}}, {"running": (False, True)}),
        ({"stopped": True}, {"run": True}, {}),
        ({}, {"run": False}, {}),
        ({}, {"run": False, "timebase": {"offset_s": 1.005}}, None),
        ({"stopped": True}, {"run": False, "trigger": {"mode": "normal"}}, {}),
        ({"sweep": "SING"}, {"run": True}, "in the single mode"),
        ({"time_mode": "ROLL"}, {"timebase": {"seconds_per_div": 0.5}}, "in the YT time mode"),
        ({"time_mode": "ROLL"}, {"acquisition": {"mode": "peak"}}, {}),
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
        for name in ("level", "sweep", "time_mode"):
            if name in before:
                sim.panel_set(**{name: before[name]})
        if "type" in before:
            sim.panel_set(trigger_type=before["type"])
        if before.get("stopped"):
            sim.panel_run_stop()
        if "reads" in before:  # its own grid
            tap.rewrite = lambda message: (
                (lambda reply: b"%.6e\n" % before["reads"])
                if message == ":CHANnel1:OFFSet?"
                else None
            )
        clock.sleep(2)
        if isinstance(found, str):
            assert found in await call("scope_configure", fails=True, **asked)
            return
        out = await call("scope_configure", **asked)
        if isinstance(found, list):
            assert found[0] in str(out["notes"])
            return
        assert out["settings"] and all(
            setting["requested"] == pytest.approx(setting["accepted"])
            for setting in out["settings"].values()
        )
        assert "was asked for" not in str(out["notes"])
        if found is not None:
            assert {
                name: (change["before"], change["after"])
                for name, change in out["also_changed"].items()
                if name != "timebase sample_rate_hz"
            } == {name: pytest.approx(change) for name, change in found.items()}
        # Its offset may get no answer in roll mode.
        rolls = "time_mode" in before
        assert (":TIMebase:OFFSet?" in tap.received) is not rolls


async def test_a_set_that_the_scope_didnt_take_is_an_error_with_both_values(bench):
    async with bench() as (call, sim, tap, _, clock):
        tap.drop = lambda message: message.startswith(":CHANnel1:SCALe ")
        scale = {"channels": {"CH1": {"scale_per_div": 0.5}}}
        said = await call("scope_configure", fails=True, **scale)
        assert "CH1 scale_per_div: 0.5 V was asked for, and the scope took 1 V" in said
        tap.drop = None
        sim.panel_run_stop()  # and then a new record length waits for the next start
        clock.sleep(2)
        length = {"timebase": {"record_length": 12_000}}
        said = await call("scope_configure", fails=True, **length)
        assert "12000 was asked for, and the scope took auto" in said
        assert "run true" in said
        out = await call("scope_configure", run=True, **length)
        assert out["settings"]["timebase record_length"]["accepted"] == 12_000
        # One bad value leaves the others set, and the error says so.
        both = {"timebase": {"seconds_per_div": 1e-3, "offset_s": 1.5}}
        said = await call("scope_configure", fails=True, **both)
        assert "changed timebase seconds_per_div from 1e-06 s to 0.001 s" in said


async def test_no_level_is_asked_for_while_the_source_isnt_a_channel(bench):
    """The scope may not answer, and the connection would be lost."""
    async with bench() as (call, _, tap, _, _):
        await call("scope_configure", trigger={"source": "line"})
        mark = len(tap.received)
        await call("scope_status")
        assert ":TRIGger:EDGe:LEVel?" not in tap.received[mark:]


async def test_one_channels_points_never_pass_for_anothers_or_come_twice(bench):
    async with bench() as (call, sim, tap, app, _):
        sim.panel_set("CHAN2", on=True)
        tap.drop = lambda message: re.match(r":WAVeform:SOURce \D+2", message)
        said = await call("scope_capture", fails=True, record="on_screen")
        assert "didn't take the waveform's source" in said
        tap.drop = None
        twice = {"record": "on_screen", "channels": ["CH1", "CH1"]}
        assert "name each channel once" in await call("scope_capture", True, **twice)
        assert app.capture_store.list() == []


COUNT = itertools.count(2)
SPELLED = itertools.cycle((b"1.000000e-05", b"+1.0E-5"))


# What CH1's reply to a query reads in place of the scope's own, and whether CH1 then has
# points that can be used. CH2 always has.
@pytest.mark.parametrize(
    "query,was,reads,usable",
    [
        (":WAVeform:PREamble?", b",1.000000e-05,", lambda: b",1.000000e-04,", False),
        (":WAVeform:PREamble?", b"0,0,1200,", lambda: b"0,2,1200,", False),  # memory's
        (":WAVeform:PREamble?", b"0,0,1200,", lambda: b"0,0,+1200,", True),
        (":WAVeform:PREamble?", b",", lambda: b", ", True),
        (":WAVeform:PREamble?", b"1.000000e-05", lambda: next(SPELLED), True),
        (":WAVeform:STOP?", b"1200", lambda: b"+1200", True),
        # The count of an average goes on while it's read.
        (":WAVeform:PREamble?", b",1200,1,", lambda: b",1200,%d," % next(COUNT), True),
    ],
)
async def test_a_channel_whose_numbers_read_back_wrong_is_left_out_alone(
    bench, query, was, reads, usable
):
    async with bench() as (call, sim, tap, _, clock):
        sim.panel_set("CHAN2", on=True)
        sim.panel_set(time_scale=1e-3)
        clock.sleep(2)

        def rewrite(message):
            sources = [m for m in tap.received if m.startswith(":WAVeform:SOURce ")]
            if message != query or not sources[-1].endswith("1"):
                return None
            return lambda reply: reply.replace(was, reads())

        tap.rewrite = rewrite
        out = await call("scope_capture", record="on_screen")
        assert out["left_out"] == ([] if usable else ["CH1"])


async def test_a_wait_ends_at_an_answer_that_says_nothing(bench):
    async with bench() as (call, _, tap, _, _):
        tap.rewrite = lambda message: (
            (lambda reply: b"?\n")
            if message == ":TRIGger:STATus?" and ":STOP" in tap.received
            else None
        )
        said = await call("scope_configure", fails=True, run=False)
        assert "run state read as none" in said
        assert tap.received[-1] == ":TRIGger:STATus?"


def channel_as_sent(out, ch):
    """What a result says of a channel's settings, by the simulator's names."""
    said = out["settings"]["channels"][ch]
    unit = {"V": "VOLT", "A": "AMP", "W": "WATT", "unknown": "UNKN"}[said["unit"]]
    return {
        "on": said["enabled"],
        "scale": said["scale_per_div"],
        "offset": said["offset"],
        "probe": said["probe_ratio"],
        "coupling": said["coupling"].upper(),
        "invert": said["inverted"],
        "unit": unit,
    }


def scope_as_sent(out):
    time, trigger = out["settings"]["timebase"], out["settings"]["trigger"]
    return {
        "time_scale": time["seconds_per_div"],
        "time_offset": time["offset_s"],
        "level": trigger["level"],
        "source": f"CHAN{trigger['source'][2:]}",
    }


def turn(sim, scale=2.0):
    sim.panel_set("CHAN1", scale=scale)


def start(sim):
    """Its status goes on reading as stopped for a while, and the next channel is newer."""
    sim.panel_run_stop()
    sim.clock.__self__.sleep(0.5)


# One question with twelve inputs, so it's one test, and most of its length is the table.
# What somebody does just before the scope is asked for a channel's points, by how many
# times it was asked, what the result says first, and which channels it has.
@pytest.mark.parametrize(
    "answers,runs,acts,first,has",
    [
        ({}, False, {}, "The channels were read one after another", "CH1 CH2"),
        ({"line_feed": False}, False, {}, "were read one after another", "CH1 CH2"),
        ({}, True, {}, "The scope ran while it was read", "CH1 CH2"),
        ({}, False, {1: turn}, "CH1 scale_per_div from 1 V to 2 V", "CH1 CH2"),
        (
            {},
            False,
            {1: lambda sim: sim.panel_set("CHAN1", unit="AMP")},
            "CH1's numbers are in A",
            "CH1 CH2",
        ),
        (
            {},
            False,
            {1: lambda sim: sim.panel_set(time_scale=2e-3)},
            "timebase seconds_per_div from 0.001 s to 0.002 s",
            "CH1 CH2",
        ),
        (
            {},
            False,
            {1: turn, 2: lambda sim: turn(sim, 5.0)},
            "CH1 is left out: somebody was changing it",
            "CH2",
        ),
        (
            {},
            False,
            {2: start},
            "were read one after another",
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
            "CH3 is left out: it came as 0 points, not 1200",
            "CH1 CH2",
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
        assert out["notes"][0].startswith(AGE) and "can show an older recording" in AGE
        assert first in " ".join(out["notes"])
        if not (runs or acts):  # nor that they're of one recording
            assert len(out["notes"]) == 2 and first in out["notes"][1]
        assert not re.search(r"\bnew\b(?! points)|\bcaptured", json.dumps(out))
        assert " ".join(out["channels"]) == has
        with app.capture_store.reader(out["capture_id"]) as record:
            waves = {
                ch: _load_waveform(app.capture_store, record, ch)
                for ch in out["channels"]
            }
            assert record.notes == out["notes"]
        changed = "Somebody changed" in str(out["notes"])  # and these are from before
        claim = Claim(
            about=tuple(f"CHAN{ch[2:]}" for ch in waves),
            channels={
                f"CHAN{ch[2:]}": ClaimedChannel(
                    wf.volts(),
                    wf.t0,
                    wf.dt,
                    {} if changed else channel_as_sent(out, ch),
                )
                for ch, wf in waves.items()
            },
            settings={} if changed else scope_as_sent(out),
            screen=True,
        )
        wrong = Judge().judge(sim, began, claim)
        several = "samples: they are of several records"
        if start in acts.values():
            assert wrong == [several]  # so the word that they may be is needed
        else:
            assert wrong in ([], [several] if runs else [])
        if "CH1" in waves and 1 not in acts:
            ends = (waves["CH1"].codes == -128) | (waves["CH1"].codes == 127)
            assert {-128, 127} <= set(waves["CH1"].codes.tolist())  # cut off at both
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
            assert window["volts"].count(None) == window["clipped"] == ends.sum()


async def test_a_picture_that_is_cut_off_or_spoiled_is_an_error(bench):
    async with bench() as (call, _, tap, _, _):
        out = await call("scope_screenshot")
        assert (out["running"], out["trigger_state"]) == (True, "unknown")
        size = out["bytes"]
        text = b"\0\0\0\4tEXta\0bcSUM?"  # as an owner's had, with a wrong checksum
        for spoil, kept in (
            (lambda png: png[:33] + text + png[33:], size),
            (lambda png: png[:33] + text.replace(b"tEXt", b"IDAT") + png[33:], 0),
            (lambda png: png[:-12], 0),  # its last part
            (lambda png: png[: size // 2], 0),
            (lambda png: png[:60] + bytes([png[60] ^ 1]) + png[61:], 0),
            (lambda png: png + b"\r\n", size + 2),  # which harms nothing
        ):

            def rewrite(message, spoil=spoil):
                def spoiled(reply):
                    digits = int(reply[1:2])
                    png = spoil(reply[2 + digits :].removesuffix(b"\n"))
                    return b"#9%09d%s\n" % (len(png), png)

                return spoiled if message.startswith(":DISPlay:DATA?") else None

            tap.rewrite = rewrite
            said = await call("scope_screenshot", fails=not kept)
            assert said["bytes"] == kept if kept else "broken or cut off" in said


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
                    assert "next step: If it waits for a trigger" in said
                    assert len(app.capture_store.list()) == kept
                assert state.health == "absent"
                tap.drop, mark = None, len(tap.received)
                assert (await call("scope_status"))["health"] == "ok"
                assert tap.received[mark] == "*IDN?"
                kept = len(app.capture_store.list())
        assert not any(event.kind == "clear" for event in sim.log)


async def test_a_direct_query_that_doesnt_apply_isnt_sent(bench):
    """The guide has it only for some triggers, or not in roll mode. A real one may keep
    silent, which costs the connection."""
    never = {
        ":TRIGger:HOLDoff?": {"trigger_type": "VID"},
        ":TRIGger:COUPling?": {"source": "AC"},
        ":TRIGger:NREJect?": {"trigger_type": "PULS"},
        ":TRIGger:EDGe:LEVel?": {"source": "AC"},
        ":TRIGger:EDGe:SLOPe?": {"trigger_type": "PULS"},
        ":TRIGger:EDGe:SOURce?": {"trigger_type": "PULS"},
        ":TIMebase:OFFSet?": {"time_mode": "ROLL"},
    }
    async with bench() as (call, sim, tap, _, _):
        for text, panel in never.items():
            ask = {"instrument": "scope", "command": text}
            await call("command_query", **ask)
            was = {name: getattr(sim.settings, name) for name in panel}
            sim.panel_set(**panel)
            mark = len(tap.received)
            said = await call("command_query", fails=True, **ask)
            assert "wasn't sent" in said and text not in tap.received[mark:], said
            sim.panel_set(**was)
        sim.panel_set(**never[text])  # it keeps silent only while it runs
        sim.panel_run_stop()
        await call("command_query", **ask)


# A new recording. The simulator numbers its own, so what a result calls new is checked
# against the one that the points came from.

STEP = Signal("step", 2.0, 0.0, at=1e9, noise=2)  # it never comes
SQUARE = Signal("square", 2.0, 0.0, hz=333, noise=2)


async def ready(call, sim, clock, signal=SQUARE, **settings):
    await call("scope_status")  # the first result begins with the notice
    sim.panel_set(**({"time_scale": 1e-3, "level": 1.0} | settings))
    sim.put("CHAN1", signal)
    clock.sleep(1)


def true_of(sim, out, began):
    """What a result says of its recording, or what it should have said."""
    record = sim.reads[-1].record
    if out["recording"] == "new":
        assert record.began >= began and record.filled == (0, record.settings.points)
        causes = {
            "trigger": "trigger or Force key",
            "force command": "forced by Beamfind",
        }
        assert out["trigger"] == causes[record.by]
        assert out["notes"][0].startswith("This is a new recording")
    else:
        assert out["trigger"] == "not known" and "can't tell whether" in out["notes"][0]
    assert "Nobody has tried this way on a real one yet" in out["notes"][1]
    return record


@pytest.mark.parametrize("sweep", ["AUTO", "NORM", "SING"])
@pytest.mark.parametrize("scale", [1e-3, 0.5])
@pytest.mark.parametrize("comes", [True, False])
async def test_a_new_recording_by_its_trigger_or_forced(bench, sweep, scale, comes):
    """Also on a scope that has never triggered, with nothing on its screen yet."""
    async with bench() as (call, sim, _, app, clock):
        if sweep != "AUTO":
            sim.panel_set(sweep="NORM", level=1.0)  # and nothing has crossed that
        if sweep == "SING":
            sim.panel_single()
        await ready(call, sim, clock, STEP, time_scale=scale)
        assert (sim.memory is None) is (sweep != "AUTO")
        sim.put("CHAN1", SQUARE if comes else STEP)
        began = clock.now
        out = await call("scope_capture", timeout_s=3, if_no_trigger="force")
        record = true_of(sim, out, began)
        assert out["recording"] == "new" and record.by != "auto"
        assert (out["trigger"] == "trigger or Force key") is comes
        assert app.capture_store.get(out["capture_id"]).label != "reused"
        assert not sim.running and "in its single mode" in " ".join(out["notes"])


def stop(sim):
    sim.panel_run_stop()


@pytest.mark.parametrize(
    "act,why",
    [
        (stop, "the same as before"),
        (lambda sim: sim.panel_set("CHAN1", offset=1.0), "CH1 offset from 0 V to 1 V"),
        (None, "different points for one recording"),
    ],
)
async def test_what_isnt_new_is_never_called_so(bench, act, why):
    """Somebody at the panel while it waits, or a scope whose points change by themselves."""
    async with bench() as (call, sim, tap, _, clock):
        await ready(call, sim, clock)
        sim.panel_run_stop()
        clock.sleep(2)
        sim.put("CHAN1", STEP)
        done = []

        def before(message):
            asks = message == ":TRIGger:STATus?" and not done
            if (
                act
                and asks
                and sim.running
                and clock.now > sim.acquisitions[-1].ready + 2
            ):
                done.append(act(sim))

        tap.before = before
        if act is None:
            count = itertools.count()
            tap.rewrite = lambda message: (
                (lambda reply: reply[:20] + bytes([next(count)]) + reply[21:])
                if message == DATA
                else None
            )
        out = await call("scope_capture", if_no_trigger="force")
        true_of(sim, out, clock.now)
        assert out["recording"] == "not known" and why in out["notes"][0]
        assert out["channels"]["CH1"]["points"] == 1200  # and it's given all the same


async def test_the_same_points_twice_are_given_with_the_doubt(bench):
    async with bench() as (call, sim, _, _, clock):
        await ready(call, sim, clock, Signal("level", 0.5))
        out = await call("scope_capture", timeout_s=1, if_no_trigger="force")
        assert (
            "the same as before" in out["notes"][0] and out["recording"] == "not known"
        )


async def test_nothing_triggers_and_the_next_call_works(bench):
    async with bench() as (call, sim, tap, app, clock):
        await ready(call, sim, clock, STEP, sweep="NORM")
        said = await call("scope_capture", fails=True, timeout_s=2)
        assert "nothing triggered in 2 s. The scope is stopped" in said
        assert not sim.running and app.capture_store.list() == []
        sim.put("CHAN1", SQUARE)  # and a channel that no recording has yet
        await call("scope_configure", channels={"CH2": {"enabled": True}})
        out = await call("scope_capture")
        assert out["recording"] == "new" and [*out["channels"]] == ["CH1", "CH2"]
        assert "isn't there yet" in await call("scope_capture", True, points="memory")
        sim.panel_set(time_scale=5.0)
        assert "at most" in await call("scope_capture", fails=True)
        sim.panel_set(time_scale=1e-3, sweep="AUTO")
        sim.panel_record(True)  # which takes Single and Stop out of action
        assert "didn't stop" in await call("scope_capture", fails=True)
        assert tap.received.count("*IDN?") == 1  # no connection was lost


async def test_the_wait_begins_once_the_part_before_the_trigger_is_full(bench):
    """At 2 s a division that part takes longer than the 10 s that a capture waits."""
    async with bench() as (call, sim, tap, _, clock):
        level = Signal("level", 0.0, noise=2)
        await ready(call, sim, clock, level, sweep="NORM", time_scale=2.0)
        singles = []

        def before(message):
            singles.extend([message] * (message == ":SINGle"))
            if message == ":SINGle" and len(singles) == 2:  # the first is for the force
                late = clock.now + 12 + 8
                sim.put("CHAN1", Signal("step", 2.0, 0.0, at=late, noise=2))

        tap.before = before
        began = clock.now
        out = await call("scope_capture")
        assert true_of(sim, out, began).by == "trigger" and out["recording"] == "new"


async def test_an_arm_waits_for_the_event_and_the_fetch_has_it(bench, monkeypatch):
    async with bench() as (call, sim, _, app, clock):
        await ready(call, sim, clock, Signal("level", 0.0, noise=2), sweep="NORM")
        armed = clock.now
        assert (await call("scope_arm"))["waiting"] is True
        said = await call("scope_fetch", fails=True, timeout_s=1)
        assert "The scope still waits" in said and sim.running
        clock.sleep(600)  # longer than a write keeps the scope reserved
        sim.put("CHAN1", Signal("step", 2.0, 0.0, at=clock.now + 0.5, noise=2))
        with monkeypatch.context() as disk:  # it's full, and the event is still there
            disk.setattr(app.capture_store, "check_space", Mock(side_effect=OSError))
            assert "store failure" in await call("scope_fetch", fails=True)
        out = await call("scope_fetch")
        assert true_of(sim, out, armed).by == "trigger" and out["recording"] == "new"
        assert "What caused it isn't known" in out["notes"][-1]
        assert out["channels"]["CH1"]["max"] == pytest.approx(2, abs=0.3)
        said = await call("scope_fetch", fails=True)  # it's taken
        assert "nothing is armed" in said and 'record="on_screen"' in said


async def test_an_arm_that_doesnt_wait_or_is_over_gives_nothing(bench):
    async with bench(late_stop_s=1.4, stale_s=0.0) as (call, sim, _, app, clock):
        sim.reply_delay_s = 0.001
        await ready(call, sim, clock, time_scale=0.1)  # it triggers, and tells late
        assert "doesn't wait: it triggered at once" in await call(
            "scope_arm", fails=True
        )
        for end in ("configure", "reconnection"):
            sim.put("CHAN1", STEP)
            await call("scope_arm")
            if end == "configure":
                await call("scope_capture", record="on_screen")  # which ends nothing
                assert "still waits" in await call("scope_fetch", True, timeout_s=1)
                await call("scope_configure", trigger={"level": 0.5})
            else:
                app.workers["scope"].state.generation += 1
            said = await call("scope_fetch", fails=True, timeout_s=1)
            assert 'record="on_screen"' in said and len(app.capture_store.list()) == 1
