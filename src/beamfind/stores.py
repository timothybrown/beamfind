"""Disk operations shared by stores of directory-backed records."""

import hashlib
import json
import logging
import math
import os
import shutil
import uuid
from collections.abc import Callable
from pathlib import Path

MANIFEST = "manifest.json"
_TRASH = ".trash"
log = logging.getLogger(__name__)


class StoreRefused(ValueError):
    """The store cannot safely write or read the requested data."""


class PublishUncertain(OSError):
    """The rename published the record, but syncing its directory entry failed."""

    def __init__(self, record_id: str):
        self.record_id = record_id
        super().__init__(
            f"record {record_id} is published but its durability is uncertain"
        )


def free_space_check(root, expected_bytes, margin_bytes) -> None:
    free_bytes = shutil.disk_usage(root).free
    if free_bytes < expected_bytes + margin_bytes:
        raise StoreRefused(
            f"need {expected_bytes} bytes with a {margin_bytes} byte margin,"
            f" but only {free_bytes} bytes are free"
        )


def _component(name: str) -> str:
    if name in {"", ".", ".."} or Path(name).name != name:
        raise StoreRefused(f"expected a single file or directory name, got {name!r}")
    return name


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def sync_directory(path) -> None:
    """Sync ``path``, a directory, so the entries made in it last: to confirm a
    record whose write was ``PublishUncertain``."""
    _sync_directory(Path(path))


def write_json_atomic(path, value, *, mode: int = 0o600) -> None:
    """Write ``value`` as JSON to ``path``, so that a reader finds either the old
    file whole or the new one whole, never part of one.

    The value is encoded first (``StoreRefused`` for one that isn't JSON, such as
    NaN, or that can't be written as UTF-8, such as a lone surrogate, with nothing
    written). Then a temporary file in the same folder, hidden and named for
    ``path``, is created with ``mode`` (exactly: the umask doesn't narrow it),
    written, synced, and renamed onto ``path``; then the folder is synced. A
    failure before the rename, any exception at all, removes the temporary file and leaves the old one as
    it was; only a process that dies there leaves the temporary file, which no
    reader of ``path`` sees. A failure of the folder's sync is
    ``PublishUncertain`` (its ``record_id`` is the file's name): the new file is
    in place, and readers find it, but its durability is uncertain."""
    path = Path(path)
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
        data = (encoded + "\n").encode("utf-8")
    except (TypeError, ValueError, RecursionError) as error:
        # UnicodeEncodeError is a ValueError.
        raise StoreRefused(f"{path.name} isn't JSON: {error}") from error
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        try:
            os.fchmod(fd, mode)
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view) :]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, path)
    except BaseException:  # KeyboardInterrupt and the like too: no file left
        temporary.unlink(missing_ok=True)
        raise
    try:
        _sync_directory(path.parent)
    except OSError as error:
        raise PublishUncertain(path.name) from error


def make_directories(path, *, mode: int = 0o700) -> None:
    """Make ``path`` and any of its missing ancestors, each with ``mode`` (as
    ``mkdir`` gives it, under the umask), and sync the parent of each one made,
    so its entry lasts. One that exists is left as it is; a file in the way is
    the OSError ``mkdir`` raises."""
    path = Path(path)
    missing = []
    while not path.is_dir():
        missing.append(path)
        if path.parent == path:
            break
        path = path.parent
    for directory in reversed(missing):
        try:
            directory.mkdir(mode=mode)
        except FileExistsError:
            if not directory.is_dir():
                raise
            continue  # made meanwhile
        _sync_directory(directory.parent)


class Staging:
    """An exclusive workspace at ``path`` for one record's files.

    The caller owns abandoned staging directories and decides how to recover them.
    ``files`` in the published manifest maps each payload filename to its SHA-256.
    """

    def __init__(self, root, staging_dir: str, record_id: str):
        self.root = Path(root)
        self.record_id = _component(record_id)
        parent = self.root / _component(staging_dir)
        if parent.is_symlink():
            raise StoreRefused("the staging directory must be a real directory")
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = parent / record_id
        self.path.mkdir(mode=0o700)
        self._directory: os.stat_result | None = self.path.stat(follow_symlinks=False)

    def _owns_path(self) -> bool:
        if self._directory is None:
            return False
        try:
            current = self.path.stat(follow_symlinks=False)
        except FileNotFoundError:
            return False
        return os.path.samestat(self._directory, current)

    def discard(self) -> None:
        """Remove the unpublished directory if it still belongs to this stage."""
        if self._owns_path():
            shutil.rmtree(self.path)
        self._directory = None

    def publish(
        self,
        manifest: dict,
        *,
        validate_manifest: Callable[[bytes], object] | None = None,
    ) -> Path:
        """Validate the final manifest bytes before writing and publishing them."""
        if not self._owns_path():
            raise StoreRefused(f"record {self.record_id} has no unpublished stage")
        destination = self.root / self.record_id
        if destination.exists() or destination.is_symlink():
            raise FileExistsError(destination)
        hashes = {}
        for path in sorted(self.path.iterdir()):
            if path.is_symlink() or not path.is_file():
                raise StoreRefused(f"staged entry {path.name!r} must be a regular file")
            if path.name == MANIFEST:
                continue
            with path.open("rb") as file:
                hashes[path.name] = hashlib.file_digest(file, "sha256").hexdigest()
                os.fsync(file.fileno())
        try:
            encoded = json.dumps(
                manifest | {"files": hashes}, ensure_ascii=False, allow_nan=False
            )
            data = (encoded + "\n").encode("utf-8")
            if validate_manifest is not None:
                validate_manifest(data)
        except (TypeError, ValueError, RecursionError) as error:
            raise StoreRefused(
                f"invalid manifest for record {self.record_id}: {error}"
            ) from error
        with (self.path / MANIFEST).open("wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        _sync_directory(self.path)
        os.rename(self.path, destination)
        self._directory = None
        try:
            _sync_directory(self.root)
            _sync_directory(self.path.parent)
        except OSError as error:
            raise PublishUncertain(self.record_id) from error
        return destination


def verify(path, name, sha256) -> bytes:
    """Read a payload and verify the exact bytes returned to the caller."""
    file = Path(path) / _component(name)
    if file.is_symlink() or not file.is_file():
        raise StoreRefused(f"{file.parent.name}/{name} must be a regular file")
    data = file.read_bytes()
    if hashlib.sha256(data).hexdigest() != sha256:
        raise StoreRefused(f"SHA-256 mismatch for {file.parent.name}/{name}")
    return data


def _trash_directory(root: Path) -> Path:
    trash = root / _TRASH
    if trash.is_symlink():
        raise StoreRefused("the store trash directory must be a real directory")
    return trash


def clean_trash(root: Path) -> None:
    """Finish deleting records an interrupted prune retired into trash.

    Files and symlinks in the trash are left alone."""
    trash = _trash_directory(root)
    try:
        paths = list(trash.iterdir())
    except FileNotFoundError:
        return
    if paths:
        # The previous process may have stopped just after a rename.
        _sync_directory(root)
        _sync_directory(trash)
    for path in paths:
        if not path.is_symlink() and path.is_dir():
            shutil.rmtree(path)


def prune(
    root,
    *,
    max_age_s,
    max_total_bytes,
    open_readers: set[str],
    pinned: frozenset[str],
    clock,
    matches_id: Callable[[str], bool] | None = None,
    retire: Callable[[Path, Path], bool] | None = None,
) -> list[str]:
    """Drop the oldest eligible records by age and then by total file bytes.

    A published record is a non-hidden directory with a manifest. The optional
    manifest field ``created_wall`` is its retention timestamp in epoch seconds.
    When absent, use the manifest's modification time. Protected records still
    count toward the size budget. Move records into hidden trash before deleting
    their files. The caller coordinates this with publication and open readers
    and decides when to call ``clean_trash``. ``matches_id`` can restrict record
    names. If supplied, ``retire`` rechecks protection and renames the record,
    returning whether it moved.
    """
    root = Path(root)
    records = []
    for path in root.iterdir():
        if (
            path.name.startswith(".")
            or (matches_id is not None and not matches_id(path.name))
            or path.is_symlink()
            or not path.is_dir()
        ):
            continue
        manifest = path / MANIFEST
        if manifest.is_symlink() or not manifest.is_file():
            continue
        created = manifest.stat().st_mtime
        try:
            fields = json.loads(manifest.read_text(encoding="utf-8"))
        except ValueError:
            fields = None
        if isinstance(fields, dict):
            recorded = fields.get("created_wall")
            if type(recorded) in (int, float) and math.isfinite(recorded):
                created = recorded
        size = sum(
            child.stat().st_size
            for child in path.iterdir()
            if not child.is_symlink() and child.is_file()
        )
        records.append((created, size, path))
    records.sort(key=lambda row: (row[0], row[2].name))
    cutoff = clock() - max_age_s
    total = sum(size for _, size, _ in records)
    protected = open_readers | pinned
    removed = []
    trash = None
    for created, size, path in records:
        if path.name in protected:
            continue
        # In oldest-first order, every aged record is handled before size alone
        # can cause a deletion.
        if created >= cutoff and total <= max_total_bytes:
            break
        if trash is None:
            trash = _trash_directory(root)
            trash.mkdir(mode=0o700, exist_ok=True)
        retired = trash / uuid.uuid4().hex
        if retire is None:
            os.rename(path, retired)
        elif not retire(path, retired):
            continue
        log.info("Retired record %s", path.name)
        # Persist the move before deleting any of the record's files.
        _sync_directory(root)
        _sync_directory(trash)
        shutil.rmtree(retired)
        total -= size
        removed.append(path.name)
    return removed
