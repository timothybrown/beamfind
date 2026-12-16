"""Scope capture manifests and verified sample files."""

import hashlib
import logging
import os
import re
import secrets
import shutil
import stat
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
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


class CaptureRefused(StoreRefused):
    """A capture cannot be saved or read."""


@dataclass(frozen=True)
class CaptureChannel:
    name: str
    preamble: dict[str, str]
    dtype: Literal["int8", ">i2"]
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
    label: Literal["triggered", "forced", "reused"]
    bracket: tuple[float, float] | None
    stimulus: tuple[str, float, str] | None
    numacq: int | None
    averages: int | None
    settings: dict
    channels: dict[str, CaptureChannel]
    notes: list[str]
    warnings: list[str]
    job_id: str | None = None


_RECORD = TypeAdapter(CaptureRecord)


def _decode_manifest(capture_id: str, data: bytes) -> CaptureRecord:
    record = _RECORD.validate_json(data, strict=True)
    if record.id != capture_id:
        raise ValueError("capture ID differs from its directory name")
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


class CaptureStaging:
    """One unpublished capture. Exiting the context discards any staging files."""

    def __init__(self, staging: Staging, lock: threading.Lock):
        self._staging = staging
        self._lock = lock
        self._channels: dict[str, CaptureChannel] = {}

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
        if dtype not in ("int8", ">i2"):
            raise CaptureRefused(f"unsupported sample dtype {dtype!r}")
        if not isinstance(data, bytes):
            raise TypeError("capture samples must be bytes")
        width = 1 if dtype == "int8" else 2
        if type(points) is not int or points < 0 or len(data) != points * width:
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

    def publish(self, **record_fields) -> CaptureRecord:
        record = CaptureRecord(
            id=self._staging.record_id, channels=dict(self._channels), **record_fields
        )
        try:
            manifest = asdict(record) | {"created_wall": record.taken_wall}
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
            raise CaptureRefused(f"unknown capture {capture_id!r}")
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
            if info.dtype not in ("int8", ">i2"):
                raise CaptureRefused(
                    f"capture {capture_id} has an unsupported dtype {info.dtype!r}"
                )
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
