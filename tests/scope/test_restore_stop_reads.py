"""The live reads a setup restore takes just before its write: their place, ahead
of the busy marker and its check of the time left, and what the record note may
say from them."""

from dataclasses import replace

import pytest
from scope import test_capture
from scope.test_capture import STATE
from scope.test_stopped_single import tool

pytestmark = pytest.mark.anyio
bench = test_capture.bench

RESTORE = "the setup restore"


def marker(r):
    (found,) = [
        m
        for m in r.app.journal.recent_audit(500)
        if m["type"] == "busy" and m["reason"] == RESTORE
    ]
    return found


@pytest.mark.parametrize(
    "latency, writes", [(0.015, True), (0.3, True), (0.625, False)]
)
async def test_the_marker_covers_40_s_from_the_write_however_slow_the_reads(
    bench, latency, writes
):
    # Each read before the write takes `latency`; the marker's 40 s still run
    # from the write, and the identity read still gets 30 s in one read (the
    # scope oracle's rule 15). At 0.625 s the reads before the write leave
    # under 30 s of the call, so it refuses before writing anything.
    async with bench() as r:
        snap = await tool(r, "scope_setup_snapshot")
        sent = []

        def slow(cmd):
            if cmd.startswith("*RST;"):
                sent.append(r.clock.now)
            elif not sent and cmd.endswith("?") and cmd != "SET?":
                r.clock.sleep(latency)

        r.tap.after = slow
        args = {"setup_id": snap["setup"]["id"]}
        out = await r.client.call_tool("scope_setup_restore", args)
        r.observer.check(args, out, "scope_setup_restore")
        if not writes:
            assert out.is_error and not sent
            assert "had 29 s left; no setting was changed" in out.content[0].text
            audit = r.app.journal.recent_audit(500)
            assert not [m for m in audit if m.get("reason") == RESTORE]
            return
        assert not out.is_error and len(sent) == 1
        assert [x for x in r.observer.history.reads if x.timeout_s >= 30]
        write_wall = r.clock.wall() - r.clock.now + sent[0]
        assert marker(r)["until_wall"] - write_wall == pytest.approx(40.0, abs=0.01)
        i = next(i for i, c in enumerate(r.sent) if c.startswith("*RST;"))
        assert r.sent[i - 2 : i] == ["ACQuire:STOPAfter?", STATE]


async def test_a_single_started_during_the_save_is_not_said_kept(bench):
    # Stopped before the restore; a panel Single pressed while SET? is read is
    # waiting when the setup goes. The restore stops it: its record isn't kept.
    async with bench(keep_ready_record=False) as r:
        snap = await tool(r, "scope_setup_snapshot")
        old = r.sim.acquire()
        r.sim.trigger_mode = "NORM"
        r.quiet()

        def during_save():
            r.clock.sleep(1.5)
            r.sim.press_single()

        r.after("SET?", during_save)
        out = await tool(r, "scope_setup_restore", setup_id=snap["setup"]["id"])
        assert r.sim.record is not old and not r.sim.record.complete
        assert r.driver.stopped_single(r.worker.state.generation)
        assert out["notes"] == [
            (
                "scope read stopped before the restore, but running just before the"
                " setup was sent (a Single waiting for its trigger reads running"
                " too), so whether the record on screen is the one from before"
                " isn't known."
            )
        ]


async def test_a_garbled_run_state_at_the_write_is_not_said_kept(bench):
    # Stopped before and after, but the read just before the write garbled.
    async with bench() as r:
        snap = await tool(r, "scope_setup_snapshot")
        r.sim.acquire()
        saves = r.sent.count("SET?")

        def at_the_write():  # after the restore's SET?, before its write
            return r.sent.count("SET?") > saves and not any(
                c.startswith("*RST;") for c in r.sent
            )

        r.reply(STATE, b"??", when=at_the_write)
        out = await tool(r, "scope_setup_restore", setup_id=snap["setup"]["id"])
        assert not r.sim.running
        assert not r.driver.stopped_single(r.worker.state.generation)
        assert out["notes"] == [
            (
                "scope read stopped before the restore, but its run state wasn't"
                " read just before the setup was sent, so whether the record on"
                " screen is the one from before isn't known."
            )
        ]


async def test_known_takeover_at_final_lookup(bench, monkeypatch):
    # The lease lookups just before the restore's write can wait on the leases'
    # lock. A takeover seen there still stops the write, though no save came in
    # between to make the write's hook read the live state again.
    async with bench() as r:
        snap = await tool(r, "scope_setup_snapshot")
        r.mark = len(r.tap.received)
        services = r.driver.services

        def lookup(unit):
            if r.sent[-1:] == [STATE] and "SET?" in r.sent:
                r.app.leases.take_back(unit, "review")
            return services.setup_kept(unit)

        monkeypatch.setattr(r.driver, "_services", replace(services, setup_kept=lookup))
        args = {"setup_id": snap["setup"]["id"]}
        out = await r.client.call_tool("scope_setup_restore", args)
        assert r.app.leases.taken_back("scope")
        assert not any(c.startswith("*RST;") for c in r.sent)
        assert out.is_error


async def test_a_restore_short_of_time_says_what_was_left_without_rounding_up(
    bench, monkeypatch
):
    # 29.999 s left is short of the identity read's 30 s: the refusal says 29,
    # never the 30 s it needed.
    async with bench() as r:
        snap = await tool(r, "scope_setup_snapshot")
        r.mark = len(r.tap.received)
        send = r.driver.setup_send

        def short(ctx, body):
            r.clock.sleep(ctx.remaining_s() - 29.999)
            return send(ctx, body)

        monkeypatch.setattr(r.driver, "setup_send", short)
        args = {"setup_id": snap["setup"]["id"]}
        out = await r.client.call_tool("scope_setup_restore", args)
        r.observer.check(args, out, "scope_setup_restore")
        assert out.is_error
        assert "had 29 s left; no setting was changed" in out.content[0].text
        assert not any(c.startswith("*RST;") for c in r.sent)
