"""Crashes and restarts across real process boundaries (Design 15; Review Focus 2).

Each test runs a daemon as a process of its own on a simulated 2230 whose state
outlives it, the real bridge over real stdio, and the SDK's client, in both protocol
eras. After each crash or restart it checks that the journal, the instrument and
``bench_status`` tell the same story, and that no session token reached any output.
"""

import os
import re
import signal
import socket
import subprocess
import sys
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path

import anyio
import pytest
from mcp import Client, MCPError
from mcp_types import CallToolResult

from beamfind.bridge import RESTARTED_CALL
from tests.conftest import LIMITS_2220, WIRING_2220

from .conftest import (
    PROCESS_S,
    Bridges,
    Daemon,
    assert_no_token,
    audit,
    bridge_pids,
    control,
    intents,
    power_cycle,
    sim_state,
    write_bench,
)

pytestmark = pytest.mark.anyio

MODES = ["legacy", "2026-07-28"]
MODERN = "2026-07-28"
# Power cycling and grant loss on restart behave the same in both protocol eras.
ONE_ERA = ["2026-07-28"]
# Real seconds: a whole test; for bench_status to show what a test waits for; the
# call that loses its bridge to end, once the bridge is gone. How often to look.
TEST_S = 120.0
SETTLE_S = 30.0
FINISH_S = 30.0
POLL_S = 0.1
SIM_POLL_S = 0.002
GONE_AFTER_S = 0.3  # the brief's: the bridge is killed this far into the call
DOWN_S = 1.0  # how long no daemon runs while a call waits in the bridge

CH1 = {"channels": {"CH1": {"volts": 5.0, "amps": 0.2}}}
EXPECT = {"CH1": {"volts": 5.0, "amps": 0.2}}
# Within ARM's 10 minutes: an armed call's timer must end within its grant (ruling
# R76, D2(a)), and on the real clock a 600 s timer no longer fits a moment later.
ON = {"channels": ["CH1"], "expect": EXPECT, "timer_s": 300}
ARM = {
    "envelope": {"supply": {"CH1": {"volts": 5.0, "amps": 0.5}}},
    "minutes": 10,
    "label": "the end-to-end tests",
}
PHYSICAL = ("CH1", "CH2", "CH3")
ALL_OFF = dict.fromkeys((*PHYSICAL, "V1+V2", "I1+I2"), "off")
LOST = "lost the connection to the service; reconnecting"
AGAIN = "connected to the service again"
NO_GRANT = "this session has no arming grant in force"
CALLER_GONE = "the caller went away"
# The daemon's log line for each session's connection.
OPENED = re.compile(r"opened: session ([0-9a-f]{12})\b")
# The sim's fields whose change can deliver energy (as test_bench_tools checks).
ENERGY = ("master", "enabled", "live", "volts", "amps", "timer_on", "timer_delay")
# Where the client-gone test kills the bridge.
AT_0_3_S = "0.3 s in"
AT_FIRST_COMMAND = "at its first command"
BEFORE_COMMIT = "before the commit"
AFTER_COMMIT = "after the commit"


def text(result: CallToolResult) -> str:
    return "\n".join(block.text for block in result.content)


async def ok(client: Client, name: str, arguments: dict) -> dict:
    """A call that must succeed; its structured result."""
    result = await client.call_tool(name, arguments)
    assert not result.is_error, f"{name}: {text(result)}"
    assert result.structured_content is not None
    return result.structured_content


async def status(client: Client) -> dict:
    return await ok(client, "bench_status", {})


def supply(report: dict) -> dict:
    [unit] = report["units"]
    assert unit["name"] == "supply"
    return unit


async def settled(client: Client, ready, what: str) -> dict:
    """bench_status, asked again until ``ready(it)``; fails after SETTLE_S."""
    report = None
    with anyio.move_on_after(SETTLE_S):
        while True:
            report = await status(client)
            if ready(report):
                return report
            await anyio.sleep(POLL_S)
    pytest.fail(f"bench_status never showed {what}: {report}")


def idle(report: dict) -> bool:
    """The supply has initialized and runs nothing, and nothing waits for it."""
    unit = supply(report)
    return unit["health"] == "ok" and unit["busy"] is None and unit["queued"] == 0


def read(report: dict) -> bool:
    """Wait until every physical channel has a reading in the start-up
    snapshot, with both inactive combined rows accounted for."""
    unit = supply(report)
    snapshot = unit["snapshot"] or {}
    channels = snapshot.get("channels", {})
    outputs = unit["outputs"]
    pair = "off" if outputs["CH1"] == outputs["CH2"] == "off" else "unknown"
    return (
        idle(report)
        and snapshot.get("master") is not None
        and channels.keys() == outputs.keys() == ALL_OFF.keys()
        and all(channels[name]["live"] == live for name, live in outputs.items())
        and all(outputs[name] in ("on", "off") for name in PHYSICAL)
        and outputs["V1+V2"] == outputs["I1+I2"] == pair
        and all(
            channels[name]["enabled"] is not None
            and channels[name]["channel_output"] is not None
            for name in PHYSICAL
        )
    )


def ops(state_dir) -> tuple[list[dict], dict[str, dict]]:
    """The journal's intents, and its outcomes by op ID."""
    records = intents(state_dir)
    return (
        [r for r in records if r["type"] == "intent"],
        {r["op_id"]: r for r in records if r["type"] == "outcome"},
    )


def server_energy(sim: dict, since: int) -> list[dict]:
    """The server's changes, after transition ``since``, to anything that delivers
    energy: what a replay would show."""
    return [
        t
        for t in sim["transitions"][since:]
        if t["origin"] == "server" and t["field"] in ENERGY
    ]


def cancelled_events(state_dir, session_id: str) -> list[dict]:
    return [
        e
        for e in audit(state_dir)
        if e["type"] == "cancelled" and e["session_id"] == session_id
    ]


async def preview_and_turn_on(client: Client) -> dict:
    """configure CH1, then preview: the output_on arguments the preview gives."""
    await ok(client, "supply_configure", CH1)
    preview = await ok(client, "supply_preview_output_on", {"channels": ["CH1"]})
    assert preview["blocked"] == []
    assert preview["will_go_live"] == ["CH1"]
    assert preview["expect"] == EXPECT
    return {
        "channels": preview["will_go_live"],
        "expect": preview["expect"],
        "timer_s": preview["timer_s"],
    }


async def restart(old, daemon, state_dir, sim_dir, socket_path, **options):
    """SIGTERM ``old``, which drains and exits 0; then a new daemon on the same
    state and simulator, given ``options`` (the ``daemon`` fixture's keywords, such
    as ``keep_bench=True`` for the same bench file)."""
    old.signal(signal.SIGTERM)
    assert await old.exited() == 0, old.stderr()
    assert "every committed sequence finished" in old.stderr()
    return await daemon(state_dir, sim_dir, socket_path, **options)


@pytest.mark.parametrize("mode", MODES)
async def test_kill_after_output_on_before_readback(
    mode, tmp_path, daemon, bridges: Bridges, replies, short_socket_path
):
    """Review Focus 2: the daemon dies the moment the 2230 receives OUTPUT ON, before
    any readback. The client hears the call may or may not have run; a new daemon
    finds CH1 on and not its own, reports the intent with no outcome and replays
    nothing; the session keeps its lease, and its grant is gone; turning off works."""
    state, sim_dir = tmp_path / "state", tmp_path / "sim"
    with anyio.fail_after(TEST_S):
        first = await daemon(state, sim_dir, short_socket_path, kill_after="OUTPUT ON")
        async with bridges.client(mode) as client:
            arguments = await preview_and_turn_on(client)
            # A grant too, so that "no grant exists" afterwards says something.
            granted = await ok(client, "bench_arm", ARM)
            before = await status(client)
            [lease] = before["leases"]
            me = lease["holder_id"]
            [grant] = before["grants"]
            assert grant["id"] == granted["grant_id"]
            assert grant["session_id"] == me
            assert before["incomplete"] == []

            died = await client.call_tool("supply_output_on", arguments)
            # The bridge's answer, as the client parsed it: valid in this era, so
            # with its resultType only on the 2026-07-28 era.
            assert died.is_error
            assert text(died) == RESTARTED_CALL
            assert ("result_type" in died.model_fields_set) is (mode == MODERN)
            assert await first.exited() == -signal.SIGKILL

            # What the crash left: the 2230 on, and an intent with no outcome.
            sim = sim_state(sim_dir)
            assert sim["received"].count("OUTPUT ON") == 1
            assert sim["received"][-1] == "OUTPUT ON"  # nothing after: no readback
            assert sim["master"] is True
            assert sim["remote"] is True  # left in remote: its panel locked
            since = len(sim["transitions"])
            [intent], outcomes = ops(state)
            assert outcomes == {}
            assert intent["unit"] == "supply"
            assert intent["session_id"] == me
            assert intent["route"] == "prompt"
            assert intent["channels"] == ["CH1"]

            second = await daemon(state, sim_dir, short_socket_path)
            # The bridge reconnects by itself: these calls reach the new daemon.
            after = await settled(client, read, "the supply read after start-up")
            unit = supply(after)
            assert unit["outputs"] == {
                "CH1": "on",
                "CH2": "off",
                "CH3": "off",
                "V1+V2": "unknown",
                "I1+I2": "unknown",
            }
            assert unit["found_on"] == ["CH1"]  # not turned on by this instance
            [incomplete] = after["incomplete"]
            assert incomplete["op_id"] == intent["op_id"]
            assert incomplete["from_earlier_run"] is True
            assert incomplete["status"] == "pending"
            [lease] = after["leases"]
            assert lease["unit"] == "supply"
            assert lease["holder_id"] == me
            assert after["grants"] == []  # grants are in memory only
            # Start-up handed the panel back (Review Focus 3), and nothing was
            # replayed: no OUTPUT ON, and no change to anything that delivers energy.
            sim = sim_state(sim_dir)
            assert sim["remote"] is False
            assert sim["received"].count("OUTPUT ON") == 1
            assert server_energy(sim, since) == []
            # The backstop: CH1's own timer was armed before the master went on.
            channel = (await ok(client, "supply_status", {}))["channels"]["CH1"]
            assert channel["live"] == "on" and channel["found_on"] is True
            assert channel["timer_on"] is True
            assert channel["timer_s"] == arguments["timer_s"]
            assert server_energy(sim_state(sim_dir), since) == []

            off = await ok(client, "supply_output_off", {})
            assert off["outputs"] == ALL_OFF
            final = await status(client)

    # The session's write holds the 2230 in remote (Task 31) until the daemon stops,
    # as systemd stops it.
    second.signal(signal.SIGTERM)
    assert await second.exited() == 0, second.stderr()
    sim = sim_state(sim_dir)
    assert sim["master"] is False
    assert sim["remote"] is False  # the clean stop handed the panel back
    assert sim["received"].count("OUTPUT ON") == 1
    # The server's only energy changes since the crash: output_off's, to off.
    assert {
        (t["channel"], t["field"], t["new"]) for t in server_energy(sim, since)
    } == {
        (None, "master", False),
        ("CH1", "live", False),
    }
    unit = supply(final)
    assert unit["outputs"] == ALL_OFF
    assert unit["found_on"] == []
    # The earlier run's intent keeps no outcome (no later instance writes one), and
    # bench_status keeps reporting it.
    [intent_after], outcomes = ops(state)
    assert intent_after == intent and outcomes == {}
    assert [op["op_id"] for op in final["incomplete"]] == [intent["op_id"]]
    assert me in OPENED.findall(second.stderr())  # the same session, reconnected
    notes = bridges.stderr(0)
    assert f"{LOST} (1 request(s) in flight answered)" in notes
    assert AGAIN in notes
    assert_no_token(tmp_path, {me}, replies)


@pytest.mark.parametrize("mode", ONE_ERA)
async def test_power_cycle_while_the_daemon_is_down(
    mode, tmp_path, daemon, bridges: Bridges, replies, short_socket_path
):
    """Review Focus 2: the daemon dies as the 2230 receives OUTPUT ON, and the 2230 is
    power-cycled before a new daemon starts; it powers up with every output off, as
    with Output Recall off, the sim's default. The new daemon reports what is there:
    every output off and none found on, the intent still without an outcome, and
    nothing replayed."""
    state, sim_dir = tmp_path / "state", tmp_path / "sim"
    with anyio.fail_after(TEST_S):
        first = await daemon(state, sim_dir, short_socket_path, kill_after="OUTPUT ON")
        async with bridges.client(mode) as client:
            arguments = await preview_and_turn_on(client)
            [lease] = (await status(client))["leases"]
            me = lease["holder_id"]
            died = await client.call_tool("supply_output_on", arguments)
            assert died.is_error and text(died) == RESTARTED_CALL
            assert await first.exited() == -signal.SIGKILL
            [intent], outcomes = ops(state)
            assert outcomes == {}
            crashed = sim_state(sim_dir)
            assert crashed["master"] is True

            power_cycle(sim_dir)  # while no daemon runs
            cycled = sim_state(sim_dir)
            assert cycled["master"] is False and cycled["remote"] is False
            assert cycled["connection"] == crashed["connection"] + 1  # a replug
            received, since = len(cycled["received"]), len(cycled["transitions"])

            await daemon(state, sim_dir, short_socket_path)
            after = await settled(client, read, "the supply read after start-up")
            unit = supply(after)
            assert unit["outputs"] == ALL_OFF
            assert unit["snapshot"]["master"] is False
            assert all(
                unit["snapshot"]["channels"][name]["channel_output"] is False
                for name in PHYSICAL
            )
            assert unit["found_on"] == []
            [incomplete] = after["incomplete"]
            assert incomplete["op_id"] == intent["op_id"]
            assert incomplete["from_earlier_run"] is True
            assert incomplete["status"] == "pending"
            [lease] = after["leases"]
            assert lease["holder_id"] == me
            assert after["grants"] == []
            channel = (await ok(client, "supply_status", {}))["channels"]["CH1"]
            assert channel["live"] == "off" and channel["found_on"] is False

    sim = sim_state(sim_dir)
    assert "OUTPUT ON" not in sim["received"][received:]  # nothing replayed
    # The power cycle may bring back CH3's setpoint and cap from before the first
    # connect installed the cap. Then the new connect installs its 0 V cap again,
    # which lowers the restored setpoint to it (bench 2026-12-15): that drop, from
    # the setpoint the power cycle restored, is the only server change allowed.
    restored = cycled["channels"]["CH3"]["volts"]
    lowered = [] if restored == 0.0 else [("CH3", "volts", restored, 0.0)]
    assert [
        (t["channel"], t["field"], t["old"], t["new"])
        for t in server_energy(sim, since)
    ] == lowered
    assert sim["master"] is False and sim["remote"] is False
    assert ops(state) == ([intent], {})  # still no outcome
    assert_no_token(tmp_path, {me}, replies)


@pytest.mark.parametrize("mode", MODES)
async def test_orderly_restart_under_the_bridge(
    mode, tmp_path, daemon, bridges: Bridges, replies, short_socket_path
):
    """SIGTERM and a new daemon under an open client: its next calls work without
    an error, the first made while no daemon runs, in the same session, on the
    instrument as the old daemon left it."""
    state, sim_dir = tmp_path / "state", tmp_path / "sim"
    with anyio.fail_after(TEST_S):
        old = await daemon(state, sim_dir, short_socket_path)
        async with bridges.client(mode) as client:
            await ok(client, "supply_configure", CH1)
            [lease] = (await status(client))["leases"]
            me = lease["holder_id"]

            old.signal(signal.SIGTERM)
            assert await old.exited() == 0, old.stderr()
            assert "every committed sequence finished" in old.stderr()
            # The next call is made while no daemon runs: the bridge holds it until
            # it has reconnected, and it works.
            answers: list[dict] = []

            async def next_call() -> None:
                answers.append(await status(client))

            async with anyio.create_task_group() as tg:
                tg.start_soon(next_call)
                await anyio.sleep(DOWN_S)
                assert answers == []  # nothing to answer it yet
                new = await daemon(state, sim_dir, short_socket_path)
            [first] = answers
            assert [lease["holder_id"] for lease in first["leases"]] == [me]

            after = await settled(client, read, "the supply read after the restart")
            [lease] = after["leases"]
            assert lease["holder_id"] == me
            assert after["incomplete"] == [] and after["grants"] == []
            assert supply(after)["outputs"] == ALL_OFF
            # The 2230 as the old daemon left it.
            channel = (await ok(client, "supply_status", {}))["channels"]["CH1"]
            assert (channel["volts_set"], channel["amps_set"]) == (5.0, 0.2)
            arguments = await preview_and_turn_on(client)
            on = await ok(client, "supply_output_on", arguments)
            assert on["live"]["CH1"] == "on"
            assert on["approved_via"] == "prompt"
            off = await ok(client, "supply_output_off", {})
            assert off["outputs"] == ALL_OFF
            final = await status(client)

    [intent], outcomes = ops(state)
    assert intent["op_id"] == on["op_id"]
    assert intent["session_id"] == me
    assert outcomes[intent["op_id"]]["status"] == "done"
    sim = sim_state(sim_dir)
    assert sim["received"].count("OUTPUT ON") == 1
    assert sim["master"] is False
    assert final["incomplete"] == []
    assert final["recent_operations"][-1]["op_id"] == on["op_id"]
    assert final["recent_operations"][-1]["status"] == "done"
    assert supply(final)["outputs"] == ALL_OFF
    assert me in OPENED.findall(new.stderr())
    notes = bridges.stderr(0)
    assert AGAIN in notes
    assert "in flight answered" not in notes  # nothing was in flight: no error
    assert_no_token(tmp_path, {me}, replies)


@pytest.mark.parametrize("mode", ONE_ERA)
async def test_arming_lost_on_restart(
    mode, tmp_path, daemon, bridges: Bridges, replies, short_socket_path
):
    """A grant is in memory only: after a restart bench_armed_call is refused, saying
    the session has no grant, and nothing that could energize is sent."""
    state, sim_dir = tmp_path / "state", tmp_path / "sim"
    with anyio.fail_after(TEST_S):
        old = await daemon(state, sim_dir, short_socket_path)
        async with bridges.client(mode) as client:
            # Configured so that, with the grant, the armed call would turn CH1 on.
            await ok(client, "supply_configure", CH1)
            granted = await ok(client, "bench_arm", ARM)
            [grant] = (await status(client))["grants"]
            assert grant["id"] == granted["grant_id"]
            me = grant["session_id"]

            await restart(old, daemon, state, sim_dir, short_socket_path)

            refused = await client.call_tool(
                "bench_armed_call", {"tool": "supply_output_on", "arguments": ON}
            )
            assert refused.is_error
            assert NO_GRANT in text(refused)
            after = await status(client)

    assert after["grants"] == []
    [lease] = after["leases"]
    assert lease["holder_id"] == me  # the session itself came back
    assert ops(state) == ([], {})
    sim = sim_state(sim_dir)
    assert "OUTPUT ON" not in sim["received"]
    assert sim["master"] is False
    assert_no_token(tmp_path, {me}, replies)


async def first_command(sim_dir, mark: int) -> None:
    """Until the 2230 has received the call's first command; fails after FINISH_S."""
    with anyio.move_on_after(FINISH_S):
        while len(sim_state(sim_dir)["received"]) <= mark:
            await anyio.sleep(SIM_POLL_S)
        return
    pytest.fail(
        f"supply_output_on's first command didn't reach the 2230 within {FINISH_S:g} s"
    )


@pytest.mark.parametrize("when", [AT_0_3_S, AT_FIRST_COMMAND])
@pytest.mark.parametrize("mode", MODES)
async def test_client_gone_mid_call_is_consistent(
    mode,
    when,
    tmp_path,
    daemon,
    bridges: Bridges,
    replies,
    short_socket_path,
    request,
):
    """The bridge is killed 0.3 s into supply_output_on (the brief's), or as the 2230
    receives the call's first command. The call fails at the client. However far it
    had got, the journal, the 2230 and bench_status agree: no OUTPUT ON, no intent
    and a cancelled event (before the commit); or exactly one OUTPUT ON with an
    intent and its outcome (after it). Killed at its first command, it must stop
    before its commit: a server that ignored a gone caller would go on. 0.3 s in may
    land either side (on the simulator the call reaches OUTPUT ON about 30 ms in,
    so it lands after); the branch taken and the call's error are recorded in the
    test's user_properties."""
    state, sim_dir = tmp_path / "state", tmp_path / "sim"
    with anyio.fail_after(TEST_S):
        await daemon(state, sim_dir, short_socket_path)
        async with bridges.client(mode) as client:
            await ok(client, "supply_configure", CH1)
            [lease] = (await status(client))["leases"]
            gone = lease["holder_id"]
            mark = len(sim_state(sim_dir)["received"])
            [pid] = bridge_pids(short_socket_path)
            fate: dict[str, object] = {}

            async def turn_on() -> None:
                with anyio.move_on_after(FINISH_S) as waited:
                    try:
                        fate["returned"] = await client.call_tool(
                            "supply_output_on", ON
                        )
                    except Exception as e:  # noqa: BLE001 - its fate is checked below
                        fate["raised"] = e
                if waited.cancelled_caught:
                    fate["hung"] = f"no end within {FINISH_S:g} s"

            async with anyio.create_task_group() as tg:
                tg.start_soon(turn_on)
                if when == AT_0_3_S:
                    await anyio.sleep(GONE_AFTER_S)
                else:
                    await first_command(sim_dir, mark)
                os.kill(pid, signal.SIGKILL)
            # Its bridge died under it: the call fails with the connection, rather
            # than returning a result or hanging.
            assert list(fate) == ["raised"], f"the call's fate: {fate}"
            assert isinstance(fate["raised"], MCPError), f"the call's fate: {fate}"
            request.node.user_properties.append(("call", repr(fate["raised"])))

        async with bridges.client(mode) as observer:

            def ended(report: dict) -> bool:
                intents_now, outcomes = ops(state)
                return idle(report) and (
                    bool(cancelled_events(state, gone))
                    or any(i["op_id"] in outcomes for i in intents_now)
                )

            report = await settled(observer, ended, "the call's end journaled")
            sim = sim_state(sim_dir)
            intents_now, outcomes = ops(state)
            cancelled = cancelled_events(state, gone)
            sent = sim["received"][mark:]
            assert sent, "the call never reached the 2230"
            branch = AFTER_COMMIT if "OUTPUT ON" in sent else BEFORE_COMMIT
            request.node.user_properties.append(("branch", branch))
            if when == AT_FIRST_COMMAND:
                assert branch == BEFORE_COMMIT, (
                    "its bridge was killed as the 2230 received the call's first"
                    " command, yet OUTPUT ON was sent: the call went past its commit"
                    " with its caller gone"
                )
            if branch == BEFORE_COMMIT:
                # Stopped before its point of no return.
                assert intents_now == [] and outcomes == {}
                [event] = cancelled
                assert event["detail"]["reason"] == CALLER_GONE
                assert sim["master"] is False
                # Ruling R38: what it enabled before it stopped, it disabled again.
                assert sim["channels"]["CH1"]["enabled"] is False
                # Only the enable was read back, so CH1 isn't shown off yet; it is
                # never shown on. A fresh reading shows it off.
                assert supply(report)["outputs"]["CH1"] in ("off", "unknown")
                fresh = await ok(observer, "supply_status", {})
                assert fresh["channels"]["CH1"]["live"] == "off"
                assert supply(await status(observer))["outputs"] == ALL_OFF
            else:
                # Past its point of no return: it ran to its end.
                assert sent.count("OUTPUT ON") == 1
                [intent] = intents_now
                assert intent["session_id"] == gone
                assert outcomes[intent["op_id"]]["status"] == "done"
                assert cancelled == []
                assert sim["master"] is True
                unit = supply(report)
                assert unit["outputs"]["CH1"] == "on"
                assert unit["found_on"] == []  # this instance turned it on
                # The gone session's lease stands, but bench_safe passes any lease.
                safe = await ok(observer, "bench_safe", {})
                assert safe["all_off"] is True
                assert sim_state(sim_dir)["master"] is False
            [lease] = report["leases"]
            assert lease["holder_id"] == gone  # its grace hasn't ended

    assert_no_token(tmp_path, {gone}, replies)


@pytest.mark.parametrize("mode", MODES)
async def test_stale_bridge_cannot_end_another_session(
    mode, tmp_path, daemon, bridges: Bridges, replies, short_socket_path
):
    """A second client's bridge exits, saying goodbye for its own session: the first
    session's lease and grant are untouched, and the grant still works."""
    state, sim_dir = tmp_path / "state", tmp_path / "sim"
    with anyio.fail_after(TEST_S):
        running = await daemon(state, sim_dir, short_socket_path)
        async with bridges.client(mode) as first:
            await ok(first, "supply_configure", CH1)
            granted = await ok(first, "bench_arm", ARM)
            before = await status(first)
            [lease] = before["leases"]
            mine = lease["holder_id"]
            [grant] = before["grants"]
            assert grant["session_id"] == mine

            async with bridges.client(mode) as second:
                await status(second)
                held = await second.call_tool("supply_configure", CH1)
                assert held.is_error
                assert f"({mine})" in text(held)  # the first session holds it
            sessions = set(OPENED.findall(running.stderr()))
            assert mine in sessions and len(sessions) == 2
            [theirs] = sessions - {mine}
            # The second bridge's goodbye has ended its session.
            with anyio.fail_after(SETTLE_S):
                while f"session {theirs} said goodbye" not in running.stderr():
                    await anyio.sleep(POLL_S)

            after = await status(first)
            assert after["leases"] == before["leases"]
            [still] = after["grants"]
            assert (still["id"], still["session_id"]) == (grant["id"], mine)
            armed = await ok(
                first, "bench_armed_call", {"tool": "supply_output_on", "arguments": ON}
            )
            assert armed["grant_id"] == granted["grant_id"]
            assert armed["result"]["live"]["CH1"] == "on"
            assert armed["result"]["approved_via"] == "arming"
            off = await ok(first, "supply_output_off", {})
            assert off["outputs"] == ALL_OFF

    [intent], outcomes = ops(state)
    assert intent["route"] == "arming"
    assert intent["grant_id"] == granted["grant_id"]
    assert intent["session_id"] == mine
    assert outcomes[intent["op_id"]]["status"] == "done"
    sim = sim_state(sim_dir)
    assert sim["received"].count("OUTPUT ON") == 1
    assert sim["master"] is False
    assert_no_token(tmp_path, {mine, theirs}, replies)


# Restarting by tool, on a daemon systemd's socket started

# How systemd starts the service (test_daemon's activation tests): LISTEN_PID is the
# process's own ID, kept through exec; the shim moves the passed socket to fd 3,
# then becomes the daemon.
ACTIVATE = 'LISTEN_PID=$$ LISTEN_FDS=1 exec "$@"'
SHIM = """\
import os, sys
fd = int(sys.argv[1])
if fd != 3:
    os.dup2(fd, 3)
    os.close(fd)
os.execv(sys.executable, [sys.executable, "-m", "beamfind.daemon", *sys.argv[2:]])
"""
ADD_SUPPLY2 = {
    "instrument": "supply2",
    "after": {
        "driver": "keithley2230",
        "usb_serial": "7654321",
        "instrument_serial": "7654321",
        "wiring_date": "2026-12-19",
        "limits": LIMITS_2220,
        "wiring": WIRING_2220,
    },
    "reason": "a second supply on the bench",
}


async def answering_on(socket_path, started: Daemon) -> None:
    """Wait until the daemon answers on systemd's socket; fail if it exits first. A
    connection waits in the socket's queue until a daemon accepts it, so each try
    has a time limit."""
    with anyio.fail_after(PROCESS_S):
        while True:
            if started.process.poll() is not None:
                pytest.fail(
                    f"the daemon exited with {started.process.returncode}:\n"
                    f"{started.stderr()}"
                )
            with anyio.move_on_after(1.0):
                try:
                    if "version" in await control(socket_path, "version"):
                        return
                except OSError, ValueError:
                    pass
            await anyio.sleep(POLL_S)


def _spawn_activated(
    command: list[str],
    environment: dict[str, str],
    cwd: Path,
    out: Path,
    err: Path,
    fd: int,
    bench: Path,
) -> Daemon:
    """The conftest's ``_spawn``, passing the listening socket's descriptor ``fd``
    on to the child."""
    with out.open("wb") as stdout, err.open("wb") as stderr:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            env=environment,
            cwd=cwd,
            pass_fds=(fd,),
        )
    return Daemon(process, out, err, bench)


@pytest.fixture
def activated(
    tmp_path, short_socket_path
) -> Iterator[Callable[..., Awaitable[Daemon]]]:
    """``await activated(state_dir, sim_dir, keep_bench=False)`` starts ``python -m
    beamfind.daemon --simulate --sim-state <sim_dir> --config <bench file>`` as
    systemd's socket does: one listening socket at ``short_socket_path``, which this
    fixture holds open for the whole test as systemd does, passed at fd 3 to each
    daemon. ``keep_bench`` starts on the bench file as the last daemon left it. It
    returns once the daemon answers. Every daemon still running at the end is
    stopped and reaped; one that needed SIGKILL or didn't exit 0 fails the test."""
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(short_socket_path))
    listener.listen()
    started: list[Daemon] = []
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    folder = tmp_path / "config"

    async def start(state_dir, sim_dir, *, keep_bench: bool = False) -> Daemon:
        config = folder / "bench.toml"
        if not keep_bench:
            config = write_bench(folder, state_dir)
        environment = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("LISTEN_", "BEAMFIND_"))
        }
        environment["HOME"] = str(home)
        fd = listener.fileno()
        command = [
            "/bin/sh",
            "-c",
            ACTIVATE,
            "sh",
            sys.executable,
            "-c",
            SHIM,
            str(fd),
            "--simulate",
            "--sim-state",
            str(sim_dir),
            "--config",
            str(config),
        ]
        number = len(started)
        out = tmp_path / f"daemon{number}.out"
        err = tmp_path / f"daemon{number}.err"
        started.append(
            _spawn_activated(command, environment, tmp_path, out, err, fd, config)
        )
        await answering_on(short_socket_path, started[-1])
        return started[-1]

    problems = []
    try:
        yield start
    finally:
        for number, running in enumerate(started):
            if running.process.poll() is not None:
                continue  # the test ended it, and checked how
            code, killed = running.stop()
            if killed or code != 0:
                problems.append(
                    f"daemon {number} exited {code} on SIGTERM"
                    f"{' after SIGKILL' if killed else ''}; its log is {running.err}"
                )
        listener.close()
    assert not problems, "\n".join(problems)


@pytest.mark.parametrize("mode", MODES)
async def test_restart_tool_then_reconnect(
    mode, tmp_path, activated, bridges: Bridges, replies, short_socket_path
):
    """On a daemon systemd's socket started, bench_file_edit adds supply2 and
    bench_restart answers with that edit; the daemon exits 0, and a new one on the
    same socket, as systemd starts it, loads the edited file. The bridge reconnects
    by itself, and a new bridge lists supply2's tools."""
    state, sim_dir = tmp_path / "state", tmp_path / "sim"
    with anyio.fail_after(TEST_S):
        first = await activated(state, sim_dir)
        async with bridges.client(mode) as client:
            await settled(client, read, "the supply read after start-up")
            added = await ok(client, "bench_file_edit", ADD_SUPPLY2)
            waiting = [f"supply2 added (op {added['op_id']})"]
            restarted = await ok(client, "bench_restart", {})
            assert restarted["applies"] == waiting
            assert await first.exited() == 0, first.stderr()
            assert "every committed sequence finished" in first.stderr()

            await activated(state, sim_dir, keep_bench=True)
            after = await status(client)  # through the bridge, reconnected
            assert [unit["name"] for unit in after["units"]] == ["supply", "supply2"]
        async with bridges.client(mode) as fresh:
            names = {tool.name for tool in (await fresh.list_tools()).tools}
            assert {"supply2_status", "supply2_output_off"} <= names

    [event] = [e for e in audit(state) if e["type"] == "restart"]
    assert event["detail"]["waiting_for_restart"] == waiting
    assert AGAIN in bridges.stderr(0)
    assert_no_token(tmp_path, {event["session_id"]}, replies)
