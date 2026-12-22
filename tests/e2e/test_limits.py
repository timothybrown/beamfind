"""Limit changes killed on either side of the bench file's rename, through real
processes.

Each test runs the daemon as a process of its own on a simulated 2230 whose state
outlives it, the real bridge over real stdio, and the SDK's client. The bench file
holds the design's three spellings: CH1 soft limits only, CH2 with no limits, and CH3
with its voltage cap managed by Beamfind. After the restart the tests check what a
person relies on: the limits in force, in status and in the file; the cap the
simulated 2230 holds; the unfinished operation in bench_status; and the notices.

A raise is a marked tool: Claude Code's prompt approves it, which the server can't
see, so a client calling it directly is the prompted raise.
"""

import signal
import tomllib
from pathlib import Path

import anyio
import pytest

from beamfind.benchfile import HISTORY_FOLDER
from beamfind.bridge import RESTARTED_CALL

from .conftest import Bridges, Daemon, assert_no_token, sim_state
from .test_restart import (
    ALL_OFF,
    ENERGY,
    MODERN,
    PHYSICAL,
    TEST_S,
    idle,
    ok,
    ops,
    read,
    settled,
    status,
    supply,
    text,
)

pytestmark = pytest.mark.anyio

# The bench file's limits: the design's three spellings.
BENCH_LIMITS = {
    "CH1": "{ volts = 5.5, amps = 0.5 }",
    "CH2": '{ volts = "none", amps = "none" }',
    "CH3": "{ volts = 3.6, amps = 0.3, supply_volts_cap = true }",
}
# The same, as status reports them (the spelling a raise's before uses).
IN_FORCE = {
    "V1+V2": {"volts": 0, "amps": 0, "high_voltage_v": 30},
    "I1+I2": {"volts": 0, "amps": 0, "high_voltage_v": 30},
    "CH1": {"high_voltage_v": 30, "volts": 5.5, "amps": 0.5, "supply_volts_cap": False},
    "CH2": {
        "high_voltage_v": 30,
        "volts": "none",
        "amps": "none",
        "supply_volts_cap": False,
    },
    "CH3": {"high_voltage_v": 30, "volts": 3.6, "amps": 0.3, "supply_volts_cap": True},
}
LOWER = {"limits": {"CH1": {"volts": 5.0}, "CH3": {"volts": 3.0}}, "reason": "e2e"}
LOWERED = {
    **IN_FORCE,
    "CH1": {**IN_FORCE["CH1"], "volts": 5.0},
    "CH3": {**IN_FORCE["CH3"], "volts": 3.0},
}
RAISED = {**IN_FORCE, "CH3": {**IN_FORCE["CH3"], "volts": 5.0}}
RAISE = {"before": IN_FORCE, "after": RAISED, "reason": "CH3 now feeds a 5 V board"}


def file_limits(path: Path) -> dict:
    """The bench file's limits as it loads, with a missing cap key as false (as
    the service reads it), in the spelling status uses."""
    limits = tomllib.loads(path.read_text())["units"]["supply"]["limits"]
    return {
        ch: {
            "high_voltage_v": 30,
            **({"supply_volts_cap": False} if ch in PHYSICAL else {}),
            **table,
        }
        for ch, table in limits.items()
    }


def cap(sim_dir: Path) -> tuple[float, bool]:
    """The cap the simulated 2230 holds on CH3: its value, and whether on."""
    held = sim_state(sim_dir)["channels"]["CH3"]
    return held["vlimit"], held["vlimit_on"]


def server_changes(sim_dir: Path, since: int) -> list[dict]:
    """The server's changes, after transition ``since``, to anything that delivers
    energy or caps it."""
    return [
        t
        for t in sim_state(sim_dir)["transitions"][since:]
        if t["origin"] == "server" and t["field"] in (*ENERGY, "vlimit", "vlimit_on")
    ]


async def killed_in(client, tool: str, arguments: dict, first: Daemon, state) -> dict:
    """Call ``tool`` once the supply has connected; the service dies in it, and the
    client hears that it may have run. The intent it left, with no outcome."""
    report = await settled(client, read, "the supply read after start-up")
    assert supply(report)["limits"] == IN_FORCE
    died = await client.call_tool(tool, arguments)
    assert died.is_error and text(died) == RESTARTED_CALL
    assert await first.exited() == -signal.SIGKILL
    [intent], outcomes = ops(state)
    assert outcomes == {} and intent["tool"] == tool
    return intent


def check_after(report: dict, limits: dict, intent: dict, by_hand: list[str]) -> None:
    """bench_status after the restart: ``limits`` in force, the lines that call one
    raised by hand, every output read off, and the intent still unfinished."""
    unit = supply(report)
    assert unit["limits"] == limits
    assert [n for n in unit["notices"] if "by hand" in n] == by_hand
    assert unit["outputs"] == ALL_OFF
    [incomplete] = report["incomplete"]
    assert (incomplete["op_id"], incomplete["tool"]) == (
        intent["op_id"],
        intent["tool"],
    )
    assert incomplete["from_earlier_run"] is True
    assert incomplete["status"] == "pending"


async def test_kill_before_the_rename_replays_nothing(
    tmp_path, daemon, bridges: Bridges, replies, short_socket_path
):
    """The service dies after the lower's intent is journaled and just before the
    rename. At restart the file is unchanged, the old limits are in force, CH3's cap
    is where it was, and nothing is replayed. The same lower, made again, works."""
    state, sim_dir = tmp_path / "state", tmp_path / "sim"
    with anyio.fail_after(TEST_S):
        first = await daemon(
            state,
            sim_dir,
            short_socket_path,
            limits=BENCH_LIMITS,
            kill_before_rename=True,
        )
        original = first.bench.read_bytes()
        async with bridges.client(MODERN) as client:
            intent = await killed_in(client, "supply_limits_lower", LOWER, first, state)
            assert first.bench.read_bytes() == original
            assert cap(sim_dir) == (3.6, True)
            since = len(sim_state(sim_dir)["transitions"])

            second = await daemon(state, sim_dir, short_socket_path, keep_bench=True)
            after = await settled(client, read, "the supply read after the kill")
            check_after(after, IN_FORCE, intent, [])
            assert second.bench.read_bytes() == original
            assert server_changes(sim_dir, since) == []

            # The change needs a new call, which works.
            again = await ok(client, "supply_limits_lower", LOWER)
            assert file_limits(second.bench) == LOWERED
            await settled(client, idle, "the supply idle")
            assert cap(sim_dir) == (3.0, True)
            final = await status(client)

    assert supply(final)["limits"] == LOWERED
    # The crashed intent keeps no outcome and is still reported; the new one is done.
    assert [op["op_id"] for op in final["incomplete"]] == [intent["op_id"]]
    intents_now, outcomes = ops(state)
    assert [i["op_id"] for i in intents_now] == [intent["op_id"], again["op_id"]]
    assert {o: r["status"] for o, r in outcomes.items()} == {again["op_id"]: "done"}
    assert_no_token(tmp_path, {intent["session_id"]}, replies)


async def test_raise_killed_after_the_rename(
    tmp_path, daemon, bridges: Bridges, replies, short_socket_path
):
    """A prompted raise of CH3's managed cap, from 3.6 V to 5 V, killed just after
    the rename. At restart the file's 5 V is in force, CH3's cap stays at 3.6 V and
    is reported as kept tighter, and the previous file is in the history."""
    state, sim_dir = tmp_path / "state", tmp_path / "sim"
    kept = "CH3 cap 3.6 V on the 2230 is tighter than the bench file's 5.0 V; kept"
    with anyio.fail_after(TEST_S):
        first = await daemon(
            state,
            sim_dir,
            short_socket_path,
            limits=BENCH_LIMITS,
            kill_after_rename=True,
        )
        original = first.bench.read_bytes()
        async with bridges.client(MODERN) as client:
            intent = await killed_in(client, "supply_limits_raise", RAISE, first, state)
            assert intent["route"] == "prompt"
            assert file_limits(first.bench) == RAISED  # the rename landed
            assert cap(sim_dir) == (3.6, True)  # the cap never followed
            since = len(sim_state(sim_dir)["transitions"])

            second = await daemon(state, sim_dir, short_socket_path, keep_bench=True)
            after = await settled(
                client,
                lambda now: read(now) and kept in supply(now)["notices"],
                "CH3's tighter cap reported",
            )
            # The service died before the limits record was written, so the raise
            # reads as one made by hand.
            told = "CH3 volts raised by hand: 3.6 → 5.0"
            check_after(after, RAISED, intent, [told])
            ch3 = (await ok(client, "supply_status", {}))["channels"]["CH3"]
            assert ch3["limits"] == RAISED["CH3"]
            assert (ch3["vlimit"], ch3["cap"]) == (3.6, "managed")
            await settled(client, idle, "the supply idle")

    assert file_limits(second.bench) == RAISED
    assert cap(sim_dir) == (3.6, True)
    assert server_changes(sim_dir, since) == []  # a connect never loosens a cap
    [history] = (state / HISTORY_FOLDER).iterdir()
    assert intent["op_id"] in history.name
    assert history.read_bytes() == original  # the change can be undone by hand
    assert ops(state) == ([intent], {})
    assert_no_token(tmp_path, {intent["session_id"]}, replies)
