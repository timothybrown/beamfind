"""Leases (Task 17; Design 10): which session may write to which unit."""

import json
import logging
import math
import os
import threading

import pytest
from conftest import FakeClock

import beamfind.leases as leases_module
from beamfind.journal import public_id
from beamfind.leases import (
    AUTO_PURPOSE,
    CLAIM_PURPOSE,
    GRACE_S,
    LEASES_FILE,
    SETUP_MARKS_FILE,
    LeaseHeld,
    LeaseManager,
)

A = "tok-a-6f1c2d"
B = "tok-b-93e0aa"
START = 1_800_000_000.0  # wall time
# The automatic lease: 3 minutes after the last write (the user's, 2026-12-11; it was
# 10 until Task 31, when it began to keep the 2230 in remote mode).
AUTO_S = 180.0


@pytest.fixture
def wall() -> FakeClock:
    return FakeClock(START)


@pytest.fixture
def manager(tmp_path, wall) -> LeaseManager:
    return LeaseManager(tmp_path, clock=wall.monotonic)


def connect(manager: LeaseManager, *sessions: str) -> None:
    """Open a connection for each session, as every live caller has one."""
    for session in sessions:
        manager.connection_opened(session, f"conn-{session}")


def write(manager: LeaseManager, unit: str, session: str, label: str = "A") -> None:
    """A call that writes to ``unit``: the worker's admit, then its finished."""
    manager.claim(unit, session, label)
    manager.unclaim(unit, session, label, wrote=True)


def holder(manager: LeaseManager, unit: str, session: str = B) -> LeaseHeld | None:
    """The refusal ``session`` gets writing to ``unit``, or None if it may write."""
    try:
        manager.check_write(unit, session)
    except LeaseHeld as e:
        return e
    return None


# Automatic leases


def test_other_session_refused_during_auto_lease(manager):
    connect(manager, A, B)
    write(manager, "supply", A, "A's bring-up")
    manager.check_write("supply", A)  # its own lease doesn't stop it
    held = holder(manager, "supply")
    assert held is not None
    assert held.holder_label == "A's bring-up"
    assert held.holder_id == public_id(A)
    assert held.purpose == AUTO_PURPOSE
    assert held.until_epoch == START + AUTO_S
    assert leases_module.AUTO_MINUTES == 3.0
    with pytest.raises(LeaseHeld):
        manager.claim("supply", B, "B")
    manager.check_write("scope", B)  # another unit is free


def test_auto_lease_expires_after_3_minutes(manager, wall):
    connect(manager, A, B)
    write(manager, "supply", A)
    wall.now = START + AUTO_S - 1
    assert holder(manager, "supply") is not None
    wall.now = START + AUTO_S
    assert holder(manager, "supply") is None
    manager.claim("supply", B, "B")


def test_auto_lease_runs_from_the_last_write(manager, wall):
    connect(manager, A, B)
    write(manager, "supply", A)
    wall.now = START + 100
    write(manager, "supply", A)
    wall.now = START + 100 + AUTO_S - 1
    assert holder(manager, "supply").until_epoch == START + 100 + AUTO_S


def test_unclaim_without_a_write_sets_no_lease(manager):
    # A connected session, so a write would set the automatic lease (final review
    # F25: a session the manager doesn't know never gets one, write or not).
    connect(manager, A)
    manager.claim("supply", A, "A")
    manager.unclaim("supply", A, "A", wrote=False)
    assert holder(manager, "supply") is None
    assert manager.snapshot() == []
    # The control: the same claim with a write leaves the automatic lease.
    manager.claim("supply", A, "A")
    manager.unclaim("supply", A, "A", wrote=True)
    assert holder(manager, "supply").purpose == AUTO_PURPOSE


# Claims


def test_claim_blocks_others_until_unclaimed(manager):
    manager.claim("supply", A, "A")
    held = holder(manager, "supply")
    assert held is not None
    assert held.until_epoch is None  # while the holder's call is running
    assert held.purpose == CLAIM_PURPOSE
    with pytest.raises(LeaseHeld):
        manager.claim("supply", B, "B")
    manager.unclaim("supply", A, "A", wrote=False)
    manager.claim("supply", B, "B")


def test_claim_over_a_reservation_names_its_purpose(manager):
    connect(manager, A, B)
    manager.reserve(["supply"], A, "A", 60, "probing the 3V3 rail")
    manager.claim("supply", A, "A")
    held = holder(manager, "supply")
    assert (held.purpose, held.until_epoch) == ("probing the 3V3 rail", None)


def test_reserve_refused_while_another_session_claims(manager):
    connect(manager, A, B)
    manager.claim("supply", A, "A")
    with pytest.raises(LeaseHeld):
        manager.reserve(["supply"], B, "B", 30, "probing")
    manager.unclaim("supply", A, "A", wrote=False)
    assert holder(manager, "supply", A) is None  # B reserved nothing
    assert manager.snapshot() == []


def test_a_claim_is_kept_in_memory_only(tmp_path, manager, wall):
    manager.claim("supply", A, "A")
    assert LeaseManager(tmp_path, clock=wall.monotonic).snapshot() == []


def test_a_write_needs_a_session(manager):
    for session in (None, ""):
        with pytest.raises(ValueError, match="session"):
            manager.claim("supply", session, "start-up")
        with pytest.raises(ValueError, match="session"):
            manager.check_write("supply", session)


# Reservations


def test_touch_never_shortens_a_reservation(manager, wall):
    connect(manager, A, B)
    manager.reserve(["supply"], A, "A", 60, "bring-up")
    wall.now = START + 5 * 60
    manager.touch("supply", A, "A")
    [entry] = manager.snapshot()
    assert (entry["until_epoch"], entry["purpose"]) == (START + 3600, "bring-up")
    wall.now = START + 3599
    assert holder(manager, "supply").until_epoch == START + 3600
    wall.now = START + 3600
    assert holder(manager, "supply") is None


def test_touch_extends_a_reservation_ending_sooner(manager, wall):
    connect(manager, A, B)
    manager.reserve(["supply"], A, "A", 5, "bring-up")
    wall.now = START + 4 * 60
    manager.touch("supply", A, "A")
    held = holder(manager, "supply")
    assert (held.until_epoch, held.purpose) == (START + 4 * 60 + AUTO_S, AUTO_PURPOSE)


def test_touch_after_bye_is_ignored(manager):
    manager.connection_opened(A, "c1")
    manager.session_ended(A)
    manager.touch("supply", A, "A")
    assert manager.snapshot() == []
    assert holder(manager, "supply") is None


def test_a_call_finishing_after_bye_leaves_no_lease(manager):
    manager.connection_opened(A, "c1")
    manager.claim("supply", A, "A")
    manager.session_ended(A)
    assert holder(manager, "supply").until_epoch is None  # its call still runs
    manager.unclaim("supply", A, "A", wrote=True)
    assert holder(manager, "supply") is None
    assert manager.snapshot() == []


def test_touch_never_takes_another_sessions_unit(manager):
    connect(manager, A, B)
    write(manager, "supply", A)
    manager.touch("supply", B, "B")
    assert holder(manager, "supply").holder_id == public_id(A)


def test_reserve_all_or_none(tmp_path, manager, wall):
    connect(manager, A, B)
    write(manager, "scope", A)
    with pytest.raises(LeaseHeld):
        manager.reserve(["supply", "scope"], B, "B", 30, "capture")
    assert holder(manager, "supply", A) is None  # B got neither
    assert [e["unit"] for e in manager.snapshot()] == ["scope"]
    reloaded = LeaseManager(tmp_path, clock=wall.monotonic)
    assert [e["unit"] for e in reloaded.snapshot()] == ["scope"]


@pytest.mark.parametrize("minutes", [0, -1, math.nan, math.inf, 241, 0.99, True])
def test_reserve_rejects_bad_minutes(manager, minutes):
    with pytest.raises(ValueError):
        manager.reserve(["supply"], A, "A", minutes, "x")
    assert manager.snapshot() == []


@pytest.mark.parametrize("units", [[], ["supply", "supply"], "supply", [1]])
def test_reserve_rejects_bad_units(manager, units):
    with pytest.raises(ValueError):
        manager.reserve(units, A, "A", 30, "x")
    assert manager.snapshot() == []


def test_reserve_rejects_bad_arguments(manager):
    connect(manager, A, B)
    for minutes in (0, -1, math.nan, 241):
        with pytest.raises(ValueError):
            manager.reserve(["supply"], A, "A", minutes, "x")
    for units in ([], ["supply", "supply"]):
        with pytest.raises(ValueError):
            manager.reserve(units, A, "A", 30, "x")
    manager.reserve(["supply"], A, "A", 1, "x")
    manager.reserve(["supply"], A, "A", 240, "x")
    assert manager.snapshot()[0]["until_epoch"] == START + 240 * 60


def test_reserve_states_its_length_exactly(manager, wall):
    connect(manager, A, B)
    manager.reserve(["supply"], A, "A", 60, "long")
    manager.reserve(["supply"], A, "A", 2, "short")
    assert holder(manager, "supply").until_epoch == START + 120


def test_release_frees_only_the_sessions_own_units(manager):
    connect(manager, A, B)
    manager.reserve(["supply"], A, "A", 60, "x")
    manager.reserve(["scope"], B, "B", 60, "y")
    manager.release(["supply", "scope", "afg"], B)
    assert holder(manager, "supply") is not None
    assert holder(manager, "scope", A) is None
    manager.release(["supply"], A)
    assert holder(manager, "supply") is None


# Connections and grace


def test_holder_keeps_lease_within_grace(manager, wall):
    manager.connection_opened(A, "c1")
    manager.reserve(["supply"], A, "A", 60, "bring-up")
    manager.connection_closed(A, "c1")
    wall.now = START + 299
    assert holder(manager, "supply").until_epoch == START + 300
    wall.now = START + 300
    assert holder(manager, "supply") is None


def test_reconnecting_within_grace_keeps_the_lease(manager, wall):
    manager.connection_opened(A, "c1")
    manager.reserve(["supply"], A, "A", 60, "bring-up")
    manager.connection_closed(A, "c1")
    wall.now = START + 200
    manager.connection_opened(A, "c2")
    wall.now = START + 3599
    assert holder(manager, "supply").until_epoch == START + 3600


def test_reconnecting_after_grace_doesnt_revive_the_lease(manager, wall):
    manager.connection_opened(A, "c1")
    manager.reserve(["supply"], A, "A", 60, "bring-up")
    manager.connection_closed(A, "c1")
    wall.now = START + 301
    manager.connection_opened(A, "c2")
    assert holder(manager, "supply") is None
    assert manager.snapshot() == []


def test_grace_starts_at_the_last_close(manager, wall):
    manager.connection_opened(A, "c1")
    manager.connection_opened(A, "c2")
    manager.reserve(["supply"], A, "A", 60, "bring-up")
    manager.connection_closed(A, "c1")
    wall.now = START + 400
    assert holder(manager, "supply").until_epoch == START + 3600  # no grace yet
    manager.connection_closed(A, "c2")
    wall.now = START + 699
    assert holder(manager, "supply").until_epoch == START + 700
    wall.now = START + 700
    assert holder(manager, "supply") is None


def test_stale_close_after_resume_is_ignored(manager, wall):
    manager.connection_opened(A, "c1")
    manager.reserve(["supply"], A, "A", 60, "bring-up")
    manager.connection_closed(A, "c1")  # grace starts
    wall.now = START + 100
    manager.connection_opened(A, "c2")  # resumed: grace ends
    manager.connection_closed(A, "c1")  # stale: c1 isn't open
    wall.now = START + 1000
    assert holder(manager, "supply").until_epoch == START + 3600
    assert manager.has_open_connection(A)


def test_a_repeated_close_doesnt_restart_the_grace(manager, wall):
    manager.connection_opened(A, "c1")
    manager.reserve(["supply"], A, "A", 60, "bring-up")
    manager.connection_closed(A, "c1")
    wall.now = START + 200
    manager.connection_closed(A, "c1")
    assert holder(manager, "supply").until_epoch == START + 300


def test_a_close_from_before_a_restart_doesnt_restart_the_grace(
    tmp_path, manager, wall
):
    manager.connection_opened(A, "c1")
    manager.reserve(["supply"], A, "A", 60, "bring-up")
    again = LeaseManager(tmp_path, clock=wall.monotonic)  # grace from START
    wall.now = START + 200
    again.connection_closed(A, "c1")
    assert holder(again, "supply").until_epoch == START + 300


def test_close_of_the_old_connection_after_a_new_one_opened_is_ignored(manager, wall):
    manager.connection_opened(A, "c1")
    manager.reserve(["supply"], A, "A", 60, "bring-up")
    manager.connection_opened(A, "c2")  # the bridge reconnected first
    manager.connection_closed(A, "c1")
    wall.now = START + 1000
    assert holder(manager, "supply").until_epoch == START + 3600


def test_has_open_connection(manager):
    assert not manager.has_open_connection(A)
    manager.connection_opened(A, "c1")
    manager.connection_opened(A, "c2")
    assert manager.has_open_connection(A)
    manager.connection_closed(A, "c1")
    assert manager.has_open_connection(A)
    manager.connection_closed(A, "c2")
    assert not manager.has_open_connection(A)
    assert not manager.has_open_connection(B)


def test_bye_releases_at_once(tmp_path, manager, wall):
    manager.connection_opened(A, "c1")
    manager.reserve(["supply", "scope"], A, "A", 60, "bring-up")
    write(manager, "afg", A)
    manager.session_ended(A)
    for unit in ("supply", "scope", "afg"):
        assert holder(manager, unit) is None
    assert manager.snapshot() == []
    assert not manager.has_open_connection(A)
    assert LeaseManager(tmp_path, clock=wall.monotonic).snapshot() == []


def test_bye_leaves_other_sessions_alone(manager):
    manager.connection_opened(A, "c1")
    manager.connection_opened(B, "c2")
    manager.reserve(["supply"], A, "A", 60, "x")
    manager.session_ended(B)
    assert holder(manager, "supply").holder_id == public_id(A)
    assert manager.has_open_connection(A)


def test_reserve_after_bye_is_refused(manager):
    manager.connection_opened(A, "c1")
    manager.session_ended(A)
    with pytest.raises(ValueError, match="goodbye"):
        manager.reserve(["supply"], A, "A", 30, "x")
    assert manager.snapshot() == []


def test_a_new_connection_after_bye_starts_afresh(manager):
    manager.connection_opened(A, "c1")
    manager.session_ended(A)
    manager.connection_opened(A, "c2")
    write(manager, "supply", A)
    assert holder(manager, "supply").holder_id == public_id(A)


# Restarts


def test_lease_survives_restart_and_grace_restarts_at_load(tmp_path, manager, wall):
    manager.connection_opened(A, "c1")
    manager.reserve(["supply"], A, "A", 60, "bring-up")
    wall.now = START + 100
    again = LeaseManager(tmp_path, clock=wall.monotonic)
    held = holder(again, "supply")
    assert held is not None
    assert (held.holder_id, held.purpose) == (public_id(A), "bring-up")
    assert held.until_epoch == START + 100 + 300  # grace from the load
    assert not again.has_open_connection(A)
    wall.now = START + 399
    assert holder(again, "supply") is not None
    wall.now = START + 400
    assert holder(again, "supply") is None


def test_auto_lease_survives_restart(tmp_path, manager, wall):
    connect(manager, A, B)
    write(manager, "supply", A)
    wall.now = START + 100
    again = LeaseManager(tmp_path, clock=wall.monotonic)
    # Its expiry comes before the grace from the load (START + 400).
    assert holder(again, "supply").until_epoch == START + AUTO_S


def test_reconnecting_after_restart_keeps_the_lease(tmp_path, manager, wall):
    manager.connection_opened(A, "c1")
    manager.reserve(["supply"], A, "A", 60, "bring-up")
    again = LeaseManager(tmp_path, clock=wall.monotonic)
    wall.now = START + 100
    again.connection_opened(A, "c9")
    wall.now = START + 3599
    assert holder(again, "supply").until_epoch == START + 3600


def test_restart_never_extends_a_grace_already_running(tmp_path, manager, wall):
    manager.connection_opened(A, "c1")
    manager.reserve(["supply"], A, "A", 60, "bring-up")
    manager.connection_closed(A, "c1")  # grace from START
    wall.now = START + 100
    again = LeaseManager(tmp_path, clock=wall.monotonic)
    assert holder(again, "supply").until_epoch == START + 300
    wall.now = START + 300
    assert holder(again, "supply") is None


def test_restart_never_revives_a_lease_whose_grace_ran_out(tmp_path, manager, wall):
    manager.connection_opened(A, "c1")
    manager.reserve(["supply"], A, "A", 60, "bring-up")
    manager.connection_closed(A, "c1")
    wall.now = START + 400  # nothing changed since the grace ran out
    again = LeaseManager(tmp_path, clock=wall.monotonic)
    assert holder(again, "supply") is None
    assert again.snapshot() == []


def test_restart_loops_dont_extend_the_grace(tmp_path, manager, wall):
    manager.connection_opened(A, "c1")
    manager.reserve(["supply"], A, "A", 60, "bring-up")
    wall.now = START + 100
    LeaseManager(tmp_path, clock=wall.monotonic)  # grace from START + 100
    wall.now = START + 250
    again = LeaseManager(tmp_path, clock=wall.monotonic)
    assert holder(again, "supply").until_epoch == START + 400


def test_expired_leases_are_dropped_at_load(tmp_path, manager, wall):
    write(manager, "supply", A)
    wall.now = START + 600
    assert LeaseManager(tmp_path, clock=wall.monotonic).snapshot() == []


# The file


def test_lease_file_is_synced_then_renamed(tmp_path, manager, monkeypatch):
    connect(manager, A, B)
    calls = []
    real_fsync, real_replace = leases_module.os.fsync, leases_module.os.replace

    def fsync(fd):
        calls.append("fsync")
        real_fsync(fd)

    def replace(src, dst):
        calls.append(("replace", str(src), str(dst)))
        real_replace(src, dst)

    monkeypatch.setattr(leases_module.os, "fsync", fsync)
    monkeypatch.setattr(leases_module.os, "replace", replace)
    write(manager, "supply", A)
    final = tmp_path / LEASES_FILE
    assert calls[0] == "fsync"  # the temporary file, before the rename
    assert calls[1][0] == "replace" and calls[1][2] == str(final)
    assert calls[1][1] != str(final)
    assert calls[2:] == ["fsync"]  # the directory, so the rename is durable
    assert sorted(p.name for p in tmp_path.iterdir()) == [LEASES_FILE]
    assert final.stat().st_mode & 0o077 == 0


def test_reserve_that_cant_be_saved_changes_nothing(tmp_path, manager, monkeypatch):
    connect(manager, A, B)

    def fail(src, dst):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(leases_module.os, "replace", fail)
    with pytest.raises(OSError):
        manager.reserve(["supply"], A, "A", 60, "x")
    assert holder(manager, "supply") is None
    assert manager.snapshot() == []


def test_reserve_whose_directory_sync_fails_is_kept(
    tmp_path, manager, wall, monkeypatch, caplog
):
    connect(manager, A, B)
    real_fsync = leases_module.os.fsync
    synced = []

    def fsync(fd):
        synced.append(fd)
        if len(synced) == 2:  # the directory's, after the rename
            raise OSError(5, "Input/output error")
        real_fsync(fd)

    monkeypatch.setattr(leases_module.os, "fsync", fsync)
    with caplog.at_level(logging.ERROR, logger="beamfind.leases"):
        manager.reserve(["supply"], A, "A", 60, "x")
    assert holder(manager, "supply") is not None  # memory and the file agree
    assert holder(LeaseManager(tmp_path, clock=wall.monotonic), "supply") is not None
    assert "Input/output error" in caplog.text


def test_a_write_that_cant_be_saved_still_holds_the_unit(manager, monkeypatch, caplog):
    connect(manager, A, B)

    def fail(src, dst):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(leases_module.os, "replace", fail)
    with caplog.at_level(logging.ERROR, logger="beamfind.leases"):
        write(manager, "supply", A)  # the worker's finished mustn't fail
    assert holder(manager, "supply") is not None
    assert "No space left" in caplog.text


@pytest.mark.parametrize(
    "content",
    [
        b"{not json",
        b"\xff\xfe\xfd",
        b"[]",
        b'{"version": 3, "leases": {}}',
        b'{"version": 1, "leases": []}',
        b'{"version": 1, "leases": {}, "disconnected": []}',
        b'{"version": 2, "leases": {}, "taken_back": []}',
        # R73 (M3): a version 1 file with a malformed takeovers entry, and a version
        # that is a bool or a float, are set aside too, not a start-up crash.
        b'{"version": 1, "leases": {}, "taken_back": 7}',
        b'{"version": true, "leases": {}}',
        b'{"version": 1.0, "leases": {}}',
        b"[" * 100_000,
    ],
)
def test_unreadable_file_is_set_aside(tmp_path, wall, caplog, content):
    (tmp_path / LEASES_FILE).write_bytes(content)
    with caplog.at_level(logging.ERROR, logger="beamfind.leases"):
        manager = LeaseManager(tmp_path, clock=wall.monotonic)
    assert manager.snapshot() == []
    assert (tmp_path / (LEASES_FILE + ".bad")).read_bytes() == content
    assert LEASES_FILE in caplog.text
    # Final review F14 (backlog 3): it says why, so the App takes every unit back.
    assert isinstance(manager.set_aside, str) and manager.set_aside
    connect(manager, A)
    write(manager, "supply", A)
    again = LeaseManager(tmp_path, clock=wall.monotonic)
    assert again.snapshot() != []
    assert again.set_aside is None


def test_a_file_that_cant_be_read_is_set_aside_too(tmp_path, wall, caplog):
    """F14: a lease file the service can't read (here a directory, which reading
    refuses) is set aside as an unusable one is, with why, rather than left for the
    next save to overwrite."""
    (tmp_path / LEASES_FILE).mkdir()
    with caplog.at_level(logging.ERROR, logger="beamfind.leases"):
        manager = LeaseManager(tmp_path, clock=wall.monotonic)
    assert manager.snapshot() == []
    assert "couldn't be read" in manager.set_aside
    assert (tmp_path / (LEASES_FILE + ".bad")).is_dir()
    assert not (tmp_path / LEASES_FILE).exists()
    assert LEASES_FILE in caplog.text


def test_no_file_and_a_good_one_are_not_set_aside(tmp_path, wall):
    manager = LeaseManager(tmp_path, clock=wall.monotonic)
    assert manager.set_aside is None
    manager.take_back("supply", "found local")
    assert LeaseManager(tmp_path, clock=wall.monotonic).set_aside is None


def test_bad_entries_are_skipped(tmp_path, manager, wall, caplog):
    connect(manager, A, B)
    manager.reserve(["supply", "scope"], A, "A", 60, "x")
    path = tmp_path / LEASES_FILE
    data = json.loads(path.read_text())
    data["leases"]["scope"]["expires_epoch"] = "soon"
    path.write_text(json.dumps(data))
    with caplog.at_level(logging.WARNING, logger="beamfind.leases"):
        again = LeaseManager(tmp_path, clock=wall.monotonic)
    assert [e["unit"] for e in again.snapshot()] == ["supply"]
    assert "scope" in caplog.text


@pytest.mark.parametrize("field", ["label", "purpose"])
def test_entries_with_text_that_cant_be_written_are_skipped(
    tmp_path, manager, wall, caplog, field
):
    """Review round 1 (Task 21): the file's JSON may hold a lone surrogate, which
    json.loads accepts; a label or purpose like that would break every reply that
    shows it, bench_status's included, so its entry is skipped."""
    connect(manager, A, B)
    manager.reserve(["supply", "scope"], A, "A", 60, "x")
    path = tmp_path / LEASES_FILE
    data = json.loads(path.read_text())
    data["leases"]["scope"][field] = "a\ud800b"
    path.write_text(json.dumps(data))
    with caplog.at_level(logging.WARNING, logger="beamfind.leases"):
        again = LeaseManager(tmp_path, clock=wall.monotonic)
    assert [e["unit"] for e in again.snapshot()] == ["supply"]
    assert "scope" in caplog.text


def lease_file(path, leases: dict, disconnected: dict | None = None) -> None:
    """Write a lease file by hand; numbers may be ints too large for a float."""
    entries = ", ".join(
        f'"{unit}": {{"holder": "{key}", "holder_id": "{key[:12]}", "label": "L",'
        f' "purpose": "P", "expires_epoch": {expires}}}'
        for unit, (key, expires) in leases.items()
    )
    stamps = ", ".join(f'"{k}": {v}' for k, v in (disconnected or {}).items())
    (path / LEASES_FILE).write_text(
        f'{{"version": 1, "leases": {{{entries}}}, "disconnected": {{{stamps}}}}}'
    )


def test_huge_numbers_in_the_file_skip_only_their_entry(tmp_path, wall, caplog):
    huge = "1" + "0" * 400
    key_a, key_b = leases_module._key(A), leases_module._key(B)
    lease_file(
        tmp_path,
        {
            "supply": (key_a, START + 600),
            "scope": (key_a, huge),
            "afg": (key_b, START + 600),
        },
        {key_b: huge},
    )
    with caplog.at_level(logging.WARNING, logger="beamfind.leases"):
        manager = LeaseManager(tmp_path, clock=wall.monotonic)
    assert [e["unit"] for e in manager.snapshot()] == ["afg", "supply"]
    assert "scope" in caplog.text
    # An unusable disconnection time counts the holder as disconnected from the load.
    assert holder(manager, "afg", A).until_epoch == START + 300


def test_expiries_too_far_ahead_are_clamped_at_load(tmp_path, wall, caplog):
    key = leases_module._key(A)
    lease_file(
        tmp_path,
        {
            "supply": (key, START + 240 * 60),
            "scope": (key, START + 240 * 60 + 1),
            "afg": (key, START + 10 * 365 * 86400),
        },
    )
    with caplog.at_level(logging.WARNING, logger="beamfind.leases"):
        manager = LeaseManager(tmp_path, clock=wall.monotonic)
    manager.connection_opened(A, "c9")  # back, so only each expiry bounds it
    until = {e["unit"]: e["until_epoch"] for e in manager.snapshot()}
    assert until == dict.fromkeys(("afg", "scope", "supply"), START + 240 * 60)
    assert "scope" in caplog.text and "afg" in caplog.text
    assert "supply" not in caplog.text
    saved = json.loads((tmp_path / LEASES_FILE).read_text())["leases"]
    assert {u: e["expires_epoch"] for u, e in saved.items()} == until


@pytest.mark.parametrize("behind", [1, 3600])
def test_a_clock_step_back_keeps_a_long_reservation(tmp_path, manager, wall, behind):
    connect(manager, A)
    manager.reserve(["supply"], A, "A", 240, "bring-up")
    wall.now = START - behind  # the wall clock stepped back before the restart
    again = LeaseManager(tmp_path, clock=wall.monotonic)
    assert holder(again, "supply") is not None
    again.connection_opened(A, "c9")
    held = holder(again, "supply")
    assert (held.until_epoch, held.purpose) == (START - behind + 240 * 60, "bring-up")


@pytest.mark.parametrize("ending", ["goodbye", "disconnection"])
@pytest.mark.parametrize("path", ["touch", "write", "reserve"])
def test_a_forgotten_session_gains_no_lease(manager, wall, ending, path):
    manager.connection_opened(B, "c")
    if ending == "goodbye":
        manager.session_ended(B)
    else:
        manager.connection_closed(B, "c")
    wall.now = START + 301
    manager.connection_opened("tok-other", "c")  # a change tidies: B is forgotten
    assert leases_module._key(B) not in manager._sessions
    if path == "touch":
        manager.touch("supply", B, "B")
    elif path == "write":
        write(manager, "supply", B, "B")  # a late write gets no fresh lease
    else:
        with pytest.raises(ValueError, match="goodbye|connection"):
            manager.reserve(["supply"], B, "B", 60, "x")
    assert holder(manager, "supply", A) is None
    assert manager.snapshot() == []


@pytest.mark.parametrize("path", ["touch", "write", "reserve"])
def test_a_session_that_never_connected_gains_no_lease(manager, path):
    if path == "touch":
        manager.touch("supply", B, "B")
    elif path == "write":
        write(manager, "supply", B, "B")
    else:
        with pytest.raises(ValueError, match="connection"):
            manager.reserve(["supply"], B, "B", 60, "x")
    assert holder(manager, "supply", A) is None
    assert manager.snapshot() == []


def test_a_new_session_that_connects_gains_leases(manager):
    manager.connection_opened("tok-new", "c1")
    write(manager, "supply", "tok-new", "new")
    manager.reserve(["scope"], "tok-new", "new", 30, "x")
    assert holder(manager, "supply", A).holder_id == public_id("tok-new")
    assert holder(manager, "scope", A).holder_id == public_id("tok-new")


def test_a_write_ending_within_the_grace_holds_the_unit(manager, wall):
    """A call that commits, then loses its connection (Task 21): its write still
    leases the unit to the closed session, until the grace ends."""
    manager.connection_opened(B, "c")
    manager.claim("supply", B, "B")
    manager.connection_closed(B, "c")  # grace from START
    wall.now = START + 200  # the automatic lease would outlast the grace
    manager.connection_opened("tok-other", "c")  # a change tidies
    manager.unclaim("supply", B, "B", wrote=True)
    held = holder(manager, "supply", A)
    assert (held.holder_id, held.until_epoch) == (public_id(B), START + 300)


def test_a_session_within_its_grace_can_still_reserve(manager, wall):
    manager.connection_opened(B, "c")
    manager.connection_closed(B, "c")  # no lease, but its grace runs from START
    wall.now = START + 100
    manager.reserve(["supply"], B, "B", 60, "x")
    assert holder(manager, "supply", A).until_epoch == START + 300
    manager.connection_opened(B, "c2")  # back within the grace
    assert holder(manager, "supply", A).until_epoch == START + 100 + 3600


def test_a_write_ending_after_the_grace_gets_no_fresh_lease(manager, wall):
    manager.connection_opened(B, "c")
    manager.claim("supply", B, "B")
    manager.connection_closed(B, "c")  # grace from START
    for n in range(50):  # others come and go
        wall.now += 10
        manager.connection_opened(f"tok-churn-{n}", "c")
        manager.connection_closed(f"tok-churn-{n}", "c")
    manager.unclaim("supply", B, "B", wrote=True)  # at START + 500
    assert holder(manager, "supply", A) is None


@pytest.mark.parametrize(
    "until",
    [1e17, -1e17, math.inf, math.nan, 10**400],
    ids=["1e17", "-1e17", "inf", "nan", "400 digits"],
)
def test_lease_held_text_survives_any_time(until):
    text = str(LeaseHeld("supply", "A", "abc", "bring-up", until))
    assert text.startswith("supply is held by A (abc) until ")
    assert text.endswith("purpose: bring-up")


def test_short_lived_sessions_dont_accumulate(manager, wall):
    for n in range(1000):
        token = f"tok-short-{n}"
        manager.connection_opened(token, "c")
        if n % 10 == 0:
            write(manager, f"unit{n % 3}", token)
            manager.release([f"unit{n % 3}"], token)
        manager.connection_closed(token, "c")
        wall.now += 1
    wall.now += 300
    manager.connection_opened(A, "c1")  # any change tidies up
    assert len(manager._sessions) == 1
    assert manager.has_open_connection(A)


def test_tidying_keeps_what_a_lease_or_a_goodbye_needs(manager, wall):
    manager.connection_opened(A, "c1")
    manager.reserve(["supply"], A, "A", 60, "bring-up")
    manager.connection_closed(A, "c1")  # A's grace runs from START
    manager.connection_opened(B, "c2")
    manager.session_ended(B)
    for n in range(100):  # others come and go during the grace
        manager.connection_opened(f"tok-churn-{n}", "c")
        manager.connection_closed(f"tok-churn-{n}", "c")
        wall.now += 2
    with pytest.raises(ValueError, match="goodbye"):
        manager.reserve(["scope"], B, "B", 30, "x")  # B's goodbye is remembered
    assert holder(manager, "supply").until_epoch == START + 300
    manager.claim("afg", B, "B")  # a call of B's still running
    wall.now = START + 301
    manager.connection_opened("tok-late", "c")
    assert holder(manager, "supply") is None
    manager.unclaim("afg", B, "B", wrote=True)  # sets no lease after the goodbye
    assert holder(manager, "afg", A) is None
    assert manager.snapshot() == []
    wall.now = START + 1000  # every grace has run out
    manager.connection_opened("tok-later", "c")
    assert set(manager._sessions) == {
        leases_module._key("tok-late"),
        leases_module._key("tok-later"),
    }


def test_calls_from_threads(tmp_path, wall):
    manager = LeaseManager(tmp_path, clock=wall.monotonic)
    sessions = [f"tok-thread-{i}" for i in range(8)]
    errors: list[BaseException] = []
    barrier = threading.Barrier(len(sessions))

    def run(i: int) -> None:
        me, unit = sessions[i], f"unit{i}"
        other = f"unit{(i + 1) % len(sessions)}"
        try:
            barrier.wait()
            for n in range(50):
                manager.connection_opened(me, f"c{i}-{n}")
                manager.claim(unit, me, f"session {i}")
                manager.unclaim(unit, me, f"session {i}", wrote=True)
                manager.touch(unit, me, f"session {i}")
                manager.check_write(unit, me)
                try:
                    manager.check_write(other, me)
                except LeaseHeld:
                    pass
                manager.snapshot()
                manager.connection_closed(me, f"c{i}-{n}")
                manager.connection_opened(me, f"d{i}-{n}")
        except BaseException as e:  # noqa: BLE001 - reported below
            errors.append(e)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(sessions))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    expected = {f"unit{i}": public_id(s) for i, s in enumerate(sessions)}
    snapshot = {e["unit"]: e["holder_id"] for e in manager.snapshot()}
    assert snapshot == expected
    json.loads((tmp_path / LEASES_FILE).read_text())  # whole, not torn
    reloaded = LeaseManager(tmp_path, clock=wall.monotonic)
    assert {e["unit"]: e["holder_id"] for e in reloaded.snapshot()} == expected
    assert sorted(p.name for p in tmp_path.iterdir()) == [LEASES_FILE]


# What is shown


def test_snapshot_has_no_token(tmp_path, manager):
    token = "secret-token-5d2c90b1"
    manager.connection_opened(token, "c1")
    write(manager, "supply", token, "bring-up")
    manager.claim("scope", token, "bring-up")
    snapshot = manager.snapshot()
    assert token not in json.dumps(snapshot)
    assert {e["holder_id"] for e in snapshot} == {public_id(token)}
    assert token not in (tmp_path / LEASES_FILE).read_text()
    held = holder(manager, "supply")
    assert token not in str(held) and token not in repr(vars(held))


def test_snapshot_fields(manager):
    connect(manager, A, B)
    manager.reserve(["supply"], A, "A", 60, "bring-up")
    manager.claim("supply", A, "A")
    manager.claim("scope", B, "B")
    assert manager.snapshot() == [
        {
            "unit": "scope",
            "holder_id": public_id(B),
            "label": "B",
            "purpose": CLAIM_PURPOSE,
            "until_epoch": None,
            "running": True,
        },
        {
            "unit": "supply",
            "holder_id": public_id(A),
            "label": "A",
            "purpose": "bring-up",
            "until_epoch": START + 3600,
            "running": True,
        },
    ]


def test_try_snapshot_never_waits_for_the_lock(manager):
    """For the daemon's idle check on the event loop (Task 22): the snapshot, or
    None at once while another thread holds the lock (saving the leases, say)."""
    connect(manager, A)
    manager.reserve(["supply"], A, "A", 60, "bring-up")
    assert manager.try_snapshot() == manager.snapshot()
    held, done = threading.Event(), threading.Event()

    def hold() -> None:
        with manager._lock:
            held.set()
            done.wait(10)

    holder_thread = threading.Thread(target=hold)
    holder_thread.start()
    try:
        assert held.wait(10)
        assert manager.try_snapshot() is None
    finally:
        done.set()
        holder_thread.join(10)
    assert manager.try_snapshot() == manager.snapshot()  # and it let the lock go


def test_lease_held_says_who_why_and_until_when(manager):
    connect(manager, A, B)
    manager.reserve(["supply"], A, "board bring-up", 60, "probing the 3V3 rail")
    text = str(holder(manager, "supply"))
    assert "supply" in text and "board bring-up" in text
    assert public_id(A) in text and "probing the 3V3 rail" in text
    manager.claim("scope", A, "board bring-up")
    assert "call" in str(holder(manager, "scope"))


def test_is_held_by_any_lease_or_claim(manager, wall):
    assert not manager.is_held("supply")
    manager.claim("supply", A, "A")
    assert manager.is_held("supply")
    manager.unclaim("supply", A, "A", wrote=False)
    assert not manager.is_held("supply")
    connect(manager, A)
    manager.reserve(["supply"], A, "A", 1, "probing")
    assert manager.is_held("supply")
    wall.sleep(61)
    assert not manager.is_held("supply")


def test_holds_lease_ignores_claims(manager, wall):
    """Task 8: a running call's claim is no lease, so it never counts."""
    connect(manager, A)
    manager.claim("supply", A, "A")
    assert manager.is_held("supply")
    assert not manager.holds_lease("supply", A)
    manager.unclaim("supply", A, "A", wrote=False)  # nothing written: no lease
    assert not manager.holds_lease("supply", A)
    # A claim over the session's own reservation: the reservation counts.
    manager.reserve(["supply"], A, "A", 1, "probing")
    manager.claim("supply", A, "A")
    assert manager.holds_lease("supply", A)
    wall.sleep(61)  # the reservation ends while the call runs
    assert manager.is_held("supply") and not manager.holds_lease("supply", A)


def test_holds_lease_matches_a_claim_made_with_the_same_token(manager, wall):
    """Task 8: the raw token ``claim`` took (as ``Authority.session`` carries it),
    hashed the same way, finds the lease its write left, and only that session's."""
    connect(manager, A, B)
    write(manager, "supply", A)  # claim, write, unclaim: the automatic lease
    assert manager.holds_lease("supply", A)
    assert not manager.holds_lease("supply", B)
    assert not manager.holds_lease("scope", A)
    # The token's hash, as the lease file keeps it, isn't the session's token.
    assert not manager.holds_lease("supply", leases_module._key(A))
    with pytest.raises(ValueError, match="token"):
        manager.holds_lease("supply", "")
    wall.sleep(AUTO_S)  # the automatic lease ends
    assert not manager.holds_lease("supply", A)
    manager.reserve(["supply"], B, "B", 10, "probing")
    assert manager.holds_lease("supply", B) and not manager.holds_lease("supply", A)


def test_lease_epoch_counts_new_leases_including_reservations(manager, wall):
    """Task 8: a claim or a reservation that starts while the unit has no live
    lease starts a new lease, and the epoch counts them, unit by unit; a claim or a
    reservation inside a live lease keeps its number."""
    connect(manager, A, B)
    assert manager.lease_epoch("supply") == 0
    manager.claim("supply", A, "A")  # nothing live: a new lease begins
    assert manager.lease_epoch("supply") == 1
    manager.unclaim("supply", A, "A", wrote=True)  # its automatic lease
    write(manager, "supply", A)  # inside that lease
    assert manager.lease_epoch("supply") == 1
    with pytest.raises(LeaseHeld):
        manager.claim("supply", B, "B")  # refused: it starts nothing
    with pytest.raises(LeaseHeld):
        manager.reserve(["supply"], B, "B", 10, "probing")
    assert manager.lease_epoch("supply") == 1
    wall.sleep(AUTO_S)  # it ends
    manager.claim("supply", A, "A")
    assert manager.lease_epoch("supply") == 2
    manager.unclaim("supply", A, "A", wrote=False)  # no write: no lease follows
    manager.claim("supply", A, "A")
    assert manager.lease_epoch("supply") == 3
    manager.unclaim("supply", A, "A", wrote=False)
    # A reservation is a new lease too; inside it, claims and a longer reservation
    # keep its number, and a unit with no lease of its own counts apart.
    manager.reserve(["supply", "scope"], A, "A", 10, "probing")
    assert (manager.lease_epoch("supply"), manager.lease_epoch("scope")) == (4, 1)
    write(manager, "supply", A)
    manager.reserve(["supply"], A, "A", 30, "probing longer")
    assert manager.lease_epoch("supply") == 4
    manager.release(["supply"], A)
    manager.reserve(["supply"], B, "B", 10, "logging")
    assert manager.lease_epoch("supply") == 5
    assert manager.lease_epoch("dmm") == 0


@pytest.mark.parametrize("ending", ["expiry", "release", "grace"])
def test_a_lease_ending_during_a_call_leaves_its_automatic_lease_a_new_epoch(
    manager, wall, ending
):
    """Task 8, Sol's review: a call that starts inside a live lease keeps that
    lease's number, but if the lease ends while the call runs (it expires, is
    released, or its holder's grace runs out), the automatic lease the call's write
    leaves is a lease of its own, and gets a number no earlier lease had, though the
    claim kept the unit from other sessions throughout."""
    connect(manager, A, B)
    minutes = 10 if ending == "grace" else 1
    manager.reserve(["scope"], A, "A", minutes, "capturing")
    reserved = manager.lease_epoch("scope")
    manager.claim("scope", A, "A")
    assert manager.lease_epoch("scope") == reserved  # inside the reservation
    if ending == "expiry":
        wall.sleep(60)
    elif ending == "release":
        manager.release(["scope"], A)
    else:
        manager.connection_closed(A, f"conn-{A}")
        assert manager.holds_lease("scope", A)
        wall.sleep(GRACE_S)
        assert not manager.holds_lease("scope", A)
        manager.connection_opened(A, "returning")
    assert not manager.holds_lease("scope", A)
    with pytest.raises(LeaseHeld):
        manager.claim("scope", B, "B")  # the claim still holds the unit
    manager.unclaim("scope", A, "A", wrote=True)
    assert manager.holds_lease("scope", A)
    assert manager.lease_epoch("scope") == reserved + 1


def test_a_claims_own_epoch_numbers_only_the_first_lease_after_it(manager, wall):
    """Task 8: a claim that starts with no live lease takes the next number at once,
    for the lease that follows it, so a save made during its call covers that
    lease: the automatic lease its write leaves, or a reservation its session makes
    while it runs. Once a lease has used the number, a later one gets a new one."""
    connect(manager, A, B)
    manager.claim("supply", A, "A")
    assert manager.lease_epoch("supply") == 1
    manager.reserve(["supply"], A, "A", 10, "probing")  # the lease that follows
    assert manager.lease_epoch("supply") == 1
    manager.unclaim("supply", A, "A", wrote=True)  # inside it: the same lease
    assert manager.holds_lease("supply", A)
    assert manager.lease_epoch("supply") == 1
    manager.release(["supply"], A)
    manager.claim("supply", A, "A")
    assert manager.lease_epoch("supply") == 2
    manager.reserve(["supply"], A, "A", 10, "probing")  # takes the claim's 2
    manager.release(["supply"], A)  # and ends while the call runs
    manager.unclaim("supply", A, "A", wrote=True)
    assert manager.holds_lease("supply", A)
    assert manager.lease_epoch("supply") == 3
    # The public touch numbers a lease it begins, and keeps a live one's.
    wall.sleep(AUTO_S)
    manager.touch("supply", A, "A")
    assert manager.lease_epoch("supply") == 4
    manager.touch("supply", A, "A")
    assert manager.lease_epoch("supply") == 4


def test_a_reserve_that_cant_be_saved_leaves_the_epoch(manager, monkeypatch):
    """Task 8: a reservation that isn't saved isn't made, so it numbers nothing, and
    a running claim's number is still there for the lease its write leaves."""
    connect(manager, A, B)

    def fail(src, dst):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patched:
        patched.setattr(leases_module.os, "replace", fail)
        with pytest.raises(OSError):
            manager.reserve(["supply"], A, "A", 60, "x")
        assert manager.lease_epoch("supply") == 0
        manager.claim("supply", A, "A")
        assert manager.lease_epoch("supply") == 1
        with pytest.raises(OSError):
            manager.reserve(["supply"], A, "A", 60, "x")
        assert manager.lease_epoch("supply") == 1
    manager.unclaim("supply", A, "A", wrote=True)
    assert manager.holds_lease("supply", A)
    assert manager.lease_epoch("supply") == 1


@pytest.mark.parametrize("claimed", [False, True])
def test_the_file_a_reservation_leaves_holds_its_own_number(
    manager, tmp_path, wall, claimed
):
    """Task 16, round 2: reserve numbers a lease it begins before it saves, so
    the file as reserve leaves it (all a sudden stop would keep) never gives the
    new reservation the number of the lease before, whose setup was kept. With
    its session's call running, the reservation takes the claim's number."""
    connect(manager, A)
    manager.reserve(["scope"], A, "A", 10, "first")
    manager.mark_setup_kept("scope", manager.lease_epoch("scope"))
    manager.release(["scope"], A)
    if claimed:
        manager.claim("scope", A, "A")
    manager.reserve(["scope"], A, "A", 10, "second")
    epoch = manager.lease_epoch("scope")
    assert epoch != manager.setup_kept("scope")
    data = json.loads((tmp_path / LEASES_FILE).read_text())
    assert data["epochs"]["scope"] == epoch
    reloaded = LeaseManager(tmp_path, clock=wall.monotonic)
    assert reloaded.lease_epoch("scope") == epoch
    assert reloaded.setup_kept("scope") != epoch


def test_take_back_ends_every_lease_and_survives_a_restart(manager, tmp_path, wall):
    connect(manager, A, B)
    manager.reserve(["supply"], A, "A", 10, "probing")
    manager.reserve(["dmm"], B, "B", 10, "logging")
    assert manager.take_back("supply", "found local") == [
        {"holder_id": public_id(A), "label": "A", "purpose": "probing"}
    ]
    assert [entry["unit"] for entry in manager.snapshot()] == ["dmm"]
    assert manager.taken_back("supply") == {
        "since_epoch": START,
        "detail": "found local",
    }
    wall.sleep(1)
    assert manager.take_back("supply", "found local again") == []
    record = manager.taken_back("supply")
    assert record["since_epoch"] == START
    assert LeaseManager(tmp_path, clock=wall.monotonic).taken_back_snapshot() == {
        "supply": record
    }
    contents = (tmp_path / LEASES_FILE).read_text()
    assert json.loads(contents)["version"] == 2
    assert A not in contents and B not in contents


def test_reserve_refused_while_taken_back(manager):
    connect(manager, A)
    manager.take_back("supply", "found local")
    with pytest.raises(leases_module.TakenBack, match="supply.*bench_reclaim") as error:
        manager.reserve(["dmm", "supply"], A, "A", 10, "probing")
    assert error.value.units == ["supply"]
    assert manager.snapshot() == []


def test_takeover_leaves_claims_and_sets_no_automatic_lease(manager):
    connect(manager, A, B)
    manager.claim("supply", A, "A")
    manager.take_back("supply", "found local")
    assert manager.is_held("supply")
    assert manager.snapshot()[0]["purpose"] == CLAIM_PURPOSE
    manager.unclaim("supply", A, "A", wrote=True)
    manager.check_write("supply", B)
    manager.claim("supply", B, "B")
    manager.unclaim("supply", B, "B", wrote=True)
    manager.touch("supply", A, "A")
    assert manager.snapshot() == []


def test_reclaim(manager, tmp_path, wall, monkeypatch):
    connect(manager, A)
    manager.take_back("supply", "found local")
    assert manager.reclaim(["dmm", "supply"]) == ["supply"]
    assert LeaseManager(tmp_path, clock=wall.monotonic).taken_back("supply") is None
    manager.reserve(["supply"], A, "A", 10, "probing")
    manager.take_back("supply", "found local")

    def fail(now):
        raise OSError("disk full")

    monkeypatch.setattr(manager, "_save", fail)
    with pytest.raises(OSError, match="disk full"):
        manager.reclaim(["supply"])
    assert manager.taken_back("supply") is not None


def test_version_1_files_and_bad_entries(manager, tmp_path, wall):
    connect(manager, A)
    manager.reserve(["dmm"], A, "A", 10, "logging")
    path = tmp_path / LEASES_FILE
    data = json.loads(path.read_text())
    data["version"] = 1
    data.pop("taken_back", None)
    path.write_text(json.dumps(data))
    reloaded = LeaseManager(tmp_path, clock=wall.monotonic)
    assert reloaded.is_held("dmm")
    assert reloaded.taken_back_snapshot() == {}
    reloaded.take_back("supply", "found local")
    data = json.loads(path.read_text())
    assert data["version"] == 2
    data["taken_back"]["supply"] = 7
    path.write_text(json.dumps(data))
    reloaded = LeaseManager(tmp_path, clock=wall.monotonic)
    assert reloaded.taken_back("supply") == {
        "since_epoch": START,
        "detail": "the record couldn't be read",
    }


def test_a_leases_number_and_its_setup_mark_last_across_a_restart(
    manager, tmp_path, wall
):
    """Plan 2's save before the first change (Task 16): the lease numbers, and
    which lease's setup was kept (``mark_setup_kept``), are saved with the
    leases. A lease that lasts a restart keeps its number, so one whose setup
    was kept isn't kept again and one whose setup wasn't still is; numbers go on
    from where they were, so no later lease takes a number already marked."""
    connect(manager, A, B)
    manager.reserve(["scope"], A, "A", 10, "capturing")
    manager.reserve(["dmm"], B, "B", 10, "logging")
    scope, dmm = manager.lease_epoch("scope"), manager.lease_epoch("dmm")
    assert manager.setup_kept("scope") == 0
    manager.mark_setup_kept("scope", scope)
    assert manager.setup_kept("scope") == scope
    reloaded = LeaseManager(tmp_path, clock=wall.monotonic)
    assert reloaded.lease_epoch("scope") == scope
    assert reloaded.setup_kept("scope") == scope  # kept: not again
    assert reloaded.lease_epoch("dmm") == dmm
    assert reloaded.setup_kept("dmm") == 0  # not kept: still to come
    # The next lease takes a new number, never one marked.
    connect(reloaded, A)
    reloaded.release(["scope"], A)
    reloaded.reserve(["scope"], A, "A", 10, "again")
    assert reloaded.lease_epoch("scope") == scope + 1
    assert reloaded.setup_kept("scope") == scope


@pytest.mark.parametrize(
    "damage",
    [
        {"epochs": None},  # a version 2 file from before the numbers were saved
        {"epochs": {"scope": "two"}},
        {"epochs": {"scope": -1}},
        {"epochs": {"scope": True}},
        {"epochs": {"scope": 1}},  # behind the mark: can't be the marked lease
        {"epochs": 7},
        # Unreadable in both files (the marks' own file too, below).
        {"setup_kept": {"scope": "x"}, "epochs": {"scope": 2}},
    ],
)
def test_a_lease_whose_number_cant_be_read_keeps_its_setup_again(
    manager, tmp_path, wall, damage
):
    """A reloaded lease whose saved number can't be trusted takes one no mark
    has, so its setup is kept again: a second record, never a missing one. A
    later lease never takes a number already marked."""
    connect(manager, A)
    manager.reserve(["scope"], A, "A", 10, "capturing")
    manager.release(["scope"], A)
    manager.reserve(["scope"], A, "A", 10, "capturing")
    assert manager.lease_epoch("scope") == 2
    manager.mark_setup_kept("scope", 2)
    path = tmp_path / LEASES_FILE
    data = json.loads(path.read_text())
    for key, value in damage.items():
        if value is None:
            data.pop(key, None)
        else:
            data[key] = value
    path.write_text(json.dumps(data))
    if "setup_kept" in damage:
        marks = tmp_path / SETUP_MARKS_FILE
        marks.write_text(json.dumps({"version": 1, "setup_kept": {"scope": "x"}}))
    reloaded = LeaseManager(tmp_path, clock=wall.monotonic)
    assert reloaded.set_aside is None
    assert reloaded.is_held("scope")
    epoch = reloaded.lease_epoch("scope")
    assert epoch > 0
    assert epoch != reloaded.setup_kept("scope")
    connect(reloaded, A)
    reloaded.release(["scope"], A)
    for _ in range(3):
        reloaded.reserve(["scope"], A, "A", 10, "again")
        assert reloaded.lease_epoch("scope") != reloaded.setup_kept("scope") or (
            reloaded.setup_kept("scope") == 0
        )
        reloaded.release(["scope"], A)


def test_a_setup_mark_in_its_own_file_lasts_a_restart(manager, tmp_path, wall):
    """The marks have their own file (Task 16, round 3), which the leases' file
    may not have caught up with: the load takes the larger mark of the two, unit
    by unit, and no lease number, then or later, is a marked one, even with the
    leases' file gone."""
    connect(manager, A)
    manager.reserve(["scope", "dmm"], A, "A", 10, "capturing")
    scope = manager.lease_epoch("scope")
    manager.mark_setup_kept("scope", scope)
    manager.mark_setup_kept("dmm", manager.lease_epoch("dmm"))
    path = tmp_path / LEASES_FILE
    data = json.loads(path.read_text())
    # The leases' file as a save before the scope's mark left it, with a mark
    # of the dmm's later than the marks' file has.
    data["setup_kept"] = {"dmm": 5}
    data["epochs"]["dmm"] = 5
    path.write_text(json.dumps(data))
    reloaded = LeaseManager(tmp_path, clock=wall.monotonic)
    assert reloaded.lease_epoch("scope") == scope
    assert reloaded.setup_kept("scope") == scope  # kept: not again
    assert reloaded.setup_kept("dmm") == 5
    # With the leases' file gone, the next lease is still past every mark.
    path.unlink()
    bare = LeaseManager(tmp_path, clock=wall.monotonic)
    assert bare.setup_kept("scope") == scope
    connect(bare, A)
    bare.reserve(["scope"], A, "A", 10, "again")
    assert bare.lease_epoch("scope") == scope + 1


@pytest.mark.parametrize(
    "text",
    ["{", '{"version": 9, "setup_kept": {"scope": 1}}', "[]", '{"version": 1}'],
)
def test_a_marks_file_that_cant_be_used_is_left_out(manager, tmp_path, wall, text):
    """A marks file that can't be read or used loses its marks only: the leases
    load, and a lease whose mark is lost keeps its setup again."""
    connect(manager, A)
    manager.reserve(["scope"], A, "A", 10, "capturing")
    epoch = manager.lease_epoch("scope")
    manager.mark_setup_kept("scope", epoch)
    path = tmp_path / LEASES_FILE
    data = json.loads(path.read_text())
    data["setup_kept"] = {}  # saved before the mark
    path.write_text(json.dumps(data))
    (tmp_path / SETUP_MARKS_FILE).write_text(text)
    reloaded = LeaseManager(tmp_path, clock=wall.monotonic)
    assert reloaded.set_aside is None
    assert reloaded.is_held("scope")
    assert reloaded.lease_epoch("scope") == epoch
    assert reloaded.setup_kept("scope") == 0


MARK_CALLS = ("open", "write", "fsync", "replace", "unlink")


@pytest.mark.parametrize("call", MARK_CALLS)
def test_a_stalled_setup_mark_never_makes_a_lease_save_wait(
    manager, tmp_path, monkeypatch, call
):
    """``mark_setup_kept`` writes its own file, under its own lock (Task 16,
    round 3): a disk call that stalls there, whichever it is, leaves every lease
    save free, so another session's reservation and claim go on at once, and a
    lease check too. (For ``unlink``, the mark's rename fails, so its temporary
    file is removed.)"""
    connect(manager, A, B)
    manager.reserve(["scope"], A, "A", 10, "capturing")
    epoch = manager.lease_epoch("scope")
    entered, resume, done = threading.Event(), threading.Event(), threading.Event()
    real = {name: getattr(os, name) for name in MARK_CALLS}
    marking = None

    def stalling(name):
        def stalled(*args, **kwargs):
            if threading.current_thread() is marking:
                if name == call and not entered.is_set():
                    entered.set()
                    assert resume.wait(5)
                if call == "unlink" and name == "replace":
                    raise OSError(28, "No space left on device")
            return real[name](*args, **kwargs)

        return stalled

    for name in MARK_CALLS:
        monkeypatch.setattr(os, name, stalling(name))

    def others():
        manager.reserve(["supply"], B, "B", 10, "logging")
        manager.claim("dmm", B, "B")
        done.set()

    marker = threading.Thread(target=manager.mark_setup_kept, args=("scope", epoch))
    other = threading.Thread(target=others, daemon=True)
    marking = marker
    marker.start()
    try:
        assert entered.wait(5), f"the mark never reached {call}"
        other.start()
        assert done.wait(2), f"a lease save waited on the mark's stalled {call}"
        assert manager.try_hold("supply", 1.0) is not None
        manager.check_write("scope", A)
    finally:
        resume.set()
        marker.join(5)
        if other.is_alive() or done.is_set():
            other.join(5)
    monkeypatch.undo()
    assert manager.setup_kept("scope") == epoch
    data = json.loads((tmp_path / LEASES_FILE).read_text())
    assert set(data["leases"]) == {"scope", "supply"}
    names = sorted(p.name for p in tmp_path.iterdir())
    if call == "unlink":
        assert names == [LEASES_FILE]
    else:
        assert names == sorted([LEASES_FILE, SETUP_MARKS_FILE])
        marks = json.loads((tmp_path / SETUP_MARKS_FILE).read_text())
        assert marks["setup_kept"] == {"scope": epoch}


def test_try_hold_never_waits(manager):
    """R73 (M1): bench_safe's view of the hold, (taken back, held), or None at once
    while another thread holds the lock."""
    connect(manager, A)
    assert manager.try_hold("supply") == (False, False)
    manager.claim("supply", A, "A")
    assert manager.try_hold("supply") == (False, True)
    manager.unclaim("supply", A, "A", wrote=False)
    manager.take_back("supply", "found local")
    assert manager.try_hold("supply") == (True, False)
    taken, release = threading.Event(), threading.Event()

    def hold_the_lock():
        with manager._lock:
            taken.set()
            release.wait(5)

    holder = threading.Thread(target=hold_the_lock)
    holder.start()
    try:
        assert taken.wait(5)
        assert manager.try_hold("supply") is None
    finally:
        release.set()
        holder.join(5)
    assert manager.try_hold("supply") == (True, False)


def test_live_setup_id_requires_a_lease_and_survives_restart(manager, tmp_path, wall):
    connect(manager, A)
    manager.claim("scope", A, "A")
    manager.mark_setup_kept("scope", manager.lease_epoch("scope"), "first")
    assert manager.live_setup_id("scope") is None  # only a claim
    manager.unclaim("scope", A, "A", wrote=True)
    reloaded = LeaseManager(tmp_path, clock=wall.monotonic)
    assert reloaded.live_setup_id("scope") == "first"
    connect(reloaded, A)
    reloaded.reserve(["scope"], A, "A", 10, "capturing")
    assert reloaded.live_setup_id("scope") == "first"
    reloaded.take_back("scope", "panel")
    assert reloaded.live_setup_id("scope") is None


@pytest.mark.parametrize("damage", ["legacy", "bad id", "newer mark"])
def test_unusable_setup_id_is_never_carried_forward(manager, tmp_path, wall, damage):
    connect(manager, A)
    write(manager, "scope", A)
    manager.mark_setup_kept("scope", 1, "first")
    if damage == "newer mark":
        path = tmp_path / LEASES_FILE
        data = json.loads(path.read_text())
        data["epochs"]["scope"] = data["setup_kept"]["scope"] = 2
    else:
        path = tmp_path / SETUP_MARKS_FILE
        data = json.loads(path.read_text())
        if damage == "legacy":
            del data["setup_ids"]
        else:
            data["setup_ids"]["scope"] = 42
    path.write_text(json.dumps(data))
    reloaded = LeaseManager(tmp_path, clock=wall.monotonic)
    assert reloaded.is_held("scope")
    assert reloaded.live_setup_id("scope") is None
    reloaded.mark_setup_kept("other", 1, "another")
    assert LeaseManager(tmp_path, clock=wall.monotonic).live_setup_id("scope") is None
