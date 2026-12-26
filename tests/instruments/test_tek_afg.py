"""The AFG2021 adapter, bench replies and command guards."""

import errno
import math
import re
from dataclasses import replace

import pytest
from pydantic import ValidationError

from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import parse, render
from beamfind.config import ConfigError
from beamfind.generator.live import TimerBook
from beamfind.instruments.base import ToolError, untested_notice
from beamfind.instruments.tek_afg import TekAFGFamily
from beamfind.service_timer import run_due
from beamfind.sim.kernel import SimKernelPort
from beamfind.sim.tek_afg import SimTekAFG
from beamfind.transports.base import TransportError
from beamfind.transports.tek_afg import TekAFGTransport
from beamfind.transports.usbtmc import UsbtmcTransport
from beamfind.workers import Health, Refused, UnitUnavailable
from tests.generator import conformance as live
from tests.generator.conformance import CHECKS, Adapter, generator_rig, run_conformance
from tests.generator.test_timer import FakeStamps, Log, make_book, turn_on
from tests.test_server import text


def _jam(rig):
    """Raw reads never come back empty, so the resync can't finish."""

    def never_empty(size):
        rig.clock.sleep(0.05)
        return b"0\n", True

    rig.tap.raw_transfer = never_empty


ADAPTER = Adapter(
    family=TekAFGFamily,
    make_sim=SimTekAFG,
    transport=TekAFGTransport,
    lock=lambda sim: setattr(sim, "klock", True),
    turn_on=lambda sim: sim.panel_channel_on_off(),
    turn_off=lambda sim: sim.panel_channel_on_off(),
    is_on=lambda sim: sim.output_on,
    jam_link=_jam,
    unjam_link=lambda rig: delattr(rig.tap, "raw_transfer"),
    identify="*IDN?",
    output="OUTPut1?",
    off="OUTPut1 OFF",
    errors="SYSTem:ERRor?",
    amplitude="SOURce1:VOLTage?",
    unlock="SYSTem:KLOCk OFF",
    panel_load=50,
    displayed_vpp=1,
    change={"shape": "ramp"},
    frequency_after=200000,
    external={"am_source": "external"},
    wiring={"TRIGGER_OUT": "scope CH3"},
    selection="SOURce1:FUNCtion?",
    edit=lambda sim: sim.edit,
    slot="user2",
    saved=lambda sim: sim.user["USER2"],
    lock_slot=lambda sim, locked: (
        sim.user_locked.add("USER2") if locked else sim.user_locked.remove("USER2")
    ),
    slot_lock="TRACe:LOCK? USER2",
    copy="TRACe:COPY USER2,EMEMORY",
    offset="SOURce1:VOLTage:OFFSet?",
    on="OUTPut1 ON",
    trigger="TRIGger:SEQuence:IMMediate",
)


@pytest.mark.anyio
@pytest.mark.parametrize("check", CHECKS)
async def test_conformance(check, tmp_path):
    await run_conformance(ADAPTER, tmp_path=tmp_path, only=check)


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["configure", "armed", "preview"])
@pytest.mark.parametrize(
    "limit,initial,change,peak,allowed",
    [
        # Past the bound by more than half the 1 mV display step.
        (0.5, 0.7992, {"offset": 0.1005}, 0.5006, False),
        (0.5, 0.7992, {"offset": -0.1005}, 0.5006, False),
        (0.5, 0.799, {"offset": 0.1004}, 0.4995, True),
        (0.25, 0.2, {"shape": "dc", "offset": 0.2504}, 0.25, True),
        (0.25, 0.2, {"shape": "dc", "offset": -0.2504}, 0.25, True),
        (0.1236, 0.2, {"amplitude": 0.24722}, 0.1236, True),
        (0.1236, 0.2, {"amplitude": 0.2484}, 0.1242, False),
        # At 10 Vpp and above the display shows 10 mV steps, judged the same way:
        # the displayed peaks, with half that step for a reading alone.
        (5, 1, {"amplitude": 10}, 5, True),
        (5, 1, {"amplitude": 10.02}, 5.01, False),
        (5.003, 1, {"amplitude": 10}, 5, True),
    ],
)
async def test_live_peaks_follow_the_display(
    tmp_path, route, limit, initial, change, peak, allowed
):
    bounds = {"low": -limit, "high": limit}
    policy = {**bounds, "load": "high_z"}
    async with live._live_rig(ADAPTER, tmp_path, policy=policy) as r:
        await live._ready(r, amplitude=initial)
        await live._arm(r, {"CH1": bounds})
        on = await live._preview(r, envelope={"CH1": bounds})
        live._armed_ok(await live._armed(r, "output_on", on))
        mark = len(r.tap.received)
        if route == "preview":
            preview = live._ok(
                await live._call(
                    r, "wave_preview_set_live", {"change": change, "envelope": bounds}
                )
            )
            assert max(map(abs, preview["peaks"].values())) == peak
            assert bool(preview["arguments"]) is allowed
            assert bool(preview["blocked"]) is not allowed
            assert not live._writes(r, mark)
        else:
            if route == "armed":
                # Exercise the gate even if the preview refuses the change.
                args = await live._live_preview(r, {"offset": 0}, envelope=bounds)
                result = await live._armed(r, "set_live", args | {"change": change})
            else:
                result = await live._call(r, "wave_configure", change)
            if allowed:
                after = (live._armed_ok if route == "armed" else live._ok)(result)[
                    "after"
                ]
                assert max(map(abs, after["nominal_peaks"].values())) <= limit
                assert live._writes(r, mark)
            else:
                live._refused(result)
                assert not live._writes(r, mark)
        # The same settings configured while off give the same verdict.
        live._ok(await live._call(r, "wave_output_off"))
        live._ok(await live._call(r, "wave_configure", change))
        preview = live._ok(await live._call(r, "wave_preview_output_on"))
        assert bool(preview["arguments"]) is allowed


@pytest.mark.anyio
async def test_a_live_configure_moves_the_offset_before_the_amplitude(tmp_path):
    # Amplitude first would take the low peak to -0.525 V, outside the cover:
    # the offset goes first, so every state between the writes stays inside.
    async with live._live_rig(ADAPTER, tmp_path) as r:
        await live._ready(r)
        await live._turn_on(r)
        mark = len(r.tap.received)
        change = {"amplitude": 1.05, "offset": 0.025}
        live._ok(await live._call(r, "wave_configure", change))
        offset, amplitude = live._order(r, mark, ADAPTER.offset, ADAPTER.amplitude)
        assert offset < amplitude


@pytest.mark.anyio
@pytest.mark.parametrize(
    "ends",
    ["bench_safe", "own_stop", "in_turn_on", "reconnect", "unplugged", "another"],
)
async def test_a_cover_ends_on_any_stop_or_a_reconnect_alone(
    tmp_path, monkeypatch, ends
):
    # Nothing else ends the cover here, with the output left on: the count of stops
    # moved alone, by bench_safe, by the generator's own stop that never got to the
    # wire, or as the turn-on was reading its ON back; or an older connection's cover.
    # Or its cable was out, or another one's answer came, and it's identified again.
    async def change():
        return await live._call(r, "wave_configure", {"frequency": 2000})

    async with live._live_rig(ADAPTER, tmp_path) as r:
        await live._ready(r)
        send_on, worker = r.driver._send_on, r.app.workers["wave"]

        def then_a_stop(ctx, channel):
            send_on(ctx, channel)
            worker.begin_safe()

        if ends == "in_turn_on":
            monkeypatch.setattr(r.driver, "_send_on", then_a_stop)
        await live._turn_on(r)
        # A stop that names no output of the generator's leaves the cover as it was.
        absent = await live._call(r, "wave_output_off", {"channels": ["CH9"]})
        assert absent.is_error and "no output CH9" in text(absent)
        if ends != "in_turn_on":
            live._ok(await change())
        if ends == "bench_safe":
            r.app.begin_safe()
        elif ends == "own_stop":
            with monkeypatch.context() as m:
                refused = Refused("not sent")
                m.setattr(worker, "_frozen_refusal", lambda item: refused)
                assert (await live._call(r, "wave_output_off")).is_error
        elif ends == "reconnect":
            [(channel, cover)] = r.driver._covers().items()
            older = replace(cover, generation=cover.generation - 1)
            r.driver._covers()[channel] = older
        elif ends == "unplugged":
            r.sim.gone = True
            assert (await live._call(r, "wave_status")).is_error
            r.sim.gone = False
        elif ends == "another":
            own, r.sim.serial = r.sim.serial, "7654321"
            who = {"instrument": "wave", "command": "*IDN?"}
            assert (await live._call(r, "command_query", who)).is_error
            r.sim.serial = own
        if ends in ("unplugged", "another"):
            live._ok(await live._call(r, "wave_status"))
        mark = len(r.tap.received)
        result = await change()
        why = {"reconnect": "reconnected since"} | dict.fromkeys(
            ("unplugged", "another"), "no current approval"
        )
        assert result.is_error and not live._writes(r, mark)
        assert why.get(ends, "a stop ran since") in text(result), text(result)
        assert ADAPTER.is_on(r.sim)


@pytest.mark.anyio
async def test_set_live_sends_no_second_write_past_its_timer_deadline(
    tmp_path, monkeypatch
):
    # The first write takes 21 s: past the change's own 20 s timer but inside the
    # call's 34 s, so only the check of the timer can stop the second.
    async with live._live_rig(ADAPTER, tmp_path) as r:
        await live._ready(r)
        await live._turn_on(r)
        change = {"amplitude": 1.05, "offset": 0.025}
        args = await live._live_preview(r, change, timer_s=20)
        write = r.driver.write_setting

        def slow(ctx, channel, name, value, current):
            moved = write(ctx, channel, name, value, current)
            if name == "offset":
                r.clock.sleep(21)
            return moved

        monkeypatch.setattr(r.driver, "write_setting", slow)
        mark = len(r.tap.received)
        result = await live._call(r, "wave_set_live", args)
        written = [m.split(" ")[0] + "?" for m in live._writes(r, mark)]
        assert ADAPTER.offset in written
        assert ADAPTER.amplitude not in written, text(result)
        live._refused(result, "timer deadline has passed", "amplitude wasn't sent")


@pytest.mark.anyio
async def test_set_live_refuses_an_inward_change_that_rounds_outward(tmp_path):
    async with live._live_rig(ADAPTER, tmp_path) as r:
        await live._ready(r, amplitude=0.799, offset=0.2)
        await live._turn_on(r)
        args = await live._live_preview(
            r, {"offset": 0.1}, envelope={"low": -0.5, "high": 0.5}, timer_s="none"
        )
        mark = len(r.tap.received)
        result = await live._call(
            r, "wave_set_live", args | {"change": {"offset": 0.1005}}
        )
        live._refused(result, "envelope")
        assert not live._writes(r, mark)
        assert len(live._ops(r)) == 1


@pytest.mark.anyio
async def test_set_live_keeps_the_cover_and_timer_on_a_final_peak_miss(tmp_path):
    async with live._live_rig(ADAPTER, tmp_path) as r:
        # The offset reads 0.2. The hidden digit in the retained low end
        # makes the new midpoint round up, leaving a high peak of 0.5005 V,
        # predicted at 0.49955 V: more than half a display step past 0.4999 V.
        await live._ready(r, amplitude=0.7982, offset=0.2001)
        first, on = await live._turn_on(r, timer_s=60)
        args = await live._live_preview(
            r, {"high": 0.5}, envelope={"low": -0.5, "high": 0.4999}, timer_s="none"
        )
        result = await live._call(r, "wave_set_live", args)
        live._refused(result, "uncertain", "envelope", "high")
        assert live._ops(r)[-1]["status"] == "unknown"
        assert [o.op_id for o in r.driver.timer.obligations("CH1")] == [first["op_id"]]
        status = live._ok(await live._call(r, "wave_status"))["channels"]["CH1"]
        assert status["nominal_peaks"]["high"] == 0.5005
        assert status["cover"] == on["envelope"]["CH1"]


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["configure", "set_live"])
async def test_an_endpoint_write_expects_the_other_end_to_tick(tmp_path, route):
    # High 0.301 V and low −0.5 V sum to an odd number of millivolts: the offset
    # rounds half up and the low end reads −0.501 V.
    policy = {"low": -1, "high": 1, "load": "high_z"}
    async with live._live_rig(ADAPTER, tmp_path, policy=policy) as r:
        await live._ready(r, amplitude=0.8, offset=-0.1)
        await live._turn_on(r)
        if route == "set_live":
            args = await live._live_preview(r, {"high": 0.301})
            done = live._ok(await live._call(r, "wave_set_live", args))
            cover = args["envelope"]
        else:
            done = live._ok(await live._call(r, "wave_configure", {"high": 0.301}))
            assert "low" in done["side_effects"] and not done["unexpected"]
            cover = live._ok(await live._call(r, "wave_status"))["channels"]["CH1"][
                "cover"
            ]
            assert cover is not None
        assert done["after"]["settings"]["low"] == -0.501
        status = live._ok(await live._call(r, "wave_status"))["channels"]["CH1"]
        assert status["output"] == "on" and status["cover"] == cover


HALF_VOLT = {"low": -0.5, "high": 0.5}


async def _hidden_digit_start(r, route, bounds):
    """Set while off, high 0.2 V and low −0.301 V leave the offset at −0.0505 V,
    which reads −0.051 V. Then turn on with the envelope ``bounds``: through a
    grant of the same range for the armed route."""
    await live._ready(r)
    live._ok(await live._call(r, "wave_configure", {"high": 0.2, "low": -0.301}))
    assert r.sim.setup.offset == pytest.approx(-0.0505)
    settings = live._ok(await live._call(r, "wave_status"))["channels"]["CH1"]
    assert settings["settings"]["offset"] == -0.051
    if route == "armed":
        await live._arm(r, {"CH1": bounds})
        on = await live._preview(r, envelope={"CH1": bounds})
        live._armed_ok(await live._armed(r, "output_on", on))
    else:
        await live._turn_on(r, envelope={"CH1": bounds})


async def _high_half_a_volt(r, route, bounds):
    """From the displayed pair, high 0.5 V predicts a high peak of 0.49975 V. The
    low end the generator keeps is −0.301 V, not the −0.3015 V it shows, so the
    high peak reads 0.5005 V: the offset 0.0995 V reads 0.1 V."""
    if route == "armed":
        args = await live._live_preview(r, {"high": 0.5}, envelope=bounds)
        return await live._armed(r, "set_live", args)
    return await live._call(r, "wave_configure", {"high": 0.5})


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["configure", "armed"])
async def test_a_reading_half_a_step_past_the_bound_counts_as_at_it(tmp_path, route):
    # The AFG can hold digits its display rounds away, so a displayed peak up to
    # half a display step past a bound counts as at the bound: here 0.5 mV.
    policy = {**HALF_VOLT, "load": "high_z"}
    async with live._live_rig(ADAPTER, tmp_path, policy=policy) as r:
        await _hidden_digit_start(r, route, HALF_VOLT)
        result = await _high_half_a_volt(r, route, HALF_VOLT)
        done = (live._armed_ok if route == "armed" else live._ok)(result)
        assert done["after"]["nominal_peaks"]["high"] == 0.5005
        status = live._ok(await live._call(r, "wave_status"))["channels"]["CH1"]
        assert status["output"] == "on" and status["cover"] == HALF_VOLT
        assert r.sim.output_on
        # A write that leaves the levels alone is judged by that same reading.
        mark = len(r.tap.received)
        live._ok(await live._call(r, "wave_configure", {"frequency": 2000}))
        assert live._writes(r, mark)


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["set_live", "preview"])
async def test_a_bound_built_on_a_reading_past_the_limits_keeps_to_them(
    tmp_path, route
):
    # The reading of 0.5005 V counts as at the 0.5 V limit, but a bound built
    # from it must stop at the limit: the next reading gets half a step once,
    # never on top of the first.
    policy = {**HALF_VOLT, "load": "high_z"}
    async with live._live_rig(ADAPTER, tmp_path, policy=policy) as r:
        await _hidden_digit_start(r, "configure", HALF_VOLT)
        live._ok(await live._call(r, "wave_configure", {"high": 0.5}))
        if route == "preview":
            # Either order passes through a state predicted at 0.50025 V: inside
            # a bound built on the 0.5005 V reading, outside the limit.
            preview = live._ok(
                await live._call(
                    r,
                    "wave_preview_set_live",
                    {"change": {"high": 0.5, "low": -0.2}, "envelope": HALF_VOLT},
                )
            )
            assert preview["peaks"] == {"low": -0.2, "high": 0.5}
            assert preview["arguments"] is None
            blocked = " ".join(preview["blocked"])
            assert "cannot make these changes one at a time" in blocked
            assert (
                "starting peaks and the new envelope, within the bench limits"
                in blocked
            )
            return
        args = await live._live_preview(r, {"frequency": 2000}, envelope=HALF_VOLT)

        def widen(m):
            # The frequency write leaves the amplitude reading 0.802 Vpp, so
            # the high peak reads 0.501 V: a full display step past the limit.
            if m.startswith("SOURce1:FREQuency "):
                r.sim.setup.amplitude = 0.802

        mark = len(r.tap.received)
        r.tap.after = widen
        result = await live._call(r, "wave_set_live", args)
        r.tap.after = None
        live._refused(result, "+0.501 V", "outside −0.5 V to +0.5 V")
        assert len(live._writes(r, mark)) == 1
        assert live._ops(r)[-1]["status"] == "unknown"


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["configure", "armed"])
async def test_a_reading_more_than_half_a_step_past_the_bound_stops(tmp_path, route):
    # Under ±0.4998 V the same write is predicted inside, at 0.49975 V, but reads
    # 0.5005 V: 0.7 mV past the bound, more than half the 1 mV display step.
    bounds = {"low": -0.4998, "high": 0.4998}
    policy = {**bounds, "load": "high_z"}
    async with live._live_rig(ADAPTER, tmp_path, policy=policy) as r:
        await _hidden_digit_start(r, route, bounds)
        mark = len(r.tap.received)
        result = await _high_half_a_volt(r, route, bounds)
        live._refused(result, "outside", "Nothing more was sent")
        assert len(live._writes(r, mark)) == 1
        status = live._ok(await live._call(r, "wave_status"))["channels"]["CH1"]
        assert status["nominal_peaks"]["high"] == 0.5005
        if route == "armed":
            assert live._ops(r)[-1]["status"] == "unknown"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "offset,peak,allowed",
    [
        # 10.01 Vpp at 0 V shows a peak of 5.005 V: half the 10 mV display step
        # past 5 V, so it counts as at the bound.
        (0, 5.005, True),
        # At 0.001 V the peak shows 5.006 V: just beyond half a step.
        (0.001, 5.006, False),
    ],
)
async def test_a_reading_at_ten_volts_peak_to_peak_gets_half_its_own_step(
    tmp_path, offset, peak, allowed
):
    bounds = {"low": -5, "high": 5}
    policy = {**bounds, "load": "high_z"}
    async with live._live_rig(ADAPTER, tmp_path, policy=policy) as r:
        await live._ready(r, amplitude=10.01)
        on = await live._preview(r, envelope={"CH1": bounds})
        assert on["envelope"]["CH1"] == bounds
        # The reading output_on judges, set while off after the preview.
        live._ok(await live._call(r, "wave_configure", {"offset": offset}))
        status = live._ok(await live._call(r, "wave_status"))["channels"]["CH1"]
        assert status["nominal_peaks"]["high"] == peak
        mark = len(r.tap.received)
        result = await live._call(r, "wave_output_on", on)
        if allowed:
            live._ok(result)
            assert r.sim.output_on
        else:
            live._refused(result, "+5.006 V", "aren't inside the envelope")
            assert not live._writes(r, mark)
            assert not r.sim.output_on


async def _endpoint_then_frequency(r, route, change):
    mark = len(r.tap.received)
    if route == "set_live":
        args = await live._live_preview(r, change)
        mark = len(r.tap.received)
        result = await live._call(r, "wave_set_live", args)
    else:
        result = await live._call(r, "wave_configure", change)
    writes = live._writes(r, mark)
    assert len(writes) == 1 and writes[0].startswith("SOURce1:VOLTage:HIGH ")
    if route == "set_live":
        assert live._ops(r)[-1]["status"] == "unknown"
    return result


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["configure", "set_live"])
async def test_an_unreadable_other_end_stops_an_endpoint_write(tmp_path, route):
    policy = {"low": -1, "high": 1, "load": "high_z"}
    async with live._live_rig(ADAPTER, tmp_path, policy=policy) as r:
        await live._ready(r, amplitude=0.8, offset=-0.1)
        await live._turn_on(r)
        written = []

        def garble(m):
            if m.startswith("SOURce1:VOLTage:HIGH "):
                written.append(m)
            if m == "SOURce1:VOLTage:LOW?" and len(written) == 1:
                written.append(m)
                return lambda _: b"unreadable\n"
            return None

        r.tap.rewrite = garble
        result = await _endpoint_then_frequency(
            r, route, {"high": 0.3, "frequency": 2000}
        )
        r.tap.rewrite = None
        live._refused(result, "low", "unknown", "Nothing more was sent")


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["configure", "set_live"])
async def test_an_unexplained_move_of_the_other_end_stops_an_endpoint_write(
    tmp_path, route
):
    policy = {"low": -1, "high": 1, "load": "high_z"}
    async with live._live_rig(ADAPTER, tmp_path, policy=policy) as r:
        await live._ready(r, amplitude=0.8, offset=-0.1)
        await live._turn_on(r)

        def move_low(m):
            # The high end goes where it was sent, but the low end moves from
            # −0.5 V to −0.4 V, far more than the display's 1 mV step.
            if m.startswith("SOURce1:VOLTage:HIGH "):
                r.sim.setup.amplitude, r.sim.setup.offset = 0.72, -0.04

        r.tap.after = move_low
        result = await _endpoint_then_frequency(
            r, route, {"high": 0.32, "frequency": 2000}
        )
        r.tap.after = None
        live._refused(result, "low moved unexpectedly after high")
        status = live._ok(await live._call(r, "wave_status"))["channels"]["CH1"]
        assert status["settings"]["low"] == -0.4


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["configure", "set_live"])
@pytest.mark.parametrize(
    "limit,amplitude,high,low",
    [
        # 10 Vpp shows as 10.00 and the offset 0.0015 V as 0.002 V: low −4.998 V.
        (6, 10, 5.003, -4.998),
        # 12.345 Vpp shows as 12.35, low −6.175 V. After high 6.2 V the generator
        # holds 12.3725 Vpp at 0.01375 V, shown 12.37 at 0.014 V: low −6.171 V.
        (7, 12.345, 6.2, -6.171),
    ],
)
async def test_an_endpoint_write_at_ten_volts_peak_to_peak_lets_the_other_end_follow(
    tmp_path, route, limit, amplitude, high, low
):
    # At 10 Vpp and above the amplitude shows in 10 mV steps, so the other end,
    # shown again from the new rounded pair, can move by several millivolts.
    bounds = {"low": -limit, "high": limit}
    policy = {**bounds, "load": "high_z"}
    async with live._live_rig(ADAPTER, tmp_path, policy=policy) as r:
        await live._ready(r, amplitude=amplitude)
        await live._turn_on(r, envelope={"CH1": bounds})
        if route == "set_live":
            args = await live._live_preview(r, {"high": high}, envelope=bounds)
            done = live._ok(await live._call(r, "wave_set_live", args))
        else:
            done = live._ok(await live._call(r, "wave_configure", {"high": high}))
            assert "low" in done["side_effects"] and not done["unexpected"]
        assert done["after"]["settings"]["low"] == low
        status = live._ok(await live._call(r, "wave_status"))["channels"]["CH1"]
        assert status["output"] == "on" and status["cover"] is not None
        assert r.sim.output_on


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["configure", "set_live"])
@pytest.mark.parametrize(
    "start,high,after,low,allowed",
    [
        # Below 10 Vpp each reading of low can lie 1.25 mV from the level the
        # generator keeps: half the offset's 1 mV step, a quarter of the
        # amplitude's 1 mV step and half its own 1 mV step. Two readings can
        # differ by 2.5 mV.
        ((1, -0.2), 0.32, (1.022, -0.191), -0.702, True),
        ((1, -0.2), 0.32, (1.023, -0.191), -0.703, False),
        # At 10 Vpp the amplitude's step is 10 mV: 3.5 mV for each, 7 mV in all.
        ((10, 0), 5.003, (10.01, -0.002), -5.007, True),
        ((10, 0), 5.003, (10.01, -0.003), -5.008, False),
    ],
)
async def test_the_other_end_may_move_by_both_readings_rounding_and_no_more(
    tmp_path, route, start, high, after, low, allowed
):
    limit = 1 if start[0] < 10 else 6
    bounds = {"low": -limit, "high": limit}
    policy = {**bounds, "load": "high_z"}
    async with live._live_rig(ADAPTER, tmp_path, policy=policy) as r:
        await live._ready(r, amplitude=start[0], offset=start[1])
        await live._turn_on(r, envelope={"CH1": bounds})

        def move(m):
            # High reads where it was sent, within its rounding, and low moves.
            if m.startswith("SOURce1:VOLTage:HIGH "):
                r.sim.setup.amplitude, r.sim.setup.offset = after

        change = {"high": high, "frequency": 2000}
        if route == "set_live":
            args = await live._live_preview(r, change, envelope=bounds)
        mark = len(r.tap.received)
        r.tap.after = move
        if route == "set_live":
            result = await live._call(r, "wave_set_live", args)
        else:
            result = await live._call(r, "wave_configure", change)
        r.tap.after = None
        headers = [m.partition(" ")[0] for m in live._writes(r, mark)]
        status = live._ok(await live._call(r, "wave_status"))["channels"]["CH1"]
        assert status["settings"]["low"] == low
        if allowed:
            done = live._ok(result)
            assert done["after"]["settings"]["low"] == low
            assert headers == ["SOURce1:VOLTage:HIGH", "SOURce1:FREQuency"]
            assert status["output"] == "on" and status["cover"] is not None
        else:
            live._refused(
                result, "low moved unexpectedly after high", "Nothing more was sent"
            )
            assert headers == ["SOURce1:VOLTage:HIGH"]
            if route == "set_live":
                assert live._ops(r)[-1]["status"] == "unknown"


@pytest.mark.anyio
async def test_leaving_dc_with_both_ends_at_the_cover_completes(tmp_path):
    # DC at 0.3 V with 0.8 Vpp stored: sine first would reach 0.7 V. High goes
    # first, then the shape, then low lands on the cover.
    policy = {**HALF_VOLT, "load": "high_z"}
    async with live._live_rig(ADAPTER, tmp_path, policy=policy) as r:
        await live._ready(r, amplitude=0.8, offset=0.3)
        live._ok(await live._call(r, "wave_configure", {"shape": "dc"}))
        await live._turn_on(r, envelope={"CH1": HALF_VOLT})
        mark = len(r.tap.received)
        done = live._ok(
            await live._call(
                r, "wave_configure", {"shape": "sine", "high": 0.3, "low": -0.5}
            )
        )
        assert done["after"]["settings"]["shape"] == "sine"
        assert done["after"]["nominal_peaks"] == {"low": -0.5, "high": 0.3}
        assert len(live._writes(r, mark)) == 3
        queries = ("SOURce1:VOLTage:HIGH?", r.adapter.selection, "SOURce1:VOLTage:LOW?")
        assert live._order(r, mark, *queries) == [0, 1, 2]
        status = live._ok(await live._call(r, "wave_status"))["channels"]["CH1"]
        assert status["output"] == "on" and status["cover"] == HALF_VOLT


@pytest.mark.anyio
@pytest.mark.parametrize("fault", ["unknown", "on", "stale", None])
async def test_output_on_checks_the_second_output_after_display_repair(tmp_path, fault):
    async with live._live_rig(ADAPTER, tmp_path) as r:
        await live._ready(r)
        on = await live._preview(r)
        if fault == "stale":
            assert r.sim.panel_set_amplitude(0.8)
        assert r.sim.panel_set_unit("VRMS")
        mark = len(r.tap.received)

        def second_output(message):
            if message == ADAPTER.output and r.tap.received[mark:].count(message) == 2:
                if fault == "unknown":
                    return lambda _: b"unreadable\n"
                if fault == "on":
                    return lambda _: b"1\n"
            return None

        r.tap.rewrite = second_output
        result = await live._call(r, "wave_output_on", on)
        sent = r.tap.received[mark:]
        repair = sent.index("SOURce1:VOLTage:UNIT VPP")
        assert sent[:repair].count(ADAPTER.output) == 1
        assert ADAPTER.output in sent[repair:]
        if fault is None:
            live._ok(result)
            assert sent.index(ADAPTER.output, repair) < sent.index(ADAPTER.on)
        else:
            assert ADAPTER.on not in sent and not live._ops(r)
            way = {"unknown": "wave_status", "on": "wave_set_live", "stale": "expect"}
            live._refused(result, way[fault])


@pytest.mark.anyio
@pytest.mark.parametrize("fault", ["unknown", "off", None])
async def test_set_live_checks_the_output_again_after_display_repair(tmp_path, fault):
    async with live._live_rig(ADAPTER, tmp_path) as r:
        await live._ready(r)
        await live._turn_on(r)
        args = await live._live_preview(r, {"amplitude": 0.9})
        assert r.sim.panel_set_unit("VRMS")
        ops = len(live._ops(r))
        mark = len(r.tap.received)

        def second_output(message):
            if message == ADAPTER.output and r.tap.received[mark:].count(message) == 2:
                if fault == "unknown":
                    return lambda _: b"unreadable\n"
                if fault == "off":
                    return lambda _: b"0\n"
            return None

        r.tap.rewrite = second_output
        result = await live._call(r, "wave_set_live", args)
        r.tap.rewrite = None
        sent = r.tap.received[mark:]
        repair = sent.index("SOURce1:VOLTage:UNIT VPP")
        assert ADAPTER.output in sent[repair:]
        if fault is None:
            live._ok(result)
            assert len(live._ops(r)) == ops + 1
        else:
            way = {"unknown": "wave_status", "off": "wave_output_on"}
            live._refused(result, way[fault])
            assert len(live._ops(r)) == ops
            assert not [m for m in live._writes(r, mark) if "VOLTage " in m]


@pytest.mark.anyio
async def test_a_live_preview_past_the_limits_names_the_way_for_a_live_change(
    tmp_path,
):
    async with live._live_rig(ADAPTER, tmp_path) as r:
        await live._ready(r)
        await live._turn_on(r)
        preview = live._ok(
            await live._call(r, "wave_preview_set_live", {"change": {"amplitude": 1.2}})
        )
        assert preview["arguments"] is None
        [why] = preview["blocked"]
        assert "new peaks" in why and "limits" in why
        assert "while off" not in why and "wave_limits_raise" in why


@pytest.mark.anyio
@pytest.mark.parametrize("tool", ["output_on", "set_live"])
async def test_a_preview_proposes_no_timer_from_a_grant_inside_its_slack(
    tmp_path, tool
):
    async with live._live_rig(ADAPTER, tmp_path) as r:
        await live._ready(r)
        if tool == "set_live":
            await live._turn_on(r)
        await live._arm(r, {"CH1": live.PROPOSED}, minutes=1)
        r.clock.sleep(40)
        arguments = {"change": {"amplitude": 0.9}} if tool == "set_live" else {}
        preview = live._ok(await live._call(r, f"wave_preview_{tool}", arguments))
        assert preview["arguments"] is None
        [why] = preview["blocked"]
        left = re.search(r"grant has (\d+) s left", why)
        assert left and int(left[1]) <= 20 and "30 s" in why, why
        assert "bench_arm" in why and f"wave_{tool}" in why
        assert "Claude Code's prompt" in why


@pytest.mark.anyio
@pytest.mark.parametrize("fault", ["instrument", "io", None])
async def test_trigger_reports_off_only_after_readback(tmp_path, fault):
    async with live._live_rig(ADAPTER, tmp_path) as r:
        initial = live._ok(await live._call(r, "wave_status"))
        assert initial["channels"][r.channel]["output"] == "off"
        pending = []

        def unreadable_output(message):
            # Neither recovery nor a fresh status query can verify off.
            if message == ADAPTER.output:
                return lambda _: b"unreadable\n"
            return None

        def fail_read(_):
            r.tap.rewrite = unreadable_output
            raise OSError(errno.EIO, "error queue read failed")

        def after(message):
            if message != ADAPTER.trigger:
                return
            snapshot = r.app.workers["wave"].state.snapshot
            pending.append(snapshot["channels"][r.channel]["live"])
            if fault == "instrument":
                r.sim.errors.append((-410, "Query INTERRUPTED"))
                r.tap.rewrite = unreadable_output
            elif fault == "io":
                r.tap.rewrite = lambda m: fail_read if m == ADAPTER.errors else None

        r.tap.after = after
        result = await live._call(r, "wave_trigger")
        if fault is None:
            assert live._ok(result)["output"] == "off"
        else:
            reason = "-410" if fault == "instrument" else "error queue read failed"
            live._refused(result, reason)

        # Beamfind never locks this panel, so bench_status can't say it's off now.
        expected = "unknown" if fault else "last_read_off"
        report = live._ok(await live._call(r, "bench_status"))
        [bench] = report["units"]
        assert bench["outputs"][r.channel] == expected
        assert bench["snapshot"]["channels"][r.channel]["live"] == expected
        said = f"wave's panel could be used after its last reading: {r.channel} read"
        assert any(said in n for n in report["notices"]) is (fault is None)
        status = live._ok(await live._call(r, "wave_status"))
        now = "unknown" if fault else "off"
        assert status["channels"][r.channel]["output"] == now
        assert pending == ["unknown"]


@pytest.mark.anyio
@pytest.mark.parametrize("fault", ["deadline", "grant", "unknown", "off", None])
async def test_trigger_rechecks_the_live_cover_after_display_repair(tmp_path, fault):
    async with live._live_rig(ADAPTER, tmp_path) as r:
        await live._ready(r)
        await live._arm(r, {"CH1": live.PROPOSED})
        on = await live._preview(r, timer_s=3)
        live._armed_ok(await live._armed(r, "output_on", on))
        assert r.sim.panel_set_unit("VRMS")

        def after(message):
            if message == "SOURce1:VOLTage:UNIT VPP":
                if fault == "deadline":
                    r.clock.sleep(4)
                elif fault == "grant":
                    r.app.arming.revoke_all("ended during display repair")
                elif fault == "unknown":
                    r.tap.rewrite = lambda m: (
                        (lambda _: b"unreadable\n") if m == ADAPTER.output else None
                    )
                elif fault == "off":
                    ADAPTER.turn_off(r.sim)

        r.tap.after = after
        mark = len(r.tap.received)
        result = await live._call(r, "wave_trigger")
        sent = r.tap.received[mark:]
        assert "SOURce1:VOLTage:UNIT VPP" in sent and sent.count(ADAPTER.output) >= 2
        if fault is None:
            live._ok(result)
            assert ADAPTER.trigger in sent
        else:
            assert ADAPTER.trigger not in sent
            live._refused(result, fault)
        # The service stops with nothing owed: the 3 s timer falls due while
        # it drains.
        r.tap.after = r.tap.rewrite = None
        if fault == "deadline":
            await live._timer_turns_off(r)
        else:
            live._ok(await live._call(r, "wave_output_off"))


@pytest.mark.anyio
@pytest.mark.parametrize("high", [0.01999, 0.020])
async def test_live_order_checks_the_minimum_before_display_rounding(tmp_path, high):
    async with live._live_rig(ADAPTER, tmp_path) as r:
        await live._ready(r, amplitude=0.5, offset=0.25)
        await live._turn_on(r, envelope={"CH1": {"low": -0.5, "high": 0.5}})
        mark = len(r.tap.received)
        result = live._ok(
            await live._call(r, "wave_configure", {"high": high, "low": -0.5})
        )
        writes = live._writes(r, mark)
        assert len(writes) == 2
        first = "LOW" if high < 0.020 else "HIGH"
        assert writes[0].startswith(f"SOURce1:VOLTage:{first} ")
        assert result["after"]["settings"]["low"] == -0.5


@pytest.mark.anyio
async def test_the_codec_is_14_bit_big_endian_within_bounds(tmp_path):
    # AFG2021 Programmer Manual pp. 2-89 to 2-92 and 4-2 to 4-4.
    async with generator_rig(ADAPTER, tmp_path) as r:
        for points in ([], [1], [0] * 131073, [0, -1], [0, 16383]):
            with pytest.raises((ToolError, ValidationError), match="point"):
                await r.tool("arb_load", points=points)
        for bad in (True, 1.0, "1"):
            with pytest.raises(ValidationError, match="points"):
                await r.tool("arb_load", points=[0, bad])
        assert not r.writes
        await r.tool("arb_load", points=[0, 10, 0x1234, 8191, 16382])
        block = b"TRACe:DATA EMEMORY,#210\x00\x00\x00\n\x12\x34\x1f\xff\x3f\xfe"
        assert r.writes == ["TRACe:DEFine EMEMORY,5", block.decode("latin-1")]
        assert r.sim.edit == (0, 10, 0x1234, 8191, 16382)
        assert r.tap.received[r.tap.received.index(r.writes[-1]) + 1] == "*OPC?"
        points = [0, 16382] * 65536
        await r.tool("arb_load", points=points)
        assert r.sim.edit == tuple(points)


@pytest.mark.anyio
async def test_a_full_scale_arbitrary_waveform_stays_within_the_peak_model(tmp_path):
    # The bench alternated the two endpoints at 0.5 Vpp into High Z.
    async with generator_rig(ADAPTER, tmp_path) as r:
        points = [0, 16382] * 500
        await r.tool("arb_load", points=points)
        assert r.sim.edit == tuple(points)
        await r.tool(
            "configure", shape="edit", frequency=10000, amplitude=0.5, offset=0
        )
        ADAPTER.turn_on(r.sim)
        ch = (await r.tool("status")).channels["CH1"]
        signal = r.sim.real_output()
        assert signal.on and signal.shape == "EMEM"
        assert (signal.low, signal.high) == (-0.25, 0.25)
        assert (ch.nominal_peaks.low, ch.nominal_peaks.high) == (
            signal.low,
            signal.high,
        )
        assert ch.peaks.low <= signal.low and signal.high <= ch.peaks.high

        # The internal modulator can also play edit memory (Programmer p. 2-39).
        r.sim.panel_channel_on_off()
        await r.tool("configure", shape="sine", am_shape="edit", am=True)
        ADAPTER.turn_on(r.sim)
        before = r.writes
        with pytest.raises(ToolError, match="play.*edit"):
            await r.tool("arb_load", points=[1, 2])
        assert r.writes == before

        # The panel can turn on between defining the length and sending the data.
        r.sim.panel_channel_on_off()
        r.tap.after = lambda m: (
            ADAPTER.turn_on(r.sim) if m.startswith("TRACe:DEFine") else None
        )
        with pytest.raises(ToolError, match="play.*edit"):
            await r.tool("arb_load", points=[1, 2])
        assert r.writes[len(before) :] == ["TRACe:DEFine EMEMORY,2"]


def test_firmware_comes_from_fv(unit_config):
    unit = unit_config(
        driver="tek_afg", limits={"CH1": {"high": 1, "low": -1, "load": 50}}, wiring={}
    )
    driver = TekAFGFamily(unit)
    reply = "Tektronix,AFG2021,1234567,SCPI:99.0 FV:1.1.9"
    assert driver.check_identity(reply).bench_checked
    assert driver.parse_firmware("1.1.9") is None
    assert driver.parse_firmware("FV:") is None
    assert driver.parse_firmware("FV:1 FV:2") is None
    with pytest.raises(ToolError, match="model"):
        driver.check_identity(reply.replace("AFG2021", "afg2021"))
    with pytest.raises(ToolError, match="maker"):
        driver.check_identity(reply.replace("Tektronix", "Unknown"))
    assert driver.simulator(unit, None, None, None).serial == "1234567"


@pytest.mark.anyio
async def test_unchecked_firmware_gets_the_standard_notice(tmp_path):
    async with generator_rig(ADAPTER, tmp_path, firmware="1.2.0") as r:
        first = await r.tool("status")
        notice = untested_notice(
            family="Tek AFG",
            instrument="generator",
            checked="an AFG2021 on firmware 1.1.9",
            identity=r.worker.state.identity,
            sentence=r.driver.untested_sentence,
        )
        assert "this generator" in notice
        assert notice in first.notes and notice in first.notices
        again = await r.tool("status")
        assert notice in again.notices and notice not in again.notes
        assert first.firmware == "1.2.0"


@pytest.mark.anyio
async def test_on_and_off_wire_text(tmp_path, unit_config):
    catalog = load_catalog(TekAFGFamily.catalog_path())

    class Recorder:
        op_id = None

        def __init__(self):
            self.sent = []

        def send(self, entry, args):
            self.sent.append(render(catalog.entry(entry).set, args))

    ctx = Recorder()
    driver = TekAFGFamily(
        unit_config(
            driver="tek_afg",
            limits={"CH1": {"high": 1, "low": -1, "load": 50}},
            wiring={},
        )
    )
    driver.send_off(ctx, "CH1")
    assert ctx.sent == ["OUTPut1 OFF"]
    # Turning on is only ever sent after the call's commit.
    with pytest.raises(Refused, match="commit"):
        driver.send_on(ctx, "CH1")
    assert ctx.sent == ["OUTPut1 OFF"]
    ctx.op_id = "op-1"
    driver.send_on(ctx, "CH1")
    assert ctx.sent == ["OUTPut1 OFF", "OUTPut1 ON"]
    with pytest.raises(ToolError, match="CH2"):
        driver.send_off(ctx, "CH2")

    async with generator_rig(ADAPTER, tmp_path) as r:
        r.sim.panel_channel_on_off()
        await r.run(lambda ctx: r.driver.send_off(ctx, "CH1"))
        assert r.writes == ["OUTPut1 OFF"] and not r.sim.output_on
        assert await r.run(lambda ctx: r.driver.read_output(ctx, "CH1")) == "off"


def test_the_row(monkeypatch, unit_config):
    found = UsbtmcTransport(lambda: None, TekAFGFamily.stb_mode, "1-2", node="/dev/x")
    monkeypatch.setattr("beamfind.transports.open.open_usbtmc", lambda *args: found)
    unit = unit_config(driver="tek_afg", limits={"CH1": {}}, wiring={})
    transport = TekAFGFamily.open_transport(unit)
    assert isinstance(transport, TekAFGTransport)
    assert (transport.usb_path, transport.node) == ("1-2", "/dev/x")
    [row] = TekAFGFamily.models
    assert (row.idn_maker, row.idn_model) == ("TEKTRONIX", "AFG2021")
    assert row.bench_checked == {"1.1.9"} and row.name_seen
    assert (TekAFGFamily.vid, row.pid) == ("0699", "0349")
    assert row.channels == ("CH1",)
    assert (row.source_ohms, row.open_peak_v, row.load_range) == (50, 10, (1, 10000))
    assert row.resolution_v == 0.001


def test_load_must_be_retained_exactly(unit_config):
    def build(policy):
        return TekAFGFamily(
            unit_config(driver="tek_afg", limits={"CH1": policy}, wiring={})
        )

    valid = {"low": -1, "high": 1, "load": 50}
    driver = build(valid)
    for load in (75.5, 1234):
        policy = valid | {"load": load}
        assert "load" in driver.check_policy("CH1", policy)
        with pytest.raises(ConfigError, match="load"):
            build(policy)
    for load in (1, 76, 999, 1000, 1230, 10000, "high_z"):
        assert (
            driver.check_policy("CH1", dict(valid, load=load, high="none", low="none"))
            is None
        )


@pytest.mark.anyio
async def test_connect_unlocks_the_panel_after_a_power_cycle(tmp_path):
    async with generator_rig(ADAPTER, tmp_path) as r:
        ADAPTER.lock(r.sim)
        r.sim.power_cycle()
        r.clock.sleep(13)
        assert r.sim.klock
        status = await r.tool("status")
        assert r.writes == [ADAPTER.unlock]
        assert status.panel_locked is False and not r.sim.klock
        assert any("released" in note for note in status.notes)


@pytest.mark.anyio
async def test_the_power_on_setting_is_read_never_written(tmp_path):
    async with generator_rig(ADAPTER, tmp_path, power_on="last") as r:
        result = await r.tool("status")
        assert result.power_on == "last"
        # The resync on open sends its own *IDN? probes and leaves one reply
        # unread. The worker's identity query then interrupts it, which the
        # -410 records.
        received = r.tap.received
        first = next(i for i, m in enumerate(received) if m != "*IDN?")
        assert first >= 2
        assert received[first : first + 3] == [
            "SYSTem:KLOCk?",
            "MEMory:STATe:RECall:AUTo?",
            "SYSTem:ERRor?",
        ]
        assert r.worker.state.remote == "local"
        assert "Trigger Out" in result.fixed_outputs["TRIGGER_OUT"]
        assert "scope CH3" in result.fixed_outputs["TRIGGER_OUT"]
        assert "3.5 V" in result.fixed_outputs["TRIGGER_OUT"]
        assert result.channels["CH1"].instrument_limits["high"] == 5
        assert result.channels["CH1"].instrument_limits["low"] == -5
        assert all(v is not None for v in result.channels["CH1"].settings.values())
        assert not r.writes
        with pytest.raises(ToolError):
            await r.direct("MEM:STAT:REC:AUTO OFF")
        r.sim.panel_set_unit("VRMS")
        assert (await r.tool("status")).channels["CH1"].peaks is None
        changed = await r.tool(
            "configure",
            amplitude=1,
            phase=0.5,
            am_source="internal",
            am=True,
            noise_add=True,
        )
        assert changed.after.settings["noise_add"] is True
        assert changed.after.settings["am"] is True
        assert r.writes.index("SOURce1:VOLTage:UNIT VPP") < r.writes.index(
            "SOURce1:VOLTage 1"
        )
        assert all("MEMory" not in w for w in r.writes)
        lowered = await r.tool("configure", high=-1, low=-2)
        nominal = lowered.after.nominal_peaks
        assert (nominal.low, nominal.high) == (-2, -1)
        assert lowered.after.peaks.low <= -2 and lowered.after.peaks.high >= -1
        # A refusal the class can't foresee reports what was already applied:
        # a held 500 ns width doesn't fit a 5 MHz pulse.
        await r.tool("configure", pulse_hold="width")
        with pytest.raises(ToolError, match="-222.*Data out of range") as failure:
            await r.tool("configure", shape="pulse", frequency=5e6)
        assert any("SOURce1:FUNCtion PULSE" in note for note in failure.value.__notes__)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "start,changes",
    [
        ({"offset": 9}, {"amplitude": 2.0004, "offset": 0}),
        ({"amplitude": 2.0004}, {"amplitude": 2.0002, "offset": 8.9999}),
        ({"amplitude": 0.020}, {"high": 0.0098, "low": -0.0102}),
        ({"amplitude": 0.020, "offset": 0.0004}, {"high": 0.0102, "low": -0.0098}),
    ],
)
async def test_order_levels_even_when_the_first_setting_rounds_to_the_same_step(
    tmp_path, start, changes
):
    async with generator_rig(ADAPTER, tmp_path) as r:
        await r.tool("configure", **start)
        await r.tool("configure", **changes)
        amplitude, offset = r.sim.setup.amplitude, r.sim.setup.offset
        if "high" in changes:
            assert offset + amplitude / 2 == pytest.approx(changes["high"])
            assert offset - amplitude / 2 == pytest.approx(changes["low"])
        else:
            assert (amplitude, offset) == (changes["amplitude"], changes["offset"])


@pytest.mark.anyio
async def test_configure_preflights_every_setting_before_any_write(tmp_path):
    async with generator_rig(ADAPTER, tmp_path) as r:
        with pytest.raises(Refused, match="phase"):
            await r.tool("configure", amplitude=4, phase=7)
        assert not r.writes
        assert r.sim.setup.amplitude == 2
        with pytest.raises(Refused, match="cycles"):
            await r.tool("configure", frequency=1000, burst_cycles=1_000_001)
        assert not r.writes


@pytest.mark.anyio
async def test_configure_accepts_pi_but_no_larger_pm_deviation(tmp_path):
    async with generator_rig(ADAPTER, tmp_path) as r:
        result = await r.tool("configure", pm_deviation=math.pi)
        assert "SOURce1:PM:DEViation 3.141592" in r.writes
        assert result.after.settings["pm_deviation"] == 3.14159
        before = r.writes
        with pytest.raises((ToolError, Refused), match="deviation"):
            await r.tool("configure", pm_deviation=math.nextafter(math.pi, math.inf))
        assert r.writes == before


@pytest.mark.anyio
@pytest.mark.parametrize(
    "name,value,readback",
    [
        ("frequency", 19999999.99986, 19999999.9999),
        ("amplitude", 1.0015, 1.002),
        ("offset", -0.1006, -0.101),
        ("high", 0.5001, 0.5),
        ("phase", 1.570796, 1.5708),
        ("am_depth", 78.36, 78.4),
        ("trigger_timer", 0.0123456, 0.01235),
        ("am", True, True),
        ("burst_cycles", "infinite", "infinite"),
    ],
)
async def test_verify_each_setting_at_its_reply_precision(
    tmp_path, name, value, readback
):
    async with generator_rig(ADAPTER, tmp_path) as r:
        await r.tool("configure")
        r.tap.drop = lambda m: "?" not in m
        with pytest.raises(ToolError, match=f"{name}.*did not read back"):
            await r.tool("configure", **{name: value})
        r.tap.drop = None
        result = await r.tool("configure", **{name: value})
        assert result.after.settings[name] == readback


@pytest.mark.anyio
async def test_configure_infinite_and_finite_triggered_bursts(tmp_path):
    async with generator_rig(ADAPTER, tmp_path) as r:
        result = await r.tool("configure", burst_cycles="infinite", burst=True)
        assert "SOURce:BURSt:NCYCles INFINITY" in r.writes
        assert result.after.settings["burst_cycles"] == "infinite"
        finite = await r.tool("configure", burst_cycles=7)
        assert r.writes[-1] == "SOURce1:BURSt:NCYCles 7"
        assert finite.after.settings["burst_cycles"] == 7


@pytest.mark.anyio
@pytest.mark.parametrize("descending", [False, True])
async def test_narrow_sweep_before_moving_center_and_widen_afterwards(
    tmp_path, descending
):
    async with generator_rig(ADAPTER, tmp_path) as r:
        if descending:
            await r.tool("configure", sweep_start=1000000, sweep_stop=100000)
        narrow = await r.tool("configure", sweep_center=100000, sweep_span=100000)
        assert narrow.after.settings["sweep_start"] == 50000
        assert narrow.after.settings["sweep_stop"] == 150000
        wide = await r.tool("configure", sweep_center=550000, sweep_span=900000)
        assert wide.after.settings["sweep_start"] == 100000
        assert wide.after.settings["sweep_stop"] == 1000000


@pytest.mark.anyio
async def test_sweep_span_rounds_to_the_requested_width_at_the_lower_edge(tmp_path):
    async with generator_rig(ADAPTER, tmp_path) as r:
        old = await r.tool("configure", sweep_start=0.001, sweep_stop=1000000.0014)
        assert old.after.settings["sweep_span"] == 1000000
        result = await r.tool("configure", sweep_center=500000.001, sweep_span=1000000)
        assert result.after.settings["sweep_start"] == 0.001
        # The same rounded span can also hide a slightly narrower sweep.
        await r.tool("configure", sweep_stop=1000000.0006)
        result = await r.tool("configure", sweep_center=500001, sweep_span=1000000)
        assert result.after.settings["sweep_start"] == 1


@pytest.mark.anyio
@pytest.mark.parametrize("tool", ["configure", "set_live"])
@pytest.mark.parametrize(
    "query,reply,problem",
    [
        ("SOURce1:FREQuency?", b"2000\n", "frequency"),
        ("SOURce1:AM:SOURce?", b"unreadable\n", "external input"),
        ("SOURce1:AM:SOURce?", b"EXT\n", "external input"),
        ("SOURce1:VOLTage:LIMit:HIGH?", b"9\n", "limit"),
    ],
)
async def test_live_writes_stop_at_unexplained_readback(
    tmp_path, tool, query, reply, problem
):
    async with live._live_rig(ADAPTER, tmp_path) as r:
        await live._ready(r)
        await live._turn_on(r)
        change = {"amplitude": 0.8, "offset": 0.05}
        args = await live._live_preview(r, change) if tool == "set_live" else change
        mark = len(r.tap.received)
        r.tap.rewrite = lambda m: (
            (lambda _: reply) if m == query and live._writes(r, mark) else None
        )
        result = await live._call(r, f"wave_{tool}", args)
        assert live._writes(r, mark) == ["SOURce1:VOLTage 0.8"]
        live._refused(result, problem, "SOURce1:VOLTage 0.8")
        if tool == "set_live":
            assert live._ops(r)[-1]["status"] == "unknown"


@pytest.mark.anyio
@pytest.mark.parametrize("tool", ["configure", "set_live"])
@pytest.mark.parametrize("from_dc", [False, True])
async def test_live_pulse_keeps_the_family_timing_order(tmp_path, tool, from_dc):
    async with live._live_rig(ADAPTER, tmp_path) as r:
        await live._ready(r)
        start = {"frequency": 1e6, "pulse_hold": "width", "pulse_width": 500e-9}
        if from_dc:
            start.update(shape="dc", amplitude=2)
        live._ok(await live._call(r, "wave_configure", start))
        await live._turn_on(r, envelope={"CH1": live.PROPOSED})
        change = {"shape": "pulse", "frequency": 10e6, "pulse_width": 40e-9}
        if from_dc:
            # Reduce the swing before leaving DC or the peaks exceed the cover.
            change["amplitude"] = 1
        args = await live._live_preview(r, change) if tool == "set_live" else change
        mark = len(r.tap.received)
        result = live._ok(await live._call(r, f"wave_{tool}", args))
        assert [m.split()[0] for m in live._writes(r, mark)] == [
            *(["SOURce1:VOLTage"] if from_dc else []),
            "SOURce1:FUNCtion",
            "SOURce1:PULSe:WIDTh",
            "SOURce1:FREQuency",
        ]
        for name, value in change.items():
            assert result["after"]["settings"][name] == value


@pytest.mark.anyio
async def test_set_pulse_hold_and_shorten_width_before_a_faster_cycle(tmp_path):
    async with generator_rig(ADAPTER, tmp_path) as r:
        await r.tool("configure", shape="pulse", pulse_hold="width")
        fast = await r.tool("configure", frequency=10e6, pulse_hold="duty")
        assert fast.after.settings["pulse_width"] == 50e-9
        await r.tool("configure", frequency=1e6)
        # The old duty can produce a short pulse and then hold its width.
        # Holding the old 500 ns width first would prevent the shorter cycle.
        short = await r.tool("configure", frequency=10e6, pulse_hold="width")
        assert short.after.settings["pulse_width"] == 50e-9
        assert short.after.settings["pulse_hold"] == "width"
        # Conversely, keeping 50 ns across a slower cycle gives 5% duty.
        # Holding that duty before speeding up would give an impossible 5 ns.
        await r.tool("configure", frequency=1e6)
        fast = await r.tool("configure", frequency=10e6, pulse_hold="duty")
        assert fast.after.settings["pulse_duty"] == 50
        await r.tool("configure", frequency=1e6)
        held = await r.tool(
            "configure", frequency=10e6, pulse_hold="width", pulse_width=40e-9
        )
        assert held.after.settings["pulse_width"] == 40e-9
        assert held.after.settings["pulse_duty"] == 40


@pytest.mark.anyio
async def test_entering_pulse_cannot_clip_a_requested_frequency(tmp_path):
    async with generator_rig(ADAPTER, tmp_path) as r:
        # A held 500 ns width doesn't fit a 5 MHz pulse: the generator refuses
        # the frequency, and no other frequency is sent in its place.
        await r.tool("configure", pulse_hold="width")
        with pytest.raises(ToolError, match="-222.*FREQuency"):
            await r.tool("configure", shape="pulse", frequency=5e6)
        sent = [w for w in r.writes if "FREQuency" in w]
        assert sent and all(float(w.split()[-1]) == 5e6 for w in sent), sent


@pytest.mark.anyio
@pytest.mark.parametrize(
    "start,change,ceiling",
    [
        ({}, {"shape": "ramp", "frequency": 1e6}, 200e3),
        ({"shape": "ramp"}, {"frequency": 200_001}, 200e3),
        ({"shape": "ramp"}, {"frequency": 1e6, "amplitude": 0.5}, 200e3),
        ({}, {"shape": "pulse", "frequency": 20e6}, 10e6),
        ({"shape": "pulse"}, {"frequency": 10_000_001}, 10e6),
    ],
)
async def test_configure_refuses_a_shape_past_its_ceiling_before_any_write(
    tmp_path, start, change, ceiling
):
    async with generator_rig(ADAPTER, tmp_path) as r:
        await r.tool("configure", **start)
        before = list(r.writes)
        with pytest.raises(ToolError, match=f"{ceiling:.0f} Hz"):
            await r.tool("configure", **change)
        assert r.writes == before
        # At the ceiling, or leaving the shape, it goes through.
        shape = change.get("shape", start.get("shape"))
        await r.tool("configure", shape=shape, frequency=ceiling)
        await r.tool("configure", shape="sine", frequency=1e6)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "shape,within,past,ceiling",
    [("ramp", 150e3, 1e6, "200000 Hz"), ("pulse", 5e6, 20e6, "10000000 Hz")],
)
async def test_live_changes_and_their_preview_refuse_a_shape_past_its_ceiling(
    tmp_path, shape, within, past, ceiling
):
    async with live._live_rig(ADAPTER, tmp_path) as r:
        await live._ready(r)
        live._ok(await live._call(r, "wave_configure", {"shape": shape}))
        await live._turn_on(r)
        args = await live._live_preview(r, {"frequency": within})
        operations = len(live._ops(r))
        mark = len(r.tap.received)
        fast = {"frequency": past}
        live._refused(await live._call(r, "wave_configure", fast), ceiling)
        live._refused(
            await live._call(r, "wave_set_live", args | {"change": fast}), ceiling
        )
        preview = live._ok(
            await live._call(r, "wave_preview_set_live", {"change": fast})
        )
        assert preview["arguments"] is None
        assert ceiling in " ".join(preview["blocked"]), preview
        assert live._writes(r, mark) == [] and len(live._ops(r)) == operations


@pytest.mark.anyio
@pytest.mark.parametrize(
    "start,change",
    [
        (
            {"shape": "pulse", "pulse_hold": "width", "pulse_width": 50e-9},
            {"pulse_period": 100e-9, "pulse_hold": "duty"},
        ),
        ({"frequency": 10e6}, {"shape": "pulse", "pulse_hold": "width"}),
        ({"frequency": 20e6}, {"shape": "pulse", "pulse_hold": "width"}),
        (
            {"shape": "pulse", "pulse_hold": "width", "pulse_width": 50e-9},
            {"pulse_period": 100e-9, "pulse_hold": "duty", "pulse_duty": 50},
        ),
        (
            {"frequency": 10e6, "pulse_duty": 5},
            {"shape": "pulse", "pulse_duty": 50},
        ),
        (
            {"frequency": 1, "pulse_hold": "width", "pulse_width": 50e-9},
            {"shape": "pulse", "frequency": 10e6},
        ),
    ],
)
async def test_use_a_hold_that_fits_the_next_pulse_period(tmp_path, start, change):
    async with generator_rig(ADAPTER, tmp_path) as r:
        await r.tool("configure", **start)
        result = await r.tool("configure", **change)
        settings = result.after.settings
        assert settings["pulse_period"] == 100e-9
        assert settings["pulse_duty"] == 50
        assert settings["pulse_width"] == 50e-9
        assert settings["pulse_hold"] == change.get(
            "pulse_hold", start.get("pulse_hold", "duty")
        )


@pytest.mark.anyio
async def test_pulse_timing_changes_are_expected(tmp_path):
    async with generator_rig(ADAPTER, tmp_path) as r:
        pulse = await r.tool("configure", shape="pulse", frequency=10000)
        assert {"pulse_period", "pulse_width"} <= set(pulse.side_effects)
        assert not pulse.unexpected
        width = await r.tool("configure", pulse_width=25e-6)
        assert width.side_effects == ["pulse_duty"] and not width.unexpected
        duty = await r.tool("configure", pulse_duty=50)
        assert duty.side_effects == ["pulse_width"] and not duty.unexpected
        period = await r.tool("configure", pulse_hold="width", pulse_period=200e-6)
        assert period.side_effects == ["frequency", "pulse_duty"]
        assert not period.unexpected


@pytest.mark.anyio
async def test_configure_reports_unwritten_changes_even_during_display_repair(tmp_path):
    async with generator_rig(ADAPTER, tmp_path) as r:
        # Runs 2 and 2b saw these changes without isolating their cause.
        replies = {
            "SOURce1:FM:DEViation?": b"1.00000E3\n",
            "SOURce1:PWM:DEViation:DCYCle?": b"0.0\n",
        }
        r.tap.rewrite = lambda m: (
            (lambda _: replies[m]) if r.writes and m in replies else None
        )
        result = await r.tool("configure", frequency=1000)
        assert result.unexpected == ["fm_deviation", "pwm_deviation"]
        assert result.after.settings["fm_deviation"] == 1000
        assert result.after.settings["pwm_deviation"] == 0


async def _turn_on_refuses(r, tmp_path):
    """Whether the turn-on's preview proposes nothing: the verdict configure's
    note must agree with. One rule judges the peaks everywhere: as the generator
    displays them, at its resolution."""
    if r.driver.timer is None:
        r.driver.timer = TimerBook(
            "wave",
            r.driver.unit.instrument_serial,
            [r.channel],
            tmp_path,
            clock=r.clock.monotonic,
            wall=r.clock.wall,
        )
    preview = await r.tool("preview_output_on")
    return preview.arguments is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    "limit,settings",
    [
        (0.25, {"amplitude": 0.5, "offset": 0}),
        (1, {"amplitude": 2}),
        (0.25, {"shape": "dc", "offset": 0.25}),
        (0.25, {"shape": "dc", "offset": -0.25}),
        (0.25, {"shape": "dc", "low": -0.25, "high": 0.75}),
        (0.1236, {"amplitude": 0.2472}),
    ],
)
async def test_configure_accepts_peaks_at_the_limit(tmp_path, limit, settings):
    async with generator_rig(ADAPTER, tmp_path, limit=limit) as r:
        result = await r.tool("configure", **settings)
        assert not any("output_on would refuse" in n for n in result.notes)
        # The same decision must follow from a fresh read alone.
        again = await r.tool("configure")
        assert not any("output_on would refuse" in n for n in again.notes)
        assert not await _turn_on_refuses(r, tmp_path)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "limit,amplitude", [(0.1236, 0.2478), (0.25, 0.5002), (0.1236, 0.24722)]
)
async def test_configure_keeps_fractional_millivolt_limits(tmp_path, limit, amplitude):
    async with generator_rig(ADAPTER, tmp_path, limit=limit) as r:
        result = await r.tool("configure", amplitude=amplitude, offset=0)
        assert result.after.limits == f"CH1 −{limit} V to +{limit} V at High Z"
        assert r.sim.setup.amplitude / 2 > limit
        # Hidden digits past the limit: the note and the turn-on agree, both
        # judging the display.
        noted = any("wave_output_on would refuse" in n for n in result.notes)
        assert noted == await _turn_on_refuses(r, tmp_path)


@pytest.mark.anyio
@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize("both", [False, True])
async def test_dc_checks_the_midpoint_of_the_written_endpoints(tmp_path, sign, both):
    async with generator_rig(ADAPTER, tmp_path, limit=0.25) as r:
        center = sign * 0.2504
        if both:
            changes = {"high": center + 0.5, "low": center - 0.5}
        else:
            # The other end stays at its initial -1 V or +1 V.
            changes = {"high": 1.5008} if sign == 1 else {"low": -1.5008}
        result = await r.tool("configure", shape="dc", **changes)
        assert result.after.settings["offset"] == sign * 0.25
        assert r.sim.setup.offset == pytest.approx(center)
        # The display reads the midpoint at the limit: by design it passes, in
        # the note and at the turn-on alike.
        noted = any("wave_output_on would refuse" in n for n in result.notes)
        assert noted == await _turn_on_refuses(r, tmp_path)


@pytest.mark.anyio
async def test_rounded_readbacks_bound_the_retained_signal(tmp_path):
    async with generator_rig(ADAPTER, tmp_path, limit=5) as r:
        result = await r.tool("configure", amplitude=10.004)
        assert result.after.settings["amplitude"] == 10
        assert result.after.peaks.high >= r.sim.setup.amplitude / 2
        assert result.after.peaks.low <= -r.sim.setup.amplitude / 2
        # The report keeps the bounds, but the turn-on judges the displayed
        # peaks, +/-5 V: at the limit.
        assert not any("wave_output_on" in note for note in result.notes)
        assert (await r.tool("status")).channels["CH1"] == result.after
        again = await r.tool("configure")
        assert not any("wave_output_on would refuse" in n for n in again.notes)
        # 10.02 Vpp shows peaks of +/-5.01 V: more than half the 10 mV step past.
        past = await r.tool("configure", amplitude=10.02)
        assert any(
            "outside" in note and "wave_output_on" in note for note in past.notes
        )
        again = await r.tool("configure")
        assert any("wave_output_on would refuse" in n for n in again.notes)
        # A legitimate maximum can read slightly beyond the rating after scaling.
        await r.tool("configure", amplitude=20)
        await r.run(lambda ctx: r.driver.set_load(ctx, "CH1", 1000))
        ch = (await r.tool("status")).channels["CH1"]
        assert ch.settings["high"] == 9.525 and ch.peaks.high == 10
        assert ch.peaks.low == -10
        assert (await r.tool("configure", frequency=1000)).after.peaks == ch.peaks


@pytest.mark.anyio
@pytest.mark.parametrize(
    "amplitude,query,reply",
    [
        (2, "SOURce1:VOLTage:OFFSet?", 10),
        (None, "SOURce1:VOLTage:OFFSet?", 5),
        (None, "SOURce1:VOLTage:OFFSet?", 1),
        # A coarse amplitude cannot explain a displacement of both ends.
        (10.004, "SOURce1:VOLTage:OFFSet?", 0.003),
        (10.004, "SOURce1:VOLTage:OFFSet?", -0.003),
        # An offset error cannot explain a wider swing either.
        (2, ADAPTER.amplitude, 2.002),
        # These endpoints still round correctly, but the signal cannot
        # fit the instrument's own window or its minimum swing.
        (2, "SOURce1:VOLTage:LIMit:HIGH?", 0.99),
        (2, "SOURce1:VOLTage:LIMit:LOW?", -0.99),
        (None, "SOURce1:VOLTage:LIMit:HIGH?", 6),
        (0.020, ADAPTER.amplitude, 0.019),
    ],
)
async def test_impossible_display_levels_never_earn_a_write(
    tmp_path, amplitude, query, reply
):
    async with generator_rig(ADAPTER, tmp_path) as r:
        if amplitude is not None:
            await r.tool("configure", amplitude=amplitude)
        # At 50 Ω even 1 V offset, though within the physical rating, is
        # impossible with the observed endpoints of a centred 1 Vpp sine.
        before = r.writes
        r.tap.rewrite = lambda m: (
            (lambda _: f"{reply}\n".encode()) if m == query else None
        )
        ch = (await r.tool("status")).channels["CH1"]
        assert ch.peaks is None and ch.peaks_reason
        with pytest.raises(ToolError, match="peaks"):
            await r.tool("configure", frequency=1000)
        with pytest.raises(ToolError, match="peaks"):
            await r.direct("SOUR1:FREQ 1000")
        assert r.writes == before


@pytest.mark.anyio
async def test_power_on_in_the_error_queue_is_not_a_fault(tmp_path):
    async with generator_rig(ADAPTER, tmp_path) as r:
        # The resync on open leaves its probe's reply unread, and the worker's
        # identity query interrupts it: that -410 is expected, once.
        seen = []
        r.tap.rewrite = lambda m: (
            (lambda data: seen.append(data) or data) if m == "SYSTem:ERRor?" else None
        )
        result = await r.tool("status")
        assert any(reply.startswith(b"-410") for reply in seen)
        r.tap.rewrite = None
        assert not result.errors and not r.sim.errors
        assert not result.notes and not result.notices
        assert r.worker.state.health is Health.OK
        r.sim.errors.append((-410, "Query INTERRUPTED"))
        assert "-410" in (await r.tool("status")).errors[0]
        r.tap.rewrite = lambda m: (
            (lambda _: b"9.9E37\n")
            if m in ("SOURce1:VOLTage:LIMit:HIGH?", "SOURce1:VOLTage:OFFSet?")
            else None
        )
        ch = (await r.tool("status")).channels["CH1"]
        assert ch.instrument_limits["high"] is None and ch.peaks is None
        r.tap.rewrite = lambda m: (
            (lambda _: b"1E9\n") if m == ADAPTER.amplitude else None
        )
        ch = (await r.tool("status")).channels["CH1"]
        assert ch.settings["amplitude"] is None and ch.peaks is None
        with pytest.raises(ToolError, match="peaks"):
            await r.tool("configure", frequency=1000)
        assert not r.writes


@pytest.mark.anyio
@pytest.mark.parametrize(
    "command",
    [
        "SYST:KLOC ON",
        "SYST:KLOC 1",
        "SOUR1:AM:SOUR EXT",
        "SOUR1:FM:SOUR EXTERNAL",
        "SOUR1:PM:SOUR EXT",
        "SOUR1:FSK:SOUR EXT",
        "SOUR1:PWM:SOUR EXT",
        'SOUR1:COMB:FEED "EXT"',
        'SOUR1:COMB:FEED "BOTH"',
    ],
)
async def test_lock_and_external_values_are_refused_on_every_route(tmp_path, command):
    async with generator_rig(ADAPTER, tmp_path) as r:
        parsed = parse(r.catalog, command)
        reason = "lock" if "KLOC" in command else "external"
        said = ""
        try:
            await r.direct(command)
        except ToolError as refused:
            said = str(refused)
        assert reason in said and not r.tap.received
        with pytest.raises(ToolError, match=reason):
            await r.run(lambda ctx: ctx.send(parsed.entry.id, parsed.args))
        with pytest.raises(ToolError, match=reason):
            await r.run(lambda ctx: ctx.direct(parsed))
        if reason == "external":
            key = (
                "noise_add"
                if "COMB" in command
                else command.split(":")[1].lower() + "_source"
            )
            with pytest.raises(ToolError, match=reason):
                await r.tool("configure", **{key: "external"})
            if key == "am_source":
                # The panel can select an external input before a later enable.
                r.tap.rewrite = lambda m: (
                    (lambda _: b"EXT\n") if m == "SOURce1:AM:SOURce?" else None
                )
                with pytest.raises(ToolError, match=reason):
                    await r.tool("configure", am=True)
                with pytest.raises(ToolError, match=reason):
                    await r.direct("SOUR1:AM:STAT ON")
        assert not r.writes


@pytest.mark.anyio
async def test_direct_sets_are_refused_while_an_output_is_on_or_unknown(tmp_path):
    async with generator_rig(ADAPTER, tmp_path) as r:
        r.sim.panel_channel_on_off()
        assert (await r.direct("OUTP1?")).reply == "1"
        with pytest.raises(ToolError, match="wave_set_live"):
            await r.direct("SOUR1:FREQ 1000")
        r.garble("OUTPut1?")
        with pytest.raises(ToolError, match="wave_status"):
            await r.direct("*TRG")
        assert not r.writes
        r.sim.panel_channel_on_off()
        r.garble("SOURce1:VOLTage?")
        with pytest.raises(ToolError, match="peaks"):
            await r.direct("SOUR1:FREQ 1000")
        r.tap.rewrite = None
        r.sim.panel_set_unit("VRMS")
        result = await r.direct("SOUR1:VOLT 1.5")
        assert result.before["channels"]["CH1"]["settings"]["unit"] == "Vrms"
        assert result.after["channels"]["CH1"]["settings"]["amplitude"] == 1.5
        assert not result.errors and r.writes[-1] == "SOURce1:VOLTage 1.5"
        assert r.sim.setup.amplitude == 1.5
        assert r.sim.setup.unit == "VPP"
        r.sim.panel_set_unit("VRMS")
        result = await r.direct("SOUR1:FREQ 1234")
        assert not result.errors and r.sim.setup.frequency == 1234
        assert r.sim.setup.unit == "VPP"


@pytest.mark.anyio
async def test_a_timer_stop_read_off_ends_its_obligation_despite_a_later_fault(
    tmp_path,
):
    async with generator_rig(ADAPTER, tmp_path) as r:
        await r.tool("status")
        r.adapter.turn_on(r.sim)
        book = make_book(tmp_path, r.clock, unit="wave")
        turn_on(book, "op-1", 1)
        r.clock.sleep(1)
        # OFF is sent and read off; then the error queue's reply is lost on a
        # link that can't be cleared.
        r.adapter.jam_link(r)
        r.lose_next(r.adapter.errors)
        await run_due(
            book,
            submit=r.worker.submit,
            stamps=FakeStamps(Log()),
            turn_off=r.driver.turn_off_channel,
        )
        assert not r.adapter.is_on(r.sim)
        assert book.pending_op(r.channel) is None
        assert r.worker.state.snapshot["channels"][r.channel]["live"] == "unknown"


@pytest.mark.anyio
async def test_endpoints_at_the_minimum_swing_around_a_hidden_offset(tmp_path):
    async with generator_rig(ADAPTER, tmp_path) as r:
        await r.tool("configure", amplitude=0.020, offset=0.0014)
        result = await r.tool("configure", high=0.011, low=-0.009)
        assert result.after.settings["high"] == pytest.approx(0.011)
        assert result.after.settings["low"] == pytest.approx(-0.009)


@pytest.mark.anyio
async def test_a_refused_second_endpoint_is_reported_not_swapped(tmp_path):
    async with generator_rig(ADAPTER, tmp_path, limit=1) as r:
        # High goes first; low then leaves a swing below the minimum.
        with pytest.raises(ToolError, match="-222.*Data out of range") as failure:
            await r.tool("configure", high=0.6, low=0.59)
        assert "LOW" in "".join(failure.value.errors)
        assert r.writes.count("SOURce1:VOLTage:HIGH 0.6") == 1


@pytest.mark.anyio
async def test_a_refused_later_setting_is_reported_after_the_endpoints(tmp_path):
    async with generator_rig(ADAPTER, tmp_path) as r:
        refusing = []

        def refuse(message):
            # The generator refuses the polarity write, changing nothing.
            if "POL" in message and "?" not in message:
                refusing.append(message)
                return True
            return False

        def rewrite(message):
            # Its error check reads the refusal.
            if message == r.adapter.errors and refusing:
                refusing.clear()
                return lambda _: b'-222,"Data out of range"\n'
            return None

        r.tap.drop, r.tap.rewrite = refuse, rewrite
        with pytest.raises(ToolError, match="-222.*Data out of range"):
            await r.tool("configure", high=0.2, low=-0.1, polarity="inverted")
        assert r.writes.count("SOURce1:VOLTage:HIGH 0.2") == 1
        assert r.writes.count("SOURce1:VOLTage:LOW -0.1") == 1


@pytest.mark.anyio
async def test_an_upload_cut_short_while_an_output_plays_fails_closed(
    tmp_path, monkeypatch
):
    # The AFG may still be reading the block, taking every probe and OFF as
    # samples: nothing may count the link in step, or the output off.
    async with generator_rig(ADAPTER, tmp_path) as r:
        stop = r.driver.panel_stop()
        r.adapter.turn_on(r.sim)
        await r.tool("status")
        opened = []
        open_transport = TekAFGTransport.open

        def tracked(transport):
            opened.append(transport)
            open_transport(transport)

        monkeypatch.setattr(TekAFGTransport, "open", tracked)
        write = SimKernelPort.write

        def cut(port, data):
            if not data.startswith(b"TRACe:DATA EMEM"):
                return write(port, data)
            monkeypatch.setattr(SimKernelPort, "write", write)
            port.short_write_next = 100
            write(port, data)
            raise TimeoutError(errno.ETIMEDOUT, "the bulk-OUT transfer timed out")

        monkeypatch.setattr(SimKernelPort, "write", cut)
        mark = len(r.tap.received)
        with pytest.raises(TransportError):
            await r.tool("arb_load", points=[8191] * 1000)
        # The recovery stops at the first probe the AFG takes as samples.
        sent = r.tap.received[mark:]
        cut_at = next(i for i, m in enumerate(sent) if m.startswith("TRACe:DATA"))
        assert sent[cut_at + 1 :] == [r.adapter.identify]
        assert r.worker.state.health is Health.QUARANTINED
        with pytest.raises((TransportError, UnitUnavailable)):
            await r.tool("status")
        report = await r.bench_safe()
        assert report.outputs == {r.channel: "unknown"}
        assert any(stop in note for note in report.notes)
        assert r.worker.state.health is Health.QUARANTINED
        assert r.worker.state.snapshot["channels"][r.channel]["live"] != "off"
        assert r.adapter.is_on(r.sim)
        # After the cut, only probes went out, each open on a fresh transport.
        after = r.tap.received[mark:]
        assert set(after[cut_at + 1 :]) == {r.adapter.identify}
        assert r.adapter.off not in after
        assert opened and len(set(map(id, opened))) == len(opened)


@pytest.mark.anyio
async def test_levels_are_written_in_vpp_after_the_unit_is_set_and_verified(tmp_path):
    # Programmer pp. 2-75 and 2-77: amplitude is in the unit VOLTage:UNIT sets, so a
    # level goes out only once the unit reads back as Vpp.
    async with generator_rig(ADAPTER, tmp_path) as r:
        await r.tool("configure")
        assert r.sim.panel_set_unit("VRMS")
        mark = len(r.tap.received)
        result = await r.tool("configure", amplitude=1, offset=0)
        assert result.after.settings["unit"] == "Vpp"
        sent = r.tap.received[mark:]
        unit = sent.index("SOURce1:VOLTage:UNIT VPP")
        read = sent.index("SOURce1:VOLTage:UNIT?", unit)
        level = next(i for i, m in enumerate(sent) if m.startswith("SOURce1:VOLTage "))
        assert unit < read < level
