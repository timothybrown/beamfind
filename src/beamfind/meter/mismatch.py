"""The wiring-mismatch record: a probe that showed the current lead isn't in the
10 A jack the bench file declares.

One small JSON file per unit in the state directory, written atomically
(``stores.write_json_atomic``). It is keyed on the unit and the instrument's
serial, not the cable, which can be swapped while the lead stays where it is, and
holds the bench file's ``current_jack`` and ``wiring_date`` it was recorded
against. While it matches the bench file, entering a current function goes through
the marked tool. It clears when either no longer matches (an approved bench file
edit and a restart); a record for another instrument serial doesn't apply.

It is read lazily, on the meter's worker, the first time a decision or the
meter's status needs it, never as the driver attaches. A record that can't be read
counts as recorded: it is copied aside and replaced by one against the bench
file's present values, so it clears the ordinary way (a replacement that can't be
written leaves it in place). A failed write keeps the mismatch in
memory for the process, and says it wasn't saved. Nothing here is on any turn-off
path: a meter has none.
"""

import json
import math
import shutil
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from beamfind.config import IDN_FIELD, UnitConfig
from beamfind.stores import PublishUncertain, StoreRefused, write_json_atomic

SUFFIX = ".jack-mismatch.json"
_KEYS = {
    "unit": str,
    "instrument_serial": str,
    "current_jack": str,
    "wiring_date": str,
    "recorded_at": (int, float),
}


def path_for(state_dir: Path, unit: str) -> Path:
    return state_dir / f"{unit}{SUFFIX}"


@dataclass(frozen=True)
class Record:
    """A recorded mismatch: the unit, the instrument's serial, and the bench file's
    declared jack and wiring date it was recorded against, with when (wall time)."""

    unit: str
    instrument_serial: str
    current_jack: str
    wiring_date: str
    recorded_at: float

    @classmethod
    def against(cls, unit: UnitConfig, when: float) -> Record:
        """A record against the bench file's present values."""
        return cls(
            unit=unit.name,
            instrument_serial=unit.instrument_serial,
            current_jack=str(unit.current_jack),
            wiring_date=unit.wiring_date.isoformat(),
            recorded_at=when,
        )

    def applies(self, unit: UnitConfig) -> bool:
        """It matches the unit, its instrument and its bench file's wiring."""
        return (
            self.unit == unit.name
            and self.instrument_serial == unit.instrument_serial
            and self.current_jack == unit.current_jack
            and self.wiring_date == unit.wiring_date.isoformat()
        )

    def as_json(self) -> dict:
        return {
            "unit": self.unit,
            "instrument_serial": self.instrument_serial,
            "current_jack": self.current_jack,
            "wiring_date": self.wiring_date,
            "recorded_at": self.recorded_at,
        }


@dataclass
class Mismatch:
    """What the worker knows of a unit's record once it is loaded: the record
    (None if there is none), whether it is on disk (``saved``), why the file
    couldn't be read if it couldn't (``unreadable``), and what to tell the user
    (``notes``)."""

    record: Record | None
    saved: bool = True
    unreadable: str | None = None
    notes: list[str] = field(default_factory=list)

    def recorded(self, unit: UnitConfig) -> bool:
        """A mismatch is recorded for ``unit`` as the bench file has it now."""
        return self.record is not None and self.record.applies(unit)


def _parse(text: str, unit: UnitConfig, jacks: Collection[str] | None) -> Record:
    """A record from its file, each field in its domain, as the bench file
    writes it: this unit's name, an *IDN? serial (no spaces or commas), one of
    the family's current jacks (``jacks``; any non-empty word if not given), a
    date in YYYY-MM-DD form and a wall time. Anything else is damage, not a
    record that no longer applies, so it counts as unreadable (and so as
    recorded). A record this module writes always passes."""
    data = json.loads(text)
    if not isinstance(data, dict):
        raise TypeError("it isn't a JSON object")
    for key, kind in _KEYS.items():
        value = data.get(key)
        if not isinstance(value, kind) or isinstance(value, bool):
            raise TypeError(
                f"its {'meter name' if key == 'unit' else key} is {value!r}"
            )
    record = Record(**{key: data[key] for key in _KEYS})
    if record.unit != unit.name:
        raise ValueError(f"its meter name is {record.unit!r}, not {unit.name!r}")
    if not IDN_FIELD.fullmatch(record.instrument_serial):
        raise ValueError(f"its instrument_serial is {record.instrument_serial!r}")
    if not record.current_jack.strip() or (
        jacks is not None and record.current_jack not in jacks
    ):
        raise ValueError(f"its current_jack is {record.current_jack!r}")
    try:
        canonical = date.fromisoformat(record.wiring_date).isoformat()
    except ValueError:
        canonical = None
    if canonical != record.wiring_date:
        raise ValueError(f"its wiring_date is {record.wiring_date!r}")
    if not math.isfinite(record.recorded_at) or record.recorded_at < 0:
        raise ValueError(f"its recorded_at is {record.recorded_at!r}")
    return record


def load(
    state_dir: Path | None,
    unit: UnitConfig,
    wall: Callable[[], float],
    jacks: Collection[str] | None = None,
) -> Mismatch:
    """Read ``unit``'s record. None there: nothing recorded. One that can't be read
    (or no state directory to read it from) counts as recorded: the file is
    copied aside and replaced by a record against the bench file's present
    values."""
    if state_dir is None:
        found = Mismatch(
            Record.against(unit, wall()),
            saved=False,
            unreadable="Beamfind has no state directory for it",
        )
        found.notes.append(
            f"Beamfind couldn't read {unit.name}'s wiring record because it has no"
            " state directory. Beamfind is treating it as a mismatch. Check the wiring."
        )
        return found
    path = path_for(state_dir, unit.name)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return Mismatch(None)
    except (OSError, UnicodeError) as e:
        return _replace(state_dir, unit, wall, f"{type(e).__name__}: {e}")
    try:
        return Mismatch(_parse(text, unit, jacks))
    except (ValueError, TypeError) as e:  # json's errors are ValueErrors
        return _replace(state_dir, unit, wall, f"it isn't a record ({e})")


def _replace(
    state_dir: Path, unit: UnitConfig, wall: Callable[[], float], why: str
) -> Mismatch:
    path = path_for(state_dir, unit.name)
    when = wall()
    aside = path.with_name(f"{path.name}.unreadable-{int(when)}")
    found = Mismatch(Record.against(unit, when), unreadable=why)
    try:
        shutil.copyfile(path, aside)
        moved = f"The file was copied aside to {aside.name}."
    except OSError as e:
        moved = f"The file couldn't be copied aside ({e})."
    # Written over the original, atomically: a write that fails leaves the
    # unreadable file in place, so the next load still counts it as recorded.
    found.saved = _write(found.record, path, found.notes, unit.name)
    replaced = (
        "Beamfind replaced it with a record for the jack and wiring date in the bench file."
        " To clear the mismatch, approve a bench_file_edit that changes"
        " current_jack or wiring_date, then run bench_restart."
        if found.saved
        else "The unreadable file was left in place because its replacement"
        " couldn't be written. Beamfind will treat it as a mismatch on restart."
    )
    found.notes.insert(
        0,
        f"Beamfind couldn't read {unit.name}'s wiring record ({why}) and is"
        f" treating it as a mismatch. Check the wiring. {moved} {replaced}",
    )
    return found


def save(state_dir: Path | None, unit: UnitConfig, when: float) -> Mismatch:
    """Record a mismatch against the bench file's present values. A failed write
    keeps it in memory for the process, and its notes say it wasn't saved."""
    found = Mismatch(Record.against(unit, when))
    if state_dir is None:
        found.saved = False
        found.notes.append(
            f"{unit.name}'s wiring mismatch wasn't saved (Beamfind has no state"
            " directory for it): it holds until Beamfind restarts"
        )
        return found
    found.saved = _write(
        found.record, path_for(state_dir, unit.name), found.notes, unit.name
    )
    return found


def _write(record: Record | None, path: Path, notes: list[str], unit: str) -> bool:
    assert record is not None
    try:
        write_json_atomic(path, record.as_json())
    except PublishUncertain:
        notes.append(
            f"{unit}'s wiring-mismatch record was written, but whether it lasts a"
            " power failure is uncertain"
        )
        return True
    except (OSError, StoreRefused) as e:
        notes.append(
            f"{unit}'s wiring-mismatch record wasn't saved ({e}): the mismatch holds"
            " until Beamfind restarts"
        )
        return False
    return True
