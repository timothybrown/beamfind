"""An armed generator turn-on: bench_armed_call runs output_on inside a grant.

The grant's range, its time and the signed limits in force bound the call, at
bench_arm and again at the commit. The notes a person approves are the server's
own text: a line copied exactly passes, whatever characters the bench file put
in it, such as a µ in the wiring.
"""

import pytest
from conftest import make_unit_config
from test_generator_grants import SleepingClock, afg_transport, arm_args, call
from test_server import new_session, running, settle, sim_on, text, wait_for

from beamfind.app import App
from beamfind.config import BenchConfig
from beamfind.generator.live import TimerBook
from beamfind.sim.tek_afg import SimTekAFG
from beamfind.words import UNTIL_SESSION_ENDS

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


async def _run(app, session, arguments, tool="afg_output_on"):
    return await call(
        app,
        session,
        "bench_armed_call",
        {"tool": tool, "arguments": arguments},
    )


@pytest.mark.parametrize("minutes", [10, UNTIL_SESSION_ENDS])
async def test_an_armed_generator_turn_on_inside_the_grant_runs(bench, minutes):
    app, session, sim = bench
    await _armed(app, session, minutes=minutes)
    arguments = await _preview(app, session)
    assert (arguments["timer_s"] == 600) == (minutes == UNTIL_SESSION_ENDS)
    assert arguments["envelope"] == {"CH1": {"high": 0.501, "low": -0.5}}
    # The notes carry the bench file's µ, and copied exactly they pass.
    assert any("µs" in line for line in arguments["notes"])
    result = await _run(app, session, arguments)
    assert not result.is_error, text(result)
    assert result.structured_content["result"]["outputs"] == {"CH1": "on"}
    assert sim.output_on
    op = app.journal.operations(unit="afg")[-1]
    assert (op["effect"], op["route"], op["status"]) == ("ENERGIZE", "arming", "done")
    assert op["detail"]["envelope"] == {"CH1": {"high": 0.501, "low": -0.5}}
    assert op["detail"]["service_timer"]["timer_s"] == arguments["timer_s"]
    # Inside its cover, a later change needs no prompt.
    changed = await call(app, session, "afg_configure", {"amplitude": 0.9})
    assert not changed.is_error, text(changed)


async def test_an_armed_generator_turn_on_beyond_the_grant_or_its_time_is_refused(
    bench, clock
):
    app, session, sim = bench
    # Obtain valid prompt arguments before arming. Only the range exceeds
    # the grant, so the gate must refuse on the high bound itself.
    wide = await _preview(
        app, session, envelope={"CH1": {"high": 0.75, "low": -0.5}}, timer_s=60
    )
    await _armed(app, session)
    arguments = await _preview(app, session)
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
        if wrong is wide:
            assert "above the grant's high" in text(refused)
        assert not sim.output_on
    # Past the grant's time, even a call inside its range is refused.
    clock.sleep(601)
    refused = await _run(app, session, arguments)
    assert refused.is_error and not sim.output_on, text(refused)
    assert all(op["status"] != "done" for op in app.journal.operations(unit="afg"))


@pytest.mark.parametrize("tool", ["output_on", "set_live"])
@pytest.mark.parametrize(
    "grant,requested",
    [
        (GRANT["CH1"], {"high": 0.75, "low": -0.5}),
        ({"high": 0.6, "low": -0.4}, {"high": 0.6, "low": -0.5}),
        (GRANT["CH1"], GRANT["CH1"]),
    ],
)
async def test_armed_previews_clip_to_the_gate(bench, clock, tool, grant, requested):
    app, session, sim = bench
    assert sim.panel_set_amplitude(0.8)
    inputs = {"envelope": {"CH1": requested}, "timer_s": 45}
    if tool == "set_live":
        sim.panel_channel_on_off()
        inputs.update(envelope=requested, change={"offset": 0.1})
    name = f"afg_preview_{tool}"
    before = await call(app, session, name, inputs)
    assert not before.is_error, text(before)
    original = before.structured_content["arguments"]
    await _armed(app, session, {"CH1": grant})
    # Time spent waiting for the reading counts against the grant too.
    driver = app.drivers["afg"]
    read = driver.read_output

    def delayed(ctx, channel):
        clock.suspend(540)
        return read(ctx, channel)

    driver.read_output = delayed
    try:
        preview = await call(app, session, name, inputs)
    finally:
        driver.read_output = read
    assert not preview.is_error, text(preview)
    proposal = preview.structured_content
    assert not proposal["blocked"]
    args = proposal["arguments"]
    assert args["envelope"] == ({"CH1": grant} if tool == "output_on" else grant)
    assert 1 <= args["timer_s"] <= 30
    if requested != grant:
        # Keep the timer short enough to exercise the range check alone.
        refused = await _run(app, session, original, f"afg_{tool}")
        bound = (
            "above the grant's high"
            if requested["high"] > grant["high"]
            else "below the grant's low"
        )
        assert refused.is_error and bound in text(refused), text(refused)
    accepted = await _run(app, session, args, f"afg_{tool}")
    assert not accepted.is_error, text(accepted)
    assert accepted.structured_content["result"]["envelope"] == args["envelope"]


@pytest.mark.parametrize("tool", ["output_on", "set_live"])
async def test_an_armed_preview_flags_peaks_outside_the_grant(bench, tool):
    app, session, sim = bench
    inputs = {"envelope": GRANT, "timer_s": 60}
    if tool == "set_live":
        sim.panel_channel_on_off()
        inputs.update(envelope=GRANT["CH1"], change={"offset": 0.1})
    name = f"afg_preview_{tool}"
    direct = await call(app, session, name, inputs)
    assert not direct.is_error, text(direct)
    args = direct.structured_content["arguments"]
    assert args
    await _armed(app, session, {"CH1": {"high": 0.45, "low": -0.5}})
    preview = await call(app, session, name, inputs)
    assert not preview.is_error, text(preview)
    blocked = preview.structured_content
    assert blocked["arguments"] is None
    reason = " ".join(blocked["blocked"])
    assert "grant" in reason and "Claude Code's prompt" in reason
    refused = await _run(app, session, args, f"afg_{tool}")
    assert refused.is_error and "grant" in text(refused), text(refused)
    assert not app.journal.operations(unit="afg")


async def test_a_live_preview_without_a_grant_names_the_prompt(bench):
    app, session, sim = bench
    sim.panel_channel_on_off()
    preview = await call(
        app, session, "afg_preview_set_live", {"change": {"offset": 0.1}}
    )
    assert not preview.is_error, text(preview)
    proposal = preview.structured_content
    assert "Claude Code's prompt" in " ".join(proposal["notes"])
    args = proposal["arguments"]
    refused = await _run(app, session, args, "afg_set_live")
    assert refused.is_error and "never allowed under" in text(refused)
    refused = await _run(app, session, args | {"timer_s": 60}, "afg_set_live")
    assert refused.is_error and "no arming grant" in text(refused)
    approved = await call(app, session, "afg_set_live", args)
    assert not approved.is_error, text(approved)


@pytest.mark.parametrize(
    "route,timer_s", [("prompt", 600), ("arming", 600), ("prompt", "none")]
)
async def test_set_live_reports_the_timer_it_leaves(bench, route, timer_s):
    """A change that replaces a 60 s timer reports the timer that stands once it
    has settled: the new, later deadline, or none at all, never the one it
    replaced."""
    app, session, sim = bench
    if route == "arming":
        await _armed(app, session, {"CH1": {"high": 0.9, "low": -0.5}}, minutes=20)
    on = await _preview(app, session, timer_s=60)
    turned_on = await call(app, session, "afg_output_on", on)
    assert not turned_on.is_error and sim.output_on, text(turned_on)
    first = app.drivers["afg"].timer.view("CH1")
    assert first is not None and first["seconds_left"] == pytest.approx(60, abs=1)
    preview = await call(
        app,
        session,
        "afg_preview_set_live",
        {"change": {"offset": 0.1}, "timer_s": timer_s},
    )
    assert not preview.is_error, text(preview)
    args = preview.structured_content["arguments"]
    assert args and args["timer_s"] == timer_s, preview.structured_content
    if route == "arming":
        changed = await _run(app, session, args, "afg_set_live")
        assert not changed.is_error, text(changed)
        result = changed.structured_content["result"]
    else:
        changed = await call(app, session, "afg_set_live", args)
        assert not changed.is_error, text(changed)
        result = changed.structured_content
    stands = app.drivers["afg"].timer.view("CH1")
    if timer_s == "none":
        assert result["deadline"] is None
        assert result["after"]["timer"] is None and stands is None, result
    else:
        timer = result["after"]["timer"]
        assert timer is not None and timer["deadline"] == result["deadline"], result
        assert timer["operation"] == result["op_id"] == stands["operation"]
        assert timer["seconds_left"] == pytest.approx(600, abs=1)


async def _stop_the_timer_loop(app) -> None:
    """End the service timer's loop as an unexpected exit would."""
    [task] = app._timer_tasks
    task.cancel()
    await wait_for(task.done)
    assert app.drivers["afg"].timer.is_stopped()


def _writes(sim, monkeypatch) -> list[bytes]:
    """Record every message the simulated generator receives that isn't a query."""
    sent: list[bytes] = []
    handle = sim.handle

    def receive(message):
        if b"?" not in message:
            sent.append(message)
        handle(message)

    monkeypatch.setattr(sim, "handle", receive)
    return sent


def _names_the_way_out(said: str) -> bool:
    """The way out, in order: turn off with either route, then bench_restart,
    which is refused while an output is on."""
    if not all(w in said for w in ("bench_restart", "afg_output_off", "bench_safe")):
        return False
    restart = said.index("bench_restart")
    return said.index("afg_output_off") < restart and said.index("bench_safe") < restart


@pytest.mark.parametrize("timer_s", [60, "none"])
async def test_a_stopped_timer_loop_refuses_a_turn_on(bench, monkeypatch, timer_s):
    """With nothing left to send the timed OFF, no turn-on goes out, whatever its
    timer, and the preview names the way out instead of proposing one."""
    app, session, sim = bench
    arguments = await _preview(app, session, timer_s=timer_s)
    await _stop_the_timer_loop(app)
    sent = _writes(sim, monkeypatch)
    refused = await call(app, session, "afg_output_on", arguments)
    assert refused.is_error and _names_the_way_out(text(refused)), text(refused)
    assert not sim.output_on and sent == []
    assert not app.journal.operations(unit="afg")
    preview = await call(app, session, "afg_preview_output_on", {"timer_s": timer_s})
    assert not preview.is_error, text(preview)
    proposal = preview.structured_content
    assert proposal["arguments"] is None
    assert _names_the_way_out(" ".join(proposal["blocked"])), proposal


@pytest.mark.parametrize("off", ["afg_output_off", "bench_safe"])
async def test_a_stopped_timer_loop_refuses_an_armed_set_live_but_not_a_turn_off(
    bench, monkeypatch, off
):
    app, session, sim = bench
    await _armed(app, session, {"CH1": {"high": 0.9, "low": -0.5}}, minutes=20)
    on = await _preview(app, session, timer_s=60)
    turned_on = await call(app, session, "afg_output_on", on)
    assert not turned_on.is_error and sim.output_on, text(turned_on)
    preview = await call(
        app, session, "afg_preview_set_live", {"change": {"offset": 0.1}}
    )
    args = preview.structured_content["arguments"]
    assert args, preview.structured_content
    await _stop_the_timer_loop(app)
    operations = len(app.journal.operations(unit="afg"))
    sent = _writes(sim, monkeypatch)
    refused = await _run(app, session, args, "afg_set_live")
    assert refused.is_error and _names_the_way_out(text(refused)), text(refused)
    assert sent == [] and len(app.journal.operations(unit="afg")) == operations
    again = await call(
        app, session, "afg_preview_set_live", {"change": {"offset": 0.1}}
    )
    assert not again.is_error, text(again)
    assert again.structured_content["arguments"] is None
    assert _names_the_way_out(" ".join(again.structured_content["blocked"]))
    # Every turn-off still works.
    stopped = await call(app, session, off, {})
    assert not stopped.is_error, text(stopped)
    assert not sim.output_on


@pytest.mark.parametrize("tool", ["output_on", "set_live"])
async def test_a_timer_loop_that_stops_after_the_commit_stops_the_call(
    bench, monkeypatch, tool
):
    """The stop line before ON, and before each live write, checks the loop
    again: one that stops between the plan and the send stops the call."""
    app, session, sim = bench
    if tool == "set_live":
        on = await _preview(app, session, timer_s=60)
        turned_on = await call(app, session, "afg_output_on", on)
        assert not turned_on.is_error and sim.output_on, text(turned_on)
        preview = await call(
            app, session, "afg_preview_set_live", {"change": {"offset": 0.1}}
        )
        args = preview.structured_content["arguments"]
    else:
        args = await _preview(app, session, timer_s=60)
    assert args
    book = app.drivers["afg"].timer
    begin = book.begin

    def begin_then_stop(op_id, plan):
        begin(op_id, plan)
        book.stopped()

    monkeypatch.setattr(book, "begin", begin_then_stop)
    sent = _writes(sim, monkeypatch)
    refused = await call(app, session, f"afg_{tool}", args)
    said = text(refused)
    assert refused.is_error and "service timer" in said, said
    assert _names_the_way_out(said), said
    op = app.journal.operations(unit="afg")[-1]
    assert op["status"] == "failed", op
    assert sim.output_on == (tool == "set_live")
    assert not any(b"OUTP" in m.upper() and b"ON" in m.upper() for m in sent)
    if tool == "set_live":
        assert not any(b"OFFS" in m.upper() for m in sent), sent


@pytest.mark.parametrize("tool", ["output_on", "set_live"])
async def test_a_preview_refuses_an_empty_grant_as_bench_arm_does(bench, tool):
    app, session, sim = bench
    inputs: dict = {"grant": {}}
    if tool == "set_live":
        sim.panel_channel_on_off()
        inputs["change"] = {"offset": 0.1}
    preview = await call(app, session, f"afg_preview_{tool}", inputs)
    said = text(preview)
    assert preview.is_error and "at least one channel" in said, said
    armed = await call(app, session, "bench_arm", arm_args({"afg": {}}, []))
    assert armed.is_error and "at least one channel" in text(armed), text(armed)
