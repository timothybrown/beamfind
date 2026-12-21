"""The bench-file writer (design §8): the one place the service changes the bench
file while it runs.

- **Hand edits are never overwritten.** ``loaded`` records what the service parsed
  at start-up: the hash of the bytes and the file the bench path resolved to. A
  change goes ahead only while the path still resolves to that file and the file's
  hash is that one, or the one the service last wrote; otherwise it is
  ``BenchFileChanged``, until a restart loads the file. Without ``loaded`` there is
  nothing to compare with, so every change is refused.
- **prepare** reads the file and edits it in place with tomlkit: comments and layout
  are kept, and only the edited values are rewritten. ``set_limits`` and
  ``set_wiring`` find a channel's table in whatever style the file uses. tomlkit's
  own round trip isn't always exact (it drops the space after a date in an inline
  table), so every line the edit didn't change is taken from the file as it was;
  if the round trip changed the file's lines, the change is refused rather than
  written with lines rewritten. The new text is checked through a temporary file
  beside the file's target with ``check``: ``daemon.check_bench`` with the service's
  own drivers folder, the check ``beamfindd --check`` runs, so a file the service
  writes can't stop it starting. ``allowed`` then compares the new configuration
  with the one in force, in memory, never one re-read from disk. A refusal is
  ``BenchFileRefused``, with nothing written.
- **commit** runs under the file lock: one lock, never held while waiting for a
  worker, so the lock order is a unit's worker, then this lock. In order:
  1. The file is read through one descriptor: the path must still resolve to the
     same file, with the candidate's ``sha256_before``. fstat's identity of it
     (device, inode, size, both times and mode) is kept.
  2. Those bytes are copied to ``bench-history/<time>-<op ID>.toml`` in the state
     directory: mode 0600, a copy, never a rename, since the state directory may be
     on another filesystem. The copy and each folder made for it are synced in
     their parents, the history folder's entry on every commit.
  3. The new text is written to a temporary file beside the target, given the
     target's mode (after the write, which can clear the set-user-ID bit), and
     synced.
  4. The final check reads the file again, as in step 1, and its identity must not
     have changed: a hand edit, or a change of permissions, while the new file was
     written is refused.
  5. Immediately before the rename, the path is resolved again and the target's
     identity compared with the final check's, and last that of the file a stat
     through the path itself finds, so a link pointed elsewhere after the resolve
     is refused too. Then ``os.replace``.
  6. The caller's ``replaced`` is told the rename landed. The folder is synced, then
     ``on_rename`` and ``publish`` are called, and the new hash is recorded.

  A bench file that is a symbolic link stays one: its target is replaced. A failure
  before the rename is ``BenchFileChanged`` or ``OSError``, with nothing replaced,
  no temporary file and no history copy left. Any failure after it is
  ``RenamedButUnfinished`` (the caller freezes the service), except a
  KeyboardInterrupt or SystemExit, which propagates as itself: ``replaced`` lets
  the caller freeze for those too.

  **What's left:** ``os.replace`` is unconditional, so a hand edit saved in the
  instant between step 5's last stat and the rename is still overwritten, and no
  copy of it is kept. Only an editor that took the file lock could close that
  window.
- **Test hooks.** ``kill_before_rename`` and ``kill_after_rename`` send this process
  SIGKILL just before the rename (after the final check) and just after it returns,
  for the end-to-end crash tests. The service sets them only in simulate mode, from
  the variables named by ``KILL_BEFORE_RENAME_ENV`` and ``KILL_AFTER_RENAME_ENV``;
  this module never reads the environment.
"""

import difflib
import hashlib
import logging
import os
import re
import signal
import stat
import tempfile
import threading
import tomllib
from collections.abc import Callable, Iterator, Mapping, MutableMapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from itertools import pairwise
from pathlib import Path

import tomlkit
from tomlkit.container import Container, OutOfOrderTableProxy
from tomlkit.exceptions import TOMLKitError
from tomlkit.items import Comment, InlineTable, Table, Whitespace

from beamfind.config import OPTIONAL_FIELDS, BenchConfig, ConfigError, UnitConfig

log = logging.getLogger(__name__)

HISTORY_FOLDER = "bench-history"
HISTORY_MODE = 0o600
# Any folder the writer makes for the history, the state directory included (the
# App makes it with this mode too).
FOLDER_MODE = 0o700
# The test-only variables the service reads, in simulate mode only, to set the hooks.
KILL_BEFORE_RENAME_ENV = "BEAMFIND_TEST_KILL_BEFORE_RENAME"
KILL_AFTER_RENAME_ENV = "BEAMFIND_TEST_KILL_AFTER_RENAME"
# An operation ID is part of a history file's name: letters, digits and dashes (the
# journal's are UUIDs), so it can't name another folder or add a colon.
OP_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
RESTART = "check it with beamfindd --check, then load it with beamfind restart"
NO_BENCH_FILE = "this service has no bench file to write"
READ_CHUNK = 1 << 16


class BenchFileChanged(Exception):
    """The bench file on disk isn't the one the service loaded or last wrote (a hand
    edit, or the path now leads to another file). Nothing was written."""


class BenchFileRefused(Exception):
    """The change was refused: the new file would fail its check, changes more than
    the operation may, or the file lacks what the edit names. Nothing was written."""


class RenamedButUnfinished(Exception):
    """The new file replaced the old one, but a later step failed: the file on disk
    and the configuration in memory may differ, so the caller freezes the service
    until a restart loads the file."""


def describe_error(e: BaseException) -> str:
    """``e``'s type and message, for a report that must not fail: a message that
    can't be formatted is named as such."""
    name = type(e).__name__
    try:
        message = str(e)
    except Exception:  # noqa: BLE001 - the report goes on without the message
        message = "(its message couldn't be formatted)"
    return f"{name}: {message}" if message else name


@dataclass(frozen=True)
class Candidate:
    """A checked change, not yet written: the new file's bytes and configuration,
    and the hashes of the file before and after it."""

    operation: str
    text: bytes
    sha256_before: str
    sha256_after: str
    config: BenchConfig
    # A caller can still cancel while history and the new file are synced.
    # Check at the last possible point under the writer lock, before replacement.
    check_cancelled: Callable[[], None] = field(
        default=lambda: None, repr=False, compare=False
    )


@dataclass(frozen=True)
class Written:
    """A change written: the configuration published, the hashes, and the copy of
    the previous file."""

    config: BenchConfig
    sha256_before: str
    sha256_after: str
    history: Path


@dataclass(frozen=True)
class _Seen:
    """The bench file as one read saw it: the file the path led to, its bytes, and
    fstat's identity of it on the same descriptor (``_identity``)."""

    target: Path
    data: bytes
    identity: tuple[int, ...]

    @property
    def mode(self) -> int:
        return stat.S_IMODE(self.identity[-1])


class BenchFile:
    """See the module docstring."""

    def __init__(
        self,
        path: Path,
        state_dir: Path,
        *,
        check: Callable[[Path], BenchConfig],
        wall: Callable[[], float],
        on_rename: Callable[[str], None] = lambda op_id: None,
        kill_before_rename: bool = False,
        kill_after_rename: bool = False,
    ) -> None:
        self.path = Path(path)
        self.state_dir = Path(state_dir)
        self._check = check
        self._wall = wall
        self._on_rename = on_rename
        self._kill_before_rename = kill_before_rename
        self._kill_after_rename = kill_after_rename
        self._lock = threading.Lock()
        # What the service loaded or last wrote: the file the path resolved to, and
        # the hash of its bytes. None until loaded.
        self._target: Path | None = None
        self._sha256: str | None = None

    def loaded(self, raw: bytes) -> None:
        """Record the bytes the service parsed from ``path`` at start-up."""
        with self._lock:
            self._sha256 = _sha256(raw)
            try:
                self._target = self.path.resolve(strict=True)
            except OSError:
                self._target = None

    @property
    def sha256(self) -> str | None:
        """The hash of the bytes the service loaded or last finished publishing."""
        with self._lock:
            return self._sha256

    def unchanged(self) -> bool:
        """Whether the file on disk is still the one the service loaded or last
        wrote. False if it can't be read."""
        with self._lock:
            try:
                self._current()
            except BenchFileChanged, OSError:
                return False
            return True

    def read_status(
        self, published: Callable[[], BenchConfig]
    ) -> tuple[BenchConfig, bool]:
        """Return the published configuration and whether its file has changed.

        A limits change can wait for this lock on a worker that also handles
        turn-offs. Keep the entire disk check outside the lock and retry if a
        publish crossed it. The callback only reads the configuration reference.
        """
        while True:
            with self._lock:
                target, digest, config = self._target, self._sha256, published()
            try:
                changed = (
                    target is None
                    or digest is None
                    or self._resolved() != target
                    or _sha256(_read(target).data) != digest
                )
            except BenchFileChanged, OSError:
                changed = True
            with self._lock:
                if (
                    target == self._target
                    and digest == self._sha256
                    and config is published()
                ):
                    return config, changed

    def prepare(
        self,
        operation: str,
        edit: Callable[[tomlkit.TOMLDocument], None],
        *,
        in_force: BenchConfig,
        allowed: Callable[[BenchConfig, BenchConfig], str | None],
    ) -> Candidate:
        """The file with ``edit`` applied, checked, and compared by ``allowed`` with
        ``in_force``, the configuration in memory (``allowed`` returns a reason to
        refuse, or None). Writes nothing."""
        with self._lock:
            seen = self._current()
            try:
                original = seen.data.decode()
                doc = tomlkit.parse(original)
            except (UnicodeDecodeError, TOMLKitError) as e:
                raise BenchFileRefused(f"{self.path}: can't edit it: {e}") from e
            round_trip = tomlkit.dumps(doc)
            edit(doc)
            edited = tomlkit.dumps(doc)
            text = self._untouched_kept(original, round_trip, edited).encode()
            config = self._checked(seen.target, text)
            reason = allowed(in_force, config)
            if reason is not None:
                raise BenchFileRefused(reason)
            return Candidate(operation, text, _sha256(seen.data), _sha256(text), config)

    def commit(
        self,
        candidate: Candidate,
        op_id: str,
        *,
        publish: Callable[[BenchConfig], None],
        replaced: Callable[[], None] = lambda: None,
    ) -> Written:
        """Write ``candidate`` over the file, keeping the previous version, then
        ``publish`` its configuration. ``op_id`` is the journaled intent's.

        ``replaced`` is called the moment the rename has landed, before any later
        step that can fail, so a caller learns of the rename whatever then goes
        wrong; it must not raise. ``on_rename`` and ``publish`` run under the file
        lock, as ``edit``, ``check`` and ``allowed`` do in ``prepare``: none may
        call this writer again (the lock isn't reentrant) or wait for a worker. A
        KeyboardInterrupt or SystemExit after the rename propagates as itself, not
        as RenamedButUnfinished."""
        if not OP_ID.fullmatch(op_id):
            raise ValueError(
                f"{op_id!r} isn't an operation ID: use letters, digits and dashes"
            )
        with self._lock:
            first = self._still(candidate)
            history = self._keep(first.data, op_id)
            try:
                new = _write_beside(
                    first.target, candidate.text, mode=first.mode, sync=True
                )
                try:
                    final = self._still(candidate)
                    if final.identity != first.identity:
                        raise BenchFileChanged(self._while_writing())
                    if self._kill_before_rename:
                        _kill()
                    self._unmoved(final)
                    candidate.check_cancelled()
                    os.replace(new, final.target)
                except BaseException:
                    new.unlink(missing_ok=True)
                    raise
            except BaseException:
                history.unlink(missing_ok=True)
                raise
            replaced()
            step = "the test hook after the rename"
            try:
                if self._kill_after_rename:
                    _kill()
                step = "syncing its folder"
                _sync_folder(final.target.parent)
                step = "reporting the rename"
                self._on_rename(op_id)
                step = "publishing the new configuration"
                publish(candidate.config)
            except Exception as e:
                # The new hash stays unrecorded, so the writer refuses until a
                # restart too, whatever the caller does.
                raise RenamedButUnfinished(
                    f"{self.path} was replaced with the new version, but {step}"
                    f" failed: {describe_error(e)}"
                ) from e
            self._sha256 = candidate.sha256_after
            return Written(
                candidate.config,
                candidate.sha256_before,
                candidate.sha256_after,
                history,
            )

    # Under the lock

    def _current(self) -> _Seen:
        """The file the path resolves to, read, if it is still what the service
        loaded or last wrote; otherwise BenchFileChanged."""
        if self._target is None or self._sha256 is None:
            raise BenchFileChanged(
                f"{self.path}: the service has no record of loading it, so it can't"
                f" tell whether it changed on disk; {RESTART}"
            )
        target = self._resolved()
        if target != self._target:
            raise BenchFileChanged(
                f"{self.path} now leads to {target}, not to {self._target}, the file"
                f" the service loaded; {RESTART}"
            )
        seen = _read(target)
        if _sha256(seen.data) != self._sha256:
            raise BenchFileChanged(
                f"{self.path} has changed on disk since the service loaded or last"
                f" wrote it, so the service won't write over it; {RESTART}"
            )
        return seen

    def _still(self, candidate: Candidate) -> _Seen:
        """``_current``, also refusing a candidate prepared from other bytes."""
        seen = self._current()
        if _sha256(seen.data) != candidate.sha256_before:
            raise BenchFileChanged(
                f"{self.path} was changed through Beamfind after this change was"
                " prepared, so nothing was written: make the change again"
            )
        return seen

    def _unmoved(self, seen: _Seen) -> None:
        """Refuse unless the path still resolves to the file ``seen`` read, with
        the identity it had then. The last look is one stat through the path
        itself, so a link pointed elsewhere after the resolve is caught too."""
        target = self._resolved()
        try:
            info = os.stat(target, follow_symlinks=False)
            through_path = os.stat(self.path)
        except FileNotFoundError as e:
            raise BenchFileChanged(f"{self.path} is gone; {RESTART}") from e
        if (
            target != seen.target
            or _identity(info) != seen.identity
            or _identity(through_path) != seen.identity
        ):
            raise BenchFileChanged(self._while_writing())

    def _resolved(self) -> Path:
        try:
            return self.path.resolve(strict=True)
        except FileNotFoundError as e:
            raise BenchFileChanged(f"{self.path} is gone; {RESTART}") from e

    def _while_writing(self) -> str:
        return (
            f"{self.path} changed on disk while this change was being written, so"
            " nothing was written: make the change again"
        )

    def _untouched_kept(self, original: str, round_trip: str, edited: str) -> str:
        """``edited``, with every line the edit didn't change as ``original`` has
        it. ``round_trip`` is tomlkit's text of the file before the edit: where it
        differs from ``original`` within a line, the edit's lines are found by
        comparing it with ``edited``, and the others come from ``original``."""
        if round_trip == original:
            return edited
        was = original.splitlines(keepends=True)
        before = round_trip.splitlines(keepends=True)
        after = edited.splitlines(keepends=True)
        lines_moved = BenchFileRefused(
            f"{self.path}: the TOML library can't rewrite this file without changing"
            " lines the change doesn't touch, so nothing was written; make the change"
            f" by hand, then {RESTART}"
        )
        if len(was) != len(before):
            raise lines_moved
        kept = []
        matcher = difflib.SequenceMatcher(None, before, after, autojunk=False)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            kept.extend(was[i1:i2] if tag == "equal" else after[j1:j2])
        text = "".join(kept)
        # A line from the original stands for its round-tripped twin: the two must
        # mean the same, so the result must load as the edited document does.
        try:
            same = tomllib.loads(text) == tomllib.loads(edited)
        except tomllib.TOMLDecodeError:
            same = False
        if not same:
            raise lines_moved
        return text

    def _checked(self, target: Path, text: bytes) -> BenchConfig:
        """``text`` checked through a temporary file beside ``target``."""
        candidate = _write_beside(target, text)
        try:
            return self._check(candidate)
        except ConfigError as e:
            detail = str(e).replace(str(candidate), str(self.path))
            raise BenchFileRefused(
                "the changed bench file would fail beamfindd --check, so it wasn't"
                f" written: {detail}"
            ) from e
        finally:
            candidate.unlink(missing_ok=True)

    def _keep(self, data: bytes, op_id: str) -> Path:
        """``data`` copied to the history folder, named by time and ``op_id``, and
        synced, as is the history folder's entry and each folder made for it."""
        folder = self.state_dir / HISTORY_FOLDER
        _make_folder(folder)
        stamp = datetime.fromtimestamp(self._wall(), UTC).strftime("%Y%m%dT%H%M%SZ")
        path = folder / f"{stamp}-{op_id}.toml"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, HISTORY_MODE)
        try:
            try:
                os.fchmod(fd, HISTORY_MODE)
                _write_all(fd, data)
                os.fsync(fd)
            finally:
                os.close(fd)
            _sync_folder(folder)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return path


# Editing


def unit_tables(config: BenchConfig) -> dict[str, dict]:
    """The file's units in order, with each name only as its table key, and
    without the optional fields a unit leaves out (``OPTIONAL_FIELDS``)."""
    return {name: unit_table(unit) for name, unit in config.units.items()}


def unit_table(unit: UnitConfig) -> dict:
    """A unit's table as JSON, as ``unit_tables`` shows it."""
    table = unit.model_dump(mode="json", exclude={"name"})
    for name in OPTIONAL_FIELDS:
        if table[name] is None:
            del table[name]
    return table


def _scalar(key: str, value: object) -> object:
    """Write the JSON spelling of a wiring date as a TOML date."""
    if key == "wiring_date" and isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError as e:
            raise BenchFileRefused(
                "wiring_date must be a date in YYYY-MM-DD form"
            ) from e
    return value


def _units_header(units: MutableMapping) -> Table:
    """Keep an inline units table's trailing comment on its new header."""
    header = tomlkit.table(is_super_table=False)
    if isinstance(units, InlineTable):
        header.trivia.comment_ws = units.trivia.comment_ws
        header.trivia.comment = units.trivia.comment
    return header


def add_unit(doc: tomlkit.TOMLDocument, unit: str, table: Mapping[str, object]) -> None:
    """Append the unit, its limits and its wiring in the example file's layout. A
    value of None is left out, and so is a limits table with no channels (a unit
    without outputs has none)."""
    units = _table(doc, ("units",), "[units] table")
    if unit in units:
        raise BenchFileRefused(f"{unit} is already in the bench file")

    added = tomlkit.table()
    for key in (
        "driver",
        "usb_vid",
        "usb_pid",
        "usb_serial",
        "usb_port",
        "instrument_serial",
        "baud",
        "data_bits",
        "parity",
        "stop_bits",
        "flow_control",
        "current_jack",
        "fixture_revision",
        "timer_default_s",
        "wiring_date",
    ):
        if table.get(key) is not None:
            added[key] = _scalar(key, table[key])
    rows = table.get("limits", {})
    connections = table.get("wiring", {})
    if not isinstance(rows, Mapping) or not isinstance(connections, Mapping):
        raise BenchFileRefused("limits and wiring must be tables")
    limits = tomlkit.table()
    for channel, values in rows.items():
        row = tomlkit.inline_table()
        row.append(None, tomlkit.ws(" "))
        row.update(values)
        row.append(None, tomlkit.ws(" "))
        limits[channel] = row
    if rows:
        added["limits"] = limits
    wiring = tomlkit.table()
    wiring.update(connections)
    added["wiring"] = wiring

    # An inline units table is closed to further headers. Keep its entries
    # under an explicit header before appending the new unit.
    if isinstance(units, InlineTable):
        expanded = _units_header(units)
        expanded.update(units)
        doc["units"] = expanded
    # Append at the root so even a split or dotted units table grows at EOF.
    parent = tomlkit.table(is_super_table=True)
    parent[unit] = added
    doc.append("units", parent)


def _headers(
    container: Container, path: tuple[str, ...] = ()
) -> Iterator[tuple[tuple[str, ...], Table]]:
    """Explicit table headers in file order, including parts of split tables."""
    for key, item in container.body:
        if key is not None and isinstance(item, Table):
            keys = (*path, key.key)
            if not item.is_super_table():
                yield keys, item
            yield from _headers(item.value, keys)


def _trailing_lines(table: Table) -> list[Comment | Whitespace]:
    """The comment and blank lines after a table's last entry, in file order."""
    lines = []
    for _, item in reversed(table.value.body):
        if not isinstance(item, (Comment, Whitespace)):
            break
        lines.append(item)
    return lines[::-1]


def _keep_following_comments(
    doc: tomlkit.TOMLDocument, unit: str
) -> list[Comment | Whitespace]:
    """tomlkit puts the lines introducing a header at the end of the preceding
    table, and the lines after the file's last entry at the end of its last
    table. If that table goes, carry those lines with the surviving header; with
    none after it, return them, for the end of the file once the unit has gone (a
    note on the whole file stays)."""
    removed = ("units", unit)
    headers = list(_headers(doc))
    for (before, table), (after, following) in pairwise(headers):
        if before[:2] != removed or after[:2] == removed:
            continue
        lines = "".join(item.as_string() for item in _trailing_lines(table))
        following.trivia.indent = lines + following.trivia.indent
    if headers and headers[-1][0][:2] == removed:
        return _trailing_lines(headers[-1][1])
    return []


def remove_unit(doc: tomlkit.TOMLDocument, unit: str) -> None:
    """Remove every part of a unit, keeping the required units table and the
    comments that aren't the unit's own."""
    units = _table(doc, ("units",), "[units] table")
    if unit not in units:
        raise BenchFileRefused(f"{unit} isn't in the bench file")
    trailing = _keep_following_comments(doc, unit)
    if len(units) == 1 and _headed(units) is None:
        doc["units"] = _units_header(units)
    elif isinstance(units, OutOfOrderTableProxy):
        # Deleting through the proxy prunes empty parts, including an explicit
        # [units] header. Delete from the parts themselves to keep it in place.
        for part in units._tables:
            if unit in part:
                del part[unit]
    else:
        del units[unit]
    for line in trailing:
        doc.append(None, line)


def set_unit_field(
    doc: tomlkit.TOMLDocument, unit: str, key: str, value: object
) -> None:
    """Change one scalar in place, adding a missing key in the unit's own style."""
    table = _table(doc, ("units", unit), f"instrument named {unit}")
    value = _scalar(key, value)
    if (
        key in table
        or isinstance(table, InlineTable)
        or isinstance(doc["units"], InlineTable)
    ):
        _set(table, key, value)
    else:
        scope, rest = _scope(doc, ("units", unit))
        scope.append(tomlkit.key([*rest, key]), value)


def set_limits(
    doc: tomlkit.TOMLDocument,
    unit: str,
    channel: str,
    values: Mapping[str, float | str | bool],
) -> None:
    """Set ``values`` in ``unit``'s limits for ``channel``, in whatever style the
    file holds them (an inline table, a sub-table or dotted keys). A value is
    rewritten on its own line, keeping the line's comment; a key the channel lacks
    is added to its table. Refused if the file has no limits for the channel."""
    table = _table(
        doc, ("units", unit, "limits", channel), f"limits for {unit} {channel}"
    )
    for key, value in values.items():
        _set(table, key, value)


def set_wiring(doc: tomlkit.TOMLDocument, unit: str, channel: str, text: str) -> None:
    """Set ``unit``'s wiring for ``channel`` to ``text``, in place. A channel without
    wiring gets a key. A unit without wiring gets it in its own style: an inline
    table in an inline unit or under an inline ``units`` (as ``set_unit_field``),
    otherwise a dotted key (``wiring.CH1 = …``) in the table that holds the unit's
    own keys, so no table header lands among them.
    tomlkit escapes the string, so no text can add a key. Refused if the file has
    no such unit."""
    unit_table = _table(doc, ("units", unit), f"instrument named {unit}")
    if "wiring" in unit_table:
        _set(
            _table(doc, ("units", unit, "wiring"), f"wiring for {unit}"), channel, text
        )
    elif isinstance(unit_table, InlineTable) or isinstance(doc["units"], InlineTable):
        wiring = tomlkit.inline_table()
        wiring[channel] = text
        _set(unit_table, "wiring", wiring)
    else:
        scope, rest = _scope(doc, ("units", unit))
        scope.append(tomlkit.key([*rest, "wiring", channel]), text)


def _table(
    doc: tomlkit.TOMLDocument, keys: tuple[str, ...], what: str
) -> MutableMapping:
    node: object = doc
    for key in keys:
        if not isinstance(node, MutableMapping) or key not in node:
            raise BenchFileRefused(f"the bench file has no {what}")
        node = node[key]
    if not isinstance(node, MutableMapping):
        raise BenchFileRefused(f"the bench file has no {what}")
    return node


def _scope(
    doc: tomlkit.TOMLDocument, keys: tuple[str, ...]
) -> tuple[tomlkit.TOMLDocument | Table, list[str]]:
    """The deepest table on ``keys``'s path that the file declares itself (the
    document, or a table with its own header), and the rest of the path from it.
    Tables made by dotted keys, or implied by a deeper header, don't count: a key
    added under ``keys`` goes in the scope, dotted with the rest of the path."""
    scope: tomlkit.TOMLDocument | Table = doc
    rest: list[str] = []
    node: MutableMapping = doc
    for key in keys:
        node = node[key]
        rest.append(key)
        headed = _headed(node)
        if headed is not None:
            scope, rest = headed, []
    return scope, rest


def _headed(node: object) -> Table | None:
    """The part of ``node`` under its own header, if it has one: ``node`` itself, or,
    for a table split across the file (its header and a sub-table's apart, in
    either order, or with another table between), the part under its header.

    tomlkit gives a split table as an ``OutOfOrderTableProxy``; this reads its
    parts from ``_tables``, an internal (checked against 0.15, and pyproject keeps
    tomlkit below 0.16). TOML gives a table one header at most, so at most one
    part isn't a super table: the others are implied by deeper headers or made by
    dotted keys."""
    if isinstance(node, OutOfOrderTableProxy):
        headed = [part for part in node._tables if not part.is_super_table()]
        return headed[0] if headed else None
    if isinstance(node, Table) and not node.is_super_table():
        return node
    return None


def _set(table: MutableMapping, key: str, value: object) -> None:
    """``table[key] = value``, in place. A key added to an inline table goes before
    the space that closes it, as in ``{ volts = 3.6, supply_volts_cap = true }``.

    This relies on tomlkit internals (checked against 0.15, and pyproject keeps
    tomlkit below 0.16): an inline table's ``value.body`` is its list of (key, item)
    pairs, where the space before ``}`` is a trailing ``(None, Whitespace)``, and
    ``append(None, Whitespace(...))`` adds such a space back after the new key."""
    if key in table or not isinstance(table, InlineTable):
        table[key] = value
        return
    body = table.value.body
    closing = body[-1][1] if body and body[-1][0] is None else None
    table[key] = value
    if isinstance(closing, Whitespace) and "," not in closing.s:
        table.append(None, Whitespace(closing.s))


# Files


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _identity(info: os.stat_result) -> tuple[int, ...]:
    """What says a file is the same one, unchanged: its device and inode, size, last
    change times and mode (the last, so ``_Seen.mode`` can read it)."""
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
        info.st_mode,
    )


def _read(target: Path) -> _Seen:
    """``target``'s bytes and identity, through one descriptor."""
    fd = os.open(target, os.O_RDONLY | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        chunks = []
        while chunk := os.read(fd, READ_CHUNK):
            chunks.append(chunk)
    finally:
        os.close(fd)
    return _Seen(target, b"".join(chunks), _identity(info))


def _write_beside(
    target: Path, data: bytes, *, mode: int | None = None, sync: bool = False
) -> Path:
    """``data`` in a new temporary file in ``target``'s folder, mode 0600 unless
    ``mode`` is given (set after the write, which can clear set-ID bits), synced if
    ``sync``; removed again if writing it fails."""
    fd, name = tempfile.mkstemp(
        dir=target.parent, prefix=f".{target.name}.", suffix=".tmp"
    )
    path = Path(name)
    try:
        try:
            _write_all(fd, data)
            if mode is not None:
                os.fchmod(fd, mode)
            if sync:
                os.fsync(fd)
        finally:
            os.close(fd)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def _make_folder(folder: Path, *, sync_ancestors: bool = False) -> None:
    """``folder`` and any missing parents, each one's entry synced in its parent,
    so it outlives a power cut. ``folder``'s entry is synced every time, made now
    or not: a try that made it may have failed before syncing it, and the next try
    finds it there. At service startup, ``sync_ancestors`` syncs the entire path
    from the root, including existing entries a previous start could not sync.
    Those older ancestors are synced only where they can be: one that can't be
    opened, such as a folder Beamfind didn't make that it may search but not read,
    is skipped; a failed fsync of one that opened still raises. ``folder``'s entry and each entry made now are synced or raise."""
    missing = []
    above = folder
    while not above.is_dir():
        missing.append(above)
        above = above.parent
    for new in reversed(missing):
        try:
            new.mkdir(mode=FOLDER_MODE)
        except FileExistsError:
            if not new.is_dir():
                raise
        if not sync_ancestors and new != folder:
            _sync_folder(new.parent)
    if not sync_ancestors:
        _sync_folder(folder.parent)
        return
    required = {folder.parent, *(new.parent for new in missing)}
    for parent in reversed(folder.parents):
        if parent in required:
            _sync_folder(parent)
            continue
        try:
            _sync_folder(parent)
        except _UnopenableFolder as e:
            log.debug("skipped syncing %s, which can't be opened: %s", parent, e)


class _UnopenableFolder(PermissionError):
    """A folder that couldn't be opened to sync it: still a PermissionError, so it
    fails a sync that must happen, but told apart from a failed fsync."""


def _sync_folder(folder: Path) -> None:
    try:
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    except PermissionError as e:
        raise _UnopenableFolder(e.errno, e.strerror, e.filename) from e
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _kill() -> None:
    os.kill(os.getpid(), signal.SIGKILL)
    # On macOS kill can return before the process dies.
    while True:
        signal.pause()
