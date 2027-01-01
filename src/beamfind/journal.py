"""The intent journal and the audit log (Design 5.2, 9.4).

Three append-only JSON Lines files in the state directory:

- ``intents.jsonl``: an intent, written and synced before every energizing or
  destructive write, and that operation's outcome afterwards.
- ``audit.jsonl``: every command sent to an instrument, and events such as a call
  cancelled or refused before its point of no return, and a copy of each mark. It
  grows by a line for every command, so no start-up searches it.
- ``marks.jsonl``: the marks that the next start-up acts on. Each is synced. A unit is
  marked busy until a wall time around a long operation that a query mustn't
  interrupt, such as a scope's transfer, and the marker is cleared after it. One
  still standing (``busy_until``) was left by a run that died during the operation or
  couldn't journal the clearing, and the next start-up waits it out. Re-authorizations
  of a USB device (a scope's recovery after a hang) are recorded the same way, by their
  start and their end. A start with no end (``reauthorize_pending``) was left by a run
  that died between the two, so possibly with the device deauthorized, and the next
  start-up authorizes it again. ``put_back`` says what's still due to go back after a run,
  and ``left_on`` which outputs Beamfind turned on and hasn't read off.

Session tokens are never written: records carry ``public_id(token)`` instead.
"""

import hashlib
import json
import math
import os
import threading
import time
import uuid
from collections.abc import Callable, Generator, Iterator
from contextlib import closing
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import BinaryIO, Literal

from beamfind.effects import Effect

INTENTS = "intents.jsonl"
AUDIT = "audit.jsonl"
MARKS = "marks.jsonl"
# What setup sent, apart so that no turn-off's audit line waits for one of setup's.
SETUP_AUDIT = "setup-audit.jsonl"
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
_MARK_RECORDS = {
    "busy": {
        "wall_time": _NUMBER,
        "unit": _TEXT,
        "until_wall": _NUMBER,
        "reason": _TEXT,
    },
    "busy_cleared": {"wall_time": _NUMBER, "unit": _TEXT},
    "put_back": {
        "wall_time": _NUMBER,
        "unit": _TEXT,
        "op_id": _OPTIONAL_TEXT,
        "due": (dict,),
    },
    "left_on": {
        "wall_time": _NUMBER,
        "unit": _TEXT,
        "serial": _TEXT,
        "outputs": (dict,),
    },
    "reauthorize_started": {
        "wall_time": _NUMBER,
        "unit": _TEXT,
        "usb_path": _TEXT,
        "vid": _TEXT,
        "pid": _TEXT,
        "serial": _TEXT,
        "devnum": (int,),
    },
    "reauthorize_finished": {"wall_time": _NUMBER, "unit": _TEXT, "result": _TEXT},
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
        (
            "cancelled",
            "refused",
            "safe",
            "notice",
            "taken_back",
            "reclaimed",
            "limits",
            "restart",
        ),
        _EVENT_FIELDS,
    ),
    **_MARK_RECORDS,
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


@dataclass(frozen=True)
class LogPart:
    """The audit records since some time, in the log's order, and what says whether they
    are all: ``reaches_back``, an older one came before them; ``cut``, only the log's end
    was read; ``damaged``, how many lines aren't records; ``clock_set``, a record is
    older than the one before it; ``lost``, a command since then couldn't be recorded."""

    records: list[dict]
    reaches_back: bool = False
    cut: bool = False
    damaged: int = 0
    clock_set: bool = False
    lost: bool = False


class Journal:
    """The journal and audit log in ``dir``. One lock covers every append and read.
    Setup's own, whose audit log is ``audit``, keeps no intents."""

    def __init__(self, dir: Path, *, audit: str = AUDIT):
        self._intents = dir / INTENTS
        self._audit = dir / audit
        self._marks = dir / MARKS
        self._kinds = {
            self._intents: _INTENT_RECORDS,
            self._audit: _AUDIT_RECORDS,
            self._marks: _MARK_RECORDS,
        }
        self._lock = threading.Lock()
        self._diagnostics: list[str] = []
        # The line number at each offset of a bad line found reading a file backwards.
        # The files only grow, so a number found once stays right.
        self._line_numbers: dict[tuple[Path, int], int] = {}
        # When a command last couldn't be recorded (wall time), for ``audit_since``.
        self._command_lost: float | None = None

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
        self,
        *,
        unit: str | None = None,
        since_wall: float | None = None,
        whole: bool = False,
    ) -> list[dict]:
        """Each intent merged with its outcome, oldest first.

        An operation is its intent's fields, without ``type``, plus ``status``,
        ``outcome_wall_time`` and ``outcome_detail``. The status is "pending" until
        the outcome is written.

        With ``whole``, a journal that may have held more than can be read now is a
        JournalError: one with a line that isn't a record, or one that holds none, or
        is missing, while the audit log names an operation.
        """
        with self._lock:
            intents, outcomes = self._read_intents(whole=whole)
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
            try:
                self._append(self._audit, "command", record, sync=False)
            except JournalError:
                self._command_lost = time.time()
                raise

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
            "restart",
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

    def busy(self, unit: str, until_wall: float, reason: str) -> None:
        """Record, durably, that ``unit`` is busy until ``until_wall`` (wall time) with
        a long operation, ``reason``, that a query mustn't interrupt. It is synced
        before it returns, so it is on disk before the operation's first byte is
        asked for. Any failure raises JournalError."""
        self._mark("busy", unit, until_wall=until_wall, reason=reason)

    def busy_cleared(self, unit: str) -> None:
        """Record, durably, that ``unit``'s busy marker no longer stands: its operation
        has ended. Any failure raises JournalError."""
        self._mark("busy_cleared", unit)

    def put_back(self, unit: str, op_id: str | None, due: dict) -> None:
        """Record, durably, what's still ``due`` to go back of what ``unit``'s runs changed,
        the last of them ``op_id``. The next start-up goes on from here. Any failure raises
        JournalError."""
        self._mark("put_back", unit, op_id=op_id, due=due)

    def put_back_last(self, unit: str) -> dict | None:
        """``unit``'s newest ``put_back`` record, read as ``busy_until`` reads."""
        return self._unended(unit, "put_back", "")

    def left_on(self, unit: str, serial: str, outputs: dict) -> None:
        """Record, durably, the ``outputs`` that Beamfind turned on and hasn't read off, each
        with when. Any failure raises JournalError."""
        self._mark("left_on", unit, serial=serial, outputs=outputs)

    def left_on_last(self) -> dict[str, dict]:
        """Each unit's newest ``left_on`` record, from one pass over all the marks."""
        found: dict[str, dict] = {}
        with self._lock, closing(self._from_end(self._marks)) as records:
            for record in records:
                if record["type"] == "left_on":
                    found.setdefault(record["unit"], record)
        return found

    def reauthorize_started(
        self,
        unit: str,
        *,
        usb_path: str,
        vid: str,
        pid: str,
        serial: str,
        devnum: int,
    ) -> None:
        """Record, durably, that ``unit``'s USB device (the one at ``usb_path`` with
        these IDs, serial and devnum) is about to be re-authorized: deauthorized,
        then authorized again. Synced before it returns, so before the device is
        deauthorized. Any failure raises JournalError."""
        self._mark(
            "reauthorize_started",
            unit,
            usb_path=usb_path,
            vid=vid,
            pid=pid,
            serial=serial,
            devnum=devnum,
        )

    def reauthorize_finished(self, unit: str, result: str) -> None:
        """Record, durably, how ``unit``'s re-authorization ended, in words: once it
        is recorded, no start-up finishes it. Any failure raises JournalError."""
        self._mark("reauthorize_finished", unit, result=result)

    def _mark(self, kind: str, unit: str, **fields: object) -> None:
        """Append a record that marks where a long operation or a re-authorization
        starts or ends, synced before this returns: the next start-up acts on it. The
        audit log gets a copy first, for whoever reads that."""

        def record() -> dict:
            return {"type": kind, "wall_time": time.time(), "unit": unit, **fields}

        with self._lock:
            self._append(self._audit, kind, record, sync=False)
            self._append(self._marks, kind, record, sync=True)

    def reauthorize_pending(self, unit: str) -> dict | None:
        """``unit``'s newest ``reauthorize_started`` record, if no
        ``reauthorize_finished`` for the unit comes after it: a run died between the
        two, maybe with the device deauthorized. Otherwise None.

        It reads as ``busy_until`` does."""
        return self._unended(unit, "reauthorize_started", "reauthorize_finished")

    def busy_until(self, unit: str) -> float | None:
        """The ``until_wall`` of ``unit``'s busy marker, if one stands: its newest
        ``busy`` record, unless a ``busy_cleared`` for the unit comes after it.
        Otherwise None.

        It reads the marks back from the end to the newest of the two for the unit,
        or all of them when there's none. A bad line is skipped and reported, as
        ``recent_audit`` does. A marker torn by a crash is one: it was never synced,
        so nothing was sent under it. A file that can't be read raises JournalError.
        """
        record = self._unended(unit, "busy", "busy_cleared")
        return None if record is None else float(record["until_wall"])

    def _unended(self, unit: str, start: str, end: str) -> dict | None:
        """``unit``'s newest ``start`` mark, unless an ``end`` for the unit comes
        after it."""
        with self._lock, closing(self._from_end(self._marks)) as records:
            for record in records:
                if record["unit"] == unit and record["type"] in (start, end):
                    return record if record["type"] == start else None
        return None

    def recent_audit(self, limit: int) -> list[dict]:
        """The newest ``limit`` audit records, newest last.

        It reads back from the end of the log only as far as it must. Bad lines are
        skipped, so they don't count towards ``limit``.
        """
        if limit < 1:
            raise ValueError(f"recent_audit: limit must be at least 1, not {limit}")
        with self._lock, closing(self._from_end(self._audit)) as newest_first:
            records = list(islice(newest_first, limit))
        records.reverse()
        return records

    def audit_since(self, since_wall: float, most: int) -> LogPart:
        """The audit records since ``since_wall``, from the log's last ``most`` bytes. It
        holds the lock only to take the log's length, which then ends with a whole
        line, so that no turn-off's record waits for the reading.

        Once one record counts, all after it do, whatever their time. So do those after
        the clock was set back, up to a day before ``since_wall``."""
        with self._lock:
            lost = self._command_lost is not None and self._command_lost >= since_wall
        try:
            with self._audit.open("rb") as f:
                with self._lock:
                    end = f.seek(0, os.SEEK_END)
                start = max(0, end - most)
                f.seek(start)
                data = f.read(end - start)
        except FileNotFoundError:
            return LogPart([], lost=lost)
        except OSError as e:
            raise JournalError(f"{self._audit}: can't read it: {e}") from e
        if len(data) != end - start:
            raise JournalError(f"{self._audit}: only part of it could be read")
        lines = data.removesuffix(b"\n").split(b"\n") if data else []
        if start > 0:
            del lines[0]  # it may begin in the middle
        records: list[dict] = []
        damaged, reaches_back, clock_set, last = 0, False, False, -math.inf
        for line in lines:
            try:
                record = _record(line, _AUDIT_RECORDS)
            except JournalError:
                record = None
            if record is None:
                damaged += 1
                continue
            at = record["wall_time"]
            if at < last and last > since_wall - 86400:
                clock_set = True
            last = at
            if records or clock_set or at >= since_wall:
                records.append(record)
            else:
                reaches_back, damaged = True, 0
        return LogPart(records, reaches_back, start > 0, damaged, clock_set, lost)

    # The helpers below are called with the lock held.

    def _from_end(self, path: Path) -> Generator[dict]:
        """The records in ``path``, newest first, reading back only as far as the
        caller goes. A bad line is skipped and reported. A missing file has none; one
        that can't be read raises JournalError. Close it before the lock goes: the
        file is open until then."""
        try:
            with path.open("rb") as f:
                for offset, line in _lines_from_end(f):
                    record = _record(line, self._kinds[path])
                    if record is None:
                        number = self._line_number(path, f, offset)
                        self._report(path, number, len(line))
                        continue
                    yield record
        except FileNotFoundError:
            return
        except OSError as e:
            raise JournalError(f"{path}: can't read it: {e}") from e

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

    def _read_intents(
        self, *, whole: bool = False
    ) -> tuple[list[dict], dict[str, dict]]:
        """The intents in file order, and the newest outcome for each op ID;
        ``whole`` as for ``operations``."""
        records = []
        try:
            with self._intents.open("rb") as f:
                for number, raw in enumerate(f, 1):
                    line = raw.removesuffix(b"\n")
                    record = _record(line, _INTENT_RECORDS)
                    if record is not None:
                        records.append(record)
                    elif whole:
                        raise JournalError(
                            f"{self._intents}, line {number} isn't a record"
                        )
                    else:
                        self._report(self._intents, number, len(line))
        except FileNotFoundError:
            pass
        except OSError as e:
            raise JournalError(f"{self._intents}: can't read it: {e}") from e
        if whole and not records and self._audit_names_operation():
            raise JournalError(
                f"{self._intents} holds no record, but the audit log names an operation"
            )
        intents = [r for r in records if r["type"] == "intent"]
        outcomes = {r["op_id"]: r for r in records if r["type"] == "outcome"}
        return intents, outcomes

    def _audit_names_operation(self) -> bool:
        """Whether the audit log has a record of an operation, or a line that may
        have been one."""
        try:
            with self._audit.open("rb") as f:
                for line in f:
                    record = _record(line, _AUDIT_RECORDS)
                    if record is None or record.get("op_id") is not None:
                        return True
        except FileNotFoundError:
            pass
        except OSError as e:
            raise JournalError(f"{self._audit}: can't read it: {e}") from e
        return False

    def _line_number(self, path: Path, f: BinaryIO, offset: int) -> int:
        """The number of the line that starts at ``offset`` of ``path``, open as ``f``."""
        if (path, offset) not in self._line_numbers:
            f.seek(0)
            newlines, left = 0, offset
            while left > 0 and (block := f.read(min(TAIL_BLOCK, left))):
                newlines += block.count(b"\n")
                left -= len(block)
            self._line_numbers[path, offset] = newlines + 1
        return self._line_numbers[path, offset]

    def _report(self, path: Path, number: int, length: int) -> None:
        """Note a skipped line by place and size, never content; each only once."""
        problem = f"{path}, line {number}: skipped {length} bytes that aren't a record"
        if problem not in self._diagnostics:
            self._diagnostics.append(problem)
