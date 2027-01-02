"""Arming a generator: a grant is a signed range at the declared load.

A supply's grant entry is the most volts and amps; a generator's is high and low in
volts at the load the bench file declares, shown as "afg CH1 −0.5 V to +1 V at
High Z". Each kind is refused for the other. A range grant covers only ranges
inside it and inside the signed limits in force, at bench_arm and again at every
armed call; its time also counts while the computer sleeps; bench_arm needs its
notes word for word; and wherever a person sees the generator's limits or grant,
they are shown that one way.

The generator's own turn-on comes later, so the armed calls here go through a test
tool on the generator that commits a signed range exactly as a turn-on will.
"""

import dataclasses
import json
import threading
import time

import anyio
import pytest
from conftest import FakeClock, make_unit_config, timed
from test_server import (
    WAIT_S,
    call_as,
    connected,
    new_session,
    running,
    settle,
    sim_on,
    text,
    wait_for,
)

import beamfind.app as app_module
from beamfind import bench_tools, daemon
from beamfind.app import App
from beamfind.arming import EXPIRED, NO_SLEEP_CLOCK, NO_TIMER, Arming, LevelRange
from beamfind.bench_tools import BenchStatus
from beamfind.cli import render_status
from beamfind.config import BenchConfig, ChannelLimit
from beamfind.effects import Effect
from beamfind.instruments.base import SUMMARY_MAX, ToolInput, ToolResult, ToolSpec
from beamfind.instruments.tek_afg import TekAFGFamily
from beamfind.journal import public_id
from beamfind.sim.kernel import SimKernelPort
from beamfind.sim.tek_afg import SimTekAFG
from beamfind.transports.tek_afg import TekAFGTransport
from beamfind.workers import AFTER_INTENT, GRANT_RANGE, Authority, Refused
from tests.test_app_swap import write_bench
from tests.test_setup_tools import bench_edits, table

pytestmark = pytest.mark.anyio

AFG_LIMITS = {"CH1": {"high": 1.0, "low": -0.5, "load": "high_z"}}
AFG_WIRING = {"CH1": "scope CH1", "TRIGGER_OUT": "scope CH3"}
# What the user is shown for the limits above, and for the grants below.
LIMITS_LINE = "CH1 −0.5 V to +1 V at High Z"
RANGE = {"high": 1.0, "low": -0.25}
RANGE_LINE = "afg CH1 −0.25 V to +1 V at High Z"
TRIGGER_NOTE = (
    'afg: Trigger Out is always live. As noted on 2026-12-09, it goes to: "scope CH3"'
)
TIMER_NOTE = (
    "afg: Each armed turn-on or live change sets a timer, due by the grant's expiry if"
    " it has one. Turning off needs Beamfind running, the computer awake and USB connected."
)
NOTES = [RANGE_LINE, TRIGGER_NOTE, TIMER_NOTE]
SUPPLY = {"CH1": {"volts": 5.0, "amps": 0.5}}


class SleepingClock(FakeClock):
    """The one fake clock, with a second reading that also counts time asleep: a
    sleep of the computer moves ``boot`` alone, as Linux's monotonic clock stops
    while CLOCK_BOOTTIME goes on."""

    def __init__(self) -> None:
        super().__init__()
        self.asleep = 0.0

    def boot(self) -> float:
        return self.now + self.asleep

    def suspend(self, seconds: float) -> None:
        self.asleep += seconds


# The test tool: what the generator's turn-on will commit, a signed range.


class RangeArgs(ToolInput):
    high: float
    low: float
    timer_s: float | str = 60


class Committed(ToolResult):
    op_id: str


def range_tool(unit: str = "afg") -> ToolSpec:
    """An armable ENERGIZE tool on ``unit`` that commits ``CH1``'s values and sends
    nothing: the generator's signed range, or a supply's ``high`` volts at 0 A."""

    async def handler(call, args: RangeArgs) -> Committed:
        final = (
            LevelRange(high=args.high, low=args.low)
            if unit == "afg"
            else ChannelLimit(volts=args.high, amps=0)
        )

        def sequence(ctx) -> Committed:
            op_id = ctx.commit(
                Effect.ENERGIZE,
                {"channels": ["CH1"], "envelope": {"CH1": [args.low, args.high]}},
                {"CH1": final},
                timer_s=args.timer_s,
            )
            return Committed(op_id=op_id)

        return await call.app.workers[unit].submit(
            sequence,
            label=f"{unit}_commit_range",
            authority=call.authority,
            writes=True,
            deadline_s=30,
        )

    return ToolSpec(
        name=f"{unit}_commit_range",
        title="Commit CH1's values",
        description="Commit CH1's values, for the tests.",
        input_model=RangeArgs,
        output_model=Committed,
        effect=Effect.ENERGIZE,
        read_only=False,
        always_load=False,
        handler=handler,
        unit=unit,
        targets=lambda args: [unit],
        armable=True,
    )


def afg_transport(monkeypatch) -> None:
    """Open the simulated generator through its family's own transport, as the
    service opens the real one."""
    real = app_module._sim_opener

    def opener(sim, cls, unit, clock, sleep, *, usb_path=None):
        if not issubclass(cls, TekAFGFamily):
            return real(sim, cls, unit, clock, sleep, usb_path=usb_path)
        return lambda: TekAFGTransport(
            lambda: SimKernelPort(sim, clock=clock, sleep=sleep),
            cls.stb_mode,
            usb_path=usb_path,
            clock=clock,
            sleep=sleep,
        )

    monkeypatch.setattr(app_module, "_sim_opener", opener)


@pytest.fixture
def clock() -> SleepingClock:
    return SleepingClock()


@pytest.fixture
async def bench(tmp_path, clock, monkeypatch):
    """A supply and a generator, simulated on one sleeping clock, started, with
    one session connected."""
    afg_transport(monkeypatch)
    afg = make_unit_config(
        name="afg", driver="tek_afg", limits=AFG_LIMITS, wiring=AFG_WIRING
    )
    config = BenchConfig(
        units={"supply": make_unit_config(), "afg": afg}, state_dir=tmp_path
    )
    built = App(
        config,
        simulate=True,
        sims={"supply": sim_on(clock), "afg": SimTekAFG(clock=clock.monotonic)},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        boot=clock.boot,
    )
    built.registry.add(range_tool())
    built.registry.add(range_tool("supply"))
    session = new_session()
    async with running(built, session):
        await settle(built)
        yield built, session


async def call(app: App, session, name: str, arguments: dict):
    results: dict = {}
    async with connected(app, "legacy", session) as client:
        await call_as(session, client, name, arguments, results, "result")
    return results["result"]


def arm_args(envelope: dict, notes: list[str] | None = None, minutes=10) -> dict:
    arguments = {"envelope": envelope, "minutes": minutes, "label": "a sweep"}
    if notes is not None:
        arguments["notes"] = notes
    return arguments


async def armed_range(app, session, high, low, timer_s=60, unit="afg"):
    arguments = {"high": high, "low": low, "timer_s": timer_s}
    return await call(
        app,
        session,
        "bench_armed_call",
        {"tool": f"{unit}_commit_range", "arguments": arguments},
    )


def publish(app: App, policy: dict) -> None:
    """Publish new limits for the generator's CH1, as a limits change does."""
    afg = app.config.units["afg"].model_copy(update={"limits": {"CH1": policy}})
    units = {**app.config.units, "afg": afg}
    app.swap_unit("afg", app.config.model_copy(update={"units": units}))


# The tests


async def test_bench_arm_takes_a_range_for_a_generator_and_volts_amps_for_a_supply(
    bench,
):
    app, session = bench
    for envelope, notes, wrong in (
        ({"afg": {"CH1": {"volts": 1.0, "amps": 0.1}}}, None, "high and low"),
        ({"supply": {"CH1": RANGE}}, None, "volts and amps"),
    ):
        refused = await call(app, session, "bench_arm", arm_args(envelope, notes))
        assert refused.is_error
        assert wrong in text(refused) and "Nothing was granted" in text(refused)
        assert app.arming.active(session.token) is None
    # One channel's entry is one kind: high with volts is neither.
    mixed = {"afg": {"CH1": RANGE | {"volts": 1.0}}}
    refused = await call(app, session, "bench_arm", arm_args(mixed, NOTES))
    assert refused.is_error and "invalid arguments" in text(refused)
    # Each kind for its own instrument is granted.
    supply = await call(app, session, "bench_arm", arm_args({"supply": SUPPLY}))
    assert not supply.is_error, text(supply)
    assert supply.structured_content["envelope"] == {"supply": SUPPLY}
    generator = await call(
        app, session, "bench_arm", arm_args({"afg": {"CH1": RANGE}}, NOTES)
    )
    assert not generator.is_error, text(generator)
    assert generator.structured_content["envelope"] == {"afg": {"CH1": RANGE}}
    # The gates refuse the other kind too, whatever reaches them.
    prompt = Authority(session.token, "l", "prompt")
    with pytest.raises(Refused, match="signed range"):
        app.authorize(
            prompt, "supply", 1, Effect.ENERGIZE, {"CH1": LevelRange(**RANGE)}
        )
    with pytest.raises(Refused, match="signed range"):
        app.authorize(
            prompt, "afg", 1, Effect.ENERGIZE, {"CH1": ChannelLimit(volts=1, amps=0)}
        )
    with pytest.raises(ValueError, match="one kind"):
        Arming().grant(
            "t",
            "l",
            {"afg": {"CH1": LevelRange(**RANGE), "CH2": ChannelLimit(volts=1, amps=1)}},
            10,
            {"afg": 1},
        )


def test_a_range_grant_covers_only_values_inside_it():
    clock = FakeClock()
    arming = Arming(clock.monotonic, clock.monotonic)

    def covers(grant, high, low, timer_s=None, unit="afg"):
        values = {"CH1": LevelRange(high=high, low=low)}
        return arming.covers(grant.id, "t", unit, 1, values, timer_s=timer_s)

    # An uneven range: equal bounds and anything inside them are covered.
    grant = arming.grant(
        "t", "l", {"afg": {"CH1": LevelRange(**RANGE)}}, 10, {"afg": 1}
    )
    for high, low in ((1.0, -0.25), (0.5, 0.0), (1.0, 1.0), (-0.25, -0.25)):
        assert covers(grant, high, low) is None, (high, low)
    assert covers(grant, 1.0, -0.5) == (
        "CH1 -0.5 V is below the grant's low of -0.25 V. Choose a range inside"
        " the grant or request a new grant with bench_arm."
    )
    assert covers(grant, 1.001, 0.0) == (
        "CH1 1.001 V is above the grant's high of 1.0 V. Choose a range inside"
        " the grant or request a new grant with bench_arm."
    )
    assert "isn't a signed range" in covers_values(
        arming, grant, ChannelLimit(volts=1, amps=0)
    )
    bad = LevelRange.model_construct(high=0.0, low=0.5)
    assert "below its low" in covers_values(arming, grant, bad)
    nan = LevelRange.model_construct(high=float("nan"), low=0.0)
    assert "finite" in covers_values(arming, grant, nan)
    # An all-positive range covers nothing below its low.
    positive = arming.grant(
        "u", "l", {"afg": {"CH1": LevelRange(high=2.0, low=0.5)}}, 10, {"afg": 1}
    )
    assert (
        arming.covers(
            positive.id, "u", "afg", 1, {"CH1": LevelRange(high=1.5, low=0.5)}
        )
        is None
    )
    assert "below the grant's low" in arming.covers(
        positive.id, "u", "afg", 1, {"CH1": LevelRange(high=1.0, low=0.0)}
    )
    # The timer check is as a supply's: within the time left, never "none".
    clock.now += 60
    assert covers(grant, 1.0, 0.0, timer_s=540) is None
    assert "would outlive the grant" in covers(grant, 1.0, 0.0, timer_s=541)
    assert "never allowed under an arming grant" in covers(grant, 1.0, 0.0, NO_TIMER)
    # A strict range: finite, ordered, no other keys, never a bool.
    for wrong in (
        {"high": 0.0, "low": 1.0},
        {"high": float("inf"), "low": 0.0},
        {"high": True, "low": 0.0},
        {"high": 1.0, "low": 0.0, "load": "high_z"},
        {"high": "1", "low": 0.0},
    ):
        with pytest.raises(ValueError):
            LevelRange.model_validate(wrong)


def covers_values(arming, grant, value) -> str | None:
    return arming.covers(grant.id, "t", "afg", 1, {"CH1": value})


async def test_a_range_grant_must_lie_within_the_signed_limits(bench):
    app, session = bench
    for envelope, said in (
        ({"high": 1.001, "low": 0.0}, "Requested afg CH1 +0 V to +1.001 V at High Z"),
        (
            {"high": 0.5, "low": -0.501},
            "Requested afg CH1 −0.501 V to +0.5 V at High Z",
        ),
    ):
        refused = await call(
            app, session, "bench_arm", arm_args({"afg": {"CH1": envelope}}, NOTES)
        )
        assert refused.is_error and said in text(refused), text(refused)
        assert f"Bench limits for afg {LIMITS_LINE}" in text(refused)
        assert (
            "above the bench file's high limit"
            if envelope["high"] > 1
            else "below the bench file's low limit"
        ) in text(refused)
    # The limits themselves are inside them, copied as shown.
    whole = {"high": 1, "low": -0.5}
    notes = [f"afg {LIMITS_LINE}", TRIGGER_NOTE, TIMER_NOTE]
    granted = await call(
        app, session, "bench_arm", arm_args({"afg": {"CH1": whole}}, notes)
    )
    assert not granted.is_error, text(granted)
    # At an armed call: inside the grant, but outside limits lowered since, is
    # refused all the same, as each call reads the limits in force then.
    inside = await armed_range(app, session, 0.75, -0.5)
    assert not inside.is_error, text(inside)
    publish(app, {"high": 0.5, "low": -0.5, "load": "high_z"})
    refused = await armed_range(app, session, 0.75, -0.5)
    said = text(refused)
    assert (
        refused.is_error
        and "above the bench file's high limit" in said
        and "Requested afg CH1 −0.5 V to +0.75 V at High Z" in said
        and "Bench limits for afg CH1 −0.5 V to +0.5 V at High Z" in said
    ), said
    lowered = await armed_range(app, session, 0.5, -0.5)
    assert not lowered.is_error, text(lowered)
    # A load changed since, with the same numbers: the user approved a range at
    # High Z, so it covers no call at 50 Ω.
    publish(app, {"high": 0.5, "low": -0.5, "load": 50})
    refused = await armed_range(app, session, 0.5, -0.5)
    said = text(refused)
    assert refused.is_error and "declared load changed" in said, said
    assert f"afg {LIMITS_LINE}" in said, said
    assert "now reads afg CH1 −0.5 V to +1 V at 50 Ω" in said, said
    publish(app, AFG_LIMITS["CH1"])
    # And outside the grant but inside the limits is refused by the grant.
    granted = await call(
        app, session, "bench_arm", arm_args({"afg": {"CH1": RANGE}}, NOTES)
    )
    assert not granted.is_error, text(granted)
    refused = await armed_range(app, session, 1.0, -0.5)
    assert refused.is_error
    assert "below the grant's low" in text(refused)
    assert f"Requested afg {LIMITS_LINE}" in text(refused)
    assert f"Approved {RANGE_LINE}" in text(refused)
    # Every refusal came at the commit's first check, before any intent.
    ops = app.journal.operations()
    assert [(op["route"], op["status"]) for op in ops] == [("arming", "done")] * 2


async def test_an_armed_turn_on_below_the_grants_low_is_refused_with_no_on(bench):
    # The bench file allows -0.5 V to +1 V; the grant, -0.25 V to +1 V. A turn-on
    # whose envelope reaches the bench file's low is refused by the grant.
    app, session = bench
    sim = app.sims["afg"]
    configured = await call(
        app, session, "afg_configure", {"amplitude": 1, "offset": 0}
    )
    assert not configured.is_error, text(configured)
    preview = await call(
        app,
        session,
        "afg_preview_output_on",
        {"envelope": {"CH1": {"high": 1.0, "low": -0.5}}, "timer_s": 60},
    )
    assert not preview.is_error, text(preview)
    on = preview.structured_content["arguments"]
    assert on["envelope"] == {"CH1": {"high": 1.0, "low": -0.5}}
    granted = await call(
        app, session, "bench_arm", arm_args({"afg": {"CH1": RANGE}}, NOTES)
    )
    assert not granted.is_error, text(granted)
    before = len(sim.log)
    refused = await call(
        app,
        session,
        "bench_armed_call",
        {"tool": "afg_output_on", "arguments": on},
    )
    said = text(refused)
    assert refused.is_error and "below the grant's low" in said, said
    assert f"Requested afg {LIMITS_LINE}" in said
    assert f"Approved {RANGE_LINE}" in said
    assert not sim.output_on
    assert not [e for e in sim.log[before:] if e.kind == "output"]


@pytest.mark.parametrize("unit", ["afg", "supply"])
async def test_every_grant_ends_on_a_clock_that_counts_sleep(bench, clock, unit):
    """One with a generator's range, and one on a supply alone."""
    app, session = bench
    arming = app.arming
    if unit == "afg":
        envelope = {"supply": SUPPLY, "afg": {"CH1": RANGE}}
        ask, final = arm_args(envelope, NOTES), LevelRange(**RANGE)
    else:
        ask, final = arm_args({"supply": SUPPLY}), ChannelLimit(volts=1, amps=0)
    granted = await call(app, session, "bench_arm", ask)
    assert not granted.is_error, text(granted)
    # A partial sleep: 100 s awake and 400 s asleep leave 100 s, on every path.
    clock.now += 100
    clock.suspend(400)
    [entry] = arming.snapshot()
    assert entry["seconds_left"] == pytest.approx(100)
    grant = arming.active(session.token)
    assert grant.expires_monotonic - clock.monotonic() == pytest.approx(100)
    refused = await armed_range(app, session, 1.0, 0.0, timer_s=101, unit=unit)
    assert refused.is_error and "100 s left" in text(refused), text(refused)
    allowed = await armed_range(app, session, 1.0, 0.0, timer_s=99, unit=unit)
    assert not allowed.is_error, text(allowed)
    # Sleeping past the end ends it, though the monotonic clock says 500 s remain.
    clock.suspend(10_000)
    assert arming.active(session.token) is None
    assert arming.snapshot() == []
    assert (
        arming.covers(
            grant.id, session.token, unit, grant.generations[unit], {"CH1": final}
        )
        == EXPIRED
    )


@pytest.mark.parametrize("unit", ["afg", "supply"])
async def test_a_sleep_while_the_intent_is_written_ends_the_grant(
    bench, clock, monkeypatch, unit
):
    """The commit's second check refuses the call."""
    app, session = bench
    supply = arm_args({"supply": SUPPLY})
    both = arm_args({"supply": SUPPLY, "afg": {"CH1": RANGE}}, NOTES)
    ask = both if unit == "afg" else supply
    granted = await call(app, session, "bench_arm", ask)
    assert not granted.is_error, text(granted)
    writing, release = threading.Event(), threading.Event()
    write_intent = app.journal.intent

    def held(*args, **kwargs):
        writing.set()
        release.wait(WAIT_S)
        return write_intent(*args, **kwargs)

    monkeypatch.setattr(app.journal, "intent", held)
    results: dict = {}
    tool = f"{unit}_commit_range"
    arguments = {"tool": tool, "arguments": {"high": 1.0, "low": 0.0}}
    try:
        async with (
            connected(app, "legacy", session) as c,
            anyio.create_task_group() as tg,
        ):
            tg.start_soon(
                call_as, session, c, "bench_armed_call", arguments, results, "on"
            )
            await wait_for(writing.is_set)
            clock.suspend(600)
            release.set()
    finally:
        release.set()
    on = results["on"]
    assert on.is_error and "the grant expired" in text(on), text(on)
    op = app.journal.operations()[-1]
    assert (op["route"], op["status"]) == ("arming", "failed")
    assert op["outcome_detail"]["reason"].startswith(AFTER_INTENT)


@pytest.mark.parametrize("load, character", [("10³ Ω", "³"), ("１０３ Ω", "１")])
async def test_bench_arm_refuses_a_load_that_changes_under_nfkc(bench, load, character):
    app, session = bench
    publish(app, AFG_LIMITS["CH1"] | {"load": 103})
    notes = [RANGE_LINE.replace("High Z", load), *NOTES[1:]]
    refused = await call(
        app, session, "bench_arm", arm_args({"afg": {"CH1": RANGE}}, notes)
    )
    assert refused.is_error, text(refused)
    assert character in text(refused) and "Nothing was granted" in text(refused)
    assert app.arming.active(session.token) is None


async def test_bench_arm_needs_the_generator_notes_and_names_them(bench, monkeypatch):
    app, session = bench
    envelope = {"afg": {"CH1": RANGE}}
    for notes in (None, [], NOTES[:2], [NOTES[1], NOTES[0], NOTES[2]], [*NOTES, "x"]):
        refused = await call(app, session, "bench_arm", arm_args(envelope, notes))
        assert refused.is_error, notes
        said = text(refused)
        assert json.dumps(NOTES, ensure_ascii=False) in said, said
        assert app.arming.active(session.token) is None
    wide = [line.replace("+", "＋") for line in NOTES]
    refused = await call(app, session, "bench_arm", arm_args(envelope, wide))
    assert refused.is_error and "＋" in text(refused)
    # A hyphen for the minus and nonbreaking spaces still compare equal.
    copied = [line.replace("−", "-").replace(" ", "\u00a0") for line in NOTES]
    granted = await call(app, session, "bench_arm", arm_args(envelope, copied))
    assert not granted.is_error, text(granted)
    assert granted.structured_content["shown"] == {"afg": [RANGE_LINE]}
    changed = [NOTES[0].replace("−", "+"), *NOTES[1:]]
    refused = await call(app, session, "bench_arm", arm_args(envelope, changed))
    assert refused.is_error
    # A grant naming only the supply needs none, and takes none.
    supply = await call(app, session, "bench_arm", arm_args({"supply": SUPPLY}))
    assert not supply.is_error, text(supply)
    refused = await call(app, session, "bench_arm", arm_args({"supply": SUPPLY}, NOTES))
    assert refused.is_error and "needs no notes" in text(refused)
    # A mixed grant needs the generator's alone.
    mixed = {"supply": SUPPLY, "afg": {"CH1": RANGE}}
    granted = await call(app, session, "bench_arm", arm_args(mixed, NOTES))
    assert not granted.is_error, text(granted)
    # With notes from both, either comes first, but each one's lines stay together.
    more = ["supply: one", "supply: two"]
    monkeypatch.setattr(app.drivers["supply"], "grant_notes", lambda _: more)
    for notes, taken in (
        ([*NOTES, *more], True),
        ([*more, *NOTES], True),
        ([more[0], *NOTES, more[1]], False),
        ([*reversed(more), *NOTES], False),
        ([*more, *NOTES[:2]], False),
        (more, False),
    ):
        armed = await call(app, session, "bench_arm", arm_args(mixed, notes))
        assert armed.is_error != taken, notes


@pytest.mark.parametrize("after", ["limits", "notices"])
async def test_bench_status_uses_one_policy_during_a_load_change(
    bench, monkeypatch, after
):
    app, _ = bench
    driver = app.drivers["afg"]
    before = AFG_LIMITS["CH1"] | {"high": "none"}
    changed = before | {"load": 50}
    publish(app, before)
    (old_line,) = driver.limit_lines()
    (new_line,) = driver.limit_lines(policies={"CH1": changed})

    # Publish once between the reads that make up one instrument's status.
    target, method = (
        (bench_tools, "_limits") if after == "limits" else (driver, "limit_notices")
    )
    read = getattr(target, method)

    def swap_after_read(*args, **kwargs):
        captured = read(*args, **kwargs)
        monkeypatch.setattr(target, method, read)
        publish(app, changed)
        return captured

    monkeypatch.setattr(target, method, swap_after_read)
    status = bench_tools._unit_status(app, "afg", {}, None)
    assert driver.policy("CH1") == changed
    assert status.limits["CH1"] in (before, changed)
    expected = old_line if status.limits["CH1"] == before else new_line
    assert status.limit_lines == [expected]
    assert [line for line in status.notices if line in (old_line, new_line)] == [
        expected
    ]


async def test_compact_bench_status_keeps_the_generators_limit_lines(bench):
    app, session = bench
    granted = await call(
        app, session, "bench_arm", arm_args({"afg": {"CH1": RANGE}}, NOTES)
    )
    assert not granted.is_error, text(granted)
    result = await call(app, session, "bench_status", {})
    assert not result.is_error, text(result)
    status = BenchStatus.model_validate(result.structured_content)
    status.journal_diagnostics = ["x" * SUMMARY_MAX]
    compact = json.loads(status.summary())
    assert compact["journal_diagnostics"] == 1
    units = {entry["name"]: entry for entry in compact["units"]}
    assert units["afg"]["limit_lines"] == [LIMITS_LINE]
    assert "limit_lines" not in units["supply"]
    assert compact["grants"][0]["shown"] == {"afg": [RANGE_LINE]}


async def test_generator_limits_and_grants_are_shown_as_a_signed_range(
    bench, tmp_path, clock
):
    app, session = bench
    granted = await call(
        app, session, "bench_arm", arm_args({"afg": {"CH1": RANGE}}, NOTES)
    )
    assert not granted.is_error, text(granted)
    status = await call(app, session, "bench_status", {})
    assert not status.is_error, text(status)
    shown = status.structured_content
    units = {unit["name"]: unit for unit in shown["units"]}
    assert units["afg"]["limit_lines"] == [LIMITS_LINE]
    assert units["afg"]["limits"] == {"CH1": AFG_LIMITS["CH1"]}
    assert "limit_lines" not in units["supply"]
    [grant] = shown["grants"]
    assert grant["shown"] == {"afg": [RANGE_LINE]}
    rendered = render_status(shown)
    assert f"  limits: {LIMITS_LINE}" in rendered.splitlines()
    [line] = [line for line in rendered.splitlines() if grant["id"] in line]
    assert line.endswith(f"up to {RANGE_LINE}"), line
    for words in ("amps", " A", "volts", "0 V 0"):
        assert words not in line, words
    # The limits are the resolved window where the file says "none", quantized
    # inward, and a range copied from them is granted.
    driver = app.drivers["afg"]
    candidate = {"CH1": {"high": "none", "low": -0.5, "load": 50}}
    [line] = driver.limit_lines(policies=candidate)
    assert line.startswith("CH1 −0.5 V to +5 V at 50 Ω (") and "none" in line
    assert driver.limit_lines(ranges={"CH1": LevelRange(**RANGE)}) == [
        RANGE_LINE.removeprefix("afg ")
    ]
    assert app.drivers["supply"].limit_lines() == []
    assert app.drivers["supply"].grant_notes({}) == []
    # A raise's stale before, and a hand edit found at start, name the range too.
    stale = {"CH1": {"high": 0.5, "low": -0.5, "load": "high_z"}}
    with pytest.raises(Refused) as refused:
        app.authorize_limits(
            Authority(session.token, "l", "prompt"), "afg", 1, stale, AFG_LIMITS
        )
    assert refused.value.reason.startswith(
        f"afg CH1: before isn't the limits in force (now {LIMITS_LINE})."
    ), refused.value.reason
    assert "afg_status" in refused.value.reason
    app._compare_limits({"afg": stale}, {"afg": AFG_LIMITS})
    notice = app.hand_raised["afg"][-1]
    assert notice == f"CH1 high raised by hand: 0.5 → 1.0 (now {LIMITS_LINE})"

    # Adding a generator shows its first limits in the prompt and the result.
    path = write_bench(tmp_path, "[units]\n")
    proposed = {"driver": "tek_afg", "limits": candidate}
    after = {
        **proposed,
        "usb_serial": "1234567",
        "instrument_serial": "1234567",
        "wiring_date": "2026-12-20",
        "wiring": AFG_WIRING,
    }
    args = {"instrument": "afg", "after": after, "reason": "add a generator"}
    setup = daemon.build_app(
        path,
        drivers_dir=path.parent / daemon.DRIVERS_FOLDER,
        simulate=True,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        boot=clock.boot,
    )
    owner = new_session()
    async with running(setup, owner), connected(setup, "legacy", owner) as client:
        original = path.read_bytes()
        refused = await client.call_tool("bench_file_edit", args)
        assert refused.is_error and line in text(refused)
        invalid = {"CH1": {**candidate["CH1"], "low": -6}}
        refused = await client.call_tool(
            "bench_file_read", {"proposed": {**proposed, "limits": invalid}}
        )
        assert refused.is_error and "rated window" in text(refused)
        preview = await client.call_tool("bench_file_read", {"proposed": proposed})
        assert not preview.is_error, text(preview)
        assert preview.structured_content["shown"] == [line]
        wrong_load = line.replace("50 Ω", "High Z")
        for wrong in ([], [wrong_load], [line.replace("−", "+")], [line, line]):
            refused = await client.call_tool(
                "bench_file_edit", {**args, "shown": wrong}
            )
            assert refused.is_error and line in text(refused)
        args["shown"] = [line.replace("+", "＋")]
        refused = await client.call_tool("bench_file_edit", args)
        assert refused.is_error and "＋" in text(refused)
        assert path.read_bytes() == original
        assert not bench_edits(setup)
        args["shown"] = [line.replace("−", "-").replace(" ", "\u202f")]
        added = await client.call_tool("bench_file_edit", args)
        assert not added.is_error, text(added)
        changes = added.structured_content["changes"]
        assert [s for s in changes if s.startswith("limits")] == [
            f"limits: (absent) → {line}"
        ]
        before = await table(client, "afg")
        assert before["limits"] == candidate
        remove = {
            "instrument": "afg",
            "before": before,
            "reason": "remove the generator",
        }
        refused = await client.call_tool("bench_file_edit", {**remove, "shown": [line]})
        assert refused.is_error and "shown" in text(refused)
        removed = await client.call_tool("bench_file_edit", remove)
        assert not removed.is_error, text(removed)
        assert f"limits: {line} → (absent)" in removed.structured_content["changes"]


async def test_a_range_grant_round_trips_through_result_status_cli_and_an_armed_call(
    bench,
):
    app, session = bench
    mixed = {"supply": SUPPLY, "afg": {"CH1": RANGE}}
    granted = await call(app, session, "bench_arm", arm_args(mixed, NOTES))
    assert not granted.is_error, text(granted)
    result = granted.structured_content
    assert result["envelope"] == mixed
    assert result["shown"] == {"afg": [RANGE_LINE]}
    assert RANGE_LINE in text(granted)
    status = (await call(app, session, "bench_status", {})).structured_content
    [grant] = status["grants"]
    assert grant["id"] == result["grant_id"]
    assert grant["session_id"] == session.public_id == public_id(session.token)
    assert grant["envelope"] == mixed and grant["shown"] == result["shown"]
    [line] = [
        line for line in render_status(status).splitlines() if grant["id"] in line
    ]
    assert line.endswith(f"up to supply CH1 5 V 0.5 A; {RANGE_LINE}"), line
    # The armed call runs inside it, on the generator and on the supply.
    inside = await armed_range(app, session, 0.5, -0.25)
    assert not inside.is_error, text(inside)
    assert inside.structured_content["grant_id"] == result["grant_id"]
    setpoints = {"CH1": {"volts": 5.0, "amps": 0.2}}
    configured = await call(app, session, "supply_configure", {"channels": setpoints})
    assert not configured.is_error, text(configured)
    on = await call(
        app,
        session,
        "bench_armed_call",
        {
            "tool": "supply_output_on",
            "arguments": timed(
                {"channels": ["CH1"], "expect": setpoints, "timer_s": 60}
            ),
        },
    )
    assert not on.is_error, text(on)
    assert on.structured_content["grant_id"] == result["grant_id"]
    supply_op = app.journal.operations()[-1]
    assert (supply_op["unit"], supply_op["route"]) == ("supply", "arming")
    assert set(supply_op["values"]["CH1"]) == {"volts", "amps"}
    assert GRANT_RANGE not in supply_op["detail"]
    off = await call(app, session, "supply_output_off", {})
    assert not off.is_error, text(off)
    # A supply-only grant still shows as it always has.
    plain = await call(app, session, "bench_arm", arm_args({"supply": SUPPLY}))
    assert not plain.is_error, text(plain)
    assert "shown" not in plain.structured_content
    [entry] = app.arming.snapshot()
    assert set(entry) == {"id", "session_id", "label", "envelope", "seconds_left"}


async def test_the_commit_path_journals_a_range_and_the_grants_shown_text(bench):
    app, session = bench
    granted = await call(
        app,
        session,
        "bench_arm",
        arm_args({"supply": SUPPLY, "afg": {"CH1": RANGE}}, NOTES),
    )
    assert not granted.is_error, text(granted)
    armed = await armed_range(app, session, 0.5, -0.25)
    assert not armed.is_error, text(armed)
    prompted = await call(app, session, "afg_commit_range", {"high": 0.5, "low": -0.5})
    assert not prompted.is_error, text(prompted)
    by_id = {op["op_id"]: op for op in app.journal.operations()}
    op = by_id[armed.structured_content["result"]["op_id"]]
    assert (op["route"], op["status"], op["unit"]) == ("arming", "done", "afg")
    assert op["values"] == {"CH1": {"high": 0.5, "low": -0.25}}
    # The call's own detail, and apart from it the grant's range as approved.
    assert op["detail"] == {
        "channels": ["CH1"],
        "envelope": {"CH1": [-0.25, 0.5]},
        GRANT_RANGE: [RANGE_LINE],
    }
    op = by_id[prompted.structured_content["op_id"]]
    assert (op["route"], op["values"]) == (
        "prompt",
        {"CH1": {"high": 0.5, "low": -0.5}},
    )
    assert GRANT_RANGE not in op["detail"]
    # The commit refuses a value of neither kind, or of both, before any intent.
    worker = app.workers["afg"]

    def commit(values):
        def sequence(ctx):
            return ctx.commit(Effect.ENERGIZE, {}, values, timer_s=60)

        return worker.submit(
            sequence,
            label="afg_commit_range",
            authority=Authority(session.token, "l", "prompt"),
            writes=True,
            deadline_s=30,
        )

    count = len(app.journal.operations())
    for values in (
        {"CH1": {"high": 0.5, "low": 0.0}},
        {"CH1": LevelRange(high=0.5, low=0.0), "CH2": ChannelLimit(volts=1, amps=0)},
    ):
        with pytest.raises(TypeError):
            await commit(values)
    assert len(app.journal.operations()) == count
    # An armed call's own detail can't pass itself off as the grant's.
    authority = dataclasses.replace(
        Authority(session.token, "l", "arming", granted.structured_content["grant_id"]),
        grant_shown=(RANGE_LINE,),
    )

    def forged(ctx):
        return ctx.commit(
            Effect.ENERGIZE,
            {GRANT_RANGE: ["afg CH1 −10 V to +10 V at High Z"]},
            {"CH1": LevelRange(high=0.5, low=0.0)},
            timer_s=60,
        )

    with pytest.raises(TypeError, match=GRANT_RANGE):
        await worker.submit(
            forged,
            label="afg_commit_range",
            authority=authority,
            writes=True,
            deadline_s=30,
        )
    assert len(app.journal.operations()) == count


def test_a_limits_change_ends_a_range_grant_it_leaves_outside():
    clock = FakeClock()
    arming = Arming(clock.monotonic, clock.monotonic)

    def grant(session, unit, entry):
        return arming.grant(session, "l", {unit: {"CH1": entry}}, 10, {unit: 1})

    # New signed limits the range still lies inside, bounds included, keep it.
    ranged = grant("g", "afg", LevelRange(**RANGE))
    exact = {"CH1": LevelRange(high=1.0, low=-0.25)}
    assert arming.revoke_exceeding("afg", exact, reason="lowered") == []
    assert arming.active("g") == ranged
    # Limits that leave it outside, at either bound, end it.
    for high, low in ((0.5, -1.0), (2.0, 0.0)):
        ranged = grant("g", "afg", LevelRange(**RANGE))
        new = {"CH1": LevelRange(high=high, low=low)}
        assert arming.revoke_exceeding("afg", new, reason="lowered") == [ranged.id]
        assert arming.active("g") is None
    # Limits of the other kind end it too.
    ranged = grant("g", "afg", LevelRange(**RANGE))
    other = {"CH1": ChannelLimit(volts=5, amps=1)}
    assert arming.revoke_exceeding("afg", other, reason="lowered") == [ranged.id]
    # A supply's grant is ended as before, and only by its own instrument's limits.
    supply = grant("s", "supply", ChannelLimit(volts=5, amps=1))
    assert arming.revoke_exceeding("afg", exact, reason="lowered") == []
    assert arming.revoke_exceeding("supply", other, reason="lowered") == []
    lower = {"CH1": ChannelLimit(volts=4, amps=1)}
    assert arming.revoke_exceeding("supply", lower, reason="lowered") == [supply.id]
    ranged = grant("g", "afg", LevelRange(**RANGE))
    assert arming.revoke_exceeding("supply", exact, reason="lowered") == []
    assert arming.active("g") == ranged


def test_a_custom_monotonic_clock_needs_an_explicit_sleep_clock(tmp_path, unit_config):
    afg = unit_config(
        name="afg", driver="tek_afg", limits=AFG_LIMITS, wiring=AFG_WIRING
    )
    config = BenchConfig(units={"afg": afg}, state_dir=tmp_path)
    envelope = {"afg": {"CH1": LevelRange(**RANGE)}}

    def awake():
        return time.monotonic()

    # Just construct the service. No worker starts or opens an instrument.
    service = App(config, monotonic=awake)
    with pytest.raises(ValueError, match=NO_SLEEP_CLOCK):
        service.arming.grant("t", "l", envelope, 1, {"afg": 1})
    assert service.boot is None and not service.arming.counts_sleep

    clock = FakeClock()
    simulated = App(
        config,
        simulate=True,
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
    )
    grant = simulated.arming.grant("t", "l", envelope, 1, {"afg": 1})
    assert simulated.arming.active("t") == grant
    clock.sleep(60)
    assert simulated.arming.active("t") is None


async def test_nothing_is_armed_without_a_clock_that_counts_sleep(
    bench, clock, monkeypatch, tmp_path
):
    app, session = bench
    config = BenchConfig(
        units={"supply": make_unit_config()}, state_dir=tmp_path / "other"
    )
    # The service counts on the system's clock that counts time asleep...
    monkeypatch.setattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC, raising=False)
    service = App(config)
    assert service.arming.counts_sleep and isinstance(service.boot(), float)
    # ...and where there is none, never on the monotonic clock in its place.
    monkeypatch.delattr(time, "CLOCK_BOOTTIME")
    service = App(config)
    assert service.boot is None and not service.arming.counts_sleep
    supply = ChannelLimit(volts=1, amps=1)
    for unit, bound in (("afg", LevelRange(**RANGE)), ("supply", supply)):
        with pytest.raises(ValueError, match="no clock that counts time asleep"):
            service.arming.grant("t", "l", {unit: {"CH1": bound}}, 10, {unit: 1})
    # bench_arm refuses every grant there, a generator's before asking for its notes.
    monkeypatch.setattr(app, "arming", Arming(clock.monotonic))
    afg = {"afg": {"CH1": RANGE}}
    for ask in (arm_args(afg, NOTES), arm_args(afg), arm_args({"supply": SUPPLY})):
        refused = await call(app, session, "bench_arm", ask)
        assert refused.is_error and NO_SLEEP_CLOCK in text(refused), text(refused)
