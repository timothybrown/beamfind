"""The intent journal and the audit log (Design 5.2, 9.4).

Two append-only JSON Lines files in the state directory:

- ``intents.jsonl``: an intent, written and synced before every energizing or
  destructive write, and that operation's outcome afterwards.
- ``audit.jsonl``: every command sent to an instrument, and events such as a call
  cancelled or refused before its point of no return.

Session tokens are never written: records carry ``public_id(token)`` instead.
"""

import hashlib
import json
import os
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import BinaryIO, Literal

from beamfind.effects import Effect

INTENTS = "intents.jsonl"
AUDIT = "audit.jsonl"
# A longer reply is recorded by its length and SHA-256, not its bytes.
REPLY_INLINE_MAX = 512
# The routes whose intents record an approval given by the user.
APPROVAL_ROUTES = ("prompt", "arming")
# recent_audit reads the audit log backwards in blocks of this size.
TAIL_BLOCK = 64 * 1024

# The fields each type of record must have, and the JSON types each may take. A line
# that parses but lacks one is a bad line, like a torn one, so readers can trust them.
_NUMBER = (int, float)
_TEXT = (str,)
_OPTIONAL_TEXT = (str, type(None))
_EVENT_FIELDS = {
    "wall_time": _NUMBER,
    "session_id": _OPTIONAL_TEXT,
    "unit": _OPTIONAL_TEXT,
    "op_id": _OPTIONAL_TEXT,
    "detail": (dict,),
}
_INTENT_RECORDS = {
    "intent": {
        "op_id": _TEXT,
        "wall_time": _NUMBER,
        "session_id": _OPTIONAL_TEXT,
        "label": _TEXT,
        "unit": _TEXT,
        "generation": (int,),
        "effect": _TEXT,
        "route": _TEXT,
        "grant_id": _OPTIONAL_TEXT,
        "channels": (list,),
        "values": (dict,),
        "detail": (dict,),
    },
    "outcome": {
        "op_id": _TEXT,
        "wall_time": _NUMBER,
        "status": _TEXT,
        "detail": (dict,),
    },
}
_AUDIT_RECORDS = {
    "command": {
        "wall_time": _NUMBER,
        "session_id": _OPTIONAL_TEXT,
        "unit": _TEXT,
        "op_id": _OPTIONAL_TEXT,
        "command": _TEXT,
        "errors": (list,),
    },
    **dict.fromkeys(
        ("cancelled", "refused", "safe", "notice", "taken_back", "reclaimed", "limits"),
        _EVENT_FIELDS,
    ),
}


def public_id(token: str) -> str:
    """The ID that stands for a session token wherever a token mustn't appear."""
    return hashlib.sha256(token.encode()).hexdigest()[:12]


def _session_id(session: str | None) -> str | None:
    return None if session is None else public_id(session)


type _Kinds = dict[str, dict[str, tuple[type, ...]]]


def _problem(record: object, kinds: _Kinds) -> str | None:
    """Why a parsed line isn't one of ``kinds``, or None if it is one."""
    if not isinstance(record, dict):
        return "it isn't a JSON object"
    kind = record.get("type")
    if not isinstance(kind, str) or kind not in kinds:
        return "its type isn't one this file holds"
    for name, types in kinds[kind].items():
        if name not in record:
            return f"{name} is missing"
        # type(), not isinstance(): JSON true mustn't pass for an integer.
        if type(record[name]) not in types:
            return f"{name} has the wrong type"
    return None


def _record(line: str | bytes, kinds: _Kinds) -> dict | None:
    """The record a line holds, or None if it isn't one of ``kinds``.

    A line nested past the parser's recursion limit (only a corrupted or hand-edited
    file has one) is a JournalError, not a line to skip: skipping an intent would
    fail open, and RecursionError would stop start-up (final review F19)."""
    try:
        record = json.loads(line)
    except ValueError:  # includes UnicodeDecodeError
        return None
    except RecursionError as e:
        raise JournalError(
            f"a line of {len(line)} bytes nests too deeply to parse"
        ) from e
    return record if _problem(record, kinds) is None else None


def _lines_from_end(f: BinaryIO) -> Iterator[tuple[int, bytes]]:
    """Each line of the file as (its offset, its bytes without the newline), last first.

    Reads backwards in blocks, so the caller can stop without reading the rest.
    """
    end = f.seek(0, os.SEEK_END)
    if end == 0:
        return
    f.seek(end - 1)
    if f.read(1) == b"\n":
        end -= 1  # the last line's newline; no line follows it
    pos, carry = end, b""  # carry: the start of a line that began in an earlier block
    while pos > 0:
        start = max(0, pos - TAIL_BLOCK)
        f.seek(start)
        block = f.read(pos - start) + carry
        pos = start
        first, *rest = block.split(b"\n")
        line_end = start + len(block)
        for line in reversed(rest):
            line_end -= len(line)
            yield line_end, line
            line_end -= 1
        carry = first
    yield 0, carry


class JournalError(Exception):
    """A record couldn't be written or read. After a failed intent, write nothing."""


class Journal:
    """The journal and audit log in ``dir``. One lock covers every append and read."""

    def __init__(self, dir: Path):
        self._intents = dir / INTENTS
        self._audit = dir / AUDIT
        self._kinds = {self._intents: _INTENT_RECORDS, self._audit: _AUDIT_RECORDS}
        self._lock = threading.Lock()
        self._diagnostics: list[str] = []
        # The line number at each offset of a bad audit line found reading backwards.
        # The file only grows, so a number found once stays right.
        self._audit_line_numbers: dict[int, int] = {}

    @property
    def diagnostics(self) -> list[str]:
        """Problems found while reading, each reported once."""
        with self._lock:
            return list(self._diagnostics)

    def new_op_id(self) -> str:
        """A UUIDv7: unique, and its text sorts in the order the IDs were made."""
        # uuid7's monotonic counter is module state with no lock of its own.
        with self._lock:
            return str(uuid.uuid7())

    def intent(
        self,
        op_id: str,
        *,
        session: str | None,
        label: str,
        unit: str,
        generation: int,
        effect: Effect,
        route: Literal["prompt", "arming", "safe", "none"],
        grant_id: str | None,
        channels: list[str],
        values: dict[str, dict[str, float]],
        detail: dict,
        tool: str | None = None,
    ) -> None:
        """Record, durably, what's about to be done; any failure raises JournalError.
        ``tool`` is the tool that asked, for bench_status's last approval of each."""

        def record() -> dict:
            return {
                "type": "intent",
                "op_id": op_id,
                "wall_time": time.time(),
                "session_id": _session_id(session),
                "label": label,
                "tool": tool,
                "unit": unit,
                "generation": generation,
                "effect": effect.name,
                "route": route,
                "grant_id": grant_id,
                "channels": channels,
                "values": values,
                "detail": detail,
            }

        with self._lock:
            self._append(self._intents, "intent", record, sync=True)

    def outcome(
        self,
        op_id: str,
        status: Literal["done", "failed", "unknown"],
        detail: dict,
    ) -> None:
        """Record, durably, how an intended operation ended."""

        def record() -> dict:
            return {
                "type": "outcome",
                "op_id": op_id,
                "wall_time": time.time(),
                "status": status,
                "detail": detail,
            }

        with self._lock:
            self._append(self._intents, "outcome", record, sync=True)

    def incomplete(self) -> list[dict]:
        """Intents with no outcome, oldest first."""
        with self._lock:
            intents, outcomes = self._read_intents()
        return [i for i in intents if i["op_id"] not in outcomes]

    def operations(
        self, *, unit: str | None = None, since_wall: float | None = None
    ) -> list[dict]:
        """Each intent merged with its outcome, oldest first.

        An operation is its intent's fields, without ``type``, plus ``status``,
        ``outcome_wall_time`` and ``outcome_detail``. The status is "pending" until
        the outcome is written.
        """
        with self._lock:
            intents, outcomes = self._read_intents()
        ops = []
        for intent in intents:
            if unit is not None and intent["unit"] != unit:
                continue
            if since_wall is not None and intent["wall_time"] < since_wall:
                continue
            op = {k: v for k, v in intent.items() if k != "type"}
            outcome = outcomes.get(intent["op_id"])
            op["status"] = outcome["status"] if outcome else "pending"
            op["outcome_wall_time"] = outcome["wall_time"] if outcome else None
            op["outcome_detail"] = outcome["detail"] if outcome else None
            ops.append(op)
        return ops

    def last_approvals(self) -> dict[str, dict]:
        """The newest intent for each approval route that has one."""
        with self._lock:
            intents, _ = self._read_intents()
        return {i["route"]: i for i in intents if i["route"] in APPROVAL_ROUTES}

    def audit(
        self,
        session: str | None,
        unit: str,
        command: str,
        reply: bytes | None,
        errors: list[str],
        op_id: str | None = None,
    ) -> None:
        """Record a command sent to an instrument, with its reply and error state."""

        def record() -> dict:
            fields = {
                "type": "command",
                "wall_time": time.time(),
                "session_id": _session_id(session),
                "unit": unit,
                "op_id": op_id,
                "command": command,
            }
            if reply is not None and len(reply) > REPLY_INLINE_MAX:
                fields["reply_len"] = len(reply)
                fields["reply_sha256"] = hashlib.sha256(reply).hexdigest()
            else:
                # Latin-1 maps each byte to one character, so it can be reversed.
                fields["reply"] = None if reply is None else reply.decode("latin-1")
            fields["errors"] = errors
            return fields

        with self._lock:
            self._append(self._audit, "command", record, sync=False)

    def event(
        self,
        kind: Literal[
            "cancelled",
            "refused",
            "safe",
            "notice",
            "taken_back",
            "reclaimed",
            "limits",
        ],
        unit: str | None,
        detail: dict,
        op_id: str | None = None,
        *,
        session: str | None = None,
    ) -> None:
        """Record something that isn't a command in the audit log."""

        def record() -> dict:
            return {
                "type": kind,
                "wall_time": time.time(),
                "session_id": _session_id(session),
                "unit": unit,
                "op_id": op_id,
                "detail": detail,
            }

        with self._lock:
            self._append(self._audit, kind, record, sync=False)

    def recent_audit(self, limit: int) -> list[dict]:
        """The newest ``limit`` audit records, newest last.

        It reads back from the end of the log only as far as it must. Bad lines are
        skipped, so they don't count towards ``limit``.
        """
        if limit < 1:
            raise ValueError(f"recent_audit: limit must be at least 1, not {limit}")
        records = []
        with self._lock:
            try:
                with self._audit.open("rb") as f:
                    for offset, line in _lines_from_end(f):
                        record = _record(line, _AUDIT_RECORDS)
                        if record is None:
                            number = self._audit_line_number(f, offset)
                            self._report(self._audit, number, len(line))
                            continue
                        records.append(record)
                        if len(records) == limit:
                            break
            except FileNotFoundError:
                return []
            except OSError as e:
                raise JournalError(f"{self._audit}: can't read it: {e}") from e
        records.reverse()
        return records

    # The helpers below are called with the lock held.

    def _append(
        self, path: Path, kind: str, build: Callable[[], dict], *, sync: bool
    ) -> None:
        """Build a record and append it as one line; with ``sync``, then fsync it.

        Building inside the try makes a wrong-typed argument a JournalError too.
        """
        try:
            # Strict JSON: NaN and infinity have no JSON spelling.
            line = json.dumps(build(), allow_nan=False, separators=(",", ":"))
        except (AttributeError, TypeError, ValueError) as e:
            raise JournalError(f"can't write the {kind} record: {e}") from e
        # Check the record as the readers will see it. One they'd skip mustn't be
        # written: an intent that vanished from incomplete() would fail open.
        if problem := _problem(json.loads(line), self._kinds[path]):
            raise JournalError(f"can't write the {kind} record: {problem}")
        data = (line + "\n").encode()
        try:
            with path.open("a+b") as f:
                # Start on a line of its own, after a torn line from a crash.
                if f.seek(0, os.SEEK_END) > 0:
                    f.seek(-1, os.SEEK_END)
                    if f.read(1) != b"\n":
                        data = b"\n" + data
                f.write(data)
                f.flush()
                if sync:
                    os.fsync(f.fileno())
        except OSError as e:
            raise JournalError(f"{path}: can't append the {kind} record: {e}") from e

    def _read_intents(self) -> tuple[list[dict], dict[str, dict]]:
        """The intents in file order, and the newest outcome for each op ID."""
        records = []
        try:
            with self._intents.open("rb") as f:
                for number, raw in enumerate(f, 1):
                    line = raw.removesuffix(b"\n")
                    record = _record(line, _INTENT_RECORDS)
                    if record is None:
                        self._report(self._intents, number, len(line))
                    else:
                        records.append(record)
        except FileNotFoundError:
            pass
        except OSError as e:
            raise JournalError(f"{self._intents}: can't read it: {e}") from e
        intents = [r for r in records if r["type"] == "intent"]
        outcomes = {r["op_id"]: r for r in records if r["type"] == "outcome"}
        return intents, outcomes

    def _audit_line_number(self, f: BinaryIO, offset: int) -> int:
        """The number of the audit log's line that starts at ``offset``."""
        if offset not in self._audit_line_numbers:
            f.seek(0)
            newlines, left = 0, offset
            while left > 0 and (block := f.read(min(TAIL_BLOCK, left))):
                newlines += block.count(b"\n")
                left -= len(block)
            self._audit_line_numbers[offset] = newlines + 1
        return self._audit_line_numbers[offset]

    def _report(self, path: Path, number: int, length: int) -> None:
        """Note a skipped line by place and size, never content; each only once."""
        problem = f"{path}, line {number}: skipped {length} bytes that aren't a record"
        if problem not in self._diagnostics:
            self._diagnostics.append(problem)
