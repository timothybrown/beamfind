"""The bench tools (Task 19): bench_status, bench_log, bench_reserve, bench_release,
bench_safe, bench_arm and bench_armed_call.

They run as Task 18's tests run the server: through the SDK's in-memory ``Client``,
in both protocol eras where a test is about the protocol path, over an App in
simulate mode on one fake clock (``test_server``'s fixtures). Concurrent calls go
through ``connected`` and ``call_as``, so each carries its own session.

Each test cites where its behaviour comes from: the brief (plan Task 19), a Review
Focus item, a ruling, or the design.
"""

import json
import re
import threading
import time

import anyio
import pytest
import test_server as srv
from conftest import (
    LIMITS_2220,
    WIRING_2220,
    make_unit_config,
    power_on_notices,
    set_up,
    timed,
)
from mcp import Client
from test_server import (
    INTERNAL,
    app_with,
    call_as,
    connected,
    example,
    new_session,
    open_connection,
    running,
    settle,
    sim_on,
    text,
    two_supplies,
    wait_for,
)

from beamfind.app import App
from beamfind.bench_tools import (
    BenchSafeResult,
    BenchStatus,
    UnitStatus,
    _unit_status,
)
from beamfind.cli import render_status
from beamfind.config import ChannelLimit
from beamfind.effects import Effect
from beamfind.instruments.base import SUMMARY_MAX, SafeReport
from beamfind.instruments.keithley2230 import Keithley2230
from beamfind.journal import Journal, JournalError, public_id
from beamfind.server import build_server
from beamfind.sim.keithley2230 import SAVE_DELAY_S, Sim2230
from beamfind.words import UNTIL_SESSION_ENDS
from beamfind.workers import NEXT_STEPS, TAKEN_BACK, Authority, Health, Refused
from tests.output_audit import check_off, check_stop

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("output_audit")]

# These bench tool checks are the same in both protocol eras.
ONE_ERA = ["2026-07-28"]

# test_server's fixtures: the example bench, simulated on a fake clock and started,
# with the session's connection open.
app = srv.app
session = srv.session
clock = srv.clock
example_config = srv.example_config

ALL_OFF = {"CH1": "off", "CH2": "off", "CH3": "off"} | {"V1+V2": "off", "I1+I2": "off"}
ALL_UNKNOWN = dict.fromkeys(ALL_OFF, "unknown")
# In bench_status, once the panel could be used after the reading.
LAST_OFF = dict.fromkeys(ALL_OFF, "last_read_off")
CH1_GRANT = {"supply": {"CH1": {"volts": 5.0, "amps": 0.5}}}
TIMER_S = 600


# Helpers


def on_args(volts: float = 5.0, amps: float = 0.2) -> dict:
    """supply_output_on's arguments for CH1 alone."""
    return timed(
        {
            "channels": ["CH1"],
            "expect": {"CH1": {"volts": volts, "amps": amps}},
            "timer_s": TIMER_S,
        }
    )


def armed(tool: str, arguments: dict) -> dict:
    return {"tool": tool, "arguments": arguments}


async def configure_ch1(c, volts: float = 5.0, amps: float = 0.2) -> None:
    result = await c.call_tool(
        "supply_configure", {"channels": {"CH1": {"volts": volts, "amps": amps}}}
    )
    assert not result.is_error, text(result)


async def turn_on_ch1(c, volts: float = 5.0, amps: float = 0.2):
    """CH1 on through the prompt route, as the user approved it."""
    await configure_ch1(c, volts, amps)
    on = await c.call_tool("supply_output_on", on_args(volts, amps))
    assert not on.is_error, text(on)
    return on


async def arm(c, envelope: dict | None = None, minutes: float | str = 10) -> dict:
    result = await c.call_tool(
        "bench_arm",
        {
            "envelope": CH1_GRANT if envelope is None else envelope,
            "minutes": minutes,
            "label": "a grant for the tests",
        },
    )
    assert not result.is_error, text(result)
    return result.structured_content


def panel_on(sim: Sim2230, *channels: str) -> None:
    """Enable ``channels`` and press Output, from the front panel."""
    for channel in channels:
        sim.panel_enable(channel, True)
    if not sim.master:
        sim.panel_press_output()


async def quarantine(built: App, c, unit: str = "supply") -> None:
    """An unanswered OUTPUT? without independent-mode proof (R67) quarantines."""
    sim = built.sims[unit]
    sim.garble_next("INSTRUMENT:COMBINE?")
    sim.ignore_next("OUTPUT?")
    result = await c.call_tool(f"{unit}_status")
    assert result.is_error
    assert built.workers[unit].state.health is Health.QUARANTINED


def master_changes(sim: Sim2230) -> list[bool]:
    return [t.new for t in sim.transitions if t.channel is None and t.field == "master"]


def safe_report(result, unit: str = "supply") -> dict:
    assert not result.is_error, text(result)
    return result.structured_content["units"][unit]


def unit_status(result, unit: str = "supply") -> dict:
    assert not result.is_error, text(result)
    [found] = [u for u in result.structured_content["units"] if u["name"] == unit]
    return found


# bench_safe (brief: bench_safe; Design 9.3 "Turning off")


@pytest.mark.parametrize("mode", ONE_ERA)
async def test_bench_safe_turns_supply_off_and_revokes_grants(mode, app, session):
    sim = app.sims["supply"]
    async with Client(server=build_server(app), mode=mode) as c:
        await turn_on_ch1(c)
        await arm(c)
        assert sim.live() == {"CH1"}
        assert app.arming.active(session.token) is not None
        safe = await c.call_tool("bench_safe")
        status = await c.call_tool("bench_status")
    report = safe_report(safe)
    assert report["outputs"] == ALL_OFF
    assert safe.structured_content["all_off"] is True
    assert sim.master is False and sim.live() == set()
    assert app.arming.snapshot() == []
    assert status.structured_content["grants"] == []
    assert unit_status(status)["outputs"] == ALL_OFF
    # Journaled, with the session's public ID.
    [record] = [r for r in app.journal.recent_audit(500) if r["type"] == "safe"]
    assert record["unit"] == "supply"
    assert record["session_id"] == session.public_id
    assert record["detail"]["outputs"] == ALL_OFF


@pytest.mark.parametrize("mode", ONE_ERA)
async def test_safe_invalidates_a_queued_output_on(mode, app, session):
    """Review Focus 6: an approved output_on queued behind a blocking sequence is
    refused at its point of no return once bench_safe has run, and once the queue
    settles every output is off."""
    sim = app.sims["supply"]
    worker = app.workers["supply"]
    async with Client(server=build_server(app), mode=mode) as c:
        await turn_on_ch1(c)
    mark = len(sim.received)
    held = sim.hold_next("MEASURE")  # the status call's reading holds the worker
    results: dict = {}
    try:
        async with (
            connected(app, mode, session) as c,
            anyio.create_task_group() as tg,
        ):
            tg.start_soon(call_as, session, c, "supply_status", None, results, "status")
            await wait_for(
                lambda: any(m.startswith("MEASURE") for m in sim.received[mark:])
            )
            tg.start_soon(
                call_as, session, c, "supply_output_on", on_args(), results, "on"
            )
            await wait_for(lambda: worker.state.queued == 1)
            tg.start_soon(call_as, session, c, "bench_safe", None, results, "safe")
            await wait_for(lambda: worker.state.queued == 2)
            held.set()
    finally:
        held.set()
    assert not results["status"].is_error
    assert safe_report(results["safe"])["outputs"] == ALL_OFF
    check_stop(sim, results["safe"], "bench_safe")
    on = results["on"]
    assert on.is_error
    assert "a stop ran after this call" in text(on)
    assert master_changes(sim)[-1] is False
    assert sim.master is False and sim.live() == set()
    assert sim.received.count("OUTPUT ON") == 1  # only the first, prompted one


AFTER_INTENT = "refused after the intent was written; nothing was sent"


def slow_intent(built: App, monkeypatch) -> tuple[threading.Event, threading.Event]:
    """Hold the journal's intent open, as a slow sync would: (writing, release)."""
    writing, release = threading.Event(), threading.Event()
    write_intent = built.journal.intent

    def held(*args, **kwargs):
        writing.set()
        release.wait(srv.WAIT_S)
        return write_intent(*args, **kwargs)

    monkeypatch.setattr(built.journal, "intent", held)
    return writing, release


async def test_bench_safe_during_output_ons_intent_refuses_it(
    app, session, monkeypatch
):
    """Final review F4 (Sol's C5; the merge's probe c5): bench_safe begins while an
    approved output_on's intent is synced. The commit checks again once the intent
    is written, so OUTPUT ON is never sent; the intent's outcome is failed, and
    bench_safe runs after it."""
    sim = app.sims["supply"]
    worker = app.workers["supply"]
    async with Client(server=build_server(app), mode="legacy") as c:
        await configure_ch1(c)
    writing, release = slow_intent(app, monkeypatch)
    mark = len(sim.received)
    results: dict = {}
    try:
        async with (
            connected(app, "legacy", session) as c,
            anyio.create_task_group() as tg,
        ):
            tg.start_soon(
                call_as, session, c, "supply_output_on", on_args(), results, "on"
            )
            await wait_for(writing.is_set)
            epoch = worker.state.safe_epoch
            tg.start_soon(call_as, session, c, "bench_safe", None, results, "safe")
            await wait_for(lambda: worker.state.safe_epoch > epoch)
            release.set()
    finally:
        release.set()
    on = results["on"]
    assert on.is_error
    assert "a stop ran after this call was made" in text(on)
    assert "OUTPUT ON" not in sim.received[mark:]
    assert safe_report(results["safe"])["outputs"] == ALL_OFF
    check_stop(sim, results["safe"], "bench_safe")
    assert sim.live() == set()
    assert not any(t.new for t in sim.transitions if t.field == "live")
    [op] = app.journal.operations()
    assert op["status"] == "failed"
    assert op["outcome_detail"]["reason"].startswith(AFTER_INTENT)


async def test_bench_safe_reaches_a_quarantined_unit(app, session):
    """Ruling R1: a quarantined unit refuses every call but bench_safe's, which
    clears it and turns its outputs off; verified off, it is OK again (brief step
    4)."""
    sim = app.sims["supply"]
    panel_on(sim, "CH1")
    async with Client(server=build_server(app), mode="legacy") as c:
        await quarantine(app, c)
        refused = await c.call_tool("supply_status")
        safe = await c.call_tool("bench_safe")
        after = await c.call_tool("supply_status")
    assert refused.is_error and "quarantined" in text(refused)
    assert safe_report(safe)["outputs"] == ALL_OFF
    check_stop(sim, safe, "bench_safe")
    assert sim.master is False and sim.live() == set()
    assert sim.clears >= 1  # emergency_off cleared it first
    assert app.workers["supply"].state.health is Health.OK
    assert not after.is_error


async def test_bench_safe_reports_every_unit_when_one_is_absent(
    tmp_path, clock, session
):
    """Brief step 3: each unit is reported, even if another failed; an absent one
    with every output unknown and details naming the device path, the hub, the
    kernel lines and the next step (Design 13)."""
    built = two_supplies(tmp_path, clock)
    psa, psb = built.sims["psa"], built.sims["psb"]
    async with running(built, session):
        await settle(built)
        panel_on(psb, "CH1")
        built.workers["psa"].state.maybe_on = frozenset({"CH1"})  # no ordinary absence
        psa.gone = True
        try:
            async with Client(server=build_server(built), mode="legacy") as c:
                safe = await c.call_tool("bench_safe")
        finally:
            psa.gone = False
    assert not safe.is_error, text(safe)
    out = safe.structured_content
    assert out["all_off"] is False
    assert out["units"]["psb"]["outputs"] == ALL_OFF
    assert psb.master is False
    assert psb.live() == set()
    absent = out["units"]["psa"]
    assert absent["outputs"] == ALL_UNKNOWN
    details = absent["details"]
    for key in ("device node", "USB path", "hub", "kernel log", "next step"):
        assert key in details, key
    assert details["next step"] == NEXT_STEPS[Health.ABSENT]
    assert "Unknown. Beamfind could not confirm that psa CH1 is off." in details["CH1"]
    assert built.workers["psa"].state.health is Health.ABSENT
    summary = json.loads(text(safe))  # the text carries every unit's outputs too
    assert summary["all_off"] is False


@pytest.mark.parametrize(
    ("fault", "start", "health", "outputs"),
    [
        ("gone", "off", Health.ABSENT, ALL_UNKNOWN),
        ("no reply", "off", Health.QUARANTINED, ALL_UNKNOWN),
        ("no reply", "held", Health.OK, ALL_OFF),
        ("no recovery", "off", Health.QUARANTINED, ALL_UNKNOWN),
        ("gone", "stays on", Health.ABSENT, ALL_UNKNOWN | {"CH1": "on"}),
    ],
)
@pytest.mark.parametrize("stop", ["bench_safe", "supply_output_off"])
async def test_a_stop_reports_what_is_known_after_its_last_query_fails(
    app, session, monkeypatch, fault, start, health, outputs, stop
):
    """The outputs read off, then the worker's read of the error queue fails: they
    are unknown, unless recovery (in remote, under a hold) read them off again. One
    that read on is still reported on. The details say which readings are old."""
    sim, driver = app.sims["supply"], app.drivers["supply"]
    collect = driver.collect_errors

    def failing(ctx):
        if fault == "gone":
            sim.gone = True
        else:
            sim.ignore_next("SYSTEM:ERROR?")
        return collect(ctx)

    def broken(ctx, error):
        raise RuntimeError("recovery failed")

    async with Client(server=build_server(app), mode="legacy") as c:
        if start == "held":
            await configure_ch1(c)
        await settle(app)
        sim.leave_voltage("CH2", 3.7)
        if start == "stays on":
            panel_on(sim, "CH1")
            sim.ignore_next("OUTPUT OFF")
        monkeypatch.setattr(driver, "collect_errors", failing)
        if fault == "no recovery":
            monkeypatch.setattr(driver, "recover", broken)
        result = await c.call_tool(stop)
        status = unit_status(await c.call_tool("bench_status"))
    safe = result.structured_content
    report = safe_report(result) if stop == "bench_safe" else safe
    assert status["health"] == health
    known = health is Health.OK
    assert report["outputs"] == outputs
    if fault != "no recovery":  # bench_status then still shows the old snapshot
        assert status["outputs"] == (LAST_OFF if known else ALL_UNKNOWN)
    if stop == "bench_safe":
        assert safe["all_off"] is known
    else:
        assert any("Try bench_safe" in note for note in report["notes"]) is not known
    lost = "read off, then stopped answering before the check finished"
    assert any(lost in note for note in report["notes"]) is not known
    # What is left on an output that's off isn't said of one now unknown.
    assert any("CH2 is off, but 3.7 V" in note for note in report["notes"]) is known
    old = [n for n in outputs if "stopped answering" in report["details"][n]]
    assert old == ([] if known else list(outputs))


async def test_bench_safe_on_a_replugged_quarantined_unit_turns_off_first(app, session):
    """Brief step 2 and ruling R26: the reopen skips on_connect, so no cap is
    written before OUTPUT OFF, and no OUTPUT:PON form is ever sent."""
    sim = app.sims["supply"]
    panel_on(sim, "CH1")
    async with Client(server=build_server(app), mode="legacy") as c:
        await quarantine(app, c)
        sim.gone = True  # unplugged and plugged back in
        sim.gone = False
        mark = len(sim.received)
        safe = await c.call_tool("bench_safe")
    assert safe_report(safe)["outputs"] == ALL_OFF
    check_stop(sim, safe, "bench_safe")
    sent = sim.received[mark:]
    off_at = sent.index("OUTPUT OFF")
    assert not any(m.startswith("VOLTAGE:LIMIT") for m in sent[:off_at])
    assert sim.pon_received == []
    assert sim.live() == set()


@pytest.mark.parametrize("health", [Health.OK, Health.QUARANTINED])
async def test_bench_safe_reopens_a_stale_connection(app, session, health):
    """Controller ruling (carried from Task 12): after a USB replug, the open
    descriptor is dead; bench_safe reopens once within its item, so the first
    bench_safe turns the outputs off. A quarantined unit keeps its transport open
    after a bench_safe that couldn't verify off; turning off still comes first."""
    sim = app.sims["supply"]
    worker = app.workers["supply"]
    panel_on(sim, "CH1")
    async with Client(server=build_server(app), mode="legacy") as c:
        if health is Health.QUARANTINED:
            await quarantine(app, c)
            sim.ignore_next("OUTPUT OFF")  # this bench_safe can't turn it off
            first = await c.call_tool("bench_safe")
            assert sim.live() == {"CH1"}
            assert first.structured_content["all_off"] is False
            assert safe_report(first)["outputs"]["CH1"] == "on"  # never "off"
            assert worker.state.health is Health.QUARANTINED
        assert worker.state.connected
        generation = worker.state.generation
        sim.gone = True
        sim.gone = False
        mark = len(sim.received)
        safe = await c.call_tool("bench_safe")
    report = safe_report(safe)
    assert report["outputs"] == ALL_OFF
    check_stop(sim, safe, "bench_safe")
    assert any("is trying to reopen it once" in note for note in report["notes"])
    assert worker.state.generation == generation + 1
    assert worker.state.health is Health.OK
    sent = sim.received[mark:]
    assert sent.index("*IDN?") < sent.index("OUTPUT OFF")  # identity first
    assert not any(m.startswith("VOLTAGE:LIMIT") for m in sent)
    assert sim.live() == set()


@pytest.mark.parametrize("tool", ["bench_safe", "supply_output_off"])
@pytest.mark.parametrize("layout", ["2230", "2220"])
@pytest.mark.parametrize("padding", ["\xa0", "\x85"])
async def test_turn_off_accepts_supply_identity_padding_after_replug(
    example_config, unit_config, clock, session, monkeypatch, tool, layout, padding
):
    built = recall_bench(example_config, unit_config, clock, layout)
    sim = built.sims["supply"]
    async with running(built, session):
        await settle(built)
        panel_on(sim, "CH1")
        sim.gone = True
        sim.gone = False
        assert sim.live() == {"CH1"}
        identify = sim._idn

        def padded(call):
            reply = identify(call)
            assert ", 1234567," in reply
            return reply.replace(", 1234567,", f",{padding}1234567,")

        monkeypatch.setattr(sim, "_idn", padded)
        start = len(sim.received)
        async with connected(built, "legacy", session) as client:
            result = await client.call_tool(tool, {})
            sent = sim.received[start:]
            assert not sim.live(), (sent, text(result))
            assert sent[0] == "*IDN?" and "OUTPUT OFF" in sent
            assert not result.is_error, text(result)
            if tool == "bench_safe":
                assert result.structured_content["all_off"] is True


async def test_bench_safe_is_not_blocked_by_a_lease_or_a_failed_on_connect(
    app, session, monkeypatch
):
    """Ruling R36: another session's reservation and a set-up that keeps failing
    refuse writes, but never bench_safe."""
    sim = app.sims["supply"]
    other = new_session("session B")
    await open_connection(app, other)
    await app.lease_call(
        app.leases.reserve, ["supply"], other.token, other.label, 60.0, "a sweep"
    )

    def failing_on_connect(self, ctx):
        raise RuntimeError("set-up keeps failing")

    monkeypatch.setattr(Keithley2230, "on_connect", failing_on_connect)
    panel_on(sim, "CH1")
    sim.gone = True  # a new connection, whose on_connect fails
    sim.gone = False
    async with Client(server=build_server(app), mode="legacy") as c:
        safe = await c.call_tool("bench_safe")
        configure = await c.call_tool(
            "supply_configure", {"channels": {"CH1": {"volts": 1.0}}}
        )
    assert safe_report(safe)["outputs"] == ALL_OFF
    check_stop(sim, safe, "bench_safe")
    assert sim.live() == set()
    assert configure.is_error and "session B" in text(configure)


async def test_bench_safe_one_unit_failing_doesnt_hide_another(
    tmp_path, clock, session, caplog
):
    """Brief step 3, and the carried ExceptionGroup point: a unit whose turning off
    fails unexpectedly is reported unknown, without its error's text, and the other
    unit's report still comes back."""
    built = two_supplies(tmp_path, clock)
    async with running(built, session):
        await settle(built)
        panel_on(built.sims["psb"], "CH1")

        def broken(ctx):
            raise RuntimeError("secret-driver-bug")

        built.drivers["psa"].make_safe = broken
        async with Client(server=build_server(built), mode="legacy") as c:
            safe = await c.call_tool("bench_safe")
    assert not safe.is_error, text(safe)
    out = safe.structured_content
    assert out["units"]["psb"]["outputs"] == ALL_OFF
    check_off(built.sims["psb"], out["units"]["psb"]["outputs"])
    failed = out["units"]["psa"]
    assert failed["outputs"] == ALL_UNKNOWN
    assert failed["details"]["error"] == INTERNAL
    assert "secret" not in json.dumps(out)
    assert "secret-driver-bug" in caplog.text
    assert out["all_off"] is False


async def test_bench_safe_reports_a_journal_failure_and_still_turns_off(
    app, session, monkeypatch
):
    """Brief: journal failures are reported in the result and don't stop it."""
    sim = app.sims["supply"]
    panel_on(sim, "CH1")
    real_event = app.journal.event

    def failing(kind, *args, **kwargs):
        if kind == "safe":
            raise JournalError("audit.jsonl: disk full")
        return real_event(kind, *args, **kwargs)

    monkeypatch.setattr(app.journal, "event", failing)
    async with Client(server=build_server(app), mode="legacy") as c:
        safe = await c.call_tool("bench_safe")
    assert safe_report(safe)["outputs"] == ALL_OFF
    check_stop(sim, safe, "bench_safe")
    assert any("disk full" in note for note in safe.structured_content["notes"])
    assert sim.live() == set()


@pytest.mark.parametrize("mode", ONE_ERA)
async def test_safe_refuses_a_call_received_before_it_that_was_still_on_its_way(
    mode, app, session, monkeypatch
):
    """Review round 1 (R46): bench_safe's epoch is the one the call had when the
    server received it, not when it reached the worker. A prompted output_on approved
    before bench_safe, still in its lease check (a thread hop) when bench_safe runs,
    is refused at its commit, and nothing is turned on."""
    sim = app.sims["supply"]
    async with Client(server=build_server(app), mode=mode) as c:
        await configure_ch1(c)
    entered, release = threading.Event(), threading.Event()
    real_check = app.leases.check_write

    def held_check(*args):
        if not entered.is_set():
            entered.set()
            assert release.wait(srv.WAIT_S)
        return real_check(*args)

    monkeypatch.setattr(app.leases, "check_write", held_check)
    results: dict = {}
    try:
        async with (
            connected(app, mode, session) as c,
            anyio.create_task_group() as tg,
        ):
            tg.start_soon(
                call_as, session, c, "supply_output_on", on_args(), results, "on"
            )
            await wait_for(entered.is_set)
            await call_as(session, c, "bench_safe", None, results, "safe")
            release.set()
    finally:
        release.set()
    assert safe_report(results["safe"])["outputs"] == ALL_OFF
    check_stop(sim, results["safe"], "bench_safe")
    on = results["on"]
    assert on.is_error
    assert "a stop ran after this call was made" in text(on)
    assert "OUTPUT ON" not in sim.received
    assert sim.master is False and sim.live() == set()
    assert app.journal.operations() == []


async def test_bench_safe_with_no_outputs_on_the_bench_isnt_all_off(
    app, session, monkeypatch
):
    """Review round 1 nit: with no output-bearing unit nothing was turned off or
    checked, so all_off is False rather than vacuously True, and a note says why."""
    monkeypatch.setattr(app.drivers["supply"], "output_bearing", False)
    async with Client(server=build_server(app), mode="legacy") as c:
        safe = await c.call_tool("bench_safe")
    assert not safe.is_error, text(safe)
    out = safe.structured_content
    assert out["units"] == {}
    assert out["all_off"] is False
    assert any("no instrument with switchable outputs" in note for note in out["notes"])


def test_bench_safe_summary_keeps_every_output_when_long():
    """The text beside the structured result never cuts off a unit's outputs."""
    long = "x" * 3000
    result = BenchSafeResult(
        all_off=False,
        units={
            "psa": SafeReport(unit="psa", outputs=ALL_UNKNOWN, details={"error": long}),
            "psb": SafeReport(unit="psb", outputs=ALL_OFF),
        },
    )
    summary = result.summary()
    assert len(summary) <= SUMMARY_MAX
    shown = json.loads(summary)
    assert shown["all_off"] is False
    assert shown["outputs"] == {"psa": ALL_UNKNOWN, "psb": ALL_OFF}


# bench_arm (brief: bench_arm; Design 9.2)


@pytest.mark.parametrize(
    ("envelope", "minutes", "why"),
    [
        (
            {"psb": {"CH1": {"volts": 1.0, "amps": 0.1}}},
            10,
            "'psb' isn't in the bench file",
        ),
        ({"supply": {"CH4": {"volts": 1.0, "amps": 0.1}}}, 10, "no channel 'CH4'"),
        (
            {"supply": {"CH1": {"volts": 12.5, "amps": 0.5}}},
            10,
            "12.5 V is above the bench file's limit of 12 V",
        ),
        (
            {"supply": {"CH2": {"volts": 1.0, "amps": 0.2}}},
            10,
            "0.2 A is above the bench file's limit of 0.1 A",
        ),
        ({"supply": {}}, 10, "at least one channel of supply"),
        ({}, 10, "at least one instrument"),
        (CH1_GRANT, 0.5, "1 to 60 minutes"),
        (CH1_GRANT, 61, "1 to 60 minutes"),
    ],
)
async def test_arm_rejects_unknown_unit_channel_or_value_above_bench_limit(
    app, session, envelope, minutes, why
):
    """Brief: anything unknown, or above the bench file, refuses; and ruling R41: a
    refused replacement still ends the session's earlier grant."""
    async with Client(server=build_server(app), mode="legacy") as c:
        await arm(c)
        result = await c.call_tool(
            "bench_arm", {"envelope": envelope, "minutes": minutes, "label": "wider"}
        )
    assert result.is_error
    assert why in text(result)
    assert "nothing was granted" in text(result).lower()
    assert app.arming.active(session.token) is None
    assert app.arming.snapshot() == []


@pytest.mark.parametrize(
    "arguments",
    [
        {"envelope": CH1_GRANT, "minutes": 10},
        {
            "envelope": {"supply": {"CH1": {"volts": 1.0, "amps": -0.1}}},
            "minutes": 10,
            "label": "narrower",
        },
        {"envelope": CH1_GRANT, "minutes": "5", "label": "shorter"},
    ],
    ids=["no label", "negative amps", "minutes as text"],
)
async def test_a_bench_arm_the_server_refuses_still_ends_the_earlier_grant(
    app, session, arguments
):
    """Ruling R41 and review round 1 (R46): the user approved the call in Claude
    Code's prompt before the server validated it, so a bench_arm the server's
    argument validation refuses still ends the session's earlier grant, and says
    so; another session's grant stays."""
    other = new_session("session B")
    await open_connection(app, other)
    results: dict = {}
    async with (
        connected(app, "legacy", session) as ca,
        connected(app, "legacy", other) as cb,
    ):
        theirs = {"envelope": CH1_GRANT, "minutes": 10, "label": "B's grant"}
        await call_as(other, cb, "bench_arm", theirs, results, "theirs")
        wide = {"envelope": CH1_GRANT, "minutes": 60, "label": "wide"}
        await call_as(session, ca, "bench_arm", wide, results, "wide")
        assert not results["wide"].is_error, text(results["wide"])
        await call_as(session, ca, "bench_arm", arguments, results, "again")
    again = results["again"]
    assert again.is_error
    assert text(again).startswith("bench_arm: invalid arguments: ")
    assert "Nothing was granted, and this session's earlier grant" in text(again)
    assert app.arming.active(session.token) is None
    [left] = app.arming.snapshot()
    assert left["id"] == results["theirs"].structured_content["grant_id"]


@pytest.mark.parametrize("mode", ONE_ERA)
async def test_bench_safe_ends_a_bench_arm_in_flight(mode, app, session):
    """Review round 1 (R46), the reviewer's probe: a bench_arm waiting to identify its
    unit when bench_safe runs grants nothing. The user approved it before the
    emergency stop; every grant ends there, so the armed call after it is refused
    and CH1 is never turned on."""
    sim = app.sims["supply"]
    worker = app.workers["supply"]
    async with Client(server=build_server(app), mode=mode) as c:
        await configure_ch1(c)
    mark = len(sim.received)
    held = sim.hold_next("MEASURE")  # a status call holds the worker
    results: dict = {}
    request = {"envelope": CH1_GRANT, "minutes": 10, "label": "in flight"}
    try:
        async with (
            connected(app, mode, session) as c,
            anyio.create_task_group() as tg,
        ):
            tg.start_soon(call_as, session, c, "supply_status", None, results, "st")
            await wait_for(
                lambda: any(m.startswith("MEASURE") for m in sim.received[mark:])
            )
            tg.start_soon(call_as, session, c, "bench_arm", request, results, "arm")
            await wait_for(lambda: worker.state.queued == 1)  # its ensure_identified
            tg.start_soon(call_as, session, c, "bench_safe", None, results, "safe")
            await wait_for(lambda: worker.state.queued == 2)
            held.set()
    finally:
        held.set()
    assert safe_report(results["safe"])["outputs"] == ALL_OFF
    check_stop(sim, results["safe"], "bench_safe")
    refused = results["arm"]
    assert refused.is_error
    assert (
        "bench_arm refused: bench_safe (or a newer bench_arm, or bench_release with"
        " end_approval) ran while arming;"
        " nothing was granted"
    ) in text(refused)
    assert app.arming.active(session.token) is None
    assert app.arming.snapshot() == []
    async with Client(server=build_server(app), mode=mode) as c:
        on = await c.call_tool("bench_armed_call", armed("supply_output_on", on_args()))
    assert on.is_error and "no arming grant" in text(on)
    assert "OUTPUT ON" not in sim.received
    assert sim.live() == set()


async def test_an_older_bench_arm_never_replaces_a_newer_one(tmp_path, clock, session):
    """Review round 1 (R46): two bench_arm calls from one session, for units on
    different workers. The older, wider one waits behind psa's held call and
    finishes last; it is refused, and the newer, narrowing one the user approved
    after it stands (ruling R41)."""
    built = two_supplies(tmp_path, clock)
    wide = {
        "psa": {"CH1": {"volts": 5.0, "amps": 0.5}},
        "psb": {"CH1": {"volts": 5.0, "amps": 0.5}},
    }
    narrow = {"psb": {"CH1": {"volts": 1.0, "amps": 0.1}}}
    results: dict = {}
    async with running(built, session):
        await settle(built)
        psa = built.sims["psa"]
        mark = len(psa.received)
        held = psa.hold_next("MEASURE")
        try:
            async with (
                connected(built, "legacy", session) as c,
                anyio.create_task_group() as tg,
            ):
                tg.start_soon(call_as, session, c, "psa_status", None, results, "st")
                await wait_for(
                    lambda: any(m.startswith("MEASURE") for m in psa.received[mark:])
                )
                older = {"envelope": wide, "minutes": 60, "label": "wide"}
                tg.start_soon(call_as, session, c, "bench_arm", older, results, "old")
                await wait_for(lambda: built.workers["psa"].state.queued == 1)
                newer = {"envelope": narrow, "minutes": 5, "label": "narrow"}
                await call_as(session, c, "bench_arm", newer, results, "new")
                held.set()
        finally:
            held.set()
        grant = built.arming.active(session.token)
    new = results["new"]
    assert not new.is_error, text(new)
    old = results["old"]
    assert old.is_error
    assert "bench_safe (or a newer bench_arm, or" in text(old)
    assert grant is not None
    assert grant.id == new.structured_content["grant_id"]
    assert grant.label == "narrow"
    assert set(grant.envelope) == {"psb"}


async def test_arm_refuses_a_unit_with_no_outputs(app, session, monkeypatch):
    monkeypatch.setattr(app.drivers["supply"], "output_bearing", False)
    async with Client(server=build_server(app), mode="legacy") as c:
        result = await c.call_tool(
            "bench_arm", {"envelope": CH1_GRANT, "minutes": 10, "label": "x"}
        )
    assert result.is_error
    assert "supply has no outputs to arm" in text(result)


@pytest.mark.parametrize("takes_s", [0, 16])
async def test_arm_identifies_units_before_granting(
    tmp_path, clock, session, monkeypatch, takes_s
):
    """Brief: bench_arm identifies each unit first, so a grant is never issued
    against a device that hasn't been identified; one made before any open still
    covers the first armed call (Global Constraints: arming grants). If that takes
    too long, the user's Yes is too old to use."""
    sim = sim_on(clock)
    sim.gone = True  # unplugged at start-up: the unit is never opened
    built = App(
        example(tmp_path),
        simulate=True,
        sims={"supply": sim},
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
    )
    async with running(built, session):
        await settle(built)
        worker = built.workers["supply"]
        assert worker.state.generation == 0 and not worker.state.connected
        sim.gone = False
        driver = built.drivers["supply"]
        identify = driver.identify
        monkeypatch.setattr(
            driver, "identify", lambda ctx: clock.sleep(takes_s) or identify(ctx)
        )
        async with Client(server=build_server(built), mode="legacy") as c:
            if takes_s:
                asked = {"envelope": CH1_GRANT, "minutes": 10, "label": "x"}
                late = await c.call_tool("bench_arm", asked)
                assert late.is_error
                assert "waited over 15 s while identifying supply" in text(late)
                assert built.arming.active(session.token) is None
                return
            grant = await arm(c)
            assert worker.state.generation == 1
            await configure_ch1(c)
            result = await c.call_tool(
                "bench_armed_call", armed("supply_output_on", on_args())
            )
            safe = await c.call_tool("bench_safe")
            check_stop(sim, safe, "bench_safe")
    assert grant["generations"] == {"supply": 1}
    assert not result.is_error, text(result)
    assert result.structured_content["result"]["approved_via"] == "arming"


async def test_arm_returns_the_grant_without_a_token(app, session, clock):
    """Carried ruling: bench_arm returns public IDs only, never a Grant or a token."""
    async with Client(server=build_server(app), mode="legacy") as c:
        result = await c.call_tool(
            "bench_arm", {"envelope": CH1_GRANT, "minutes": 10, "label": "a sweep"}
        )
        status = await c.call_tool("bench_status")
    assert not result.is_error, text(result)
    grant = result.structured_content
    assert session.token not in json.dumps(result.model_dump(mode="json"))
    assert grant["envelope"] == CH1_GRANT
    assert grant["label"] == "a sweep"
    assert grant["seconds_left"] == pytest.approx(600.0)
    assert grant["generations"] == {"supply": app.workers["supply"].state.generation}
    [shown] = status.structured_content["grants"]
    assert shown["id"] == grant["grant_id"]
    assert shown["session_id"] == session.public_id
    assert shown["envelope"] == CH1_GRANT


# bench_armed_call (brief: bench_armed_call; Review Focus 7)


async def test_armed_call_without_grant_refused(app, session):
    sim = app.sims["supply"]
    async with Client(server=build_server(app), mode="legacy") as c:
        await configure_ch1(c)
        mark = len(sim.received)
        result = await c.call_tool(
            "bench_armed_call", armed("supply_output_on", on_args())
        )
    assert result.is_error
    assert "no arming grant" in text(result)
    assert sim.received[mark:] == []  # refused before anything was queued


@pytest.mark.parametrize("mode", ONE_ERA)
async def test_armed_call_within_grant_runs(mode, app, session):
    sim = app.sims["supply"]
    async with Client(server=build_server(app), mode=mode) as c:
        await configure_ch1(c, 5.0, 0.2)
        grant = await arm(c)
        result = await c.call_tool(
            "bench_armed_call", armed("supply_output_on", on_args(5.0, 0.2))
        )
        live = sim.live()
        safe = await c.call_tool("bench_safe")
        check_stop(sim, safe, "bench_safe")
    assert not result.is_error, text(result)
    out = result.structured_content
    assert out["tool"] == "supply_output_on"
    assert out["grant_id"] == grant["grant_id"]
    assert out["result"]["approved_via"] == "arming"
    assert out["result"]["live"]["CH1"] == "on"
    assert live == {"CH1"}
    [op] = app.journal.operations()
    assert op["route"] == "arming"
    assert op["grant_id"] == grant["grant_id"]
    assert op["session_id"] == session.public_id
    assert op["status"] == "done"


async def test_armed_call_outside_envelope_refused(app, session):
    sim = app.sims["supply"]
    async with Client(server=build_server(app), mode="legacy") as c:
        await configure_ch1(c, 6.0, 0.2)  # within the bench file's 12 V
        await arm(c)  # CH1 up to 5 V
        result = await c.call_tool(
            "bench_armed_call", armed("supply_output_on", on_args(6.0, 0.2))
        )
    assert result.is_error
    assert "CH1 6.0 V is above the grant's 5.0 V" in text(result)
    assert "OUTPUT ON" not in sim.received
    assert app.journal.operations() == []


async def held_armed_output_on(app, session, during, results=None) -> object:
    """Start an armed supply_output_on, hold it in its preparations (its first
    OUTPUT:TIMER:DELAY?, before the commit), run ``during(c, tg)``, then let it go on; return its
    result once every call ``during`` started in ``tg`` has finished too."""
    sim = app.sims["supply"]
    held = sim.hold_next("OUTPUT:TIMER:DELAY?")
    results = {} if results is None else results
    try:
        async with (
            connected(app, "legacy", session) as c,
            anyio.create_task_group() as tg,
        ):
            tg.start_soon(
                call_as,
                session,
                c,
                "bench_armed_call",
                armed("supply_output_on", on_args()),
                results,
                "on",
            )
            await wait_for(lambda: sim.received[-1:] == ["OUTPUT:TIMER:DELAY?"])
            await during(c, tg)
            held.set()
    finally:
        held.set()
    return results["on"]


async def test_armed_call_expired_during_preparation_refused(app, session, clock):
    """Review Focus 7: the grant expires while the call is in its preparations; the
    commit refuses it, and OUTPUT ON is never sent."""
    sim = app.sims["supply"]
    async with Client(server=build_server(app), mode="legacy") as c:
        await configure_ch1(c)
        await arm(c, minutes=1)
    clock.sleep(50)  # 10 s of the grant left

    async def expire(c, tg) -> None:
        clock.sleep(15)  # past the grant's expiry, within the sequence's deadline

    on = await held_armed_output_on(app, session, expire)
    assert on.is_error
    assert "the grant expired" in text(on)
    assert "OUTPUT ON" not in sim.received
    assert app.journal.operations() == []


async def test_a_grant_expiring_during_the_intent_refuses_the_armed_call(
    app, session, clock, monkeypatch
):
    """Final review F4: the grant expires while the armed output_on's intent is
    synced. The commit's second check runs authorize again, which refuses the call,
    and OUTPUT ON is never sent."""
    sim = app.sims["supply"]
    async with Client(server=build_server(app), mode="legacy") as c:
        await configure_ch1(c)
        await arm(c, minutes=1)
    clock.sleep(45)  # 15 s of the grant left: the call's 5 s timer fits it
    writing, release = slow_intent(app, monkeypatch)
    results: dict = {}
    try:
        async with (
            connected(app, "legacy", session) as c,
            anyio.create_task_group() as tg,
        ):
            call = armed("supply_output_on", timed(on_args() | {"timer_s": 5}))
            tg.start_soon(call_as, session, c, "bench_armed_call", call, results, "on")
            await wait_for(writing.is_set)
            clock.sleep(16)  # past the grant's expiry, within the sequence's deadline
            release.set()
    finally:
        release.set()
    on = results["on"]
    assert on.is_error
    assert "the grant expired" in text(on)
    assert "OUTPUT ON" not in sim.received
    [op] = app.journal.operations()
    assert (op["route"], op["status"]) == ("arming", "failed")
    assert op["outcome_detail"]["reason"].startswith(AFTER_INTENT)
    assert "the grant expired" in op["outcome_detail"]["reason"]


async def test_grant_revoked_after_dequeue_refused(app, session):
    """Review Focus 7: revoked after the call left the queue: refused at the commit,
    naming the grant."""
    sim = app.sims["supply"]
    async with Client(server=build_server(app), mode="legacy") as c:
        await configure_ch1(c)
        await arm(c)

    async def revoke(c, tg) -> None:
        app.arming.revoke_all("test")

    on = await held_armed_output_on(app, session, revoke)
    assert on.is_error
    assert "the arming grant doesn't cover this call: no such grant" in text(on)
    assert "OUTPUT ON" not in sim.received


async def test_grant_replaced_refused(app, session):
    """Review Focus 7: the session asks for a new grant while its armed call
    prepares; the call's grant has ended, so the commit refuses it."""
    sim = app.sims["supply"]
    async with Client(server=build_server(app), mode="legacy") as c:
        await configure_ch1(c)
        first = await arm(c)
    results: dict = {}

    async def replace(c, tg) -> None:
        # bench_arm queues behind the held call to identify the unit, but the
        # session's earlier grant ends as it starts (ruling R41).
        again = {"envelope": CH1_GRANT, "minutes": 10, "label": "again"}
        tg.start_soon(call_as, session, c, "bench_arm", again, results, "arm")
        await wait_for(lambda: app.arming.active(session.token) is None)

    on = await held_armed_output_on(app, session, replace, results)
    assert on.is_error
    assert "no such grant" in text(on)
    assert "OUTPUT ON" not in sim.received
    second = results["arm"]
    assert not second.is_error, text(second)
    assert second.structured_content["grant_id"] != first["grant_id"]
    assert app.arming.active(session.token).id == second.structured_content["grant_id"]


@pytest.mark.parametrize("route", ["prompt", "arming"])
async def test_set_live_runs_through_the_server(app, session, route):
    """The bench follow-up (2026-12-12): supply_set_live is enabled again, prompted
    and armed. CH1, which this service turned on and its session's writes hold in
    remote, is due timer_s after the change."""
    sim = app.sims["supply"]
    async with Client(server=build_server(app), mode="legacy") as c:
        await turn_on_ch1(c)
        if route == "arming":
            await arm(c)
        arguments = {
            "channel": "CH1",
            "volts": 4.0,
            "expect_before": {"volts": 5.0, "amps": 0.2},
            "timer_s": 60,
        }
        if route == "arming":
            result = await c.call_tool(
                "bench_armed_call", armed("supply_set_live", arguments)
            )
        else:
            result = await c.call_tool("supply_set_live", arguments)
        live, volts = sim.live(), sim.channels["CH1"].volts
        safe = await c.call_tool("bench_safe")
        check_stop(sim, safe, "bench_safe")
    assert not result.is_error, text(result)
    out = result.structured_content
    out = out["result"] if route == "arming" else out
    assert out["approved_via"] == route
    assert out["after"]["volts_set"] == 4.0 and out["due_by"] is not None
    assert live == {"CH1"} and volts == 4.0
    assert "sooner" not in " ".join(out["notes"])


@pytest.mark.usefixtures("set_live_disabled")
@pytest.mark.parametrize("route", ["prompt", "arming"])
async def test_set_live_is_refused_through_the_server(app, session, route):
    """Ruling R76 (D1(b)): with its switch off, supply_set_live stays registered,
    but every call, prompted or armed, is refused before anything reaches the 2230
    or the journal, and the refusal says how to change a live channel instead."""
    sim = app.sims["supply"]
    arguments = {
        "channel": "CH1",
        "volts": 4.0,
        "expect_before": {"volts": 5.0, "amps": 0.2},
        "timer_s": TIMER_S,
    }
    async with Client(server=build_server(app), mode="legacy") as c:
        await turn_on_ch1(c)
        if route == "arming":
            await arm(c)
        operations = app.journal.operations()
        mark = len(sim.received)
        if route == "arming":
            result = await c.call_tool(
                "bench_armed_call", armed("supply_set_live", arguments)
            )
        else:
            result = await c.call_tool("supply_set_live", arguments)
        sent = sim.received[mark:]
        safe = await c.call_tool("bench_safe")
        check_stop(sim, safe, "bench_safe")
    assert result.is_error
    assert "supply_set_live is disabled" in text(result), text(result)
    assert "supply_output_on" in text(result)
    assert sent == []
    assert app.journal.operations() == operations
    assert sim.channels["CH1"].volts == 5.0


@pytest.mark.usefixtures("set_live_disabled")
async def test_the_refusals_route_changes_a_live_channel(app, session):
    """Ruling R78 (the re-review's Sol #1): with set_live's switch off, its refusal
    gives a route that works. Turning off the only enabled channel by name turns the
    master off too and leaves it enabled: then supply_configure and supply_output_on end
    with the new setpoints live."""
    sim = app.sims["supply"]
    async with Client(server=build_server(app), mode="legacy") as c:
        await turn_on_ch1(c)  # CH1 live at 5 V and 0.2 A
        refused = await c.call_tool(
            "supply_set_live",
            {
                "channel": "CH1",
                "volts": 4.0,
                "expect_before": {"volts": 5.0, "amps": 0.2},
                "timer_s": TIMER_S,
            },
        )
        assert refused.is_error
        assert "supply_output_off and no channel list" in text(refused)
        off = await c.call_tool("supply_output_off", {"channels": ["CH1"]})
        assert not off.is_error, text(off)
        check_off(sim, off.structured_content["outputs"], ["CH1"])
        assert not sim.master and sim.live() == set()
        await configure_ch1(c, 4.0, 0.2)
        preview = await c.call_tool("supply_preview_output_on", {"channels": ["CH1"]})
        plan = preview.structured_content
        assert plan["blocked"] == [] and plan["will_go_live"] == ["CH1"], plan
        assert plan["expect"] == {"CH1": {"volts": 4.0, "amps": 0.2}}
        on = await c.call_tool(
            "supply_output_on",
            timed(
                {
                    "channels": plan["will_go_live"],
                    "expect": plan["expect"],
                    "timer_s": TIMER_S,
                }
            ),
        )
        assert not on.is_error, text(on)
        live = sim.live()
        volts = sim.channels["CH1"].volts
        safe = await c.call_tool("bench_safe")
        check_stop(sim, safe, "bench_safe")
    assert on.structured_content["live"]["CH1"] == "on"
    assert live == {"CH1"} and volts == 4.0


@pytest.mark.usefixtures("set_live_enabled")
async def test_armed_set_live_retained_value_over_grant_refused(app, session):
    """Brief: the binding check is on the final values, per field the larger of the
    stated value and what the 2230 will hold: volts within the grant, but the amps
    it keeps are above it."""
    sim = app.sims["supply"]
    async with Client(server=build_server(app), mode="legacy") as c:
        await turn_on_ch1(c, 5.0, 0.8)  # the bench file allows 1 A on CH1
        await arm(c)  # CH1 up to 5 V and 0.5 A
        mark = len(sim.received)
        result = await c.call_tool(
            "bench_armed_call",
            armed(
                "supply_set_live",
                {
                    "channel": "CH1",
                    "volts": 4.0,
                    "expect_before": {"volts": 5.0, "amps": 0.8},
                    "timer_s": TIMER_S,
                },
            ),
        )
        safe = await c.call_tool("bench_safe")
        check_stop(sim, safe, "bench_safe")
    assert result.is_error
    assert "CH1 0.8 A is above the grant's 0.5 A" in text(result)
    assert not any(m.startswith("VOLTAGE ") for m in sim.received[mark:])
    assert sim.channels["CH1"].volts == 5.0


async def test_an_armed_timer_longer_than_the_grant_is_refused(app, session, clock):
    """Ruling R76 (D2(a)): an armed call's timer_s must be at most the seconds the
    grant has left at its commit, so a grant bounds how long what it turned on stays
    on. Longer is refused at the commit, naming the most it may be, with nothing
    sent; within it, the call goes ahead. The prompt route has no such bound."""
    sim = app.sims["supply"]
    async with Client(server=build_server(app), mode="legacy") as c:
        await configure_ch1(c)
        await arm(c, minutes=10)
        clock.sleep(8 * 60)  # 120 s of the grant left
        long = timed(on_args() | {"timer_s": 600})
        refused = await c.call_tool("bench_armed_call", armed("supply_output_on", long))
        sent = list(sim.received)
        short = timed(on_args() | {"timer_s": 60})
        taken = await c.call_tool("bench_armed_call", armed("supply_output_on", short))
        safe = await c.call_tool("bench_safe")
        check_stop(sim, safe, "bench_safe")
    assert refused.is_error
    reason = text(refused)
    assert "the arming grant doesn't cover this call" in reason
    assert "timer_s, 600 s, would outlive the grant" in reason, reason
    assert "OUTPUT ON" not in sent
    assert not taken.is_error, text(taken)
    result = taken.structured_content["result"]
    assert result["live"]["CH1"] == "on"
    assert result["timers"]["CH1"] == {"on": True, "delay_s": 60.0}
    [op] = app.journal.operations()
    assert (op["route"], op["detail"]["timer_s"]) == ("arming", 60)
    refusals = [
        r
        for r in app.journal.recent_audit(500)
        if r.get("type") == "refused" and "outlive" in str(r.get("detail"))
    ]
    assert len(refusals) == 1


@pytest.mark.parametrize("tool", ["supply_output_on", "supply_set_live"])
async def test_an_armed_call_with_no_timer_is_refused(app, session, tool):
    """The owner's (fix round 1): timer_s "none" is never allowed under an arming
    grant. Fix round 2 (Sol 1): it is refused at admission, before any instrument
    traffic, so a channel left enabled with its timer set keeps that timer (a later
    Output at the panel would otherwise light it with none); the commit refuses it
    too. The same call through the user's prompt goes ahead."""
    sim = app.sims["supply"]
    async with Client(server=build_server(app), mode="legacy") as c:
        await turn_on_ch1(c)  # CH1 enabled, its timer set to 600 s
        if tool == "supply_set_live":
            arguments = {
                "channel": "CH1",
                "volts": 4.0,
                "expect_before": {"volts": 5.0, "amps": 0.2},
                "timer_s": "none",
            }
        else:
            off = await c.call_tool("supply_output_off", {})  # the master off
            check_stop(sim, off)
            assert not off.is_error, text(off)
            await settle(app)
            sim.channels["CH1"].timer_on = True  # its own, from the panel
            arguments = timed(on_args() | {"timer_s": "none"}, CH1=(True, 600))
        await arm(c)
        operations, mark = app.journal.operations(), len(sim.received)
        refused = await c.call_tool("bench_armed_call", armed(tool, arguments))
        sent = sim.received[mark:]
        kept = (sim.channels["CH1"].enabled, sim.channels["CH1"].timer_on)
        prompted = await c.call_tool(tool, arguments)
        timer_on = sim.channels["CH1"].timer_on
        safe = await c.call_tool("bench_safe")
        check_stop(sim, safe, "bench_safe")
    assert refused.is_error
    assert "timer_s none" in text(refused) and "arming grant" in text(refused)
    assert sent == []  # refused before any instrument traffic
    assert kept == (True, True)
    later = app.journal.operations()[len(operations) :]
    assert [op["route"] for op in later] == ["prompt"]  # the refusal journaled none
    assert not prompted.is_error, text(prompted)
    assert timer_on is False


async def test_status_shows_a_live_channel_with_no_timer(app, session):
    """bench_status and supply_status mark a channel on with its timer off."""
    sim = app.sims["supply"]
    async with Client(server=build_server(app), mode="legacy") as c:
        await configure_ch1(c)
        on = await c.call_tool(
            "supply_output_on", timed(on_args() | {"timer_s": "none"})
        )
        assert not on.is_error, text(on)
        supply = await c.call_tool("supply_status", {})
        bench = await c.call_tool("bench_status", {})
        safe = await c.call_tool("bench_safe")
        check_stop(sim, safe, "bench_safe")
    assert supply.structured_content["channels"]["CH1"]["no_timer"] is True
    [unit] = bench.structured_content["units"]
    assert unit["no_timer"] == ["CH1"]
    # Fix round 2 (Sol 3): the text a client reads says so too, full or compact.
    assert '"no_timer":["CH1"]' in text(bench)


async def test_the_preview_proposes_a_timer_that_fits_the_grant(app, session, clock):
    """Ruling R78 (the re-review's Opus N4): under this session's arming grant on the
    unit, the preview proposes the unit's default timer capped at the grant's seconds
    left, less a minute for the calls in between, so the armed output_on it builds
    fits; with no grant, the default."""
    sim = app.sims["supply"]
    async with Client(server=build_server(app), mode="legacy") as c:
        await configure_ch1(c)
        alone = await c.call_tool("supply_preview_output_on", {"channels": ["CH1"]})
        await arm(c, minutes=10)
        clock.sleep(5 * 60)  # 300 s of the grant left
        named = {"channels": ["CH1"]}
        preview = await c.call_tool("supply_preview_output_on", named)
        # One that the user asked for stays: it can be approved without the grant.
        asked = await c.call_tool("supply_preview_output_on", named | {"timer_s": 600})
        plan = preview.structured_content
        on = await c.call_tool(
            "bench_armed_call",
            armed(
                "supply_output_on",
                timed(
                    {
                        "channels": plan["will_go_live"],
                        "expect": plan["expect"],
                        "timer_s": plan["timer_s"],
                    }
                ),
            ),
        )
        safe = await c.call_tool("bench_safe")
        check_stop(sim, safe, "bench_safe")
    assert alone.structured_content["timer_s"] == 3600
    assert plan["timer_s"] == 240
    assert asked.structured_content["timer_s"] == 600
    assert any("arming grant" in note for note in plan["notes"]), plan["notes"]
    assert not on.is_error, text(on)


async def test_bench_arm_says_a_grant_bounds_the_timer(app):
    spec = app.registry.get("bench_arm")
    assert "timer_s" in spec.description and "seconds it has left" in spec.description


async def test_an_approval_until_the_session_ends_lasts_until_it_is_given_up(
    app, session, clock
):
    sim = app.sims["supply"]
    named = {"instruments": ["supply"]}
    driver = app.drivers["supply"]
    driver.unit = driver.unit.model_copy(update={"timer_default_s": None})
    async with Client(server=build_server(app), mode="legacy") as c:
        await configure_ch1(c)
        asked = "supply_preview_output_on", {"channels": ["CH1"]}
        prompted = (await c.call_tool(*asked)).structured_content["timer_s"]
        grant = await arm(c, minutes=UNTIL_SESSION_ENDS)
        clock.sleep(2 * 3600)
        await c.call_tool("bench_release", named)  # between tests: the approval stays
        preview = await c.call_tool("supply_preview_output_on", {"channels": ["CH1"]})
        timer_s = preview.structured_content["timer_s"]
        call = armed("supply_output_on", timed(on_args() | {"timer_s": timer_s}))
        on = await c.call_tool("bench_armed_call", call)
        status = (await c.call_tool("bench_status")).structured_content
        done = await c.call_tool("bench_release", named | {"end_approval": True})
        live = sim.live()
        refused = await c.call_tool("bench_armed_call", call)
        check_stop(sim, await c.call_tool("bench_safe"), "bench_safe")
    assert (grant["seconds_left"], grant["expires_at"]) == (None, None)
    # No timer unless somebody asks, but under a grant there's always one.
    assert (prompted, timer_s) == ("none", 3600) and not on.is_error, text(on)
    assert status["grants"][0]["seconds_left"] is None
    assert UNTIL_SESSION_ENDS in render_status(status)
    assert done.structured_content["approval_ended"] is True
    assert live == {"CH1"}  # it turns nothing off
    assert refused.is_error and "no arming grant in force" in text(refused)


@pytest.mark.parametrize(
    "instruments, end_approval", [(["nosuch"], True), ([], True), ([], "true")]
)
async def test_a_refused_release_still_gives_the_approval_up(
    app, session, instruments, end_approval
):
    other = new_session("session B")
    await open_connection(app, other)
    ask = {"envelope": CH1_GRANT, "minutes": UNTIL_SESSION_ENDS, "label": "a test"}
    release = {"instruments": instruments, "end_approval": end_approval}
    results: dict = {}
    async with connected(app, "legacy", session) as c:
        await call_as(other, c, "bench_arm", ask, results, "theirs")
        await call_as(session, c, "bench_arm", ask, results, "mine")
        await call_as(session, c, "bench_release", release, results, "release")
    assert results["release"].is_error
    assert "approval has ended" in text(results["release"])
    [left] = app.arming.snapshot()
    assert left["id"] == results["theirs"].structured_content["grant_id"]


async def test_value_just_over_grant_within_expect_tolerance_refused(app, session):
    """5.0004 V matches the 5.000 V the 2230 holds (half a QUANTUM), but the commit's
    value is the larger of the two, which is above a 5.0 V grant."""
    sim = app.sims["supply"]
    async with Client(server=build_server(app), mode="legacy") as c:
        await configure_ch1(c, 5.0, 0.2)
        await arm(c)
        result = await c.call_tool(
            "bench_armed_call", armed("supply_output_on", on_args(5.0004, 0.2))
        )
    assert result.is_error
    assert "CH1 5.0004 V is above the grant's 5.0 V" in text(result)
    assert "OUTPUT ON" not in sim.received


async def test_armed_call_refuses_command_live_and_destructive_tools(
    example_config, session, clock
):
    """Brief: only a unit's typed ENERGIZE tools, never command_live (the built-in
    energizing tool, Task 20), bench_arm or a DESTRUCTIVE tool; nor anything that
    doesn't energize."""
    built = App(
        example_config,
        simulate=True,
        sims={"supply": sim_on(clock)},
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
    )
    assert built.registry.get("command_live").effect is Effect.ENERGIZE
    sim = built.sims["supply"]
    async with running(built, session):
        await settle(built)
        async with Client(server=build_server(built), mode="legacy") as c:
            await arm(c)
            mark = len(sim.received)
            refused = {
                tool: await c.call_tool("bench_armed_call", armed(tool, arguments))
                for tool, arguments in (
                    ("command_live", {"instrument": "supply", "command": "OUTP ON"}),
                    ("bench_arm", {"envelope": CH1_GRANT, "minutes": 60, "label": "x"}),
                    ("supply_setup_save", {"slot": 1}),
                    ("supply_configure", {"channels": {"CH1": {"volts": 1.0}}}),
                    ("supply_output_off", {}),
                    ("supply_status", {}),
                    ("bench_armed_call", armed("supply_output_on", on_args())),
                    ("nosuch_tool", {}),
                )
            }
            assert sim.received[mark:] == []
            assert built.journal.operations() == []
    for tool, result in refused.items():
        assert result.is_error, tool
        assert "supply_output_on" in text(result), tool  # it names what it runs
    assert "DESTRUCTIVE" in text(refused["supply_setup_save"])
    assert "no tool 'nosuch_tool'" in text(refused["nosuch_tool"])


async def test_armed_call_describes_its_tool_argument_with_real_tool_names(app):
    """Review round 1 nit: the tools its ``tool`` argument names as examples are
    tools the example bench has."""
    async with Client(server=build_server(app), mode="legacy") as c:
        tools = {tool.name: tool for tool in (await c.list_tools()).tools}
    described = tools["bench_armed_call"].input_schema["properties"]["tool"]
    named = re.findall(r"\b[a-z0-9]+_[a-z_]+\b", described["description"])
    assert named
    for name in named:
        assert name in tools, name


async def test_armed_call_names_set_live_for_a_live_channel(app):
    """The bench follow-up (2026-12-12): with supply_set_live enabled again,
    bench_armed_call's description and its tool argument's help name it for changing
    a live channel, no longer the route around it (rulings R78, R79)."""
    async with Client(server=build_server(app), mode="legacy") as c:
        tools = {tool.name: tool for tool in (await c.list_tools()).tools}
    listed = tools["bench_armed_call"]
    help_text = listed.input_schema["properties"]["tool"]["description"]
    for text_ in (listed.description, help_text):
        flat = " ".join(text_.split())
        assert "supply_set_live to change a live channel" in flat, flat
        assert "disabled" not in flat and "every output off" not in flat, flat


async def test_armed_call_validates_the_arguments(app, session):
    sim = app.sims["supply"]
    async with Client(server=build_server(app), mode="legacy") as c:
        await arm(c)
        mark = len(sim.received)
        missing = await c.call_tool(
            "bench_armed_call",
            armed("supply_output_on", {"channels": ["CH1"], "expect": {}}),
        )
        extra = await c.call_tool(
            "bench_armed_call",
            armed("supply_output_on", on_args() | {"secret_extra": 1}),
        )
    assert missing.is_error and "timer_s" in text(missing)
    assert extra.is_error and "secret_extra" in text(extra)
    assert sim.received[mark:] == []


async def test_armed_call_for_a_unit_not_in_the_grant_refused(tmp_path, clock, session):
    built = two_supplies(tmp_path, clock)
    async with running(built, session):
        await settle(built)
        psb = built.sims["psb"]
        async with Client(server=build_server(built), mode="legacy") as c:
            await arm(c, {"psa": {"CH1": {"volts": 5.0, "amps": 0.5}}})
            mark = len(psb.received)
            result = await c.call_tool(
                "bench_armed_call", armed("psb_output_on", on_args())
            )
    assert result.is_error
    assert "psb isn't in this session's arming grant" in text(result)
    assert psb.received[mark:] == []


def test_authorize_refuses_anything_but_energize_on_the_arming_route(tmp_path):
    """Defence in depth: a grant covers energizing actions only, never a
    destructive one, whatever the tool."""
    built = App(example(tmp_path), boot=time.monotonic)
    grant = built.arming.grant(
        "t",
        "l",
        {"supply": {"CH1": ChannelLimit(volts=5.0, amps=0.5)}},
        10,
        {"supply": 1},
    )
    values = {"CH1": ChannelLimit(volts=1.0, amps=0.1)}
    armed_authority = Authority("t", "l", "arming", grant.id)
    built.authorize(armed_authority, "supply", 1, Effect.ENERGIZE, values)
    with pytest.raises(Refused, match="ENERGIZE"):
        built.authorize(armed_authority, "supply", 1, Effect.DESTRUCTIVE, values)


# Leases (brief: bench_reserve, bench_release; Design 10)


@pytest.mark.parametrize("mode", ONE_ERA)
async def test_other_sessions_write_refused_during_lease(mode, app, session):
    """Design 10, including through bench_armed_call: its lease check is on the
    inner tool's unit, from the registry. bench_safe still runs."""
    sim = app.sims["supply"]
    other = new_session("session B")
    await open_connection(app, other)
    results: dict = {}
    async with (
        connected(app, mode, session) as ca,
        connected(app, mode, other) as cb,
    ):
        await call_as(
            other,
            cb,
            "bench_arm",
            {"envelope": CH1_GRANT, "minutes": 10, "label": "B's grant"},
            results,
            "arm",
        )
        await call_as(
            session,
            ca,
            "bench_reserve",
            {
                "instruments": ["supply"],
                "minutes": 30,
                "purpose": "a sweep",
                "label": "session A",
            },
            results,
            "reserve",
        )
        mark = len(sim.received)
        await call_as(
            other,
            cb,
            "supply_configure",
            {"channels": {"CH1": {"volts": 2.0}}},
            results,
            "configure",
        )
        await call_as(
            other,
            cb,
            "bench_armed_call",
            armed("supply_output_on", on_args()),
            results,
            "armed",
        )
        sent_by_b = sim.received[mark:]
        await call_as(other, cb, "bench_safe", None, results, "safe")
    assert not results["arm"].is_error, text(results["arm"])
    assert not results["reserve"].is_error, text(results["reserve"])
    for key in ("configure", "armed"):
        assert results[key].is_error, key
        assert f"supply is held by session A ({session.public_id})" in text(
            results[key]
        )
        assert "a sweep" in text(results[key])
    assert sent_by_b == []
    assert safe_report(results["safe"])["outputs"] == ALL_OFF
    check_stop(sim, results["safe"], "bench_safe")


@pytest.mark.parametrize("mode", ONE_ERA)
async def test_two_unlabelled_sessions_are_distinct(mode, app, session):
    """Two sessions with the same label (as two connections without a hello) are
    told apart by their tokens: one's lease and grant are not the other's."""
    first = new_session("unlabelled")
    second = new_session("unlabelled")
    for info in (first, second):
        await open_connection(app, info)
    results: dict = {}
    async with (
        connected(app, mode, first) as c1,
        connected(app, mode, second) as c2,
    ):
        reserve = {
            "instruments": ["supply"],
            "minutes": 10,
            "purpose": "mine",
            "label": "unlabelled",
        }
        await call_as(first, c1, "bench_reserve", reserve, results, "reserve")
        grant = {"envelope": CH1_GRANT, "minutes": 10, "label": "first's"}
        await call_as(first, c1, "bench_arm", grant, results, "arm")
        configure = {"channels": {"CH1": {"volts": 2.0}}}
        await call_as(second, c2, "supply_configure", configure, results, "configure")
        on = armed("supply_output_on", on_args())
        await call_as(second, c2, "bench_armed_call", on, results, "armed")
        await call_as(second, c2, "bench_status", None, results, "status")
    assert first.public_id != second.public_id
    assert not results["reserve"].is_error
    assert results["configure"].is_error
    assert f"({first.public_id})" in text(results["configure"])
    assert results["armed"].is_error
    status = results["status"].structured_content
    [lease] = status["leases"]
    assert lease["holder_id"] == first.public_id
    [shown] = status["grants"]
    assert shown["session_id"] == first.public_id


async def test_bench_reserve_and_release(app, session):
    async with Client(server=build_server(app), mode="legacy") as c:
        reserved = await c.call_tool(
            "bench_reserve",
            {
                "instruments": ["supply"],
                "minutes": 30,
                "purpose": "a sweep",
                "label": "board bring-up",
            },
        )
        status = await c.call_tool("bench_status")
        released = await c.call_tool("bench_release", {"instruments": ["supply"]})
        again = await c.call_tool("bench_release", {"instruments": ["supply"]})
        after = await c.call_tool("bench_status")
    assert not reserved.is_error, text(reserved)
    [lease] = reserved.structured_content["leases"]
    assert lease["holder_id"] == session.public_id
    assert (lease["label"], lease["purpose"]) == ("board bring-up", "a sweep")
    assert unit_status(status)["lease"]["holder_id"] == session.public_id
    assert released.structured_content["released"] == ["supply"]
    assert released.structured_content["leases"] == []
    assert again.structured_content["released"] == []
    assert after.structured_content["leases"] == []
    assert unit_status(after)["lease"] is None


@pytest.mark.parametrize(
    ("tool", "arguments", "why"),
    [
        (
            "bench_reserve",
            {"instruments": ["psb"], "minutes": 10, "purpose": "p", "label": "l"},
            "'psb' isn't in the bench file",
        ),
        (
            "bench_reserve",
            {
                "instruments": ["supply", "supply"],
                "minutes": 10,
                "purpose": "p",
                "label": "l",
            },
            "each instrument once",
        ),
        (
            "bench_reserve",
            {"instruments": [], "minutes": 10, "purpose": "p", "label": "l"},
            "instruments",
        ),
        (
            "bench_reserve",
            {"instruments": ["supply"], "minutes": 0.5, "purpose": "p", "label": "l"},
            "minutes",
        ),
        (
            "bench_reserve",
            {"instruments": ["supply"], "minutes": 241, "purpose": "p", "label": "l"},
            "minutes",
        ),
        (
            "bench_reserve",
            {"instruments": ["supply"], "minutes": 10, "purpose": "p", "label": "a\nb"},
            "label",
        ),
        ("bench_release", {"instruments": ["psb"]}, "'psb' isn't in the bench file"),
        ("bench_release", {"instruments": []}, "instruments"),
    ],
)
async def test_bench_reserve_and_release_check_their_arguments(
    app, session, tool, arguments, why
):
    async with Client(server=build_server(app), mode="legacy") as c:
        result = await c.call_tool(tool, arguments)
    assert result.is_error
    assert why in text(result)
    assert app.leases.snapshot() == []


async def test_bench_reserve_held_by_another_session_is_refused(app, session):
    other = new_session("session B")
    await open_connection(app, other)
    await app.lease_call(
        app.leases.reserve, ["supply"], other.token, other.label, 10.0, "theirs"
    )
    async with Client(server=build_server(app), mode="legacy") as c:
        result = await c.call_tool(
            "bench_reserve",
            {"instruments": ["supply"], "minutes": 10, "purpose": "mine", "label": "A"},
        )
    assert result.is_error
    assert f"held by session B ({other.public_id})" in text(result)


# bench_log


async def test_bench_log_returns_recent_audit_records(app, session):
    async with Client(server=build_server(app), mode="legacy") as c:
        await c.call_tool("supply_status")
        log = await c.call_tool("bench_log", {"limit": 3})
        default = await c.call_tool("bench_log")
        too_many = await c.call_tool("bench_log", {"limit": 501})
        too_few = await c.call_tool("bench_log", {"limit": 0})
    assert not log.is_error, text(log)
    records = log.structured_content["records"]
    assert len(records) == 3
    assert records == app.journal.recent_audit(3)
    assert len(default.structured_content["records"]) == 50
    assert too_many.is_error and too_few.is_error


# bench_status (brief: bench_status)


@pytest.mark.parametrize("mode", ONE_ERA)
async def test_status_answers_while_a_worker_is_blocked(mode, app, session):
    sim = app.sims["supply"]
    mark = len(sim.received)
    held = sim.hold_next("MEASURE")
    results: dict = {}
    try:
        async with (
            connected(app, mode, session) as c,
            anyio.create_task_group() as tg,
        ):
            tg.start_soon(call_as, session, c, "supply_status", None, results, "status")
            await wait_for(
                lambda: any(m.startswith("MEASURE") for m in sim.received[mark:])
            )
            with anyio.fail_after(1.0):
                await call_as(session, c, "bench_status", None, results, "bench")
            held.set()
    finally:
        held.set()
    busy = unit_status(results["bench"])
    assert busy["busy"] == "supply_status"
    assert busy["busy_since"] is not None
    assert not results["status"].is_error


async def test_a_units_status_reads_the_generation_before_the_snapshot(app):
    """bench_status reads each unit's cached state without the worker's lock, and
    a new connection drops the old snapshot before it bumps the generation. So the
    generation is read first: a snapshot read after it is never the connection's
    before that generation (final review G8)."""
    state = app.workers["supply"].state
    unwatched = type(state)
    me = threading.get_ident()
    reads: list[str] = []

    class Watched(unwatched):
        def __getattribute__(self, name):
            if name in ("generation", "snapshot") and threading.get_ident() == me:
                reads.append(name)
            return super().__getattribute__(name)

    state.__class__ = Watched
    try:
        _unit_status(app, "supply", {}, None)
    finally:
        state.__class__ = unwatched
    assert reads[0] == "generation", reads
    assert "snapshot" in reads


async def test_status_does_not_label_a_new_snapshot_with_an_old_generation(app):
    """The reverse of the race above: a reopen and the new connection's first
    reading land between the read of the generation and the read of the
    snapshot. The new connection's reading must never be shown under the old
    generation (Sol's re-review of the fix wave)."""
    state = app.workers["supply"].state
    unwatched = type(state)
    reader = threading.get_ident()
    prior_generation = state.generation
    state.snapshot = {"channels": {"CH1": {"live": "on"}}}

    class OnGenerationRead(unwatched):
        def __getattribute__(self, name):
            value = super().__getattribute__(name)
            if name == "generation" and threading.get_ident() == reader:
                # A worker's reopen and its fresh reading, between the reads.
                self.snapshot = None
                self.snapshot_at = None
                self.off_verified = False
                self.turned_on_by = {}
                self.generation = prior_generation + 1
                self.snapshot = {"channels": {"CH1": {"live": "off"}}}
            return value

    state.__class__ = OnGenerationRead
    try:
        result = _unit_status(app, "supply", {}, None)
    finally:
        state.__class__ = unwatched
    assert (result.generation, result.outputs["CH1"]) != (prior_generation, "off"), (
        "new connection's off reading is labelled with the previous generation"
    )


async def test_status_of_a_unit_whose_generation_wont_settle_is_unknown(app):
    """If the connection changes at every read, so no snapshot can be paired with
    one generation, the unit is shown as reconnecting: no snapshot, and every
    output unknown, never off."""
    state = app.workers["supply"].state
    unwatched = type(state)
    reader = threading.get_ident()
    state.snapshot = {"channels": {"CH1": {"live": "on"}}}

    class Reconnecting(unwatched):
        def __getattribute__(self, name):
            value = super().__getattribute__(name)
            if name == "generation" and threading.get_ident() == reader:
                self.snapshot = None
                self.generation = value + 1
                self.snapshot = {"channels": {"CH1": {"live": "off"}}}
            return value

    state.__class__ = Reconnecting
    try:
        result = _unit_status(app, "supply", {}, None)
    finally:
        state.__class__ = unwatched
    assert result.snapshot is None
    assert set(result.outputs.values()) == {"unknown"}
    assert result.found_on == [] and result.no_timer == []
    assert any("reconnect" in notice for notice in result.notices), result.notices


@pytest.mark.parametrize("end", ["a later reading", "a new connection", "a takeover"])
async def test_bench_status_says_what_voltage_is_left_until_its_reading_ends(
    app, session, end
):
    """bench_safe says it beside all_off, and bench_status with the time of that
    reading, for as long as the reading stands."""
    sim = app.sims["supply"]
    async with Client(server=build_server(app), mode="legacy") as c:
        await configure_ch1(c)  # held, so a press of Menu is a takeover
        sim.leave_voltage("CH2", 0.75)
        safe = await c.call_tool("bench_safe")
        [line] = [n for n in safe_report(safe)["notes"] if n.startswith("CH2 is off")]
        assert line.startswith("CH2 is off, but 0.75 V is still on its terminals")
        assert safe.structured_content["all_off"] is True and line in text(safe)
        status = await c.call_tool("bench_status")
        unit = unit_status(status)
        read = time.localtime(unit["observed_at"])
        when = time.strftime("%Y-%m-%d %H:%M:%S", read)
        assert unit["voltages"] == {"CH2": f"{line} Read at {when}."}
        assert unit["voltages"]["CH2"] in text(status)
        if end == "a takeover":
            sim.press_menu()
        elif end == "a new connection":
            sim.gone = True
            sim.gone = False
        else:
            sim.leave_voltage("CH2", 0)
        # The first two are met by a call that measures nothing.
        await c.call_tool(
            "supply_status" if end == "a later reading" else "supply_configure",
            {} if end == "a later reading" else CONFIGURE_CH1,
        )
        ended = unit_status(await c.call_tool("bench_status"))
    assert "voltages" not in ended
    if end == "a takeover":
        assert ended["outputs"] == ALL_UNKNOWN


async def test_bench_status_shows_each_units_notices(app, session):
    """Whatever notices a unit carries, as they stand (the brief's power-on notice
    test is dropped: ruling R45)."""
    state = app.workers["supply"].state
    state.notices = [*state.notices, "a notice for the test"]
    async with Client(server=build_server(app), mode="legacy") as c:
        status = await c.call_tool("bench_status")
    assert unit_status(status)["notices"] == state.notices
    assert "a notice for the test" in unit_status(status)["notices"]


async def test_bench_status_gives_no_power_on_notice(app, session):
    """Ruling R45: once the supply has connected, no standing notice speaks of
    power-on output. The Output Recall setting, which Beamfind can't read, is a note
    in each connection's first result instead, never a standing notice."""
    async with Client(server=build_server(app), mode="legacy") as c:
        status = await c.call_tool("bench_status")
    notices = unit_status(status)["notices"]
    assert any(" cap " in n for n in notices), notices  # on_connect has run
    assert power_on_notices(notices) == []


# Limits that are "none" (§7.3): only the channel's rating bounds the quantity.
NO_LIMIT = {"volts": "none", "amps": "none"}


async def test_status_shows_limits_in_before_spelling(tmp_path, clock, session):
    """supply_status and bench_status show each channel's limits as a raise's
    ``before`` spells them: a "none" as "none", the voltage cap's flag, false where
    the file leaves it out, and no flag for the current cap this family lacks."""
    limits = make_unit_config().limits | {"CH2": NO_LIMIT}
    async with (
        app_with(tmp_path, clock, session, limits) as built,
        connected(built, "legacy", session) as c,
    ):
        supply = await c.call_tool("supply_status")
        bench = await c.call_tool("bench_status")
    assert not supply.is_error, text(supply)
    channels = supply.structured_content["channels"]
    shown = unit_status(bench)["limits"]
    expected = {
        "CH1": {"volts": 12.0, "amps": 1.0, "supply_volts_cap": True},
        "CH2": {"volts": "none", "amps": "none", "supply_volts_cap": False},
        "CH3": {"volts": 0.0, "amps": 0.1, "supply_volts_cap": True},
    }
    expected = {name: row | {"high_voltage_v": 30} for name, row in expected.items()}
    assert {name: channels[name]["limits"] for name in channels} == expected
    assert shown == expected | {
        name: {"volts": 0, "amps": 0, "high_voltage_v": 30}
        for name in ("V1+V2", "I1+I2")
    }


@pytest.mark.parametrize(
    ("ch2", "line"),
    [
        (
            NO_LIMIT,
            "CH2 has no volts or amps limit: only its 30 V, 1.5 A rating bounds it",
        ),
        (
            {"volts": 6.0, "amps": "none", "supply_volts_cap": True},
            "CH2 has no amps limit: only its 1.5 A rating bounds it",
        ),
    ],
    ids=["both", "amps"],
)
async def test_none_is_warned(tmp_path, clock, session, ch2, line):
    """§7.3: a quantity whose limit is "none" is warned of in a standing line, in the
    unit's status and bench_status, naming only the quantities without one; a
    preview turning the channel on carries it as a note, and isn't blocked by it."""
    limits = make_unit_config().limits | {"CH2": ch2}
    async with (
        app_with(tmp_path, clock, session, limits) as built,
        connected(built, "legacy", session) as c,
    ):
        sim = built.sims["supply"]
        sim.panel_enable("CH1", False)
        set_up(sim, "CH2")
        supply = await c.call_tool("supply_status")
        bench = await c.call_tool("bench_status")
        preview = await c.call_tool("supply_preview_output_on", {"channels": ["CH2"]})
    assert not supply.is_error, text(supply)
    assert line in supply.structured_content["notices"]
    assert line in unit_status(bench)["notices"]
    assert not preview.is_error, text(preview)
    assert line in preview.structured_content["notes"]
    assert preview.structured_content["blocked"] == []
    assert preview.structured_content["will_go_live"] == ["CH2"]


async def test_none_is_warned_before_the_supply_connects(tmp_path, clock, session):
    """The "none" line stands from the bench file alone: bench_status of a supply
    that has never connected (unplugged from the start) shows it, with every output
    unknown (Sol's review of Task 2)."""
    limits = make_unit_config().limits | {"CH2": NO_LIMIT}
    sim = sim_on(clock)
    sim.gone = True
    built = App(
        example(tmp_path).model_copy(
            update={"units": {"supply": make_unit_config(limits=limits)}}
        ),
        simulate=True,
        sims={"supply": sim},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    async with running(built, session):
        await settle(built)
        async with connected(built, "legacy", session) as c:
            bench = await c.call_tool("bench_status")
    shown = unit_status(bench)
    assert shown["connected"] is False
    assert set(shown["outputs"].values()) == {"unknown"}
    line = "CH2 has no volts or amps limit: only its 30 V, 1.5 A rating bounds it"
    assert line in shown["notices"], shown["notices"]


# The untested notice and the notes for a connection's first result

# Stand-ins for a driver's notes for each connection, each about as long as a real
# one (the Output Recall note's length). Two, so the first results below are too
# long for their full summaries with room to spare.
STAND_INS = [
    (
        "A stand-in for the driver's first note for each connection, about as long"
        " as a real one: something the user should know once per connection, such as"
        " a setting Beamfind can't read, which isn't a standing notice."
    ),
    (
        "A stand-in for its second note for each connection, as long as the first: a"
        " driver may have several things to say once per connection, and each of"
        " them reaches the first result whole, in the order the driver gives them."
    ),
]
UNTESTED_2230 = (
    "Not yet checked on a bench: Beamfind's Keithley 2220/2230 driver has been"
    " checked only with a 2230-30-1 on firmware 1.15-1.03; this instrument is model"
    " 2230-30-1 on firmware 1.16-1.04. It should work, but watch the first outputs"
    " you turn on. If it works, or if you hit a bug, please say so at"
    " github.com/timothybrown/beamfind/issues."
)
UNTESTED_2220 = UNTESTED_2230.replace(
    "2230-30-1 on firmware 1.16-1.04", "2220-30-1 on firmware 1.01-1.20"
)
FIRST_NOTES = [f"supply: {note}" for note in [UNTESTED_2230, *STAND_INS]]
# The Output Recall note, which every unit of the family will carry once per
# connection: the same text on each, at its real length.
RECALL_NOTE = (
    "If Output Recall is on (Menu > User Settings), outputs that were on when the"
    " supply lost power, or were turned off a second or two before, come back on"
    " when it powers up; Beamfind can't read that setting."
)
COMPACT_ORDER = [
    "units",
    "incomplete",
    "grants",
    "leases",
    "said",
    "journal_diagnostics",
    "notes",
    "unit_notices",
    "notices",
    "more",
]


async def test_the_untested_notice_shows_in_its_four_places(
    example_config, unit_config, clock, session
):
    unit = unit_config(limits=LIMITS_2220, wiring=WIRING_2220)
    sim = Sim2230(model="2220-30-1", firmware="1.01-1.20", clock=clock.monotonic)
    set_up(sim)
    built = App(
        example_config.model_copy(update={"units": {"supply": unit}}),
        simulate=True,
        sims={"supply": sim},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    async with running(built, session):
        await settle(built)
        async with Client(server=build_server(built), mode="legacy") as c:
            settings = {"channels": {"CH1": {"volts": 5.0, "amps": 0.2}}}
            first = await c.call_tool("supply_configure", settings)
            later = await c.call_tool("supply_configure", settings)
            status = await c.call_tool("supply_status")
            bench = await c.call_tool("bench_status")
            preview_args = {"channels": ["CH1"]}
            previews = [
                await c.call_tool("supply_preview_output_on", preview_args)
                for _ in range(2)
            ]
            on = await c.call_tool("supply_output_on", on_args())
    for result in (first, later, status, on, *previews):
        assert not result.is_error, text(result)
    assert status.structured_content["notices"].count(UNTESTED_2220) == 1
    assert unit_status(bench)["notices"].count(UNTESTED_2220) == 1
    assert first.structured_content["notes"].count(UNTESTED_2220) == 1
    assert UNTESTED_2220 not in later.structured_content["notes"]
    assert UNTESTED_2220 not in on.structured_content["notes"]
    for preview in previews:
        assert preview.structured_content["notes"].count(UNTESTED_2220) == 1


async def test_the_bench_checked_unit_has_no_untested_notice(
    example_config, clock, session
):
    sim = Sim2230(model="2230-30-1", firmware="1.15-1.03", clock=clock.monotonic)
    set_up(sim)
    built = App(
        example_config,
        simulate=True,
        sims={"supply": sim},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    async with running(built, session):
        await settle(built)
        async with Client(server=build_server(built), mode="legacy") as c:
            first = await c.call_tool(
                "supply_configure", {"channels": {"CH1": {"volts": 5.0, "amps": 0.2}}}
            )
            status = await c.call_tool("supply_status")
            bench = await c.call_tool("bench_status")
            preview = await c.call_tool(
                "supply_preview_output_on", {"channels": ["CH1"]}
            )
            on = await c.call_tool("supply_output_on", on_args())
    for result in (first, status, bench, preview, on):
        assert not result.is_error, text(result)
    unit = unit_status(bench)
    notes = [
        *status.structured_content["notices"],
        *unit["notices"],
        *(
            note
            for result in (first, status, bench, preview, on)
            for note in result.structured_content["notes"]
        ),
    ]
    assert not any("Not yet checked on a bench:" in note for note in notes)
    assert (unit["model"], unit["firmware"]) == ("2230-30-1", "1.15-1.03")


async def test_status_shows_the_model_and_firmware(example_config, clock, session):
    sim = Sim2230(model="2230G-30-1", firmware="1.16-1.04", clock=clock.monotonic)
    sim.gone = True
    built = App(
        example_config,
        simulate=True,
        sims={"supply": sim},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    async with running(built, session):
        await settle(built)
        async with Client(server=build_server(built), mode="legacy") as c:
            before = await c.call_tool("bench_status")
            sim.gone = False
            status = await c.call_tool("supply_status")
            bench = await c.call_tool("bench_status")
            sim.gone = True
            gone = await c.call_tool("supply_status")
            after = await c.call_tool("bench_status")
    assert not status.is_error, text(status)
    assert gone.is_error
    for shown in (status.structured_content, unit_status(bench)):
        assert (shown["model"], shown["firmware"]) == ("2230G-30-1", "1.16-1.04")
    for result in (before, after):
        shown = unit_status(result)
        assert (shown["model"], shown["firmware"]) == (None, None)


def unchecked_firmware(
    monkeypatch, built: App, notes: list[str] | None = STAND_INS
) -> None:
    """Every one of ``built``'s simulated supplies a 2230-30-1 on firmware the bench
    didn't check, and the driver with ``notes`` for each connection (None: its own,
    the Output Recall note). Call it before ``built`` starts, so that the first
    ``*IDN?`` reads that firmware."""
    for sim in built.sims.values():
        sim.firmware = "1.16-1.04"
    if notes is not None:
        monkeypatch.setattr(
            Keithley2230, "connection_notes", lambda self, identity: list(notes)
        )


@pytest.fixture
async def unchecked(example_config, session, clock, monkeypatch):
    """The example bench on ``unchecked_firmware``, started, so start-up has
    identified its supply and the connection's notes wait for the first result."""
    built = App(
        example_config,
        simulate=True,
        sims={"supply": sim_on(clock)},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    unchecked_firmware(monkeypatch, built)
    async with running(built, session):
        await settle(built)
        yield built


async def test_bench_status_delivers_pending_connection_notes(unchecked, session):
    """bench_status reads cached state, with no worker item: it takes each unit's
    pending notes itself, labelled with the unit."""
    async with Client(server=build_server(unchecked), mode="legacy") as c:
        first = await c.call_tool("bench_status")
        second = await c.call_tool("bench_status")
        status = await c.call_tool("supply_status")
    assert first.structured_content["notes"] == FIRST_NOTES
    assert second.structured_content["notes"] == []
    assert not status.is_error, text(status)
    later = status.structured_content["notes"]
    assert not {UNTESTED_2230, *STAND_INS} & set(later)
    # The notice stands, in the unit's notices, for as long as its identity does.
    for result in (first, second):
        assert UNTESTED_2230 in unit_status(result)["notices"]
    assert power_on_notices(unit_status(second)["notices"]) == []


async def test_a_compact_bench_status_summary_keeps_the_connection_notes(
    example_config, clock, session, monkeypatch
):
    """With the driver's own note for each connection, the Output Recall note."""
    built = App(
        example_config,
        simulate=True,
        sims={"supply": sim_on(clock)},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    unchecked_firmware(monkeypatch, built, None)
    async with running(built, session):
        await settle(built)
        async with Client(server=build_server(built), mode="legacy") as c:
            status = await c.call_tool("bench_status")
    full = BenchStatus.model_validate(status.structured_content)
    assert len(full.model_dump_json()) > SUMMARY_MAX  # so the summary is compact
    summary = json.loads(text(status))
    assert list(summary) == [*COMPACT_ORDER, "unit_identities"]
    assert summary["notes"] == [f"supply: {UNTESTED_2230}", f"supply: {RECALL_NOTE}"]
    notices = summary["unit_notices"]["supply"]
    assert notices == unit_status(status)["notices"]  # as text, since they fit
    assert UNTESTED_2230 in notices


async def test_a_first_bench_status_on_two_untested_supplies_keeps_what_matters(
    tmp_path, clock, session, monkeypatch
):
    """Two supplies of the family, both on firmware the bench didn't check, each
    with the Output Recall note: the first bench_status's summary is whole JSON,
    with every unit's bounded fields, the incomplete operations, the grants and the
    leases ahead of the notes, and each note text once, naming every unit with it."""
    built = two_supplies(tmp_path, clock)
    unchecked_firmware(monkeypatch, built, None)
    async with running(built, session):
        await settle(built)
        async with Client(server=build_server(built), mode="legacy") as c:
            # bench_reserve isn't a unit's result, so it takes no connection notes.
            reserved = await c.call_tool(
                "bench_reserve",
                {
                    "instruments": ["psa"],
                    "minutes": 10,
                    "purpose": "test",
                    "label": "A",
                },
            )
            assert not reserved.is_error, text(reserved)
            # The grant is made directly: bench_arm's result would carry psa's.
            generation = await built.workers["psa"].ensure_identified()
            built.arming.grant(
                session.token,
                session.label,
                {"psa": {"CH1": ChannelLimit(volts=5.0, amps=0.5)}},
                10,
                {"psa": generation},
            )
            status = await c.call_tool("bench_status")
    full = BenchStatus.model_validate(status.structured_content)
    assert len(full.model_dump_json()) > SUMMARY_MAX  # so the summary is compact
    summary_text = text(status)
    summary = json.loads(summary_text)  # whole, not cut
    assert list(summary) == [*COMPACT_ORDER, "unit_identities"]
    assert [u["name"] for u in summary["units"]] == ["psa", "psb"]
    for unit in summary["units"]:
        assert (unit["health"], unit["outputs"]) == ("ok", LAST_OFF)
        assert unit["panel_handed_back_since_read"] is True
        assert unit["observed_at"] is not None
    assert summary["incomplete"] == []
    assert [g["session_id"] for g in summary["grants"]] == [session.public_id]
    assert [lease["unit"] for lease in summary["leases"]] == ["psa"]
    assert summary["notes"] == [
        f"psa and psb: {UNTESTED_2230}",
        f"psa and psb: {RECALL_NOTE}",
    ]
    assert summary_text.count(RECALL_NOTE) == 1
    assert full.notes == summary["notes"]  # collapsed in the result itself too
    for name in ("psa", "psb"):
        assert UNTESTED_2230 in unit_status(status, name)["notices"]


# The Output Recall note, once per connection on every unit of the family (the
# 2220/2230 design, §10)

# A first call of each kind, and its arguments.
FIRST_CALLS = {
    "bench_status": {},
    "supply_status": {},
    "supply_configure": {"channels": {"CH1": {"volts": 1.0, "amps": 0.2}}},
    "supply_output_off": {},
    "supply_preview_output_on": {"channels": ["CH1"]},
    "bench_safe": {},
}
CONFIGURE_CH1 = FIRST_CALLS["supply_configure"]


def recall_bench(example_config, unit_config, clock, layout: str) -> App:
    """The example bench with one simulated supply on ``layout``: the bench-checked
    2230-30-1 on 1.15-1.03, or a 2220-30-1 on firmware the bench didn't check."""
    config, sim = example_config, sim_on(clock)
    if layout == "2220":
        unit = unit_config(limits=LIMITS_2220, wiring=WIRING_2220)
        config = config.model_copy(update={"units": {"supply": unit}})
        sim = Sim2230(
            loads={"CH1": 10.0},
            clock=clock.monotonic,
            model="2220-30-1",
            firmware="1.01-1.20",
        )
        set_up(sim)
    return App(
        config,
        simulate=True,
        sims={"supply": sim},
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
        hand_back_poll_s=None,
    )


@pytest.mark.parametrize("layout", ["2230", "2220"])
@pytest.mark.parametrize("route", ["prompt", "arming"])
async def test_approved_on_after_panel_turn_on(
    layout, route, example_config, unit_config, clock, session, monkeypatch
):
    """The panel wins the race after commit. The approved ON has no edge."""
    built = recall_bench(example_config, unit_config, clock, layout)
    sim = built.sims["supply"]
    handle = sim.handle

    def panel_first(message):
        if message.strip() == b"OUTPUT ON":
            sim.panel_press_output()
        handle(message)

    async with running(built, session):
        await settle(built)
        async with Client(server=build_server(built), mode="legacy") as c:
            await configure_ch1(c)
            if route == "arming":
                await arm(c)
            monkeypatch.setattr(sim, "handle", panel_first)
            if route == "arming":
                on = await c.call_tool(
                    "bench_armed_call", armed("supply_output_on", on_args())
                )
            else:
                on = await c.call_tool("supply_output_on", on_args())
            assert not on.is_error, text(on)
            assert sim.received.count("OUTPUT ON") == 1
            assert sim.live() == {"CH1"}
            assert [
                (t.origin, t.field)
                for t in sim.transitions
                if t.new and t.field in ("master", "live")
            ] == [("panel", "master"), ("panel", "live")]
            safe = await c.call_tool("bench_safe")
            assert safe_report(safe)["outputs"] == dict.fromkeys(
                (*sim.channels, "V1+V2", "I1+I2"), "off"
            )
            assert safe.structured_content["all_off"] is True
            assert not sim.master and sim.live() == set()


def supply_notes(result, tool: str) -> list[str]:
    """The notes ``result`` gives for the supply: bench_status labels each pending
    note with its unit, and bench_safe gives each unit's in its report."""
    if tool == "bench_status":
        notes = result.structured_content["notes"]
        assert all(note.startswith("supply: ") for note in notes), notes
        return [note.removeprefix("supply: ") for note in notes]
    if tool == "bench_safe":
        return safe_report(result)["notes"]
    assert not result.is_error, text(result)
    return result.structured_content["notes"]


@pytest.mark.parametrize("first", sorted(FIRST_CALLS))
@pytest.mark.parametrize("layout", ["2230", "2220"])
async def test_the_output_recall_note_comes_once_per_connection(
    layout, first, example_config, unit_config, clock, session
):
    """In the first result delivered on each connection, whatever the tool, on
    either layout and on the bench-checked unit too: after start-up, after a
    replug, and after a power cycle while held, which takes the panel back, so its
    reconnect only reads. Never twice on one connection: not in the second result,
    and not again when a reclaim re-runs the set-up on the same connection."""
    built = recall_bench(example_config, unit_config, clock, layout)
    sim = built.sims["supply"]
    leading = [UNTESTED_2220] if layout == "2220" else []
    leading.append(RECALL_NOTE)
    async with running(built, session):
        await settle(built)
        worker = built.workers["supply"]
        async with Client(server=build_server(built), mode="legacy") as c:
            # Start-up: the first result, whichever tool it is.
            result = await c.call_tool(first, FIRST_CALLS[first])
            if first in ("supply_output_off", "bench_safe"):
                check_stop(sim, result, first)
            notes = supply_notes(result, first)
            assert notes[: len(leading)] == leading, notes
            assert notes.count(RECALL_NOTE) == 1
            for tool in ("supply_status", "bench_status"):
                later = await c.call_tool(tool)
                assert RECALL_NOTE not in supply_notes(later, tool)
            # A replug: a new connection, so the next result carries it again.
            generation = worker.state.generation
            sim.gone = True
            sim.gone = False
            replugged = await c.call_tool("supply_status")
            assert worker.state.generation == generation + 1
            notes = supply_notes(replugged, "supply_status")
            assert notes[: len(leading)] == leading, notes
            assert notes.count(RECALL_NOTE) == 1
            # A takeover and a reclaim on the same connection queue nothing again.
            generation = worker.state.generation
            held = await c.call_tool("supply_configure", CONFIGURE_CH1)
            assert RECALL_NOTE not in supply_notes(held, "supply_configure")
            assert sim.remote and worker.state.remote == "held"
            sim.press_menu()
            refused = await c.call_tool("supply_configure", CONFIGURE_CH1)
            assert refused.is_error and text(refused).startswith(TAKEN_BACK)
            assert RECALL_NOTE not in text(refused)
            reclaimed = await c.call_tool("bench_reclaim", {"instruments": ["supply"]})
            assert not reclaimed.is_error, text(reclaimed)
            for tool in ("supply_configure", "supply_status", "bench_status"):
                result = await c.call_tool(tool, FIRST_CALLS[tool])
                assert RECALL_NOTE not in supply_notes(result, tool)
            assert worker.state.generation == generation
            # A power cycle while held: the panel is the user's again, and the
            # reconnect only reads; its first result carries the note.
            assert sim.remote and worker.state.remote == "held"
            clock.sleep(SAVE_DELAY_S + 0.5)  # the settings saved: not the point here
            sim.power_cycle()
            cycled = await c.call_tool("supply_status")
            assert worker.state.generation == generation + 1
            notes = supply_notes(cycled, "supply_status")
            assert notes[: len(leading)] == leading, notes
            assert notes.count(RECALL_NOTE) == 1
            assert not sim.remote and built.leases.taken_back("supply") is not None
            after = await c.call_tool("bench_status")
            assert RECALL_NOTE not in supply_notes(after, "bench_status")


@pytest.mark.parametrize("layout", ["2230", "2220"])
async def test_the_output_recall_note_is_never_a_standing_notice(
    layout, example_config, unit_config, clock, session
):
    """The note goes only in a connection's first result: never among the unit's
    standing notices (ruling R45, which the oracle's rule 6 checks), through
    start-up, a replug, and a power cycle that Output Recall brings an output back
    on from, which the unit reports found on."""
    built = recall_bench(example_config, unit_config, clock, layout)
    sim = built.sims["supply"]

    def standing() -> list[str]:
        return power_on_notices(built.workers["supply"].state.notices)

    async with running(built, session):
        await settle(built)
        assert standing() == []
        async with Client(server=build_server(built), mode="legacy") as c:
            first = await c.call_tool("supply_status")
            assert RECALL_NOTE in first.structured_content["notes"]
            assert power_on_notices(first.structured_content["notices"]) == []
            assert standing() == []
            sim.gone = True
            sim.gone = False
            await c.call_tool("bench_status")
            assert standing() == []
            sim.output_recall = True
            panel_on(sim, "CH1")
            clock.sleep(SAVE_DELAY_S + 0.5)
            sim.power_cycle()
            assert sim.live() == {"CH1"}
            status = await c.call_tool("supply_status")
            assert RECALL_NOTE in status.structured_content["notes"]
            assert power_on_notices(status.structured_content["notices"]) == []
            assert standing() == []
            bench = await c.call_tool("bench_status")
            shown = unit_status(bench)
            assert shown["found_on"] == ["CH1"]
            assert power_on_notices(shown["notices"]) == []
            off = await c.call_tool("supply_output_off", {})
            check_stop(sim, off)
            assert not off.is_error, text(off)
    assert standing() == []


def unit_status_of(name: str, notices: list[str]) -> UnitStatus:
    """A healthy unit with every output off, and ``notices``."""
    return UnitStatus(
        name=name,
        driver="keithley2230",
        model="2230-30-1",
        firmware="1.15-1.03",
        connected=True,
        health=Health.OK,
        health_reason="identified at start-up",
        health_since=None,
        generation=1,
        busy=None,
        busy_since=None,
        queued=0,
        snapshot=None,
        observed_at=None,
        outputs=ALL_OFF,
        found_on=[],
        notices=notices,
        limits={},
        lease=None,
        remote="local",
        remote_since=None,
    )


def bench_status_of(units: list[UnitStatus], notes: list[str]) -> BenchStatus:
    return BenchStatus(
        now=0.0,
        units=units,
        leases=[],
        grants=[],
        incomplete=[],
        recent_operations=[],
        last_approvals={},
        journal_diagnostics=[],
        notices=[],
        notes=notes,
    )


@pytest.mark.parametrize(
    "outputs",
    [
        ALL_UNKNOWN,
        {"CH1": "on", "CH2": "off", "CH3": "unknown"},
        ALL_OFF,  # the control: a real off stays off
    ],
)
@pytest.mark.parametrize("compact", [False, True])
def test_bench_status_text_shows_each_output_as_read(outputs, compact):
    """The text sent beside bench_status, in its full form and in the compact one
    a long report falls back to, shows each output exactly as read: an unknown is
    never shown as off, or in any other spelling."""
    unit = unit_status_of("supply", [])
    unit.outputs = dict(outputs)
    report = bench_status_of([unit], [])
    if compact:
        report.journal_diagnostics = ["x" * 3000]  # too long for the full form
    shown = json.loads(report.summary())
    assert shown["journal_diagnostics"] == (1 if compact else [])
    assert shown["units"][0]["outputs"] == outputs


def read(enabled, output, live) -> dict:
    """One channel's snapshot entry: its readings (None: unreadable) and verdict."""
    return {"enabled": enabled, "channel_output": output, "live": live}


UNREAD = dict.fromkeys(("volts_set", "amps_set", "enabled", "channel_output"))


# Snapshots as the driver stores them, each with every output as the spec reads
# it, written out: on only with the master, enable and channel output all read on;
# off only with the channel output read off and the others read; else unknown.
SNAPSHOT_OUTPUTS = {
    "master off, CH2's output unreadable": (
        {
            "master": False,
            "channels": {
                "CH1": read(False, False, "off"),
                "CH2": read(False, None, "unknown"),
                "CH3": read(False, False, "off"),
            },
        },
        {"CH1": "off", "CH2": "unknown", "CH3": "off"}
        | {"V1+V2": "unknown", "I1+I2": "unknown"},
    ),
    "partly unread: CH2 unread whole, CH3 missing": (
        {
            "master": False,
            "channels": {
                "CH1": read(False, False, "off"),
                "CH2": {**UNREAD, "live": "unknown"},
            },
        },
        {"CH1": "off", "CH2": "unknown", "CH3": "unknown"}
        | {"V1+V2": "unknown", "I1+I2": "unknown"},
    ),
    "garbled entries": (
        {
            "master": False,
            "channels": {"CH1": "garbled", "CH2": {"live": "OFF"}, "CH3": {}},
        },
        ALL_UNKNOWN,
    ),
    "garbled channels": ({"master": False, "channels": "garbled"}, ALL_UNKNOWN),
    "master unreadable": (
        {
            "master": None,
            "channels": {ch: read(False, False, "unknown") for ch in ALL_OFF},
        },
        ALL_UNKNOWN,
    ),
    "the control: on, off, and a timed-out off": (
        {
            "master": True,
            "channels": {
                "CH1": read(True, True, "on"),
                "CH2": read(False, False, "off"),
                "CH3": read(True, False, "off"),  # bench 2026-12-11 17:50Z
            },
        },
        {
            "CH1": "on",
            "CH2": "off",
            "CH3": "off",
            "V1+V2": "unknown",
            "I1+I2": "unknown",
        },
    ),
    "the control: all read off": (
        {
            "master": False,
            "channels": {ch: read(False, False, "off") for ch in ALL_OFF},
        },
        ALL_OFF,
    ),
    "no snapshot": (None, ALL_UNKNOWN),
}


@pytest.mark.parametrize(
    "snapshot,outputs", SNAPSHOT_OUTPUTS.values(), ids=SNAPSHOT_OUTPUTS
)
@pytest.mark.parametrize("compact", [False, True])
async def test_bench_status_shows_a_snapshots_outputs_as_read(
    app, snapshot, outputs, compact
):
    """Through production, from the unit's stored snapshot (``_unit_status``) to
    the text (``BenchStatus.summary``), full and compact: each output as the
    spec reads it, so an unreadable reading, a missing or garbled entry, or an
    unread master is unknown, never off."""
    state = app.workers["supply"].state
    state.snapshot = snapshot
    unit = _unit_status(app, "supply", {}, None)
    assert unit.outputs == outputs
    report = bench_status_of([unit], [])
    if compact:
        report.journal_diagnostics = ["x" * SUMMARY_MAX]  # too long for the full form
    shown = json.loads(report.summary())
    assert shown["journal_diagnostics"] == (1 if compact else [])
    assert shown["units"][0]["outputs"] == outputs


def test_a_compact_bench_status_gives_notice_counts_before_dropping_notes():
    """Unit notices too long to show as text become counts; the notes stay whole.
    Only notes too long even then are cut, after everything else that matters."""
    long_notices = [f"notice {n}: " + "x" * 400 for n in range(3)]
    units = [unit_status_of(name, long_notices) for name in ("psa", "psb")]
    units[1].outputs = ALL_OFF | {"CH1": "last_read_on"}
    notes = ["psa and psb: a note for the connection"]
    summary = json.loads(bench_status_of(units, notes).summary())
    assert list(summary) == [*COMPACT_ORDER, "unit_identities"]
    assert [u["name"] for u in summary["units"]] == ["psb", "psa"]  # it's on
    assert summary["unit_notices"] == {"psa": 3, "psb": 3}
    assert summary["notes"] == notes
    cut = bench_status_of(units, ["psa: " + "y" * 2500]).summary()
    assert len(cut) == SUMMARY_MAX and cut.endswith("…")
    head, _, _ = cut.partition('"notes":')
    for key in ("units", "incomplete", "grants", "leases", "journal_diagnostics"):
        assert f'"{key}":' in head
    assert all(f'"name":"{name}"' in head for name in ("psa", "psb"))


def test_a_compact_bench_safe_summary_keeps_every_units_outputs_first():
    """However many units carry notes, all_off and every unit's outputs come before
    them, and a note text several units carry appears once, naming them all."""
    names = ["psa", "psb", "psc", "psd", "pse"]
    reports = {
        name: SafeReport(
            unit=name,
            outputs=ALL_OFF,
            notes=[UNTESTED_2230, RECALL_NOTE, f"{name}'s own note: " + "x" * 300],
        )
        for name in names
    }
    summary = BenchSafeResult(all_off=True, units=reports).summary()
    assert len(summary) == SUMMARY_MAX  # cut, in its notes
    shared = json.dumps(
        [f"psa, psb, psc, psd and pse: {UNTESTED_2230}"], ensure_ascii=False
    )[:-1]
    head = json.dumps(
        {"all_off": True, "outputs": {name: ALL_OFF for name in names}},
        ensure_ascii=False,
        separators=(",", ":"),
    )[:-1]
    assert summary.startswith(f'{head},"notes":{shared}')
    # Fewer, it's whole: each shared text once, then each unit's own.
    two = {name: reports[name] for name in ("psa", "psb")}
    two["psa"] = two["psa"].model_copy(update={"details": {"error": "z" * 2500}})
    shown = json.loads(BenchSafeResult(all_off=True, units=two).summary())
    assert list(shown) == ["all_off", "outputs", "notes", "more"]
    assert shown["notes"] == [
        f"psa and psb: {UNTESTED_2230}",
        f"psa and psb: {RECALL_NOTE}",
        f"psa: {reports['psa'].notes[2]}",
        f"psb: {reports['psb'].notes[2]}",
    ]


async def test_a_compact_bench_safe_summary_keeps_the_connection_notes(
    tmp_path, clock, session, monkeypatch
):
    """A first bench_safe is too long for its full summary when a unit couldn't be
    reached, whose report carries the fault's details: the compact one keeps each
    unit's notes, labelled with the unit, the connection's one-time notes among
    them: the driver's own, the Output Recall note."""
    built = two_supplies(tmp_path, clock)
    unchecked_firmware(monkeypatch, built, None)
    psa = built.sims["psa"]
    async with running(built, session):
        await settle(built)
        psa.gone = True
        try:
            async with Client(server=build_server(built), mode="legacy") as c:
                safe = await c.call_tool("bench_safe")
        finally:
            psa.gone = False
        # psa's went with its connection, which closed as it was found gone.
        assert built.workers["psa"].take_connection_notes() == []
    assert safe_report(safe, "psb")["notes"][:2] == [UNTESTED_2230, RECALL_NOTE]
    assert safe_report(safe, "psa")["outputs"] == ALL_UNKNOWN
    check_off(built.sims["psb"], safe_report(safe, "psb")["outputs"])
    full = BenchSafeResult.model_validate(safe.structured_content)
    assert len(full.model_dump_json()) > SUMMARY_MAX  # so the summary is compact
    summary = json.loads(text(safe))
    assert "more" in summary
    shown = summary["notes"]
    first = shown.index(f"psb: {UNTESTED_2230}")
    assert shown[first + 1] == f"psb: {RECALL_NOTE}"
    assert shown == [
        *(f"psa: {note}" for note in safe_report(safe, "psa")["notes"]),
        *(f"psb: {note}" for note in safe_report(safe, "psb")["notes"]),
    ]
    assert summary["all_off"] is False
    assert summary["outputs"] == {"psa": ALL_UNKNOWN, "psb": ALL_OFF}


@pytest.mark.usefixtures("set_live_enabled")
async def test_bench_status_fields(app, session):
    """Brief: every field bench_status lists, from cached state, with no instrument
    I/O."""
    sim = app.sims["supply"]
    async with Client(server=build_server(app), mode="legacy") as c:
        await turn_on_ch1(c)
        await arm(c)
        await c.call_tool(
            "bench_armed_call",
            armed(
                "supply_set_live",
                {
                    "channel": "CH1",
                    "volts": 4.0,
                    "expect_before": {"volts": 5.0, "amps": 0.2},
                    "timer_s": TIMER_S,
                },
            ),
        )
        mark = len(sim.received)
        result = await c.call_tool("bench_status", {"details": True})
        assert sim.received[mark:] == []  # cached state only
        safe = await c.call_tool("bench_safe")
        check_stop(sim, safe, "bench_safe")
    assert not result.is_error, text(result)
    status = result.structured_content
    BenchStatus.model_validate(status)
    unit = unit_status(result)
    worker = app.workers["supply"]
    assert unit["connected"] is True
    assert unit["health"] == "ok"
    assert unit["health_reason"] and unit["health_since"]
    assert unit["generation"] == worker.state.generation
    assert unit["busy"] is None and unit["busy_since"] is None and unit["queued"] == 0
    assert unit["snapshot"]["channels"]["CH1"]["live"] == "on"
    assert unit["observed_at"] == unit["snapshot"]["observed_at"]
    assert unit["outputs"] == {
        "CH1": "on",
        "CH2": "off",
        "CH3": "off",
        "V1+V2": "unknown",
        "I1+I2": "unknown",
    }
    assert unit["found_on"] == []  # this service turned it on
    assert unit["lease"]["holder_id"] == session.public_id  # automatic, after writes
    assert [lease["unit"] for lease in status["leases"]] == ["supply"]
    assert len(status["grants"]) == 1
    assert status["incomplete"] == []
    operations = status["recent_operations"]
    assert [op["route"] for op in operations] == ["prompt", "arming"]
    assert all(op["status"] == "done" for op in operations)
    # Per tool (Design 8): each tool's newest approved operation, by its name.
    assert [op["tool"] for op in operations] == ["supply_output_on", "supply_set_live"]
    assert {tool: op["op_id"] for tool, op in status["last_approvals"].items()} == {
        op["tool"]: op["op_id"] for op in operations
    }
    assert status["journal_diagnostics"] == []


async def test_bench_status_shows_the_newest_operations(app, session):
    """By default the newest three, any of the last ten that may have gone wrong, and
    the session's own newest, however old: a caller that lost its answer looks here
    for what its call did."""
    journal = app.journal
    ended = {1: "failed", 3: "failed", 5: "unknown"}
    other = new_session()
    for n in range(12):
        op_id = journal.new_op_id()
        journal.intent(
            op_id,
            session=(session if n == 0 else other).token,
            label=f"op {n}",
            unit="supply",
            generation=1,
            effect=Effect.ENERGIZE,
            route="prompt",
            grant_id=None,
            channels=["CH1"],
            values={"CH1": {"volts": 1.0, "amps": 0.1}},
            detail={},
        )
        journal.outcome(op_id, ended.get(n, "done"), {})
    async with Client(server=build_server(app), mode="legacy") as c:
        for arguments, shown in (
            ({}, [0, 3, 5, 9, 10, 11]),
            ({"details": True}, range(2, 12)),
        ):
            status = await c.call_tool("bench_status", arguments)
            operations = status.structured_content["recent_operations"]
            assert [op["label"] for op in operations] == [f"op {n}" for n in shown]
            assert ("last_approvals" in status.structured_content) is bool(arguments)


async def test_last_approvals_keys_an_unrecorded_tool_apart(app, session):
    """An intent journaled before intents recorded the tool (no ``tool``) is shown
    under "tool not recorded", never under another tool's name; an unapproved
    route isn't an approval."""
    journal = app.journal
    ids = {}
    for name, tool, route in (
        ("old", None, "prompt"),
        ("on", "supply_output_on", "prompt"),
        ("armed", "supply_set_live", "arming"),
        ("safe", "bench_safe", "safe"),
    ):
        ids[name] = journal.new_op_id()
        journal.intent(
            ids[name],
            session=session.token,
            label="session A",
            unit="supply",
            generation=1,
            effect=Effect.ENERGIZE,
            route=route,
            grant_id=None,
            channels=["CH1"],
            values={},
            detail={},
            **({} if tool is None else {"tool": tool}),
        )
    async with Client(server=build_server(app), mode="legacy") as c:
        status = await c.call_tool("bench_status", {"details": True})
    approvals = status.structured_content["last_approvals"]
    assert {tool: op["op_id"] for tool, op in approvals.items()} == {
        "tool not recorded": ids["old"],
        "supply_output_on": ids["on"],
        "supply_set_live": ids["armed"],
    }


async def test_incomplete_intent_and_found_on_reported_at_start(
    tmp_path, clock, session
):
    """Brief and Design 5.2: an intent a previous run left without an outcome, and
    CH1 left on in the supply (its simulator's state file), are reported by a new
    App; nothing is replayed, and bench_status sends nothing to the instrument."""
    config = example(tmp_path)
    journal = Journal(tmp_path)
    op_id = journal.new_op_id()
    journal.intent(
        op_id,
        session="old-token",
        label="earlier run",
        unit="supply",
        generation=1,
        effect=Effect.ENERGIZE,
        route="prompt",
        grant_id=None,
        channels=["CH1"],
        values={"CH1": {"volts": 5.0, "amps": 0.2}},
        detail={},
    )
    state_file = tmp_path / "sims" / "supply.json"
    state_file.parent.mkdir()
    before = Sim2230(loads={"CH1": 10.0}, clock=clock.monotonic, state_file=state_file)
    before.panel_set("CH1", volts=5, amps=0.2)
    panel_on(before, "CH1")
    # The new process's simulator, from the state the old one left.
    sim = Sim2230(loads={"CH1": 10.0}, clock=clock.monotonic, state_file=state_file)
    assert sim.live() == {"CH1"} and sim.received == []
    built = App(
        config,
        simulate=True,
        sims={"supply": sim},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    async with running(built, session):
        await settle(built)
        mark = len(sim.received)
        async with Client(server=build_server(built), mode="legacy") as c:
            status = await c.call_tool("bench_status")
        assert sim.received[mark:] == []
    out = status.structured_content
    [incomplete] = out["incomplete"]
    assert incomplete["op_id"] == op_id
    assert incomplete["unit"] == "supply"
    assert incomplete["effect"] == "ENERGIZE"
    assert incomplete["wall_time"] > 0
    assert incomplete["from_earlier_run"] is True
    assert incomplete["session_id"] == public_id("old-token")
    unit = unit_status(status)
    assert unit["outputs"]["CH1"] == "last_read_on"
    assert unit["found_on"] == ["CH1"]
    # Nothing was replayed: initialization read the supply and installed the caps
    # of the channels that were off, and changed nothing that delivers energy but
    # CH3's setpoint, which its 0 V cap lowered from 1 V (bench 2026-12-15).
    assert "OUTPUT ON" not in sim.received
    energy = ("master", "enabled", "live", "volts", "amps", "timer_on", "timer_delay")
    assert [
        (t.channel, t.field, t.old, t.new)
        for t in sim.transitions
        if t.origin == "server" and t.field in energy
    ] == [("CH3", "volts", 1.0, 0.0)]
    assert sim.live() == {"CH1"}


@pytest.mark.parametrize("mode", ONE_ERA)
async def test_status_shows_no_tokens(mode, app, session):
    """Brief and ruling R43: public IDs and labels, never a token, in bench_status,
    bench_log and every bench tool's result."""
    other = new_session("session B")
    await open_connection(app, other)
    await app.lease_call(
        app.leases.reserve, ["supply"], other.token, other.label, 10.0, "theirs"
    )
    await app.lease_call(app.leases.release, ["supply"], other.token)
    results = {}
    async with Client(server=build_server(app), mode=mode) as c:
        await configure_ch1(c)
        results["arm"] = await c.call_tool(
            "bench_arm", {"envelope": CH1_GRANT, "minutes": 10, "label": "g"}
        )
        results["armed"] = await c.call_tool(
            "bench_armed_call", armed("supply_output_on", on_args())
        )
        results["reserve"] = await c.call_tool(
            "bench_reserve",
            {"instruments": ["supply"], "minutes": 10, "purpose": "p", "label": "l"},
        )
        results["status"] = await c.call_tool("bench_status")
        results["log"] = await c.call_tool("bench_log", {"limit": 500})
        results["safe"] = await c.call_tool("bench_safe")
        check_stop(app.sims["supply"], results["safe"], "bench_safe")
        results["release"] = await c.call_tool(
            "bench_release", {"instruments": ["supply"]}
        )
    for name, result in results.items():
        assert not result.is_error, (name, text(result))
        shown = json.dumps(result.model_dump(mode="json"))
        for token in (session.token, other.token):
            assert token not in shown, name
    status = results["status"].structured_content
    assert status["grants"][0]["session_id"] == session.public_id
    assert status["recent_operations"][0]["session_id"] == session.public_id


async def test_bench_status_reports_a_journal_it_cant_read(app, session, monkeypatch):
    """A journal that can't be read is a diagnostic: bench_status still answers,
    with the intents read at start."""

    def unreadable(**kwargs):
        raise JournalError("intents.jsonl: can't read it: I/O error")

    monkeypatch.setattr(app.journal, "operations", unreadable)
    async with Client(server=build_server(app), mode="legacy") as c:
        status = await c.call_tool("bench_status")
    assert not status.is_error, text(status)
    out = status.structured_content
    assert any("I/O error" in line for line in out["journal_diagnostics"])
    assert unit_status(status)["health"] == "ok"
    assert out["recent_operations"] == []


def test_bench_status_summary_is_bounded():
    notices = ["a standing notice"]
    status = BenchStatus(
        now=0.0,
        units=[unit_status_of("supply", notices)],
        leases=[],
        grants=[],
        incomplete=[],
        recent_operations=[],
        last_approvals={},
        journal_diagnostics=["x" * 3000],
        notices=[],
    )
    summary = status.summary()
    assert len(summary) <= SUMMARY_MAX
    shown = json.loads(summary)
    assert shown["journal_diagnostics"] == 1
    assert shown["units"][0]["outputs"] == ALL_OFF
    assert shown["unit_identities"]["supply"] == {
        "model": "2230-30-1",
        "firmware": "1.15-1.03",
    }
    # Add enough note text that the compact form with identities no longer fits.
    status.notes = ["y" * (SUMMARY_MAX - len(summary) + 1)]
    summary = status.summary()
    assert len(summary) <= SUMMARY_MAX
    shown = json.loads(summary)
    assert list(shown) == COMPACT_ORDER
    assert shown["notes"] == status.notes
    assert shown["unit_notices"]["supply"] == notices
    assert shown["units"][0]["outputs"] == ALL_OFF


def test_bench_safe_summary_shows_unknown_as_unknown():
    report = SafeReport(unit="supply", outputs={"CH1": "off", "CH2": "unknown"})
    result = BenchSafeResult(all_off=False, units={"supply": report})
    shown = json.loads(result.summary())
    assert shown["all_off"] is False
    assert shown["units"]["supply"]["outputs"] == {"CH1": "off", "CH2": "unknown"}


async def test_status_pairs_health_with_the_snapshots_connection(app):
    """A reopen as health is read must invalidate the previous reading too."""
    state = app.workers["supply"].state
    unwatched = type(state)
    reader = threading.get_ident()
    old = state.generation
    health = state.health
    state.snapshot = {"channels": {"CH1": {"live": "off"}}}

    class OnHealthRead(unwatched):
        def __getattribute__(self, name):
            if name == "health" and threading.get_ident() == reader:
                self.snapshot = None
                self.generation = old + 1
                self.health = Health.INITIALIZING
            return super().__getattribute__(name)

    state.__class__ = OnHealthRead
    try:
        result = _unit_status(app, "supply", {}, None)
    finally:
        state.__class__ = unwatched
        state.health = health
        state.generation = old
    assert result.health is Health.INITIALIZING
    assert result.generation == old + 1 and result.snapshot is None
