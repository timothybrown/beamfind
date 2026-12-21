"""bench_safe's report on a generator's outputs it can't switch off."""

import json

import pytest

from beamfind.bench_tools import BenchSafeResult
from beamfind.daemon import build_app
from beamfind.instruments.base import SUMMARY_MAX, SafeReport
from beamfind.sim.tek_afg import SimTekAFG
from tests.conftest import FakeClock
from tests.test_benchfile import write_bench
from tests.test_server import connected, new_session, running, text

GENERATOR = """[units.afg]
driver = "tek_afg"
usb_serial = "1234567"
instrument_serial = "1234567"
wiring_date = "2026-12-20"

[units.afg.wiring]
CH1 = "scope CH1"
TRIGGER_OUT = "scope CH3"

[units.afg.limits.CH1]
high = 1.0
low = -0.5
load = "high_z"
"""


def test_bench_safe_summary_names_outputs_it_cannot_switch():
    fixed = ["A fixed output (to scope CH3) is always live."]
    result = BenchSafeResult(
        all_off=False,
        units={
            "afg": SafeReport(
                unit="afg",
                outputs={"CH1": "off"},
                details={"error": "x" * 3000},
                cannot_switch=fixed,
            ),
            "psa": SafeReport(unit="psa", outputs={"CH1": "off"}),
        },
    )
    summary = result.summary()
    assert len(result.model_dump_json()) > SUMMARY_MAX  # so the summary is compact
    assert len(summary) <= SUMMARY_MAX
    shown = json.loads(summary)
    assert shown["outputs"] == {"afg": {"CH1": "off"}, "psa": {"CH1": "off"}}
    assert shown["cannot_switch"] == {"afg": fixed}


@pytest.mark.anyio
async def test_an_unreached_generator_still_lists_its_fixed_outputs(tmp_path):
    path = write_bench(tmp_path, GENERATOR)
    clock = FakeClock()
    sim = SimTekAFG(clock=clock.monotonic)
    sim.gone = True  # unplugged: bench_safe can't open it
    app = build_app(
        path,
        simulate=True,
        sims={"afg": sim},
        drivers_dir=path.parent / "drivers",
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
    )
    session = new_session()
    async with running(app, session), connected(app, "legacy", session) as client:
        safe = await client.call_tool("bench_safe")
        assert not safe.is_error, text(safe)
        report = safe.structured_content["units"]["afg"]
        assert report["outputs"] == {"CH1": "unknown"}
        [fixed] = report["cannot_switch"]
        assert "Trigger Out (to scope CH3)" in fixed
        panel = app.drivers["afg"].panel_stop()
        assert any(panel in note for note in report["notes"])
        assert "Trigger Out" in text(safe)
