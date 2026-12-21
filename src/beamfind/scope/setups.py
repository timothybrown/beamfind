"""The scope's setup store (Design 8): each setup the driver reads with ``SET?``,
kept on the lab machine.

- **One JSON file a setup,** ``<id>.json`` under the store's root
  (``<state_dir>/scope/<unit>/setups/``), holding the record's fields and the
  text, written atomically (``write_json_atomic``: a temporary file, synced,
  then renamed), owner-only. A reader never finds half a setup, and refuses a
  record whose text is empty or isn't the size it gives, or whose time isn't a
  finite number.
- **Durable:** each directory the store makes has its entry synced in its
  parent (``make_directories``). A record whose folder couldn't be synced after
  the rename is in place, but its durability is uncertain: the save raises
  ``SetupUncertain`` with its record, and ``confirm`` syncs the folder again.
- **IDs** are ``s-YYYYMMDD-HHMMSS-<4 hex>``, the time in UTC on the store's clock.
- **No limit** on how many are kept: they are small (about 9 kB).
- **Opening the store writes nothing:** the root is made with the first save.
- **Reasons:** ``"before the first change"`` (the driver's save as a lease's first
  change begins) or ``"asked for"`` (``scope_setup_snapshot``, and a restore's
  save of what it replaces).
"""

import logging
import math
import re
import secrets
import stat
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, get_args

from pydantic import TypeAdapter

from beamfind import stores
from beamfind.stores import (
    PublishUncertain,
    StoreRefused,
    make_directories,
    write_json_atomic,
)

log = logging.getLogger(__name__)

SetupReason = Literal["before the first change", "asked for"]
REASONS: tuple[str, ...] = get_args(SetupReason)
_SETUP_ID = re.compile(r"s-[0-9]{8}-[0-9]{6}-[0-9a-f]{4}")


class SetupRefused(StoreRefused):
    """A setup can't be saved or read."""


class SetupUncertain(SetupRefused):
    """The setup is stored, and a reader finds it (``record``), but its folder
    couldn't be synced, so whether it lasts a power cut is uncertain."""

    def __init__(self, record: SetupRecord, error: BaseException) -> None:
        self.record = record
        # What is uncertain, and why, for a caller's own sentence.
        self.uncertainty = (
            f"its folder couldn't be synced ({error}), so whether it lasts a power"
            " cut is uncertain"
        )
        super().__init__(f"setup {record.id} is stored, but {self.uncertainty}")


@dataclass(frozen=True)
class SetupRecord:
    """A stored setup's record: its ID, the unit, the model and firmware it was
    read from, when (``taken_wall``, on the store's clock), the session whose call
    read it (its public ID; None for none), why, and the text's size in bytes
    (UTF-8, as stored)."""

    id: str
    unit: str
    model: str
    firmware: str
    taken_wall: float
    session_public_id: str | None
    reason: SetupReason
    bytes: int


@dataclass(frozen=True)
class _Stored(SetupRecord):
    text: str


_STORED = TypeAdapter(_Stored)
_RECORD_FIELDS = tuple(SetupRecord.__dataclass_fields__)


def _record(stored: _Stored) -> SetupRecord:
    return SetupRecord(**{name: getattr(stored, name) for name in _RECORD_FIELDS})


class SetupStore:
    """See the module docstring. ``clock`` dates each setup (the App's wall
    clock)."""

    def __init__(self, root: Path, *, clock: Callable[[], float] = time.time) -> None:
        self.root = Path(root)
        self._clock = clock
        self._lock = threading.Lock()

    def save(
        self,
        text: str,
        *,
        unit: str,
        model: str,
        firmware: str,
        session_public_id: str | None,
        reason: SetupReason,
    ) -> SetupRecord:
        """Store ``text`` under a new ID and return its record. SetupRefused for
        empty text or an unknown reason; an OSError if the disk refuses, with
        nothing left that a reader would take for a setup; SetupUncertain, with
        the record, if it was stored but its folder couldn't be synced."""
        if not isinstance(text, str) or not text.strip():
            raise SetupRefused("a setup's text can't be empty")
        if reason not in REASONS:
            raise SetupRefused(
                f"a setup's reason is one of {', '.join(map(repr, REASONS))}, not"
                f" {reason!r}"
            )
        taken = self._clock()
        stamp = datetime.fromtimestamp(taken, UTC).strftime("%Y%m%d-%H%M%S")
        with self._lock:
            self._make_root()
            for _ in range(256):
                setup_id = f"s-{stamp}-{secrets.token_hex(2)}"
                path = self.root / f"{setup_id}.json"
                if not (path.exists() or path.is_symlink()):
                    break
            else:
                raise SetupRefused("couldn't find an unused setup ID")
            stored = _Stored(
                id=setup_id,
                unit=unit,
                model=model,
                firmware=firmware,
                taken_wall=taken,
                session_public_id=session_public_id,
                reason=reason,
                bytes=len(text.encode("utf-8")),
                text=text,
            )
            try:
                write_json_atomic(path, asdict(stored))
            except PublishUncertain as error:
                raise SetupUncertain(
                    _record(stored), error.__cause__ or error
                ) from error
        return _record(stored)

    def confirm(self, setup_id: str) -> SetupRecord:
        """Sync the folder of a setup whose save was SetupUncertain, and return its
        record; SetupUncertain again if the sync fails, and SetupRefused for one
        that can't be read."""
        with self._lock:
            record = _record(self._read(setup_id))
            try:
                stores.sync_directory(self.root)
            except OSError as error:
                raise SetupUncertain(record, error) from error
        return record

    def get(self, setup_id: str) -> tuple[SetupRecord, str]:
        """The setup's record and its text. SetupRefused for an ID that isn't one,
        or a file that can't be read as a setup. It takes no lock: a setup's file
        appears whole, by rename, so a read that stalls never holds up a save."""
        stored = self._read(setup_id)
        return _record(stored), stored.text

    def list(self, unit: str) -> list[SetupRecord]:
        """``unit``'s setups, newest first. A file that can't be read is left out,
        with a line in the service log. Like ``get``, it takes no lock."""
        records = []
        try:
            names = [path.name for path in self.root.iterdir()]
        except FileNotFoundError:
            return []
        except OSError as error:
            raise SetupRefused(f"can't list the setups: {error}") from error
        for name in names:
            setup_id = name.removesuffix(".json")
            if name == setup_id or not _SETUP_ID.fullmatch(setup_id):
                continue
            try:
                stored = self._read(setup_id)
            except SetupRefused as error:
                # Damaged, or removed since the folder was listed.
                log.warning("%s", error)
                continue
            if stored.unit == unit:
                records.append(_record(stored))
        records.sort(key=lambda record: (record.taken_wall, record.id), reverse=True)
        return records

    def _make_root(self) -> None:
        make_directories(self.root, mode=0o700)
        if self.root.is_symlink() or not self.root.is_dir():
            raise SetupRefused("the setup directory must be a real directory")

    def _read(self, setup_id: str) -> _Stored:
        if not isinstance(setup_id, str) or not _SETUP_ID.fullmatch(setup_id):
            raise SetupRefused(f"{setup_id!r} isn't a setup ID")
        path = self.root / f"{setup_id}.json"
        try:
            mode = path.lstat().st_mode
            if not stat.S_ISREG(mode):
                raise ValueError("not a regular file")
            stored = _STORED.validate_json(path.read_bytes(), strict=True)
        except FileNotFoundError:
            raise SetupRefused(f"there's no setup {setup_id}") from None
        except (OSError, ValueError) as error:
            raise SetupRefused(f"can't read setup {setup_id}: {error}") from error
        if stored.id != setup_id:
            raise SetupRefused(f"setup {setup_id}'s file names another ID")
        problem = _damage(stored)
        if problem is not None:
            raise SetupRefused(f"can't read setup {setup_id}: {problem}")
        return stored


def _damage(stored: _Stored) -> str | None:
    """What makes a parsed record no setup this store wrote, or None."""
    if not stored.text.strip():
        return "its text is empty"
    try:
        size = len(stored.text.encode("utf-8"))
    except UnicodeEncodeError:
        return "its text can't be written as UTF-8"
    if stored.bytes != size:
        return f"its text isn't the {stored.bytes} bytes the record gives"
    if not math.isfinite(stored.taken_wall):
        return "its time isn't a finite number"
    return None
