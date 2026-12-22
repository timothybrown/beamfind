"""The setup store, the class's sequence wrapper, the save before the first change
in a lease, and scope_setup_snapshot / scope_setup_list (plan Task 16; design 8
and 9).

The store is tested on its own. The rest runs the Tek family on its simulated
MSO2024B: through the class's conformance rig (``scope.conformance``), whose
lease epoch a test sets, and through a simulated App, whose leases are the real
ones, called as the server calls it.
"""

import asyncio
import dataclasses
import json
import os
import stat
import threading
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Any

import anyio
import pytest
import test_server as srv
from conftest import FakeClock
from scope.conformance import SERIAL, scope_rig, scope_unit

from beamfind import stores
from beamfind.app import App
from beamfind.config import BenchConfig
from beamfind.effects import Effect
from beamfind.instruments.base import (
    CallContext,
    ToolError,
    ToolInput,
    ToolResult,
    ToolSpec,
    tool,
)
from beamfind.instruments.tek_mso2000 import TekMSO2000Family
from beamfind.journal import public_id
from beamfind.scope.driver import SetupListArgs, SetupSnapshotArgs
from beamfind.scope.setups import (
    SetupRecord,
    SetupRefused,
    SetupStore,
    SetupUncertain,
)
from beamfind.scope.types import (
    AcquisitionChange,
    ChannelChange,
    TimebaseChange,
    TriggerChange,
)
from beamfind.sim.tek_mso2000 import SimMSO2000
from beamfind.workers import BACKGROUND, Authority, Refused

pytestmark = pytest.mark.anyio

FAMILY = TekMSO2000Family
HEADER_OFF = "HEADer OFF"
SAVE = "SET?"
LEARN = "*RST;:ACQ:STOPA RUNST;:CH1:SCA 5.0E-1"


def make_sim(*, clock, serial, **options):
    return SimMSO2000(serial=serial, clock=clock, **options)


def writes_in(messages: list[str]) -> list[str]:
    return [m for m in messages if "?" not in m]


def first(messages: list[str], prefix: str) -> int:
    """Where the first message starting with ``prefix`` is."""
    return next(i for i, m in enumerate(messages) if m.startswith(prefix))


# --- The store --------------------------------------------------------------------


def store_at(tmp_path, start: float = 1_765_000_000.0):
    clock = FakeClock(start)
    root = tmp_path / "state" / "scope" / "scope" / "setups"
    return SetupStore(root, clock=clock.monotonic), clock, root


def save(store: SetupStore, text: str = LEARN, **fields: Any) -> SetupRecord:
    given = {
        "unit": "scope",
        "model": "MSO2024B",
        "firmware": "v1.56",
        "session_public_id": "s-abc",
        "reason": "asked for",
    } | fields
    return store.save(text, **given)


def test_store_round_trip_and_atomic(tmp_path, monkeypatch):
    store, clock, root = store_at(tmp_path)
    # Opening the store writes nothing.
    assert not root.exists()
    assert store.list("scope") == []
    first = save(store, reason="before the first change")
    assert first.id.startswith("s-20251206-")  # the store's clock, in UTC
    assert len(first.id) == len("s-YYYYMMDD-HHMMSS-abcd")
    assert first.bytes == len(LEARN)
    assert first.reason == "before the first change"
    assert (first.unit, first.model, first.firmware) == ("scope", "MSO2024B", "v1.56")
    assert first.session_public_id == "s-abc"
    assert store.get(first.id) == (first, LEARN)
    # One JSON file a setup, owner-only, in an owner-only folder.
    path = root / f"{first.id}.json"
    assert sorted(p.name for p in root.iterdir()) == [path.name]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert json.loads(path.read_text())["text"] == LEARN

    clock.sleep(5)
    second = save(store, "*RST;:CH2:SCA 1.0", session_public_id=None)
    clock.sleep(5)
    other = save(store, unit="scope2")
    # Newest first, the unit's own.
    assert store.list("scope") == [second, first]
    assert store.list("scope2") == [other]
    assert second.session_public_id is None

    # A crash between the write and the rename leaves no half file: the reader
    # sees the setups as they were.
    class Crash(BaseException):
        pass

    def crash(src, dst):
        raise Crash

    monkeypatch.setattr(stores.os, "replace", crash)
    clock.sleep(5)
    with pytest.raises(Crash):
        save(store, "*RST;:CH3:SCA 2.0")
    monkeypatch.undo()
    assert store.list("scope") == [second, first]
    assert store.get(first.id) == (first, LEARN)

    # A failure there removes the temporary file too.
    def full(src, dst):
        raise OSError(28, "full")

    monkeypatch.setattr(stores.os, "replace", full)
    with pytest.raises(OSError, match="full"):
        save(store, "*RST;:CH4:SCA 2.0")
    monkeypatch.undo()
    names = [p.name for p in root.iterdir() if not p.name.startswith(".")]
    assert sorted(names) == sorted(f"{r.id}.json" for r in (first, second, other))


@pytest.mark.parametrize("reader", ["list", "get"])
def test_a_stalled_read_never_makes_a_save_wait(tmp_path, monkeypatch, reader):
    """Reading takes no lock (a setup's file appears whole, by rename), so a
    read that stalls on the disk (setup_list's, on a disk-read thread) never
    holds up a save before the first change on the scope's worker (Opus M4)."""
    store, _, root = store_at(tmp_path)
    kept = save(store)
    entered, resume, done = threading.Event(), threading.Event(), threading.Event()
    path_type = type(root)
    real = path_type.read_bytes
    reading = None

    def read_bytes(self):
        if threading.current_thread() is reading and not entered.is_set():
            entered.set()
            assert resume.wait(5)
        return real(self)

    monkeypatch.setattr(path_type, "read_bytes", read_bytes)

    def read():
        if reader == "list":
            store.list("scope")
        else:
            store.get(kept.id)

    def write():
        save(store, "*RST;:CH2:SCA 1.0")
        done.set()

    reading = threading.Thread(target=read)
    saving = threading.Thread(target=write, daemon=True)
    reading.start()
    try:
        assert entered.wait(5)
        saving.start()
        assert done.wait(2), f"a save waited on a stalled {reader}"
    finally:
        resume.set()
        reading.join(5)
        saving.join(5)
    assert len(store.list("scope")) == 2


def test_store_refuses_what_isnt_a_setup(tmp_path):
    store, _, root = store_at(tmp_path)
    for text in ("", "   ", None):
        with pytest.raises(SetupRefused, match="empty"):
            save(store, text)
    with pytest.raises(SetupRefused, match="reason"):
        save(store, reason="because")
    assert not root.exists()
    for setup_id in ("../x", "s-1", "c-20251206-000000-abcd"):
        with pytest.raises(SetupRefused, match="isn't a setup ID"):
            store.get(setup_id)
    with pytest.raises(SetupRefused, match="no setup"):
        store.get("s-20251206-000000-abcd")
    # A damaged file is refused by itself and left out of the list.
    kept = save(store)
    damaged = root / "s-20251206-000001-abcd.json"
    damaged.write_text("{")
    misnamed = root / "s-20251206-000002-abcd.json"
    misnamed.write_text((root / f"{kept.id}.json").read_text())
    with pytest.raises(SetupRefused, match="can't read"):
        store.get("s-20251206-000001-abcd")
    with pytest.raises(SetupRefused, match="another ID"):
        store.get("s-20251206-000002-abcd")
    assert store.list("scope") == [kept]


@pytest.mark.parametrize(
    "damage",
    [
        {"bytes": 0},  # the text's size disagrees with the text
        {"bytes": -1},
        {"text": ""},
        {"text": "   "},
        {"text": "\ud800", "bytes": 3},  # a lone surrogate isn't UTF-8
        {"text": "*RST", "bytes": 4},  # whole, but not this record's text: kept
        {"taken_wall": 1e400},  # json writes inf as Infinity
        {"taken_wall": float("nan")},
    ],
)
def test_store_refuses_a_damaged_record(tmp_path, damage):
    store, _, root = store_at(tmp_path)
    kept = save(store)
    path = root / f"{kept.id}.json"
    value = json.loads(path.read_text()) | damage
    path.write_text(json.dumps(value))
    if damage.get("text") == "*RST":
        # A record whose size matches its text is read as it is.
        assert store.get(kept.id)[1] == "*RST"
        return
    with pytest.raises(SetupRefused, match="can't read"):
        store.get(kept.id)
    assert store.list("scope") == []


def test_store_syncs_each_directory_it_makes(tmp_path, monkeypatch):
    store, _, root = store_at(tmp_path)
    synced: list = []
    real_fsync = stores.os.fsync

    def fsync(fd):
        if stat.S_ISDIR(stores.os.fstat(fd).st_mode):
            synced.append(stores.os.fstat(fd))
        real_fsync(fd)

    monkeypatch.setattr(stores.os, "fsync", fsync)
    save(store)
    # Every directory from tmp_path down holds an entry made now, so each is
    # synced: tmp_path for state, ... and setups for the record itself.
    for directory in (tmp_path, *(root.parents[i] for i in range(3)), root):
        assert any(stores.os.path.samestat(directory.stat(), s) for s in synced), (
            directory
        )
    assert stat.S_IMODE(root.stat().st_mode) == 0o700


def test_an_uncertain_save_names_its_record_and_can_be_confirmed(tmp_path, monkeypatch):
    store, _, root = store_at(tmp_path)
    save(store)  # the directories exist
    real_sync = stores._sync_directory
    fail = [True]

    def sync(path):
        if fail[0] and path == root:
            raise OSError(5, "Input/output error")
        real_sync(path)

    monkeypatch.setattr(stores, "_sync_directory", sync)
    with pytest.raises(SetupUncertain) as caught:
        save(store, "*RST;:CH2:SCA 1.0")
    record = caught.value.record
    # The record is in place: a reader finds it.
    assert store.get(record.id) == (record, "*RST;:CH2:SCA 1.0")
    assert record.id in str(caught.value)
    assert "uncertain" in str(caught.value)
    # Confirming it syncs the folder again.
    with pytest.raises(SetupUncertain):
        store.confirm(record.id)
    fail[0] = False
    assert store.confirm(record.id) == record
    # One that isn't there can't be confirmed.
    with pytest.raises(SetupRefused, match="no setup"):
        store.confirm("s-20251206-000000-abcd")


# --- The sequence wrapper and the save, on the rig --------------------------------


def rig(tmp_path, **options):
    return scope_rig(FAMILY, make_sim, tmp_path, **options)


async def test_every_sequence_starts_with_header_off(tmp_path):
    async with rig(tmp_path) as r:
        for writes in (False, True):
            start = len(r.received)
            await r.in_sequence(
                lambda ctx: FAMILY.running(r.driver, ctx), writes=writes
            )
            assert r.received[start:] == [
                HEADER_OFF,
                "ACQuire:STATE?",
                "*ESR?",
                "ALLEv?",
            ]
        # And before a hook that writes.
        await r.call("channel_set", "CH1", ChannelChange(volts_per_div=0.5))
        assert r.traffic[0] == HEADER_OFF
        assert r.sent[0] != HEADER_OFF


async def test_the_arm_permit_stands_for_its_sequence_only(tmp_path):
    async with rig(tmp_path) as r:
        seen = []

        def look(ctx):
            seen.append(r.driver.arm_permit)

        for permit in ("cancel", "fetch", "screenshot", "cleanup", None):
            await r.run(
                lambda ctx, p=permit: r.driver.in_sequence(
                    ctx, look, writes=True, arm_permit=p
                )
            )
            assert r.driver.arm_permit is None
        assert seen == ["cancel", "fetch", "screenshot", "cleanup", None]

        def fails(ctx):
            raise ToolError("the body failed")

        with pytest.raises(ToolError, match="the body failed"):
            await r.run(
                lambda ctx: r.driver.in_sequence(
                    ctx, fails, writes=True, arm_permit="fetch"
                )
            )
        assert r.driver.arm_permit is None
        with pytest.raises(ValueError, match="arm permit"):
            await r.run(
                lambda ctx: r.driver.in_sequence(
                    ctx, look, writes=True, arm_permit="everything"
                )
            )


async def test_a_new_epoch_saves_before_the_first_write_and_only_then(tmp_path):
    async with rig(tmp_path) as r:
        r.epoch = 1
        await r.call("channel_set", "CH1", ChannelChange(volts_per_div=0.5))
        assert r.sent[0] == SAVE
        assert writes_in(r.sent)[0].startswith("CH1:SCAle ")
        [record] = r.driver.setups.list("scope")
        assert record.reason == "before the first change"
        assert r.driver.setups.get(record.id)[1].startswith("*RST")
        assert r.kept == 1
        # The same epoch: no second save.
        await r.call("channel_set", "CH1", ChannelChange(volts_per_div=1.0))
        assert SAVE not in r.sent
        assert len(r.driver.setups.list("scope")) == 1
        # Epoch 0 (no lease, as before any) never saves.
        async with rig(tmp_path) as fresh:
            await fresh.call("channel_set", "CH1", ChannelChange(volts_per_div=0.5))
            assert SAVE not in fresh.traffic
            assert fresh.driver.setups.list("scope") == []


async def test_a_cleanup_sequence_saves_nothing_after_the_epoch_changed(tmp_path):
    # Task 22's clean-up at lease end sends ACQuire:STATE STOP and the trigger mode
    # write, nothing else (the scope oracle's rule 6): no SET?, though the epoch
    # changed, and nothing recorded, so the next lease's first change saves.
    async with rig(tmp_path) as r:
        r.epoch = 4

        def cleanup(ctx):
            r.driver.stop(ctx)
            r.driver.trigger_set(ctx, TriggerChange(mode="auto"))

        start = len(r.received)
        await r.run(
            lambda ctx: r.driver.in_sequence(
                ctx, cleanup, writes=True, arm_permit="cleanup"
            )
        )
        sent = r.received[start:]
        assert SAVE not in sent
        assert writes_in(sent) == [
            HEADER_OFF,
            "ACQuire:STATE STOP",
            "TRIGger:A:MODe AUTO",
        ]
        assert r.kept == 0
        assert r.driver.setups.list("scope") == []
        await r.call("run")
        assert r.sent[0] == SAVE


async def test_the_first_waveform_read_in_a_new_lease_saves_before_its_data_writes(
    tmp_path,
):
    # waveform_read writes the DATa settings inside a read (Task 14's review).
    from scope.conformance import _a_record

    async with rig(tmp_path) as r:
        await _a_record(r, "CH1")
        r.epoch = 2
        await r.call("waveform_read", "CH1", width=1)
        first_write = writes_in(r.sent)[0]
        assert first_write.startswith("DATa:")
        assert SAVE in r.sent
        assert r.sent.index(SAVE) < r.sent.index(first_write)
        # Not before the channel's check: a read refused there saves nothing.
        assert r.sent.index("SELect:CH1?") < r.sent.index(SAVE)
        await r.call("waveform_read", "CH1", width=1)
        assert SAVE not in r.sent


async def test_a_hook_refused_before_writing_saves_nothing(tmp_path):
    async with rig(tmp_path) as r:
        r.epoch = 3
        with pytest.raises(ToolError):
            await r.call("channel_set", "CH1", ChannelChange(probe_type="x"))
        with pytest.raises(ToolError):
            await r.call("channel_set", "CH9", ChannelChange(volts_per_div=1.0))
        await r.call("channel_get", "CH1")
        assert SAVE not in r.received
        assert r.driver.setups.list("scope") == []


async def test_a_save_that_fails_refuses_the_write(tmp_path):
    async with rig(tmp_path) as r:
        r.epoch = 1
        # The store's folder can't be made: a file stands where it would go.
        r.state_dir.mkdir()
        (r.state_dir / "scope").write_text("not a folder")
        with pytest.raises(ToolError, match="no setting was changed"):
            await r.call("channel_set", "CH1", ChannelChange(volts_per_div=0.5))
        assert r.sent == [SAVE]
        assert r.kept == 0


@pytest.mark.parametrize(
    "hook, change",
    [
        ("channel_set", ("CH1", ChannelChange())),
        ("timebase_set", (TimebaseChange(),)),
        ("trigger_set", (TriggerChange(),)),
        ("acquisition_set", (AcquisitionChange(),)),
    ],
)
async def test_an_empty_change_saves_nothing(tmp_path, hook, change):
    """A change that sets nothing writes nothing, so it keeps nothing and leaves
    the lease's save to its first real change."""
    async with rig(tmp_path) as r:
        r.epoch = 1
        await r.call(hook, *change)
        assert SAVE not in r.traffic
        assert writes_in(r.sent) == []
        assert r.kept == 0
        await r.call("channel_set", "CH1", ChannelChange(volts_per_div=0.5))
        assert r.sent[0] == SAVE


async def test_a_value_refused_in_rendering_saves_nothing(tmp_path):
    """The catalog refuses a holdoff of 0 as it renders the command: nothing is
    written, so nothing is kept, and the lease's save is still to come."""
    async with rig(tmp_path) as r:
        r.epoch = 1
        with pytest.raises(Refused):
            await r.call("trigger_set", TriggerChange(holdoff_s=0.0))
        assert SAVE not in r.traffic
        assert writes_in(r.sent) == []
        assert r.driver.setups.list("scope") == []
        await r.call("trigger_set", TriggerChange(holdoff_s=1e-6))
        assert r.sent[0] == SAVE


async def test_an_empty_setup_reply_refuses_the_write_saying_so(tmp_path, monkeypatch):
    """A SET? reply with nothing in it isn't kept, and the write isn't sent; the
    refusal says the scope's reply couldn't be used, not that the disk failed."""
    async with rig(tmp_path) as r:
        r.epoch = 1
        monkeypatch.setattr(r.sim, "_learn", lambda call: "")
        with pytest.raises(ToolError) as refused:
            await r.call("channel_set", "CH1", ChannelChange(volts_per_div=0.5))
        text = str(refused.value)
        assert "SET?" in text and "no setting was changed" in text
        assert "disk" not in text
        assert r.sent == [SAVE]
        assert r.driver.setups.list("scope") == []
        assert r.kept == 0


@pytest.mark.parametrize("failure", ["empty", "disk", "uncertain", "taken back"])
async def test_a_refusal_after_a_setting_went_says_so(tmp_path, monkeypatch, failure):
    """A call whose first setting went, refused before its next one (a new
    lease began between them, and its save failed; or the unit was taken
    back), says the earlier settings were sent, not that nothing changed (Sol's
    round-2 finding)."""
    async with rig(tmp_path) as r:
        r.epoch = 1
        real_scale = r.sim._set_scale
        taken = [False]

        def scale_then_new_lease(call):
            real_scale(call)
            r.epoch = 2  # released and reserved again, mid-call
            if failure == "empty":
                monkeypatch.setattr(r.sim, "_learn", lambda call: "")
            elif failure == "disk":

                def full(*args, **kwargs):
                    raise OSError(28, "No space left on device")

                monkeypatch.setattr(r.driver.setups, "save", full)
            elif failure == "uncertain":
                real_sync = stores._sync_directory

                def sync(path):
                    if path == r.driver.setups.root:
                        raise OSError(5, "Input/output error")
                    real_sync(path)

                monkeypatch.setattr(stores, "_sync_directory", sync)
            else:
                taken[0] = True

        monkeypatch.setattr(r.sim, "_set_scale", scale_then_new_lease)
        services = r.driver._services
        monkeypatch.setattr(
            r.driver,
            "_services",
            dataclasses.replace(services, taken_back=lambda unit: taken[0]),
        )
        with pytest.raises(ToolError) as refused:
            await r.call(
                "channel_set", "CH1", ChannelChange(volts_per_div=0.5, offset_v=0.1)
            )
        text = str(refused.value)
        assert any(t.startswith("CH1:SCAle ") for t in r.sent), r.sent
        assert not any(t.startswith("CH1:OFFSet ") for t in r.sent), r.sent
        assert "no setting was changed" not in text, text
        assert "no further setting was changed" in text, text
        assert "earlier settings" in text, text


async def test_an_uncertain_save_refuses_the_write_and_a_retry_finishes_it(
    tmp_path, monkeypatch
):
    """The record is stored but its folder couldn't be synced: the write isn't
    sent, the refusal names the record and says its durability is uncertain, and
    a retry in the same lease syncs that record again rather than keeping
    another; once it is synced, the write goes."""
    async with rig(tmp_path) as r:
        r.epoch = 1
        real_sync = stores._sync_directory
        failing = [True]

        def sync(path):
            if failing[0] and path.name == "setups":
                raise OSError(5, "Input/output error")
            real_sync(path)

        monkeypatch.setattr(stores, "_sync_directory", sync)
        for _ in range(2):
            with pytest.raises(ToolError) as refused:
                await r.call("channel_set", "CH1", ChannelChange(volts_per_div=0.5))
            [record] = r.driver.setups.list("scope")
            assert record.id in str(refused.value)
            assert "uncertain" in str(refused.value)
            assert "no setting was changed" in str(refused.value)
            assert writes_in(r.sent) == []
        failing[0] = False
        await r.call("channel_set", "CH1", ChannelChange(volts_per_div=0.5))
        assert SAVE not in r.sent
        assert writes_in(r.sent)[0].startswith("CH1:SCAle ")
        assert r.driver.setups.list("scope") == [record]
        assert r.kept == 1
        assert r.setup_id == record.id


async def test_an_uncertain_snapshot_names_the_record_it_left(tmp_path, monkeypatch):
    """A snapshot stored whose folder couldn't be synced is refused, but the
    refusal names the record a listing shows and says its durability is
    uncertain, rather than that nothing was kept."""
    async with scope_app(tmp_path) as (app, _sim, session, _clock):
        real_sync = stores._sync_directory

        def sync(path):
            if path.name == "setups":
                raise OSError(5, "Input/output error")
            real_sync(path)

        monkeypatch.setattr(stores, "_sync_directory", sync)
        with pytest.raises(ToolError) as refused:
            await app.drivers["scope"].setup_snapshot(
                call_for(app, session), SetupSnapshotArgs()
            )
        [visible] = saved(app)
        text = str(refused.value)
        assert visible.id in text and "uncertain" in text
        assert "couldn't keep" not in text


async def test_a_cancel_during_the_save_sends_no_write(tmp_path, monkeypatch):
    """SET? takes seconds: a call cancelled while it runs sends no write after
    it, through the sequence wrapper as through a direct set. The setup read is
    kept, and counts for the lease: nothing has changed since."""
    async with scope_app(tmp_path) as (app, sim, session, _clock):
        entered, resume = threading.Event(), threading.Event()
        learn = sim._learn

        def await_cancel(*args):
            entered.set()
            if not resume.wait(5):
                raise RuntimeError("the test didn't release the SET? reply")
            return learn(*args)

        monkeypatch.setattr(sim, "_learn", await_cancel)
        spec = app.registry.get("command_set")
        for start_call in (
            lambda: write(app, session, scale(0.5)),
            lambda: spec.handler(
                call_for(app, session),
                spec.input_model(instrument="scope", command="CH1:SCAle 0.5"),
            ),
        ):
            # A new lease each time: none is left by a call that wrote nothing.
            assert not app.leases.is_held("scope")
            entered.clear()
            resume.clear()
            start = len(commands(sim))
            task = asyncio.ensure_future(start_call())
            try:
                await srv.wait_for(entered.is_set)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            finally:
                resume.set()
            await srv.settle(app)
            traffic = commands(sim)[start:]
            assert SAVE in traffic
            assert not any(t.startswith("CH1:SCAle ") for t in traffic), traffic
        assert len(saved(app)) == 2


# --- The save and the tools, in a simulated App --------------------------------------


async def noop_progress(progress, total, message) -> None:
    return None


def call_for(app, session) -> CallContext:
    return CallContext(
        session=session,
        app=app,
        authority=Authority(session.token, session.label, "none"),
        report_progress=noop_progress,
    )


def commands(sim: SimMSO2000) -> list[str]:
    return [e.detail["text"] for e in sim.log if e.kind == "command"]


@asynccontextmanager
async def scope_app(tmp_path):
    clock = FakeClock()
    sim = SimMSO2000(serial=SERIAL, clock=clock.monotonic)
    app = App(
        BenchConfig(units={"scope": scope_unit(FAMILY)}, state_dir=tmp_path),
        simulate=True,
        sims={"scope": sim},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )
    session = srv.new_session()
    reset = srv.current_session.set(session)
    try:
        async with srv.running(app, session):
            await srv.settle(app)
            yield app, sim, session, clock
    finally:
        srv.current_session.reset(reset)


async def write(app, session, fn: Callable, *, writes: bool = True) -> Any:
    driver = app.drivers["scope"]
    return await driver.sequence_call(
        call_for(app, session),
        lambda ctx: fn(driver, ctx),
        label="test",
        deadline_s=60.0,
        writes=writes,
    )


def scale(volts: float) -> Callable:
    return lambda driver, ctx: driver.channel_set(
        ctx, "CH1", ChannelChange(volts_per_div=volts)
    )


def saved(app) -> list[SetupRecord]:
    return app.drivers["scope"].setups.list("scope")


async def test_first_write_in_a_lease_saves_first(tmp_path):
    async with scope_app(tmp_path) as (app, sim, session, _clock):
        start = len(commands(sim))
        await write(app, session, scale(0.5))
        log = commands(sim)[start:]
        assert log[0] == HEADER_OFF
        assert writes_in(log)[0] == HEADER_OFF
        assert writes_in(log)[1].startswith("CH1:SCAle ")
        assert log.index(SAVE) < first(log, "CH1:SCAle ")
        [record] = saved(app)
        assert record.reason == "before the first change"
        assert record.session_public_id == public_id(session.token)
        assert (record.model, record.firmware) == ("MSO2024B", "v1.56")
        root = tmp_path / "scope" / "scope" / "setups"
        assert (root / f"{record.id}.json").is_file()
        assert app.leases.holds_lease("scope", session.token)


async def test_second_write_in_the_same_lease_doesnt_save(tmp_path):
    async with scope_app(tmp_path) as (app, sim, session, clock):
        await write(app, session, scale(0.5))
        start = len(commands(sim))
        clock.sleep(60.0)  # within the 3-minute automatic lease
        await write(app, session, scale(1.0))
        assert SAVE not in commands(sim)[start:]
        assert len(saved(app)) == 1


def app_at(state, sim, clock) -> App:
    return App(
        BenchConfig(units={"scope": scope_unit(FAMILY)}, state_dir=state),
        simulate=True,
        sims={"scope": sim},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )


@pytest.mark.parametrize("changed_before_restart", [False, True])
async def test_a_lease_that_lasts_a_restart_keeps_its_setup_once(
    tmp_path, changed_before_restart
):
    """A reservation that lasts a service restart and hadn't written yet keeps
    the setup before its first write after it; one that had, doesn't keep it
    again (Sol's review)."""
    clock = FakeClock()
    sim = SimMSO2000(serial=SERIAL, clock=clock.monotonic)
    session = srv.new_session()
    reset = srv.current_session.set(session)
    try:
        first_app = app_at(tmp_path, sim, clock)
        async with srv.running(first_app, session):
            await srv.settle(first_app)
            async with srv.connected(first_app, "legacy", session) as client:
                reserved = await client.call_tool(
                    "bench_reserve",
                    {
                        "instruments": ["scope"],
                        "minutes": 10,
                        "purpose": "setup review",
                        "label": "review",
                    },
                )
                assert not reserved.is_error, srv.text(reserved)
                if changed_before_restart:
                    await write(first_app, session, scale(0.5))
                expected = saved(first_app)[0].id if changed_before_restart else None
                clock.sleep(1)
                manual = await client.call_tool("scope_setup_snapshot", {})
                assert not manual.is_error
            assert len(saved(first_app)) == 1 + int(changed_before_restart)
        second_app = app_at(tmp_path, sim, clock)
        async with srv.running(second_app, session):
            await srv.settle(second_app)
            assert second_app.leases.holds_lease("scope", session.token)
            start = len(commands(sim))
            async with srv.connected(second_app, "legacy", session) as client:
                status = await client.call_tool("scope_status", {})
                assert status.structured_content["saved_setup_id"] == expected
                await write(second_app, session, scale(1.0))
            traffic = commands(sim)[start:]
            assert (SAVE in traffic[: first(traffic, "CH1:SCAle ")]) == (
                not changed_before_restart
            ), traffic
            assert len(saved(second_app)) == 2
    finally:
        srv.current_session.reset(reset)


@asynccontextmanager
async def taken_back_app(tmp_path):
    """A scope App started over a lease file it can't read: every unit is then
    treated as taken back until bench_reclaim (final review F14)."""
    (tmp_path / "leases.json").write_text("{")
    clock = FakeClock()
    sim = SimMSO2000(serial=SERIAL, clock=clock.monotonic)
    app = app_at(tmp_path, sim, clock)
    session = srv.new_session()
    reset = srv.current_session.set(session)
    try:
        async with srv.running(app, session):
            await srv.settle(app)
            assert app.leases.taken_back("scope") is not None
            yield app, sim, session
    finally:
        srv.current_session.reset(reset)


def waveform(driver, ctx):
    return driver.waveform_read(ctx, "CH1", width=1)


@pytest.mark.parametrize(
    "path", ["hook", "direct set", "waveform read"], ids=lambda p: p.replace(" ", "_")
)
async def test_a_scope_taken_back_takes_no_write_until_reclaimed(tmp_path, path):
    """While the scope is treated as taken back, no write of a call reaches it
    and nothing is kept for one: a writing hook, a direct set, and the DATa
    settings a waveform read writes. The refusal says why and that the user's
    bench_reclaim lets writes through. After it, the same call writes, a call
    that writes keeping the setup first."""
    async with taken_back_app(tmp_path) as (app, sim, session):
        call = call_for(app, session)
        spec = app.registry.get("command_set")
        sim.channels["CH1"].on = True  # a waveform read reads only a channel on

        async def attempt():
            if path == "hook":
                return await write(app, session, scale(0.5))
            if path == "direct set":
                return await spec.handler(
                    call, spec.input_model(instrument="scope", command="CH1:SCAle 0.5")
                )
            return await write(app, session, waveform, writes=False)

        start = len(commands(sim))
        with pytest.raises(ToolError) as refused:
            await attempt()
        traffic = commands(sim)[start:]
        assert [t for t in traffic if "?" not in t and t != HEADER_OFF] == [], traffic
        assert SAVE not in traffic
        assert saved(app) == []
        text = str(refused.value)
        assert "treated as taken back" in text and "no setting was changed" in text
        assert "bench_reclaim" in text
        assert not app.leases.is_held("scope")
        # Reads go on, a direct query's included.
        assert await write(
            app, session, lambda d, ctx: d.channel_get(ctx, "CH1"), writes=False
        )
        query = app.registry.get("command_query")
        read = await query.handler(
            call, query.input_model(instrument="scope", command="CH1:SCAle?")
        )
        assert read.reply
        async with srv.connected(app, "legacy", session) as client:
            reclaimed = await client.call_tool(
                "bench_reclaim", {"instruments": ["scope"]}
            )
            assert not reclaimed.is_error, srv.text(reclaimed)
        start = len(commands(sim))
        await attempt()
        traffic = commands(sim)[start:]
        written = [t for t in traffic if "?" not in t and t != HEADER_OFF]
        assert written, traffic
        if path != "waveform read":
            # A read takes no lease, so it begins none to keep a setup for.
            assert traffic.index(SAVE) < traffic.index(written[0])
            assert len(saved(app)) == 1


async def test_a_write_sequence_on_a_scope_taken_back_sends_nothing(tmp_path):
    """A call that writes is refused before any I/O, as the 2230's is: not even
    the sequence's HEADer OFF goes out."""
    async with taken_back_app(tmp_path) as (app, sim, session):
        start = len(commands(sim))
        with pytest.raises(ToolError, match="treated as taken back"):
            await write(app, session, scale(0.5))
        assert commands(sim)[start:] == []


async def test_new_lease_after_expiry_saves_again(tmp_path):
    async with scope_app(tmp_path) as (app, sim, session, clock):
        await write(app, session, scale(0.5))
        clock.sleep(3 * 60.0 + 1.0)  # past the automatic lease
        assert not app.leases.holds_lease("scope", session.token)
        start = len(commands(sim))
        await write(app, session, scale(1.0))
        log = commands(sim)[start:]
        assert log.index(SAVE) < first(log, "CH1:SCAle ")
        assert [r.reason for r in saved(app)] == ["before the first change"] * 2


async def test_reserve_then_first_write_saves(tmp_path):
    async with scope_app(tmp_path) as (app, sim, session, clock):
        async with srv.connected(app, "legacy", session) as client:
            reserved = await client.call_tool(
                "bench_reserve",
                {
                    "instruments": ["scope"],
                    "minutes": 10,
                    "purpose": "a test",
                    "label": "t",
                },
            )
        assert not reserved.is_error, srv.text(reserved)
        assert saved(app) == []  # a reservation reads nothing
        start = len(commands(sim))
        await write(app, session, scale(0.5))
        log = commands(sim)[start:]
        assert log.index(SAVE) < first(log, "CH1:SCAle ")
        # Later writes in the reservation, past the automatic lease's 3 minutes,
        # keep its number: no second save.
        clock.sleep(5 * 60.0)
        start = len(commands(sim))
        await write(app, session, scale(1.0))
        assert SAVE not in commands(sim)[start:]
        assert len(saved(app)) == 1


async def test_a_write_with_no_session_neither_saves_nor_marks(tmp_path):
    """A write of the service's own, with no session behind it, keeps no setup
    and marks no lease: the reservation's first write of a session still saves."""
    async with scope_app(tmp_path) as (app, sim, session, _clock):
        async with srv.connected(app, "legacy", session) as client:
            reserved = await client.call_tool(
                "bench_reserve",
                {
                    "instruments": ["scope"],
                    "minutes": 10,
                    "purpose": "a test",
                    "label": "t",
                },
            )
        assert not reserved.is_error, srv.text(reserved)
        epoch = app.leases.lease_epoch("scope")
        start = len(commands(sim))
        await app.workers["scope"].submit(
            lambda ctx: ctx.send("acquire.state", {"state": "STOP"}),
            label="background",
            authority=BACKGROUND,
            writes=False,  # a session-less item claims no lease
            deadline_s=60.0,
        )
        log = commands(sim)[start:]
        assert "ACQuire:STATE STOP" in log
        assert SAVE not in log
        assert saved(app) == []
        assert app.leases.setup_kept("scope") != epoch
        # The session's own first write in the reservation saves.
        start = len(commands(sim))
        await write(app, session, scale(0.5))
        log = commands(sim)[start:]
        assert log.index(SAVE) < first(log, "CH1:SCAle ")
        assert len(saved(app)) == 1


async def test_direct_set_saves_first_in_lease(tmp_path):
    async with scope_app(tmp_path) as (app, sim, session, _clock):
        start = len(commands(sim))
        async with srv.connected(app, "legacy", session) as client:
            result = await client.call_tool(
                "command_set", {"instrument": "scope", "command": "CH1:SCAle 0.5"}
            )
        assert not result.is_error, srv.text(result)
        log = commands(sim)[start:]
        assert log.index(SAVE) < first(log, "CH1:SCAle ")
        [record] = saved(app)
        assert record.reason == "before the first change"
        assert record.session_public_id == public_id(session.token)


async def test_a_call_that_writes_nothing_saves_nothing(tmp_path):
    async with scope_app(tmp_path) as (app, sim, session, _clock):
        start = len(commands(sim))
        # A writing sequence whose body only reads, and one refused before it
        # writes: neither saves.
        await write(app, session, lambda d, ctx: d.channel_get(ctx, "CH1"))
        with pytest.raises(ToolError):
            await write(
                app,
                session,
                lambda d, ctx: d.channel_set(ctx, "CH1", ChannelChange(probe_type="x")),
            )
        assert SAVE not in commands(sim)[start:]
        assert saved(app) == []


async def test_header_off_takes_no_lease(tmp_path):
    async with scope_app(tmp_path) as (app, sim, session, _clock):
        for writes in (False, True):
            start = len(commands(sim))
            await write(app, session, lambda d, ctx: d.running(ctx), writes=writes)
            assert commands(sim)[start] == HEADER_OFF
            assert not app.leases.is_held("scope")
            assert not app.leases.holds_lease("scope", session.token)


async def test_setup_save_tool_marks_not_read_only(tmp_path):
    async with scope_app(tmp_path) as (app, sim, session, _clock):
        snapshot = app.registry.get("scope_setup_snapshot")
        listing = app.registry.get("scope_setup_list")
        assert snapshot.effect is Effect.PASSIVE and not snapshot.marked
        assert snapshot.read_only is False
        assert snapshot.targets(snapshot.input_model()) == []
        assert listing.effect is Effect.PASSIVE and listing.read_only is True
        async with srv.connected(app, "legacy", session) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            assert tools["scope_setup_snapshot"].annotations.read_only_hint is False
            assert tools["scope_setup_list"].annotations.read_only_hint is True
            assert not (tools["scope_setup_snapshot"].meta or {}).get(srv.REQUIRES)
            start = len(commands(sim))
            result = await client.call_tool("scope_setup_snapshot", {})
            assert not result.is_error, srv.text(result)
            log = commands(sim)[start:]
            listed = await client.call_tool("scope_setup_list", {})
            # The list reads the store alone: nothing goes to the scope (R3e).
            assert commands(sim)[start:] == log
        # It reads the setup and keeps it, "asked for", writing nothing to the
        # scope and taking no lease.
        assert log[:2] == [HEADER_OFF, SAVE]
        assert writes_in(log) == [HEADER_OFF]
        assert not app.leases.is_held("scope")
        setup = result.structured_content["setup"]
        assert setup["reason"] == "asked for"
        assert setup["session_public_id"] == public_id(session.token)
        record, text = app.drivers["scope"].setups.get(setup["id"])
        assert setup == {k: getattr(record, k) for k in setup}
        assert text.startswith("*RST")
        assert [s["id"] for s in listed.structured_content["setups"]] == [setup["id"]]
        assert listed.structured_content["unit"] == "scope"
        # A snapshot doesn't stand for the lease's save: the first change still
        # saves before it.
        await write(app, session, scale(0.5))
        assert [r.reason for r in saved(app)] == [
            "before the first change",
            "asked for",
        ]


async def test_read_only_override_refused_for_non_passive():
    class In(ToolInput):
        pass

    for effect in (Effect.CONFIGURE, Effect.ENERGIZE, Effect.DESTRUCTIVE):
        for read_only in (False, True):
            with pytest.raises(ValueError, match="read_only"):
                tool(name="x", title="X", effect=effect, read_only=read_only)
    # On a PASSIVE tool only False is taken: True is what the effect already says.
    with pytest.raises(ValueError, match="read_only"):
        tool(name="x", title="X", effect=Effect.PASSIVE, read_only=True)
    with pytest.raises(ValueError, match="read_only"):
        tool(name="x", title="X", effect=Effect.PASSIVE, read_only="no")
    tool(name="x", title="X", effect=Effect.PASSIVE, read_only=False)

    async def handler(call, args):
        return ToolResult()

    def spec(effect, read_only) -> ToolSpec:
        return ToolSpec(
            name="scope_x",
            title="X",
            description="X.",
            input_model=In,
            output_model=ToolResult,
            effect=effect,
            read_only=read_only,
            always_load=False,
            handler=handler,
            unit="scope",
            targets=lambda args: [],
        )

    for effect in (Effect.CONFIGURE, Effect.ENERGIZE, Effect.DESTRUCTIVE):
        with pytest.raises(ValueError, match="only PASSIVE tools are read-only"):
            spec(effect, True)
        assert spec(effect, False).read_only is False
    assert spec(Effect.PASSIVE, True).read_only is True
    assert spec(Effect.PASSIVE, False).read_only is False
    with pytest.raises(TypeError, match="read_only"):
        spec(Effect.PASSIVE, 1)


async def test_the_setup_tools_list_newest_first(tmp_path):
    async with scope_app(tmp_path) as (app, sim, session, clock):
        driver = app.drivers["scope"]
        call = call_for(app, session)
        first = await driver.setup_snapshot(call, SetupSnapshotArgs())
        clock.sleep(2.0)
        second = await driver.setup_snapshot(call, SetupSnapshotArgs())
        sent = len(commands(sim))
        listed = await driver.setup_list(call, SetupListArgs())
        assert [s.id for s in listed.setups] == [second.setup.id, first.setup.id]
        assert len(commands(sim)) == sent  # R3e: nothing to the scope


@pytest.mark.parametrize("kept", [0, 1], ids=["empty", "populated"])
async def test_listing_setups_leaves_a_waiting_single_alone(tmp_path, kept):
    # R4e: the list reads the store alone, empty as on a new laptop or not, so a
    # Single waiting for its trigger is sent nothing and still waits.
    async with (
        scope_app(tmp_path) as (app, sim, session, clock),
        srv.connected(app, "legacy", session) as client,
    ):
        for _ in range(kept):
            result = await client.call_tool("scope_setup_snapshot", {})
            assert not result.is_error, srv.text(result)
        sim.trigger_mode, sim.trigger_source = "NORM", "CH1"
        sim.press_single()
        clock.sleep(3.0)
        assert sim.running
        start = len(commands(sim))
        listed = await client.call_tool("scope_setup_list", {})
        assert not listed.is_error, srv.text(listed)
        assert commands(sim)[start:] == []
        assert sim.running
        assert len(listed.structured_content["setups"]) == kept


def _stall_setup_list(monkeypatch, stalled):
    monkeypatch.setattr(SetupStore, "list", stalled(SetupStore.list))
    return "scope_setup_list", {}


def _stall_bench_log(monkeypatch, stalled):
    from beamfind.journal import Journal

    monkeypatch.setattr(Journal, "recent_audit", stalled(Journal.recent_audit))
    return "bench_log", {"limit": 5}


def _stall_command_search(monkeypatch, stalled):
    from beamfind import command_tools

    monkeypatch.setattr(command_tools, "load_index", stalled(command_tools.load_index))
    return "command_search", {"instrument": "scope", "query": "scale"}


@pytest.mark.parametrize(
    "stall", [_stall_setup_list, _stall_bench_log, _stall_command_search]
)
async def test_stalled_disk_reads_leave_the_default_threads_free(
    tmp_path, monkeypatch, stall
):
    """A tool's read of the disk that stalls (the kept setups, the audit log,
    the command index) holds one of the disk reads' own permits
    (``App.disk_read_limiter``), never one of the default thread pool's, which
    turning an output off needs (a lease check, a new connection): with more of
    them stalled than the pool has threads, a call on the pool still runs."""
    async with scope_app(tmp_path) as (app, _sim, session, _clock):
        call = call_for(app, session)
        release = threading.Event()
        entered = []

        def stalled(real):
            def wait(*args, **kwargs):
                entered.append(args)
                if not release.wait(10):
                    raise RuntimeError("the test never released the read")
                return real(*args, **kwargs)

            return wait

        name, arguments = stall(monkeypatch, stalled)
        spec = app.registry.get(name)
        pool = anyio.to_thread.current_default_thread_limiter().total_tokens
        try:
            async with anyio.create_task_group() as group:
                for _ in range(int(pool) + 5):
                    group.start_soon(spec.handler, call, spec.input_model(**arguments))
                await srv.wait_for(lambda: len(entered) >= 1)
                with anyio.fail_after(5):
                    assert await anyio.to_thread.run_sync(lambda: "ran") == "ran"
                assert len(entered) <= app.disk_read_limiter.total_tokens
                release.set()
        finally:
            release.set()


async def test_a_snapshot_carries_the_workers_notes(tmp_path, monkeypatch):
    """The worker's notes (the scope's errors read at the call's end, a
    connection's first-result notices) reach scope_setup_snapshot's result, as
    every call's do: the result is built inside the sequence."""
    async with scope_app(tmp_path) as (app, sim, session, _clock):
        driver = app.drivers["scope"]
        learn = sim._learn

        def learn_with_event(*args):
            sim._queue_event(2200, "Execution error")
            return learn(*args)

        monkeypatch.setattr(sim, "_learn", learn_with_event)
        out = await driver.setup_snapshot(call_for(app, session), SetupSnapshotArgs())
        assert any("Execution error" in note for note in out.notes), out.notes
        assert [r.id for r in saved(app)] == [out.setup.id]


class NoSetups(TekMSO2000Family):
    """The family with its setup flag off: nothing to keep."""

    capabilities = dataclasses.replace(
        TekMSO2000Family.capabilities, supports_setups=False
    )


async def test_a_family_without_setups_keeps_none(tmp_path):
    async with scope_rig(NoSetups, make_sim, tmp_path) as r:
        r.epoch = 1
        await r.call("channel_set", "CH1", ChannelChange(volts_per_div=0.5))
        assert SAVE not in r.traffic
        assert r.kept == 0
        with pytest.raises(ToolError, match="can't read its setup"):
            await r.driver.setup_snapshot(None, SetupSnapshotArgs())
        assert SAVE not in r.received


# --- Round 2: cancellation, the lease file, refusal texts ----------------------------


def paused(original, entered: threading.Event, resume: threading.Event):
    def wait(*args, **kwargs):
        entered.set()
        assert resume.wait(8), "the test didn't release the paused call"
        return original(*args, **kwargs)

    return wait


async def cancel_while(app, task, entered, resume) -> None:
    """Cancel ``task`` once ``entered`` is set, then let the paused call go on."""
    try:
        await srv.wait_for(entered.is_set)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        resume.set()
    await srv.settle(app)


@pytest.mark.parametrize("phase", ["validation", "between_writes"])
async def test_no_setting_goes_once_a_cancel_is_known_in_a_lease_that_saved(
    tmp_path, monkeypatch, phase
):
    """A call cancelled while the scope answers a check, or between two of its
    settings, sends no setting after that, though the lease's setup was kept
    already (Sol's re-review)."""
    async with scope_app(tmp_path) as (app, sim, session, _clock):
        await write(app, session, scale(0.5))
        if phase == "validation":
            method = "_probe_type"
            change = ChannelChange(probe_ratio=10.0, volts_per_div=1.0)
            forbidden = "CH1:"
        else:
            method = "_set_scale"
            change = ChannelChange(volts_per_div=1.0, offset_v=0.1)
            forbidden = "CH1:OFFSet "
        entered, resume = threading.Event(), threading.Event()
        monkeypatch.setattr(sim, method, paused(getattr(sim, method), entered, resume))
        start = len(commands(sim))
        task = asyncio.ensure_future(
            write(app, session, lambda d, ctx: d.channel_set(ctx, "CH1", change))
        )
        await cancel_while(app, task, entered, resume)
        traffic = commands(sim)[start:]
        if phase == "between_writes":
            assert any(t.startswith("CH1:SCAle ") for t in traffic), traffic
        assert not [t for t in traffic if "?" not in t and t.startswith(forbidden)], (
            traffic
        )
        assert SAVE not in traffic


@pytest.mark.parametrize("lookup", ["taken_back", "lease_epoch", "setup_kept"])
async def test_no_setting_goes_after_a_cancel_during_a_lease_lookup(
    tmp_path, monkeypatch, lookup
):
    """A cancel that comes while the hook asks the leases (which can wait on
    their lock) stops the write, in a lease already kept for too (Sol's
    round-2 finding)."""
    async with scope_app(tmp_path) as (app, sim, session, _clock):
        await write(app, session, scale(0.5))
        driver = app.drivers["scope"]
        entered, resume = threading.Event(), threading.Event()
        services = driver.services
        monkeypatch.setattr(
            driver,
            "_services",
            dataclasses.replace(
                services,
                **{lookup: paused(getattr(services, lookup), entered, resume)},
            ),
        )
        start = len(commands(sim))
        task = asyncio.ensure_future(write(app, session, scale(1.0)))
        await cancel_while(app, task, entered, resume)
        traffic = commands(sim)[start:]
        assert not [t for t in traffic if t.startswith("CH1:SCAle ")], traffic


def put_back_after(change: ChannelChange) -> Callable:
    """A call that changes CH1, then puts the acquisition back in its clean-up
    whatever happened, as a capture puts its trigger mode back."""

    def body(driver, ctx):
        try:
            driver.channel_set(ctx, "CH1", change)
        finally:
            with ctx.cleanup():
                ctx.send("acquire.state", {"state": "RUN"})

    return body


async def test_a_cancelled_calls_put_back_still_goes_out(tmp_path, monkeypatch):
    """Once a cancel is known no further setting the caller asked for goes out,
    but the clean-up's put-back does."""
    async with scope_app(tmp_path) as (app, sim, session, _clock):
        await write(app, session, scale(0.5))
        entered, resume = threading.Event(), threading.Event()
        monkeypatch.setattr(sim, "_set_scale", paused(sim._set_scale, entered, resume))
        start = len(commands(sim))
        task = asyncio.ensure_future(
            write(
                app,
                session,
                put_back_after(ChannelChange(volts_per_div=1.0, offset_v=0.1)),
            )
        )
        await cancel_while(app, task, entered, resume)
        traffic = commands(sim)[start:]
        assert not [t for t in traffic if t.startswith("CH1:OFFSet ")], traffic
        assert "ACQuire:STATE RUN" in traffic, traffic


async def test_a_put_back_on_a_scope_taken_back_is_refused(tmp_path):
    """The clean-up's exemption is from the cancellation only: on a scope taken
    back its put-back is refused like any other write."""
    async with taken_back_app(tmp_path) as (app, sim, session):
        start = len(commands(sim))

        def body(driver, ctx):
            with ctx.cleanup():
                ctx.send("acquire.state", {"state": "RUN"})

        with pytest.raises(ToolError, match="treated as taken back"):
            await write(app, session, body, writes=False)
        assert "ACQuire:STATE RUN" not in commands(sim)[start:]


async def test_a_cancelled_waveform_read_sends_no_data_settings(tmp_path, monkeypatch):
    """A waveform read cancelled during its channel check (no lease, so nothing
    to keep) sends none of its DATa settings."""
    async with scope_app(tmp_path) as (app, sim, session, _clock):
        sim.channels["CH1"].on = True
        entered, resume = threading.Event(), threading.Event()
        monkeypatch.setattr(sim, "_select", paused(sim._select, entered, resume))
        start = len(commands(sim))
        task = asyncio.ensure_future(write(app, session, waveform, writes=False))
        await cancel_while(app, task, entered, resume)
        traffic = commands(sim)[start:]
        assert not [t for t in traffic if t.startswith("DATa:") and "?" not in t]


async def test_a_reservation_after_a_lease_that_saved_is_its_own_after_a_crash(
    tmp_path,
):
    """The lease file as reserve leaves it already holds the new reservation's own
    number, so a service that stops before writing the file again doesn't take
    it for the lease before, whose setup was kept: its first write keeps the
    setup again (Sol's re-review)."""
    reserve = {
        "instruments": ["scope"],
        "minutes": 10,
        "purpose": "review",
        "label": "r",
    }
    async with (
        scope_app(tmp_path) as (app, sim, session, clock),
        srv.connected(app, "legacy", session) as client,
    ):
        assert not (await client.call_tool("bench_reserve", reserve)).is_error
        await write(app, session, scale(1.0))
        assert len(saved(app)) == 1
        released = await client.call_tool("bench_release", {"instruments": ["scope"]})
        assert not released.is_error
        assert not (await client.call_tool("bench_reserve", reserve)).is_error
        # The file as the reservation left it: what a crash now would keep.
        image = (tmp_path / "leases.json").read_bytes()
    (tmp_path / "leases.json").write_bytes(image)
    restarted = app_at(tmp_path, sim, clock)
    reset = srv.current_session.set(session)
    try:
        async with srv.running(restarted, session):
            await srv.settle(restarted)
            assert restarted.leases.holds_lease("scope", session.token)
            start = len(commands(sim))
            async with srv.connected(restarted, "legacy", session):
                await write(restarted, session, scale(2.0))
            assert SAVE in commands(sim)[start:]
            assert len(saved(restarted)) == 2
    finally:
        srv.current_session.reset(reset)


async def test_a_refusal_on_a_scope_taken_back_is_true_of_the_wire(tmp_path):
    """A read's write refused on a scope taken back follows the sequence's framed
    HEADer OFF, so its refusal says no setting was changed, not that nothing was
    written."""
    async with taken_back_app(tmp_path) as (app, sim, session):
        sim.channels["CH1"].on = True
        start = len(commands(sim))
        with pytest.raises(ToolError) as refused:
            await write(app, session, waveform, writes=False)
        assert HEADER_OFF in commands(sim)[start:]
        text = str(refused.value)
        assert "nothing was written" not in text
        assert "no setting was changed" in text


@asynccontextmanager
async def mixed_bench(tmp_path):
    """The example bench's supply, its CH1 live from the panel, beside a scope."""
    from test_server import example, sim_on

    clock = FakeClock()
    scope = SimMSO2000(serial=SERIAL, clock=clock.monotonic)
    supply = sim_on(clock)
    config = example(tmp_path)
    config.units["scope"] = scope_unit(FAMILY)
    app = App(
        config,
        simulate=True,
        sims={"scope": scope, "supply": supply},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )
    session = srv.new_session()
    reset = srv.current_session.set(session)
    try:
        async with srv.running(app, session):
            await srv.settle(app)
            supply.panel_set("CH1", volts=1.0, amps=0.05)
            supply.panel_enable("CH1", True)
            supply.panel_press_output()
            assert "CH1" in supply.live()
            async with srv.connected(app, "legacy", session) as client:
                yield app, scope, supply, client
    finally:
        srv.current_session.reset(reset)


@pytest.mark.parametrize("route", ["supply_output_off", "fresh_bench_safe"])
async def test_a_stalled_setup_mark_never_holds_up_a_turn_off(
    tmp_path, short_socket_path, monkeypatch, route
):
    """The mark that a lease's setup was kept is made on the scope's worker, and
    saves nothing itself. A scope that stalls there, or on a disk write of the
    leases before its own write goes, holds up only the scope: a supply's
    output_off, and bench_safe on a new connection, still turn CH1 off meanwhile
    (Sol's re-review)."""
    import test_connection as conn
    from hello_fixture import hello_line

    from beamfind import leases

    async with (
        mixed_bench(tmp_path) as (app, scope, supply, client),
        conn.serving(app, short_socket_path),
    ):
        entered, resume = threading.Event(), threading.Event()
        scope_thread = app.workers["scope"]._thread
        real_replace = leases.os.replace

        def stall():
            if threading.current_thread() is scope_thread and not entered.is_set():
                entered.set()
                assert resume.wait(8), "the test didn't release the stalled mark"

        def replace(src, dst):
            # The leases' rename only: os is one module, so the setup store's
            # renames come here too.
            if os.path.basename(dst) == leases.LEASES_FILE:
                stall()
            real_replace(src, dst)

        def mark(*args):
            services.mark_setup_kept(*args)
            stall()

        driver = app.drivers["scope"]
        services = driver.services
        monkeypatch.setattr(leases.os, "replace", replace)
        monkeypatch.setattr(
            driver,
            "_services",
            dataclasses.replace(services, mark_setup_kept=mark),
        )

        async def off():
            if route == "supply_output_off":
                result = await client.call_tool(
                    "supply_output_off", {"channels": ["CH1"]}
                )
                assert not result.is_error, srv.text(result)
                return
            fresh = srv.new_session("fresh turn-off connection")
            async with conn.raw(
                short_socket_path, first=hello_line(fresh.token, fresh.label)
            ) as new_client:
                await conn.ok(new_client.call("bench_safe"))

        start = len(commands(scope))
        setting = asyncio.ensure_future(
            client.call_tool(
                "command_set", {"instrument": "scope", "command": "CH1:SCAle 1.0"}
            )
        )
        turning_off = None
        try:
            await srv.wait_for(entered.is_set)
            traffic = commands(scope)[start:]
            assert SAVE in traffic  # the mark after it is what stalled
            assert not any(t.startswith("CH1:SCAle ") for t in traffic)
            turning_off = asyncio.ensure_future(off())
            with anyio.move_on_after(3):
                await srv.wait_for(lambda: "CH1" not in supply.live())
            live_during_stall = "CH1" in supply.live()
        finally:
            resume.set()
            result = await setting
            assert not result.is_error, srv.text(result)
            if turning_off is not None:
                await turning_off
        assert not live_during_stall, f"{route} left CH1 live during the stall"
        assert "CH1" not in supply.live()
