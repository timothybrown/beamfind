"""scope_setup_restore, with the Tek family's learn_check and setup_send (plan Task
19; design 8).

The tool runs the
family on its simulated MSO2024B, through the server, its worker and its setup
store. A restore round-trip on the simulator is no bench evidence: it shows what
the server sends and reads, not what the scope does with it.
"""

import json
import re

import pytest
import scope.bench as bench_module
import test_server as srv
from conftest import FakeClock
from scope.bench import read, scope_bench  # noqa: F401 - bench fixture
from scope.conformance import SERIAL, DeviceTap, scope_unit

from beamfind.app import App
from beamfind.config import BenchConfig
from beamfind.instruments.tek_mso2000 import TekMSO2000Family
from beamfind.journal import AUDIT as AUDIT_FILE
from beamfind.journal import JournalError
from beamfind.scope import counting as driver_module
from beamfind.sim import tek_mso2000 as sim_module
from beamfind.sim.tek_mso2000 import SimMSO2000
from beamfind.stores import StoreRefused

pytestmark = pytest.mark.anyio

FAMILY = TekMSO2000Family
DRIVER = FAMILY(scope_unit(FAMILY))
TOOL = "scope_setup_restore"
SAVE = "SET?"
IDN = "*IDN?"
HEADER_OFF = "HEADer OFF"
# A setup saved while running, in the bench's spellings (Instruments.md 46, 65).
RUNNING = (
    "*RST;:ACQ:STOPA RUNST;STATE 1;MOD SAM;NUME INFI;NUMAV 16;:HEAD 0;:LOC NON"
    ";:ALI 0"
    ';:CH1:SCA 5.0000E-1;POS 0.0E+0;:CH1:LAB "";:HOR:SCA 4.0000E-3'
)


def check(text: str):
    return DRIVER.learn_check(text)


# --- The tool, on the simulated scope ------------------------------------------


def commands(sim) -> list[dict]:
    return [e.detail for e in sim.log if e.kind == "command"]


def texts(sim, start: int = 0) -> list[str]:
    return [c["text"] for c in commands(sim)[start:]]


async def snapshot(client) -> str:
    out = await read(client, "scope_setup_snapshot")
    return out["setup"]["id"]


def store(app):
    return app.drivers["scope"].setups


def keep(app, text: str, **fields) -> str:
    identity = app.workers["scope"].state.identity
    given = {
        "unit": "scope",
        "model": identity.row.idn_model,
        "firmware": identity.firmware,
        "session_public_id": None,
        "reason": "asked for",
    } | fields
    return store(app).save(text, **given).id


# The tap and the app the bench fixture made last (a test here runs one bench at a
# time), so that every restore's obligations are checked wherever one is called.
RIG: dict = {}
AUDIT_ALL = 1_000_000  # more records than any test's journal holds
MARKED = ("busy", "scope", "the setup restore")
CLEARED = ("busy_cleared", "scope", None)
# What a restore pins in the setup it sends (design 8), as the simulator holds it:
# stopped, the panel unlocked, aliases off.
FORCED = {"running": False, "lock": "NON", "alias": False}


def forced_values(sim) -> dict:
    """The simulator's own run state, panel lock and alias switch, read now."""
    return {"running": sim.running, "lock": sim.lock, "alias": sim.alias}


def audit_rows(app) -> list[dict]:
    """The audit file's records as they stand on disk, read straight from the
    file: no journal method, so no journal lock, is taken. A line that isn't a
    whole record (one being written) is passed over."""
    try:
        lines = (app.config.state_dir / AUDIT_FILE).read_bytes().split(b"\n")
    except FileNotFoundError:
        return []
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def marker_records(app, since: int) -> list[dict]:
    """The busy and cleared records on disk after the first ``since``."""
    rows = audit_rows(app)[since:]
    return [r for r in rows if r.get("type") in ("busy", "busy_cleared")]


def mark(record: dict) -> tuple:
    return record["type"], record["unit"], record.get("reason")


@pytest.fixture(autouse=True)
def recorded_rig(monkeypatch):
    RIG.clear()

    def tap(device) -> DeviceTap:
        RIG["tap"] = DeviceTap(device)
        return RIG["tap"]

    def app(*args, **kwargs) -> App:
        RIG["app"] = App(*args, **kwargs)
        return RIG["app"]

    monkeypatch.setattr(bench_module, "DeviceTap", tap)
    monkeypatch.setattr(bench_module, "App", app)


async def restore(client, setup_id: str, *, offsets: tuple[str, ...] = ()):
    """The tool's result, once what every restore owes the scope is checked in the
    traffic it saw and the journal it kept: nothing but reads before the learn
    string (R3a); no write but the framing from a restore that didn't send it
    (R3b); the busy marker cleared once, after the identity read's reply (R3c);
    every write of the call, in order and counted (R4a, R4b); and the marker's
    records on disk, counted (R4c).

    ``offsets`` are the offset writes the call sends again after all that, in order.
    With none given, there must be none.

    Three more are observed where and when they must hold, never taken from the
    code under test (R5a-R5c). As the device takes the call's one write that
    isn't framing, the simulator's own state reads stopped, unlocked and aliases
    off, and still does at the end of a restore that succeeded. As that write
    arrives, the journal on disk already holds the restore's marker, standing
    for the identity read's 30 s. And the kernel gets one read request for the
    identity read's reply on its connection, whether the reply came or not."""
    tap, app = RIG["tap"], RIG["app"]
    journal, sim = app.journal, tap.device
    try:
        result = check(store(app).get(setup_id)[1])
        sent = result.body if result.ok else None
    except StoreRefused, OSError:
        sent = None
    start = len(tap.received)
    answered, clears = [], []
    transfer, clear = tap.next_transfer, journal.busy_cleared
    own_clear = "busy_cleared" in vars(journal)  # a test's own stands in for it
    # The tap's hooks as the test left them, called through.
    before, after, requested = tap.before, tap.after, tap.on_read_request
    own_request = "on_read_request" in vars(tap)
    connection_of: dict[int, int] = {}  # each message's connection, by its index
    last_on: dict[int, int] = {}  # each connection's newest message, by index
    requests: list[tuple[int, int | None]] = []  # (connection, its newest message)
    marked_at_body: list[tuple[list[tuple], float | None]] = []
    forced_at_body: list[dict] = []

    def body_like(text: str) -> bool:
        # A write that isn't the framing: in a restore, only its learn string,
        # but for the offsets the test expects after it.
        return text != HEADER_OFF and text not in offsets and writes([text]) == [text]

    def next_transfer(max_len: int):
        chunk = transfer(max_len)
        if chunk is not None and chunk[1]:  # a reply has come whole
            answered.append(len(tap.received))
        return chunk

    def busy_cleared(unit: str) -> None:
        replied = answered[-1:] == [len(tap.received)]
        clears.append((tap.received[start:], replied))
        clear(unit)

    def arrived(text: str) -> None:
        index = len(tap.received) - 1  # the tap lists a message before this runs
        connection_of[index] = tap.connection
        last_on[tap.connection] = index
        if body_like(text):  # the marker on disk as the scope gets it (R5c)
            records = marker_records(app, on_disk)
            busy = [r for r in records if r["type"] == "busy"]
            left = busy[-1]["until_wall"] - app.wall() if busy else None
            marked_at_body.append(([mark(r) for r in records], left))
        if before is not None:
            before(text)

    def took(text: str) -> None:
        if body_like(text):  # what the scope holds once it has taken it (R5a)
            forced_at_body.append(forced_values(sim))
        if after is not None:
            after(text)

    def read_request(size: int) -> None:  # the kernel's, at the port (R5b)
        requests.append((tap.connection, last_on.get(tap.connection)))
        requested(size)

    audited = len(journal.recent_audit(AUDIT_ALL))
    on_disk = len(audit_rows(app))  # counted as the arrival hook reads the file
    tap.next_transfer, journal.busy_cleared = next_transfer, busy_cleared
    tap.before, tap.after, tap.on_read_request = arrived, took, read_request
    try:
        result = await client.call_tool(TOOL, {"setup_id": setup_id})
    finally:
        del tap.next_transfer
        tap.before, tap.after = before, after
        if own_request:
            tap.on_read_request = requested
        else:
            del tap.on_read_request
        if own_clear:
            journal.busy_cleared = clear
        else:
            del journal.busy_cleared
    traffic = tap.received[start:]
    rows = journal.recent_audit(AUDIT_ALL)[audited:]  # the call's, as kept on disk
    marks = [
        (r["type"], r["unit"], r.get("reason"))
        for r in rows
        if r["type"] in ("busy", "busy_cleared")
    ]
    if sent is not None and sent in traffic:
        at = traffic.index(sent)
        assert len(clears) == 1, clears
        seen, replied = clears[0]
        assert seen[at:] == [sent, IDN], seen
        # R5c: as the learn string reached the scope, the restore's marker stood
        # on disk, alone, through at least the identity read's deadline.
        assert [m for m, _ in marked_at_body] == [[MARKED]], marked_at_body
        assert marked_at_body[0][1] >= 30.0, marked_at_body
        # R5a: once the scope took it, it held the pinned values.
        assert forced_at_body == [FORCED], forced_at_body
        if not result.is_error:
            assert forced_values(sim) == FORCED, forced_values(sim)
        # R5b: one read request for the identity read's reply on its connection,
        # made while that query was the connection's newest message.
        asked = start + at + 1
        reads = [r for r in requests if r == (connection_of[asked], asked)]
        assert len(reads) == 1, requests
        # Its reply read, unless the read failed: the error says so.
        assert replied or result.is_error, seen
        # Every write of the call (R4a): the sequence's framing, the checked body
        # and, once its identity read has its reply, the framing that follows it,
        # each once. After an identity read that failed, nothing more.
        framed = [HEADER_OFF] if replied else []
        assert writes(traffic) == [HEADER_OFF, sent, *framed, *offsets], writes(traffic)
        # The journal's records (R4c): one marker for the restore and, unless a
        # test's own stand-in refuses to clear it, one clear, written after the
        # identity read; the learn string and that read in between.
        assert marks == [MARKED] + ([] if own_clear else [CLEARED]), marks
        kinds = [r["command"] if r["type"] == "command" else r["type"] for r in rows]
        written = kinds.index(sent)
        assert kinds.index("busy") < written < kinds.index(IDN, written), kinds
        if not own_clear:
            assert kinds.index(IDN, written) < kinds.index("busy_cleared"), kinds
    else:
        assert result.is_error
        # Refused (R4b): before the sequence, nothing at all reaches the scope;
        # inside it, its framing comes first and is the only write, once.
        assert writes(traffic) == traffic[:1] == [HEADER_OFF][: len(traffic)], traffic
        assert clears == [], clears
        assert marks == [], marks
    return result


async def restored(client, setup_id: str, **expected) -> dict:
    result = await restore(client, setup_id, **expected)
    assert not result.is_error, srv.text(result)
    return result.structured_content


async def refused_before_io(client, sim, app, setup_id: str, *needles: str) -> str:
    start = len(commands(sim))
    kept = len(store(app).list("scope"))
    result = await restore(client, setup_id)
    assert result.is_error
    message = srv.text(result)
    for needle in needles:
        assert needle in message, message
    assert texts(sim, start) == []
    assert len(store(app).list("scope")) == kept
    assert not app.leases.is_held("scope")
    return message


async def test_the_tool_is_configure_and_unmarked(bench):
    async with bench() as (_client, _sim, _tap, app, _clock):
        spec = app.registry.get(TOOL)
        assert spec.effect.name == "CONFIGURE"
        assert spec.marked is False


async def test_unknown_header_in_a_kept_setup_sends_nothing(bench):
    async with bench() as (client, sim, _tap, app, _clock):
        bad = keep(app, f"{RUNNING};:HARDCOPY START")
        await refused_before_io(client, sim, app, bad, ":HARDCOPY")
        # After a single-quoted label; and between two that a splitter knowing
        # only double quotes would read as one string, hiding the *IDN? (the
        # label with a double quote inside is refused first).
        after = keep(app, f"{RUNNING};:CH1:LAB 'x';*IDN?")
        await refused_before_io(client, sim, app, after, "*IDN?")
        smuggled = keep(app, f"{RUNNING};:CH1:LAB 'x\"';*IDN?;:CH2:LAB '\"'")
        await refused_before_io(client, sim, app, smuggled, ":CH1:LAB")
        await refused_before_io(client, sim, app, "s-20260101-000000-abcd", "no setup")


async def test_other_model_or_firmware_refused(bench):
    async with bench() as (client, sim, _tap, app, _clock):
        text = store(app).get(await snapshot(client))[1]
        for fields in ({"model": "MSO2014B"}, {"firmware": "v1.52"}):
            other = keep(app, text, **fields)
            await refused_before_io(client, sim, app, other, *fields.values())
        elsewhere = keep(app, text, unit="scope2")
        await refused_before_io(client, sim, app, elsewhere, "scope2")


async def test_tampered_store_file_refused(bench):
    async with bench() as (client, sim, _tap, app, _clock):
        setup_id = await snapshot(client)
        path = store(app).root / f"{setup_id}.json"
        original = json.loads(path.read_text())

        def edit(text: str, *, fix_size: bool = True) -> None:
            record = dict(original, text=text)
            if fix_size:
                record["bytes"] = len(text.encode())
            path.write_text(json.dumps(record))

        # Added as a relative header, it continues the last path.
        edit(original["text"] + ";LOCK ALL")
        await refused_before_io(client, sim, app, setup_id, "LOCK")
        # Added with its own path, it is a second lock setting.
        edit(original["text"] + ";:LOCK ALL")
        await refused_before_io(client, sim, app, setup_id, ":LOCK", "more than once")
        # Its size left as it was, the store refuses it.
        edit(original["text"] + ";:LOCK ALL", fix_size=False)
        await refused_before_io(client, sim, app, setup_id, "bytes")
        # The lock edited in place is forced back: the scope ends unlocked.
        edit(original["text"].replace(":LOC NON", ":LOC ALL"))
        out = await restored(client, setup_id)
        assert sim.lock == "NON"
        assert out["restored"]["id"] == setup_id


async def test_restore_waits_out_the_silence(bench, monkeypatch):
    """The scope is silent about 10.5 s after a restore (bench). The restore waits
    in its own sequence, on one identity read whose deadline is at least 30 s;
    neither the error queue's reads nor the worker's recovery meet the silence."""
    async with bench() as (client, sim, _tap, app, clock):
        setup_id = await snapshot(client)
        body = check(store(app).get(setup_id)[1]).body
        # Longer than the bench's silence, short of the read's deadline.
        monkeypatch.setattr(sim_module, "RESTORE_SILENCE_S", 29.0)
        generation = app.workers["scope"].state.generation
        start = len(commands(sim))
        began = clock.monotonic()
        await restored(client, setup_id)
        sent = commands(sim)[start:]
        at = [c["text"] for c in sent].index(body)
        assert sent[at + 1]["text"] == IDN
        assert sent[at + 2]["text"] == HEADER_OFF
        assert [c["text"] for c in sent].count(IDN) == 1
        assert {c["connection"] for c in sent} == {sent[0]["connection"]}
        # The error queue is read after the reply, at the sequence's end.
        assert "*ESR?" not in [c["text"] for c in sent[:at]]
        assert "*ESR?" in [c["text"] for c in sent[at + 2 :]]
        assert clock.monotonic() - began >= 29.0
        assert not any(e.kind in ("reauthorize", "hang") for e in sim.log)
        state = app.workers["scope"].state
        assert state.generation == generation
        assert state.health.name == "OK"


async def test_restore_marks_and_clears_busy(bench):
    async with bench() as (client, _sim, _tap, app, clock):
        setup_id = await snapshot(client)
        body = check(store(app).get(setup_id)[1]).body
        await restored(client, setup_id)
        audit = app.journal.recent_audit(200)
        kinds = [(r["type"], r.get("command"), r.get("until_wall")) for r in audit]
        sent = next(i for i, k in enumerate(kinds) if k[1] == body)
        marked = max(i for i, k in enumerate(kinds[:sent]) if k[0] == "busy")
        identity = next(i for i, k in enumerate(kinds) if i > sent and k[1] == IDN)
        cleared = next(
            i for i, k in enumerate(kinds) if i > identity and k[0] == "busy_cleared"
        )
        assert marked < sent < identity < cleared
        # The marker outlasts the identity read, which ended before now.
        assert audit[marked]["until_wall"] > clock.wall()
        assert audit[marked]["reason"] == "the setup restore"
        assert app.journal.busy_until("scope") is None


async def test_busy_is_cleared_after_ambiguous_io_in_the_restore(bench, monkeypatch):
    """Decision (outcome 4): the marker is cleared after ambiguous I/O, as for
    every caller. The quarantine owns the device from there, and the identity read
    can only time out at 30 s, well after the longest silence the bench saw. The
    one read is never followed by a second on that connection."""
    async with bench() as (client, sim, _tap, app, _clock):
        setup_id = await snapshot(client)
        body = check(store(app).get(setup_id)[1]).body
        monkeypatch.setattr(sim_module, "RESTORE_SILENCE_S", 45.0)
        start = len(commands(sim))
        result = await restore(client, setup_id)
        assert result.is_error
        sent = commands(sim)[start:]
        at = [c["text"] for c in sent].index(body)
        connection = sent[at]["connection"]
        after = [c["text"] for c in sent[at + 1 :] if c["connection"] == connection]
        assert after == [IDN]
        assert app.journal.busy_until("scope") is None
        message = srv.text(result)
        # What it replaced was kept, so the error says how to undo it.
        (replaced,) = [
            r
            for r in store(app).list("scope")
            if r.id != setup_id and r.reason == "asked for"
        ]
        assert "not read" in message, message
        assert f"{replaced.id} holds what it replaced" in message, message


async def test_restore_keeps_the_record(bench):
    """A setup saved while running comes back stopped and unlocked, the record on
    screen kept (bench 2026-12-13, where the scope did the same)."""
    async with bench() as (client, sim, _tap, app, clock):
        sim.press_run()
        clock.sleep(1.0)
        sim.lock = "ALL"
        setup_id = await snapshot(client)
        text = store(app).get(setup_id)[1]
        assert ";STATE 1;" in text and ":LOC ALL" in text
        sim.press_stop()
        if sim.record is None:
            sim.acquire()
        record = sim.record.id
        out = await restored(client, setup_id)
        assert sim.record.id == record
        assert not sim.running
        assert sim.lock == "NON"
        assert out["running"] is False
        assert out["notes"] == [KEPT], out["notes"]


async def test_restore_saves_current_first(bench):
    async with bench() as (client, sim, _tap, app, _clock):
        target = await snapshot(client)
        kept_scale = sim.channels["CH1"].scale
        assert kept_scale != 2.0
        sim.channels["CH1"].scale = 2.0
        sim.time_scale = 1e-3
        current = sim._learn_string()
        start = len(commands(sim))
        out = await restored(client, target)
        sent = texts(sim, start)
        body = check(store(app).get(target)[1]).body
        # One SET?, before the restore, read once for both saves (decision,
        # outcome 5): the lease's automatic save and the record the restore
        # replaces, to undo it with.
        assert sent.count(SAVE) == 1
        assert sent.index(SAVE) < sent.index(body)
        replaced = out["replaced"]
        assert replaced["reason"] == "asked for"
        assert store(app).get(replaced["id"])[1] == current
        automatic = [r for r in store(app).list("scope") if r.id not in (target,)]
        assert sorted(r.reason for r in automatic) == [
            "asked for",
            "before the first change",
        ]
        assert app.leases.live_setup_id("scope") in {r.id for r in automatic}
        assert sim.channels["CH1"].scale == kept_scale
        # What changed, as read back.
        changed = {c["setting"]: c for c in out["changed"]}
        assert changed["CH1.volts_per_div"]["before"] == 2.0
        assert changed["CH1.volts_per_div"]["after"] == kept_scale
        assert changed["timebase.seconds_per_div"]["before"] == 1e-3
        # A second restore in the lease reads SET? once more, for its own record,
        # and makes no second automatic save.
        start = len(commands(sim))
        undo = await restored(client, replaced["id"])
        assert texts(sim, start).count(SAVE) == 1
        assert sim.channels["CH1"].scale == 2.0
        reasons = [r.reason for r in store(app).list("scope")]
        assert reasons.count("before the first change") == 1
        assert undo["replaced"]["id"] not in (target, replaced["id"])


async def test_a_refused_save_sends_nothing(bench, monkeypatch):
    """What the restore replaces is kept before the send, or nothing is sent; and
    no automatic save is made for a call that sent no write."""
    async with bench() as (client, sim, _tap, app, _clock):
        setup_id = await snapshot(client)
        body = check(store(app).get(setup_id)[1]).body
        save = store(app).save

        def refuse(text, **fields):
            if fields["reason"] == "asked for":
                raise OSError("the disk is full")
            return save(text, **fields)

        monkeypatch.setattr(store(app), "save", refuse)
        start = len(commands(sim))
        result = await restore(client, setup_id)
        assert result.is_error
        message = srv.text(result)
        assert "the disk is full" in message and "wasn't sent" in message, message
        assert body not in texts(sim, start)
        assert [r.id for r in store(app).list("scope")] == [setup_id]


async def test_a_refused_automatic_save_sends_only_the_framing(bench, monkeypatch):
    # The lease's own save, the last before the send, refused while the scope
    # runs: the helper checks the framing is the call's one write (R4b).
    async with bench() as (client, sim, _tap, app, clock):
        setup_id = await snapshot(client)
        save = store(app).save

        def refuse(text, **fields):
            if fields["reason"] == "before the first change":
                raise OSError("the disk is full")
            return save(text, **fields)

        monkeypatch.setattr(store(app), "save", refuse)
        sim.press_run()
        clock.sleep(1.0)
        result = await restore(client, setup_id)
        assert result.is_error and "the disk is full" in srv.text(result)
        assert sim.running


async def test_restore_without_time_for_the_wait_sends_nothing(bench, monkeypatch):
    """With less than the identity read's 30 s left, nothing is sent: a read
    cut short in the silence would be a second read's risk."""
    async with bench() as (client, sim, _tap, app, _clock):
        setup_id = await snapshot(client)
        body = check(store(app).get(setup_id)[1]).body
        monkeypatch.setattr(driver_module, "RESTORE_SEQUENCE_S", 20.0)
        start = len(commands(sim))
        result = await restore(client, setup_id)
        assert result.is_error
        message = srv.text(result)
        assert "needs 30 s" in message and "no setting was changed" in message, message
        assert body not in texts(sim, start)
        assert app.journal.busy_until("scope") is None


async def test_unread_settings_say_not_read(bench):
    """What the scope didn't answer in a known form is "not read", never off; and
    the read-back refreshes bench_status's snapshot."""
    async with bench() as (client, _sim, tap, app, _clock):
        setup_id = await snapshot(client)
        body = check(store(app).get(setup_id)[1]).body
        restoring = []

        def garble(text: str):
            if text == body:
                restoring.append(True)
            if restoring and text in ("SELect:CH2?", "CH1:SCAle?"):
                return lambda reply: b"WHAT\n"
            return None

        tap.rewrite = garble
        app.workers["scope"].state.snapshot = None
        out = await restored(client, setup_id)
        changed = {c["setting"]: c for c in out["changed"]}
        assert changed["CH2.enabled"]["after"] == "not read"
        assert changed["CH1.volts_per_div"]["after"] == "not read"
        snap = app.workers["scope"].state.snapshot
        assert snap is not None
        assert snap["enabled_channels"]["CH2"] is None


@pytest.mark.parametrize("side", ["before", "both"])
async def test_a_setting_unread_before_or_on_both_sides_says_so(bench, side):
    """A reply in an unknown form before the restore, or before and after it, is
    "not read" on that side, and the setting is listed though the scope holds
    the same scale throughout."""
    async with bench() as (client, sim, tap, _app, _clock):
        setup_id = await snapshot(client)
        scale = sim.channels["CH1"].scale
        restoring = []  # the learn string has reached the scope

        def garble(text: str):
            if text.startswith("*RST"):
                restoring.append(text)
            if text == "CH1:SCAle?" and (side == "both" or not restoring):
                return lambda reply: b"WHAT\n"
            return None

        tap.rewrite = garble
        out = await restored(client, setup_id)
        assert restoring, "the learn string never reached the scope"
        assert sim.channels["CH1"].scale == scale
        after = "not read" if side == "both" else scale
        assert out["changed"] == [
            {"setting": "CH1.volts_per_div", "before": "not read", "after": after}
        ], out["changed"]


# An edge trigger's level belongs to a channel or digital pod. On LINE
# no level applies. It is listed only where it applies on one
# side ("doesn't apply" on the other), and is never "not read" for not applying.
DOESNT_APPLY = "doesn't apply"


@pytest.mark.parametrize("source", ["LINE", "CH1"])
async def test_restoring_the_same_edge_setup_reports_no_change(bench, source):
    async with bench() as (client, sim, _tap, _app, _clock):
        sim.trigger_source = source
        assert sim.trigger_type == "EDG"
        setup_id = await snapshot(client)
        out = await restored(client, setup_id)
        assert out["changed"] == [], out["changed"]


@pytest.mark.parametrize(
    ("source", "garbled", "expected"),
    [
        # A source that wasn't read can't say the level doesn't apply.
        ("LINE", "TRIGger:A:EDGE:SOUrce?", ["trigger.level_v", "trigger.source"]),
        # A level that applies, on CH1 or D8's pod, but wasn't read.
        ("CH1", "TRIGger:A:LEVel:CH1?", ["trigger.level_v"]),
        ("D8", "TRIGger:A:LEVel:D8?", ["trigger.level_v"]),
    ],
    ids=["source", "level", "line-level"],
)
async def test_an_edge_reading_that_failed_stays_not_read(
    bench, source, garbled, expected
):
    async with bench() as (client, sim, tap, _app, _clock):
        sim.trigger_source = source
        setup_id = await snapshot(client)
        tap.rewrite = lambda text: (
            (lambda reply: b"WHAT\n") if text == garbled else None
        )
        out = await restored(client, setup_id)
        assert out["changed"] == [
            {"setting": name, "before": "not read", "after": "not read"}
            for name in expected
        ], out["changed"]


@pytest.mark.parametrize(("kept", "current"), [("LINE", "CH1"), ("CH1", "LINE")])
async def test_a_level_that_applies_on_one_side_only_says_where(bench, kept, current):
    async with bench() as (client, sim, _tap, _app, _clock):
        sim.channels["CH1"].trigger_level = 0.5
        sim.trigger_source = kept
        setup_id = await snapshot(client)
        sim.trigger_source = current
        out = await restored(client, setup_id)
        assert sim.trigger_source == kept
        level = {"CH1": sim.channels["CH1"].trigger_level, "LINE": DOESNT_APPLY}
        named = {"CH1": "CH1", "LINE": "line"}  # the tool's word for each source
        assert out["changed"] == [
            {
                "setting": "trigger.level_v",
                "before": level[current],
                "after": level[kept],
            },
            {
                "setting": "trigger.source",
                "before": named[current],
                "after": named[kept],
            },
        ], out["changed"]


async def test_setup_text_names_the_unprintable_header(bench):
    async with bench() as (client, _sim, tap, _app, _clock):

        def bell(text: str):
            if text == SAVE:
                return lambda reply: reply.replace(b":HOR:SCA ", b":HOR:SCA \x07", 1)
            return None

        tap.rewrite = bell
        result = await client.call_tool("scope_setup_snapshot", {})
        assert result.is_error
        message = srv.text(result)
        assert ":HOR:SCA" in message, message
        assert "next" in message.lower() or "call again" in message, message


async def test_a_label_holding_a_question_mark_is_restored(bench):
    """The label goes out through the catalog's restore form and the transport as
    the scope wrote it, and the simulator reads it back."""
    async with bench() as (client, sim, tap, app, _clock):
        text = store(app).get(await snapshot(client))[1] + ';:CH1:LAB "Vout?"'
        setup_id = keep(app, text)
        tap.received.clear()
        out = await restored(client, setup_id)
        (sent,) = [t for t in tap.received if t.startswith("*RST")]
        assert sent.endswith(';:CH1:LAB "Vout?"'), sent
        assert sim.channels["CH1"].label == "Vout?"
        assert out["restored"]["id"] == setup_id
        assert not any(e.kind == "not_modelled" for e in sim.log)


async def test_a_labelled_setup_keeps_its_labels_through_a_restore_and_undo(bench):
    # R1b: a snapshot holds the labels, a restore puts them back and its undo
    # brings back the ones it replaced.
    async with bench() as (client, sim, _tap, _app, _clock):
        sim.turn("CH1:LAB", '"Vout 1?"')
        target = await snapshot(client)
        sim.turn("CH1:LAB", '"CLK 2?"')
        out = await restored(client, target)
        first = sim.channels["CH1"].label
        await restored(client, out["replaced"]["id"])
        assert (first, sim.channels["CH1"].label) == ("Vout 1?", "CLK 2?")


@pytest.mark.parametrize("offset", [1, 2, 25])
async def test_a_labelled_setup_gets_its_offset_back(bench, offset):
    # R1c, through the tool: CH2 at 1 V/div, labelled. Its reset 2 mV/div clips an
    # offset beyond 1 V (Prog 2-102, 2-105), which then goes again.
    async with bench() as (client, sim, _tap, _app, _clock):
        sim.turn("CH1:LAB", '"Vout"')
        sim.turn("CH2:SCA", "1")
        sim.turn("CH2:OFFS", str(offset))
        target = await snapshot(client)
        sim.turn("CH2:SCA", "0.002")
        sim.turn("CH1:LAB", '""')
        clipped = (f"CH2:OFFSet {offset:.6E}",) if offset > 1 else ()
        await restored(client, target, offsets=clipped)
        ch = sim.channels["CH2"]
        assert (ch.scale, ch.offset, sim.channels["CH1"].label) == (1, offset, "Vout")


# The note on the record on screen (bench 2026-12-13: a restore sent stopped kept
# the record of a scope stopped before it). Run state before x after:
#   stopped, stopped:            kept, if there is one (a scope that has
#                                acquired nothing since power-on reads stopped)
#   running, stopped:            not known (it was acquiring)
#   a waiting Single, stopped:   not known (a waiting Single reads running)
#   not read, stopped:           not known
#   any, running or not read:    not known, and the run state sent was stopped
# Each case's notes are compared whole, so a claim added beside the right one
# fails too. Each is written out in full: every reason the readings give, before
# and then after, in one sentence.
KEPT = (
    "If a record was on screen, it was kept: the scope read stopped before the"
    " restore and after it, and the setup's run state was sent stopped (bench,"
    " 2026-12-13)."
)
# By what the scope read before and after (a waiting Single reads running).
NOTES = {
    ("stopped", "stopped"): KEPT,
    ("running", "stopped"): (
        "scope read running before the restore (a Single waiting for its trigger"
        " reads running too), so whether the record on screen is the one from"
        " before isn't known."
    ),
    ("not read", "stopped"): (
        "scope's run state wasn't read before the restore, so whether the record"
        " on screen is the one from before isn't known."
    ),
    ("stopped", "running"): (
        "scope's run state read back as running after the restore, which sends it"
        " stopped, so whether the record on screen is the one from before isn't"
        " known."
    ),
    ("running", "running"): (
        "scope read running before the restore (a Single waiting for its trigger"
        " reads running too); its run state read back as running after the"
        " restore, which sends it stopped, so whether the record on screen is the"
        " one from before isn't known."
    ),
    ("not read", "running"): (
        "scope's run state wasn't read before the restore; its run state read back"
        " as running after the restore, which sends it stopped, so whether the"
        " record on screen is the one from before isn't known."
    ),
    ("stopped", "not read"): (
        "scope's run state wasn't read after the restore, which sends it stopped,"
        " so whether the record on screen is the one from before isn't known."
    ),
    ("running", "not read"): (
        "scope read running before the restore (a Single waiting for its trigger"
        " reads running too); its run state wasn't read after the restore, which"
        " sends it stopped, so whether the record on screen is the one from before"
        " isn't known."
    ),
    ("not read", "not read"): (
        "scope's run state wasn't read before the restore; its run state wasn't"
        " read after the restore, which sends it stopped, so whether the record on"
        " screen is the one from before isn't known."
    ),
}


async def test_the_description_promises_no_record_kept(bench):
    # What the assistant reads before the call says only what the bench showed.
    async with bench() as (client, _sim, _tap, _app, _clock):
        (tool,) = [t for t in (await client.list_tools()).tools if t.name == TOOL]
        described = " ".join(tool.description.split())
        assert "record on screen kept" not in described, described
        assert "the record on screen is the one from before" not in described
        assert (
            "a scope already stopped kept the record on screen when the restore sent"
            " its run state stopped" in described
        ), described


async def test_the_description_names_the_reason_the_replaced_setup_is_kept_under(
    bench,
):
    # An assistant filtering setup_list by reason finds the one the description
    # names: the record the restore returns as replaced.
    async with bench() as (client, _sim, _tap, app, _clock):
        (tool,) = [t for t in (await client.list_tools()).tools if t.name == TOOL]
        described = " ".join(tool.description.split())
        assert 'with the reason "asked for"' in described, described
        assert 'as "replaced"' not in described, described
        assert (
            "as far as the scope allows" in described
            and "Beamfind then sends that offset once more" in described
        )
        out = await restored(client, await snapshot(client))
        assert out["replaced"]["reason"] == "asked for"
        (record,) = [
            r for r in store(app).list("scope") if r.id == out["replaced"]["id"]
        ]
        assert record.reason == "asked for"


async def test_a_restore_claims_no_record_on_a_scope_that_has_none(bench):
    # A new sim has acquired nothing, and reads stopped before and after.
    async with bench() as (client, sim, _tap, _app, _clock):
        target = await snapshot(client)
        assert sim.record is None and sim.numacq == 0
        out = await restored(client, target)
        assert sim.record is None
        assert out["notes"] == [KEPT], out["notes"]


@pytest.mark.parametrize("after", ["stopped", "running", "not read"])
@pytest.mark.parametrize("before", ["stopped", "running", "single", "not read"])
async def test_the_record_note_says_only_what_the_run_states_read(bench, before, after):
    """R5d: every run state before (the simulator's own: stopped, running or a
    Single waiting for its trigger; or a garbled reading) and after (the
    simulator's stopped, or a reading of running or a garbled one), and the
    notes compared whole."""
    async with bench() as (client, sim, tap, _app, clock):
        setup_id = await snapshot(client)
        record = sim.acquire()
        if before == "running":
            sim.press_run()
            clock.sleep(1.0)
        elif before == "single":
            sim.trigger_mode, sim.trigger_source = "NORM", "CH1"
            sim.press_single()
            clock.sleep(3.0)
            assert sim.running and sim.record is record  # waiting for its trigger
        restoring = []  # the learn string has reached the scope
        readings = {"running": b"1\n", "not read": b"WHAT\n"}

        def reading(text: str):
            if text.startswith("*RST"):
                restoring.append(text)
            if text != "ACQuire:STATE?":
                return None
            if restoring:
                data = readings.get(after)
            else:
                data = readings["not read"] if before == "not read" else None
            return None if data is None else lambda reply: data

        tap.rewrite = reading
        out = await restored(client, setup_id)
        assert restoring, "the learn string never reached the scope"
        assert out["running"] is {"stopped": False, "running": True}.get(after)
        read_before = "running" if before == "single" else before
        assert out["notes"] == [NOTES[read_before, after]], out["notes"]
        if (before, after) == ("stopped", "stopped"):
            assert sim.record is record


def writes(sent: list[str]) -> list[str]:
    """What of ``sent`` isn't a read: a message with any unit that isn't a query
    (none before the learn string holds a quoted ;). Every scope sequence starts
    with its framed HEADer OFF, a connection setting, so that one is the only
    write expected."""
    return [
        text
        for text in sent
        if not all(unit.strip().endswith("?") for unit in text.split(";"))
    ]


async def test_a_restore_sends_only_reads_before_its_learn_string(bench):
    """Nothing is written before the learn string, not even a stop: a refused
    restore would leave it, and the automatic save would keep the stopped scope."""
    async with bench() as (client, sim, tap, app, clock):
        sim.press_run()
        clock.sleep(1.0)
        setup_id = await snapshot(client)
        body = check(store(app).get(setup_id)[1]).body
        tap.received.clear()
        await restored(client, setup_id)
        before = tap.received[: tap.received.index(body)]
        assert SAVE in before
        assert writes(before) == [HEADER_OFF], before


async def test_a_restore_refused_after_its_save_sends_no_write(bench, monkeypatch):
    async with bench() as (client, sim, tap, _app, clock):
        sim.press_run()
        clock.sleep(1.0)
        setup_id = await snapshot(client)
        monkeypatch.setattr(driver_module, "RESTORE_SEQUENCE_S", 20.0)
        tap.received.clear()
        result = await restore(client, setup_id)
        assert result.is_error and "needs 30 s" in srv.text(result), srv.text(result)
        assert SAVE in tap.received  # refused after its save
        assert writes(tap.received) == [HEADER_OFF], tap.received
        assert sim.running


async def test_the_identity_read_is_given_30_s_at_the_transport(bench, monkeypatch):
    """The timeout the port is given for the identity read after the learn
    string, in an ordinary restore: at least 30 s (design 8)."""
    async with bench() as (client, _sim, tap, app, _clock):
        setup_id = await snapshot(client)
        body = check(store(app).get(setup_id)[1]).body
        given = []
        requested = tap.on_read_request

        def observe(size: int) -> None:
            if body in tap.received and tap.received[-1] == IDN:
                given.append(app.workers["scope"]._transport._port.timeout_ms)
            requested(size)

        monkeypatch.setattr(tap, "on_read_request", observe)
        tap.received.clear()
        await restored(client, setup_id)
        assert len(given) == 1 and given[0] >= 30_000, given


async def test_the_restore_marks_40_s_covering_its_identity_read(bench):
    """The marker stands 40 s from the learn string's write (design 8): through
    the write and the identity read's whole 30 s deadline after it."""
    async with bench() as (client, _sim, tap, app, clock):
        setup_id = await snapshot(client)
        body = check(store(app).get(setup_id)[1]).body
        arrived = []
        tap.before = lambda text: arrived.append((text, clock.wall()))
        await restored(client, setup_id)
        (marker,) = [
            r
            for r in app.journal.recent_audit(200)
            if r["type"] == "busy" and r["reason"] == "the setup restore"
        ]
        sent = [text for text, _ in arrived]
        at = sent.index(body)
        assert sent[at + 1] == IDN
        written, asked = arrived[at][1], arrived[at + 1][1]
        assert marker["until_wall"] - written == pytest.approx(40.0, abs=0.01)
        assert marker["until_wall"] >= asked + 30.0


@pytest.mark.parametrize("left", ["after the read", "just written"])
async def test_a_restart_waits_out_a_restore_marker_left_standing(
    tmp_path, monkeypatch, left
):
    """A restore whose marker couldn't be cleared leaves it standing; the next
    start-up sends nothing to the scope, its identity query included, until the
    marker's time is up: what the identity read left of it, or nearly all of its
    40 s, as a run that died just after writing it would leave (R3d)."""
    clock = FakeClock()
    sim = SimMSO2000(serial=SERIAL, clock=clock.monotonic)
    tap = DeviceTap(sim)

    def app() -> App:
        return App(
            BenchConfig(units={"scope": scope_unit(FAMILY)}, state_dir=tmp_path),
            simulate=True,
            sims={"scope": tap},
            monotonic=clock.monotonic,
            sleep=clock.sleep,
            wall=clock.wall,
            hand_back_poll_s=None,
        )

    def unclearable(unit: str) -> None:
        raise JournalError("the disk is full")

    session = srv.new_session()
    reset = srv.current_session.set(session)
    try:
        first = app()
        RIG.update(tap=tap, app=first)
        async with srv.running(first, session):
            await srv.settle(first)
            async with srv.connected(first, "2026-07-28", session) as client:
                setup_id = await snapshot(client)
                monkeypatch.setattr(first.journal, "busy_cleared", unclearable)
                await restored(client, setup_id)
        if left == "just written":
            first.journal.busy("scope", clock.wall() + 40.0, "the setup restore")
        until = first.journal.busy_until("scope")
        assert until is not None and until > clock.wall()
        assert (until - clock.wall() > 30.0) == (left == "just written")
        arrived = []
        tap.before = lambda text: arrived.append((clock.wall(), text))
        restarted = app()
        async with srv.running(restarted, session):
            await srv.settle(restarted)
            assert arrived, "nothing was sent"
            assert arrived[0][0] >= until, (arrived[0], until)
    finally:
        srv.current_session.reset(reset)


# Level, slope and source as read on each side of a restore.
EDGE_VALUES = {
    "channel": (1.0, "rising", "CH2"),
    "line": (DOESNT_APPLY, "rising", "line"),
    "video": (DOESNT_APPLY,) * 3,
    "unread": ("not read",) * 3,
}


@pytest.mark.parametrize("before", EDGE_VALUES)
@pytest.mark.parametrize("after", EDGE_VALUES)
async def test_restore_reports_edge_applicability_on_each_side(bench, before, after):
    async with bench() as (client, sim, tap, _app, _clock):
        sim.turn("TRIG:A:TYP", "VID" if after == "video" else "EDG")
        sim.trigger_source = "LINE" if after == "line" else "CH2"
        sim.turn("CH2:SCA", "0.5")  # put 1 V on screen
        sim.turn("TRIG:A:LEV:CH2", "1")
        setup_id = await snapshot(client)
        if before == "video":
            sim.turn("TRIG:A:TYP", "VID")
        else:
            trigger = (
                {"source": "line"}
                if before == "line"
                else {"source": "CH2", "level_v": 1}
            )
            configured = await client.call_tool("scope_configure", {"trigger": trigger})
            assert not configured.is_error, srv.text(configured)

        side = before

        def unread(text):
            nonlocal side
            if text.startswith("*RST"):
                side = after
            if text == "TRIGger:A:TYPe?" and side == "unread":
                return lambda reply: b"WHAT\n"

        tap.rewrite = unread
        out = await restored(client, setup_id)
        assert sim.trigger_type == ("VID" if after == "video" else "EDG")
        fields = ["trigger.level_v", "trigger.slope", "trigger.source"]
        changes = {
            c["setting"]: (c["before"], c["after"])
            for c in out["changed"]
            if c["setting"] in fields
        }
        assert changes == {
            name: (old, new)
            for name, old, new in zip(
                fields, EDGE_VALUES[before], EDGE_VALUES[after], strict=True
            )
            if old != new or new == "not read"
        }


@pytest.mark.parametrize(
    ("case", "gain", "offset", "clipped"),
    [
        ("sent", 1, 1.5, 1),  # bench 2026-12-22
        ("sent", 0.5, 20, 2),  # bench 2026-12-19
        ("sent in amps", 1, 1.5, 1),
        ("too late", 1, 1.5, 1),
        ("offset unread", 1, 1.5, 1),
        ("scale unread", 1, 1.5, 1),  # so the offset's limit isn't known
        ("not stopped", 1, 1.5, 1),  # the write could start its run over
    ],
)
async def test_a_clipped_offset_is_sent_once_more_or_warned_of(
    bench, monkeypatch, case, gain, offset, clipped
):
    async with bench() as (client, sim, tap, _app, _clock):
        for setting, value in (("PRO:GAIN", gain), ("SCA", 1), ("OFFS", offset)):
            sim.turn(f"CH2:{setting}", str(value))
        if case == "sent in amps":
            sim.turn("CH2:YUN", '"A"')
        target = await snapshot(client)
        tap.received.clear()
        if case == "too late":
            monkeypatch.setattr(driver_module, "RESTORE_SEQUENCE_S", 40.0)
        query, reply = {
            "offset unread": ("CH2:OFFSet?", b"?\n"),
            "scale unread": ("CH2:SCAle?", b"?\n"),
            "not stopped": ("ACQuire:STATE?", b"1\n"),
        }.get(case, (None, b""))

        def rewrite(text):
            restoring = any(t.startswith("*RST") for t in tap.received)
            return (lambda _: reply) if restoring and text == query else None

        tap.rewrite = rewrite
        sent = (f"CH2:OFFSet {offset:.6E}",) if case.startswith("sent") else ()
        out = await restored(client, target, offsets=sent)
        assert sim.channels["CH2"].offset == (offset if sent else clipped)
        notes = [n for n in out["notes"] if "CH2" in n and "offset" in n]
        if sent:
            [note] = notes
            assert "sent again" in note and "warning" not in note
        else:
            read = "could not be read" if case == "offset unread" else f"as {clipped} V"
            [note] = notes
            assert f"saved as {offset} V and" in note and read in note


async def test_matching_restore_checks_every_level_without_warning(bench):
    async with bench() as (client, sim, tap, _app, _clock):
        sim.trigger_source = "CH3"
        sim.channels["CH1"].label = "test;:CH1:OFFS 20"
        target = await snapshot(client)
        sim.channels["CH1"].offset = 0.25
        tap.received.clear()
        out = await restored(client, target)
        assert out["notes"] == [KEPT]
        after = tap.received[tap.received.index(IDN) + 1 :]
        for ch in sim.channels:
            assert after.count(f"TRIGger:A:LEVel:{ch}?") == 1


@pytest.mark.parametrize("unit", ["V", "A"])
async def test_restore_compares_each_setting_with_the_saved_target(bench, unit):
    async with bench() as (client, sim, tap, _app, _clock):
        sim.trigger_source, sim.channels["CH1"].unit = "CH1", unit
        target = await snapshot(client)

        def changed(cmd):
            if cmd.startswith("*RST"):
                sim.channels["CH1"].gain = 0.5
                sim.channels["CH1"].scale = 2
                sim.channels["CH1"].trigger_level = 0.4
                sim.channels["CH3"].trigger_level = 1.2

        tap.after = changed
        out = await restored(client, target)
        for setting, saved, readback in [
            ("CH1 gain", "1", "0.5"),
            ("CH1 scale", f"0.5 {unit}/div", f"2 {unit}/div"),
            ("CH1 trigger level", f"0 {unit}", f"0.4 {unit}"),
            ("CH3 trigger level", "1.44 V", "1.2 V"),
        ]:
            [warning] = [n for n in out["notes"] if setting in n]
            assert (
                f"saved as {saved}" in warning and f"read back as {readback}" in warning
            )


@pytest.mark.parametrize("offset", [0.001234567, -0.001234567, 0.1234567, 0.123456])
async def test_exact_restore_allows_the_offset_query_precision(bench, offset):
    async with bench() as (client, sim, tap, *_):
        sim.channels["CH1"].offset = offset
        target = await snapshot(client)
        sim.channels["CH1"].offset = 0
        out = await restored(client, target)
        assert sim.channels["CH1"].offset == offset
        assert not [n for n in out["notes"] if "CH1 offset" in n]

        # More digits in the individual reply narrow its interval, even
        # when the extra digits are zeros. A sign change never matches.
        for reply in (f"{offset + 1e-7:.8f}", str(-offset)):
            tap.rewrite = lambda cmd, reply=reply: (
                (lambda _: (reply + "\n").encode()) if cmd == "CH1:OFFSet?" else None
            )
            again = (f"CH1:OFFSet {offset:.6E}",)
            out = await restored(client, target, offsets=again)
            assert any("CH1 offset" in n for n in out["notes"])


@pytest.mark.parametrize("sign", [1, -1])
async def test_restore_uses_the_actual_digits_either_side_of_a_power(bench, sign):
    async with bench() as (client, sim, tap, *_):
        for saved, warns in [(0.99999996, False), (0.9999999, True), (1.00004, False)]:
            sim.channels["CH1"].offset = sign * saved
            target = await snapshot(client)
            for digits, expected in [(4, warns), (8, True)]:
                reply = f"{sign:.{digits}f}\n".encode()
                tap.rewrite = lambda cmd, reply=reply: (
                    (lambda _: reply) if cmd == "CH1:OFFSet?" else None
                )
                again = (f"CH1:OFFSet {sign * saved:.6E}",) if expected else ()
                out = await restored(client, target, offsets=again)
                assert any("CH1 offset" in n for n in out["notes"]) == expected


async def test_digital_restore_changes_in_both_directions(bench):
    async with bench() as (client, sim, *_):
        edge = await snapshot(client)
        sim.trigger_type = "LOG"
        sim.logic_inputs["D11"] = "LOW"
        sim.logic_when = "LESST"
        sim.lines["D11"].on = True
        sim.lines["D11"].label = "data"
        sim.turn("D8:THRE", "2")
        first = await restored(client, edge)
        second = await restored(client, first["replaced"]["id"])
        for out, side, other in [
            (first, "before", "after"),
            (second, "after", "before"),
        ]:
            fields = {v["setting"]: v[side] for v in out["changed"]}
            edge_side = {v["setting"]: v[other] for v in out["changed"]}
            assert edge_side["trigger.type"] == "edge"
            assert edge_side["trigger.pattern"] == DOESNT_APPLY
            assert fields["trigger.type"] == "pattern"
            assert fields["trigger.pattern"] == "D11=low"
            assert fields["trigger.when"] == "shorter_than 8e-09"
            assert fields["D11.enabled"] is True and fields["D11.label"] == "data"
            assert fields["D11.threshold_v"] == 2
            assert "trigger.clock" not in fields
            assert not any("clock source" in n for n in out["notes"])


@pytest.mark.parametrize("active", [True, False], ids=["active", "inactive"])
async def test_logic_restore_warns_about_a_lost_clock(bench, active):
    async with bench() as (client, sim, tap, *_):
        sim.trigger_type = "LOG" if active else "EDG"
        sim.logic_clock = "D8"
        if active:
            sim.logic_inputs["D11"] = "HIGH"
        saved = await snapshot(client)
        out = await restored(client, saved)
        assert sim.logic_clock == "D8"
        assert not [n for n in out["notes"] if "clock source" in n]

        def lose_clock(wire):
            if wire.startswith("*RST"):
                sim.logic_clock = "NON"

        tap.after = lose_clock
        out = await restored(client, saved)
        assert sim.trigger_type == ("LOG" if active else "EDG")
        [warning] = [n for n in out["notes"] if "clock source" in n]
        assert "D8" in warning and "NONE" in warning
        if active:
            assert {
                "setting": "trigger.clock",
                "before": "D8 rising",
                "after": DOESNT_APPLY,
            } in out["changed"]
        else:
            assert "inactive" in warning and "edge" in warning


async def test_logic_restore_with_unsupported_readback(bench):
    async with bench() as (client, sim, tap, _app, _):
        sim.trigger_type = "LOG"
        sim.logic_inputs["D0"] = "HIGH"
        saved = await snapshot(client)
        sim.trigger_type = "EDG"

        def panel(wire):
            if wire.startswith("*RST"):
                sim.logic_function = "OR"

        tap.after = panel
        out = await restored(client, saved)
        assert {"setting": "trigger.type", "before": "edge", "after": "logic"} in out[
            "changed"
        ]
        assert not any(c["after"] in ("pattern", "state") for c in out["changed"])


@pytest.mark.parametrize("active", [True, False])
async def test_dpo_restores_own_analog_logic_setup(bench, active):
    async with bench(model="DPO2024B") as (client, sim, tap, _app, _):
        sim.trigger_type = "LOG" if active else "EDG"
        # A saved edge setup can include inactive analog logic (Prog 2-289).
        inactive = b";:TRIG:A:LOGI:CLA LOGIC;FUNC AND;:TRIG:A:LOGI:INP:CH1 X"
        if not active:
            # The DPO simulator doesn't model these saved settings. Model
            # their round trip behind the tap, which sees the complete write.
            class AnalogLogicSetup(DeviceTap):
                def handle(self, message):
                    if message.startswith(b"*RST"):
                        assert message.endswith(inactive + b"\n")
                        message = message.removesuffix(inactive + b"\n") + b"\n"
                    super().handle(message)

            tap.device = AnalogLogicSetup(sim)
            tap.rewrite = lambda w: (
                (lambda data: data.rstrip() + inactive + b"\n") if w == SAVE else None
            )
        saved = await snapshot(client)
        tap.rewrite = None
        sim.trigger_type = "EDG" if active else "LOG"
        out = await restored(client, saved)
        assert sim.trigger_type == ("LOG" if active else "EDG")
        assert not any("Undefined header" in note for note in out["notes"]), out[
            "notes"
        ]
        assert {
            "setting": "trigger.type",
            "before": "edge" if active else "logic",
            "after": "logic" if active else "edge",
        } in out["changed"]
        if not active:
            assert any(w.endswith(inactive.decode()) for w in tap.received)
        queries = [w for w in tap.received if w.endswith("?")]
        assert not any(re.search(r"LOGI|DIGital|\bD\d+\b", w) for w in queries)
