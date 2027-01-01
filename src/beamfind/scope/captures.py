"""Scope capture manifests and verified sample files."""

import hashlib
import logging
import math
import os
import re
import secrets
import shutil
import stat
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_EVEN, Context, Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Self

from pydantic import TypeAdapter

from beamfind.stores import (
    MANIFEST,
    Staging,
    StoreRefused,
    clean_trash,
    free_space_check,
    prune,
    verify,
)

if TYPE_CHECKING:
    import numpy

log = logging.getLogger(__name__)

_CAPTURE_ID = re.compile(r"c-[0-9]{8}-[0-9]{6}-[0-9a-f]{4}")
_STAGING = ".staging"
_TRASH = ".trash"
_LINES = frozenset(f"D{i}" for i in range(16))
_CHANGE_PIECE = 65_536
MAX_CHANGE_ROWS = 250_000

# Of a channel whose ``inverted`` is there and null.
SIGN_UNKNOWN = (
    "doesn't say whether the channel was inverted. If it was, its values have the signal's"
    " opposite sign."
)


class CaptureRefused(StoreRefused):
    """A capture cannot be saved or read."""


class CaptureGone(CaptureRefused):
    """There's no capture of that ID, or not any more."""


@dataclass(frozen=True)
class DigitalLines:
    asked: tuple[str, ...]
    on: tuple[str, ...]

    @property
    def mask(self) -> int:
        return sum(1 << int(line[1:]) for line in self.asked)


@dataclass(frozen=True)
class DigitalFiles:
    samples: Literal["digital.bin"]
    changes: Literal["digital-changes.csv"] | None


@dataclass(frozen=True)
class DigitalChanges:
    state: Literal["written", "too busy"]
    rows: int


@dataclass(frozen=True)
class DigitalRecord:
    lines: DigitalLines
    labels: dict[str, str]
    thresholds_v: dict[Literal["D0-D7", "D8-D15"], float]
    t0_s: float
    dt_s: float
    points: int
    record_length: int
    trigger: dict
    raw: dict[str, str]
    files: DigitalFiles
    changes: DigitalChanges


@dataclass(frozen=True)
class DigitalPaths:
    """Where a digital record's files are, on the machine Beamfind runs on."""

    samples: str
    changes: str | None


@dataclass(frozen=True)
class CaptureChannel:
    name: str
    preamble: dict[str, str]
    dtype: Literal["int8", ">i2", "<u2"]
    points: int
    filter_hz: float | None
    settings: dict
    file: str
    sha256: str


@dataclass(frozen=True)
class CaptureRecord:
    id: str
    unit: str
    model: str
    firmware: str
    taken_wall: float
    session_public_id: str
    label: Literal["triggered", "forced", "new", "reused"]  # new: by what isn't known
    bracket: tuple[float, float] | None
    stimulus: tuple[str, float, str] | None
    numacq: int | None
    averages: int | None
    settings: dict
    channels: dict[str, CaptureChannel]
    notes: list[str]
    warnings: list[str]
    job_id: str | None = None
    digital: DigitalRecord | None = None


_RECORD = TypeAdapter(CaptureRecord)


def _check_dtype(name: str, dtype: str) -> None:
    allowed = ("<u2",) if name == "digital" else ("int8", ">i2")
    if dtype not in allowed:
        raise CaptureRefused(f"unsupported sample dtype {dtype!r} for {name}")


def _check_lines(lines: DigitalLines, labels: dict[str, str]) -> None:
    for line in (*lines.asked, *lines.on, *labels):
        if not isinstance(line, str) or line not in _LINES:
            raise CaptureRefused("Digital line names must be D0 to D15.")
    if not lines.asked:
        raise CaptureRefused("Ask for at least one digital line.")
    if len(set(lines.asked)) != len(lines.asked):
        raise CaptureRefused("Ask for each digital line only once.")
    for line in lines.asked:
        if line not in lines.on:
            raise CaptureRefused(f"Digital line {line} must be on to record it.")


def _decode_manifest(capture_id: str, data: bytes) -> CaptureRecord:
    record = _RECORD.validate_json(data, strict=True)
    if record.id != capture_id:
        raise ValueError("capture ID differs from its directory name")
    for name, channel in record.channels.items():
        _check_dtype(name, channel.dtype)
        if name != channel.name and "digital" in (name, channel.name):
            raise ValueError("the digital channel name differs from its key")
    channel = record.channels.get("digital")
    digital = record.digital
    if digital is not None and channel is not None:
        _check_lines(digital.lines, digital.labels)
        if channel.file != digital.files.samples or channel.points != digital.points:
            raise ValueError("the digital sample file or point count differs")
    elif digital is not None or channel is not None:
        raise ValueError("the digital samples and their details must be saved together")
    try:
        datetime.fromtimestamp(record.taken_wall, UTC)
    except (OSError, ValueError, OverflowError) as error:
        raise ValueError("capture timestamp is outside the supported range") from error
    return record


def _mode(path: Path) -> int | None:
    """Only a missing path permits a fallback or a new capture ID."""
    try:
        return os.stat(path, follow_symlinks=False).st_mode
    except FileNotFoundError:
        return None


def _real_directory(path: Path, what: str) -> bool:
    """Reject symlinks and other entries in place of a store directory."""
    mode = _mode(path)
    if mode is None:
        return False
    if not stat.S_ISDIR(mode):
        raise CaptureRefused(f"{what} must be a real directory")
    return True


def digital_time(t0_s: float, dt_s: float) -> Callable[[int], float]:
    """Return a function giving a sample's time in seconds to 12 significant digits."""
    origin = Decimal(repr(t0_s))
    step = Decimal(repr(dt_s))
    context = Context(prec=12, rounding=ROUND_HALF_EVEN)

    def sample_time(index: int) -> float:
        # Round only after adding the origin so an edge at the trigger stays at zero.
        when = step.fma(index, origin, context=context)
        return float(when) if when else 0.0

    return sample_time


def digital_changes(words: numpy.ndarray, mask: int) -> Iterator[tuple[int, int, int]]:
    """Yield (index, masked word, changed bits) for the first sample and each
    change. Indices start at zero, also when given a slice of a record."""
    import numpy

    if len(words) == 0:
        return
    yield 0, int(words[0]) & mask, 0
    # Overlap by one sample so each piece compares its first word with the
    # last word of the previous piece.
    for start in range(0, len(words) - 1, _CHANGE_PIECE):
        piece = words[start : start + _CHANGE_PIECE + 1]
        changed = (piece[1:] ^ piece[:-1]) & mask
        for offset in numpy.flatnonzero(changed):
            index = start + int(offset) + 1
            yield index, int(words[index]) & mask, int(changed[offset])


class CaptureStaging:
    """One unpublished capture. Exiting the context discards any staging files."""

    def __init__(self, staging: Staging, lock: threading.Lock):
        self._staging = staging
        self._lock = lock
        self._channels: dict[str, CaptureChannel] = {}
        self._digital: DigitalRecord | None = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc) -> None:
        with self._lock:
            self._staging.discard()

    def add_channel(
        self, name, data: bytes, *, dtype, preamble, points, filter_hz, settings
    ) -> None:
        """Stage one channel's sample codes and calibration.

        ``settings["rails"]`` contains the low and high clipping codes. With no
        rails saved, readers use the signed dtype's minimum and maximum codes.
        ``settings["sentinel_codes"]`` contains codes for invalid readings and
        defaults to an empty sequence.
        """
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            raise CaptureRefused(f"invalid capture channel name {name!r}")
        if name in self._channels:
            raise CaptureRefused(f"capture already has channel {name}")
        _check_dtype(name, dtype)
        if not isinstance(data, bytes):
            raise TypeError("capture samples must be bytes")
        width = 1 if dtype == "int8" else 2
        if type(points) is not int or points < 0 or len(data) != points * width:
            if name == "digital":
                raise CaptureRefused(
                    f"The digital data has {len(data)} bytes for {points} points."
                    " It needs two bytes per point."
                )
            raise CaptureRefused(
                f"{name}: {len(data)} bytes do not hold {points} {dtype} points"
            )
        file = f"{name}.bin"
        (self._staging.path / file).write_bytes(data)
        self._channels[name] = CaptureChannel(
            name=name,
            preamble=dict(preamble),
            dtype=dtype,
            points=points,
            filter_hz=filter_hz,
            settings=dict(settings),
            file=file,
            sha256=hashlib.sha256(data).hexdigest(),
        )

    def add_digital(
        self,
        data: bytes,
        *,
        asked: Sequence[str],
        on: Sequence[str],
        labels: dict[str, str],
        thresholds_v: dict[str, float],
        t0_s: float,
        dt_s: float,
        points: int,
        record_length: int,
        trigger: dict,
        raw: dict[str, str],
    ) -> None:
        """Stage the exact little-endian words and the requested lines' changes."""
        import numpy

        lines = DigitalLines(tuple(asked), tuple(on))
        _check_lines(lines, labels)
        if not math.isfinite(dt_s) or dt_s <= 0:
            raise CaptureRefused(
                "The digital sample interval must be finite and positive."
            )
        if not math.isfinite(t0_s):
            raise CaptureRefused("The first digital sample time must be finite.")
        if type(points) is not int or points < 1:
            raise CaptureRefused("A digital record needs at least one sample.")
        if record_length != points:
            raise CaptureRefused(
                f"The digital record length is {record_length} but there are {points} points."
            )
        self.add_channel(
            "digital",
            data,
            dtype="<u2",
            preamble=raw,
            points=points,
            filter_hz=None,
            settings={},
        )
        # Both passes view the very same bytes written to digital.bin.
        words = numpy.frombuffer(data, dtype="<u2")
        mask = lines.mask
        rows = sum(1 for _ in digital_changes(words, mask))
        if rows <= MAX_CHANGE_ROWS:
            filename = "digital-changes.csv"
            files = DigitalFiles("digital.bin", filename)
            changes = DigitalChanges("written", rows)
            sample_time = digital_time(t0_s, dt_s)
            with (self._staging.path / filename).open("w", encoding="ascii") as file:
                file.write("index,time_s,word,changed\n")
                for index, word, changed in digital_changes(words, mask):
                    when = sample_time(index)
                    file.write(f"{index},{when:.12g},0x{word:04x},0x{changed:04x}\n")
        else:
            files = DigitalFiles("digital.bin", None)
            changes = DigitalChanges("too busy", rows)
        self._digital = DigitalRecord(
            lines=lines,
            labels=dict(labels),
            thresholds_v=dict(thresholds_v),
            t0_s=t0_s,
            dt_s=dt_s,
            points=points,
            record_length=record_length,
            trigger=dict(trigger),
            raw=dict(raw),
            files=files,
            changes=changes,
        )

    def publish(self, **record_fields) -> CaptureRecord:
        record = CaptureRecord(
            id=self._staging.record_id,
            channels=dict(self._channels),
            digital=self._digital,
            **record_fields,
        )
        try:
            manifest = asdict(record) | {"created_wall": record.taken_wall}
            if record.digital is None:
                del manifest["digital"]
        except (TypeError, ValueError, RecursionError) as error:
            raise CaptureRefused(
                f"invalid manifest for capture {record.id}: {error}"
            ) from error
        with self._lock:
            try:
                self._staging.publish(
                    manifest,
                    validate_manifest=lambda data: _decode_manifest(record.id, data),
                )
            except StoreRefused as error:
                raise CaptureRefused(str(error)) from error
        return record


class CaptureStore:
    """Published captures and their retention policy, shared by the app's threads.

    Opening the store writes nothing. It checks that the root, ``.staging``
    and ``.trash`` are real directories where they exist. A missing root lists
    as empty. The first ``stage()`` makes the folders and clears the stages an
    earlier process abandoned, once, before it makes its own; a stage this
    store made is never cleared. ``prune`` first finishes deleting what an
    interrupted prune left in ``.trash``; nothing else clears it. Opening
    prunes nothing: the capture path (Task 21) calls ``prune`` before
    ``check_space``, on the capture limiter.

    The pin callback runs under the store lock. It must avoid locks that a
    thread calling publish or prune might hold.
    """

    def __init__(
        self,
        root: Path,
        *,
        max_age_s: float = 7 * 86400,
        max_total_bytes: int = 2 * 1024**3,
        margin_bytes: int = 256 * 1024**2,
        pinned: Callable[[], frozenset[str]] = frozenset,
        clock=time.time,
    ):
        self.root = root
        self._max_age_s = max_age_s
        self._max_total_bytes = max_total_bytes
        self._margin_bytes = margin_bytes
        self._pinned = pinned
        self._clock = clock
        self._lock = threading.Lock()
        self._prune_lock = threading.Lock()
        self._readers: Counter[str] = Counter()
        self._stages_cleared = False
        if _real_directory(root, "the capture directory"):
            _real_directory(root / _STAGING, "the capture staging directory")
            _real_directory(root / _TRASH, "the capture .trash directory")

    def _clear_abandoned_stages(self) -> None:
        """Make the folders and remove stages an earlier process left. Runs
        under the store lock, before this store's first stage."""
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        _real_directory(self.root, "the capture directory")
        staging = self.root / _STAGING
        if not _real_directory(staging, "the capture staging directory"):
            staging.mkdir(mode=0o700)
        for child in staging.iterdir():
            if not child.is_symlink() and child.is_dir():
                shutil.rmtree(child)
        self._stages_cleared = True

    def check_space(self, expected_bytes: int) -> None:
        """Refuse unless the disk holds ``expected_bytes`` and the margin. Before
        the first stage makes the root, measure its nearest existing parent."""
        measured = self.root
        while _mode(measured) is None and measured.parent != measured:
            measured = measured.parent
        try:
            free_space_check(measured, expected_bytes, self._margin_bytes)
        except StoreRefused as error:
            raise CaptureRefused(str(error)) from error

    def stage(self) -> CaptureStaging:
        stamp = datetime.fromtimestamp(self._clock(), UTC).strftime("%Y%m%d-%H%M%S")
        with self._lock:
            if not self._stages_cleared:
                self._clear_abandoned_stages()
            for _ in range(256):
                capture_id = f"c-{stamp}-{secrets.token_hex(2)}"
                if _mode(self.root / capture_id) is not None:
                    continue
                try:
                    staging = Staging(self.root, _STAGING, capture_id)
                except FileExistsError:
                    continue
                return CaptureStaging(staging, self._lock)
        raise CaptureRefused("could not allocate a unique capture ID")

    def _get(self, capture_id: str) -> CaptureRecord:
        path = self.root / capture_id
        if (
            not _CAPTURE_ID.fullmatch(capture_id)
            or path.is_symlink()
            or not path.is_dir()
        ):
            raise CaptureGone(f"unknown capture {capture_id!r}")
        try:
            manifest = path / MANIFEST
            if manifest.is_symlink() or not manifest.is_file():
                raise ValueError("expected a regular manifest file")
            return _decode_manifest(capture_id, manifest.read_bytes())
        except (OSError, ValueError) as error:
            raise CaptureRefused(
                f"cannot read the manifest for capture {capture_id}"
            ) from error

    def get(self, capture_id) -> CaptureRecord:
        with self._lock:
            return self._get(capture_id)

    def digital_paths(self, capture_id: str, digital: DigitalRecord) -> DigitalPaths:
        """The paths of a capture's digital files. A change list that was never
        written, or has gone since, has none."""
        folder = self.root.absolute() / capture_id
        changes = None
        if digital.files.changes:
            path = folder / digital.files.changes
            if path.is_file(follow_symlinks=False):
                changes = str(path)
        return DigitalPaths(str(folder / digital.files.samples), changes)

    def list(self, limit: int = 50, *, unit: str | None = None) -> list[CaptureRecord]:
        """Newest first, applying the limit within the requested unit."""
        records = []
        with self._lock:
            try:
                paths = list(self.root.iterdir())
            except FileNotFoundError:
                return []
            except OSError as error:
                raise CaptureRefused(f"cannot list captures: {error}") from error
            for path in paths:
                if (
                    not _CAPTURE_ID.fullmatch(path.name)
                    or path.is_symlink()
                    or not path.is_dir()
                ):
                    continue
                try:
                    record = self._get(path.name)
                    if unit is None or record.unit == unit:
                        records.append(record)
                except CaptureRefused as error:
                    log.warning("%s", error)
        records.sort(key=lambda record: (record.taken_wall, record.id), reverse=True)
        return records[: max(0, limit)]

    @contextmanager
    def reader(self, capture_id: str) -> Iterator[CaptureRecord]:
        """Hold a capture through a read that may span multiple sample files."""
        with self._lock:
            record = self._get(capture_id)
            self._readers[capture_id] += 1
        try:
            yield record
        finally:
            with self._lock:
                self._readers[capture_id] -= 1
                if not self._readers[capture_id]:
                    del self._readers[capture_id]

    def load(self, capture_id, channel) -> "numpy.ndarray":  # noqa: UP037
        import numpy

        with self.reader(capture_id) as record:
            if channel not in record.channels:
                raise CaptureRefused(f"capture {capture_id} has no channel {channel!r}")
            info = record.channels[channel]
            try:
                data = verify(self.root / capture_id, info.file, info.sha256)
            except (StoreRefused, OSError) as error:
                detail = error.strerror if isinstance(error, OSError) else str(error)
                raise CaptureRefused(
                    f"cannot read capture {capture_id} channel {channel}: {detail}"
                ) from error
            _check_dtype(channel, info.dtype)
            dtype = numpy.dtype(info.dtype)
            if len(data) != info.points * dtype.itemsize:
                raise CaptureRefused(
                    f"capture {capture_id} channel {channel} has the wrong sample length"
                )
            return numpy.frombuffer(data, dtype=dtype)

    def prune(self) -> list[str]:
        """Retire expired captures, then the oldest until the total fits the
        budget, skipping any open or pinned; return the retired IDs.

        It first finishes deleting what an interrupted prune left in
        ``.trash``. Only capture-ID folders count or go. Each is renamed into
        ``.trash`` under the store lock, logged, synced and deleted. Calls are
        serialised. A missing root has nothing to prune.
        The capture path (Task 21) calls this before ``check_space``, on the
        capture limiter, never on an instrument worker or the event loop.
        """
        with self._prune_lock:
            if not _real_directory(self.root, "the capture directory"):
                return []
            _real_directory(self.root / _TRASH, "the capture .trash directory")
            clean_trash(self.root)
            with self._lock:
                readers = set(self._readers)
                pinned = self._pinned()
            return prune(
                self.root,
                max_age_s=self._max_age_s,
                max_total_bytes=self._max_total_bytes,
                open_readers=readers,
                pinned=pinned,
                clock=self._clock,
                matches_id=lambda name: _CAPTURE_ID.fullmatch(name) is not None,
                retire=self._retire,
            )

    def _retire(self, source: Path, destination: Path) -> bool:
        with self._lock:
            if source.name in self._readers or source.name in self._pinned():
                return False
            source.rename(destination)
            return True
