"""bench_reclaim, bench_status's remote state and bench_arm's refusal (Task 32;
Design 5.2, remote while held).

The user's way back after a takeover: bench_reclaim, marked, so the user approves
each call in Claude Code's prompt. It ends the takeover record and sends nothing; the
next write takes remote under Task 31's rule, re-checking the caps first as on_connect
does (revision 3.6). Each test runs a whole simulated App as test_remote_hold does;
the takeover is A's held write, the user's Menu key, then A's refused write.
"""

import json
from unittest.mock import patch

import anyio
import anyio.from_thread
import pytest
import test_remote_hold as remote
import test_server as srv
from mcp import Client

from beamfind.app import App
from beamfind.bench_tools import ArmArgs, BenchStatus, _bench_arm
from beamfind.daemon import permissions
from beamfind.instruments.base import CallContext
from beamfind.journal import JournalError
from beamfind.server import build_server
from beamfind.workers import TAKEN_BACK, Authority, Refused
from tests.output_audit import check_safe

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("output_audit")]

# Fixtures from test_server and test_remote_hold.
session = srv.session
example_config = srv.example_config
clock = srv.clock
app = srv.app
bench = remote.bench

ok = remote.ok
take_back = remote.take_back
SUPPLY = remote.SUPPLY
CONFIGURE = remote.CONFIGURE
ARM = remote.ARM
REMOTE_FIELD = (
    "remote mode as last left or found: local; held (left in remote while a session"
    " holds it); taken_back (the user took the panel back: writes are refused until"
    " bench_reclaim); or unknown (after a fault, or where only the instrument's own key"
    " ends remote). A press of the instrument's local key shows at its next call."
)


def unit(status: dict) -> dict:
    [found] = [u for u in status["units"] if u["name"] == "supply"]
    return found


def takeover_notices(app: App) -> list[str]:
    return [n for n in app.workers["supply"].state.notices if n.startswith(TAKEN_BACK)]


@pytest.mark.parametrize("mode", srv.MODES)
async def test_bench_reclaim_is_marked_and_never_unmarked(mode, app, session):
    """Marked from its first release, like bench_arm: Claude Code asks the user
    before every call. No grant covers it: bench_armed_call refuses it."""
    async with Client(server=build_server(app), mode=mode) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
        armed = await c.call_tool(
            "bench_armed_call", {"tool": "bench_reclaim", "arguments": SUPPLY}
        )
    listed = tools["bench_reclaim"]
    assert listed.meta[srv.REQUIRES] is True
    assert listed.annotations.read_only_hint is False
    assert "bench_reclaim" not in srv.UNMARKED.read_text().splitlines()
    allowed = permissions(app)["permissions"]["allow"]
    assert not [rule for rule in allowed if rule.endswith("__bench_reclaim")]
    assert armed.is_error
    assert "bench_reclaim cannot run under an arming grant" in srv.text(armed)
    assert app.leases.taken_back("supply") is None


async def test_reclaim_lets_the_next_write_take_remote(bench, session):
    build, _, sim = bench
    async with (
        srv.running(build(), session) as app,
        srv.connected(app, "legacy", session) as a,
    ):
        await take_back(app, a, sim)
        assert takeover_notices(app)
        mark = len(sim.received)
        result = await ok(a, "bench_reclaim", SUPPLY)
        assert result["reclaimed"] == ["supply"]
        assert result["not_taken_back"] == []
        await srv.settle(app)
        assert sim.received[mark:] == []  # it sends nothing
        assert sim.remote is False
        assert app.leases.taken_back("supply") is None
        assert app.leases.snapshot() == []  # and reserves nothing
        status = await ok(a, "bench_status")
        assert not [n for n in unit(status)["notices"] if n.startswith(TAKEN_BACK)]
        await ok(a, "supply_configure", CONFIGURE)
        await srv.settle(app)
        assert sim.remote is True
        assert app.workers["supply"].state.remote == "held"


async def test_reclaim_of_units_not_taken_back(bench, session):
    build, _, sim = bench
    async with (
        srv.running(build(), session) as app,
        srv.connected(app, "legacy", session) as a,
    ):
        await srv.settle(app)
        mark = len(sim.received)
        result = await ok(a, "bench_reclaim", SUPPLY)
        assert result["reclaimed"] == []
        assert result["not_taken_back"] == ["supply"]
        log = await ok(a, "bench_log", {"limit": 200})
        await srv.settle(app)
        assert sim.received[mark:] == []
    assert not [r for r in log["records"] if r["type"] == "reclaimed"]


async def test_reclaim_refuses_unknown_units_and_bad_lists(app, session):
    sim = app.sims["supply"]
    mark = len(sim.received)
    async with Client(server=build_server(app), mode="legacy") as c:
        unknown = await c.call_tool("bench_reclaim", {"instruments": ["nope"]})
        empty = await c.call_tool("bench_reclaim", {"instruments": []})
        twice = await c.call_tool(
            "bench_reclaim", {"instruments": ["supply", "supply"]}
        )
        log = await c.call_tool("bench_log", {"limit": 200})
    assert unknown.is_error
    assert "'nope' isn't in the bench file" in srv.text(unknown)
    assert "The instruments are supply" in srv.text(unknown)
    for refused in (empty, twice):
        assert refused.is_error
        assert srv.text(refused).startswith("bench_reclaim: invalid arguments: ")
    assert "name each instrument once" in srv.text(twice)
    assert sim.received[mark:] == []
    records = log.structured_content["records"]
    assert not [r for r in records if r["type"] == "reclaimed"]


async def test_reclaim_is_refused_while_draining(bench, session):
    """The server's draining refusal applies to bench_reclaim as to any tool."""
    build, _, sim = bench
    async with (
        srv.running(build(), session) as app,
        srv.connected(app, "legacy", session) as a,
    ):
        await take_back(app, a, sim)
        app.draining = True
        try:
            refused = await a.call_tool("bench_reclaim", SUPPLY)
        finally:
            app.draining = False
        assert refused.is_error and srv.text(refused) == srv.RESTARTING
        assert app.leases.taken_back("supply") is not None
        assert takeover_notices(app)


async def test_reclaim_journals_who_approved_it(bench, session):
    build, _, sim = bench
    async with (
        srv.running(build(), session) as app,
        srv.connected(app, "legacy", session) as a,
    ):
        await take_back(app, a, sim)
        since = app.leases.taken_back("supply")["since_epoch"]
        await ok(a, "bench_reclaim", SUPPLY)
        log = await ok(a, "bench_log", {"limit": 200})
    [event] = [r for r in log["records"] if r["type"] == "reclaimed"]
    assert event["unit"] == "supply"
    assert event["session_id"] == session.public_id
    assert event["detail"] == {"since_epoch": since}
    assert session.token not in json.dumps(event)


async def test_reclaim_that_cannot_be_saved_reclaims_nothing(bench, session):
    build, _, sim = bench
    async with (
        srv.running(build(), session) as app,
        srv.connected(app, "legacy", session) as a,
    ):
        await take_back(app, a, sim)
        full = OSError(28, "No space left on device")
        with patch.object(app.leases, "_save", side_effect=full):
            refused = await a.call_tool("bench_reclaim", SUPPLY)
        assert refused.is_error
        assert srv.text(refused).startswith(
            "the reclaim couldn't be saved (No space left on device), so nothing was"
            " reclaimed"
        )
        assert app.leases.taken_back("supply") is not None
        assert takeover_notices(app)
        again = await a.call_tool("supply_configure", CONFIGURE)
        assert again.is_error and srv.text(again).startswith(TAKEN_BACK)
        log = await ok(a, "bench_log", {"limit": 200})
        await srv.settle(app)
        assert not sim.remote
    assert not [r for r in log["records"] if r["type"] == "reclaimed"]


@pytest.mark.parametrize("failure", ["journal", "unexpected"])
async def test_a_reclaim_saved_stands_if_its_record_fails(bench, session, failure):
    """Once saved, the reclaim stands: an audit log that can't record it, or an
    unexpected failure after the save, is a note on the result, not an error."""
    build, _, sim = bench
    error = (
        JournalError("audit.jsonl: can't write it: I/O error")
        if failure == "journal"
        else RuntimeError("a bug after the save")
    )
    async with (
        srv.running(build(), session) as app,
        srv.connected(app, "legacy", session) as a,
    ):
        await take_back(app, a, sim)
        with patch.object(app.journal, "event", side_effect=error):
            result = await ok(a, "bench_reclaim", SUPPLY)
        assert result["reclaimed"] == ["supply"]
        assert app.leases.taken_back("supply") is None
        assert takeover_notices(app) == []
        [note] = result["notes"]
        assert note.startswith("the reclaim of supply is saved, but ")
        shown = "I/O error" if failure == "journal" else srv.INTERNAL
        assert shown in note
        assert "a bug" not in note
        await ok(a, "supply_configure", CONFIGURE)


async def test_reclaim_lasts_across_a_restart(bench, session):
    build, _, sim = bench
    async with (
        srv.running(build(), session) as app,
        srv.connected(app, "legacy", session) as a,
    ):
        await take_back(app, a, sim)
        await ok(a, "bench_reclaim", SUPPLY)
    async with srv.running(build(), session) as app:
        await srv.settle(app)
        assert app.leases.taken_back("supply") is None
        assert takeover_notices(app) == []
        async with srv.connected(app, "legacy", session) as a:
            await ok(a, "supply_configure", CONFIGURE)
        await srv.settle(app)
        assert sim.remote


@pytest.mark.parametrize(
    "layout", [remote.LAYOUT_2230, remote.LAYOUT_2220], ids=["2230", "2220"]
)
async def test_reclaim_reinstalls_caps_turned_off_at_the_panel(
    example_config, session, layout
):
    """Revision 3.6 (bench, 2026-12-11): a panel Combine and back leaves CH1's and
    CH2's caps at 10.5 V, off, and the user may do just that during a takeover. So
    the first write after bench_reclaim re-checks the caps as on_connect does, before
    its own steps. The reclaim itself sends nothing, and neither a read nor
    bench_safe installs anything."""
    build, _, sim = remote.bench_on(example_config, layout)
    async with (
        srv.running(build(), session) as app,
        srv.connected(app, "legacy", session) as a,
    ):
        driver = app.drivers["supply"]  # the bounds, "none" resolved
        await take_back(app, a, sim)
        sim.panel_combine("SERIES")
        sim.panel_combine("NONE")
        sim.panel_enable("CH2", False)  # leaving the combine enabled it
        for name in ("CH1", "CH2"):
            channel = sim.channels[name]
            assert (channel.vlimit, channel.vlimit_on) == (10.5, False)
        mark = len(sim.received)
        await ok(a, "bench_reclaim", SUPPLY)
        assert sim.received[mark:] == []
        await ok(a, "supply_status")
        check_safe(sim, await ok(a, "bench_safe"))  # nor does turning off
        await srv.settle(app)
        for name in ("CH1", "CH2"):
            assert sim.channels[name].vlimit_on is False, name
        mark = len(sim.received)
        await ok(a, "supply_configure", CONFIGURE)
        await srv.settle(app)
        for name in ("CH1", "CH2"):
            channel = sim.channels[name]
            assert channel.vlimit == driver.ceilings(name).volts, name
            assert channel.vlimit_on is True, name
        sent = sim.received[mark:]
        caps = [i for i, m in enumerate(sent) if m.startswith("VOLTAGE:LIMIT ")]
        settings = [i for i, m in enumerate(sent) if m.startswith("VOLTAGE ")]
        assert caps and settings
        assert max(caps) < min(settings), sent
        assert sim.channels["CH1"].volts == CONFIGURE["channels"]["CH1"]["volts"]
        assert sim.remote
        notices = app.workers["supply"].state.notices
        assert any(n.startswith("CH1 cap 10.5 V (off) → ") for n in notices), notices
        # Once: the write after it doesn't check them again.
        mark = len(sim.received)
        await ok(a, "supply_configure", CONFIGURE)
        await srv.settle(app)
        assert not [m for m in sim.received[mark:] if m.startswith("VOLTAGE:LIMIT ")]


async def test_a_read_after_bench_safe_leaves_the_re_check_to_the_next_write(
    bench, session
):
    """Task 32 M6: bench_safe's item must not use up the post-reclaim re-check. If
    it did, the next item, even a read, would run on_connect and install the caps,
    which a read never does. After a reclaim, bench_safe, then supply_status: no cap
    is written; the next write re-checks them."""
    build, _, sim = bench
    async with (
        srv.running(build(), session) as app,
        srv.connected(app, "legacy", session) as a,
    ):
        await take_back(app, a, sim)
        sim.panel_set_vlimit("CH1", 10.5, False)  # changed while it was the user's
        await ok(a, "bench_reclaim", SUPPLY)
        check_safe(sim, await ok(a, "bench_safe"))
        mark = len(sim.received)
        await ok(a, "supply_status")
        await srv.settle(app)
        sent = sim.received[mark:]
        assert not [m for m in sent if m.startswith("VOLTAGE:LIMIT ")], sent
        assert sim.channels["CH1"].vlimit_on is False
        await ok(a, "supply_configure", CONFIGURE)
        await srv.settle(app)
        limit = app.drivers["supply"].ceilings("CH1").volts
        assert (sim.channels["CH1"].vlimit, sim.channels["CH1"].vlimit_on) == (
            limit,
            True,
        )


# The reclaim's windows (backlog 1; final review F11 and F12, Task 32 M1 and M2,
# the review's reproductions A, B and D)


def caps_turned_off_at_the_panel(sim) -> None:
    """A panel Combine and back (revision 3.6): CH1's and CH2's caps at 10.5 V, off."""
    sim.panel_combine("SERIES")
    sim.panel_combine("NONE")
    sim.panel_enable("CH2", False)  # leaving the combine enabled it
    assert sim.channels["CH1"].vlimit_on is False


async def _call(client, name: str, args: dict):
    return await client.call_tool(name, args)


def caps_written(sent: list[str]) -> list[str]:
    """The cap writes (not reads) among ``sent``."""
    return [m for m in sent if m.startswith(("VOLTAGE:LIMIT ", "VOLTAGE:LIMIT:STATE "))]


async def test_a_write_between_the_reclaims_save_and_reclaimed_re_checks(
    bench, session
):
    """Reproduction A (F12, Task 32 M1): a write let in after the reclaim's save, but
    before ``reclaimed`` runs, used to skip the cap re-check, leaving it to the
    write after. The takeover marked the re-check as it was recorded, so this write
    runs it, before its own setting, and the write after doesn't."""
    build, _, sim = bench
    async with (
        srv.running(build(), session) as app,
        srv.connected(app, "legacy", session) as a,
    ):
        driver = app.drivers["supply"]  # the bounds, "none" resolved
        await take_back(app, a, sim)
        caps_turned_off_at_the_panel(sim)
        worker = app.workers["supply"]
        original = worker.reclaimed
        seen: dict = {}

        def late(count: int) -> bool:
            mark = len(sim.received)
            seen["write"] = anyio.from_thread.run(
                _call, a, "supply_configure", CONFIGURE
            )
            seen["sent"] = list(sim.received[mark:])
            return original(count)

        worker.reclaimed = late
        try:
            await ok(a, "bench_reclaim", SUPPLY)
        finally:
            worker.reclaimed = original
        assert not seen["write"].is_error, srv.text(seen["write"])
        sent = seen["sent"]
        caps = [i for i, m in enumerate(sent) if m.startswith("VOLTAGE:LIMIT ")]
        settings = [i for i, m in enumerate(sent) if m.startswith("VOLTAGE ")]
        assert caps and settings, sent
        assert max(caps) < min(settings), sent
        for name in ("CH1", "CH2"):
            channel = sim.channels[name]
            assert (channel.vlimit, channel.vlimit_on) == (
                driver.ceilings(name).volts,
                True,
            )
        assert takeover_notices(app) == []
        mark = len(sim.received)
        await ok(a, "supply_configure", CONFIGURE)
        await srv.settle(app)
        assert caps_written(sim.received[mark:]) == []  # once


@pytest.mark.parametrize("lands", ["after the save", "before reclaimed"])
async def test_a_takeover_in_the_reclaims_window_keeps_its_notice(
    bench, session, lands
):
    """Reproduction B (F11, Task 32 M2): after the reclaim's save, A's write takes
    remote, the user presses Menu, and A's next write is refused: a new takeover,
    landing as the save returns or just before ``reclaimed``. Its notice used to be
    withdrawn with the old one's, and a stray re-check mark made the next (refused)
    write send SYSTEM:REMOTE and cap writes to the unit the user holds. Now the
    count bench_reclaim read before its save has moved, so the notice stands, and a
    refused write sends nothing."""
    build, _, sim = bench
    async with (
        srv.running(build(), session) as app,
        srv.connected(app, "legacy", session) as a,
    ):
        await take_back(app, a, sim)
        worker = app.workers["supply"]
        original = worker.reclaimed
        save = app.leases.reclaim
        seen: dict = {}

        def take_over_again() -> None:
            first = anyio.from_thread.run(_call, a, "supply_configure", CONFIGURE)
            assert not first.is_error, srv.text(first)
            assert sim.remote
            sim.press_menu()
            seen["second"] = anyio.from_thread.run(
                _call, a, "supply_configure", CONFIGURE
            )

        def saved_then(units: list[str]) -> list[str]:
            cleared = save(units)
            take_over_again()
            return cleared

        def late(count: int) -> bool:
            if lands == "before reclaimed":
                take_over_again()
            seen["withdrawn"] = original(count)
            return seen["withdrawn"]

        worker.reclaimed = late
        try:
            with patch.object(
                app.leases, "reclaim", saved_then if lands == "after the save" else save
            ):
                result = await ok(a, "bench_reclaim", SUPPLY)
        finally:
            worker.reclaimed = original
        assert result["reclaimed"] == ["supply"]
        second = seen["second"]
        assert second.is_error and srv.text(second).startswith(TAKEN_BACK)
        assert seen["withdrawn"] is False
        [note] = result["notes"]
        assert "a takeover of supply was recorded while it was reclaimed" in note
        # The new takeover stands, in the leases and in its notice.
        assert app.leases.taken_back("supply") is not None
        assert takeover_notices(app)
        assert unit(await ok(a, "bench_status"))["remote"] == "taken_back"
        # The next write, refused, sends nothing to the unit the user holds.
        caps_turned_off_at_the_panel(sim)
        await srv.settle(app)
        mark = len(sim.received)
        refused = await a.call_tool("supply_configure", CONFIGURE)
        await srv.settle(app)
        sent = sim.received[mark:]
        assert refused.is_error and srv.text(refused).startswith(TAKEN_BACK)
        assert "SYSTEM:REMOTE" not in sent and caps_written(sent) == [], sent
        assert sent == [], sent
        assert not sim.remote
        assert sim.channels["CH1"].vlimit_on is False
        # Once the user reclaims it again, the first write re-checks the caps.
        again = await ok(a, "bench_reclaim", SUPPLY)
        assert again["notes"] == [] and takeover_notices(app) == []
        mark = len(sim.received)
        await ok(a, "supply_configure", CONFIGURE)
        assert caps_written(sim.received[mark:])
        assert sim.channels["CH1"].vlimit_on is True


async def test_a_takeover_the_reclaims_save_ended_leaves_no_notice(bench, session):
    """Backlog 1's review (Opus Minor 1, Grok's Minor; Opus's probe P1): A holds the
    supply, not taken back, and the user approves bench_reclaim. Between its count
    read and its save, the user presses Menu and A's write records a takeover,
    which the save then ends. The count moved, but the leases record no takeover:
    its notice goes too, so nothing says writes are refused while they aren't."""
    build, _, sim = bench
    async with (
        srv.running(build(), session) as app,
        srv.connected(app, "legacy", session) as a,
    ):
        await ok(a, "supply_configure", CONFIGURE)  # held, not taken back
        await srv.settle(app)
        assert sim.remote
        save = app.leases.reclaim

        def takeover_then_save(units: list[str]) -> list[str]:
            sim.press_menu()
            refused = anyio.from_thread.run(_call, a, "supply_configure", CONFIGURE)
            assert refused.is_error and srv.text(refused).startswith(TAKEN_BACK)
            assert app.leases.taken_back("supply") is not None
            assert takeover_notices(app)
            return save(units)

        with patch.object(app.leases, "reclaim", takeover_then_save):
            result = await ok(a, "bench_reclaim", SUPPLY)
        assert result["reclaimed"] == ["supply"]
        assert result["notes"] == []
        assert app.leases.taken_back("supply") is None
        assert takeover_notices(app) == []
        status = unit(await ok(a, "bench_status"))
        assert status["remote"] != "taken_back"
        assert not any(n.startswith(TAKEN_BACK) for n in status["notices"])
        # As after any reclaim, the next write takes remote and re-checks the caps,
        # which the user may have changed at the panel meanwhile.
        caps_turned_off_at_the_panel(sim)
        mark = len(sim.received)
        await ok(a, "supply_configure", CONFIGURE)
        assert caps_written(sim.received[mark:])
        assert sim.channels["CH1"].vlimit_on is True
        assert sim.remote


@pytest.mark.parametrize("reclaim", ["before", "after"])
async def test_a_reclaim_at_a_writes_hold_lookup_never_skips_the_re_check(
    bench, session, reclaim
):
    """Reproduction D (Task 32 M1): the reclaim's save lands at a write's first hold
    lookup, the one that decides it. Before that lookup answers ("before"): the
    write used to have read the re-check mark already, found none, and wrote
    without the re-check; now that lookup decides it, so the write runs the re-check
    before its own setting. Just after it answers ("after"): the write found the
    unit taken back, and that answer stands for the whole item (begin_write doesn't
    look again), so it is refused with nothing sent, and the next write re-checks."""
    build, _, sim = bench
    async with (
        srv.running(build(), session) as app,
        srv.connected(app, "legacy", session) as a,
    ):
        await take_back(app, a, sim)
        caps_turned_off_at_the_panel(sim)
        worker = app.workers["supply"]
        hold = worker._hold
        lookups: list[str] = []

        def save_the_reclaim() -> None:
            seen = worker.takeovers()
            assert app.leases.reclaim(["supply"]) == ["supply"]
            assert worker.reclaimed(seen)

        def hold_then_reclaim(unit: str) -> str:
            first = not lookups
            if first and reclaim == "before":
                save_the_reclaim()
            answer = hold(unit)
            if first and reclaim == "after":
                save_the_reclaim()
            lookups.append(answer)
            return answer

        worker._hold = hold_then_reclaim
        await srv.settle(app)
        mark = len(sim.received)
        try:
            write = await a.call_tool("supply_configure", CONFIGURE)
            await srv.settle(app)
        finally:
            worker._hold = hold
        sent = sim.received[mark:]
        if reclaim == "before":
            assert not write.is_error, srv.text(write)
            caps = [i for i, m in enumerate(sent) if m.startswith("VOLTAGE:LIMIT ")]
            settings = [i for i, m in enumerate(sent) if m.startswith("VOLTAGE ")]
            assert caps and settings and max(caps) < min(settings), sent
        else:
            assert lookups[0] == "taken_back"
            assert write.is_error and srv.text(write).startswith(TAKEN_BACK)
            assert sent == [], sent
            assert sim.channels["CH1"].vlimit_on is False
            mark = len(sim.received)
            await ok(a, "supply_configure", CONFIGURE)
            assert caps_written(sim.received[mark:])
        assert sim.channels["CH1"].vlimit_on is True


# On a unit taken back, on_connect only reads (backlog 3; final review F13)


def reinstalled_before_the_setting(sent: list[str]) -> None:
    caps = [i for i, m in enumerate(sent) if m.startswith("VOLTAGE:LIMIT ")]
    settings = [i for i, m in enumerate(sent) if m.startswith("VOLTAGE ")]
    assert caps and settings and max(caps) < min(settings), sent


async def test_a_replug_while_taken_back_sets_nothing_until_the_reclaim(bench, session):
    """After a replug, the first contact is A's write, refused as taken back: it
    sends nothing at all. A status then opens the new connection, whose on_connect
    only reads, and installs no cap on the panel the user holds. Once the user
    approves bench_reclaim, the first write re-checks the caps."""
    build, _, sim = bench
    async with (
        srv.running(build(), session) as app,
        srv.connected(app, "legacy", session) as a,
    ):
        await take_back(app, a, sim)
        caps_turned_off_at_the_panel(sim)
        sim.gone = True
        try:
            unplugged = await a.call_tool("supply_status", {})
        finally:
            sim.gone = False
        assert unplugged.is_error
        mark = len(sim.received)
        refused = await a.call_tool("supply_configure", CONFIGURE)
        assert refused.is_error and srv.text(refused).startswith(TAKEN_BACK)
        await srv.settle(app)
        assert sim.received[mark:] == []
        await ok(a, "supply_status")
        await srv.settle(app)
        assert caps_written(sim.received[mark:]) == []
        assert sim.channels["CH1"].vlimit_on is False
        assert not sim.remote
        await ok(a, "bench_reclaim", SUPPLY)
        mark = len(sim.received)
        await ok(a, "supply_configure", CONFIGURE)
        await srv.settle(app)
        reinstalled_before_the_setting(sim.received[mark:])
        assert sim.channels["CH1"].vlimit_on is True


@pytest.mark.parametrize(
    "layout", [remote.LAYOUT_2230, remote.LAYOUT_2220], ids=["2230", "2220"]
)
async def test_start_up_while_taken_back_installs_no_cap(
    example_config, session, layout
):
    """A restart while taken back: start-up's on_connect only reads, so the caps the
    user turned off stay off until the first write after bench_reclaim."""
    build, _, sim = remote.bench_on(example_config, layout)
    async with (
        srv.running(build(), session) as app,
        srv.connected(app, "legacy", session) as a,
    ):
        await take_back(app, a, sim)
    await remote.joined(app)
    caps_turned_off_at_the_panel(sim)
    mark = len(sim.received)
    async with srv.running(build(), session) as app:
        await srv.settle(app)
        assert app.leases.taken_back("supply") is not None
        assert caps_written(sim.received[mark:]) == []
        assert sim.channels["CH1"].vlimit_on is False
        async with srv.connected(app, "legacy", session) as a:
            await ok(a, "bench_reclaim", SUPPLY)
            mark = len(sim.received)
            await ok(a, "supply_configure", CONFIGURE)
        await srv.settle(app)
        reinstalled_before_the_setting(sim.received[mark:])
        assert sim.channels["CH1"].vlimit_on is True
    await remote.joined(app)

    # Both Apps share this fresh simulator. Neither approved an output_on.
    sim.tick()
    turned_on = [
        t
        for t in sim.transitions
        if t.origin == "server" and t.field in ("master", "live") and t.new
    ]
    assert turned_on == []


async def test_bench_status_shows_each_units_remote_state(bench, session):
    build, _, sim = bench
    async with (
        srv.running(build(), session) as app,
        srv.connected(app, "legacy", session) as a,
    ):
        tools = {t.name: t for t in (await a.list_tools()).tools}
        assert REMOTE_FIELD in tools["bench_status"].description

        async def shown() -> dict:
            await srv.settle(app)
            return unit(await ok(a, "bench_status"))

        after_start = await shown()
        assert after_start["remote"] == "local"
        assert after_start["remote_since"] is not None
        await ok(a, "supply_configure", CONFIGURE)
        assert (await shown())["remote"] == "held"
        await ok(a, "bench_release", SUPPLY)
        assert (await shown())["remote"] == "local"
        await take_back(app, a, sim)
        taken = await shown()
        assert taken["remote"] == "taken_back"
        assert taken["remote_since"] == app.leases.taken_back("supply")["since_epoch"]
        status = await ok(a, "bench_status")
        # The compact summary keeps each unit's remote state too.
        long = BenchStatus.model_validate(status).model_copy(
            update={"journal_diagnostics": ["x" * 3000]}
        )
        assert json.loads(long.summary())["units"][0]["remote"] == "taken_back"
        await ok(a, "bench_reclaim", SUPPLY)
        assert (await shown())["remote"] == "local"
        # A fault in a framing on a free unit: the device goes as the status enters
        # remote. (A lost reply's recovery reads the 2230 again and leaves it local.)
        sim.gone = True
        lost = await a.call_tool("supply_status")
        assert lost.is_error
        faulted = await shown()
        assert (faulted["remote"], faulted["health"]) == ("unknown", "absent")
        sim.gone = False
        await ok(a, "supply_status")
        assert (await shown())["remote"] == "local"


async def test_bench_status_remote_without_the_takeover_records(bench, session):
    """If the takeover records don't answer, each unit's remote comes from its
    worker's record, and the problem is in the notices."""
    build, _, sim = bench
    async with (
        srv.running(build(), session) as app,
        srv.connected(app, "legacy", session) as a,
    ):
        await take_back(app, a, sim)
        broken = OSError(5, "Input/output error")
        with patch.object(app.leases, "taken_back_snapshot", side_effect=broken):
            status = await ok(a, "bench_status")
    assert unit(status)["remote"] == app.workers["supply"].state.remote == "local"
    expected = dict.fromkeys((*sim.channels, "V1+V2", "I1+I2"), "unknown")
    assert unit(status)["outputs"] == expected
    channels = unit(status)["snapshot"]["channels"]
    assert {name: row["live"] for name, row in channels.items()} == expected
    assert any(
        "couldn't read the takeover records" in n and "Input/output error" in n
        for n in status["notices"]
    ), status["notices"]


async def test_bench_arm_refuses_a_taken_back_unit(bench, session):
    build, _, sim = bench
    async with (
        srv.running(build(), session) as app,
        srv.connected(app, "legacy", session) as a,
    ):
        await take_back(app, a, sim)
        mark = len(sim.received)
        refused = await a.call_tool("bench_arm", ARM)
        assert refused.is_error
        assert (
            "supply: the user took its panel back; bench_reclaim, which the user"
            " approves, comes first"
        ) in srv.text(refused)
        assert app.arming.snapshot() == []
        assert sim.received[mark:] == []
        await ok(a, "bench_reclaim", SUPPLY)
        armed = await ok(a, "bench_arm", ARM)
        assert armed["grant_id"]


async def test_a_takeover_while_bench_arm_waits_ends_its_grant(bench, session):
    """bench_arm checks the takeovers before its envelope check, then waits to
    identify the unit (its item queued behind a running call). A takeover recorded
    meanwhile refuses the grant too: on_taken_back ends only the grants made before
    it, but it moves the unit's takeover epoch, which bench_arm read before its
    takeover check, and the grant compares it (backlog 1)."""
    build, _, sim = bench
    results: dict = {}
    async with (
        srv.running(build(), session) as app,
        srv.connected(app, "legacy", session) as a,
    ):
        await srv.settle(app)
        worker = app.workers["supply"]
        held = sim.hold_next("MEASURE")  # a status holds the worker
        try:
            async with anyio.create_task_group() as tg:
                tg.start_soon(
                    srv.call_as, session, a, "supply_status", {}, results, "s"
                )
                await srv.wait_for(lambda: worker.state.busy == "supply_status")
                tg.start_soon(srv.call_as, session, a, "bench_arm", ARM, results, "arm")
                await srv.wait_for(lambda: worker.state.queued == 1)
                app.on_taken_back("supply", "the user pressed Menu (the test)")
                held.set()
        finally:
            held.set()
        arm = results["arm"]
        assert arm.is_error, srv.text(arm)
        assert "the user took supply's panel back while arming" in srv.text(arm)
        assert "bench_reclaim, which the user approves" in srv.text(arm)
        assert app.arming.snapshot() == []
        await ok(a, "bench_reclaim", SUPPLY)
        assert app.arming.snapshot() == []  # the reclaim brings no grant back


async def test_a_takeover_reclaimed_while_bench_arm_waits_still_refuses_it(
    bench, session
):
    """Backlog 1 (final review F9, Task 32 M3; the review's reproduction E): bench_arm
    passes its takeover check and waits to identify the unit. Meanwhile the user
    takes the panel back and approves bench_reclaim. A grant made then would find
    nothing taken back, though the takeover ended every approval on the unit: the
    takeover epoch bench_arm read before its check refuses it."""
    build, _, sim = bench
    results: dict = {}
    async with (
        srv.running(build(), session) as app,
        srv.connected(app, "legacy", session) as a,
    ):
        await srv.settle(app)
        worker = app.workers["supply"]
        held = sim.hold_next("MEASURE")  # a status holds the worker
        try:
            async with anyio.create_task_group() as tg:
                tg.start_soon(
                    srv.call_as, session, a, "supply_status", {}, results, "s"
                )
                await srv.wait_for(lambda: worker.state.busy == "supply_status")
                tg.start_soon(srv.call_as, session, a, "bench_arm", ARM, results, "arm")
                await srv.wait_for(lambda: worker.state.queued == 1)
                app.on_taken_back("supply", "the user pressed Menu (the test)")
                # The user approves bench_reclaim while bench_arm still waits.
                reclaim = await ok(a, "bench_reclaim", SUPPLY)
                assert reclaim["reclaimed"] == ["supply"]
                assert "arm" not in results
                held.set()
        finally:
            held.set()
        arm = results["arm"]
        assert arm.is_error, srv.text(arm)
        assert "the user took supply's panel back while arming" in srv.text(arm)
        assert app.arming.snapshot() == []
        assert app.leases.taken_back("supply") is None
        # A request begun after the reclaim is granted.
        again = await ok(a, "bench_arm", ARM)
        assert [g["id"] for g in app.arming.snapshot()] == [again["grant_id"]]


async def test_a_takeover_just_after_bench_arms_check_refuses_it(bench, session):
    """Backlog 1: bench_arm reads the epochs before its takeover check, so a takeover
    recorded just after the check, which saw nothing taken back, moved an epoch the
    request read: the grant is refused. (Read after the check, the epochs would
    already hold the takeover, and the grant would outlive it.)"""
    build, _, _ = bench
    async with (
        srv.running(build(), session) as app,
        srv.connected(app, "legacy", session) as a,
    ):
        await srv.settle(app)
        snapshot = app.leases.taken_back_snapshot

        def then_taken_back() -> dict:
            found = snapshot()
            app.on_taken_back("supply", "the user pressed Menu (the test)")
            return found

        earlier = await ok(a, "bench_arm", ARM)
        with patch.object(app.leases, "taken_back_snapshot", then_taken_back):
            refused = await a.call_tool("bench_arm", ARM)
        assert refused.is_error, srv.text(refused)
        assert "the user took supply's panel back while arming" in srv.text(refused)
        # Backlog 1's review (Opus Minor 2): no newer bench_arm stands, so it says
        # this one ended the session's earlier grant, as the other refusals do.
        assert (
            "nothing was granted, and this session's earlier grant, if it had one,"
            " has ended"
        ) in srv.text(refused)
        assert app.arming.snapshot() == []
        assert app.arming.active(session.token) is None
        assert earlier["grant_id"]


@pytest.mark.parametrize("takeover", [False, True], ids=["cancel", "takeover"])
async def test_a_cancel_just_after_the_grant_returns_it(bench, session, takeover):
    """Backlog 1 (final review F10, Task 32 M4; the review's reproduction F): nothing
    awaits between bench_arm's grant and its return, so a cancellation delivered
    as the grant is made (the client going away) can't leave a grant whose ID never
    reached the caller. With a takeover recorded while the unit was identified,
    the grant is refused, so there is nothing to leave."""
    build, _, _ = bench
    async with srv.running(build(), session) as app:
        await srv.settle(app)
        original = app.arming.grant
        scope_box = {}

        def grant_then_cancel(*args, **kwargs):
            if takeover:  # recorded while bench_arm identified the unit
                app.on_taken_back("supply", "the user pressed Menu (the test)")
            made = original(*args, **kwargs)
            scope_box["scope"].cancel()  # the client goes away now
            return made

        app.arming.grant = grant_then_cancel
        authority = Authority(session.token, session.label, "prompt")
        call = CallContext(
            session=session, app=app, authority=authority, report_progress=None
        )
        args = ArmArgs.model_validate(ARM)
        result = None
        with anyio.CancelScope() as scope:
            scope_box["scope"] = scope
            if takeover:
                with pytest.raises(Refused, match="supply's panel back while arming"):
                    await _bench_arm(call, args)
            else:
                result = await _bench_arm(call, args)
        assert not scope.cancelled_caught
        grants = app.arming.snapshot()
        if takeover:
            assert grants == []
        else:
            assert result is not None
            assert [g["id"] for g in grants] == [result.grant_id]
