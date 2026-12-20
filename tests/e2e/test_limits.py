"""Limit changes across kills, restarts and hand edits, through real processes.

Each test runs the daemon as a process of its own on a simulated 2230 whose state
outlives it, the real bridge over real stdio, and the SDK's client, in both protocol
eras. The bench file holds the design's three spellings: CH1 soft limits only, CH2
with no limits, and CH3 with its voltage cap managed by Beamfind. After each kill,
restart or hand edit the tests check what a person relies on: the limits in force,
in status and in the file; the cap the simulated 2230 holds; the unfinished
operation in bench_status; and the notices, by their text.

A raise is a marked tool: Claude Code's prompt approves it, which the server can't
see, so a client calling it directly is the prompted raise.
"""

import json
import re
import signal
import tomllib
from pathlib import Path

import anyio
import pytest
from pydantic import ValidationError

from beamfind.bench_tools import BenchStatus
from beamfind.benchfile import HISTORY_FOLDER
from beamfind.instruments.base import SUMMARY_MAX
from beamfind.sim.keithley2230 import Sim2230

from .conftest import SIM_FILE, SIM_LOADS, Bridges, assert_no_token, audit, sim_state
from .test_restart import (
    ENERGY,
    TEST_S,
    idle,
    ok,
    ops,
    read,
    restart,
    settled,
    status,
    supply,
    text,
)

pytestmark = pytest.mark.anyio

# Limits, caps and file recovery follow the same rules in both protocol eras.
ONE_ERA = ["2026-07-28"]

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
BY_HAND = "by hand"
# The server's changes to a cap, in the simulator's transitions.
CAP_FIELDS = ("vlimit", "vlimit_on")
# The guidance a person follows, whole, written here rather than taken from the
# product: a change to what they are told to do (a --force, a retry) can't pass.
CHANGED_ON_DISK = (
    "the bench file has changed on disk: check it with beamfindd --check, "
    "then load it with beamfind restart"
)
INTERRUPTED = (
    "Beamfind restarted; this call may or may not have run: check bench_status"
)
# CH1 lowered from 5.5 V to 5.0 V: a setting between the two, and its refusal.
BETWEEN = {"channels": {"CH1": {"volts": 5.25}}}
ABOVE_LOWERED = "above its limit, 5.0 V"
UNDER = {"channels": {"CH1": {"volts": 4.5}}}  # under it: accepted
# The command headers, after an optional SOURce:, that set a setpoint, an output,
# a timer or a cap.
SETTING_HEADERS = ("VOLT", "CURR", "APPL", "OUTP", "CHAN")
# CH3's cap as a successful lower must report it.
LOWERED_CAP = {"vlimit": 3.0, "on": True, "managed": True}
# Everything a refused setting may send, from the call to the settled idle: the
# framing (remote, clear, select a channel, local) and the reads it checks the
# setting against. Anything else, a setpoint, an output, a cap or *SAV, is a
# finding.
REFUSAL_COMMANDS = frozenset(
    {
        "SYSTEM:REMOTE",
        "SYSTEM:LOCAL",
        "*CLS",
        "SYSTEM:ERROR?",
        "INSTRUMENT:COMBINE?",
        "INSTRUMENT:SELECT?",
        "INSTRUMENT:SELECT CH1",
        "INSTRUMENT:SELECT CH2",
        "INSTRUMENT:SELECT CH3",
        "OUTPUT?",
        "OUTPUT:ENABLE?",
        "CHANNEL:OUTPUT?",
        "VOLTAGE?",
        "CURRENT?",
        "VOLTAGE:LIMIT?",
        "VOLTAGE:LIMIT:STATE?",
        "OUTPUT:TIMER?",
        "OUTPUT:TIMER:DELAY?",
    }
)
# The catalog's bench-verified reads: any query it marks PASSIVE changes nothing,
# so a refusal may send it too, with plain arguments such as a channel. Taken
# from the catalog's data, not from the code under test.
CATALOG = Path(__file__).parents[2] / "catalogs" / "keithley2230.json"
PASSIVE_QUERIES = frozenset(
    entry["query"]["wire"]
    for entry in json.loads(CATALOG.read_text())["entries"]
    if (entry.get("query") or {}).get("effect") == "PASSIVE"
)
QUERY_ARGS = re.compile(r"[A-Za-z0-9.,+-]+")
# The 2230's channels, as the bench file names them: every report shows each
# one's output, whatever the reply holds.
CHANNELS = tuple(BENCH_LIMITS)


def interrupted(result) -> None:
    """A call the service died in: the error that says it may have run."""
    assert result.is_error and text(result) == INTERRUPTED, text(result)


async def quiet(client) -> None:
    """Wait until the supply runs nothing and nothing waits for it, such as the
    hand-back a worker queues after replying, before reading the simulator."""
    await settled(client, idle, "the supply idle")


def outputs_agree(replies: list[str]) -> None:
    """In every bench_status the test received, each output is as its snapshot
    read it, and with no snapshot no output is shown off: unknown is never
    reported as off, in any report a person might read. That holds for the
    structured result and for the text sent beside it, each checked against
    the same snapshot. Each output is also what its readings support (``supported_outputs``),
    for every channel of the layout, in the structured result, in the text sent and
    in the production renderer's full and compact texts of the same report."""
    checked = 0
    for raw in replies:
        result = json.loads(raw)
        content = result.get("structured_content") or {}
        units = [u for u in content.get("units") or [] if "outputs" in u]
        if not units:
            continue
        [block] = result["content"]
        shown = {u["name"]: u["outputs"] for u in json.loads(block["text"])["units"]}
        forms = rendered(content)
        for unit in units:
            checked += 1
            in_text = shown[unit["name"]]
            snapshot = unit.get("snapshot")
            if snapshot:
                read_as = {ch: c["live"] for ch, c in snapshot["channels"].items()}
                assert unit["outputs"] == read_as, unit
                assert in_text == read_as, (in_text, unit)
            else:
                # Nothing read: every output unknown, in both, so no spelling of
                # off ("off", "OFF" or another) can pass.
                assert "off" not in unit["outputs"].values(), unit
                assert "off" not in in_text.values(), (in_text, unit)
                assert set(unit["outputs"].values()) == {"unknown"}, unit
                assert set(in_text.values()) == {"unknown"}, (in_text, unit)
            # Every layout channel, as its readings support it, in every form.
            expected = supported_outputs(snapshot)
            assert unit["outputs"] == expected, (expected, unit)
            assert in_text == expected, (expected, in_text, unit)
            for form, outputs in forms.items():
                assert outputs[unit["name"]] == expected, (form, expected, outputs)
    assert checked, "no bench_status report was checked"


def supported_outputs(snapshot: dict | None) -> dict[str, str]:
    """Each layout channel's output as its readings support it, from the spec,
    not the driver: on only with the master, the enable and the channel output all
    read on; off only with the channel output read off and the master and enable
    read (a timed-out channel reads off with both on, bench 2026-12-11 17:50Z);
    otherwise unknown, as with no snapshot, no entry or a garbled one. A verdict
    the readings don't support is a finding, whatever the snapshot calls it."""
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    channels = snapshot.get("channels")
    channels = channels if isinstance(channels, dict) else {}
    master = snapshot.get("master")
    expected = {}
    for name in CHANNELS:
        entry = channels.get(name)
        entry = entry if isinstance(entry, dict) else {}
        enabled, output = entry.get("enabled"), entry.get("channel_output")
        on = master is True and enabled is True and output is True
        off = output is False and master is not None and enabled is not None
        live = entry.get("live")
        if live == "on" and on:
            expected[name] = "on"
        elif live == "off" and off:
            expected[name] = "off"
        else:
            expected[name] = "unknown"
    pair = "off" if expected["CH1"] == expected["CH2"] == "off" else "unknown"
    return expected | {"V1+V2": pair, "I1+I2": pair}


def rendered(content: dict) -> dict[str, dict]:
    """The production renderer's texts of a bench_status result: as it fits, and
    the compact form a long report falls back to. Each unit's outputs, by name."""
    try:
        report = BenchStatus.model_validate(content)
    except ValidationError as e:  # such as an output spelled "OFF"
        raise AssertionError(f"not a bench_status result: {e}") from e
    long = report.model_copy(update={"journal_diagnostics": ["x" * SUMMARY_MAX]})
    forms = {"as it fits": json.loads(report.summary())}
    forms["compact"] = compact = json.loads(long.summary())
    assert compact["journal_diagnostics"] == 1, "not the compact form"
    return {
        form: {u["name"]: u["outputs"] for u in shown["units"]}
        for form, shown in forms.items()
    }


def file_limits(path: Path) -> dict:
    """The bench file's limits as it loads, with a missing cap key as false (as
    the service reads it), in the spelling status uses."""
    limits = tomllib.loads(path.read_text())["units"]["supply"]["limits"]
    return {
        ch: {
            "high_voltage_v": 30,
            **({"supply_volts_cap": False} if ch in CHANNELS else {}),
            **table,
        }
        for ch, table in limits.items()
    }


def cap(sim_dir: Path, channel: str) -> tuple[float, bool]:
    """The cap the simulated 2230 holds on ``channel``: its value, and whether on."""
    held = sim_state(sim_dir)["channels"][channel]
    return held["vlimit"], held["vlimit_on"]


def mark(sim_dir: Path) -> tuple[int, int]:
    """Where the simulator's transitions and received commands stand now."""
    held = sim_state(sim_dir)
    return len(held["transitions"]), len(held["received"])


def server_cap_writes(sim_dir: Path, since: tuple[int, int]) -> tuple[list, list]:
    """The server's changes to any cap since ``since``, and every cap set command
    it sent since then. A write of a cap's existing value changes no state, so
    only the commands show it."""
    held = sim_state(sim_dir)
    changes = [
        (t["channel"], t["field"], t["old"], t["new"])
        for t in held["transitions"][since[0] :]
        if t["origin"] == "server" and t["field"] in CAP_FIELDS
    ]
    sent = [c for c in held["received"][since[1] :] if "LIM" in c and "?" not in c]
    return changes, sent


def outputs_as_read(unit: dict) -> None:
    """Each output in bench_status as the snapshot read it: unknown is never
    reported as off."""
    read_as = {ch: c["live"] for ch, c in unit["snapshot"]["channels"].items()}
    assert unit["outputs"] == read_as


def writes_setting(command: str) -> bool:
    """Whether a command the simulator received sets anything that delivers
    energy or caps it: a setpoint, an APPLy, an output, a timer or a cap."""
    for part in command.split(";"):
        words = part.split(maxsplit=1)
        if not words or "?" in words[0]:
            continue
        header = words[0].upper().lstrip(":")
        for prefix in ("SOURCE:", "SOUR:"):
            header = header.removeprefix(prefix)
        if header.startswith(SETTING_HEADERS):
            return True
    return False


def server_setting_writes(sim_dir: Path, since: tuple[int, int]) -> tuple[list, list]:
    """The server's changes to anything that delivers energy or caps it since
    ``since``, and every command it sent since then that sets one. A write that
    is rolled back shows in both, though the value ends where it was."""
    held = sim_state(sim_dir)
    changes = [
        (t["channel"], t["field"], t["old"], t["new"])
        for t in held["transitions"][since[0] :]
        if t["origin"] == "server" and t["field"] in (*ENERGY, *CAP_FIELDS)
    ]
    sent = [c for c in held["received"][since[1] :] if writes_setting(c)]
    return changes, sent


def nothing_written_since(sim_dir: Path, since: tuple[int, int]) -> None:
    """The server wrote nothing that delivers energy or caps it since ``since``:
    no setpoint, APPLy, enable, output, timer, master or cap, by the simulator's
    record or by the commands it received."""
    written = server_setting_writes(sim_dir, since)
    assert written == ([], []), f"written since {since}: {written}"


async def refused_above_lowered(client, sim_dir: Path) -> None:
    """A CH1 setting between the old 5.5 V and the lowered 5.0 V is refused for
    the 5.0 V limit, and CH1's setpoint is left as it was: nothing was written,
    not even a write rolled back before the refusal. The control: a setting under
    the limit is accepted, and the same check sees its write."""
    await quiet(client)
    held = sim_state(sim_dir)
    before = held["channels"]["CH1"]["volts"]
    memory = remembered(held)
    since = mark(sim_dir)
    result = await refused_writing_nothing(client, sim_dir, "supply_configure", BETWEEN)
    assert result.is_error and ABOVE_LOWERED in text(result), text(result)
    await quiet(client)
    assert sim_state(sim_dir)["channels"]["CH1"]["volts"] == before
    assert server_setting_writes(sim_dir, since) == ([], [])
    # Only what a refusal needs was sent, and the 2230 remembers nothing new.
    assert beyond_a_refusal(sim_dir, since) == []
    assert remembered(sim_state(sim_dir)) == memory

    since = mark(sim_dir)
    await ok(client, "supply_configure", UNDER)
    await quiet(client)
    assert sim_state(sim_dir)["channels"]["CH1"]["volts"] == 4.5
    changes, sent = server_setting_writes(sim_dir, since)
    assert changes == [("CH1", "volts", before, 4.5)], changes
    assert sent and all("VOLT" in c.upper() for c in sent), sent
    assert beyond_a_refusal(sim_dir, since) == ["VOLTAGE 4.5"]


async def refused_writing_nothing(client, sim_dir: Path, tool: str, arguments: dict):
    """Call ``tool``, which must refuse, observed from a baseline taken before the
    call to a bounded wait for idle after it, and checked before any later call:
    it sent only what a refusal may (``beyond_a_refusal``), wrote no setting, and
    left what the 2230 remembers as it was. Returns the refusal."""
    await quiet(client)
    memory = remembered(sim_state(sim_dir))
    since = mark(sim_dir)
    result = await client.call_tool(tool, arguments)
    assert result.is_error, text(result)
    await quiet(client)
    assert server_setting_writes(sim_dir, since) == ([], [])
    assert beyond_a_refusal(sim_dir, since) == []
    assert remembered(sim_state(sim_dir)) == memory
    return result


def beyond_a_refusal(sim_dir: Path, since: tuple[int, int]) -> list[str]:
    """Each command the simulator received since ``since`` that a refusal has no
    need of: anything not in REFUSAL_COMMANDS and not a catalog PASSIVE read."""
    received = sim_state(sim_dir)["received"][since[1] :]
    return [c for c in received if not refusal_may_send(c)]


def refusal_may_send(command: str) -> bool:
    """Whether a refusal may send ``command``: the framing and reads it needs
    (REFUSAL_COMMANDS), or one PASSIVE query from the catalog with plain
    arguments. Never a setting, a second command or *SAV."""
    if command in REFUSAL_COMMANDS or command in PASSIVE_QUERIES:
        return True
    header, _, args = command.partition(" ")
    return header in PASSIVE_QUERIES and QUERY_ARGS.fullmatch(args) is not None


def remembered(held: dict) -> dict:
    """What the simulated 2230 keeps: its channels' settings and caps, its saved
    setups, its power-on setup and its combine mode."""
    return {k: held[k] for k in ("channels", "setups", "posetup", "combine")}


def lower_confirmed(state: Path, lowered: dict, ch1_cap: tuple[float, bool]) -> None:
    """The successful lower's own result, and its done outcome in the journal,
    report CH3's cap at 3.0 V, on and managed: installed before the reply, not
    later. The control: CH1, with no managed cap, reports the cap it had, not
    managed."""
    ch1 = {"vlimit": ch1_cap[0], "on": ch1_cap[1], "managed": False}
    assert lowered["caps"] == {"CH1": ch1, "CH3": LOWERED_CAP}, lowered["caps"]
    outcome = ops(state)[1][lowered["op_id"]]
    assert outcome["status"] == "done"
    assert outcome["detail"]["caps"] == {"CH1": ch1, "CH3": LOWERED_CAP}, outcome
    cap_sent_by_the_lower(state, lowered["op_id"], outcome["wall_time"])


def cap_sent_by_the_lower(state: Path, op_id: str, done: float) -> None:
    """From the audit log, not from what the lower says: the lower's own session
    sent CH3's 3.0 V cap and read it back, value and state, before its outcome was
    recorded done. A cap queued for later, such as the worker's hand-back, has no
    session and comes after. The control: no cap write went to any channel but CH3
    (CH1's cap isn't managed)."""
    session = session_of(state, op_id)
    mine = [
        r
        for r in audit(state)
        if r.get("type") == "command" and r.get("session_id") == session
    ]
    cap_confirmed(mine, done)


def cap_confirmed(mine: list[dict], done: float) -> None:
    """In one session's audited commands: CH3's 3.0 V cap written once, before
    ``done``, and read back on CH3, value and state, before ``done``. A verified
    re-selection of CH3 in between is still CH3; any other selection, or a
    selection read back as another channel, ends the read-back."""
    selected, cap_writes = None, []
    for i, r in enumerate(mine):
        command = r["command"]
        if command.startswith("INSTRUMENT:SELECT "):
            selected = command.removeprefix("INSTRUMENT:SELECT ")
        elif command.startswith("VOLTAGE:LIMIT") and "?" not in command:
            cap_writes.append((selected, command, i))
    assert {(ch, c) for ch, c, _ in cap_writes} <= {
        ("CH3", "VOLTAGE:LIMIT 3"),
        ("CH3", "VOLTAGE:LIMIT:STATE ON"),
    }, cap_writes
    writes = [i for _, c, i in cap_writes if c == "VOLTAGE:LIMIT 3"]
    assert len(writes) == 1, f"the lower's session sent {cap_writes}, not one 3 V cap"
    at = writes[0]
    assert mine[at]["wall_time"] <= done, (mine[at], done)
    after = []
    for r in mine[at + 1 :]:
        command = r["command"]
        if r["wall_time"] > done:
            break  # read back before done
        if command.startswith("INSTRUMENT:SELECT ") and command != (
            "INSTRUMENT:SELECT CH3"
        ):
            break  # read back on CH3
        if command == "INSTRUMENT:SELECT?" and (r.get("reply") or "").strip() != "CH3":
            break  # a selection verified as another channel
        after.append(r)
    values = [r["reply"] for r in after if r["command"] == "VOLTAGE:LIMIT?"]
    states = [r["reply"] for r in after if r["command"] == "VOLTAGE:LIMIT:STATE?"]
    assert values and states, f"no read-back of CH3's cap before done: {after}"
    assert (float(values[0]), states[-1].strip()) == (3.0, "1"), after


def by_hand(notices: list[str]) -> list[str]:
    return [n for n in notices if BY_HAND in n]


async def started(client) -> dict:
    """bench_status once the supply has connected and read every output, with the
    bench file's limits in force."""
    report = await settled(client, read, "the supply read after start-up")
    assert supply(report)["limits"] == IN_FORCE
    return report


def session_of(state: Path, op_id: str) -> str:
    """The public ID of the session whose call journaled ``op_id``: a session to
    check for tokens, whether or not the call left a lease."""
    [intent] = [i for i in ops(state)[0] if i["op_id"] == op_id]
    return intent["session_id"]


@pytest.mark.parametrize("mode", ONE_ERA)
async def test_lower_survives_a_kill(
    mode, tmp_path, daemon, bridges: Bridges, replies, short_socket_path
):
    """Lower CH1 and CH3, SIGKILL the service, and start it on the same bench file:
    both stay lowered in status and the file, CH3's cap stays at the lowered value,
    nothing is unfinished and nothing is noticed as raised by hand."""
    state, sim_dir = tmp_path / "state", tmp_path / "sim"
    with anyio.fail_after(TEST_S):
        first = await daemon(state, sim_dir, short_socket_path, limits=BENCH_LIMITS)
        async with bridges.client(mode) as client:
            await started(client)
            assert cap(sim_dir, "CH3") == (3.6, True)  # installed at connect
            ch1_cap = cap(sim_dir, "CH1")

            lowered = await ok(client, "supply_limits_lower", LOWER)
            assert lowered["after"] == {"CH1": LOWERED["CH1"], "CH3": LOWERED["CH3"]}
            await quiet(client)
            lower_confirmed(state, lowered, ch1_cap)
            assert cap(sim_dir, "CH3") == (3.0, True)  # CH3 is off: tightened now
            assert file_limits(first.bench) == LOWERED
            me = session_of(state, lowered["op_id"])

            first.signal(signal.SIGKILL)
            assert await first.exited() == -signal.SIGKILL
            since = mark(sim_dir)

            second = await daemon(state, sim_dir, short_socket_path, keep_bench=True)
            assert second.bench == first.bench
            after = await settled(client, read, "the supply read after the kill")
            unit = supply(after)
            outputs_as_read(unit)
            assert unit["limits"] == LOWERED
            assert by_hand(unit["notices"]) == []
            assert after["incomplete"] == []
            channels = (await ok(client, "supply_status", {}))["channels"]
            assert {ch: c["limits"] for ch, c in channels.items()} == {
                ch: LOWERED[ch] for ch in CHANNELS
            }
            assert (channels["CH3"]["vlimit"], channels["CH3"]["cap"]) == (
                3.0,
                "managed",
            )
            # Nothing written at the restart, up to the deliberate writes below.
            await quiet(client)
            nothing_written_since(sim_dir, since)
            await refused_above_lowered(client, sim_dir)  # enforced, not just shown

    assert file_limits(second.bench) == LOWERED
    assert cap(sim_dir, "CH3") == (3.0, True)
    assert server_cap_writes(sim_dir, since) == ([], [])  # nothing written again
    [intent], outcomes = ops(state)
    assert intent["detail"]["kind"] == "limits_lower"
    assert outcomes[intent["op_id"]]["status"] == "done"
    outputs_agree(replies)
    assert_no_token(tmp_path, {me}, replies)


@pytest.mark.parametrize("mode", ONE_ERA)
async def test_kill_before_the_rename_replays_nothing(
    mode, tmp_path, daemon, bridges: Bridges, replies, short_socket_path
):
    """The service dies after the lower's intent is journaled and just before the
    rename. At restart the file is unchanged, the old limits are in force, CH3's cap
    is where it was, and the intent shows as unfinished from the earlier run:
    nothing is replayed. The same lower, made again, then works."""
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
        async with bridges.client(mode) as client:
            await started(client)
            assert cap(sim_dir, "CH3") == (3.6, True)
            ch1_cap = cap(sim_dir, "CH1")

            died = await client.call_tool("supply_limits_lower", LOWER)
            interrupted(died)
            assert await first.exited() == -signal.SIGKILL
            assert first.bench.read_bytes() == original
            assert cap(sim_dir, "CH3") == (3.6, True)
            [intent], outcomes = ops(state)
            assert outcomes == {}
            assert intent["detail"]["kind"] == "limits_lower"
            assert intent["tool"] == "supply_limits_lower"
            me = intent["session_id"]
            since = mark(sim_dir)

            second = await daemon(state, sim_dir, short_socket_path, keep_bench=True)
            after = await settled(client, read, "the supply read after the kill")
            unit = supply(after)
            outputs_as_read(unit)
            assert unit["limits"] == IN_FORCE
            assert by_hand(unit["notices"]) == []
            [incomplete] = after["incomplete"]
            assert incomplete["op_id"] == intent["op_id"]
            assert incomplete["tool"] == "supply_limits_lower"
            assert incomplete["from_earlier_run"] is True
            assert incomplete["status"] == "pending"
            channels = (await ok(client, "supply_status", {}))["channels"]
            assert {ch: c["limits"] for ch, c in channels.items()} == {
                ch: IN_FORCE[ch] for ch in CHANNELS
            }
            assert channels["CH3"]["vlimit"] == 3.6
            # Nothing replayed: the file, and every cap, as the crash left them.
            assert second.bench.read_bytes() == original
            # (Observed up to here: the retry below writes the cap on purpose.)
            await quiet(client)
            assert server_cap_writes(sim_dir, since) == ([], [])
            nothing_written_since(sim_dir, since)

            # The change needs a new call, which works.
            again = await ok(client, "supply_limits_lower", LOWER)
            assert again["op_id"] != intent["op_id"]
            assert file_limits(second.bench) == LOWERED
            await quiet(client)
            lower_confirmed(state, again, ch1_cap)
            assert cap(sim_dir, "CH3") == (3.0, True)
            final = await status(client)

    assert supply(final)["limits"] == LOWERED
    # The crashed intent keeps no outcome and is still reported; the new one is done.
    assert [op["op_id"] for op in final["incomplete"]] == [intent["op_id"]]
    intents_now, outcomes = ops(state)
    assert [i["op_id"] for i in intents_now] == [intent["op_id"], again["op_id"]]
    assert list(outcomes) == [again["op_id"]]
    assert outcomes[again["op_id"]]["status"] == "done"
    outputs_agree(replies)
    assert_no_token(tmp_path, {me}, replies)


@pytest.mark.parametrize("mode", ONE_ERA)
async def test_raise_killed_after_the_rename(
    mode, tmp_path, daemon, bridges: Bridges, replies, short_socket_path
):
    """A prompted raise of CH3's managed cap, from 3.6 V to 5 V, killed just after
    the rename. At restart the file's 5 V is in force, CH3's cap stays at 3.6 V and
    is reported as kept tighter, the raise shows as unfinished, the previous file is
    in the history, and nothing is noticed as raised by hand."""
    state, sim_dir = tmp_path / "state", tmp_path / "sim"
    with anyio.fail_after(TEST_S):
        first = await daemon(
            state,
            sim_dir,
            short_socket_path,
            limits=BENCH_LIMITS,
            kill_after_rename=True,
        )
        original = first.bench.read_bytes()
        async with bridges.client(mode) as client:
            before = await started(client)
            assert supply(before)["limits"] == RAISE["before"]
            assert cap(sim_dir, "CH3") == (3.6, True)

            died = await client.call_tool("supply_limits_raise", RAISE)
            interrupted(died)  # it did run: the file below holds the raise
            assert await first.exited() == -signal.SIGKILL
            assert file_limits(first.bench) == RAISED  # the rename landed
            assert cap(sim_dir, "CH3") == (3.6, True)  # the cap never followed
            [intent], outcomes = ops(state)
            assert outcomes == {}
            assert intent["detail"]["kind"] == "limits_raise"
            assert intent["tool"] == "supply_limits_raise"
            assert intent["route"] == "prompt"
            me = intent["session_id"]
            since = mark(sim_dir)

            second = await daemon(state, sim_dir, short_socket_path, keep_bench=True)
            kept = (
                "CH3 cap 3.6 V on the 2230 is tighter than the bench file's 5.0 V; kept"
            )

            def ready(report: dict) -> bool:
                return read(report) and kept in supply(report)["notices"]

            after = await settled(client, ready, "CH3's tighter cap reported")
            unit = supply(after)
            outputs_as_read(unit)
            assert unit["limits"] == RAISED
            assert by_hand(unit["notices"]) == []
            [incomplete] = after["incomplete"]
            assert incomplete["op_id"] == intent["op_id"]
            assert incomplete["tool"] == "supply_limits_raise"
            assert incomplete["route"] == "prompt"
            assert incomplete["from_earlier_run"] is True
            assert incomplete["status"] == "pending"
            report = await ok(client, "supply_status", {})
            assert kept in report["notices"]
            assert by_hand(report["notices"]) == []
            ch3 = report["channels"]["CH3"]
            assert ch3["limits"] == RAISED["CH3"]
            assert (ch3["vlimit"], ch3["vlimit_on"], ch3["cap"]) == (
                3.6,
                True,
                "managed",
            )
            await quiet(client)

    assert file_limits(second.bench) == RAISED
    assert cap(sim_dir, "CH3") == (3.6, True)
    assert server_cap_writes(sim_dir, since) == ([], [])  # a connect never loosens
    nothing_written_since(sim_dir, since)  # nor energizes
    [history] = (state / HISTORY_FOLDER).iterdir()
    assert intent["op_id"] in history.name
    assert history.read_bytes() == original  # the change can be undone by hand
    assert ops(state) == ([intent], {})
    outputs_agree(replies)
    assert_no_token(tmp_path, {me}, replies)


@pytest.mark.parametrize("mode", ONE_ERA)
async def test_hand_edits_noticed_at_start(
    mode, tmp_path, daemon, bridges: Bridges, replies, short_socket_path
):
    """After a lower, the file is edited by hand: CH1's volts to "none" and CH3's
    supply_volts_cap to false. A lower while the edit isn't loaded is refused with
    the restart text and journals nothing. After a restart both edits are noticed,
    and CH3's cap is left as found, no longer managed."""
    state, sim_dir = tmp_path / "state", tmp_path / "sim"
    with anyio.fail_after(TEST_S):
        old = await daemon(state, sim_dir, short_socket_path, limits=BENCH_LIMITS)
        async with bridges.client(mode) as client:
            await started(client)
            lowered = await ok(
                client, "supply_limits_lower", {"limits": {"CH1": {"volts": 5.0}}}
            )
            assert file_limits(old.bench)["CH1"]["volts"] == 5.0
            me = session_of(state, lowered["op_id"])

            edited = old.bench.read_text()
            for was, now in (
                ("CH1 = { volts = 5.0,", 'CH1 = { volts = "none",'),
                ("supply_volts_cap = true", "supply_volts_cap = false"),
            ):
                assert edited.count(was) == 1, (was, edited)
                edited = edited.replace(was, now)
            old.bench.write_text(edited)

            # Observed from before the call: the refusal writes nothing, not even
            # a setup saved as a backup.
            refused = await refused_writing_nothing(
                client,
                sim_dir,
                "supply_limits_lower",
                {"limits": {"CH1": {"amps": 0.4}}},
            )
            assert refused.is_error and text(refused) == CHANGED_ON_DISK, text(refused)
            assert [i["op_id"] for i in ops(state)[0]] == [lowered["op_id"]]
            # The refusal loaded nothing: the policy in force is still the
            # lowered one, in both status tools and in what's enforced.
            loaded = {**IN_FORCE, "CH1": LOWERED["CH1"]}
            assert supply(await status(client))["limits"] == loaded
            channels = (await ok(client, "supply_status", {}))["channels"]
            assert {ch: c["limits"] for ch, c in channels.items()} == {
                ch: loaded[ch] for ch in CHANNELS
            }
            await refused_above_lowered(client, sim_dir)
            since = mark(sim_dir)

            new = await restart(
                old, daemon, state, sim_dir, short_socket_path, keep_bench=True
            )
            assert new.bench.read_text() == edited
            hand = [
                'CH1 volts raised by hand: 5.0 → "none"',
                "CH3 supply_volts_cap raised by hand: true → false",
            ]
            expected = {
                **IN_FORCE,
                "CH1": {**IN_FORCE["CH1"], "volts": "none"},
                "CH3": {**IN_FORCE["CH3"], "supply_volts_cap": False},
            }
            after = await settled(client, read, "the supply read after the restart")
            unit = supply(after)
            outputs_as_read(unit)
            assert unit["limits"] == expected
            assert by_hand(unit["notices"]) == hand
            report = await ok(client, "supply_status", {})
            assert by_hand(report["notices"]) == hand
            assert {ch: c["limits"] for ch, c in report["channels"].items()} == {
                ch: expected[ch] for ch in CHANNELS
            }
            ch3 = report["channels"]["CH3"]
            assert (ch3["vlimit"], ch3["vlimit_on"], ch3["cap"]) == (
                3.6,
                True,
                "found, not managed by Beamfind",
            )
            await quiet(client)

    assert file_limits(new.bench) == expected
    assert cap(sim_dir, "CH3") == (3.6, True)
    assert server_cap_writes(sim_dir, since) == ([], [])  # an unmanaged cap is left
    nothing_written_since(sim_dir, since)
    outputs_agree(replies)
    assert_no_token(tmp_path, {me}, replies)


@pytest.mark.parametrize("mode", ONE_ERA)
async def test_stale_editor_save_noticed(
    mode, tmp_path, daemon, bridges: Bridges, replies, short_socket_path
):
    """After a lower, the file's old bytes are written back, as an editor saving a
    stale buffer would. After a restart the old limits are in force, each raise is
    noticed by hand, and CH3's cap stays at the lowered value, kept tighter."""
    state, sim_dir = tmp_path / "state", tmp_path / "sim"
    with anyio.fail_after(TEST_S):
        old = await daemon(state, sim_dir, short_socket_path, limits=BENCH_LIMITS)
        original = old.bench.read_bytes()
        async with bridges.client(mode) as client:
            await started(client)
            ch1_cap = cap(sim_dir, "CH1")
            lowered = await ok(client, "supply_limits_lower", LOWER)
            assert file_limits(old.bench) == LOWERED
            await quiet(client)
            lower_confirmed(state, lowered, ch1_cap)
            assert cap(sim_dir, "CH3") == (3.0, True)
            me = session_of(state, lowered["op_id"])

            old.bench.write_bytes(original)  # the stale buffer, saved
            since = mark(sim_dir)
            new = await restart(
                old, daemon, state, sim_dir, short_socket_path, keep_bench=True
            )
            assert new.bench.read_bytes() == original
            hand = [
                "CH1 volts raised by hand: 5.0 → 5.5",
                "CH3 volts raised by hand: 3.0 → 3.6",
            ]
            kept = (
                "CH3 cap 3.0 V on the 2230 is tighter than the bench file's 3.6 V; kept"
            )

            def ready(report: dict) -> bool:
                return read(report) and kept in supply(report)["notices"]

            after = await settled(client, ready, "CH3's tighter cap reported")
            unit = supply(after)
            outputs_as_read(unit)
            assert unit["limits"] == IN_FORCE
            assert by_hand(unit["notices"]) == hand
            report = await ok(client, "supply_status", {})
            assert by_hand(report["notices"]) == hand
            assert kept in report["notices"]
            assert report["channels"]["CH3"]["vlimit"] == 3.0
            await quiet(client)

    assert cap(sim_dir, "CH3") == (3.0, True)
    assert server_cap_writes(sim_dir, since) == ([], [])
    nothing_written_since(sim_dir, since)
    outputs_agree(replies)
    assert_no_token(tmp_path, {me}, replies)


def status_reply(live: dict | None, structured: dict, shown: dict) -> str:
    """A bench_status reply as ``replies`` records it: the snapshot's verdicts
    (or no snapshot), the structured outputs and the outputs in the text. The
    channels not given are a real off as read (or unknown with no snapshot), each
    verdict with the readings that support it: the master off, each channel
    disabled, and its channel output read off, or unread for an unknown."""
    rest = dict.fromkeys(CHANNELS, "off" if live else "unknown") | (live or {})
    pair = "off" if rest["CH1"] == rest["CH2"] == "off" else "unknown"
    rest.update({"V1+V2": pair, "I1+I2": pair})
    snapshot = live and {
        "master": False,
        "channels": {
            ch: {
                "enabled": False,
                "channel_output": False if v == "off" else None,
                "live": v,
            }
            for ch, v in (rest | live).items()
        },
    }
    unit = {
        "name": "supply",
        "driver": "keithley2230",
        "model": None,
        "firmware": None,
        "connected": True,
        "health": "ok",
        "health_reason": None,
        "health_since": None,
        "generation": 1,
        "busy": None,
        "busy_since": None,
        "queued": 0,
        "snapshot": snapshot,
        "observed_at": None,
        "outputs": rest | structured,
        "found_on": [],
        "notices": [],
        "limits": {},
        "lease": None,
        "remote": "local",
        "remote_since": None,
    }
    text_unit = {"name": "supply", "outputs": rest | shown}
    report = {
        "notes": [],
        "units": [unit],
        "leases": [],
        "grants": [],
        "incomplete": [],
        "recent_operations": [],
        "last_approvals": {},
        "jobs": [],
        "journal_diagnostics": [],
        "notices": [],
    }
    return json.dumps(
        {
            "content": [{"type": "text", "text": json.dumps({"units": [text_unit]})}],
            "structured_content": report,
        }
    )


@pytest.mark.parametrize(
    ("live", "structured", "shown", "agrees"),
    [
        ({"CH2": "unknown"}, {"CH2": "unknown"}, {"CH2": "unknown"}, True),
        ({"CH2": "off"}, {"CH2": "off"}, {"CH2": "off"}, True),  # a real off
        ({"CH2": "unknown"}, {"CH2": "unknown"}, {"CH2": "off"}, False),  # in text
        ({"CH2": "unknown"}, {"CH2": "off"}, {"CH2": "unknown"}, False),
        (None, {"CH2": "unknown"}, {"CH2": "unknown"}, True),
        (None, {"CH2": "unknown"}, {"CH2": "off"}, False),  # no snapshot, text
        (None, {"CH2": "off"}, {"CH2": "unknown"}, False),
        (None, {"CH2": "unknown"}, {"CH2": "OFF"}, False),  # another spelling
        (None, {"CH2": "OFF"}, {"CH2": "unknown"}, False),
        (None, {"CH2": "unknown"}, {"CH2": "on"}, False),
    ],
)
async def test_outputs_agree_reads_the_text_too(live, structured, shown, agrees):
    """The control for the report check: a text or a structured result that
    shows an unknown output as off is still rejected, and a real off passes."""
    replies = [status_reply(live, structured, shown)]
    if agrees:
        outputs_agree(replies)
    else:
        with pytest.raises(AssertionError):
            outputs_agree(replies)


def edited_reply(edit) -> list[str]:
    """A reply of CH2 unknown in its snapshot (master off, output unread),
    changed by ``edit(result)``."""
    result = json.loads(status_reply({"CH2": "unknown"}, {}, {}))
    edit(result)
    return [json.dumps(result)]


def unit_of(result: dict) -> dict:
    return result["structured_content"]["units"][0]


def text_unit(result: dict) -> dict:
    [block] = result["content"]
    return json.loads(block["text"])["units"][0]


def set_text_unit(result: dict, unit: dict) -> None:
    result["content"][0]["text"] = json.dumps({"units": [unit]})


def drop_from_text(result: dict, *names: str) -> None:
    unit = text_unit(result)
    for name in names:
        del unit["outputs"][name]
    set_text_unit(result, unit)


def no_snapshot_missing_channels(result: dict) -> None:
    """The reviewer's case: no snapshot, all unknown, the text CH1's alone."""
    unit_of(result)["snapshot"] = None
    unit_of(result)["outputs"] = dict.fromkeys(CHANNELS, "unknown")
    set_text_unit(result, {"name": "supply", "outputs": {"CH1": "unknown"}})


def unsupported_off(result: dict) -> None:
    """The snapshot calls CH2 off with its channel output unread, and every
    report follows it."""
    unit = unit_of(result)
    unit["snapshot"]["channels"]["CH2"]["live"] = "off"
    unit["outputs"]["CH2"] = "off"
    shown = text_unit(result)
    shown["outputs"]["CH2"] = "off"
    set_text_unit(result, shown)


def missing_from_snapshot(result: dict) -> None:
    """CH3 has no entry in the snapshot, and every report still calls it off."""
    del unit_of(result)["snapshot"]["channels"]["CH3"]


def master_unread(result: dict) -> None:
    """The master unread: CH1 and CH3, read off, are off on no evidence."""
    unit_of(result)["snapshot"]["master"] = None


@pytest.mark.parametrize(
    "edit",
    [
        lambda result: drop_from_text(result, "CH3"),
        lambda result: unit_of(result)["outputs"].pop("CH3"),
        no_snapshot_missing_channels,
        unsupported_off,
        missing_from_snapshot,
        master_unread,
    ],
    ids=[
        "text-misses-CH3",
        "structured-misses-CH3",
        "no-snapshot-text-CH1-only",
        "off-with-output-unread",
        "off-with-no-entry",
        "off-with-master-unread",
    ],
)
async def test_outputs_agree_wants_every_channel_as_its_readings_show(edit):
    """The control for the layout and readings check: a report missing a
    channel, or showing off with a reading it needs missing, is rejected,
    though the snapshot's own verdicts agree with it."""
    with pytest.raises(AssertionError):
        outputs_agree(edited_reply(edit))


async def test_outputs_agree_accepts_a_partly_unread_report():
    """The valid case beside it: CH2 unread with the master off, and CH1 and CH3
    read off, agree in every form."""
    outputs_agree(edited_reply(lambda result: None))


def audited(*records: tuple[float, str, str | None]) -> list[dict]:
    return [
        {"wall_time": t, "command": command, "reply": reply}
        for t, command, reply in records
    ]


# The lower's cap on CH3, verified, then read back, with ``done`` at 10.
WRITE = [
    (1.0, "INSTRUMENT:SELECT CH3", None),
    (1.1, "INSTRUMENT:SELECT?", "CH3"),
    (1.2, "VOLTAGE:LIMIT 3", None),
]
READ_BACK = [
    (1.6, "VOLTAGE:LIMIT?", "3"),
    (1.7, "VOLTAGE:LIMIT:STATE ON", None),
    (1.8, "VOLTAGE:LIMIT:STATE?", "1"),
]
RESELECT = [(1.3, "INSTRUMENT:SELECT CH3", None), (1.4, "INSTRUMENT:SELECT?", "CH3")]


@pytest.mark.parametrize(
    ("records", "confirmed"),
    [
        (WRITE + READ_BACK, True),
        (WRITE + RESELECT + READ_BACK, True),  # the reviewer's verified re-select
        (WRITE + [(1.3, "INSTRUMENT:SELECT CH1", None)] + READ_BACK, False),
        (WRITE + [(1.3, "INSTRUMENT:SELECT?", "CH1")] + READ_BACK, False),
        (
            WRITE
            + [(1.3, "INSTRUMENT:SELECT CH3", None), (1.4, "INSTRUMENT:SELECT?", "CH1")]
            + READ_BACK,
            False,
        ),
        (WRITE, False),  # no read-back
        (WRITE + READ_BACK[:2], False),  # no state read-back
        (WRITE + [(11.0, *READ_BACK[0][1:])] + READ_BACK[1:], False),  # after done
        ([(r[0] + 10, *r[1:]) for r in WRITE + READ_BACK], False),  # all after
        (WRITE + READ_BACK + [(2.0, "VOLTAGE:LIMIT 3", None)], False),  # twice
        (
            [
                (0.5, "INSTRUMENT:SELECT CH1", None),
                (0.6, "VOLTAGE:LIMIT:STATE OFF", None),
            ]
            + WRITE
            + READ_BACK,
            False,  # a cap write to another channel
        ),
        (WRITE + [(1.6, "VOLTAGE:LIMIT?", "3.6")] + READ_BACK[1:], False),
        (WRITE + READ_BACK[:2] + [(1.8, "VOLTAGE:LIMIT:STATE?", "0")], False),
    ],
)
async def test_cap_confirmed_follows_the_selection(records, confirmed):
    """The control for the audit check: a verified re-selection of CH3 between
    the write and its read-back still confirms the cap; a read-back on another
    channel, after done or missing, or a write elsewhere, doesn't."""
    mine = audited(*records)
    if confirmed:
        cap_confirmed(mine, 10.0)
    else:
        with pytest.raises(AssertionError):
            cap_confirmed(mine, 10.0)


def written_after_a_mark(
    sim_dir: Path, commands: tuple[str, ...], before: tuple[str, ...] = ()
) -> tuple:
    """A simulated 2230 sent ``before``, then, after a scenario's mark,
    ``commands`` by the server, as a start-up regression would send them. The
    mark."""
    sim = Sim2230(loads=SIM_LOADS, state_file=sim_dir / SIM_FILE)
    for command in ("SYSTEM:REMOTE", *before):
        sim.handle(command.encode() + b"\n")
    since = mark(sim_dir)
    for command in commands:
        sim.handle(command.encode() + b"\n")
    return since


ENERGIZE = ("INSTRUMENT:SELECT CH1", "VOLTAGE 5", "CHANNEL:OUTPUT ON", "OUTPUT ON")


async def test_nothing_written_since_sees_an_output_turned_on(tmp_path):
    """The control for the restart check: a server that set CH1 to 5 V and
    turned it and the master on after the mark fails it."""
    since = written_after_a_mark(tmp_path, ENERGIZE)
    held = sim_state(tmp_path)
    assert held["master"] is True and held["channels"]["CH1"]["volts"] == 5.0
    with pytest.raises(AssertionError):
        nothing_written_since(tmp_path, since)


@pytest.mark.parametrize(
    ("commands", "written"),
    [
        (("OUTPUT ON",), True),  # the master, held off with no channel on: sent
        (("INSTRUMENT:SELECT CH1", "VOLTAGE 5"), True),  # a setpoint alone
        (("INSTRUMENT:SELECT CH1", "CURRENT 0.2"), True),
        (("INSTRUMENT:SELECT CH1", "OUTPUT:TIMER:DELAY 5"), True),
        (("INSTRUMENT:SELECT CH3", "VOLTAGE:LIMIT 3"), True),  # a cap
        (("INSTRUMENT:SELECT CH1", "VOLTAGE?", "OUTPUT?", "VOLTAGE:LIMIT?"), False),
    ],
)
async def test_nothing_written_since_sees_each_setting(tmp_path, commands, written):
    """The restart check fails a setpoint, a timer, the master or a cap written
    after the mark, and passes reads."""
    since = written_after_a_mark(tmp_path, commands)
    if written:
        with pytest.raises(AssertionError):
            nothing_written_since(tmp_path, since)
    else:
        nothing_written_since(tmp_path, since)


async def test_nothing_written_since_sees_a_write_that_changes_nothing(tmp_path):
    """A setpoint written at the value it holds changes no state, so only the
    commands received show it, and the restart check still fails it."""
    setpoint = ("INSTRUMENT:SELECT CH1", "VOLTAGE 5")
    since = written_after_a_mark(tmp_path, ("VOLTAGE 5",), before=setpoint)
    assert sim_state(tmp_path)["transitions"][since[0] :] == []  # no state changed
    with pytest.raises(AssertionError):
        nothing_written_since(tmp_path, since)


async def test_nothing_written_since_sees_a_recalled_setpoint(tmp_path):
    """A setpoint changed by a command the header list doesn't name, a recall,
    shows only in the simulator's record, and the restart check still fails it."""
    saved = ("INSTRUMENT:SELECT CH1", "VOLTAGE 2", "*SAV 1", "VOLTAGE 5")
    since = written_after_a_mark(tmp_path, ("*RCL 1",), before=saved)
    assert not writes_setting("*RCL 1")  # not among the commands it checks
    assert sim_state(tmp_path)["channels"]["CH1"]["volts"] == 2.0
    with pytest.raises(AssertionError):
        nothing_written_since(tmp_path, since)


@pytest.mark.parametrize(
    ("command", "allowed"),
    [
        *((c, True) for c in sorted(REFUSAL_COMMANDS)),  # every earlier one
        ("SYSTEM:POSETUP?", True),  # the reviewer's verified PASSIVE read
        ("MEASURE:VOLTAGE? ALL", True),
        ("MEASURE:CURRENT? CH2", True),
        ("*SAV 1", False),
        ("*RCL 1", False),
        ("*RST", False),
        ("SYSTEM:POSETUP RST", False),
        ("VOLTAGE 5.25", False),
        ("VOLTAGE:LIMIT:STATE ON", False),
        ("OUTPUT OFF", False),
        ("APPLY CH1,5,0.1", False),
        ("INSTRUMENT:SELECT CH4", False),
        ("INSTRUMENT:COMBINE:SERIES", False),
        ("MEASURE:VOLTAGE? ALL;*SAV 1", False),  # a second command
        ("MEASURE:VOLTAGE? ALL *SAV", False),
        ("VOLTAGE?;VOLTAGE 5", False),
    ],
)
async def test_refusal_allows_passive_reads_only(command, allowed):
    """The control for the allow-list: every catalog PASSIVE read and the
    framing pass; a setting, a recall, a save or a second command fails."""
    assert refusal_may_send(command) is allowed


async def test_refusal_reads_are_passive_in_the_catalog():
    """The allow-list's own reads are ones the catalog marks PASSIVE, and nothing
    it allows from the catalog sets anything."""
    # The worker's own framing read, which the catalog marks internal: it drains
    # the error queue, and the list allows it by name.
    queries = {c for c in REFUSAL_COMMANDS if c.endswith("?")} - {"SYSTEM:ERROR?"}
    assert queries <= PASSIVE_QUERIES, queries - PASSIVE_QUERIES
    assert "SYSTEM:ERROR?" not in PASSIVE_QUERIES
    assert PASSIVE_QUERIES and all(q.endswith("?") for q in PASSIVE_QUERIES)
