"""The live reads a setup restore takes just before its write: their place, ahead
of the busy marker and its check of the time left."""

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
