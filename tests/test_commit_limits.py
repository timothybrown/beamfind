"""The commit gate's branch for raising limits (Setup Assistant stage 1, Task 8).

A raise drops protection, so it is ENERGIZE: it commits through
``SequenceContext.commit_limits``, whose checks are ``_commit_check``'s with
``App.authorize_limits`` in place of ``authorize``, before the intent and again
after it, around the tool's own re-read (``recheck``), which runs outside the item's
lock. Only Claude Code's prompt approves one: an arming grant never does, and a tool
that raises is declared ``armable=False``, so bench_armed_call never runs it.

The gate's tests run a stub sequence on a simulated App (each layout), with the
route forced on its item; the armable test runs a stub driver's marked tool through
the server.
"""

import os
import threading
from contextlib import asynccontextmanager

import anyio
import pytest
import test_server as srv
from conftest import LIMITS_2220, WIRING_2220, make_unit_config, set_up
from test_bench_tools import arm, armed, configure_ch1, on_args, panel_on
from test_server import call_as, connected, running, settle, text, wait_for

from beamfind.app import App
from beamfind.bench_tools import _armable, _armed_targets
from beamfind.config import BenchConfig
from beamfind.effects import MARKED_EFFECTS, Effect
from beamfind.instruments.base import (
    CallContext,
    ToolInput,
    ToolResult,
    ToolSpec,
    check_driver,
    tool,
)
from beamfind.instruments.keithley2230 import Keithley2230
from beamfind.sim.keithley2230 import Sim2230
from beamfind.transports.base import DeadlineExceeded
from beamfind.workers import (
    AFTER_INTENT,
    BENCH_FILE_FROZEN,
    CALLER_GONE,
    IDN_ENTRY,
    RAISE_NOT_APPLIED,
    Authority,
    Refused,
    _ItemState,
)

pytestmark = pytest.mark.anyio

session = srv.session
clock = srv.clock

LAYOUTS = ("2230", "2220")
MODELS = {"2230": "2230-30-1", "2220": "2220-30-1"}
# What the gate's refusals say (the App's and the worker's own words).
PROMPT_ONLY = "raising limits needs the user's approval in Claude Code's prompt"
NEVER_COMMITS = "a bench_safe sequence never commits"
STOP_RAN = "a stop ran after this call was made"
NOT_IN_FORCE = "isn't the limits in force"
NOT_EVERY_CHANNEL = (
    "a raise's before and after each name every channel with limits in the bench"
    " file, and no other"
)
ABOVE_RATING = "CH1.volts: 31 V is above CH1's rating, 30 V"
NEVER_ARMED = "supply_raise_stub is never run under an arming grant"


def unit_for(layout: str, driver: str = "keithley2230"):
    """The tests' supply on ``layout``, CH1's volts limit 5 V, its cap managed."""
    if layout == "2220":
        limits, wiring = dict(LIMITS_2220), WIRING_2220
    else:
        limits, wiring = dict(make_unit_config().limits), make_unit_config().wiring
    limits["CH1"] = {**limits["CH1"], "volts": 5.0}
    return make_unit_config(limits=limits, wiring=wiring, driver=driver)


@asynccontextmanager
async def started(tmp_path, session, clock, layout: str, driver="keithley2230"):
    config = BenchConfig(
        units={"supply": unit_for(layout, driver)}, state_dir=tmp_path / "state"
    )
    sim = Sim2230(loads={"CH1": 10.0}, clock=clock.monotonic, model=MODELS[layout])
    set_up(sim)
    built = App(
        config,
        simulate=True,
        sims={"supply": sim},
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
    )
    async with running(built, session):
        await settle(built)
        yield built


@pytest.fixture(params=LAYOUTS)
async def bench(request, tmp_path, session, clock):
    """A started bench with one supply of the parameter's layout."""
    async with started(tmp_path, session, clock, request.param) as built:
        yield built


def in_force(app: App) -> dict:
    """Every channel's policy in force, as the driver reads it."""
    driver = app.drivers["supply"]
    return {channel: driver.policy(channel) for channel in driver.unit.limits}


def changed(policies: dict, channel: str, **fields) -> dict:
    return {**policies, channel: {**policies[channel], **fields}}


def no_recheck(ctx):
    return lambda: None


async def attempt(
    app: App,
    session,
    before: dict,
    after: dict,
    *,
    route: str = "prompt",
    recheck=no_recheck,
):
    """Run a stub raise on the supply's worker, with ``route`` forced on its item:
    the op ID it committed, or what it raised. ``recheck(ctx)`` makes its re-read."""

    def sequence(ctx):
        return ctx.commit_limits(
            before, after, {"reason": "a test raise"}, recheck=recheck(ctx)
        )

    try:
        return await app.workers["supply"].submit(
            sequence,
            label="supply_limits_raise",
            authority=Authority(session.token, session.label, route),
            writes=True,
            deadline_s=5,
        )
    except Exception as e:  # noqa: BLE001 - the tests judge what it raised
        return e


def reread(ctx):
    """A raise's recheck in small: identity, then the master output, read again."""
    identity = ctx.unit.identity

    def recheck():
        ctx.query(IDN_ENTRY)
        if ctx.unit.identity != identity:
            return "the supply's identity changed"
        if ctx.query("output.state").strip() != "0":
            return "an output is on: turn it off, then raise"
        return None

    return recheck


def during_the_sync(app: App, monkeypatch, change) -> None:
    """Run ``change`` on the worker's thread once the intent is written and synced,
    before the gate goes on."""
    write = app.journal.intent

    def intent(*args, **kwargs):
        write(*args, **kwargs)
        change()

    monkeypatch.setattr(app.journal, "intent", intent)


def refused_after_intent(app: App, start: str = RAISE_NOT_APPLIED) -> dict:
    """The one operation, journaled failed by the gate after its intent, its reason
    starting ``start`` (a raise's, unless another commit's is given)."""
    [op] = app.journal.operations()
    assert op["status"] == "failed", op
    assert op["outcome_detail"]["reason"].startswith(start), op
    return op


# The route


async def test_raise_commit_needs_the_prompt_route(bench, session):
    """Only Claude Code's prompt approves a raise: an unmarked tool's call, an armed
    call and a bench_safe item are refused at the gate's first check, with nothing
    journaled and no recheck; the prompt journals one limits_raise intent, its
    before and after as JSON, ENERGIZE, with no final values."""
    before = in_force(bench)
    after = changed(before, "CH1", volts=12.0)
    expected = {"none": PROMPT_ONLY, "arming": PROMPT_ONLY, "safe": NEVER_COMMITS}
    rechecks: list[str] = []
    for route, words in expected.items():

        def counted(ctx, route=route):
            return lambda: rechecks.append(route)

        outcome = await attempt(
            bench, session, before, after, route=route, recheck=counted
        )
        assert isinstance(outcome, Refused) and words in outcome.reason, outcome
        assert bench.journal.operations() == []
    assert rechecks == []
    op_id = await attempt(bench, session, before, after, recheck=no_recheck)
    assert isinstance(op_id, str), op_id
    [op] = bench.journal.operations()
    assert op["op_id"] == op_id
    assert (op["route"], op["effect"], op["status"]) == ("prompt", "ENERGIZE", "done")
    assert op["values"] == {} and op["channels"] == sorted(after)
    detail = op["detail"]
    assert detail["kind"] == "limits_raise"
    assert detail["before"] == {ch: dict(p) for ch, p in before.items()}
    assert detail["after"] == {ch: dict(p) for ch, p in after.items()}
    assert detail["reason"] == "a test raise"


async def test_authorize_limits_refuses_every_route_but_the_prompt(bench, session):
    before = in_force(bench)
    after = changed(before, "CH1", volts=12.0)
    for route in ("none", "arming", "safe", "forged"):
        authority = Authority(session.token, session.label, route, grant_id="g")
        with pytest.raises(Refused, match=PROMPT_ONLY):
            bench.authorize_limits(authority, "supply", 1, before, after)
    prompt = Authority(session.token, session.label, "prompt")
    bench.authorize_limits(prompt, "supply", 1, before, after)


# What authorize_limits checks


async def test_raise_commit_checks_ratings_not_limits(bench, session):
    """CH1's limit is 5 V: a raise to 12 V passes, since only the rating bounds the
    policy proposed; 31 V is above CH1's 30 V rating, and is refused naming it."""
    before = in_force(bench)
    refused = await attempt(bench, session, before, changed(before, "CH1", volts=31.0))
    assert isinstance(refused, Refused) and ABOVE_RATING in refused.reason, refused
    assert bench.journal.operations() == []
    op_id = await attempt(bench, session, before, changed(before, "CH1", volts=12.0))
    assert isinstance(op_id, str), op_id
    [op] = bench.journal.operations()
    assert op["status"] == "done"


async def test_raise_commit_refuses_a_stale_before(bench, session):
    """``before`` must be the policy in force, compared as the values it loads to:
    CH1 at 12 V when the file says 5 V is refused; 5 written as an integer is 5.0."""
    policies = in_force(bench)
    stale = changed(policies, "CH1", volts=12.0)
    refused = await attempt(bench, session, stale, changed(stale, "CH1", volts=20.0))
    assert isinstance(refused, Refused) and NOT_IN_FORCE in refused.reason, refused
    assert "CH1" in refused.reason
    # A supply shows no signed range, so the message names the channel plainly.
    assert refused.reason.startswith(
        "supply CH1: before isn't the limits in force. Read supply_status again"
    ), refused.reason
    assert bench.journal.operations() == []
    as_written = changed(policies, "CH1", volts=5)
    op_id = await attempt(
        bench, session, as_written, changed(policies, "CH1", volts=12.0)
    )
    assert isinstance(op_id, str), op_id


async def test_stale_before_on_an_unchanged_channel_is_refused(bench, session):
    """CH2's before (and after) claim 1 A where the file says 0.1 A: a hidden raise
    of CH2 that classify can't see, and within CH2's 1.5 A rating, so only the
    comparison with the limits in force can refuse it. The gate must."""
    policies = in_force(bench)
    stale = changed(policies, "CH2", amps=1.0)
    outcome = await attempt(bench, session, stale, changed(stale, "CH1", volts=12.0))
    assert isinstance(outcome, Refused) and NOT_IN_FORCE in outcome.reason, outcome
    assert "CH2" in outcome.reason
    assert bench.journal.operations() == []


async def test_raise_commit_names_exactly_the_units_channels(bench, session):
    """Spec 7.2: before and after each name every channel with limits in the bench
    file and no other. One left out of either or both, or one the unit hasn't, is
    refused before anything is read or journaled, with its own text."""
    policies = in_force(bench)
    raised = changed(policies, "CH1", volts=12.0)
    names = ", ".join(sorted(policies))
    without_ch2 = {ch: p for ch, p in policies.items() if ch != "CH2"}
    extra = "CH3" if "CH3" not in policies else "CH4"
    for before, after in (
        (without_ch2, raised),
        (policies, {ch: p for ch, p in raised.items() if ch != "CH2"}),
        ({"CH1": policies["CH1"]}, {"CH1": raised["CH1"]}),
        ({}, {}),
        ({**policies, extra: policies["CH1"]}, {**raised, extra: policies["CH1"]}),
        (policies, {**raised, extra: policies["CH1"]}),
    ):
        refused = await attempt(bench, session, before, after)
        assert isinstance(refused, Refused) and NOT_EVERY_CHANNEL in refused.reason
        assert f"its channels are {names}" in refused.reason, refused
        assert bench.journal.operations() == []


async def test_raise_commit_refuses_a_lower_or_mix(bench, session):
    """A raise only loosens: a lower, a change that both lowers and raises, and one
    that changes nothing are each refused, with nothing journaled."""
    before = in_force(bench)
    lower = changed(before, "CH1", volts=3.0)
    mixed = changed(changed(before, "CH1", volts=12.0), "CH2", amps=0.05)
    for after, words in (
        (lower, "lowers"),
        (mixed, "split it into a lower and a raise"),
        (before, "nothing changes"),
    ):
        refused = await attempt(bench, session, before, after)
        assert isinstance(refused, Refused) and words in refused.reason, refused
    assert bench.journal.operations() == []


async def test_raise_commit_checks_the_whole_channel(bench, session):
    """``after`` is complete and checked whole: a managed cap needs a number for
    volts, and a field left out is never taken as false."""
    before = in_force(bench)
    capped_none = changed(before, "CH1", volts="none")
    refused = await attempt(bench, session, before, capped_none)
    assert isinstance(refused, Refused), refused
    assert "a cap needs a number for volts" in refused.reason
    for field in ("supply_volts_cap", "high_voltage_v"):
        partial = changed(before, "CH1", volts=12.0)
        del partial["CH1"][field]
        refused = await attempt(bench, session, before, partial)
        assert isinstance(refused, Refused), refused
        assert f"CH1.{field}: field required" in refused.reason
        assert bench.journal.operations() == []


# The recheck and the second check


async def test_recheck_runs_after_the_journal_outside_the_lock(
    bench, session, monkeypatch
):
    """The recheck runs once the intent's sync has finished (the journal's fsync
    seen to return), without the item's lock (a probe that doesn't wait takes it),
    and the reason it returns refuses the raise, journaled failed."""
    before = in_force(bench)
    fsync = os.fsync
    seen: list[str] = []

    def observed_fsync(fd):
        fsync(fd)
        seen.append("synced")

    monkeypatch.setattr("beamfind.journal.os.fsync", observed_fsync)

    def observing(ctx):
        def recheck():
            free = ctx._item.lock.acquire(blocking=False)
            if free:
                ctx._item.lock.release()
            seen.append(f"recheck, the item's lock {'free' if free else 'held'}")
            return "CH1 changed during the sync"

        return recheck

    outcome = await attempt(
        bench, session, before, changed(before, "CH1", volts=12.0), recheck=observing
    )
    # The intent's sync, the recheck, then the failed outcome's sync.
    assert seen == ["synced", "recheck, the item's lock free", "synced"], seen
    assert isinstance(outcome, Refused), outcome
    assert "CH1 changed during the sync" in outcome.reason
    op = refused_after_intent(bench)
    assert "CH1 changed during the sync" in op["outcome_detail"]["reason"]


async def test_a_recheck_that_sent_queries_never_says_nothing_was_sent(bench, session):
    """The recheck reads the supply, so a raise it refuses wasn't applied, but its
    queries were sent: the outcome says so, never "nothing was sent"."""
    sim = bench.sims["supply"]
    before = in_force(bench)
    mark = len(sim.received)

    def asking(ctx):
        def recheck():
            ctx.query(IDN_ENTRY)
            return "a test's refusal"

        return recheck

    outcome = await attempt(
        bench, session, before, changed(before, "CH1", volts=12.0), recheck=asking
    )
    assert isinstance(outcome, Refused), outcome
    assert "*IDN?" in sim.received[mark:]
    reason = refused_after_intent(bench)["outcome_detail"]["reason"]
    assert "the raise was never applied" in reason
    assert "nothing was sent" not in reason, reason


async def test_the_raise_commits_the_proposal_its_intent_synced(bench, session):
    """A proposal changed after the intent was written is refused: the gate checks
    and journals one copy of before and after, taken as it begins."""
    before = in_force(bench)
    after = changed(before, "CH1", volts=12.0)

    def changing(ctx):
        def recheck():
            after["CH1"]["volts"] = 24.0

        return recheck

    outcome = await attempt(bench, session, before, after, recheck=changing)
    op = refused_after_intent(bench)
    assert op["detail"]["after"]["CH1"]["volts"] == 12.0
    assert isinstance(outcome, Refused), outcome
    assert "changed after its intent was written" in outcome.reason


async def test_the_raise_refuses_a_flag_changed_to_an_equal_value_of_another_type(
    bench, session
):
    """Sol's re-review (Minor 2): a cap flag changed from True to 1 compares equal,
    but it isn't the proposal the intent synced, so the raise is refused."""
    before = in_force(bench)
    after = changed(before, "CH1", volts=12.0)
    assert after["CH1"]["supply_volts_cap"] is True

    def changing(ctx):
        def recheck():
            after["CH1"]["supply_volts_cap"] = 1

        return recheck

    outcome = await attempt(bench, session, before, after, recheck=changing)
    op = refused_after_intent(bench)
    assert op["detail"]["after"]["CH1"]["supply_volts_cap"] is True
    assert isinstance(outcome, Refused), outcome
    assert "changed after its intent was written" in outcome.reason


async def test_bench_safe_during_the_recheck_refuses(bench, session):
    """bench_safe begins while the raise rereads: the gate's second check refuses
    it, journaled failed after its intent, and bench_safe runs after it."""
    worker = bench.workers["supply"]
    before = in_force(bench)
    reached, release = threading.Event(), threading.Event()

    def holding(ctx):
        def recheck():
            reached.set()
            release.wait(srv.WAIT_S)

        return recheck

    results: dict = {}

    async def run() -> None:
        results["raise"] = await attempt(
            bench, session, before, changed(before, "CH1", volts=12.0), recheck=holding
        )

    try:
        async with (
            connected(bench, "legacy", session) as c,
            anyio.create_task_group() as tg,
        ):
            tg.start_soon(run)
            await wait_for(reached.is_set)
            epoch = worker.state.safe_epoch
            tg.start_soon(call_as, session, c, "bench_safe", None, results, "safe")
            await wait_for(lambda: worker.state.safe_epoch > epoch)
            release.set()
    finally:
        release.set()
    outcome = results["raise"]
    assert isinstance(outcome, Refused) and STOP_RAN in outcome.reason, outcome
    op = refused_after_intent(bench)
    assert STOP_RAN in op["outcome_detail"]["reason"]
    assert not results["safe"].is_error, text(results["safe"])
    assert bench.sims["supply"].live() == set()


async def test_cancel_during_the_recheck_refuses(bench, session):
    """The caller goes away while the raise rereads: the gate's second check
    refuses, journaled failed after its intent; the raise never commits."""
    before = in_force(bench)
    reached, release = threading.Event(), threading.Event()
    items = []

    def holding(ctx):
        def recheck():
            items.append(ctx._item)
            reached.set()
            release.wait(srv.WAIT_S)

        return recheck

    async def run() -> None:
        await attempt(
            bench, session, before, changed(before, "CH1", volts=12.0), recheck=holding
        )

    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(run)
            await wait_for(reached.is_set)
            tg.cancel_scope.cancel()
        [item] = items
        assert item.state is _ItemState.CANCELLED
    finally:
        release.set()
    await settle(bench)
    op = refused_after_intent(bench)
    assert CALLER_GONE in op["outcome_detail"]["reason"]
    assert item.op_id is None


async def test_identity_change_during_the_sync_refuses(bench, session, monkeypatch):
    """Another supply answers once the intent is written: the recheck's *IDN? is
    refused, and so is the raise, journaled failed after its intent."""
    sim = bench.sims["supply"]
    before = in_force(bench)
    during_the_sync(bench, monkeypatch, lambda: setattr(sim, "serial", "7654321"))
    try:
        outcome = await attempt(
            bench, session, before, changed(before, "CH1", volts=12.0), recheck=reread
        )
    finally:
        sim.serial = "1234567"
    assert isinstance(outcome, Exception) and "7654321" in str(outcome), outcome
    op = refused_after_intent(bench)
    assert "7654321" in op["outcome_detail"]["reason"]


async def test_off_change_during_the_sync_refuses(bench, session, monkeypatch):
    """An output turned on at the panel once the intent is written: the recheck
    reads it on, and its reason refuses the raise, journaled failed."""
    sim = bench.sims["supply"]
    before = in_force(bench)
    during_the_sync(bench, monkeypatch, lambda: panel_on(sim, "CH1"))
    outcome = await attempt(
        bench, session, before, changed(before, "CH1", volts=12.0), recheck=reread
    )
    assert isinstance(outcome, Refused), outcome
    assert "an output is on: turn it off, then raise" in outcome.reason
    op = refused_after_intent(bench)
    assert "turn it off, then raise" in op["outcome_detail"]["reason"]
    sim.panel_press_output()  # off again


async def test_a_freeze_during_the_sync_refuses(bench, session, monkeypatch):
    """Ruling F8: the gate runs every check _commit_check runs, the freeze's
    included, after the intent too."""

    def freeze() -> None:
        bench.frozen_reason = "a test's freeze"

    before = in_force(bench)
    during_the_sync(bench, monkeypatch, freeze)
    try:
        outcome = await attempt(
            bench, session, before, changed(before, "CH1", volts=12.0)
        )
    finally:
        bench.frozen_reason = None
    assert isinstance(outcome, Refused) and BENCH_FILE_FROZEN in outcome.reason
    refused_after_intent(bench)


async def test_a_new_connection_during_the_recheck_refuses(bench, session):
    """The second check is on the connection the first one checked: a generation
    that moved during the recheck refuses the raise."""
    worker = bench.workers["supply"]
    before = in_force(bench)

    def moving(ctx):
        def recheck():
            with worker._lock:
                worker.state.generation += 1

        return recheck

    generation = worker.state.generation
    try:
        outcome = await attempt(
            bench, session, before, changed(before, "CH1", volts=12.0), recheck=moving
        )
    finally:
        with worker._lock:
            worker.state.generation = generation
    assert isinstance(outcome, Refused), outcome
    assert "connection was replaced during this call" in outcome.reason
    refused_after_intent(bench)


async def test_a_recheck_that_finds_nothing_changed_lets_the_raise_commit(
    bench, session
):
    before = in_force(bench)
    op_id = await attempt(
        bench, session, before, changed(before, "CH1", volts=12.0), recheck=reread
    )
    assert isinstance(op_id, str), op_id
    [op] = bench.journal.operations()
    assert (op["op_id"], op["status"]) == (op_id, "done")


# The commit point: the last checks and the transition to COMMITTED, one step that
# begin_safe and the App's freeze serialize with.


def at_the_second_check(worker, name: str, then) -> None:
    """Run ``then()`` on the worker's thread just after the commit's second
    authorization (``name``: ``_authorize`` or ``_authorize_limits``), which comes
    after the second check's read of the epoch and before the item commits."""
    authorize = getattr(worker, name)
    calls = 0

    def authorize_then(*args, **kwargs):
        nonlocal calls
        authorize(*args, **kwargs)
        calls += 1
        if calls == 2:
            then()

    setattr(worker, name, authorize_then)


async def test_bench_safe_begun_at_the_commit_point_refuses_an_output_on(
    bench, session
):
    """bench_safe begins between the second check's read of the epoch and the
    commit: the commit point reads it again, in one step with the transition, so
    the prompted output_on is refused, its intent closed failed, and OUTPUT ON is
    never sent."""
    worker = bench.workers["supply"]
    sim = bench.sims["supply"]
    async with connected(bench, "legacy", session) as c:
        await configure_ch1(c)
        at_the_second_check(worker, "_authorize", worker.begin_safe)
        mark = len(sim.received)
        on = await c.call_tool("supply_output_on", on_args())
    said = text(on)
    assert STOP_RAN in said, said
    assert on.is_error
    assert "OUTPUT ON" not in sim.received[mark:]
    assert sim.live() == set()
    refused_after_intent(bench, AFTER_INTENT)


async def test_bench_safe_begun_at_the_commit_point_refuses_a_raise(bench, session):
    """The same window for a raise: refused, its intent closed failed, and nothing
    but the framing's reads reached the supply."""
    worker = bench.workers["supply"]
    sim = bench.sims["supply"]
    before = in_force(bench)
    at_the_second_check(worker, "_authorize_limits", worker.begin_safe)
    mark = len(sim.received)
    outcome = await attempt(bench, session, before, changed(before, "CH1", volts=12.0))
    said = outcome.reason if isinstance(outcome, Refused) else repr(outcome)
    assert STOP_RAN in said, said
    refused_after_intent(bench)
    assert not any("OUTP" in sent or "LIM" in sent for sent in sim.received[mark:])


async def test_bench_safe_during_an_armed_calls_second_check_wins(bench, session):
    """Sol's review (Task 8, Important): an armed output_on whose grant passed the
    second check, then a bench_safe that ends the grant and begins: the call is
    refused, and OUTPUT ON never reaches the supply."""
    worker = bench.workers["supply"]
    sim = bench.sims["supply"]
    reached, release = threading.Event(), threading.Event()

    def pause() -> None:
        reached.set()
        release.wait(srv.WAIT_S)

    results: dict = {}
    async with connected(bench, "legacy", session) as c:
        await configure_ch1(c)
        await arm(c)
        at_the_second_check(worker, "_authorize", pause)
        mark = len(sim.received)
        try:
            async with anyio.create_task_group() as tg:
                call = armed("supply_output_on", on_args())
                tg.start_soon(
                    call_as, session, c, "bench_armed_call", call, results, "on"
                )
                await wait_for(reached.is_set)
                epoch = worker.state.safe_epoch
                tg.start_soon(call_as, session, c, "bench_safe", None, results, "safe")
                await wait_for(lambda: worker.state.safe_epoch > epoch)
                assert bench.arming.active(session.token) is None
                release.set()
        finally:
            release.set()
    said = text(results["on"])
    assert results["on"].is_error and STOP_RAN in said, said
    assert "OUTPUT ON" not in sim.received[mark:]
    assert not results["safe"].is_error, text(results["safe"])
    assert sim.live() == set()
    refused_after_intent(bench, AFTER_INTENT)


async def test_bench_safe_begun_before_a_raise_commits_wins(bench, session):
    """Sol's review: a real bench_safe begins while the raise is in its second
    check: the raise is refused, and bench_safe turns the supply off after it."""
    worker = bench.workers["supply"]
    sim = bench.sims["supply"]
    before = in_force(bench)
    reached, release = threading.Event(), threading.Event()

    def pause() -> None:
        reached.set()
        release.wait(srv.WAIT_S)

    at_the_second_check(worker, "_authorize_limits", pause)
    panel_on(sim, "CH2")
    results: dict = {}

    async def run() -> None:
        results["raise"] = await attempt(
            bench, session, before, changed(before, "CH1", volts=12.0)
        )

    try:
        async with (
            connected(bench, "legacy", session) as c,
            anyio.create_task_group() as tg,
        ):
            tg.start_soon(run)
            await wait_for(reached.is_set)
            epoch = worker.state.safe_epoch
            tg.start_soon(call_as, session, c, "bench_safe", None, results, "safe")
            await wait_for(lambda: worker.state.safe_epoch > epoch)
            release.set()
    finally:
        release.set()
    outcome = results["raise"]
    assert isinstance(outcome, Refused) and STOP_RAN in outcome.reason, outcome
    refused_after_intent(bench)
    assert not results["safe"].is_error, text(results["safe"])
    assert sim.live() == set()


class HeldCommit:
    """A prompted or armed output_on on ``worker``, held just after its second
    check's authorize, before its commit point. ``let_go()``, called from inside
    bench_safe's own step, lets it go on and waits until it has sent OUTPUT ON or
    been refused, unless the unit's commit barrier is held then (by bench_safe,
    on this thread): then it waits only until the commit reaches its commit point,
    which waits for the barrier."""

    def __init__(self, worker, monkeypatch):
        self.worker = worker
        self.reached, self.release = threading.Event(), threading.Event()
        self.at_point, self.done = threading.Event(), threading.Event()
        point, refused = worker._commit_point, worker._refused_after_intent
        send = worker._transport.send

        def hold() -> None:
            self.reached.set()
            self.release.wait(srv.WAIT_S)

        def to_the_point(*args):
            self.at_point.set()
            return point(*args)

        def refusing(*args):
            try:
                return refused(*args)
            finally:
                self.done.set()

        def sending(command, deadline):
            result = send(command, deadline)
            if command == "OUTPUT ON":
                self.done.set()
            return result

        at_the_second_check(worker, "_authorize", hold)
        monkeypatch.setattr(worker, "_commit_point", to_the_point)
        monkeypatch.setattr(worker, "_refused_after_intent", refusing)
        monkeypatch.setattr(worker._transport, "send", sending)

    def let_go(self) -> None:
        self.release.set()
        self.at_point.wait(srv.WAIT_S)
        barrier = self.worker._lock
        if barrier.acquire(blocking=False):
            barrier.release()
            self.done.wait(srv.WAIT_S)


def when_the_epoch_moves(worker, then) -> None:
    """Call ``then()`` on bench_safe's thread just after ``worker``'s bench_safe
    epoch moves, however bench_safe moves it."""

    class Watched(type(worker.state)):
        @property
        def safe_epoch(self) -> int:
            return self.__dict__["safe_epoch"]

        @safe_epoch.setter
        def safe_epoch(self, value: int) -> None:
            self.__dict__["safe_epoch"] = value
            then()

    worker.state.__class__ = Watched


async def test_bench_safe_ends_the_grants_only_after_every_epoch_moved(
    bench, session, monkeypatch
):
    """Sol's re-review (Task 8, Important): an armed output_on held after its
    grant passed the second check is let go the moment bench_safe ends the grants.
    Every unit's epoch has moved by then, so the call is refused at its commit
    point and OUTPUT ON never reaches the supply."""
    worker = bench.workers["supply"]
    sim = bench.sims["supply"]
    held = HeldCommit(worker, monkeypatch)
    revoke_all = bench.arming.revoke_all
    epochs: list[int] = []

    def ending(reason: str) -> None:
        revoke_all(reason)
        epochs.append(worker.state.safe_epoch)
        held.let_go()

    results: dict = {}
    async with connected(bench, "legacy", session) as c:
        await configure_ch1(c)
        await arm(c)
        epoch = worker.state.safe_epoch
        monkeypatch.setattr(bench.arming, "revoke_all", ending)
        mark = len(sim.received)
        try:
            async with anyio.create_task_group() as tg:
                call = armed("supply_output_on", on_args())
                tg.start_soon(
                    call_as, session, c, "bench_armed_call", call, results, "on"
                )
                await wait_for(held.reached.is_set)
                tg.start_soon(call_as, session, c, "bench_safe", None, results, "safe")
        finally:
            held.release.set()
    assert "OUTPUT ON" not in sim.received[mark:], sim.received[mark:]
    assert epochs == [epoch + 1], epochs
    said = text(results["on"])
    assert results["on"].is_error and STOP_RAN in said, said
    assert not results["safe"].is_error, text(results["safe"])
    assert sim.live() == set()
    refused_after_intent(bench, AFTER_INTENT)


@pytest.fixture(params=LAYOUTS)
async def two_supplies(request, tmp_path, session, clock):
    """A started bench with two supplies of the parameter's layout, "aux" and
    "supply" (in the order bench_safe takes them)."""
    names = {"aux": "7654321", "supply": "1234567"}
    unit = unit_for(request.param)
    config = BenchConfig(
        units={
            name: unit.model_copy(update={"name": name, "instrument_serial": serial})
            for name, serial in names.items()
        },
        state_dir=tmp_path / "state",
    )
    sims = {
        name: set_up(
            Sim2230(
                loads={"CH1": 10.0},
                clock=clock.monotonic,
                model=MODELS[request.param],
                serial=serial,
            )
        )
        for name, serial in names.items()
    }
    built = App(
        config,
        simulate=True,
        sims=sims,
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
    )
    async with running(built, session):
        await settle(built)
        yield built


async def test_bench_safe_moves_every_units_epoch_at_once(
    two_supplies, session, monkeypatch
):
    """Sol's re-review (Task 8, Important): a prompted output_on on the second
    supply, held after its second check, is let go the moment bench_safe moves the
    first supply's epoch. Its own unit's commit points are held off until its
    epoch has moved too, so it is refused and OUTPUT ON never reaches it."""
    app = two_supplies
    worker = app.workers["supply"]
    sim = app.sims["supply"]
    held = HeldCommit(worker, monkeypatch)
    when_the_epoch_moves(app.workers["aux"], held.let_go)
    results: dict = {}
    async with connected(app, "legacy", session) as c:
        await configure_ch1(c)
        mark = len(sim.received)
        try:
            async with anyio.create_task_group() as tg:
                tg.start_soon(
                    call_as, session, c, "supply_output_on", on_args(), results, "on"
                )
                await wait_for(held.reached.is_set)
                tg.start_soon(call_as, session, c, "bench_safe", None, results, "safe")
        finally:
            held.release.set()
    assert "OUTPUT ON" not in sim.received[mark:], sim.received[mark:]
    said = text(results["on"])
    assert results["on"].is_error and STOP_RAN in said, said
    assert not results["safe"].is_error, text(results["safe"])
    assert sim.live() == set() and app.sims["aux"].live() == set()
    refused_after_intent(app, AFTER_INTENT)


@pytest.mark.parametrize("change", ["deadline", "freeze"])
async def test_a_deadline_or_freeze_at_the_commit_point_refuses(
    bench, session, clock, change
):
    """Sol's review: the deadline passing, or another unit's bench-file change
    freezing the service, after the second check refuses the raise at the commit
    point."""
    worker = bench.workers["supply"]
    before = in_force(bench)
    if change == "deadline":
        at_the_second_check(worker, "_authorize_limits", lambda: clock.sleep(6))
    else:
        at_the_second_check(
            worker,
            "_authorize_limits",
            lambda: bench._freeze(RuntimeError("another unit's change failed")),
        )
    try:
        outcome = await attempt(
            bench, session, before, changed(before, "CH1", volts=12.0)
        )
    finally:
        bench.frozen_reason = None
    if change == "deadline":
        assert isinstance(outcome, DeadlineExceeded), outcome
    else:
        assert isinstance(outcome, Refused), outcome
        assert BENCH_FILE_FROZEN in outcome.reason
    refused_after_intent(bench)


# Backlog


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="Open Questions 25: a turn-off waits on another unit's intent sync",
)
@pytest.mark.parametrize("off_tool", ["bench_safe", "aux_output_off"])
async def test_a_turn_off_survives_another_units_stalled_intent_sync(
    two_supplies, session, clock, monkeypatch, off_tool
):
    """Sol's re-review 2 (Task 8), backlog: one supply's intent sync stalls with
    the journal's lock held, and the other's turn-off, waiting on that lock to
    audit its commands, outlives its deadline and leaves its output on. Fix before
    a second output-bearing unit is deployed."""
    app = two_supplies
    aux = app.workers["aux"]
    sim = app.sims["aux"]
    journal = app.journal
    stalled, release = threading.Event(), threading.Event()
    waiting: list[str] = []
    results: dict = {}
    append, audit = journal._append, journal.audit

    def stall_the_sync(path, kind, build, *, sync):
        if kind == "intent" and sync and build()["unit"] == "supply":
            stalled.set()
            release.wait(srv.WAIT_S)
        return append(path, kind, build, sync=sync)

    def auditing(session, unit, command, *args, **kwargs):
        if unit == "aux" and stalled.is_set() and not release.is_set():
            waiting.append(command)
        return audit(session, unit, command, *args, **kwargs)

    async with connected(app, "legacy", session) as c:
        configured = await c.call_tool(
            "aux_configure", {"channels": {"CH1": {"volts": 5.0, "amps": 0.2}}}
        )
        assert not configured.is_error, text(configured)
        on = await c.call_tool("aux_output_on", on_args())
        assert not on.is_error, text(on)
        assert sim.live() == {"CH1"}
        await configure_ch1(c)
        monkeypatch.setattr(journal, "_append", stall_the_sync)
        monkeypatch.setattr(journal, "audit", auditing)
        try:
            async with anyio.create_task_group() as tg:
                tg.start_soon(
                    call_as, session, c, "supply_output_on", on_args(), results, "on"
                )
                await wait_for(stalled.is_set)
                tg.start_soon(call_as, session, c, off_tool, None, results, "off")
                await wait_for(lambda: bool(waiting))
                clock.sleep(aux._current.deadline_s + 1)
                release.set()
        finally:
            release.set()
    assert sim.live() == set(), f"{off_tool} left aux's CH1 on"


# armable


class StubArgs(ToolInput):
    volts: float


class StubResult(ToolResult):
    op_id: str


class Raising2230(Keithley2230):
    """The 2230's driver with a stub raise, marked and never armed."""

    model = "raising2230"

    @tool(
        name="raise_stub",
        title="Raise CH1 (stub)",
        effect=Effect.ENERGIZE,
        armable=False,
    )
    async def raise_stub(self, call: CallContext, args: StubArgs) -> StubResult:
        """A stub raise of CH1's volts limit, through the commit gate's raise
        branch."""

        def sequence(ctx):
            before = {name: self.policy(name) for name in self.unit.limits}
            after = {**before, "CH1": {**before["CH1"], "volts": args.volts}}
            return ctx.commit_limits(
                before, after, {"reason": "stub"}, recheck=lambda: None
            )

        op_id = await self._submit(call, "raise_stub", sequence, writes=True)
        return StubResult(op_id=op_id)


@pytest.mark.parametrize("layout", LAYOUTS)
async def test_unarmable_tools_are_left_out(
    layout, tmp_path, session, clock, monkeypatch
):
    """A tool declared ``armable=False`` is marked, but bench_armed_call never runs
    it, even under a grant covering its unit: it isn't among its targets, and it is
    refused by name. Called directly, the user approves it in the prompt."""
    check_driver(Raising2230)
    monkeypatch.setattr(
        "beamfind.app.load_drivers",
        lambda folder: {"keithley2230": Keithley2230, "raising2230": Raising2230},
    )
    async with (
        started(tmp_path, session, clock, layout, "raising2230") as app,
        connected(app, "legacy", session) as c,
    ):
        await arm(c, {"supply": {"CH1": {"volts": 5.0, "amps": 0.5}}})
        armed = await c.call_tool(
            "bench_armed_call",
            {"tool": "supply_raise_stub", "arguments": {"volts": 12.0}},
        )
        assert armed.is_error and NEVER_ARMED in text(armed), text(armed)
        assert app.journal.operations() == []
        spec = app.registry.get("supply_raise_stub")
        assert spec.marked and spec.armable is False and not _armable(app, spec)
        args = type("Args", (), {"tool": "supply_raise_stub"})()
        assert _armed_targets(app)(args) == []
        assert "supply_raise_stub" not in text(armed).split("runs only", 1)[1]
        assert _armable(app, app.registry.get("supply_output_on"))
        direct = await c.call_tool("supply_raise_stub", {"volts": 12.0})
        assert not direct.is_error, text(direct)
        [op] = app.journal.operations()
        assert (op["route"], op["status"]) == ("prompt", "done")
        assert op["detail"]["kind"] == "limits_raise"


# Declaring armable


def test_armable_follows_the_effect_unless_an_energizing_tool_opts_out():
    specs = {
        s.name: s
        for s in Raising2230(unit_for("2230", "raising2230")).tool_specs("supply")
    }
    assert specs["supply_output_on"].armable is True
    assert specs["supply_set_live"].armable is True
    assert specs["supply_raise_stub"].armable is False
    assert specs["supply_status"].armable is False
    assert specs["supply_configure"].armable is False
    # Marking still follows the effect alone.
    assert all(
        spec.marked is (spec.effect in MARKED_EFFECTS) for spec in specs.values()
    )


def test_armable_declarations_are_checked():
    for effect, armable in (
        (Effect.ENERGIZE, "no"),
        (Effect.ENERGIZE, True),
        (Effect.CONFIGURE, False),
        (Effect.PASSIVE, False),
        (Effect.DESTRUCTIVE, False),
    ):

        class Wrong(Keithley2230):
            model = "wrong"

            @tool(name="wrong", title="Wrong", effect=effect, armable=armable)
            async def wrong(self, call: CallContext, args: StubArgs) -> StubResult:
                """Never armed rightly."""
                raise AssertionError

        with pytest.raises(TypeError, match="armable"):
            check_driver(Wrong)


def test_tool_spec_checks_armable():
    async def handler(call, args):
        return StubResult(op_id="x")

    fields = {
        "name": "supply_raise_stub",
        "title": "Raise",
        "description": "Raises.",
        "input_model": StubArgs,
        "output_model": StubResult,
        "effect": Effect.ENERGIZE,
        "read_only": False,
        "always_load": False,
        "handler": handler,
        "unit": "supply",
        "targets": lambda args: ["supply"],
    }
    assert ToolSpec(**fields).armable is False  # the default
    assert ToolSpec(**fields | {"armable": True}).armable is True
    with pytest.raises(TypeError, match="armable"):
        ToolSpec(**fields | {"armable": 1})
    with pytest.raises(ValueError, match="armable"):
        ToolSpec(**fields | {"armable": True, "name": "bench_raise", "unit": None})
    with pytest.raises(ValueError, match="armable"):
        ToolSpec(**fields | {"armable": True, "effect": Effect.DESTRUCTIVE})
