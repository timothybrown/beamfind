"""The bench-file writer (design §8): the one place the service changes the bench
file while it runs.

- **Hand edits are never overwritten.** ``loaded`` records what the service parsed
  at start-up: the hash of the bytes and the file the bench path resolved to. A
  change goes ahead only while the path still resolves to that file and the file's
  hash is that one, or the one the service last wrote; otherwise it is
  ``BenchFileChanged``, until a restart loads the file. Without ``loaded`` there is
  nothing to compare with, so every change is refused.
- **prepare** reads the file, edits it in place with tomlkit (comments and layout
  kept, only the edited values rewritten; ``set_limits`` and ``set_wiring`` find a
  channel's table in whatever style the file uses), and checks the new text through
  a temporary file beside the file's target with ``check``: ``daemon.check_bench``
  with the service's own drivers folder, the construction ``beamfindd --check``
  runs, so a file the service writes can't stop it starting. ``allowed`` then
  compares the new configuration with the one in force, in memory, never one re-read
  from disk. A refusal is ``BenchFileRefused``, with nothing written.
- **commit** runs under the file lock: one lock, never held while waiting for a
  worker, so the lock order is a unit's worker, then this lock. It checks the path
  still resolves to the same file and that file's hash is the candidate's
  ``sha256_before``; copies those bytes to ``bench-history/<time>-<op ID>.toml`` in
  the state directory (mode 0600, a copy, never a rename: the state directory may be
  on another filesystem); writes the new text to a temporary file beside the target
  with the target's mode and syncs it; checks the hash once more; renames it over
  the target; syncs the folder; then calls ``on_rename`` and ``publish`` and records
  the new hash. A bench file that is a symbolic link stays one: its target is
  replaced. A failure before the rename is ``BenchFileChanged`` or ``OSError``, with
  nothing replaced and no history kept; any failure after it is
  ``RenamedButUnfinished`` (the caller freezes the service). Any failure removes the
  temporary file.
- **Test hooks.** ``kill_before_rename`` and ``kill_after_rename`` send this process
  SIGKILL just before the rename and just after it returns, for the end-to-end
  crash tests. The service sets them only in simulate mode, from the variables
  named by ``KILL_BEFORE_RENAME_ENV`` and ``KILL_AFTER_RENAME_ENV``; this module
  never reads the environment.
"""

import hashlib
import os
import re
import signal
import stat
import tempfile
import threading
from collections.abc import Callable, Mapping, MutableMapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import tomlkit
from tomlkit.exceptions import TOMLKitError
from tomlkit.items import InlineTable, Whitespace

from beamfind.config import BenchConfig, ConfigError

HISTORY_FOLDER = "bench-history"
HISTORY_MODE = 0o600
HISTORY_FOLDER_MODE = 0o700
# The test-only variables the service reads, in simulate mode only, to set the hooks.
KILL_BEFORE_RENAME_ENV = "BEAMFIND_TEST_KILL_BEFORE_RENAME"
KILL_AFTER_RENAME_ENV = "BEAMFIND_TEST_KILL_AFTER_RENAME"
# An operation ID is part of a history file's name: letters, digits and dashes (the
# journal's are UUIDs), so it can't name another folder or add a colon.
OP_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
RESTART = "check it with beamfindd --check, then load it with beamfind restart"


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


@dataclass(frozen=True)
class Candidate:
    """A checked change, not yet written: the new file's bytes and configuration,
    and the hashes of the file before and after it."""

    operation: str
    text: bytes
    sha256_before: str
    sha256_after: str
    config: BenchConfig


@dataclass(frozen=True)
class Written:
    """A change written: the configuration published, the hashes, and the copy of
    the previous file."""

    config: BenchConfig
    sha256_before: str
    sha256_after: str
    history: Path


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

    def unchanged(self) -> bool:
        """Whether the file on disk is still the one the service loaded or last
        wrote. False if it can't be read."""
        with self._lock:
            try:
                self._current()
            except BenchFileChanged, OSError:
                return False
            return True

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
            target, before = self._current()
            try:
                doc = tomlkit.parse(before.decode())
            except (UnicodeDecodeError, TOMLKitError) as e:
                raise BenchFileRefused(f"{self.path}: can't edit it: {e}") from e
            edit(doc)
            text = tomlkit.dumps(doc).encode()
            config = self._checked(target, text)
            reason = allowed(in_force, config)
            if reason is not None:
                raise BenchFileRefused(reason)
            return Candidate(operation, text, _sha256(before), _sha256(text), config)

    def commit(
        self,
        candidate: Candidate,
        op_id: str,
        *,
        publish: Callable[[BenchConfig], None],
    ) -> Written:
        """Write ``candidate`` over the file, keeping the previous version, then
        ``publish`` its configuration. ``op_id`` is the journaled intent's.

        ``on_rename`` and ``publish`` run under the file lock, as ``edit``, ``check``
        and ``allowed`` do in ``prepare``: none may call this writer again (the lock
        isn't reentrant) or wait for a worker."""
        if not OP_ID.fullmatch(op_id):
            raise ValueError(
                f"{op_id!r} isn't an operation ID: use letters, digits and dashes"
            )
        with self._lock:
            target, before = self._still(candidate)
            history = self._keep(before, op_id)
            try:
                mode = stat.S_IMODE(os.stat(target).st_mode)
                new = _write_beside(target, candidate.text, mode=mode, sync=True)
                try:
                    self._still(candidate)
                    if self._kill_before_rename:
                        _kill()
                    os.replace(new, target)
                except BaseException:
                    new.unlink(missing_ok=True)
                    raise
            except BaseException:
                history.unlink(missing_ok=True)
                raise
            if self._kill_after_rename:
                _kill()
            step = "syncing its folder"
            try:
                _sync_folder(target.parent)
                step = "reporting the rename"
                self._on_rename(op_id)
                step = "publishing the new configuration"
                publish(candidate.config)
            except Exception as e:
                # The new hash stays unrecorded, so the writer refuses until a
                # restart too, whatever the caller does.
                raise RenamedButUnfinished(
                    f"{self.path} was replaced with the new version, but {step}"
                    f" failed: {type(e).__name__}: {e}"
                ) from e
            self._sha256 = candidate.sha256_after
            return Written(
                candidate.config,
                candidate.sha256_before,
                candidate.sha256_after,
                history,
            )

    # Under the lock

    def _current(self) -> tuple[Path, bytes]:
        """The file the path resolves to and its bytes, if they are still what the
        service loaded or last wrote; otherwise BenchFileChanged."""
        if self._target is None or self._sha256 is None:
            raise BenchFileChanged(
                f"{self.path}: the service has no record of loading it, so it can't"
                f" tell whether it changed on disk; {RESTART}"
            )
        try:
            target = self.path.resolve(strict=True)
        except FileNotFoundError as e:
            raise BenchFileChanged(f"{self.path} is gone; {RESTART}") from e
        if target != self._target:
            raise BenchFileChanged(
                f"{self.path} now leads to {target}, not to {self._target}, the file"
                f" the service loaded; {RESTART}"
            )
        data = target.read_bytes()
        if _sha256(data) != self._sha256:
            raise BenchFileChanged(
                f"{self.path} has changed on disk since the service loaded or last"
                f" wrote it, so the service won't write over it; {RESTART}"
            )
        return target, data

    def _still(self, candidate: Candidate) -> tuple[Path, bytes]:
        """``_current``, also refusing a candidate prepared from other bytes."""
        target, data = self._current()
        if _sha256(data) != candidate.sha256_before:
            raise BenchFileChanged(
                f"{self.path} was changed through Beamfind after this change was"
                " prepared, so nothing was written: make the change again"
            )
        return target, data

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
        synced."""
        folder = self.state_dir / HISTORY_FOLDER
        folder.mkdir(mode=HISTORY_FOLDER_MODE, parents=True, exist_ok=True)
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
    wiring gets a key, and a unit without a wiring table gets one. tomlkit escapes
    the string, so no text can add a key. Refused if the file has no such unit."""
    unit_table = _table(doc, ("units", unit), f"unit {unit}")
    if "wiring" not in unit_table:
        inline = isinstance(unit_table, InlineTable)
        _set(
            unit_table, "wiring", tomlkit.inline_table() if inline else tomlkit.table()
        )
    wiring = _table(doc, ("units", unit, "wiring"), f"wiring table for {unit}")
    _set(wiring, channel, text)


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


def _set(table: MutableMapping, key: str, value: object) -> None:
    """``table[key] = value``, in place. A key added to an inline table goes before
    the space that closes it, as in ``{ volts = 3.6, supply_volts_cap = true }``."""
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


def _write_beside(
    target: Path, data: bytes, *, mode: int | None = None, sync: bool = False
) -> Path:
    """``data`` in a new temporary file in ``target``'s folder, mode 0600 unless
    ``mode`` is given, synced if ``sync``; removed again if writing it fails."""
    fd, name = tempfile.mkstemp(
        dir=target.parent, prefix=f".{target.name}.", suffix=".tmp"
    )
    path = Path(name)
    try:
        try:
            if mode is not None:
                os.fchmod(fd, mode)
            _write_all(fd, data)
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


def _sync_folder(folder: Path) -> None:
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _kill() -> None:
    os.kill(os.getpid(), signal.SIGKILL)
