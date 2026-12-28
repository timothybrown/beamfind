"""The AFG3021B, whose driver was written from its manuals, over its simulator."""

import math
import time
from dataclasses import replace

import pytest

from beamfind.config import ConfigError
from beamfind.instruments.base import SUPPORT_FORM, ToolError
from beamfind.instruments.tek_afg3000 import TekAFG3000
from beamfind.sim.tek_afg3000 import SimAFG3021B
from beamfind.transports.usbtmc import UsbtmcTransport
from beamfind.workers import Refused
from tests.generator import conformance
from tests.generator.conformance import CHECKS, generator_rig, run_conformance
from tests.instruments import test_tek_afg
from tests.test_bench_identify import Bus, identify
from tests.test_benchfile_units import example_path
from tests.test_server import settle
from tests.test_setup_tools import edited, served

pytestmark = pytest.mark.anyio


def _jam(rig):
    """No clear helps, and before the first connection a read is already waiting."""
    rig.sim.recovers_by = "nothing"
    if not rig.worker.state.connected:
        rig.sim.on_read_request(64)


ADAPTER = replace(
    test_tek_afg.ADAPTER,
    family=TekAFG3000,
    make_sim=SimAFG3021B,
    transport=UsbtmcTransport,
    jam_link=_jam,
    unjam_link=lambda rig: setattr(rig.sim, "recovers_by", "clear"),
    frequency_after=250000,
    entry={"unconfirmed": True},
    stop_failure=ToolError,
    clear_when_garbled=False,
)
# No grant covers a model that nobody has confirmed (``tests/test_from_manual.py``).
GRANTS = {
    "preview_gives_the_grant_notes_bench_arm_requires",
    "an_armed_live_change_keeps_every_state_inside_the_grant_and_stops_past_its_deadline",
}


@pytest.mark.parametrize("check", sorted(CHECKS.keys() - GRANTS))
async def test_conformance(check, tmp_path):
    await run_conformance(ADAPTER, tmp_path=tmp_path, only=check)


OUTSIDE = "manual doesn't allow|(above|below) the m|takes a .* signal up to"
PULSE = {"shape": "pulse"}
BURST = {"burst": True}


@pytest.mark.parametrize(
    "start,past,within,direct",
    [
        ({}, {"phase": 3.142}, {"phase": math.pi}, "PHAS 3.142"),
        ({}, {"phase": -3.142}, {"phase": -math.pi}, "PHAS -3.142"),
        ({}, {"frequency": 25_000_001}, {"frequency": 25e6}, "FREQ 25000001"),
        (
            {"shape": "square"},
            {"frequency": 13e6},
            {"frequency": 12.5e6},
            "FREQ 13000000",
        ),
        ({"shape": "sinc"}, {"frequency": 251e3}, {"frequency": 250e3}, "FREQ 251000"),
        ({"shape": "edit"}, {"frequency": 9e-4}, {"frequency": 1e-3}, "FREQ 0.0009"),
        (BURST, {"frequency": 13e6}, {"frequency": 12.5e6}, "FREQ 13000000"),
        ({"frequency": 2e7}, BURST, BURST | {"frequency": 1e7}, "BURS ON"),
        (
            BURST,
            {"frequency": 2e7},
            {"burst": False, "frequency": 2e7},
            "FREQ 20000000",
        ),
        # Another mode ends the burst, and with it the burst's lower limit.
        (BURST, {"frequency": 2e7}, {"frequency": 2e7, "am": True}, None),
        (
            PULSE | BURST,
            {"pulse_width": 5e-6},
            {"frequency": 1e5, "pulse_width": 5e-6, "pwm": True},
            None,
        ),
        # A pulse's highest frequency is lower, so its period gets longer.
        (
            {"frequency": 25e6},
            PULSE | {"pulse_width": 52e-9},
            PULSE | {"pulse_width": 40e-9},
            None,
        ),
        (
            BURST | {"shape": "edit"},
            {"frequency": 6.3e6},
            {"frequency": 6.25e6},
            "FREQ 6300000",
        ),
        (
            {"shape": "ramp"},
            {"sweep": True},
            {"sweep_stop": 250e3, "sweep": True},
            "FREQ:MODE SWE",
        ),
        (
            {"shape": "ramp", "sweep_start": 1e3, "sweep_stop": 2e5},
            {"sweep_center": 1e5, "sweep_span": 1e5, "sweep_stop": 1e6},
            {"sweep_center": 1e5, "sweep_span": 1e5},
            None,
        ),
        (
            {"sweep_stop": 1e6, "sweep": True},
            {"shape": "ramp"},
            {"shape": "square"},
            "FUNC RAMP",
        ),
        (
            {"sweep_start": 5e6, "sweep_stop": 6e6},
            {"shape": "ramp", "sweep_start": 1e3, "sweep_stop": 3e5},
            {"shape": "ramp", "sweep_start": 1e3, "sweep_stop": 2e5},
            None,
        ),
        ({"shape": "sinc"}, {"pm": True}, {"am": True}, "PM:STAT ON"),
        (
            {},
            {"frequency": 2000, "pwm": True},
            {"frequency": 2000, "am": True},
            "PWM:STAT ON",
        ),
        (PULSE, {"phase": 1}, {"shape": "sine", "phase": 1}, "PHAS 1"),
        (
            {"pm": True},
            {"shape": "gaussian"},
            {"shape": "gaussian", "pm": False},
            "FUNC GAUS",
        ),
        ({"fsk": True}, {"shape": "sinc"}, {"shape": "noise"}, "FUNC SINC"),
        (
            {"shape": "ramp"},
            {"fsk_frequency": 251e3},
            {"fsk_frequency": 250e3},
            "FSK 251000",
        ),
        (
            {"sweep_hold": 290},
            {"sweep_time": 11},
            {"sweep_time": 295, "sweep_hold": 4},
            "SWE:TIME 11",
        ),
        ({}, {"amplitude": 0.019}, {"amplitude": 0.02}, "VOLT 0.019"),
        ({}, {"offset": 9.01}, {"offset": 9}, "VOLT:OFFS 9.01"),
        ({}, {"high": 10, "low": 9.99}, {"high": 10, "low": 9.98}, None),
        (PULSE, {"pulse_width": 22e-9}, {"pulse_width": 22.5e-9}, "PULS:WIDT 22E-9"),
        (
            PULSE | {"pulse_width": 450e-9},
            {"pulse_leading": 626e-9},
            {"pulse_leading": 625e-9},
            "PULS:TRAN 626E-9",
        ),
        (PULSE, {"pulse_delay": 1.1e-6}, {"pulse_delay": 1e-6}, "PULS:DEL 1.1E-6"),
        (
            PULSE | BURST,
            {"pulse_delay": 472e-9},
            {"pulse_delay": 471e-9},
            "PULS:DEL 472E-9",
        ),
        (PULSE, {"pwm_deviation": 48}, {"pwm_deviation": 47}, "PWM:DEV:DCYC 48"),
        (
            PULSE | {"pwm_deviation": 40, "pwm": True},
            {"pulse_width": 100e-9},
            {"pulse_width": 450e-9},
            "PULS:WIDT 100E-9",
        ),
    ],
)
async def test_nothing_past_a_printed_range_is_sent(
    tmp_path, start, past, within, direct
):
    """The manual says that a value out of range becomes a default one, so the generator
    isn't relied on to refuse it. What's just inside goes through, and the simulated
    one, which has the same ranges, takes it."""
    async with generator_rig(ADAPTER, tmp_path) as r:
        await r.tool("configure", **start)
        before = list(r.writes)
        with pytest.raises((ToolError, Refused), match=OUTSIDE):
            await r.tool("configure", **past)
        if direct is not None:
            with pytest.raises((ToolError, Refused), match=OUTSIDE):
                await r.direct(f"SOUR1:{direct}")
        assert r.writes == before
        await r.tool("configure", **within)
        assert len(r.writes) == len(before) + len(within)


@pytest.mark.parametrize("change", [{"frequency": 13e6}, {"sweep_time": 300}])
async def test_a_live_change_past_a_printed_range_is_refused_with_nothing_sent(
    tmp_path, change
):
    async with conformance._live_rig(ADAPTER, tmp_path) as r:
        await conformance._ready(r)
        conformance._ok(await conformance._call(r, "wave_configure", BURST))
        await conformance._turn_on(r)
        args = await conformance._live_preview(r, {"frequency": 1e7})
        mark = len(r.tap.received)
        for tool, arguments in (
            ("configure", change),
            ("set_live", args | {"change": change}),
        ):
            conformance._refused(
                await conformance._call(r, f"wave_{tool}", arguments),
                "manual doesn't allow",
            )
        preview = conformance._ok(
            await conformance._call(r, "wave_preview_set_live", {"change": change})
        )
        assert preview["arguments"] is None
        assert "manual doesn't allow" in str(preview["blocked"])
        assert conformance._writes(r, mark) == [] and r.adapter.is_on(r.sim)


@pytest.mark.parametrize("words", [("OFF", "ON"), ("+0", "+1"), ("NO", "ON")])
async def test_it_connects_once_its_panel_reads_as_unlocked(tmp_path, words):
    async with generator_rig(ADAPTER, tmp_path) as r:
        r.sim.lock_reads = words
        ADAPTER.lock(r.sim)
        if words[0] == "NO":  # which says nothing
            with pytest.raises(Refused, match="confirm that the generator's panel"):
                await r.tool("configure", frequency=2000)
            return
        await r.tool("configure", frequency=2000)
        assert (await r.tool("status")).panel_locked is False and not r.sim.klock


async def test_a_stop_that_does_nothing_leads_to_the_panel(tmp_path):
    async with generator_rig(ADAPTER, tmp_path) as r:
        r.adapter.turn_on(r.sim)
        r.tap.drop = lambda message: message.startswith("OUTPut1 ")
        for stop in (r.bench_safe, lambda: r.tool("output_off")):
            report = await stop()
            assert report.outputs == {"CH1": "on"}
            assert any(r.driver.panel_stop() in note for note in report.notes)
            assert "up to 5 V" in report.cannot_switch[0]
        r.tap.drop = None
        r.garble(r.adapter.output)
        report = await r.bench_safe()
        assert report.outputs == {"CH1": "unknown"}
        assert any(r.driver.panel_stop() in note for note in report.notes)
        [notice] = r.driver.always_live()
        assert "Trigger Out" in notice and "may run with the main output off" in notice


async def test_a_stop_sends_another_model_on_its_usb_id_only_the_question(tmp_path):
    """One page on the web gives this USB ID to an AFG3102."""
    async with generator_rig(ADAPTER, tmp_path) as r:
        cleared = []
        r.sim.name, r.sim.clear = "TEKTRONIX,AFG3102", lambda: cleared.append(1)
        r.sim.serial = "7654321"
        report = await r.bench_safe()
        assert report.outputs == {"CH1": "unknown"}
        with pytest.raises(ToolError) as refused:
            await r.tool("output_off")
        for said in (str(report), str(refused.value)):
            assert "says that it's another instrument" in said
            assert r.driver.panel_stop() in said
        assert set(r.tap.received) == {"*IDN?"} and not cleared

    # Four fields alone don't make another model, or CH1 would stay on: a late answer to
    # another question, and its own answer cut short. The stop clears and asks again.
    for late in (
        b'"USER1","USER2","USER3","EMEM1"\n',
        b"1,2,3,4\n",
        b"TEKTRONIX,AFG3021B,1234567,\n",
    ):
        answers = [late]
        async with generator_rig(ADAPTER, tmp_path) as r:
            r.adapter.turn_on(r.sim)
            r.tap.rewrite = lambda _, a=answers: (lambda _: a.pop()) if a else None
            assert (await r.bench_safe()).outputs == {"CH1": "off"}, late


async def test_a_name_it_doesnt_drive_is_refused_in_words_that_help(
    tmp_path, monkeypatch, unit_config
):
    """The manual's one reply says AFG3021, so the first real AFG3021B may too. What's
    needed to add that name is in the refusal, without the serial number."""
    bus, received = Bus(tmp_path, monkeypatch), []
    for minor, model in enumerate(("AFG3021", "AFG3102")):
        sim = SimAFG3021B(time.monotonic, serial=f"700000{minor}")
        sim.name, take = f"TEKTRONIX,{model}", sim.handle
        sim.handle = lambda m, take=take: (received.append(m), take(m))
        ids = {"vid": "0699", "pid": "0346", "serial": f"A{minor}", "product": ""}
        bus.plug(minor, f"2-{minor + 1}", sim, **ids)
    async with served(example_path(tmp_path)) as (app, client):
        app.scan_root = bus.root
        await settle(app)
        unnamed, other = await identify(client, "2-1", "2-2")
        [found, _] = edited(await client.call_tool("bench_scan"))["devices"]
    assert unnamed["outcome"] == "not_usable" and unnamed["add"] is None
    for words in (
        "model 'AFG3021' isn't one this driver lists",
        "probably just how an AFG3021B gives its name",
        "Beamfind needs exactly this line",
        "'TEKTRONIX,AFG3021,<serial>,SCPI:99.0 FV:2.0'",
        SUPPORT_FORM,
    ):
        assert words in unnamed["reason"]
    assert "TEKTRONIX, AFG3021, SCPI:99.0 FV:2.0" in found["support_request"]
    assert "7000000" not in str(unnamed) + str(found)
    assert other["add"] is None
    assert "Beamfind doesn't support the AFG3102 yet" in other["notes"][-1]
    assert received == [b"*IDN?\n"] * 2

    # An entry written by hand doesn't get one driven either.
    one = {"high": 1, "low": -1, "load": "high_z"}
    entry = {"driver": "tek_afg3000", "wiring": {}}
    driver = TekAFG3000(unit_config(**entry, limits={"CH1": one}))
    for row in TekAFG3000.models[1:]:
        with pytest.raises(ToolError, match=f"doesn't support the {row.idn_model} yet"):
            driver.check_identity(f"TEKTRONIX,{row.idn_model},1234567,FV:2.0")
    with pytest.raises(ConfigError, match="needs limits for CH1. "):
        TekAFG3000(unit_config(**entry, limits={"CH1": one, "CH2": one}))
