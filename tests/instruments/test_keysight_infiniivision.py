"""Keysight's InfiniiVision scopes on ``EventScope``, over their simulated scope, through the
server. The simulator numbers its recordings, so what a result calls new is checked against
the one that the points came from. How the marks are weighed is in ``test_events.py``."""

import dataclasses
from unittest.mock import Mock

import numpy as np
import pytest
from scope.conformance import CHECKS, run_conformance
from scope_bench import scope_bench, scope_unit

from beamfind.capture_tools import _load_waveform
from beamfind.instruments.keysight_infiniivision import (
    KeysightInfiniiVision,
    KeysightInfiniiVisionS,
)
from beamfind.scope.incident import HangRecovery
from beamfind.setup_tools import NothingSent, _may_be_asked
from beamfind.sim._scope_records import Signal
from beamfind.sim.keysight_infiniivision import Answers, SimInfiniiVision
from beamfind.sim.usb import SimUsb
from beamfind.transports.discovery import find_usb_device

pytestmark = pytest.mark.anyio
NEVER = Signal("step", 2.0, 0.0, at=1e9, noise=2)
SINE = Signal("sine", 2.5, -1.0, hz=33_000, noise=1)
SCALE = 1e-5  # 200,000 points a recording with one channel on


@pytest.fixture(name="bench")
def keysight_bench(tmp_path, unit_config, monkeypatch):
    def start(
        model="DSO-X 2024A", family=KeysightInfiniiVision, generator=False, **answers
    ):
        answers = Answers(**({"recovers_by": "reopen"} | answers))
        how = {"serial": "1234567", "answers": answers, "generator": generator}
        return scope_bench(
            tmp_path,
            scope_unit(unit_config, family),
            family,
            lambda clock: SimInfiniiVision(model, clock=clock, **how),
            monkeypatch,
        )

    return start


@pytest.mark.parametrize("family", [KeysightInfiniiVision, KeysightInfiniiVisionS])
@pytest.mark.parametrize("check", list(CHECKS))
async def test_conformance(check, tmp_path, family):
    has = family is KeysightInfiniiVisionS
    if has and check == "waveform_read_is_marked_busy":
        pytest.skip("one with outputs mustn't be: test_with_generator.py")
    await run_conformance(
        family,
        lambda clock, serial: SimInfiniiVision(
            generator=has,
            serial=serial,
            clock=clock,
            answers=Answers(stale_s=0.0, short_preamble=0),
        ),
        tmp_path=tmp_path,
        only=check,
        channel_off=lambda sim, ch: sim.panel_set(f"CHAN{ch[2:]}", on=False),
        error_read=(":SYSTem:ERRor?",),
        learn_add=lambda text, added: text + added,
    )


async def ready(call, sim, clock, signal=SINE, **settings):
    await call("scope_status")  # the first result begins with the notice
    sim.panel_set("CHAN1", probe=1.0)
    sim.panel_set("CHAN1", scale=1.0)
    sim.panel_set(**({"time_scale": SCALE, "level": 0.5} | settings))
    sim.put("CHAN1", signal)
    clock.sleep(1)


def true_of(app, sim, out, began=0.0):
    """The recording that a result is about. Its volts and times have to be right, and so
    has each yes."""
    read = sim.reads[-1]
    record, ch = read.record, f"CH{read.channel[4:]}"
    with app.capture_store.reader(out["capture_id"]) as kept:
        wave = _load_waveform(app.capture_store, kept, ch)
    true, settings = record.volts(read.channel, read.codes), record.settings
    valid = (read.codes > 1) & (read.codes < 255)
    assert np.array_equal(wave.valid, valid)
    assert wave.volts()[valid] == pytest.approx(true[valid], abs=1e-4)
    points = np.linspace(read.first - 1, read.last - 1, len(read.codes))
    times = settings.start_s + points / settings.rate
    assert wave.times() == pytest.approx(times, abs=0.1 / settings.rate)
    if out["recording"] == "new":
        assert record.began >= began and record is sim.acquisitions[-1]
        assert record.filled == (0, settings.points)
        by = {"trigger": "trigger or Force key"}.get(record.by, "forced by Beamfind")
        assert out["trigger"] in (by, "not known")
    return record


@pytest.mark.parametrize(
    "model,signal,sweep,by,says",
    [
        ("DSO-X 2024A", SINE, "NORM", "trigger", "trigger or Force key"),
        ("DSO-X 3012A", NEVER, "NORM", "force command", "forced by Beamfind"),
        # Nobody has seen that a single waits for its trigger in auto.
        ("MSO-X 3014T", NEVER, "AUTO", "auto", "not known"),
    ],
)
async def test_a_new_recording_and_what_triggered_it(
    bench, model, signal, sweep, by, says
):
    async with bench(model, single_in_auto="ends") as (call, sim, tap, app, clock):
        await ready(call, sim, clock, signal, sweep=sweep)
        began, mark = clock.now, len(tap.received)
        out = await call("scope_capture", timeout_s=3, if_no_trigger="force")
        assert true_of(app, sim, out, began).by == by and out["trigger"] == says
        assert out["recording"] == "new", out["notes"]
        assert app.capture_store.get(out["capture_id"]).label != "reused"
        assert out["channels"]["CH1"]["points"] == 200_000
        assert tap.received[mark:].count(":SINGle") == 1
        notes = " ".join(out["notes"])
        assert "the scope's own samples" in notes and "don't fit" not in notes


@pytest.mark.parametrize(
    "act,why",
    [
        (lambda sim: sim.panel_run_stop(), "a key was pressed"),
        (lambda sim: sim._halt(), "a part of its points is missing"),
    ],
)
async def test_a_part_of_a_recording_is_never_called_new(bench, act, why):
    async with bench() as (call, sim, tap, app, clock):
        await ready(call, sim, clock, sweep="NORM", time_scale=0.5)

        def before(message):
            run = sim._run
            if (
                not done
                and singles()
                and run
                and run.triggered
                and clock.now > run.triggered + 1
            ):
                done.append(act(sim))

        singles = lambda: tap.received.count(":SINGle")
        done, tap.before = [], before
        sim.put("CHAN1", Signal("sine", 2.5, -1.0, hz=33, noise=1))
        out = await call("scope_capture")
        assert done and out["recording"] == "not known" and why in out["notes"][0]
        assert not true_of(app, sim, out).whole
        numbers = out["channels"]["CH1"]
        empty = (
            f"CH1 has {np.sum(sim.reads[-1].codes == 0)} points with nothing recorded"
        )
        assert out["warnings"] == [empty] and numbers["clipped"] == 0
        last = {"start_s": 2.4, "stop_s": 2.5}
        said = await call(
            "capture_window", capture_id=out["capture_id"], channel="CH1", **last
        )
        assert "clipped" not in said and "nothing recorded" in str(said["notes"])


async def test_an_arm_sees_a_trigger_that_comes_while_it_looks(bench):
    async with bench() as (call, sim, tap, _, clock):
        await ready(call, sim, clock, NEVER, sweep="NORM", time_scale=0.5)

        def before(message):
            run = sim._run
            waits = run and run.triggered is None and clock.now >= run.ready
            if message == ":AER?" and waits:
                sim.panel_force()

        sim.answers.forced_mark, tap.before = True, before
        assert "it triggered at once" in await call("scope_arm", fails=True)


# What's set at the panel, whether the scope runs, and what comes of a read of the screen:
# the most points, a word of the notes, or of the error.
@pytest.mark.parametrize(
    "panel,runs,points,said",
    [
        ({}, False, 200_000, "the scope's own samples"),
        ({}, True, 62_500, "condensed record"),
        ({"type": "AVER"}, False, 62_500, "condensed record"),
        ({"type": "PEAK"}, False, 62_500, "come in pairs"),
        ({"type": "HRES"}, False, 200_000, "come in 8 bits"),
        ({"time_mode": "ROLL"}, False, 62_500, "condensed record"),
        ({"time_scale": 2e-5}, False, 200_000, "don't fit the scope's settings"),
        (
            {"channel": "CHAN1", "scale": 2.0},
            False,
            200_000,
            "don't fit the scope's settings",
        ),
        ({"time_mode": "WIND"}, False, None, "its zoom is on"),
        ({"memory": "SEGM"}, False, None, "split into segments"),
    ],
)
async def test_the_screen_is_read_in_the_way_that_the_scope_answers(
    bench, panel, runs, points, said
):
    async with bench() as (call, sim, tap, app, clock):
        await ready(call, sim, clock)
        if not runs:
            sim.panel_run_stop()
        sim.panel_set(**panel)
        out = await call("scope_capture", fails=points is None, record="on_screen")
        assert said in str(out if points is None else out["notes"])
        assert tap.received.count("*IDN?") == 1  # no connection was lost
        if points:
            true_of(app, sim, out)
            assert 0.5 * points < out["channels"]["CH1"]["points"] <= points
            assert out["recording"] == "not known"


async def test_nothing_is_asked_that_doesnt_apply(bench):
    never = {
        ":TIMebase:SCALe?": {"time_mode": "XY"},
        ":TRIGger:NREJect?": {"trigger_type": "TV"},
        ":TRIGger:EDGE:SLOPe?": {"trigger_type": "PATT"},
    }
    async with bench() as (call, sim, tap, _, _):
        for text, panel in never.items():
            was = {name: getattr(sim.settings, name) for name in panel}
            sim.panel_set(**panel)
            await call("scope_status")
            await call("scope_configure", run=True)
            mark = len(tap.received)
            ask = {"instrument": "scope", "command": text}
            assert "wasn't sent" in await call("command_query", fails=True, **ask)
            assert text not in tap.received[mark:]
            sim.panel_set(**was)
            await call("command_query", **ask)
        assert tap.received.count("*IDN?") == 1  # no connection was lost


async def test_nothing_is_asked_of_a_recording_that_isnt_there(bench):
    async with bench() as (call, sim, tap, _, clock):
        await ready(call, sim, clock, NEVER, sweep="NORM")
        assert "nothing triggered" in await call("scope_capture", True, timeout_s=1)
        said = await call("scope_capture", fails=True, record="on_screen")
        assert "the scope has no recording of it" in said
        assert ":WAVeform:DATA?" not in tap.received


@pytest.mark.parametrize("model", ["DSO-X 2002A", "DSO-X 3034A", "MSO-X 3104T"])
async def test_a_setting_is_taken_or_the_error_says_what_the_scope_took(bench, model):
    async with bench(model) as (call, sim, _, app, clock):
        await ready(call, sim, clock, reference="LEFT")
        out = await call(
            "scope_configure",
            channels={
                "CH1": {"scale_per_div": 2, "offset": 1.5, "bandwidth_limit": "25mhz"}
            },
            timebase={"seconds_per_div": 1e-4, "offset_s": 2.5e-4},
            trigger={
                "mode": "normal",
                "level": 1.25,
                "slope": "either",
                "holdoff_s": 1e-3,
            },
        )
        now, ch = sim.settings, sim.settings.channels[0]
        assert (ch.scale, ch.offset, ch.limit) == (2.0, 1.5, True), out
        assert (now.level, now.slope, now.sweep) == (1.25, "RFAL", "NORM")
        assert now.time_offset == pytest.approx(2.5e-4)
        true_of(app, sim, await call("scope_capture"))
        sim.panel_set(source="EXT")
        await call("scope_configure", trigger={"level": 0.75})
        assert sim.settings.level == 0.75
        far = await call("scope_configure", True, channels={"CH1": {"offset": 900}})
        assert "900 V was asked for, and the scope took 50 V" in far
        small, newest = model[6] == "2", model.endswith("T")
        fifty = {"impedance": "50ohm", "max_v": 2}
        for asked, taken, why in (
            ({"probe_ratio": 0.05}, not newest, "The nearest it can be: 0.1"),
            ({"probe_ratio": 1}, True, ""),
            ({"coupling": "gnd"}, False, "can only be ac or dc"),
            (fifty, not small, "has 1 megohm alone"),
        ):
            said = await call("scope_configure", not taken, channels={"CH1": asked})
            assert taken or why in said, said
        assert small or sim.settings.channels[0].impedance == "FIFT"
        other = "CH4" if small else "CH5"
        assert other in await call("scope_configure", True, channels={other: {}})


async def test_the_scopes_own_errors_and_troubles_are_told(bench):
    async with bench("DSO-X 3034A") as (call, sim, _, _, clock):
        await ready(call, sim, clock)
        sim.panel_set("CHAN2", protection="TRIP")
        said = str(await call("scope_status"))
        assert said.count("CH2's 50 ohms were switched off by the scope itself") == 1
        assert "Gen Out on the front" in said
        sim.errors.append(-222)
        assert "-222 An error" in str(await call("scope_status"))
        assert "inverts the colours" in str(await call("scope_screenshot"))


async def test_one_with_the_newer_vendor_id_comes_back_after_a_reset(
    tmp_path, monkeypatch
):
    """Its driver lists the IDs of both names that the maker had."""
    monkeypatch.setattr("beamfind.setup_tools._not_held", lambda *_: None)
    for ids in ("0957:179a", "2a8d:1766"):
        device = tmp_path / ids.replace(":", "-") / "bus/usb/devices/1-1"
        device.mkdir(parents=True)
        vid, _, pid = ids.partition(":")
        files = {"idVendor": vid, "idProduct": pid, "serial": "1234567", "devnum": "5"}
        for name, text in files.items():
            (device / name).write_text(f"{text}\n")
        root = device.parents[3]
        found = find_usb_device(
            "0957", KeysightInfiniiVision.other_ids, "1234567", root
        )
        assert found is not None and f"{found.vid}:{found.pid}" == ids
        worker = Mock(
            _driver=object.__new__(KeysightInfiniiVision),
            unit=Mock(usb_serial="1234567"),
        )
        incident = object.__new__(HangRecovery)
        incident._worker = worker
        assert incident._is_mine(found)
        link = SimUsb(SimInfiniiVision(), vid=vid, pid=pid, usb_serial="1234567")
        assert link.find("0957", KeysightInfiniiVision.other_ids, "1234567")
        # One of these vendors' that no driver lists gets the hint.
        app = Mock(driver_classes={"scope": KeysightInfiniiVision})
        with pytest.raises(NothingSent, match="InfiniiVision oscilloscope, whose USB"):
            _may_be_asked(app, dataclasses.replace(found, pid="ffff"))


@pytest.mark.parametrize("model", ["DSO-X 2024A", "DSO-X 3034A", "MSO-X 3034T"])
async def test_the_generator_goes_off_and_a_test_that_uses_it_is_named(bench, model):
    async with bench(model, KeysightInfiniiVisionS, generator=True) as (
        call,
        sim,
        tap,
        app,
        clock,
    ):
        sim.panel_generator(1)
        out = await call("bench_safe")  # before anybody asked it anything
        assert out["all_off"] and not sim.live and "*OPT?" not in tap.received
        said = str(out["units"]["scope"]["cannot_switch"])
        assert ("rejection test" in said) is ("2024" not in model)
        await ready(call, sim, clock)
        out = await call("scope_capture")
        assert out["recording"] == "new" and out["channels"]["CH1"]["points"] == 200_000
        sim.panel_set(time_scale=1e-3)
        out = await call("scope_capture")
        true_of(app, sim, out)
        assert 250_000 <= out["channels"]["CH1"]["points"] <= 500_000
        assert "left out samples in between" in str(out["notes"])


@pytest.mark.parametrize(
    "has,listed,options",
    [
        (True, True, None),
        (False, False, None),
        (True, False, b"0,0,0,0\n"),
        (True, True, b"0,0,WAVEGEN,D2000BDLA\n"),
    ],
)
async def test_the_wrong_driver_for_the_option_is_named(bench, has, listed, options):
    for family in (KeysightInfiniiVision, KeysightInfiniiVisionS):
        with_it = family is KeysightInfiniiVisionS
        async with bench(family=family, generator=has) as (call, _, tap, _, _):
            if options:
                tap.rewrite = lambda text: (
                    (lambda _: options) if text == "*OPT?" else None
                )
            said = await call("scope_status", fails=with_it and not has)
            if with_it and not has:  # it never answers about an output that it lacks
                said = await call("bench_safe")
                assert "unknown" in str(said) and not said["all_off"]
            other = (
                family.option_pair.without if with_it else family.option_pair.with_it
            )
            named = f"`driver` set to {other}" in str(said)
            assert named is (with_it is not listed), said
