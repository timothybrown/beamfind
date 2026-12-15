"""The shared disk operations of ``beamfind.stores``: the atomic JSON write."""

import json
import os
import stat
from pathlib import Path

import pytest

from beamfind import stores
from beamfind.stores import (
    PublishUncertain,
    StoreRefused,
    write_json_atomic,
)


def entries(folder) -> list[str]:
    return sorted(p.name for p in folder.iterdir())


def test_write_json_atomic_round_trips(tmp_path):
    path = tmp_path / "record.json"
    value = {"text": "µs and ünïcode", "n": 3, "items": [1.5, None, True]}
    write_json_atomic(path, value)
    assert json.loads(path.read_text(encoding="utf-8")) == value
    assert entries(tmp_path) == ["record.json"]
    # A second write replaces the first whole.
    write_json_atomic(path, {"n": 4})
    assert json.loads(path.read_text(encoding="utf-8")) == {"n": 4}
    assert entries(tmp_path) == ["record.json"]


@pytest.mark.parametrize("mode", [0o600, 0o640, 0o444])
def test_write_json_atomic_sets_the_mode_given(tmp_path, mode):
    path = tmp_path / "record.json"
    old = os.umask(0o077)  # a umask doesn't narrow the mode asked for
    try:
        write_json_atomic(path, {"n": 1}, mode=mode)
    finally:
        os.umask(old)
    assert stat.S_IMODE(path.stat().st_mode) == mode


def test_write_json_atomic_defaults_to_owner_only(tmp_path):
    path = tmp_path / "record.json"
    write_json_atomic(path, {"n": 1})
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.parametrize(
    "value",
    # The lone surrogate is JSON, but can't be written as UTF-8.
    [{"x": object()}, {"x": float("nan")}, {"x": "\ud800"}],
)
def test_a_value_that_isnt_json_writes_nothing(tmp_path, value):
    path = tmp_path / "record.json"
    write_json_atomic(path, {"old": True})
    with pytest.raises(StoreRefused):
        write_json_atomic(path, value)
    assert entries(tmp_path) == ["record.json"]
    assert json.loads(path.read_text(encoding="utf-8")) == {"old": True}


def test_a_failed_write_leaves_nothing_behind(tmp_path, monkeypatch):
    path = tmp_path / "record.json"
    write_json_atomic(path, {"old": True})

    def fsync_fails(fd):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(stores.os, "fsync", fsync_fails)
    with pytest.raises(OSError, match="No space"):
        write_json_atomic(path, {"new": True})
    monkeypatch.undo()
    assert entries(tmp_path) == ["record.json"]
    assert json.loads(path.read_text(encoding="utf-8")) == {"old": True}


def test_a_crash_before_the_replace_leaves_the_old_file_whole(tmp_path, monkeypatch):
    path = tmp_path / "record.json"
    write_json_atomic(path, {"old": True})
    seen: list[str] = []

    class Crash(BaseException):
        """The process dying between the temporary file's sync and the rename."""

    def replace_crashes(src, dst):
        seen.append(os.fspath(src))
        # The new text is whole in the temporary file, beside the old one.
        assert json.loads(Path(src).read_text(encoding="utf-8")) == {"new": True}
        raise Crash

    monkeypatch.setattr(stores.os, "replace", replace_crashes)
    with pytest.raises(Crash):
        write_json_atomic(path, {"new": True})
    monkeypatch.undo()
    assert json.loads(path.read_text(encoding="utf-8")) == {"old": True}
    # The temporary file was in the same folder, hidden, and isn't the record.
    [temporary] = seen
    assert os.path.dirname(temporary) == str(tmp_path)
    assert os.path.basename(temporary).startswith(".")


def test_a_failed_replace_removes_the_temporary_file(tmp_path, monkeypatch):
    path = tmp_path / "record.json"
    write_json_atomic(path, {"old": True})

    def replace_fails(src, dst):
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(stores.os, "replace", replace_fails)
    with pytest.raises(OSError, match="Permission denied"):
        write_json_atomic(path, {"new": True})
    monkeypatch.undo()
    assert entries(tmp_path) == ["record.json"]
    assert json.loads(path.read_text(encoding="utf-8")) == {"old": True}


def test_write_json_atomic_syncs_the_file_then_the_folder(tmp_path, monkeypatch):
    path = tmp_path / "record.json"
    order: list[str] = []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd):
        kind = "folder" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file"
        order.append(f"fsync {kind}")
        real_fsync(fd)

    def replace(src, dst):
        order.append("replace")
        real_replace(src, dst)

    monkeypatch.setattr(stores.os, "fsync", fsync)
    monkeypatch.setattr(stores.os, "replace", replace)
    write_json_atomic(path, {"n": 1})
    assert order == ["fsync file", "replace", "fsync folder"]


def test_a_failed_folder_sync_says_the_file_is_in_place(tmp_path, monkeypatch):
    """After the rename the new file is what a reader finds: a folder sync that
    fails then is PublishUncertain, naming it, not a failure to write it."""
    path = tmp_path / "record.json"
    write_json_atomic(path, {"old": True})
    real_fsync = os.fsync

    def fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(5, "Input/output error")
        real_fsync(fd)

    monkeypatch.setattr(stores.os, "fsync", fsync)
    with pytest.raises(PublishUncertain) as caught:
        write_json_atomic(path, {"new": True})
    monkeypatch.undo()
    assert caught.value.record_id == "record.json"
    assert isinstance(caught.value.__cause__, OSError)
    assert json.loads(path.read_text(encoding="utf-8")) == {"new": True}
    assert entries(tmp_path) == ["record.json"]
