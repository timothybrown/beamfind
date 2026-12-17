import hashlib
import json
import os
import threading
import time
from pathlib import Path

import pytest

import beamfind.journal as journal_module
from beamfind.effects import Effect
from beamfind.journal import Journal, JournalError, public_id

INTENT_FIELDS = {
    *("type", "op_id", "wall_time", "session_id", "label", "tool", "unit"),
    "generation",
    *("effect", "route", "grant_id", "channels", "values", "detail"),
}


def record_intent(journal: Journal, **overrides) -> str:
    """Journal an intent with plausible defaults; returns its op ID."""
    op_id = journal.new_op_id()
    args = {
        "session": "tok-a",
        "label": "test session",
        "unit": "supply",
        "generation": 1,
        "effect": Effect.ENERGIZE,
        "route": "prompt",
        "grant_id": None,
        "channels": ["CH1"],
        "values": {"CH1": {"volts": 5.0, "amps": 0.2}},
        "detail": {},
    } | overrides
    journal.intent(op_id, **args)
    return op_id


def lines(path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_public_id_is_a_digest_prefix():
    assert public_id("tok-a") == hashlib.sha256(b"tok-a").hexdigest()[:12]


def test_op_ids_are_time_ordered_and_unique(tmp_path):
    journal = Journal(tmp_path)
    ids = [journal.new_op_id() for _ in range(1000)]
    assert ids == sorted(ids)
    assert len(set(ids)) == len(ids)


def test_intent_without_outcome_is_incomplete(tmp_path):
    journal = Journal(tmp_path)
    first = record_intent(journal)
    second = record_intent(journal)
    journal.outcome(first, "done", {})
    assert [i["op_id"] for i in journal.incomplete()] == [second]


def test_incomplete_is_oldest_first(tmp_path):
    journal = Journal(tmp_path)
    ids = [record_intent(journal) for _ in range(3)]
    assert [i["op_id"] for i in journal.incomplete()] == ids


def test_intent_record_fields(tmp_path):
    journal = Journal(tmp_path)
    before = time.time()
    op_id = record_intent(
        journal,
        session="tok-a",
        label="bench session",
        generation=3,
        route="arming",
        grant_id="g-1",
        channels=["CH1"],
        values={"CH1": {"volts": 5.0, "amps": 0.2}},
        detail={"why": "test"},
        tool="supply_output_on",
    )
    (record,) = lines(tmp_path / "intents.jsonl")
    assert set(record) == INTENT_FIELDS
    assert record["tool"] == "supply_output_on"
    assert record["type"] == "intent"
    assert record["op_id"] == op_id
    assert before <= record["wall_time"] <= time.time()
    assert record["session_id"] == public_id("tok-a")
    assert record["label"] == "bench session"
    assert record["unit"] == "supply"
    assert record["generation"] == 3
    assert record["effect"] == "ENERGIZE"
    assert record["route"] == "arming"
    assert record["grant_id"] == "g-1"
    assert record["channels"] == ["CH1"]
    assert record["values"] == {"CH1": {"volts": 5.0, "amps": 0.2}}
    assert record["detail"] == {"why": "test"}


def test_intent_without_session(tmp_path):
    journal = Journal(tmp_path)
    record_intent(journal, session=None, route="none")
    (record,) = lines(tmp_path / "intents.jsonl")
    assert record["session_id"] is None


def test_outcome_record_fields(tmp_path):
    journal = Journal(tmp_path)
    op_id = record_intent(journal)
    journal.outcome(op_id, "failed", {"why": "master didn't come on"})
    _, record = lines(tmp_path / "intents.jsonl")
    assert record == {
        "type": "outcome",
        "op_id": op_id,
        "wall_time": record["wall_time"],
        "status": "failed",
        "detail": {"why": "master didn't come on"},
    }


def test_operations_merge_outcomes(tmp_path):
    journal = Journal(tmp_path)
    done = record_intent(journal)
    pending = record_intent(journal)
    journal.outcome(done, "done", {"readback": 5.0})
    ops = journal.operations()
    assert [(op["op_id"], op["status"]) for op in ops] == [
        (done, "done"),
        (pending, "pending"),
    ]
    assert ops[0]["outcome_detail"] == {"readback": 5.0}
    assert ops[0]["outcome_wall_time"] >= ops[0]["wall_time"]
    assert ops[1]["outcome_detail"] is None
    assert ops[1]["outcome_wall_time"] is None
    assert ops[0]["values"] == {"CH1": {"volts": 5.0, "amps": 0.2}}


def test_operations_filter_by_unit_and_time(tmp_path):
    journal = Journal(tmp_path)
    record_intent(journal, unit="supply")
    later_supply = record_intent(journal, unit="supply")
    record_intent(journal, unit="afg")
    since = journal.operations()[1]["wall_time"]
    supply_since = journal.operations(unit="supply", since_wall=since)
    assert [op["op_id"] for op in supply_since] == [later_supply]
    assert len(journal.operations(unit="supply")) == 2
    assert len(journal.operations(since_wall=since)) == 2


def lines_at_each_fsync(path, monkeypatch) -> list[int]:
    """Patch os.fsync to note how many whole lines another reader sees in the file."""
    seen = []
    monkeypatch.setattr(
        os, "fsync", lambda fd: seen.append(path.read_bytes().count(b"\n"))
    )
    return seen


def test_intent_is_fsynced(tmp_path, monkeypatch):
    journal = Journal(tmp_path)
    seen = lines_at_each_fsync(tmp_path / "intents.jsonl", monkeypatch)
    for _ in range(3):
        record_intent(journal)
    # Once per intent, each time after its line was written and flushed.
    assert seen == [1, 2, 3]


def test_outcome_is_fsynced(tmp_path, monkeypatch):
    journal = Journal(tmp_path)
    op_id = record_intent(journal)
    seen = lines_at_each_fsync(tmp_path / "intents.jsonl", monkeypatch)
    journal.outcome(op_id, "done", {})
    assert seen == [2]


def failing_fsync(fd):
    raise OSError(5, "Input/output error")


def test_fsync_failure_raises(tmp_path, monkeypatch):
    journal = Journal(tmp_path)
    monkeypatch.setattr(os, "fsync", failing_fsync)
    with pytest.raises(JournalError, match="Input/output error"):
        record_intent(journal)


def test_outcome_fsync_failure_raises(tmp_path, monkeypatch):
    journal = Journal(tmp_path)
    op_id = record_intent(journal)
    monkeypatch.setattr(os, "fsync", failing_fsync)
    with pytest.raises(JournalError):
        journal.outcome(op_id, "done", {})


def test_unwritable_journal_raises(tmp_path):
    journal = Journal(tmp_path / "missing")
    with pytest.raises(JournalError):
        record_intent(journal)


@pytest.mark.parametrize(
    "change",
    [{"effect": 2}, {"session": b"tok-a"}],
    ids=["effect-int", "session-bytes"],
)
def test_wrong_typed_intent_argument_raises(tmp_path, change):
    with pytest.raises(JournalError):
        record_intent(Journal(tmp_path), **change)
    assert not (tmp_path / "intents.jsonl").exists()


@pytest.mark.parametrize(
    "write, field",
    [
        (lambda j: record_intent(j, label=None), "label"),
        (lambda j: record_intent(j, generation=True), "generation"),
        (lambda j: record_intent(j, generation=1.0), "generation"),
        (lambda j: record_intent(j, unit=None), "unit"),
        (lambda j: record_intent(j, detail=None), "detail"),
        (lambda j: j.outcome("op-1", None, {}), "status"),
        (lambda j: j.audit(None, None, "*IDN?", None, []), "unit"),
        (lambda j: j.audit(None, "supply", "*IDN?", None, None), "errors"),
        (lambda j: j.event("mystery", "supply", {}), "type"),
        (lambda j: j.event("notice", "supply", None), "detail"),
        (lambda j: j.busy(None, 1.0, "a transfer"), "unit"),
        (lambda j: j.busy("scope", True, "a transfer"), "until_wall"),
        (lambda j: j.busy("scope", "soon", "a transfer"), "until_wall"),
        (lambda j: j.busy("scope", 1.0, None), "reason"),
        (lambda j: j.busy_cleared(None), "unit"),
    ],
    ids=[
        *("intent-label-None", "intent-generation-True", "intent-generation-float"),
        *("intent-unit-None", "intent-detail-None", "outcome-status-None"),
        *("audit-unit-None", "audit-errors-None", "event-unknown-kind"),
        *("event-detail-None", "busy-unit-None", "busy-until-True"),
        *("busy-until-text", "busy-reason-None", "busy-cleared-unit-None"),
    ],
)
def test_record_the_readers_would_skip_is_not_written(tmp_path, write, field):
    """A writer refuses what a reader would skip, so a record can't vanish."""
    with pytest.raises(JournalError, match=field):
        write(Journal(tmp_path))
    assert not (tmp_path / "intents.jsonl").exists()
    assert not (tmp_path / "audit.jsonl").exists()


def test_every_record_written_is_read_back(tmp_path):
    """Each kind of record each writer produces passes the readers' check."""
    journal = Journal(tmp_path)
    routes = ("prompt", "arming", "safe", "none")
    sessions = ("tok-a", None)
    ops = []
    for route in routes:
        for session in sessions:
            grant = "g-1" if route == "arming" else None
            ops.append(
                record_intent(journal, route=route, session=session, grant_id=grant)
            )
    for op_id, status in zip(ops, ("done", "failed", "unknown")):
        journal.outcome(op_id, status, {"note": status})
    for session in sessions:
        for reply in (None, b"5.0\n", b"x" * 600):
            journal.audit(
                session, "supply", "MEAS:VOLT?", reply, ["-113"], op_id=ops[0]
            )
        for kind in (
            "cancelled",
            "refused",
            "safe",
            "notice",
            "taken_back",
            "reclaimed",
        ):
            journal.event(kind, "supply", {"why": kind}, ops[0], session=session)
            journal.event(kind, None, {}, session=session)
    journal.busy("scope", 1_800_000_042.5, "the transfer of CH1")
    journal.busy("scope", 1_800_000_043, "a whole number of seconds")
    journal.busy_cleared("scope")

    assert len(journal.operations()) == len(ops) == 8
    assert len(journal.incomplete()) == 5
    audit_lines = (tmp_path / "audit.jsonl").read_bytes().count(b"\n")
    assert audit_lines == 2 * (3 + 6 * 2) + 3
    assert len(journal.recent_audit(100)) == audit_lines
    assert journal.diagnostics == []


def test_unserialisable_values_raise(tmp_path):
    journal = Journal(tmp_path)
    with pytest.raises(JournalError):
        record_intent(journal, values={"CH1": {"volts": float("nan"), "amps": 0.1}})
    with pytest.raises(JournalError):
        record_intent(journal, detail={"what": object()})
    for until in (float("nan"), float("inf")):
        with pytest.raises(JournalError):
            journal.busy("scope", until, "a transfer")
    assert not (tmp_path / "audit.jsonl").exists()


DEEP = b"[" * 200_000 + b"]" * 200_000  # only a corrupted or hand-edited file


@pytest.mark.parametrize("name", ["intents.jsonl", "audit.jsonl"])
def test_a_line_nested_too_deeply_is_a_journal_error(tmp_path, name):
    """Final review F19 (ledger L84): a line nested deeper than the parser's
    recursion limit raised RecursionError, which start-up doesn't catch. It is a
    JournalError now: an intent that can't be read isn't skipped (that would fail
    open), so start-up reports it and the workers wait, as for any unreadable
    journal."""
    journal = Journal(tmp_path)
    record_intent(journal)
    journal.event("notice", "supply", {"notice": "a notice"})
    with (tmp_path / name).open("ab") as f:
        f.write(DEEP + b"\n")
    reopened = Journal(tmp_path)
    with pytest.raises(JournalError, match="nests too deeply"):
        if name == "intents.jsonl":
            reopened.incomplete()
        else:
            reopened.recent_audit(10)


def test_torn_last_line_is_skipped_and_reported(tmp_path):
    journal = Journal(tmp_path)
    first = record_intent(journal)
    second = record_intent(journal)
    path = tmp_path / "intents.jsonl"
    torn = b'{"type": "intent", "op_id": "torn", "wall_ti'
    with path.open("ab") as f:
        f.write(torn)

    reopened = Journal(tmp_path)
    assert [i["op_id"] for i in reopened.incomplete()] == [first, second]
    (diagnostic,) = reopened.diagnostics
    assert "intents.jsonl" in diagnostic
    assert "line 3" in diagnostic
    assert f"{len(torn)} bytes" in diagnostic

    third = record_intent(reopened)
    raw = path.read_bytes().splitlines()
    assert raw[2] == torn
    assert json.loads(raw[3])["op_id"] == third
    assert [i["op_id"] for i in reopened.incomplete()] == [first, second, third]
    # Reading again doesn't report the same line twice.
    assert len(reopened.diagnostics) == 1


class Missing:
    def __repr__(self):
        return "MISSING"


MISSING = Missing()


@pytest.mark.parametrize(
    "kind, change",
    [
        ("intent", {"op_id": MISSING}),
        ("intent", {"route": MISSING}),
        ("intent", {"op_id": 5}),
        ("intent", {"wall_time": "yesterday"}),
        ("intent", {"generation": True}),
        ("intent", {"route": ["prompt"]}),
        ("intent", {"unit": None}),
        ("intent", {"values": []}),
        ("intent", {"type": ["intent"]}),
        ("intent", {"type": "mystery"}),
        ("outcome", {"op_id": ["x"]}),
        ("outcome", {"status": MISSING}),
    ],
    ids=lambda v: v if isinstance(v, str) else repr(v).replace(" ", ""),
)
def test_bad_record_is_skipped_by_every_reader(tmp_path, kind, change):
    """A line that parses, but not as a record this journal writes, is a bad line."""
    journal = Journal(tmp_path)
    first = record_intent(journal, route="prompt", detail={"note": "do-not-echo"})
    path = tmp_path / "intents.jsonl"
    if kind == "intent":
        record = lines(path)[0]
    else:
        record = {
            "type": "outcome",
            "op_id": first,
            "wall_time": time.time(),
            "status": "done",
            "detail": {"note": "do-not-echo"},
        }
    for key, value in change.items():
        if value is MISSING:
            del record[key]
        else:
            record[key] = value
    bad = json.dumps(record).encode()
    with path.open("ab") as f:
        f.write(bad + b"\n")
    second = record_intent(journal, route="arming")

    assert [i["op_id"] for i in journal.incomplete()] == [first, second]
    for ops in (
        journal.operations(),
        journal.operations(unit="supply"),
        journal.operations(since_wall=0.0),
    ):
        assert [(op["op_id"], op["status"]) for op in ops] == [
            (first, "pending"),
            (second, "pending"),
        ]
    approvals = journal.last_approvals()
    assert {route: i["op_id"] for route, i in approvals.items()} == {
        "prompt": first,
        "arming": second,
    }
    (diagnostic,) = journal.diagnostics
    assert "intents.jsonl" in diagnostic
    assert "line 2" in diagnostic
    assert f"{len(bad)} bytes" in diagnostic
    assert "do-not-echo" not in diagnostic


def test_bad_audit_line_is_skipped_and_reported(tmp_path):
    journal = Journal(tmp_path)
    journal.audit(None, "supply", "*IDN?", b"KEITHLEY", [])
    with (tmp_path / "audit.jsonl").open("ab") as f:
        f.write(b"[1, 2]\n")
    journal.audit(None, "supply", "SYST:ERR?", b"0", [])
    assert [r["command"] for r in journal.recent_audit(10)] == ["*IDN?", "SYST:ERR?"]
    (diagnostic,) = journal.diagnostics
    assert "audit.jsonl" in diagnostic and "line 2" in diagnostic


def test_missing_files_read_as_empty(tmp_path):
    journal = Journal(tmp_path)
    assert journal.incomplete() == []
    assert journal.operations() == []
    assert journal.last_approvals() == {}
    assert journal.recent_audit(5) == []
    assert journal.diagnostics == []


def test_audit_record_fields(tmp_path):
    journal = Journal(tmp_path)
    journal.audit("tok-a", "supply", "MEAS:VOLT?", b"5.0001\n", ["-113"], op_id="op-1")
    (record,) = lines(tmp_path / "audit.jsonl")
    assert record == {
        "type": "command",
        "wall_time": record["wall_time"],
        "session_id": public_id("tok-a"),
        "unit": "supply",
        "op_id": "op-1",
        "command": "MEAS:VOLT?",
        "reply": "5.0001\n",
        "errors": ["-113"],
    }


def test_audit_without_reply(tmp_path):
    journal = Journal(tmp_path)
    journal.audit(None, "supply", "OUTP OFF", None, [])
    (record,) = lines(tmp_path / "audit.jsonl")
    assert record["reply"] is None
    assert record["session_id"] is None
    assert record["op_id"] is None


def test_large_reply_stored_as_digest(tmp_path):
    journal = Journal(tmp_path)
    reply = bytes(range(256)) * 2 + b"x" * 88
    assert len(reply) == 600
    journal.audit("tok-a", "scope", "CURV?", reply, [])
    (record,) = lines(tmp_path / "audit.jsonl")
    assert record["reply_len"] == 600
    assert "reply" not in record
    assert len(record["reply_sha256"]) == 64
    assert record["reply_sha256"] == hashlib.sha256(reply).hexdigest()


def test_reply_of_512_bytes_stored_inline(tmp_path):
    journal = Journal(tmp_path)
    journal.audit(None, "scope", "CURV?", b"a" * 512, [])
    journal.audit(None, "scope", "CURV?", b"a" * 513, [])
    inline, digest = lines(tmp_path / "audit.jsonl")
    assert inline["reply"] == "a" * 512
    assert digest["reply_len"] == 513


def test_binary_reply_is_recoverable(tmp_path):
    journal = Journal(tmp_path)
    reply = bytes(range(256))
    journal.audit(None, "scope", "HARDCOPY START", reply, [])
    (record,) = lines(tmp_path / "audit.jsonl")
    assert record["reply"].encode("latin-1") == reply


def test_last_approvals_by_route(tmp_path):
    journal = Journal(tmp_path)
    record_intent(journal, route="prompt", detail={"n": 1})
    armed = record_intent(journal, route="arming", grant_id="g-1")
    newest_prompt = record_intent(journal, route="prompt", detail={"n": 2})
    record_intent(journal, route="safe")
    record_intent(journal, route="none")
    approvals = journal.last_approvals()
    assert set(approvals) == {"prompt", "arming"}
    assert approvals["prompt"]["op_id"] == newest_prompt
    assert approvals["arming"]["op_id"] == armed
    assert approvals["arming"]["grant_id"] == "g-1"


def test_no_token_in_files(tmp_path):
    journal = Journal(tmp_path)
    op_id = record_intent(journal, session="tok-secret")
    journal.outcome(op_id, "done", {})
    journal.audit("tok-secret", "supply", "OUTP ON", None, [], op_id=op_id)
    journal.event("refused", "supply", {"why": "lease held"}, session="tok-secret")
    journal.event("cancelled", "supply", {}, op_id, session="tok-secret")
    for name in ("intents.jsonl", "audit.jsonl"):
        assert "tok-secret" not in (tmp_path / name).read_text()
    events = [r for r in lines(tmp_path / "audit.jsonl") if r["type"] != "command"]
    assert [e["session_id"] for e in events] == [public_id("tok-secret")] * 2


def test_event_record_fields(tmp_path):
    journal = Journal(tmp_path)
    journal.event("safe", None, {"units": ["supply"]})
    (record,) = lines(tmp_path / "audit.jsonl")
    assert record == {
        "type": "safe",
        "wall_time": record["wall_time"],
        "session_id": None,
        "unit": None,
        "op_id": None,
        "detail": {"units": ["supply"]},
    }


def test_appends_from_threads(tmp_path):
    journal = Journal(tmp_path)

    def worker(n):
        for _ in range(50):
            record_intent(journal, unit=f"u{n}")

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    records = lines(tmp_path / "intents.jsonl")
    assert len(records) == 400
    assert len({r["op_id"] for r in records}) == 400
    assert len(journal.incomplete()) == 400
    assert journal.diagnostics == []


def test_cancelled_event_is_not_an_intent(tmp_path):
    journal = Journal(tmp_path)
    journal.event("cancelled", "supply", {"tool": "supply_output_on"}, session="tok-a")
    assert journal.incomplete() == []
    assert journal.operations() == []
    (record,) = journal.recent_audit(10)
    assert record["type"] == "cancelled"
    assert record["detail"] == {"tool": "supply_output_on"}


def test_recent_audit_is_newest_last(tmp_path):
    journal = Journal(tmp_path)
    for n in range(5):
        journal.audit(None, "supply", f"CMD{n}", None, [])
    assert [r["command"] for r in journal.recent_audit(3)] == ["CMD2", "CMD3", "CMD4"]


class ReadCounter:
    def __init__(self, monkeypatch):
        """Count the bytes read through every file Path.open returns from now on."""
        self.bytes = 0
        real_open = Path.open
        counter = self

        class CountingFile:
            def __init__(self, f):
                self._f = f

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self._f.close()

            def read(self, size=-1):
                data = self._f.read(size)
                counter.bytes += len(data)
                return data

            def __getattr__(self, name):
                return getattr(self._f, name)

        monkeypatch.setattr(
            Path, "open", lambda path, *a, **k: CountingFile(real_open(path, *a, **k))
        )


def test_recent_audit_reads_only_the_tail_of_a_large_file(tmp_path, monkeypatch):
    journal = Journal(tmp_path)
    journal.audit(None, "supply", "CMD0", None, [])
    path = tmp_path / "audit.jsonl"
    template = lines(path)[0]
    with path.open("ab") as f:
        for n in range(1, 20000):
            f.write(json.dumps(template | {"command": f"CMD{n}"}).encode() + b"\n")
    size = path.stat().st_size

    reads = ReadCounter(monkeypatch)
    records = journal.recent_audit(500)
    assert [r["command"] for r in records] == [f"CMD{n}" for n in range(19500, 20000)]
    assert reads.bytes < size / 10


def test_recent_audit_skips_bad_tail_lines(tmp_path):
    journal = Journal(tmp_path)
    for n in range(5):
        journal.audit(None, "supply", f"CMD{n}", None, [])
    path = tmp_path / "audit.jsonl"
    missing_fields = b'{"type": "command", "command": "do-not-echo"}'
    torn = b'{"type": "command", "wall'
    with path.open("ab") as f:
        f.write(missing_fields + b"\n")  # line 6
    journal.audit(None, "supply", "CMD5", None, [])  # line 7
    with path.open("ab") as f:
        f.write(torn)  # line 8

    records = journal.recent_audit(3)
    assert [r["command"] for r in records] == ["CMD3", "CMD4", "CMD5"]
    diagnostics = journal.diagnostics
    assert len(diagnostics) == 2
    assert any(f"line 6: skipped {len(missing_fields)} bytes" in d for d in diagnostics)
    assert any(f"line 8: skipped {len(torn)} bytes" in d for d in diagnostics)
    assert all("audit.jsonl" in d and "do-not-echo" not in d for d in diagnostics)


def test_recent_audit_with_a_line_longer_than_a_block(tmp_path):
    journal = Journal(tmp_path)
    journal.audit(None, "supply", "CMD0", None, [])
    journal.event("notice", "supply", {"blob": "x" * 200_000})
    journal.audit(None, "supply", "CMD1", None, [])
    records = journal.recent_audit(3)
    assert [r["type"] for r in records] == ["command", "notice", "command"]
    assert records[1]["detail"] == {"blob": "x" * 200_000}


def test_recent_audit_of_an_empty_file(tmp_path):
    (tmp_path / "audit.jsonl").write_bytes(b"")
    journal = Journal(tmp_path)
    assert journal.recent_audit(5) == []
    assert journal.diagnostics == []


@pytest.mark.parametrize("limit", [0, -1])
def test_recent_audit_limit_must_be_positive(tmp_path, limit):
    with pytest.raises(ValueError, match="limit"):
        Journal(tmp_path).recent_audit(limit)


@pytest.mark.parametrize("block", [1, 3, 7, 64])
def test_recent_audit_at_any_block_size(tmp_path, monkeypatch, block):
    monkeypatch.setattr(journal_module, "TAIL_BLOCK", block)
    journal = Journal(tmp_path)
    path = tmp_path / "audit.jsonl"
    journal.audit(None, "supply", "CMD0", None, [])  # line 1
    with path.open("ab") as f:
        f.write(b"\n")  # line 2: blank
    journal.audit(None, "supply", "CMD1", None, [])  # line 3
    with path.open("ab") as f:
        f.write(b"[1]\n")  # line 4
    journal.audit(None, "supply", "CMD2", None, [])  # line 5
    with path.open("ab") as f:
        f.write(b'{"ty')  # line 6: torn

    for limit in range(1, 5):
        expected = ["CMD0", "CMD1", "CMD2"][-limit:]
        assert [r["command"] for r in journal.recent_audit(limit)] == expected
    assert sorted(journal.diagnostics) == [
        f"{path}, line 2: skipped 0 bytes that aren't a record",
        f"{path}, line 4: skipped 3 bytes that aren't a record",
        f"{path}, line 6: skipped 4 bytes that aren't a record",
    ]


# Busy markers (around a long operation a query mustn't interrupt)

UNTIL = 1_800_000_042.5  # a wall time


def test_busy_marker_round_trip(tmp_path):
    journal = Journal(tmp_path)
    assert journal.busy_until("scope") is None
    journal.busy("scope", UNTIL, "the transfer of CH1")
    assert journal.busy_until("scope") == UNTIL
    assert journal.busy_until("supply") is None  # another unit's marker
    # Commands and events after it, even ones that mention "busy", don't end it.
    journal.audit(None, "scope", "BUSY?", b"busy_cleared\n", [])
    journal.event("notice", "scope", {"notice": '"type":"busy_cleared"'})
    assert journal.busy_until("scope") == UNTIL
    # The newest marker for the unit stands; another unit's doesn't change it.
    journal.busy("scope", UNTIL + 60, "the restore")
    journal.busy("supply", UNTIL + 7, "another unit's")
    assert journal.busy_until("scope") == UNTIL + 60
    journal.busy_cleared("scope")
    assert journal.busy_until("scope") is None
    assert journal.busy_until("supply") == UNTIL + 7
    # A marker after a clearing stands again.
    journal.busy("scope", UNTIL + 120, "the transfer of CH2")
    assert journal.busy_until("scope") == UNTIL + 120
    # It's read from the file, so a new Journal (the next start-up) sees it.
    reopened = Journal(tmp_path)
    assert reopened.busy_until("scope") == UNTIL + 120
    assert reopened.busy_until("supply") == UNTIL + 7
    assert reopened.diagnostics == []


def test_busy_marker_record_fields(tmp_path):
    journal = Journal(tmp_path)
    journal.busy("scope", UNTIL, "the transfer of CH1")
    journal.busy_cleared("scope")
    busy, cleared = lines(tmp_path / "audit.jsonl")
    assert busy == {
        "type": "busy",
        "wall_time": busy["wall_time"],
        "unit": "scope",
        "until_wall": UNTIL,
        "reason": "the transfer of CH1",
    }
    assert cleared == {
        "type": "busy_cleared",
        "wall_time": cleared["wall_time"],
        "unit": "scope",
    }
    assert [r["type"] for r in journal.recent_audit(5)] == ["busy", "busy_cleared"]


def test_busy_marker_is_synced(tmp_path, monkeypatch):
    """The marker is on disk before busy returns, so a crash during the operation
    it marks still leaves it; its clearing is synced too, so a crash after the
    operation doesn't leave a marker the next start-up would wait out."""
    journal = Journal(tmp_path)
    seen = lines_at_each_fsync(tmp_path / "audit.jsonl", monkeypatch)
    journal.audit(None, "scope", "DATA:SOURCE?", b"CH1\n", [])
    assert seen == []  # a command's record isn't synced
    journal.busy("scope", UNTIL, "the transfer of CH1")
    assert seen == [2]  # once, after its line was written and flushed
    journal.busy_cleared("scope")
    assert seen == [2, 3]


def test_busy_marker_fsync_failure_raises(tmp_path, monkeypatch):
    journal = Journal(tmp_path)
    monkeypatch.setattr(os, "fsync", failing_fsync)
    with pytest.raises(JournalError, match="Input/output error"):
        journal.busy("scope", UNTIL, "the transfer of CH1")
    with pytest.raises(JournalError, match="Input/output error"):
        journal.busy_cleared("scope")


def test_a_torn_busy_marker_is_no_marker(tmp_path):
    """A marker torn by a crash was never synced, and nothing is sent under a marker
    before it is, so it is skipped (and reported) like any bad line."""
    journal = Journal(tmp_path)
    journal.busy("scope", UNTIL, "the transfer of CH1")
    journal.busy_cleared("scope")
    torn = b'{"type":"busy","wall_time":1800000000.0,"unit":"scope","until_wa'
    with (tmp_path / "audit.jsonl").open("ab") as f:
        f.write(torn)
    reopened = Journal(tmp_path)
    assert reopened.busy_until("scope") is None
    (diagnostic,) = reopened.diagnostics
    assert f"line 3: skipped {len(torn)} bytes" in diagnostic
    # A bad line doesn't hide an older marker that stands.
    reopened.busy("supply", UNTIL, "a transfer")
    with (tmp_path / "audit.jsonl").open("ab") as f:
        f.write(b'{"type":"busy_cleared","unit":"supply"}\n')  # no wall_time
    assert reopened.busy_until("supply") == UNTIL


def test_busy_until_reads_back_only_to_the_newest_marker(tmp_path, monkeypatch):
    journal = Journal(tmp_path)
    journal.audit(None, "scope", "CMD0", None, [])
    path = tmp_path / "audit.jsonl"
    template = lines(path)[0]
    with path.open("ab") as f:
        for n in range(1, 20000):
            f.write(json.dumps(template | {"command": f"CMD{n}"}).encode() + b"\n")
    journal.busy("scope", UNTIL, "the transfer of CH1")
    for n in range(100):
        journal.audit(None, "scope", f"LATER{n}", None, [])
    size = path.stat().st_size

    reads = ReadCounter(monkeypatch)
    assert journal.busy_until("scope") == UNTIL
    assert reads.bytes < size / 10


def test_busy_until_of_a_missing_or_unreadable_log(tmp_path):
    assert Journal(tmp_path).busy_until("scope") is None
    (tmp_path / "audit.jsonl").mkdir()  # can't be read as a file
    with pytest.raises(JournalError, match="can't read it"):
        Journal(tmp_path).busy_until("scope")


# Re-authorizations (a scope's recovery after a hang): its start and its end, both
# synced, so a start-up after a crash between the two can finish it.

STARTED = {
    "usb_path": "3-2.1",
    "vid": "0699",
    "pid": "03a4",
    "serial": "C000000",
    "devnum": 7,
}


def test_reauthorization_round_trip(tmp_path):
    journal = Journal(tmp_path)
    assert journal.reauthorize_pending("scope") is None
    journal.reauthorize_started("scope", **STARTED)
    pending = journal.reauthorize_pending("scope")
    assert pending == {
        "type": "reauthorize_started",
        "wall_time": pending["wall_time"],
        "unit": "scope",
        **STARTED,
    }
    assert journal.reauthorize_pending("supply") is None  # another unit's
    # Commands and events after it, even ones that name it, don't end it.
    journal.audit(None, "scope", "*IDN?", b"reauthorize_finished\n", [])
    journal.event("notice", "scope", {"notice": '"type":"reauthorize_finished"'})
    journal.busy_cleared("scope")
    assert journal.reauthorize_pending("scope") == pending
    journal.reauthorize_started("supply", **STARTED | {"usb_path": "3-2.2"})
    journal.reauthorize_finished("scope", "authorized again")
    assert journal.reauthorize_pending("scope") is None
    assert journal.reauthorize_pending("supply")["usb_path"] == "3-2.2"
    finished = journal.recent_audit(1)[0]
    assert finished == {
        "type": "reauthorize_finished",
        "wall_time": finished["wall_time"],
        "unit": "scope",
        "result": "authorized again",
    }
    # Read from the file, so the next start-up sees what stands.
    reopened = Journal(tmp_path)
    assert reopened.reauthorize_pending("scope") is None
    assert reopened.reauthorize_pending("supply")["usb_path"] == "3-2.2"
    assert reopened.diagnostics == []


def test_reauthorization_records_are_synced(tmp_path, monkeypatch):
    journal = Journal(tmp_path)
    seen = lines_at_each_fsync(tmp_path / "audit.jsonl", monkeypatch)
    journal.reauthorize_started("scope", **STARTED)
    journal.reauthorize_finished("scope", "authorized again")
    assert seen == [1, 2]


@pytest.mark.parametrize(
    "write, field",
    [
        (lambda j: j.reauthorize_started(None, **STARTED), "unit"),
        (
            lambda j: j.reauthorize_started("scope", **STARTED | {"devnum": "7"}),
            "devnum",
        ),
        (
            lambda j: j.reauthorize_started("scope", **STARTED | {"devnum": True}),
            "devnum",
        ),
        (
            lambda j: j.reauthorize_started("scope", **STARTED | {"serial": None}),
            "serial",
        ),
        (lambda j: j.reauthorize_finished("scope", None), "result"),
    ],
)
def test_a_reauthorization_record_the_readers_would_skip_is_not_written(
    tmp_path, write, field
):
    with pytest.raises(JournalError, match=field):
        write(Journal(tmp_path))
    assert not (tmp_path / "audit.jsonl").exists()


def test_reauthorize_pending_of_a_missing_or_unreadable_log(tmp_path):
    assert Journal(tmp_path).reauthorize_pending("scope") is None
    (tmp_path / "audit.jsonl").mkdir()
    with pytest.raises(JournalError, match="can't read it"):
        Journal(tmp_path).reauthorize_pending("scope")
