"""Raising a running supply's limits through the server and its real file writer.

Every call here goes straight to the tool, which the test server treats as approved
in Claude Code's prompt (the route a marked tool's call has)."""

import asyncio
import hashlib
import json
import re
import threading
from contextlib import asynccontextmanager
from itertools import count

import pytest

from beamfind import daemon
from beamfind.benchfile import BenchFileChanged
from beamfind.cli import render_status
from beamfind.config import load_bench
from beamfind.effects import Effect
from beamfind.sim.keithley2230 import Sim2230
from beamfind.workers import Priority, SequenceContext
from tests import test_server as server
from tests.conftest import FakeClock, set_up, timed
from tests.output_audit import check_stop
from tests.test_app_swap import write_bench
from tests.test_command_tools import panel_on
from tests.test_server import connected, running, settle, text

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("output_audit")]
session = server.session
RAISE = "supply_limits_raise"
LOWER = "supply_limits_lower"
TURN_OFF_FIRST = "turn it off, then raise"
UNCHANGED = "the limits weren't raised and the bench file wasn't changed"
NOT_IN_FORCE = "before isn't the limits in force"
# The channel whose cap the bench file manages: CH3 on a 2230, CH2 on a 2220.
CAPPED = {"2230": "CH3", "2220": "CH2"}
LIMITS = {
    "2230": (
        "CH1 = { volts = 5.5, amps = 0.5 }\n"
        "CH2 = { volts = 30.0, amps = 0.1 }\n"
        "CH3 = { volts = 3.6, amps = 0.3, supply_volts_cap = true }\n"
    ),
    "2220": (
        "CH1 = { volts = 5.5, amps = 0.5 }\n"
        "CH2 = { volts = 3.6, amps = 0.3, supply_volts_cap = true }\n"
    ),
}
WIRING = {
    "2230": 'CH1 = "nothing"\nCH2 = "scope CH2, no load"\nCH3 = "breadboard"\n',
    "2220": 'CH1 = "nothing"\nCH2 = "breadboard"\n',
}


def body(layout: str) -> str:
    return (
        "[units.supply]\n"
        'driver = "keithley2230"\n'
        'usb_serial = "1234567"\n'
        'instrument_serial = "1234567"\n'
        "wiring_date = 2026-12-09\n\n"
        "[units.supply.limits]\n"
        f"{LIMITS[layout]}"
        '"V1+V2" = { volts = 0, amps = 0 }\n'
        '"I1+I2" = { volts = 0, amps = 0 }\n\n'
        "[units.supply.wiring]  # what each channel drives\n"
        f"{WIRING[layout]}"
    )


@pytest.fixture(params=["2230", "2220"])
def layout(request):
    return request.param


@pytest.fixture
def capped(layout):
    return CAPPED[layout]


@pytest.fixture
def bench(tmp_path, layout, session):
    @asynccontextmanager
    async def start(*, seq=None, path=None):
        clock = FakeClock()
        sim = Sim2230(
            model=f"{layout}-30-1",
            clock=clock.monotonic,
            **({} if seq is None else {"seq": seq}),
        )
        set_up(sim)
        if path is None:
            path = write_bench(tmp_path, body(layout))
        app = daemon.build_app(
            path,
            drivers_dir=tmp_path / daemon.DRIVERS_FOLDER,
            simulate=True,
            sims={"supply": sim},
            monotonic=clock.monotonic,
            sleep=clock.sleep,
            wall=clock.wall,
            hand_back_poll_s=None,
        )
        async with running(app, session), connected(app, "legacy", session) as client:
            await settle(app)
            yield app, sim, path, client

    return start


def in_force(app) -> dict:
    driver = app.drivers["supply"]
    return {name: dict(driver.policy(name)) for name in driver.unit.limits}


def proposal(app, changes: dict) -> tuple[dict, dict]:
    """The policy in force as ``before``, and it with ``changes`` as ``after``."""
    before = in_force(app)
    after = {name: {**p, **changes.get(name, {})} for name, p in before.items()}
    return before, after


async def call_raise(client, before, after, **extra):
    arguments = {"before": before, "after": after, "reason": "a test raise", **extra}
    return await client.call_tool(RAISE, arguments)


async def raise_to(app, client, changes, **extra):
    return await call_raise(client, *proposal(app, changes), **extra)


def cap_writes(sim, mark=0) -> list:
    """The cap commands sent (value or state), not their queries."""
    return [
        s
        for s in sim.sent[mark:]
        if s.text.startswith("VOLTAGE:LIMIT") and "?" not in s.text
    ]


def no_change(app, path, original, *, journaled=False):
    """The file, memory and the revision as they were. ``journaled``: an intent
    was written and journaled failed; otherwise nothing was journaled."""
    assert path.read_bytes() == original
    assert app.limits_revision["supply"] == 0
    ops = app.journal.operations()
    if journaled:
        assert [op["status"] for op in ops] == ["failed"], ops
    else:
        assert ops == []


def cap(sim, channel):
    state = sim.channels[channel]
    return state.vlimit, state.vlimit_on


async def test_raise_soft_limit_on_a_live_channel(bench, session):
    async with bench() as (app, sim, path, client):
        sim.panel_set("CH1", volts=5.0, amps=0.1)
        panel_on(sim, "CH1")
        state = sim.channels["CH1"]
        kept = (state.volts, state.amps, state.timer_on, state.timer_delay)
        original = path.read_bytes()
        mark = len(sim.sent)
        result = await raise_to(app, client, {"CH1": {"volts": 12.0}})
        assert not result.is_error, text(result)
        assert path.read_bytes() == original.replace(
            b"CH1 = { volts = 5.5", b"CH1 = { volts = 12.0"
        )
        assert load_bench(path).units["supply"].limits["CH1"]["volts"] == 12.0
        assert app.drivers["supply"].ceilings("CH1").volts == 12.0
        assert app.limits_revision["supply"] == 1
        assert cap_writes(sim, mark) == []
        assert (state.volts, state.amps, state.timer_on, state.timer_delay) == kept
        assert "CH1" in sim.live()
        # A raise widens no grant: supply_set_live to 10 V still needs its own
        # approval in the prompt.
        assert app.arming.active(session.token) is None
        assert app.registry.get("supply_set_live").marked
        [op] = app.journal.operations()
        assert op["status"] == "done", op


async def test_raise_moves_a_managed_cap(bench, capped):
    async with bench() as (app, sim, path, client):
        assert cap(sim, capped) == (3.6, True)
        original = path.read_bytes()
        before, after = proposal(app, {capped: {"volts": 5.0}})
        sim.leave_voltage(capped, 3.7)  # it reads off by its switches all the same
        mark = len(sim.sent)
        result = await call_raise(client, before, after)
        assert not result.is_error, text(result)
        data = result.structured_content
        assert cap(sim, capped) == (5.0, True)
        # Every cap command landed on the capped channel, none on another.
        writes = cap_writes(sim, mark)
        assert writes and {s.channel for s in writes} == {capped}, writes
        assert all(cap(sim, ch) == (30.1, False) for ch in sim.channels if ch != capped)
        assert data["caps"][capped] == {"vlimit": 5.0, "on": True, "managed": True}
        assert set(data["caps"]) == set(sim.channels)
        assert data["before"] == before and data["after"] == after
        [op] = app.journal.operations()
        assert (op["effect"], op["route"], op["status"]) == (
            "ENERGIZE",
            "prompt",
            "done",
        )
        assert op["op_id"] == data["op_id"]
        detail = op["detail"]
        assert detail["kind"] == "limits_raise"
        assert detail["before"] == before and detail["after"] == after
        assert detail["reason"] == "a test raise"
        assert detail["caps_read"] == {capped: {"vlimit": 3.6, "on": True}}
        assert detail["sha256_before"] == hashlib.sha256(original).hexdigest()
        assert detail["sha256_after"] == hashlib.sha256(path.read_bytes()).hexdigest()
        outcome = op["outcome_detail"]
        assert outcome["file"] == "written"
        assert outcome["followed"] == {capped: "moved"}
        assert outcome["caps"] == data["caps"]


@pytest.mark.parametrize(
    "case",
    ["live", "master unread", "state unread", "live at recheck", "unknown at recheck"],
)
async def test_raise_refused_on_live_or_unknown(bench, capped, case):
    async with bench() as (app, sim, path, client):
        original = path.read_bytes()
        at_recheck = case.endswith("at recheck")
        if case == "live":
            panel_on(sim, capped)
        elif case == "master unread":
            sim.garble_next("OUTPUT?")
        elif case == "state unread":
            # With the master on (another channel live), both of the channel's own
            # state readings lost: off can't be shown. (Master off is off.)
            panel_on(sim, "CH1")
            sim.garble_next("OUTPUT:ENABLE?")
            sim.garble_next("CHANNEL:OUTPUT?")
        else:
            intent = app.journal.intent

            def then_change(*args, **kwargs):
                op_id = intent(*args, **kwargs)
                if case == "live at recheck":
                    panel_on(sim, capped)
                else:
                    sim.garble_next("OUTPUT?")
                return op_id

            app.journal.intent = then_change
        mark = len(sim.sent)
        result = await raise_to(app, client, {capped: {"volts": 5.0}})
        message = text(result)
        assert result.is_error, message
        assert capped in message and TURN_OFF_FIRST in message, message
        assert cap_writes(sim, mark) == []
        assert cap(sim, capped) == (3.6, True)
        no_change(app, path, original, journaled=at_recheck)
        if not at_recheck:
            assert UNCHANGED in message, message
        else:
            [op] = app.journal.operations()
            assert "the raise was never applied" in json.dumps(op["outcome_detail"])


@pytest.mark.parametrize("unread", ["VOLTAGE:LIMIT?", "VOLTAGE:LIMIT:STATE?"])
async def test_raise_refused_when_its_cap_cannot_be_read(bench, capped, unread):
    async with bench() as (app, sim, path, client):
        original = path.read_bytes()
        sim.garble_next(unread)
        result = await raise_to(app, client, {capped: {"volts": 5.0}})
        assert result.is_error
        assert f"{capped}'s cap couldn't be read" in text(result), text(result)
        assert UNCHANGED in text(result)
        no_change(app, path, original)


@pytest.mark.parametrize(
    ("read", "then"),
    [
        ((3.6, False), (3.6, True)),
        ((3.6, True), (3.6, False)),
        ((3.6, True), (3, True)),
    ],
    ids=["switched on", "switched off", "lowered"],
)
@pytest.mark.parametrize(
    "change", [{"volts": 5.0}, {"supply_volts_cap": False}], ids=["move", "drop"]
)
async def test_raise_refused_when_the_panel_changes_its_cap(
    bench, capped, change, read, then
):
    """The cap changes once the intent is written. It isn't the cap that the raise
    was checked against, so it stays as the panel set it."""
    async with bench() as (app, sim, path, client):
        original = path.read_bytes()
        sim.panel_set_vlimit(capped, *read)
        intent = app.journal.intent

        def then_change(*args, **kwargs):
            op_id = intent(*args, **kwargs)
            sim.panel_set_vlimit(capped, *then)
            return op_id

        app.journal.intent = then_change
        mark = len(sim.sent)
        result = await raise_to(app, client, {capped: change})
        assert result.is_error and f"{capped}'s cap read" in text(result), text(result)
        assert cap_writes(sim, mark) == [] and cap(sim, capped) == then
        no_change(app, path, original, journaled=True)


async def test_raise_switches_a_cap_off(bench, capped):
    async with bench() as (app, sim, path, client):
        sim.panel_set(capped, volts=3.0, amps=0.2)
        original = path.read_bytes()
        refused = await raise_to(app, client, {capped: {"volts": "none"}})
        assert refused.is_error and "a cap needs a number" in text(refused)
        no_change(app, path, original)
        mark = len(sim.sent)
        result = await raise_to(app, client, {capped: {"supply_volts_cap": False}})
        assert not result.is_error, text(result)
        sent = [s.text for s in sim.sent[mark:] if s.channel == capped]
        off = sent.index("VOLTAGE:LIMIT:STATE OFF")
        assert sent[off + 1] == "VOLTAGE:LIMIT:STATE?"  # its own read-back
        assert cap(sim, capped) == (3.6, False)
        assert (sim.channels[capped].volts, sim.channels[capped].amps) == (3.0, 0.2)
        data = result.structured_content
        assert data["caps"][capped] == {"vlimit": 3.6, "on": False, "managed": False}
        assert not app.drivers["supply"]._managed(capped)
        [op] = app.journal.operations()
        assert op["outcome_detail"]["followed"] == {capped: "switched off"}


async def test_raise_keeps_a_tighter_cap(bench, capped, layout):
    async with bench() as (app, sim, _path, client):
        sim.panel_set_vlimit(capped, 2.0, True)
        mark = len(sim.sent)
        result = await raise_to(app, client, {capped: {"volts": 5.0}})
        assert not result.is_error, text(result)
        assert cap(sim, capped) == (2.0, True)
        assert cap_writes(sim, mark) == []
        kept = [n for n in result.structured_content["notices"] if "2.0 V" in n]
        assert kept and "kept" in kept[0] and f"the {layout}" in kept[0], kept
        assert "lower" in kept[0] and "then raise" in kept[0]
        status = await client.call_tool("supply_status", {})
        assert any(
            "2.0 V" in n and "kept" in n for n in status.structured_content["notices"]
        )
        # Lowering to the cap, then raising, moves it: the prompt shows the change.
        lowered = await client.call_tool(LOWER, {"limits": {capped: {"volts": 2.0}}})
        assert not lowered.is_error, text(lowered)
        again = await raise_to(app, client, {capped: {"volts": 5.0}})
        assert not again.is_error, text(again)
        assert cap(sim, capped) == (5.0, True)


@pytest.mark.parametrize("found", [5.0, 6.0])
async def test_raise_never_touches_an_unmanaged_cap(bench, found):
    """A cap the bench file doesn't manage, below the old 5.5 V limit or between
    it and the new 12 V, is left as found."""
    async with bench() as (app, sim, _path, client):
        sim.panel_set_vlimit("CH1", found, True)
        mark = len(sim.sent)
        result = await raise_to(app, client, {"CH1": {"volts": 12.0}})
        assert not result.is_error, text(result)
        assert cap(sim, "CH1") == (found, True)
        assert cap_writes(sim, mark) == []
        data = result.structured_content
        assert data["caps"]["CH1"] == {"vlimit": found, "on": True, "managed": False}
        found = [n for n in data["notices"] if n.startswith("CH1")]
        assert found and "not managed" in found[0] and "still binds" in found[0]


async def test_raise_before_compares_loaded_values(bench, tmp_path, layout):
    """The file's 5.0 loads as a float; a before that spells it as a JSON integer,
    or as the file does, is the policy in force. One that is off by the least
    amount, or spells the number another way ("none"), isn't."""
    five = body(layout).replace("CH1 = { volts = 5.5", "CH1 = { volts = 5.0")
    async with bench(path=write_bench(tmp_path, five)) as (app, _sim, path, client):
        original = path.read_bytes()
        before, after = proposal(app, {"CH1": {"volts": 6.0}})
        assert before["CH1"]["volts"] == 5.0
        for stale in ({"volts": 5.0000001}, {"volts": "none"}, {"amps": 0.5001}):
            wrong = {**before, "CH1": {**before["CH1"], **stale}}
            refused = await call_raise(client, wrong, after)
            assert refused.is_error and NOT_IN_FORCE in text(refused), text(refused)
            no_change(app, path, original)
        as_ints = {**before, "CH1": {**before["CH1"], "volts": 5}}
        result = await call_raise(client, as_ints, after)
        assert not result.is_error, text(result)
        assert app.drivers["supply"].ceilings("CH1").volts == 6.0


async def test_raise_that_changes_nothing(bench):
    async with bench() as (app, sim, path, client):
        original = path.read_bytes()
        before = in_force(app)
        mark = len(sim.sent)
        result = await call_raise(client, before, before)
        assert result.is_error
        assert "nothing changes, so there is nothing to raise" in text(result)
        assert cap_writes(sim, mark) == []
        no_change(app, path, original)


async def test_raise_needs_every_field(bench, capped, layout):
    async with bench() as (app, _sim, path, client):
        original = path.read_bytes()
        before, after = proposal(app, {capped: {"volts": 5.0}})
        # A missing flag is never taken as false: it would switch the cap off.
        flagless = {**after, capped: after[capped].copy()}
        del flagless[capped]["supply_volts_cap"]
        refused = await call_raise(client, before, flagless)
        assert refused.is_error and "supply_volts_cap: field required" in text(refused)
        no_change(app, path, original)
        amp_less = {**before, "CH1": before["CH1"].copy()}
        del amp_less["CH1"]["amps"]
        refused = await call_raise(client, amp_less, after)
        assert refused.is_error and "CH1.amps: field required" in text(refused)
        no_change(app, path, original)
        for side in ("before", "after"):
            partial = {"before": before, "after": after}
            partial[side] = {k: v for k, v in partial[side].items() if k != "CH1"}
            refused = await call_raise(client, **partial)
            assert refused.is_error and "every channel" in text(refused), text(refused)
            no_change(app, path, original)
        if layout == "2220":
            extra = {**after, "CH3": after["CH1"]}
            refused = await call_raise(client, {**before, "CH3": before["CH1"]}, extra)
            assert refused.is_error and "CH3" in text(refused)
            no_change(app, path, original)


@pytest.mark.parametrize(
    "case", ["stale", "above rating", "lower in disguise", "only lowers", "hand-edited"]
)
async def test_raise_refused_on_bad_before_or_rating(bench, case):
    async with bench() as (app, _sim, path, client):
        before, after = proposal(app, {"CH1": {"volts": 12.0}})
        expected = {
            "stale": NOT_IN_FORCE,
            "above rating": "31",
            "lower in disguise": "split it into a lower and a raise",
            "only lowers": "only lowers limits, so it isn't a raise",
            "hand-edited": "changed on disk",
        }[case]
        if case == "stale":
            before = {**before, "CH1": {**before["CH1"], "volts": 6.0}}
        elif case == "above rating":
            after = {**after, "CH1": {**after["CH1"], "volts": 31.0}}
        elif case == "lower in disguise":
            after = {**after, "CH1": {**after["CH1"], "amps": 0.4}}
        elif case == "only lowers":
            after = {**after, "CH1": {**after["CH1"], "volts": 5.0}}
        else:
            path.write_text(path.read_text() + "# hand edit\n")
        original = path.read_bytes()
        result = await call_raise(client, before, after)
        assert result.is_error and expected in text(result), text(result)
        no_change(app, path, original)


@pytest.mark.parametrize("taken", [False, True])
async def test_raise_refused_when_held_or_taken_back(bench, taken):
    async with bench() as (app, sim, path, client):
        original = path.read_bytes()
        if taken:
            app.on_taken_back("supply", "test")
        else:
            other = server.new_session("session B")
            await server.open_connection(app, other)
            await app.lease_call(
                app.leases.reserve, ["supply"], other.token, other.label, 5, "test"
            )
        result = await raise_to(app, client, {"CH1": {"volts": 12.0}})
        message = text(result)
        assert result.is_error and (
            "took the panel back" if taken else "session B"
        ) in (message), message
        if taken:
            assert "bench_reclaim" in message
        no_change(app, path, original)
        if taken:
            mark = len(sim.sent)
            soft = await raise_to(app, client, {"V1+V2": {"volts": 45}})
            # Only the first call appends the connection notices.
            assert soft.is_error and message.startswith(text(soft)), text(soft)
            assert "bench_reclaim" in text(soft)
            assert not sim.sent[mark:]
            no_change(app, path, original)


async def test_raise_writes_wiring(bench):
    async with bench() as (app, _sim, path, client):
        original = path.read_bytes()
        for wiring in ({"CH1": "two\nlines"}, {"CH1": "x" * 201}):
            bad = await raise_to(app, client, {"CH1": {"volts": 12.0}}, wiring=wiring)
            assert bad.is_error and "invalid arguments" in text(bad), text(bad)
            no_change(app, path, original)
        wiring = {"CH1": "12 V motor driver board"}
        result = await raise_to(app, client, {"CH1": {"volts": 12.0}}, wiring=wiring)
        assert not result.is_error, text(result)
        written = load_bench(path).units["supply"]
        assert written.wiring["CH1"] == "12 V motor driver board"
        assert app.config.units["supply"].wiring == written.wiring
        assert b"# what each channel drives" in path.read_bytes()
        [op] = app.journal.operations()
        assert op["detail"]["wiring"] == wiring


async def test_raise_wiring_names_only_the_units_channels(bench, layout):
    if layout != "2220":
        pytest.skip("only the 2220 lacks a channel the schema names")
    async with bench() as (app, sim, path, client):
        original = path.read_bytes()
        mark = len(sim.sent)
        result = await raise_to(
            app, client, {"CH1": {"volts": 12.0}}, wiring={"CH3": "anything"}
        )
        assert result.is_error and "CH3" in text(result)
        assert sim.sent[mark:] == []
        no_change(app, path, original)


@pytest.mark.parametrize(
    "change", [{"volts": 5.0}, {"supply_volts_cap": False}], ids=["move", "drop"]
)
async def test_raise_order(bench, capped, change):
    seq = count()
    async with bench(seq=seq) as (app, sim, _path, client):
        events = []
        intent, on_rename = app.journal.intent, app.bench_file._on_rename

        def journaled(*args, **kwargs):
            op_id = intent(*args, **kwargs)
            events.append(("intent", next(seq)))
            return op_id

        def renamed(*args):
            events.append(("rename", next(seq)))
            return on_rename(*args)

        app.journal.intent = journaled
        app.bench_file._on_rename = renamed
        mark = len(sim.sent)
        result = await raise_to(app, client, {capped: change})
        assert events, text(result)
        writes, journal_at = cap_writes(sim, mark), events[0][1]
        assert [s.text for s in writes if s.seq < journal_at] == []
        assert not result.is_error, text(result)
        assert [kind for kind, _ in events] == ["intent", "rename"]
        rename_at = events[1][1]
        assert writes and all(s.channel == capped for s in writes)
        assert journal_at < rename_at < min(s.seq for s in writes)


async def test_raise_file_write_fails(bench, capped):
    async with bench() as (app, sim, path, client):
        original = path.read_bytes()

        def fail(*args, **kwargs):
            raise BenchFileChanged("changed during commit")

        app.bench_file.commit = fail
        mark = len(sim.sent)
        result = await raise_to(app, client, {capped: {"volts": 5.0}})
        assert result.is_error and "changed during commit" in text(result)
        assert cap_writes(sim, mark) == [] and cap(sim, capped) == (3.6, True)
        assert app.drivers["supply"].ceilings(capped).volts == 3.6
        no_change(app, path, original, journaled=True)
        [op] = app.journal.operations()
        assert op["outcome_detail"]["file"] == "unchanged"


async def test_raise_says_it_cleared_hand_raised_notices(bench):
    async with bench() as (app, _sim, _path, client):
        line = "CH1 volts raised by hand: 5.0 → 5.5"
        app.hand_raised["supply"] = [line]
        app.workers["supply"]._edit_notices(lambda notices: [*notices, line])
        result = await raise_to(app, client, {"CH1": {"volts": 12.0}})
        assert not result.is_error, text(result)
        cleared = [n for n in result.structured_content["notices"] if line in n]
        assert cleared and "cleared" in cleared[0], result.structured_content
        status = await client.call_tool("supply_status", {})
        assert line not in status.structured_content["notices"]


async def test_raise_then_restart_is_no_hand_raise(bench, tmp_path):
    async with bench() as (app, _sim, path, client):
        result = await raise_to(app, client, {"CH1": {"volts": 12.0}})
        assert not result.is_error, text(result)
    async with bench(path=path) as (again, _sim, _path, client):
        assert not again.hand_raised.get("supply")
        assert again.drivers["supply"].ceilings("CH1").volts == 12.0
        status = await client.call_tool("supply_status", {})
        assert not any("by hand" in n for n in status.structured_content["notices"])


async def raised_by_hand(bench, path) -> tuple[list[str], dict]:
    """Start again on the bench file as it is: what both status tools say was raised
    by hand, and the limits in force."""
    async with bench(path=path) as (app, _sim, _path, client):
        report = (await client.call_tool("bench_status", {})).structured_content
        status = (await client.call_tool("supply_status", {})).structured_content
        [shown, again] = (
            [n for n in notices if "by hand" in n]
            for notices in (report["units"][0]["notices"], status["notices"])
        )
        assert shown == again
        return shown, in_force(app)


async def test_stale_editor_save_noticed(bench, capped):
    """After a lower, the file's old bytes are written back, as an editor saving a
    stale buffer would."""
    async with bench() as (_app, _sim, path, client):
        original = path.read_bytes()
        limits = {"CH1": {"volts": 5.0}, capped: {"volts": 3.0}}
        lowered = await client.call_tool(LOWER, {"limits": limits})
        assert not lowered.is_error, text(lowered)
        assert path.read_bytes() != original
    path.write_bytes(original)
    lines, limits = await raised_by_hand(bench, path)
    assert lines == [
        "CH1 volts raised by hand: 5.0 → 5.5",
        f"{capped} volts raised by hand: 3.0 → 3.6",
    ]
    assert (limits["CH1"]["volts"], limits[capped]["volts"]) == (5.5, 3.6)


async def test_hand_edits_noticed_at_start(bench, capped):
    """After a lower, a limit and a managed cap are taken out of the file by hand.
    Until a restart loads that, the lowered limits stay in force and no limit can be
    changed."""
    async with bench() as (app, _sim, path, client):
        lowered = await client.call_tool(LOWER, {"limits": {"CH1": {"volts": 5.0}}})
        assert not lowered.is_error, text(lowered)
        edited = path.read_text()
        for was, now in (
            ("CH1 = { volts = 5.0,", 'CH1 = { volts = "none",'),
            ("supply_volts_cap = true", "supply_volts_cap = false"),
        ):
            assert edited.count(was) == 1, (was, edited)
            edited = edited.replace(was, now)
        path.write_text(edited)
        refused = await client.call_tool(LOWER, {"limits": {"CH1": {"amps": 0.4}}})
        assert refused.is_error and "changed on disk" in text(refused)
        assert len(app.journal.operations()) == 1
        assert in_force(app)["CH1"]["volts"] == 5.0
    lines, limits = await raised_by_hand(bench, path)
    assert lines == [
        'CH1 volts raised by hand: 5.0 → "none"',
        f"{capped} supply_volts_cap raised by hand: true → false",
    ]
    assert limits["CH1"]["volts"] == "none"
    assert limits[capped]["supply_volts_cap"] is False


async def test_last_approvals_per_tool(bench):
    async with bench() as (app, _sim, _path, client):
        on = await client.call_tool(
            "supply_output_on",
            timed(
                {
                    "channels": ["CH1"],
                    "expect": {"CH1": {"volts": 1, "amps": 0.1}},
                    "timer_s": 10,
                }
            ),
        )
        assert not on.is_error, text(on)
        result = await raise_to(app, client, {"CH1": {"volts": 12.0}})
        assert not result.is_error, text(result)
        answer = await client.call_tool("bench_status", {"details": True})
        status = answer.structured_content
        approvals = status["last_approvals"]
        assert set(approvals) == {"supply_output_on", RAISE}
        assert approvals[RAISE]["op_id"] == result.structured_content["op_id"]
        assert approvals["supply_output_on"]["route"] == "prompt"
        shown = render_status(status)
        assert "last approved supply_output_on (prompt):" in shown
        assert f"last approved {RAISE} (prompt):" in shown


async def test_raise_shows_in_bench_log(bench):
    async with bench() as (app, _sim, _path, client):
        result = await raise_to(app, client, {"CH1": {"volts": 12.0}})
        assert not result.is_error, text(result)
        op_id = result.structured_content["op_id"]
        log = await client.call_tool("bench_log", {})
        records = log.structured_content["records"]
        assert any(r["type"] == "limits" and r["op_id"] == op_id for r in records)


async def test_raise_is_marked_and_unarmable(bench):
    async with bench() as (app, _sim, path, client):
        spec = app.registry.get(RAISE)
        assert spec and spec.effect is Effect.ENERGIZE and spec.marked
        assert spec.armable is False
        assert "*CLS" in spec.description
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        assert (tools[RAISE].meta or {}).get(server.REQUIRES) is True
        assert RAISE not in server.UNMARKED.read_text().splitlines()
        original = path.read_bytes()
        before, after = proposal(app, {"CH1": {"volts": 12.0}})
        armed = await client.call_tool(
            "bench_armed_call",
            {
                "tool": RAISE,
                "arguments": {"before": before, "after": after, "reason": "x"},
            },
        )
        assert armed.is_error
        no_change(app, path, original)


@pytest.mark.parametrize("change", [{"volts": 5.0}, {"supply_volts_cap": False}])
async def test_raise_cap_readback_garbled_is_unknown(bench, capped, change):
    """The raise's own read-back of the cap it writes (value, or STATE OFF) is
    spoiled: the file is raised, the cap is unconfirmed, the outcome unknown."""
    async with bench() as (app, sim, path, client):
        driver = app.drivers["supply"]
        forget = driver._forget_cap_reading

        def then_garble(name):
            # Called just before the cap's write: its next query is the read-back.
            forget(name)
            sim.garble_next("VOLTAGE:LIMIT")

        driver._forget_cap_reading = then_garble
        result = await raise_to(app, client, {capped: change})
        message = text(result)
        assert result.is_error and capped in message, message
        assert "could not be confirmed" in message, message
        [policy] = [load_bench(path).units["supply"].limits[capped]]
        assert all(policy[k] == v for k, v in change.items())
        [op] = app.journal.operations()
        assert op["status"] == "unknown", op
        assert op["outcome_detail"]["file"] == "written"
        assert op["outcome_detail"]["followed"] == {capped: "unconfirmed"}


# A waiting turn-off goes before optional cap work (fix round 1, Sol's Important 1)


async def with_a_turn_off_waiting(app, session, stop_tool, write, *, check=True):
    """Run ``write()`` (a limits tool on the supply), hold its sequence just after
    the bench file is written until ``stop_tool``'s item is queued behind it, and
    return both results: ``write``'s, then the turn-off's. Unless ``check`` is
    false (a caller that refuses the turn-off on purpose), check that it
    turned the outputs off."""
    loop = asyncio.get_running_loop()
    written, queued = asyncio.Event(), threading.Event()
    commit, queue = app.commit_bench, app.workers["supply"]._queue
    put = queue.put

    def commit_then_wait(unit, candidate, op_id):
        committed = commit(unit, candidate, op_id)
        loop.call_soon_threadsafe(written.set)
        assert queued.wait(server.WAIT_S), "the turn-off was never queued"
        return committed

    def put_and_signal(item, *args, **kwargs):
        result = put(item, *args, **kwargs)
        if item[0] is Priority.SAFE and item[2].label == stop_tool:
            queued.set()
        return result

    app.commit_bench, queue.put = commit_then_wait, put_and_signal
    try:
        async with connected(app, "legacy", session) as stopper:
            writing = asyncio.create_task(write())
            await asyncio.wait_for(written.wait(), server.WAIT_S)
            sim = app.sims["supply"]
            start = len(sim.received)
            stopped = await stopper.call_tool(stop_tool, {})
            done = await writing
            if check:
                check_stop(sim, stopped, stop_tool)
                assert "OUTPUT OFF" in sim.received[start:]
    finally:
        app.commit_bench, queue.put = commit, put
    return done, stopped


def raise_op(app) -> dict:
    [op] = [
        o for o in app.journal.operations() if o["detail"]["kind"] == "limits_raise"
    ]
    return op


@pytest.mark.parametrize("stop_tool", ["bench_safe", "supply_output_off"])
async def test_a_waiting_turn_off_goes_before_a_raises_cap_work(
    bench, capped, session, stop_tool
):
    """Once the file is written, a turn-off queued for the unit stops the raise's
    cap follow and read-backs: nothing more is sent before OUTPUT OFF, and the
    result and the journal say the file is written and the cap wasn't moved."""
    async with bench() as (app, sim, _path, client):
        sim.panel_set("CH1", volts=5.0)
        panel_on(sim, "CH1")
        # The commands sent from the file's write on (the gate and the recheck
        # read the caps before it).
        commit, marks = app.commit_bench, []

        def commit_and_mark(*args):
            committed = commit(*args)
            marks.append(len(sim.sent))
            return committed

        app.commit_bench = commit_and_mark
        raised, stopped = await with_a_turn_off_waiting(
            app,
            session,
            stop_tool,
            lambda: raise_to(app, client, {capped: {"volts": 5.0}}),
        )
        app.commit_bench = commit
        assert not stopped.is_error, text(stopped)
        assert not sim.live()
        [mark] = marks
        assert cap_writes(sim, mark) == []
        off = next(i for i, s in enumerate(sim.sent[mark:]) if s.text == "OUTPUT OFF")
        assert not [
            s.text
            for s in sim.sent[mark : mark + off]
            if s.text.startswith("VOLTAGE:LIMIT")
        ]
        assert not raised.is_error, text(raised)
        data = raised.structured_content
        [notice] = [n for n in data["notices"] if n.startswith(capped)]
        assert "a turn-off was waiting" in notice and "wasn't moved" in notice, notice
        assert data["caps"] == {}
        assert cap(sim, capped) == (3.6, True)
        op = raise_op(app)
        assert op["status"] == "done", op
        assert op["outcome_detail"]["file"] == "written"
        assert op["outcome_detail"]["followed"] == {capped: "deferred"}
        assert set(op["outcome_detail"]["caps"].values()) == {"not read"}
        # Its next step works: lower to the old limit, then raise again.
        assert "lower its limit to 3.6 V, then raise it again" in notice, notice
        lowered = await client.call_tool(LOWER, {"limits": {capped: {"volts": 3.6}}})
        assert not lowered.is_error, text(lowered)
        again = await raise_to(app, client, {capped: {"volts": 5.0}})
        assert not again.is_error, text(again)
        assert cap(sim, capped) == (5.0, True)


# A raise doesn't silently change a setpoint (fix round 1, Sol's Important 3)


@pytest.mark.parametrize("when", ["gate", "recheck"])
async def test_a_raise_refuses_a_cap_below_the_channels_setpoint(bench, capped, when):
    """An off channel's cap raised at the panel above the policy, with its setpoint
    between the raise's new cap and that one: installing the new cap would lower
    the setpoint, so the raise is refused before anything changes. Each next step
    the refusal gives works."""
    async with bench() as (app, sim, path, client):
        original = path.read_bytes()
        sim.panel_set_vlimit(capped, 6.0, True)
        intent = app.journal.intent
        if when == "gate":
            sim.panel_set(capped, volts=5.5)
        else:
            sim.panel_set(capped, volts=4.0)

            def then_panel(*args, **kwargs):
                op_id = intent(*args, **kwargs)
                sim.panel_set(capped, volts=5.5)
                return op_id

            app.journal.intent = then_panel
        mark = len(sim.sent)
        result = await raise_to(app, client, {capped: {"volts": 5.0}})
        message = text(result)
        assert result.is_error, message
        assert f"{capped}'s setpoint of 5.5 V is above the 5 V cap" in message, message
        assert sim.channels[capped].volts == 5.5
        assert cap_writes(sim, mark) == []
        no_change(app, path, original, journaled=when == "recheck")
        if when == "recheck":
            app.journal.intent = intent
            return
        assert "raise it to at least 5.5 V" in message, message
        assert "supply_configure" in message and "3.6 V or less" in message, message
        # Either next step works: a raise to the setpoint keeps it ...
        to_setpoint = await raise_to(app, client, {capped: {"volts": 5.5}})
        assert not to_setpoint.is_error, text(to_setpoint)
        assert sim.channels[capped].volts == 5.5 and cap(sim, capped) == (5.5, True)


async def test_a_raise_can_go_ahead_once_the_setpoint_is_lowered(bench, capped):
    async with bench() as (app, sim, _path, client):
        sim.panel_set_vlimit(capped, 6.0, True)
        sim.panel_set(capped, volts=5.5)
        refused = await raise_to(app, client, {capped: {"volts": 5.0}})
        assert refused.is_error
        configured = await client.call_tool(
            "supply_configure", {"channels": {capped: {"volts": 3.6}}}
        )
        assert not configured.is_error, text(configured)
        result = await raise_to(app, client, {capped: {"volts": 5.0}})
        assert not result.is_error, text(result)
        assert sim.channels[capped].volts == 3.6 and cap(sim, capped) == (5.0, True)


@pytest.mark.parametrize("when", ["gate", "recheck"])
async def test_a_raise_refuses_when_a_capped_setpoint_cannot_be_read(
    bench, capped, when
):
    async with bench() as (app, sim, path, client):
        original = path.read_bytes()
        intent = app.journal.intent
        if when == "gate":
            sim.garble_next("VOLTAGE?")
        else:

            def then_garble(*args, **kwargs):
                op_id = intent(*args, **kwargs)
                sim.garble_next("VOLTAGE?")
                return op_id

            app.journal.intent = then_garble
        mark = len(sim.sent)
        result = await raise_to(app, client, {capped: {"volts": 5.0}})
        message = text(result)
        assert result.is_error, message
        assert f"{capped}'s voltage setpoint couldn't be read" in message, message
        assert cap_writes(sim, mark) == []
        no_change(app, path, original, journaled=when == "recheck")
        app.journal.intent = intent


@pytest.mark.parametrize("readback", ["read", "garbled"])
async def test_a_setpoint_raised_after_the_recheck_is_reported_lowered(
    bench, capped, readback
):
    """The panel raises the setpoint above the new cap after the recheck (moments
    before the write): the managed cap still goes in at the new limit, and the
    result says the setpoint was lowered, or may have been if it can't be read."""
    async with bench() as (app, sim, _path, client):
        sim.panel_set_vlimit(capped, 6.0, True)
        commit = app.commit_bench
        driver = app.drivers["supply"]
        write_cap = driver._write_cap

        def commit_then_panel(unit, candidate, op_id):
            committed = commit(unit, candidate, op_id)
            sim.panel_set(capped, volts=5.5)
            return committed

        def write_then_garble(*args, **kwargs):
            write_cap(*args, **kwargs)
            sim.garble_next("VOLTAGE?")  # the setpoint's read-back

        app.commit_bench = commit_then_panel
        if readback == "garbled":
            driver._write_cap = write_then_garble
        result = await raise_to(app, client, {capped: {"volts": 5.0}})
        assert not result.is_error, text(result)
        assert sim.channels[capped].volts == 5.0 and cap(sim, capped) == (5.0, True)
        [notice] = [n for n in result.structured_content["notices"] if "setpoint" in n]
        assert f"{capped}'s setpoint was 5.5 V" in notice, notice
        if readback == "read":
            assert "installing the cap lowered it to 5 V" in notice, notice
        else:
            assert "may have lowered it to 5 V" in notice, notice
        assert raise_op(app)["status"] == "done"


# A notice's next step works (fix round 1, Sol's Important 6)


async def test_a_dropped_caps_notice_promises_no_raise_moves_it(bench, capped):
    """Dropping management of a cap tighter than the old limit leaves it on: the
    notice doesn't offer a lower and a raise, which can't move an unmanaged cap."""
    async with bench() as (app, sim, _path, client):
        sim.panel_set_vlimit(capped, 2.0, True)
        dropped = await raise_to(app, client, {capped: {"supply_volts_cap": False}})
        assert not dropped.is_error, text(dropped)
        assert cap(sim, capped) == (2.0, True)
        [notice] = [n for n in dropped.structured_content["notices"] if "2.0 V" in n]
        assert "then raise" not in notice and "lower" not in notice, notice
        assert "no longer manages" in notice and "panel" in notice, notice


async def test_a_cap_left_after_the_rename_gives_a_step_that_moves_it(bench, capped):
    """The channel turns on after the recheck: the raise is already written, so
    'turn it off, then raise' would be refused as changing nothing; the notice
    says what does move it, and that works."""
    async with bench() as (app, sim, _path, client):
        commit = app.commit_bench

        def commit_then_on(unit, candidate, op_id):
            committed = commit(unit, candidate, op_id)
            panel_on(sim, capped)
            return committed

        app.commit_bench = commit_then_on
        result = await raise_to(app, client, {capped: {"volts": 5.0}})
        app.commit_bench = commit
        assert not result.is_error, text(result)
        [notice] = [
            n for n in result.structured_content["notices"] if "wasn't moved" in n
        ]
        assert TURN_OFF_FIRST not in notice, notice
        assert "lower its limit to 3.6 V, then raise it again" in notice, notice
        off = await client.call_tool("supply_output_off", {})
        assert not off.is_error, text(off)
        check_stop(sim, off)
        lowered = await client.call_tool(LOWER, {"limits": {capped: {"volts": 3.6}}})
        assert not lowered.is_error, text(lowered)
        again = await raise_to(app, client, {capped: {"volts": 5.0}})
        assert not again.is_error, text(again)
        assert cap(sim, capped) == (5.0, True)


# The setpoint check is only where the follow writes a cap (fix round 2)


@pytest.mark.parametrize("when", ["gate", "recheck"])
@pytest.mark.parametrize("case", ["off-high", "off-unread", "tighter-unread"])
async def test_a_raise_checks_the_setpoint_only_of_a_cap_it_would_install(
    bench, capped, case, when
):
    """The follow leaves a cap that is switched off and keeps one tighter than the
    old limit. The raise writes neither, so neither's setpoint, high or unread,
    refuses it, whether at the gate or at the recheck (Sol's reproduction, and the
    recheck as well)."""
    async with bench() as (app, sim, _path, client):
        original_cap = (2.0, case == "tighter-unread")
        sim.panel_set_vlimit(capped, *original_cap)
        setpoint = 5.5 if case == "off-high" else 1.0
        sim.panel_set(capped, volts=setpoint)
        intent = app.journal.intent
        if case.endswith("unread") and when == "gate":
            sim.garble_next("VOLTAGE?")
        elif case.endswith("unread"):

            def then_garble(*args, **kwargs):
                op_id = intent(*args, **kwargs)
                sim.garble_next("VOLTAGE?")
                return op_id

            app.journal.intent = then_garble
        mark = len(sim.sent)
        try:
            raised = await raise_to(app, client, {capped: {"volts": 5.0}})
        finally:
            app.journal.intent = intent
        assert not raised.is_error, text(raised)
        assert app.drivers["supply"].ceilings(capped).volts == 5.0
        assert cap_writes(sim, mark) == []
        assert cap(sim, capped) == original_cap
        assert sim.channels[capped].volts == setpoint


# A waiting turn-off goes before the next optional command (fix round 2)


async def stop_after_command(app, sim, session, stop_tool, entry, occurrence, write):
    """Run ``write()``. Once the bench file is written, hold the sequence just after
    the ``occurrence``-th command for catalog ``entry`` (a query's ends in "?")
    until ``stop_tool``'s item is queued behind it. Return ``write``'s result, the
    stop's, and how many commands the sim had received when it was held."""
    loop = asyncio.get_running_loop()
    held, queued = asyncio.Event(), threading.Event()
    commit, queue = app.commit_bench, app.workers["supply"]._queue
    put, send, query = queue.put, SequenceContext.send, SequenceContext.query
    written: list = []
    seen: list = []
    marks: list = []

    def commit_and_note(*args):
        committed = commit(*args)
        written.append(True)
        return committed

    def hold(key):
        if not written or marks:
            return
        seen.append(key)
        if seen.count(entry) == occurrence:
            marks.append(len(sim.sent))
            loop.call_soon_threadsafe(held.set)
            assert queued.wait(server.WAIT_S), "the turn-off was never queued"

    def send_then_hold(self, entry_id, *rest, **kwargs):
        send(self, entry_id, *rest, **kwargs)
        hold(entry_id)

    def query_then_hold(self, entry_id, *rest, **kwargs):
        reply = query(self, entry_id, *rest, **kwargs)
        hold(f"{entry_id}?")
        return reply

    def put_and_signal(item, *args, **kwargs):
        result = put(item, *args, **kwargs)
        if item[0] is Priority.SAFE and item[2].label == stop_tool:
            queued.set()
        return result

    app.commit_bench, queue.put = commit_and_note, put_and_signal
    SequenceContext.send, SequenceContext.query = send_then_hold, query_then_hold
    try:
        async with connected(app, "legacy", session) as stopper:
            writing = asyncio.create_task(write())
            await asyncio.wait_for(held.wait(), server.WAIT_S)
            stopped = await stopper.call_tool(stop_tool, {})
            done = await writing
    finally:
        app.commit_bench, queue.put = commit, put
        SequenceContext.send, SequenceContext.query = send, query
    check_stop(sim, stopped, stop_tool)
    [mark] = marks
    return done, stopped, mark


def optional_before_off(sim, mark) -> list[str]:
    """The setpoint and cap commands sent from ``mark`` until OUTPUT OFF."""
    wire = [s.text for s in sim.sent[mark:]]
    return [c for c in wire[: wire.index("OUTPUT OFF")] if c.startswith("VOLTAGE")]


# Where the stop is queued, after the rename: the command just sent, and how many
# such commands had been sent since. Each cap read reads the setpoint and the cap.
CAP_STOPS = {
    "value-sent": ("voltage.limit", 1),
    "value-read": ("voltage.limit?", 2),
    "state-sent": ("voltage.limit.state", 1),
    "state-read": ("voltage.limit.state?", 2),
    "setpoint-read": ("source.voltage?", 2),
}
# What the notice says each stop left the cap as, given the value written.
STOPPED_AS = {
    "value-sent": "VOLTAGE:LIMIT {v} was sent but not read back, so it holds its old"
    " value or {v} V",
    "value-read": "its value reads back {v} V but it wasn't switched on",
    "state-sent": "its value reads back {v} V and VOLTAGE:LIMIT:STATE ON was sent,"
    " but its state wasn't read back",
    "state-read": "it is installed at {v} V (read back), but its setpoint wasn't"
    " read back",
}


@pytest.mark.parametrize("stop_tool", ["bench_safe", "supply_output_off"])
@pytest.mark.parametrize("stop", ["reading", "last-check", *CAP_STOPS])
async def test_a_waiting_turn_off_stops_a_raise_at_its_next_command(
    bench, capped, layout, session, stop_tool, stop
):
    """A turn-off queued at any point of the raise's cap work once the file is
    written goes before the next command: no more cap or setpoint command is sent
    before OUTPUT OFF, and the result and the journal say what the cap was left
    as, with a next step that doesn't assume a reading it lacks."""
    before_the_value = {
        "reading": ("measure.voltage?", 1),
        # Every channel's output is read, then the capped one's again.
        "last-check": ("channel.output?", 4 if layout == "2230" else 3),
    }
    entry = (before_the_value | CAP_STOPS)[stop]
    async with bench() as (app, sim, _path, client):
        panel_on(sim, "CH1")
        raised, stopped, mark = await stop_after_command(
            app,
            sim,
            session,
            stop_tool,
            *entry,
            lambda: raise_to(app, client, {capped: {"volts": 5.0}}),
        )
        assert not stopped.is_error, text(stopped)
        assert not sim.live()
        assert optional_before_off(sim, mark) == []
        assert not raised.is_error, text(raised)
        data = raised.structured_content
        op = raise_op(app)
        assert (op["status"], op["outcome_detail"]["file"]) == ("done", "written")
        assert set(op["outcome_detail"]["caps"].values()) == {"not read"}
        assert data["caps"] == {}
        followed = op["outcome_detail"]["followed"][capped]
        notices = " ".join(data["notices"])
        assert "a turn-off was waiting" in notices, notices
        # Only a write started but not read back can invalidate the tighter
        # active cap the follow just read under the new policy.
        pending = stop in ("value-sent", "value-read", "state-sent")
        target = f". The target for {capped} is 5 V"
        standing = app.workers["supply"].state.notices
        assert sum(n.endswith(target) for n in standing) == int(pending), standing
        if stop in before_the_value:
            assert (followed, cap(sim, capped)) == ("deferred", (3.6, True))
            assert f"{capped}'s cap wasn't moved" in notices, notices
            return
        assert cap(sim, capped) == (5.0, True)  # what each notice allows
        if stop == "setpoint-read":
            assert followed == "moved", op
            return
        [notice] = [n for n in data["notices"] if n.startswith(f"{capped}'s cap")]
        assert STOPPED_AS[stop].format(v=5) in notice, notice
        if stop == "state-read":
            assert followed == "moved", op
        else:
            assert followed == "stopped", op
            assert "supply_status reads it" in notice, notice
            assert not re.search(r"lower its limit to [\d.]+ V", notice), notice
            assert app.drivers["supply"]._conditions[f"cap-skipped:{capped}"] == notice
            sim.panel_set_vlimit(capped, 5.5, True)  # on, but above the limit
            status = (await client.call_tool("supply_status", {})).structured_content
            assert sum(n.endswith(target) for n in status["notices"]) == 1, status


async def test_a_garbled_cap_read_back_stands_when_a_turn_off_waits(
    bench, capped, session
):
    """The cap's value reads back garbled just as a turn-off is queued: the cap's
    own refusal stands (it could not be confirmed), the setpoint read that would
    follow it yields to the turn-off instead of hiding that refusal, and no more
    cap or setpoint command goes before OUTPUT OFF."""
    async with bench() as (app, sim, _path, client):
        panel_on(sim, "CH1")
        driver = app.drivers["supply"]
        forget = driver._forget_cap_reading

        def forget_then_garble(name):
            sim.garble_next("VOLTAGE:LIMIT?")  # the write's own read-back
            return forget(name)

        driver._forget_cap_reading = forget_then_garble
        try:
            raised, stopped, mark = await stop_after_command(
                app,
                sim,
                session,
                "supply_output_off",
                "voltage.limit?",
                2,
                lambda: raise_to(app, client, {capped: {"volts": 5.0}}),
            )
        finally:
            driver._forget_cap_reading = forget
        assert not stopped.is_error, text(stopped)
        assert not sim.live()
        assert optional_before_off(sim, mark) == []
        assert raised.is_error
        message = text(raised)
        assert f"{capped}'s cap at 5 V could not be confirmed" in message, message
        assert "couldn't be verified" in message, message
        op = raise_op(app)
        assert (op["status"], op["outcome_detail"]["file"]) == ("unknown", "written")
        assert op["outcome_detail"]["followed"][capped] == "unconfirmed"
        assert set(op["outcome_detail"]["caps"].values()) == {"not read"}


# A next step names no target it can't stand behind (fix round 2)


def garble_caps_after_the_rename(
    app, sim, capped, *, read_back: bool, unread="VOLTAGE:LIMIT?"
):
    """Garble the follow's cap reading once the file is written, and with
    ``read_back`` the read-back's too. Returns a function that undoes it."""
    driver = app.drivers["supply"]
    commit, read_caps = app.commit_bench, driver._read_caps

    def commit_then_garble(*args):
        written = commit(*args)
        sim.garble_next(unread)
        return written

    def garble_then_read(ctx, channels):
        if channels == [capped]:
            sim.garble_next("VOLTAGE:LIMIT?")
        return read_caps(ctx, channels)

    app.commit_bench = commit_then_garble
    if read_back:
        driver._read_caps = garble_then_read

    def undo():
        app.commit_bench, driver._read_caps = commit, read_caps

    return undo


async def follow_the_step(app, client, capped, to: float) -> None:
    lowered = await client.call_tool(LOWER, {"limits": {capped: {"volts": to}}})
    assert not lowered.is_error, text(lowered)
    again = await raise_to(app, client, {capped: {"volts": 5.0}})
    assert not again.is_error, text(again)


@pytest.mark.parametrize("unread", ["VOLTAGE:LIMIT?", "VOLTAGE:LIMIT:STATE?"])
async def test_a_cap_unread_in_the_follow_gets_the_step_of_its_read_back(
    bench, capped, unread
):
    """The follow can't read a 2 V cap, kept tighter than the old 3.6 V limit, or
    can't read whether it is on. But the read-back reads it: the step names 2 V, from
    that reading, not the old limit, and following it moves the cap (Sol's
    reproduction)."""
    async with bench() as (app, sim, _path, client):
        sim.panel_set_vlimit(capped, 2.0, True)
        sim.panel_set(capped, volts=1.0, amps=0.1)
        undo = garble_caps_after_the_rename(
            app, sim, capped, read_back=False, unread=unread
        )
        try:
            first = await raise_to(app, client, {capped: {"volts": 5.0}})
        finally:
            undo()
        assert not first.is_error, text(first)
        data = first.structured_content
        assert data["caps"][capped]["vlimit"] == 2.0
        [notice] = [n for n in data["notices"] if "wasn't moved" in n]
        step = re.search(r"lower its limit to ([\d.]+) V, then raise", notice)
        assert step is not None and float(step[1]) == 2.0, notice
        assert app.drivers["supply"]._conditions[f"cap-skipped:{capped}"] == notice
        await follow_the_step(app, client, capped, float(step[1]))
        assert cap(sim, capped) == (5.0, True), notice


async def test_a_cap_never_read_after_the_rename_gets_no_invented_target(bench, capped):
    """Neither the follow nor the read-back reads the cap: the step names no
    voltage and points to supply_status. Lowering to what status reads (2 V here),
    then raising, moves it."""
    async with bench() as (app, sim, _path, client):
        sim.panel_set_vlimit(capped, 2.0, True)
        sim.panel_set(capped, volts=1.0, amps=0.1)
        undo = garble_caps_after_the_rename(app, sim, capped, read_back=True)
        try:
            first = await raise_to(app, client, {capped: {"volts": 5.0}})
        finally:
            undo()
        notices = first.structured_content["notices"] if not first.is_error else []
        message = " ".join(notices) or text(first)
        [notice] = [n for n in notices if "wasn't moved" in n] or [message]
        assert not re.search(r"lower its limit to [\d.]+ V", notice), notice
        assert "3.6 V, then raise" not in notice, notice
        assert "supply_status reads it" in notice, notice
        status = await client.call_tool("supply_status", {})
        assert not status.is_error, text(status)
        assert cap(sim, capped) == (2.0, True)  # what status reads
        await follow_the_step(app, client, capped, 2.0)
        assert cap(sim, capped) == (5.0, True)


async def test_a_kept_caps_step_lists_none_of_the_calls_checks(bench, capped):
    """A 2 V cap is kept, tighter than the old 3.6 V limit. Its step names the
    limit and the calls, and no partial list of their checks: here a current
    setpoint above the 0.3 A limit makes the lower refuse, and that refusal says
    what to do. Sol's version expects the lower to go through as it stands; it
    can't without the lower no longer checking every setpoint against the limits
    it writes, which this round doesn't weaken."""
    async with bench() as (app, sim, _path, client):
        sim.panel_set_vlimit(capped, 2.0, True)
        sim.panel_set(capped, volts=1.0, amps=0.4)
        raised = await raise_to(app, client, {capped: {"volts": 5.0}})
        assert not raised.is_error, text(raised)
        [notice] = [n for n in raised.structured_content["notices"] if "was kept" in n]
        assert "lower its limit to 2 V, then raise it again" in notice, notice
        assert "each says what it needs first" in notice, notice
        assert "setpoint" not in notice and " off" not in notice, notice
        refused = await client.call_tool(LOWER, {"limits": {capped: {"volts": 2.0}}})
        assert refused.is_error
        assert "setpoint of 0.4 A exceeds the proposed 0.3 A limit" in text(refused)
        assert "supply_configure" in text(refused)
        configured = await client.call_tool(
            "supply_configure", {"channels": {capped: {"amps": 0.3}}}
        )
        assert not configured.is_error, text(configured)
        await follow_the_step(app, client, capped, 2.0)
        assert cap(sim, capped) == (5.0, True)


# A raise to "none", or one that drops the cap, finishes after the rename (fix
# round 3)


@pytest.mark.parametrize(
    "case", ["kept", "deferred", "stopped", "unread", "state unread"]
)
@pytest.mark.parametrize("volts", ["none", 5.0])
async def test_a_raise_that_drops_the_cap_finishes_after_the_rename(
    bench, capped, session, case, volts
):
    """A raise that stops managing the cap, to a number or to "none", gets past
    the rename on every path that leaves the cap: one kept tighter, one a
    waiting turn-off deferred or stopped, one whose value or state the follow
    couldn't read. Its result and journal say done, and no notice shows "none" as a
    voltage (Astra's reproduction, with that last check added)."""
    async with bench() as (app, sim, path, client):
        panel_on(sim, "CH1")

        async def write():
            return await raise_to(
                app, client, {capped: {"volts": volts, "supply_volts_cap": False}}
            )

        if case == "kept":
            sim.panel_set_vlimit(capped, 2.0, True)
            result = await write()
        elif case.endswith("unread"):
            query = "VOLTAGE:LIMIT" + (":STATE?" if case == "state unread" else "?")
            undo = garble_caps_after_the_rename(
                app, sim, capped, read_back=False, unread=query
            )
            try:
                result = await write()
            finally:
                undo()
        else:
            if case == "deferred":
                result, stop = await with_a_turn_off_waiting(
                    app, session, "bench_safe", write
                )
            else:
                result, stop, mark = await stop_after_command(
                    app, sim, session, "bench_safe", "voltage.limit.state", 1, write
                )
                assert optional_before_off(sim, mark) == []
            assert not stop.is_error and not sim.live()
        if volts == "none":
            assert 'volts = "none"' in path.read_text()
        assert app.drivers["supply"].policy(capped)["volts"] == volts
        assert cap(sim, capped) == (2 if case == "kept" else 3.6, case != "stopped")
        op = raise_op(app)
        assert not result.is_error, text(result)
        assert op["status"] == "done", op
        followed = op["outcome_detail"]["followed"][capped]
        assert followed == ("left" if case.endswith("unread") else case), op
        assert "none V" not in text(result), text(result)


def raise_ops(app) -> list[dict]:
    return [
        o for o in app.journal.operations() if o["detail"]["kind"] == "limits_raise"
    ]


async def test_a_raise_cant_keep_a_cap_managed_at_none(bench, capped):
    """The other half of the class: a managed cap at "none" can't be asked for,
    so after the rename a "none" limit always comes with a dropped cap. It is
    refused before anything is read or written."""
    async with bench() as (app, sim, path, client):
        panel_on(sim, "CH1")
        driver = app.drivers["supply"]
        file, policy = path.read_text(), driver.policy(capped)
        result = await raise_to(app, client, {capped: {"volts": "none"}})
        assert result.is_error
        assert "a cap needs a number for volts" in text(result), text(result)
        assert path.read_text() == file
        assert driver.policy(capped) == policy
        assert not [o for o in raise_ops(app) if o["status"] == "done"]
        assert cap(sim, capped) == (3.6, True)
