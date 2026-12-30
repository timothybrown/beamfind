"""The Rigol MSO5000 family over its simulated scope, through the server. What it shares with
the DHO800 and the DS1000Z is tested there, and its generator in test_with_generator.py."""

import re
import zlib

import pytest
from scope.conformance import CHECKS, run_conformance
from scope_bench import scope_bench, scope_unit

from beamfind.instruments.base import check_driver
from beamfind.instruments.rigol_mso5000 import RigolMSO5000, RigolMSO5000S
from beamfind.scope.bitmap import png_of
from beamfind.scope.types import whole_png
from beamfind.sim._scope_records import Signal
from beamfind.sim.rigol_mso5000 import Answers, SimRigolMSO5000
from tests.instruments.test_rigol_dho800 import judged

pytestmark = pytest.mark.anyio
SINE = Signal("sine", 2.5, -1.0, hz=330, noise=2)


@pytest.fixture(name="bench")
def rigol_bench(tmp_path, unit_config, monkeypatch):
    def start(model="MSO5074", family=RigolMSO5000, **options):
        how = {"answers": Answers(recovers_by="reopen"), "generator": False} | options
        return scope_bench(
            tmp_path,
            scope_unit(unit_config, family),
            family,
            lambda clock: SimRigolMSO5000(model, clock=clock, **how),
            monkeypatch,
        )

    return start


@pytest.mark.parametrize("family", [RigolMSO5000, RigolMSO5000S])
@pytest.mark.parametrize("check", list(CHECKS))
async def test_conformance(check, tmp_path, family):
    if family is RigolMSO5000S and check == "waveform_read_is_marked_busy":
        pytest.skip("one with outputs mustn't be: test_with_generator.py")
    check_driver(family)
    await run_conformance(
        family,
        lambda clock, serial: SimRigolMSO5000(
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


@pytest.mark.parametrize(
    "gain,middle,found",
    [
        (1.0, 128, None),
        # The scale that it really has, which is what its points go by.
        (0.9, 128, None),
        (
            1.3,
            128,
            "CH1's points come in steps of 0.026, and its scale would give 0.02",
        ),
        (1.0, 127, "CH1 is left out: its reference is 127"),
    ],
)
async def test_the_volts_go_by_the_step_that_the_scope_gives(
    bench, gain, middle, found
):
    async with bench() as (call, sim, _, app, clock):
        await call("scope_status")
        sim.panel_set("CHAN1", scale=0.5, offset=-0.7)
        sim.panel_set("CHAN1", gain=gain, middle=middle)
        sim.panel_set("CHAN2", on=True, scale=0.5)
        sim.panel_set(time_scale=1e-3, level=1.0)
        for name in ("CHAN1", "CHAN2"):
            sim.put(name, SINE)
        clock.sleep(5)
        began = clock.now
        out = await call("scope_capture", timeout_s=5)
        assert out["recording"] == "new" and judged(app, sim, out, began) == []
        assert out["left_out"] == (["CH1"] if middle == 127 else [])
        assert (found or "in steps of") in str(out["notes"]) or not found
        assert found or "in steps of" not in str(out["notes"])


def setting(**settings):
    return {"channels": {"CH2": settings}}


RUNS = {"run": True}
AUTO = {"trigger": {"mode": "auto"}}


# What's so before, what's asked, and what the error says. None: taken.
@pytest.mark.parametrize(
    "model,before,asked,found",
    [
        ("MSO5074", {}, {"timebase": {"record_length": 10_000_000}}, None),
        ("MSO5074", {}, {"timebase": {"record_length": "auto"}}, None),
        ("MSO5074", "rolls", {"timebase": {"seconds_per_div": 0.5}}, None),
        ("MSO5074", {}, {"acquisition": {"mode": "high_resolution"}}, None),
        ("MSO5074", {}, {"trigger": {"source": "line"}}, None),
        ("MSO5354", {}, {"timebase": {"seconds_per_div": 1e-9}}, None),
        # Stopped, it would ignore these.
        ("MSO5074", "stopped", {"timebase": {"record_length": 1_000_000}} | RUNS, None),
        ("MSO5074", "stopped", {"acquisition": {"mode": "peak"}} | AUTO, None),
        ("MSO5074", "stopped", {"timebase": {"record_length": 1_000_000}}, "only while it runs"),
        ("MSO5074", "stopped", RUNS, None),
        ("MSO5074", {}, {"acquisition": {"mode": "peak"}, "run": False}, "in a call of its own"),
        # And these of a channel that's off.
        ("MSO5074", {}, setting(enabled=True, scale_per_div=0.5, offset=1.5), None),
        ("MSO5074", {}, setting(scale_per_div=0.5), "0.5 V was asked for, and the scope took 0.05"),
        ("MSO5074", {}, setting(probe_ratio=0.0001), None),
        ("MSO5354", {}, setting(bandwidth_limit="200mhz"), None),
        ("MSO5204", {}, setting(bandwidth_limit="200mhz"), "200mhz was asked for, and the scope took full"),
        ("MSO5204", {}, setting(bandwidth_limit="250mhz"), "can be 20mhz, 100mhz, 200mhz and full"),
    ],
)  # fmt: skip
async def test_a_setting_goes_out_when_the_scope_takes_it(
    bench, model, before, asked, found
):
    async with bench(model) as (call, sim, _, _, _):
        if before == "stopped":
            sim.panel_run_stop()
        if before == "rolls":
            sim.panel_set(time_scale=0.2, time_mode="ROLL")
        out = await call("scope_configure", fails=found is not None, **asked)
        assert found is None or found in out, out


@pytest.mark.parametrize("four", [True, False])
async def test_two_more_channels_come_with_their_option(bench, four):
    """Beamfind asks for them in the first call, and not when it connects by itself."""
    asks = ":SYSTem:RAMount?"
    async with bench("MSO5072", four=four) as (call, _, tap, _, _):
        assert asks not in tap.received
        on = {"channels": {"CH4": {"enabled": True}}}
        said = await call("scope_configure", fails=not four, **on)
        assert asks in tap.received and (four or "CH4" in said)
        # Whoever asks for its name again doesn't take them away.
        await call("command_query", instrument="scope", command="*IDN?")
        assert len((await call("scope_status"))["channels"]) == (4 if four else 2)


async def test_the_picture_is_a_png_of_its_bitmap(bench):
    async with bench() as (call, sim, tap, _, _):
        out = await call("scope_screenshot")
        assert ":DISPlay:DATA?" in tap.received
        assert out["running"] is True
        bitmap = sim._q_screen([])[11:-1]
        png = png_of(bitmap)
        assert whole_png(png) and len(png) == out["bytes"]
        at = png.index(b"IDAT")
        lines = zlib.decompress(png[at + 4 : -16])
        wide = 1 + 3 * 1024  # each line begins with its filter
        assert lines[1:4] == b"\xff\0\0" and lines[-3:] == b"\0\0\xff"  # red, then blue
        assert len(lines) == 600 * wide


async def test_the_plain_driver_names_the_generator_and_leaves_it_alone(bench):
    """Else ``all_off`` would pass for it."""
    async with bench(generator=True) as (call, sim, tap, _, _):
        sim.panel_generator(2)
        status = await call("scope_status")
        safe = await call("bench_safe")
        for said in (status["outputs"], safe["units"]["scope"]["cannot_switch"]):
            assert "GI and GII" in said[0] and "rigol_mso5000_s does" in said[0]
            assert "TRIG OUT" in str(said[1:])
        assert not [m for m in tap.received if re.match(":SOUR|:BODE", m)]


async def test_without_the_option_a_failed_stop_names_the_other_driver(bench):
    """Every other call is refused then, and says to try a stop."""
    async with bench(family=RigolMSO5000S, generator=False) as (call, _, _, _, _):
        assert "its own turn-off" in await call("scope_status", fails=True)
        said = str(await call("bench_safe"))
        assert "`driver` to rigol_mso5000 in the bench file by hand" in said
