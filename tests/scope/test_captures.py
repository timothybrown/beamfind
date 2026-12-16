"""Publication, integrity and retention of scope records."""

import errno
import hashlib
import json
import logging
import os
import re
import shutil
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import FakeClock

from beamfind import stores
from beamfind.scope import captures
from beamfind.scope.captures import CaptureRefused, CaptureStore


def publish(stage, clock, *, notes=(), unit="scope"):
    return stage.publish(
        unit=unit,
        model="MSO2024B",
        firmware="1.0",
        taken_wall=clock.wall(),
        session_public_id="session-a",
        label="triggered",
        bracket=(clock.wall() - 1, clock.wall()),
        stimulus=("supply", clock.wall() - 1, "supply_configure"),
        numacq=1,
        averages=None,
        settings={},
        notes=list(notes),
        warnings=[],
    )


def add_channel(stage, data=b"\x00\x01\xff", dtype="int8"):
    stage.add_channel(
        "CH1",
        data,
        dtype=dtype,
        preamble={"YMULT": "0.01"},
        points=len(data) // (1 if dtype == "int8" else 2),
        filter_hz=None,
        settings={},
    )


def test_publish_is_atomic_and_checksummed(tmp_path, monkeypatch):
    clock = FakeClock()
    root = tmp_path / "captures"
    store = CaptureStore(root, clock=clock.wall)
    data = b"\xff\xfe\x01\x02"
    digest = hashlib.sha256(data).hexdigest()
    rename = os.rename
    fsync = os.fsync
    synced = set()
    published = []

    def observe_sync(fd):
        synced.add(os.fstat(fd).st_ino)
        fsync(fd)

    def observe(source, destination):
        assert source.parent == root / ".staging"
        assert not destination.exists()
        manifest = json.loads((source / "manifest.json").read_text())
        channel = manifest["channels"]["CH1"]
        assert channel["sha256"] == digest
        assert manifest["files"][channel["file"]] == digest
        assert (source / channel["file"]).read_bytes() == data
        for path in (source, source / "manifest.json", source / channel["file"]):
            assert path.stat().st_ino in synced
        rename(source, destination)
        published.append(destination.name)

    monkeypatch.setattr(os, "fsync", observe_sync)
    monkeypatch.setattr(os, "rename", observe)
    with store.stage() as stage:
        add_channel(stage, data, ">i2")
        assert store.list() == []
        record = publish(stage, clock)
    assert published == [record.id]
    assert re.fullmatch(r"c-\d{8}-\d{6}-[0-9a-f]{4}", record.id)
    assert list((root / ".staging").iterdir()) == []
    assert store.get(record.id) == record
    codes = store.load(record.id, "CH1")
    assert codes.dtype.str == ">i2"
    assert codes.tolist() == [-2, 258]


@pytest.mark.parametrize("parent", [".", ".staging"])
def test_parent_sync_failure_reports_uncertain_durability(
    tmp_path, monkeypatch, parent
):
    clock = FakeClock()
    root = tmp_path / "captures"
    store = CaptureStore(root, clock=clock.wall)
    sync = stores._sync_directory
    published_ids = []

    def fail_after_rename(path):
        if path == root / parent:
            published_ids.extend(item.name for item in root.glob("c-*"))
            if published_ids:
                raise OSError(errno.EIO, "injected parent sync failure")
        sync(path)

    monkeypatch.setattr(stores, "_sync_directory", fail_after_rename)
    with pytest.raises(OSError) as caught, store.stage() as stage:
        add_channel(stage)
        publish(stage, clock)

    [capture_id] = published_ids
    reopened = CaptureStore(root, clock=clock.wall)
    assert [record.id for record in reopened.list()] == [capture_id]
    assert reopened.load(capture_id, "CH1").tolist() == [0, 1, -1]
    assert list((root / ".staging").iterdir()) == []
    assert capture_id in str(caught.value)
    assert "published" in str(caught.value)
    assert "durability is uncertain" in str(caught.value)


def test_failure_before_rename_is_cleaned_on_context_exit(tmp_path, monkeypatch):
    clock = FakeClock()
    root = tmp_path / "captures"
    store = CaptureStore(root, clock=clock.wall)

    def disk_full(fd):
        raise OSError(errno.ENOSPC, "injected full disk")

    monkeypatch.setattr(stores.os, "fsync", disk_full)
    with pytest.raises(OSError, match="injected full disk"), store.stage() as stage:
        add_channel(stage)
        publish(stage, clock)
    assert store.list() == []
    assert list((root / ".staging").iterdir()) == []


@pytest.mark.parametrize(
    ("note", "reason"),
    [
        pytest.param("imported metadata: \udcff", "utf-8", id="invalid-utf8"),
        pytest.param(42, "notes", id="invalid-schema"),
    ],
)
def test_publish_refuses_manifest_the_store_cannot_read(tmp_path, note, reason):
    clock = FakeClock()
    root = tmp_path / "captures"
    store = CaptureStore(root, clock=clock.wall)
    with (
        pytest.raises(CaptureRefused, match="invalid manifest") as caught,
        store.stage() as stage,
    ):
        add_channel(stage)
        publish(stage, clock, notes=[note])
    assert reason in str(caught.value)
    assert list(root.glob("c-*")) == []
    assert list((root / ".staging").iterdir()) == []


def test_published_context_leaves_a_new_stage_intact(tmp_path, monkeypatch):
    clock = FakeClock()
    root = tmp_path / "captures"
    store = CaptureStore(root, max_total_bytes=0, clock=clock.wall)
    monkeypatch.setattr(captures.secrets, "token_hex", lambda _: "abcd")
    with ExitStack() as next_writer:
        with store.stage() as first:
            add_channel(first)
            record = publish(first, clock)
            assert store.prune() == [record.id]
            next_writer.enter_context(store.stage())
            staging = root / ".staging" / record.id
            assert staging.is_dir()
        assert staging.is_dir()


def test_unpublished_staging_never_listed_and_cleared_by_the_first_stage(tmp_path):
    clock = FakeClock()
    root = tmp_path / "captures"
    store = CaptureStore(root, clock=clock.wall)
    with store.stage() as stage:
        add_channel(stage)
        assert store.list() == []
    assert list((root / ".staging").iterdir()) == []
    with store.stage() as stage:
        add_channel(stage)
        record = publish(stage, clock)
    # A process can die after writing the manifest and before the rename.
    abandoned = root / ".staging" / "c-20261214-123456-abcd"
    unrelated = tmp_path / ".staging" / abandoned.name
    shutil.copytree(root / record.id, abandoned)
    unrelated.mkdir(parents=True)
    assert [item.id for item in store.list()] == [record.id]
    restarted = CaptureStore(root, clock=clock.wall)
    # Opening writes nothing: the leftover stays until the first stage.
    assert abandoned.is_dir()
    assert restarted.list() == [record]
    with restarted.stage() as first:
        assert not abandoned.exists()
        add_channel(first)
        # A second stage, made while the first is open, doesn't clear it.
        with restarted.stage() as second:
            assert first._staging.path.is_dir()
            add_channel(second)
        assert first._staging.path.is_dir()
        published = publish(first, clock)
    assert unrelated.is_dir()
    assert {item.id for item in restarted.list()} == {record.id, published.id}


def test_opening_writes_nothing_and_the_first_stage_makes_the_folders(tmp_path):
    clock = FakeClock()
    root = tmp_path / "state" / "captures"
    store = CaptureStore(root, clock=clock.wall)
    assert not root.parent.exists()
    assert store.list() == []
    assert store.prune() == []
    # The capture path checks space before it stages: a missing root is
    # measured at its nearest existing parent.
    store.check_space(0)
    with pytest.raises(CaptureRefused, match="free"):
        store.check_space(2**62)
    assert not root.parent.exists()
    with store.stage() as stage:
        add_channel(stage)
        record = publish(stage, clock)
    assert (root / ".staging").is_dir()
    assert store.list() == [record]


@pytest.mark.parametrize("entry", ["root", ".staging", ".trash"])
@pytest.mark.parametrize("kind", ["symlink", "file"])
def test_open_refuses_a_root_or_hidden_folder_that_is_not_a_real_directory(
    tmp_path, entry, kind
):
    root = tmp_path / "captures"
    path = root if entry == "root" else root / entry
    path.parent.mkdir(parents=True, exist_ok=True)
    if kind == "symlink":
        (tmp_path / "elsewhere").mkdir()
        path.symlink_to(tmp_path / "elsewhere")
    else:
        path.touch()
    with pytest.raises(CaptureRefused, match="real directory"):
        CaptureStore(root, clock=FakeClock().wall)


def test_check_space_refuses_with_numbers(tmp_path, monkeypatch):
    clock = FakeClock()
    store = CaptureStore(tmp_path / "captures", margin_bytes=456, clock=clock.wall)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(free=789))
    store.check_space(333)
    with pytest.raises(CaptureRefused) as caught:
        store.check_space(1_234)
    assert all(str(value) in str(caught.value) for value in (1_234, 789, 456))


def test_prune_by_age_then_size_skips_open_readers(tmp_path, monkeypatch):
    clock = FakeClock()
    root = tmp_path / "captures"
    store = CaptureStore(root, clock=clock.wall)

    def save():
        with store.stage() as stage:
            add_channel(stage)
            return publish(stage, clock).id

    pinned, reading, expired = (save() for _ in range(3))
    clock.sleep(100)
    first = save()
    clock.sleep(1)
    newest = save()
    budget = sum(
        item.stat().st_size
        for capture_id in (pinned, reading, newest)
        for item in (root / capture_id).iterdir()
    )
    store = CaptureStore(
        root,
        max_age_s=20,
        max_total_bytes=budget,
        pinned=lambda: frozenset({pinned}),
        clock=clock.wall,
    )
    verify = captures.verify

    def prune_while_reading(*args):
        assert store.prune() == [expired, first]
        return verify(*args)

    monkeypatch.setattr(captures, "verify", prune_while_reading)
    assert store.load(reading, "CH1").tolist() == [0, 1, -1]
    assert {item.id for item in store.list()} == {pinned, reading, newest}
    assert store.prune() == [reading]


def test_prune_ignores_over_budget_backups_and_expired_kept_copies(tmp_path):
    clock = FakeClock()
    root = tmp_path / "captures"
    store = CaptureStore(root, clock=clock.wall)
    with store.stage() as stage:
        add_channel(stage)
        kept = publish(stage, clock)
    kept_copy = root / f"keep-{kept.id}"
    (root / kept.id).rename(kept_copy)

    clock.sleep(8 * 86400)
    with store.stage() as stage:
        add_channel(stage)
        fresh = publish(stage, clock)
    clock.sleep(1)
    with store.stage() as stage:
        add_channel(stage)
        copied = publish(stage, clock)
    backup = root / "manual-backup"
    (root / copied.id).rename(backup)
    with (backup / "payload").open("wb") as file:
        file.truncate(2 * 1024**3 + 1)

    assert store.prune() == []
    assert store.list() == [fresh]
    assert kept_copy.is_dir()
    assert backup.is_dir()


def test_interrupted_prune_hides_record_and_the_next_prune_cleans_trash(
    tmp_path, monkeypatch
):
    clock = FakeClock()
    root = tmp_path / "captures"
    store = CaptureStore(root, max_total_bytes=0, clock=clock.wall)
    with store.stage() as stage:
        add_channel(stage)
        record = publish(stage, clock)

    def partial_removal(path):
        (path / record.channels["CH1"].file).unlink()
        raise OSError("injected deletion failure")

    with monkeypatch.context() as patch:
        patch.setattr(stores.shutil, "rmtree", partial_removal)
        with pytest.raises(OSError, match="injected deletion failure"):
            store.prune()
    assert store.list() == []
    assert not (root / record.id).exists()
    [leftover] = (root / ".trash").iterdir()
    assert (leftover / "manifest.json").is_file()

    # Opening the store leaves the trash; the next prune finishes the deletion.
    stray = root / ".trash" / "stray-file"
    stray.write_bytes(b"\x01")
    target = tmp_path / "outside"
    target.mkdir()
    (target / "kept").write_bytes(b"\x01")
    link = root / ".trash" / "link"
    link.symlink_to(target)
    reopened = CaptureStore(root, clock=clock.wall)
    assert leftover.is_dir()
    assert reopened.list() == []
    with reopened.stage() as stage:
        add_channel(stage)
    assert leftover.is_dir()
    assert reopened.prune() == []
    assert not leftover.exists()
    assert stray.is_file()
    assert link.is_symlink()
    assert (target / "kept").is_file()


def test_next_prune_cleans_trash_without_reopening(tmp_path):
    clock = FakeClock()
    root = tmp_path / "captures"
    store = CaptureStore(root, clock=clock.wall)
    leftover = root / ".trash" / "interrupted"
    leftover.mkdir(parents=True)
    (leftover / "CH1.bin").write_bytes(b"\x01")
    assert store.prune() == []
    assert not leftover.exists()


def test_prune_retires_expired_and_over_budget_captures_and_logs_each(tmp_path, caplog):
    clock = FakeClock()
    root = tmp_path / "captures"
    store = CaptureStore(root, clock=clock.wall)

    def save():
        with store.stage() as stage:
            add_channel(stage)
            return publish(stage, clock)

    expired = save()
    clock.sleep(7 * 86400 + 1)
    oversized = save()
    # Prune counts every byte in a record. A sparse file exercises the default
    # budget while keeping the saved waveform readable.
    with (root / oversized.id / "padding").open("wb") as file:
        file.truncate(2 * 1024**3 + 1)
    clock.sleep(1)
    kept = save()
    with caplog.at_level(logging.INFO, logger="beamfind.stores"):
        assert store.prune() == [expired.id, oversized.id]
    assert store.list() == [kept]
    assert list((root / ".trash").iterdir()) == []
    for removed in (expired, oversized):
        assert not (root / removed.id).exists()
        assert removed.id in caplog.text


def test_prune_logs_a_retired_capture_when_a_later_rename_fails(
    tmp_path, monkeypatch, caplog
):
    clock = FakeClock()
    root = tmp_path / "captures"
    store = CaptureStore(root, clock=clock.wall)

    def save():
        with store.stage() as stage:
            add_channel(stage)
            return publish(stage, clock)

    first = save()
    clock.sleep(1)
    second = save()
    clock.sleep(8 * 86400)
    rename = Path.rename

    def fail_second_retirement(source, destination):
        if source == root / second.id:
            raise OSError(errno.EIO, "injected failure for the second capture")
        return rename(source, destination)

    monkeypatch.setattr(Path, "rename", fail_second_retirement)
    with (
        caplog.at_level(logging.INFO, logger="beamfind.stores"),
        pytest.raises(OSError, match="injected failure"),
    ):
        store.prune()
    assert first.id in caplog.text
    assert second.id not in caplog.text
    assert store.list() == [second]


def test_load_detects_a_corrupt_file(tmp_path):
    clock = FakeClock()
    root = tmp_path / "captures"
    store = CaptureStore(root, clock=clock.wall)
    with store.stage() as stage:
        add_channel(stage)
        record = publish(stage, clock)
    (root / record.id / record.channels["CH1"].file).write_bytes(b"\x00\x02\xff")
    with pytest.raises(CaptureRefused, match="SHA-256"):
        store.load(record.id, "CH1")


def test_list_filters_by_unit_before_limiting(tmp_path):
    clock = FakeClock()
    store = CaptureStore(tmp_path / "captures", clock=clock.wall)
    with store.stage() as stage:
        first = publish(stage, clock)
    clock.sleep(1)
    with store.stage() as stage:
        second = publish(stage, clock, unit="other")
    assert store.list(limit=1) == [second]
    assert store.list(limit=1, unit="scope") == [first]


def test_trash_refusal_names_the_directory(tmp_path):
    root = tmp_path / "captures"
    root.mkdir()
    (root / ".trash").touch()
    with pytest.raises(CaptureRefused, match=r"\.trash"):
        CaptureStore(root)


@pytest.mark.parametrize("operation", ["check_space", "stage"])
def test_existence_check_propagates_disk_error(tmp_path, monkeypatch, operation):
    store = CaptureStore(tmp_path / "captures", clock=FakeClock().wall)
    original = os.stat

    def broken(path, *args, **kwargs):
        if isinstance(path, Path) and (
            path == store.root
            if operation == "check_space"
            else path.name.startswith("c-") and path.parent == store.root
        ):
            raise PermissionError("cannot stat capture")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", broken)
    with pytest.raises(PermissionError, match="cannot stat capture"):
        if operation == "check_space":
            store.check_space(10)
        else:
            with store.stage():
                pass


def test_reload_clips_above_average_rail(tmp_path):
    from beamfind.capture_tools import WindowArgs, _info, _window

    clock = FakeClock()
    store = CaptureStore(tmp_path / "captures", clock=clock.wall)
    with store.stage() as stage:
        stage.add_channel(
            "CH1",
            b"\x7f\x01\x7e\xff",
            dtype=">i2",
            points=2,
            preamble={
                "YMULT": "1",
                "YOFF": "0",
                "YZERO": "0",
                "XZERO": "0",
                "XINCR": ".001",
            },
            settings={"rails": [-32768, 32512], "sentinel_codes": []},
            filter_hz=None,
        )
        record = publish(stage, clock)
    info = _info(store, record.id).channels["CH1"]
    assert info.summary.clipped == 1 and info.summary.sentinels == 0
    assert info.summary.max == 32511
    assert info.preview.min == [None, 32511]
    assert info.preview.max == [None, 32511]
    window = _window(
        store, WindowArgs(capture_id=record.id, channel="CH1", start_s=0, stop_s=0.001)
    )
    assert window.volts == [None, 32511]
