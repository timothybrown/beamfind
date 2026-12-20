"""An armed generator turn-on: bench_armed_call runs output_on inside a grant.

The grant's range, its time and the signed limits in force bound the call, at
bench_arm and again at the commit. The notes a person approves are the server's
own text: a line copied exactly passes, whatever characters the bench file put
in it, such as a µ in the wiring.
"""

import pytest
from conftest import make_unit_config
from test_generator_grants import SleepingClock, afg_transport, arm_args, call
from test_server import new_session, running, settle, sim_on, text

from beamfind.app import App
from beamfind.config import BenchConfig
from beamfind.generator.timer import TimerBook
from beamfind.sim.tek_afg import SimTekAFG

pytestmark = pytest.mark.anyio

LIMITS = {"CH1": {"high": 1.0, "low": -0.5, "load": "high_z"}}
# A µ from the bench file reaches the notes the user approves.
WIRING = {"CH1": "scope CH1", "TRIGGER_OUT": "scope CH3 through 10 µs of cable"}
GRANT = {"CH1": {"high": 0.6, "low": -0.5}}


@pytest.fixture
def clock() -> SleepingClock:
    return SleepingClock()


@pytest.fixture
async def bench(tmp_path, clock, monkeypatch):
    """A supply and a generator on one sleeping clock, started, the generator's
    signal a 1 Vpp sine at 0 V offset: peaks of ±0.5 V at High Z."""
    afg_transport(monkeypatch)
    afg = make_unit_config(name="afg", driver="tek_afg", limits=LIMITS, wiring=WIRING)
    config = BenchConfig(
        units={"supply": make_unit_config(), "afg": afg}, state_dir=tmp_path
    )
    sim = SimTekAFG(clock=clock.monotonic, serial=afg.instrument_serial)
    app = App(
        config,
        simulate=True,
        sims={"supply": sim_on(clock), "afg": sim},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        boot=clock.boot,
    )
    session = new_session()
    async with running(app, session):
        await settle(app)
        driver = app.drivers["afg"]
        if driver.timer is None:
            # The service gives each generator its timer book; this one has none.
            driver.timer = TimerBook(
                "afg",
                afg.instrument_serial,
                ["CH1"],
                tmp_path,
                clock=clock.boot,
                wall=clock.wall,
            )
        configured = await call(
            app, session, "afg_configure", {"amplitude": 1, "offset": 0}
        )
        assert not configured.is_error, text(configured)
        yield app, session, sim


async def _armed(app, session, grant=GRANT, minutes=10):
    preview = await call(app, session, "afg_preview_output_on", {"grant": grant})
    assert not preview.is_error, text(preview)
    notes = preview.structured_content["grant_notes"]
    assert any("µs" in line for line in notes), notes
    armed = await call(
        app, session, "bench_arm", arm_args({"afg": grant}, notes, minutes)
    )
    assert not armed.is_error, text(armed)


async def _preview(app, session, **arguments):
    preview = await call(app, session, "afg_preview_output_on", arguments)
    assert not preview.is_error, text(preview)
    assert preview.structured_content["arguments"], preview.structured_content
    return preview.structured_content["arguments"]


async def _run(app, session, arguments):
    return await call(
        app,
        session,
        "bench_armed_call",
        {"tool": "afg_output_on", "arguments": arguments},
    )


async def test_an_armed_generator_turn_on_inside_the_grant_runs(bench, clock):
    app, session, sim = bench
    await _armed(app, session)
    arguments = await _preview(app, session)
    assert arguments["envelope"] == {"CH1": {"high": 0.55, "low": -0.5}}
    # The notes carry the bench file's µ, and copied exactly they pass.
    assert any("µs" in line for line in arguments["notes"])
    result = await _run(app, session, arguments)
    assert not result.is_error, text(result)
    assert result.structured_content["result"]["outputs"] == {"CH1": "on"}
    assert sim.output_on
    op = app.journal.operations(unit="afg")[-1]
    assert (op["effect"], op["route"], op["status"]) == ("ENERGIZE", "arming", "done")
    assert op["detail"]["envelope"] == {"CH1": {"high": 0.55, "low": -0.5}}
    assert op["detail"]["service_timer"]["timer_s"] == arguments["timer_s"]
    # Inside its cover, a later change needs no prompt.
    changed = await call(app, session, "afg_configure", {"amplitude": 0.9})
    assert not changed.is_error, text(changed)


async def test_an_armed_generator_turn_on_beyond_the_grant_or_its_time_is_refused(
    bench, clock
):
    app, session, sim = bench
    await _armed(app, session)
    arguments = await _preview(app, session)
    wide = await _preview(app, session, envelope={"CH1": {"high": 0.75, "low": -0.5}})
    proposed = f"{arguments['timer_s']:.0f} s"
    first, *rest = arguments["notes"]
    for wrong in (
        wide,
        arguments
        | {"timer_s": 3000, "notes": [first.replace(proposed, "3000 s"), *rest]},
        arguments
        | {
            "timer_s": "none",
            "notes": ["Beamfind won't turn CH1 off by itself.", *rest],
        },
    ):
        refused = await _run(app, session, wrong)
        assert refused.is_error and "grant" in text(refused), text(refused)
        assert not sim.output_on
    # Past the grant's time, even a call inside its range is refused.
    clock.sleep(601)
    refused = await _run(app, session, arguments)
    assert refused.is_error and not sim.output_on, text(refused)
    assert all(op["status"] != "done" for op in app.journal.operations(unit="afg"))
