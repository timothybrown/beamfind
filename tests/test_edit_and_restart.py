"""bench_file_edit with ``restart``, when Beamfind doesn't restart: what is saved, and
what the result says. That it does restart is tests/e2e/test_restart.py's."""

import asyncio
import time

import pytest

from beamfind import daemon
from beamfind.config import load_bench
from tests.generator.test_timer import turn_on as start_timer
from tests.test_restart_absent import Bench
from tests.test_server import call_as, connected, new_session, text, wait_for
from tests.test_setup_tools import (
    ARM,
    NOT_ACTIVATED,
    RESERVE,
    SUPPLY2,
    edit,
    edited,
    restartable,
    stays_up,
    table,
)

pytestmark = pytest.mark.anyio

SAVED = (
    '{"saved":"supply2 is saved in the bench file, but Beamfind hasn\'t restarted to'
    ' apply it. Don\'t send it again.","restarting":false,"reasons":['
)


@pytest.mark.parametrize(
    ("busy", "reason"),
    [
        ("a hold", "supply: held by the tests' sweep"),
        ("its own hold", "supply: held by the tests' sweep"),
        ("a grant", "for a grant for the tests"),
        ("its own grant", "for a grant for the tests"),
        ("an output on", "supply: Beamfind turned CH1 on at"),
        ("a timer", "afg CH1's timer is pending until"),
        ("another call", "a supply_status call is in progress"),
        ("another edit", "a bench_file_edit call is in progress"),
        ("a hand edit", "the bench file has changed on disk"),
        ("no socket", NOT_ACTIVATED),
        ("a failed check", "the check before the restart failed"),
    ],
)
async def test_an_edit_on_a_busy_bench_is_saved_and_says_what_to_finish(
    tmp_path, monkeypatch, busy, reason
):
    bench = Bench(tmp_path)
    app, path, sim = bench.app, bench.app.bench_file.path, bench.sims["supply"]
    me, other = new_session(), new_session("session B")
    results: dict = {}
    held = running = None
    async with (
        restartable(app, me, other) as stop,
        connected(app, "legacy", me) as client,
        connected(app, "legacy", other) as theirs,
    ):
        restart = app.restart

        async def after_a_hand_edit(**asked):
            path.write_text(f"{path.read_text()}\n# by hand\n")
            return await restart(**asked)

        async def fails(*_, **__):
            raise RuntimeError("a bug in the check")

        whole = await table(client, "supply")
        if busy in ("a hold", "an output on"):
            bench.press_on("supply")
            app.workers["supply"].state.begin(["CH1"], time.time())
        if busy == "a hold":
            await call_as(other, theirs, "bench_reserve", RESERVE, results, busy)
        elif busy == "its own hold":
            await call_as(me, client, "bench_reserve", RESERVE, results, busy)
        elif busy == "a grant":
            await call_as(other, theirs, "bench_arm", ARM, results, busy)
        elif busy == "its own grant":
            await call_as(me, client, "bench_arm", ARM, results, busy)
        elif busy == "an output on":
            pass
        elif busy == "a timer":
            start_timer(app.drivers["afg"].timer, "start", 600)
        elif busy in ("another call", "another edit"):
            mark, measure = len(sim.received), "MEASURE:VOLTAGE? ALL"
            held = sim.hold_next(measure)
            running = asyncio.create_task(
                theirs.call_tool("supply_status")
                if busy == "another call"
                else edit(theirs, "supply", before=whole)
            )
            await wait_for(lambda: measure in sim.received[mark:])
        elif busy == "a hand edit":
            app.restart = after_a_hand_edit
        elif busy == "no socket":
            app.restart = None
        else:
            monkeypatch.setattr(daemon, "idle_answer", fails)
        if busy in results:
            assert not results[busy].is_error, text(results[busy])
        try:
            asked = {"instrument": "supply2", "after": SUPPLY2, "reason": "a test"}
            asked["restart"] = True
            await call_as(me, client, "bench_file_edit", asked, results, "edit")
            assert text(results["edit"]).startswith(SAVED), text(results["edit"])
            done = edited(results["edit"])
            assert reason in "\n".join(done["reasons"])
            assert busy != "a hold" or len(done["reasons"]) > 1  # every one of them
            assert "unreached" not in done  # what wasn't checked isn't "none"
            assert "Then call bench_restart" in done["next"]
            assert ("bench_release" in done["next"]) == busy.startswith("its own")
            assert ("end_approval" in done["next"]) == (busy == "its own grant")
            assert "supply2" in load_bench(path).units
            waiting = [f"supply2 added (op {done['op_id']})"]
            assert done["waiting_for_restart"] == app.waiting_for_restart == waiting
            stays_up(app, stop)
        finally:
            if held is not None:
                held.set()
                await running
            await client.call_tool("bench_safe")  # no timer is left to the stop


@pytest.mark.parametrize("fails", ["refused", "not written", "half written"])
async def test_an_edit_that_fails_restarts_nothing_though_another_waits(
    tmp_path, monkeypatch, fails
):
    bench = Bench(tmp_path)
    app, me = bench.app, new_session()
    async with restartable(app, me) as stop, connected(app, "legacy", me) as client:
        first = edited(await edit(client, "supply2", after=SUPPLY2))
        assert "restarting" not in first and "saved" not in first

        def full(*_, **__):
            raise OSError("no room")

        if fails == "not written":
            monkeypatch.setattr(app.bench_file, "commit", full)
        elif fails == "half written":
            monkeypatch.setattr(app, "_publish_edit", full)
        was = 1 if fails == "refused" else 3600
        before, after = ({"timer_default_s": seconds} for seconds in (was, 600))
        failed = await edit(client, "supply", before=before, after=after, restart=True)
        assert failed.is_error, text(failed)
        assert (app.frozen_reason is not None) == (fails == "half written")
        assert len(app.waiting_for_restart) == 1
        stays_up(app, stop)
