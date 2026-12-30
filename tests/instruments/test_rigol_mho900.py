"""The Rigol MHO900 family and the MHO98 over their simulated scope, through the server. What
they share with the DHO800 is tested there, and the generator in test_with_generator.py."""

import re

import pytest
from scope.conformance import CHECKS, run_conformance
from scope_bench import scope_bench, scope_unit

from beamfind.instruments.base import check_driver
from beamfind.instruments.loader import load_drivers
from beamfind.instruments.rigol_mho900 import RigolMHO900, RigolMHO900S
from beamfind.setup_tools import option_question
from beamfind.sim._scope_records import Signal
from beamfind.sim.rigol_mho900 import Answers, SimRigolMHO900

pytestmark = pytest.mark.anyio


@pytest.fixture(name="bench")
def rigol_bench(tmp_path, unit_config, monkeypatch):
    def start(model="MHO984", family=RigolMHO900, **options):
        how = {"answers": Answers(recovers_by="reopen"), "generator": False} | options
        return scope_bench(
            tmp_path,
            scope_unit(unit_config, family),
            family,
            lambda clock: SimRigolMHO900(model, clock=clock, **how),
            monkeypatch,
        )

    return start


@pytest.mark.parametrize("family", [RigolMHO900, RigolMHO900S])
@pytest.mark.parametrize("check", list(CHECKS))
async def test_conformance(check, tmp_path, family):
    if family is RigolMHO900S and check == "waveform_read_is_marked_busy":
        pytest.skip("one with outputs mustn't be: test_with_generator.py")
    check_driver(family)
    await run_conformance(
        family,
        lambda clock, serial: SimRigolMHO900(
            family.models[-1].idn_model,
            serial=serial,
            clock=clock,
            # Its transport isn't the driver's own, and has no limit.
            answers=Answers(stale_s=0.0, breaks_over=1e9),
        ),
        tmp_path=tmp_path,
        only=check,
        channel_off=lambda sim, ch: sim.panel_set(f"CHAN{ch[2:]}", on=False),
        error_read=(":SYSTem:ERRor?",),
        learn_add=lambda text, added: text + added,
    )


# What's on, what it triggers on, and which channel the first note warns of.
@pytest.mark.parametrize(
    "on,trigger,warned",
    [
        ("12", {"source": "CHAN1"}, None),
        ("23", {"source": "CHAN1"}, ("CH2", "triggers on CH1")),
        ("13", {"source": "CHAN2"}, ("CH3", "triggers on CH2")),
        ("12", {"source": "CHAN3"}, None),
        ("23", {"source": "CHAN2"}, None),
        ("23", {"source": "CHAN2", "trigger_type": "RUNT"}, ("CH2", "may trigger on CH1")),
    ],
)  # fmt: skip
async def test_a_trigger_on_a_channel_that_is_off_is_warned_of_first(
    bench, on, trigger, warned
):
    async with bench() as (call, sim, _, _, clock):
        await call("scope_status")
        for n in "1234":
            sim.panel_set(f"CHAN{n}", on=n in on, scale=0.5)
            sim.put(f"CHAN{n}", Signal("sine", 0.5, int(n) / 4 - 0.5, hz=330))
        sim.panel_set(**trigger)
        clock.sleep(1)
        sim.panel_run_stop()
        first = (await call("scope_capture", record="on_screen"))["notes"][0]
        assert (warned is None) is ("another channel's signal" not in first)
        assert warned is None or (warned[0] in first and warned[1] in first)


def setting(**settings):
    return {"channels": {"CH1": settings}}


# What's so before, what's asked, and what the error says. None: taken.
@pytest.mark.parametrize(
    "before,asked,found",
    [
        ({}, {"timebase": {"record_length": 100_000_000}}, None),
        ({}, {"timebase": {"record_length": 5_000_000}}, "no record_length 5000000"),
        ({}, {"acquisition": {"mode": "high_resolution"}}, None),
        ({}, setting(probe_ratio=15.0, bandwidth_limit="250mhz"), None),
        ({}, setting(probe_ratio=12.5), None),
        ({}, setting(scale_per_div=10.0, offset=50.0), None),
        ({"impedance": "FIFT"}, setting(scale_per_div=1.0, offset=3.0), None),
        ({"impedance": "FIFT"}, setting(scale_per_div=2.0), "2 V was asked for"),
        ({"impedance": "FIFT"}, setting(scale_per_div=2e-4), None),
        ({}, setting(impedance="50ohm", max_v=1.0), "at the scope's panel"),
        ({"trigger_type": "SET"}, {"trigger": {"holdoff_s": 2e-7}}, None),
    ],
)
async def test_a_setting_is_taken_or_the_error_says_why(bench, before, asked, found):
    async with bench() as (call, sim, tap, _, _):
        sim.panel_set("CHAN1" if "impedance" in before else None, **before)
        status = await call("scope_status")
        ohms = "50ohm" if "impedance" in before else "1Mohm"
        assert status["channels"]["CH1"]["impedance"] == ohms
        out = await call("scope_configure", fails=found is not None, **asked)
        assert found is None or found in out, out
        assert not [m for m in tap.received if re.search(r":IMPedance [A-Z]", m)]


@pytest.mark.parametrize("highest,noted", [(1.7, False), (3.0, True)])
async def test_points_near_the_end_of_the_range_are_noted(bench, highest, noted):
    async with bench() as (call, sim, _, _, clock):
        sim.panel_set("CHAN1", scale=0.5)
        sim.panel_set(time_scale=1e-3)
        sim.put("CHAN1", Signal("sine", highest, 0.0, hz=330))
        clock.sleep(1)
        out = await call("scope_capture", record="on_screen")
        ask = {"capture_id": out["capture_id"], "channel": "CH1"}
        window = await call("capture_window", **ask, start_s=-1e-3, stop_s=1e-3)
        for said in (out["notes"], window):
            assert ("may be cut off" in str(said)) is noted


@pytest.mark.parametrize("name,asks", [("MHO984", True), ("MHO98", False)])
def test_only_a_model_without_a_sure_generator_is_asked_about(name, asks):
    class App:
        driver_classes = load_drivers(None)

    reply = f"RIGOL TECHNOLOGIES,{name},1234567,00.01.00"
    found = RigolMHO900S.found_identity(reply)
    assert bool(option_question(App, RigolMHO900S, found)) is asks
