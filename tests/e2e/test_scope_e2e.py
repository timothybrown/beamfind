"""The scope across a crash (Task 29): a daemon killed in the middle of a waveform
transfer leaves its busy marker in the journal, and the daemon started after it
waits the marker out before it sends the scope anything (Design 9).

The simulated scope keeps no state between daemons (its simulator ignores the
state file), so the restarted daemon finds a fresh scope. Its simulator lives in
the daemon's process, out of the test's reach; the audit log stands for its log.
Each command sent is audited once, as it is answered, with the wall time then.
"""

import signal
import time

import anyio
import pytest

from beamfind.bridge import RESTARTED_CALL

from .conftest import assert_no_token, audit
from .test_restart import MODERN, SETTLE_S, TEST_S, ok, settled, status, text

pytestmark = pytest.mark.anyio

WAVE = "WAVFrm?"
# A 1M record (1.25M points) at a byte a point: the busy marker stands for three
# times the transfer's estimate, 3 * (1 s + 1.25M / 400 kB/s), about 12.4 s.
RECORD_LENGTH = "1m"
MARKER_S = 3 * (1.0 + 1_250_000 / 400e3)
WAITING = "a busy marker an earlier run left says scope may be busy for another"


def scope(report: dict) -> dict:
    [unit] = [u for u in report["units"] if u["name"] == "scope"]
    return unit


def scope_idle(report: dict) -> bool:
    unit = scope(report)
    return unit["health"] == "ok" and unit["busy"] is None and unit["queued"] == 0


def published(state_dir) -> list[str]:
    """The capture store's published captures: everything but its staging."""
    root = state_dir / "captures"
    if not root.exists():
        return []
    return sorted(p.name for p in root.iterdir() if p.name != ".staging")


async def test_restart_mid_fetch_waits_out_busy_marker(
    tmp_path, daemon, bridges, short_socket_path, replies
):
    assert SETTLE_S > MARKER_S  # the settle after the restart outlasts the wait
    state, sim_dir = tmp_path / "state", tmp_path / "sim"
    with anyio.fail_after(TEST_S):
        first = await daemon(
            state, sim_dir, short_socket_path, kill_after=WAVE, scope=True
        )
        async with bridges.client(MODERN) as client:
            await settled(client, scope_idle, "the scope ready")
            await ok(
                client,
                "scope_configure",
                {"timebase": {"record_length": RECORD_LENGTH}},
            )
            sent_at = time.time()
            died = await client.call_tool("scope_capture", {"channels": ["CH4"]})
            assert died.is_error and text(died) == RESTARTED_CALL
            assert await first.exited() == -signal.SIGKILL

            # What the crash left: the transfer's busy marker, not cleared.
            records = audit(state)
            marks = [r for r in records if r["type"] in ("busy", "busy_cleared")]
            assert marks[-1]["type"] == "busy", marks
            marker = marks[-1]
            assert marker["unit"] == "scope" and "CH4" in marker["reason"]
            until = marker["until_wall"]
            assert sent_at < marker["wall_time"] < until
            assert until - marker["wall_time"] == pytest.approx(MARKER_S, abs=1.0)
            # The transfer was asked for and never answered: a command is audited
            # once it is answered.
            scope_commands = [
                r["command"]
                for r in records
                if r["type"] == "command" and r["unit"] == "scope"
            ]
            assert WAVE not in scope_commands
            assert published(state) == []
            earlier = len(records)

            restarted_at = time.time()
            second = await daemon(state, sim_dir, short_socket_path, scope=True)
            # Started inside the marker, so the wait is real.
            assert restarted_at < until
            report = await settled(client, scope_idle, "the scope back after start-up")
            assert scope(report)["health"] == "ok"

            # The new daemon's record of the scope: the notice of its wait, then
            # its first command, answered after the marker ran out.
            after = audit(state)[earlier:]
            scope_after = [r for r in after if r.get("unit") == "scope"]
            [notice] = [
                r
                for r in scope_after
                if r["type"] == "notice"
                and str(r["detail"].get("notice")).startswith(WAITING)
            ]
            assert notice["wall_time"] < until
            commands = [r for r in scope_after if r["type"] == "command"]
            assert commands, scope_after
            first_command = commands[0]
            assert first_command["command"] == "*IDN?"
            assert after.index(notice) < after.index(first_command)
            assert first_command["wall_time"] >= until
            assert all(r["wall_time"] >= until for r in commands)
            assert WAITING in second.stderr()

            # No capture was published, by either daemon.
            listed = await ok(client, "capture_list", {})
            assert listed["captures"] == []
            assert published(state) == []
            final = await status(client)
            assert scope(final)["health"] == "ok"
    assert_no_token(tmp_path, set(), replies)
