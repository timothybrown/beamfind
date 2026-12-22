"""Bench-file publication, frozen workers and the recorded limits at start-up."""

import asyncio
import errno
import hashlib
import json
import os
import threading
import time
from pathlib import Path

import anyio
import pytest

from beamfind import daemon
from beamfind.app import App
from beamfind.bench_tools import _envelope_problems
from beamfind.benchfile import BenchFileChanged, RenamedButUnfinished, set_limits
from beamfind.config import BenchConfig, ChannelLimit, ConfigError, load_bench
from beamfind.effects import Effect
from beamfind.instruments.base import ToolError
from beamfind.journal import Journal
from beamfind.sim.fluke45 import SimDMM4020
from beamfind.sim.keithley2230 import Sim2230
from beamfind.workers import Authority, Health, Refused
from tests import test_command_tools as commands
from tests.conftest import LIMITS_2220, WIRING_2220, FakeClock
from tests.instruments.test_base import SERIAL_DROP_IN, SERIAL_UNIT_TABLE
from tests.test_benchfile import DROP_IN, anything
from tests.test_benchfile import write_bench as write_test_bench
from tests.test_server import connected, running, settle, sim_on, text, wait_for

pytestmark = pytest.mark.anyio

session = commands.session
fake_app = commands.fake_app
EXAMPLE = Path(__file__).parent / "fixtures" / "bench.toml"
# Permissions don't stop root reading a folder.
NOT_ROOT = pytest.mark.skipif(os.geteuid() == 0, reason="root reads any folder")
RESTART = "a bench-file change couldn't be completed in memory: run beamfind restart"


def write_bench(tmp_path, body=None):
    return write_test_bench(tmp_path, EXAMPLE.read_text() if body is None else body)


def from_file(path, *, second_serial=None, model="2230-30-1", **options):
    clock = FakeClock()
    sims = {"supply": sim_on(clock, model=model)}
    if second_serial is not None:
        sims["second"] = Sim2230(clock=clock.monotonic, serial=second_serial)
    return daemon.build_app(
        path,
        drivers_dir=path.parent / daemon.DRIVERS_FOLDER,
        simulate=True,
        sims=sims,
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
        **options,
    )


def limits_record(tmp_path):
    return tmp_path / "state" / "limits-written.json"


def record(limits_path, data):
    limits_path.parent.mkdir(exist_ok=True)
    limits_path.write_text(json.dumps(data))


def policy(volts, *, cap=True):
    return {"volts": volts, "amps": 1.0, "supply_volts_cap": cap, "high_voltage_v": 30}


def edit_for(app, policies, *, kind="limits_lower", unit="supply"):
    def edit(doc):
        for channel, fields in policies.items():
            set_limits(doc, unit, channel, fields)

    return app.bench_file.prepare(kind, edit, in_force=app.config, allowed=anything)


async def submit_write(app, session, unit, fn):
    return await app.workers[unit].submit(
        lambda ctx: fn(),
        label="publish limits",
        authority=Authority(session.token, session.label, "none"),
        writes=True,
        deadline_s=5,
    )


async def test_swap_reaches_every_holder(tmp_path, session):
    app = from_file(write_bench(tmp_path))
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        candidate = edit_for(app, {"CH1": {"volts": 5.0}})
        assert app.limits_revision == {"supply": 0}
        await submit_write(
            app,
            session,
            "supply",
            lambda: app.commit_bench("supply", candidate, "swap"),
        )
        unit = candidate.config.units["supply"]
        driver = app.drivers["supply"]
        assert (
            app.config.units["supply"]
            is driver.unit
            is app.workers["supply"].unit
            is unit
        )
        assert driver.ceilings("CH1").volts == 5.0
        values = {"CH1": ChannelLimit(volts=6.0, amps=0.1)}
        with pytest.raises(Refused, match="6 V is above the bench file's limit of 5 V"):
            app.authorize(
                Authority("token", "test", "prompt"),
                "supply",
                1,
                Effect.ENERGIZE,
                values,
            )
        assert (
            "6 V is above the bench file's limit of 5 V"
            in _envelope_problems(app, {"supply": values}, 5, {})[0]
        )
        assert app.limits_revision == {"supply": 1}
        assert json.loads(limits_record(tmp_path).read_text())["supply"][
            "CH1"
        ] == policy(5.0)
        sim = app.sims["supply"]
        cap = sim.channels["CH1"]
        assert cap.vlimit == 12.0 and cap.vlimit_on
        mark = len(sim.sent)
        result = await client.call_tool(
            "command_set", {"instrument": "supply", "command": "VOLT 6"}
        )
        assert result.is_error and "5.0 V" in text(result), text(result)
        assert all(cmd.text != "VOLTAGE 6" for cmd in sim.sent[mark:])
        assert cap.vlimit == 12.0 and cap.vlimit_on


async def test_two_units_swaps_dont_undo_each_other(tmp_path, unit_config):
    config = BenchConfig(
        units={"supply": unit_config(), "second": unit_config(name="second")},
        state_dir=tmp_path / "state",
    )
    app = App(config, simulate=True, boot=time.monotonic)
    updates = {}
    for name in config.units:
        old = config.units[name]
        limits = {**old.limits, "CH1": policy(5.0)}
        units = {**config.units, name: unit_config(name=name, limits=limits)}
        updates[name] = config.model_copy(update={"units": units})
    async with running(app):
        await settle(app)
        app.swap_unit("supply", updates["supply"])
        app.swap_unit("second", updates["second"])
        for name in config.units:
            assert config.units[name].limits["CH1"]["volts"] == 12.0
            assert app.config.units[name].limits["CH1"]["volts"] == 5.0
            assert app.limits_revision[name] == 1
    assert all(
        channels["CH1"] == policy(5.0)
        for channels in json.loads(limits_record(tmp_path).read_text()).values()
    )


async def test_competing_file_backed_commits_preserve_both_units(
    tmp_path, session, monkeypatch
):
    loop = asyncio.get_running_loop()
    first_renamed = anyio.Event()
    second_waiting = anyio.Event()
    release = threading.Event()
    renames = []
    stale = []

    def on_rename(op_id):
        renames.append(op_id)
        if op_id == "first":
            loop.call_soon_threadsafe(first_renamed.set)
            assert release.wait(5)

    body = EXAMPLE.read_text()
    second = body.replace("units.supply", "units.second").replace("1234567", "7654321")
    path = write_bench(tmp_path, body + "\n" + second)
    app = from_file(path, second_serial="7654321", on_rename=on_rename)
    async with running(app, session):
        await settle(app)
        first = edit_for(app, {"CH1": {"volts": 5.0}})
        second_policy = {"CH1": {"volts": 6.0}}
        second_candidate = edit_for(app, second_policy, unit="second")
        lock = app.bench_file._lock

        class ObservedLock:
            def __enter__(self):
                if not lock.acquire(blocking=False):
                    loop.call_soon_threadsafe(second_waiting.set)
                    lock.acquire()

            def __exit__(self, *exc):
                lock.release()

        monkeypatch.setattr(app.bench_file, "_lock", ObservedLock())

        def commit_second():
            try:
                app.commit_bench("second", second_candidate, "second-stale")
            except BenchFileChanged:
                stale.append("second-stale")
            fresh = edit_for(app, second_policy, unit="second")
            app.commit_bench("second", fresh, "second")

        async with anyio.create_task_group() as tasks:
            tasks.start_soon(
                submit_write,
                app,
                session,
                "supply",
                lambda: app.commit_bench("supply", first, "first"),
            )
            try:
                with anyio.fail_after(5):
                    await first_renamed.wait()
                    tasks.start_soon(
                        submit_write, app, session, "second", commit_second
                    )
                    await second_waiting.wait()
                assert renames == ["first"]
                assert app.limits_revision == {"supply": 0, "second": 0}
                assert path.read_bytes() == first.text
            finally:
                release.set()

        assert stale == ["second-stale"]
        assert renames == ["first", "second"]
        assert app.limits_revision == {"supply": 1, "second": 1}
        assert load_bench(path) == app.config
        saved = json.loads(limits_record(tmp_path).read_text())
        for name, volts in (("supply", 5.0), ("second", 6.0)):
            unit = app.config.units[name]
            assert unit is app.drivers[name].unit is app.workers[name].unit
            assert unit.limits["CH1"]["volts"] == volts
            assert saved[name]["CH1"] == policy(volts)


@pytest.mark.parametrize("first", ["output_on", "reconnect"])
async def test_same_unit_limits_commit_waits_for_in_flight_item(
    tmp_path, session, monkeypatch, first
):
    loop = asyncio.get_running_loop()
    paused = anyio.Event()
    release = threading.Event()
    publications = []

    def pause():
        loop.call_soon_threadsafe(paused.set)
        assert release.wait(5)

    def on_rename(op_id):
        publications.append((op_id, sim.master, sim.channels["CH1"].vlimit))

    path = write_bench(tmp_path)
    app = from_file(path, on_rename=on_rename)
    sim = app.sims["supply"]
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        worker = app.workers["supply"]
        candidate = edit_for(app, {"CH1": {"volts": 5.0}})
        old_bytes = path.read_bytes()
        if first == "output_on":
            commit = worker._commit

            def pause_after_commit(*args, **kwargs):
                result = commit(*args, **kwargs)
                pause()
                return result

            monkeypatch.setattr(worker, "_commit", pause_after_commit)
            sim.panel_set("CH1", volts=0.0, amps=0.1)
            tool = "supply_output_on"
            args = {
                "channels": ["CH1"],
                "expect": {"CH1": {"volts": 0.0, "amps": 0.1}},
                "timer_s": 10,
            }
        else:
            driver = app.drivers["supply"]
            read_settings = driver._read_settings

            def pause_during_connect(ctx, master, channel, name):
                read_settings(ctx, master, channel, name)
                if driver._connecting is ctx and name == "CH3":
                    pause()

            monkeypatch.setattr(driver, "_read_settings", pause_during_connect)
            sim.panel_set_vlimit("CH1", 20.0, True)
            sim.gone = True
            sim.gone = False
            tool = "supply_status"
            args = {}

        async def call_first():
            result = await client.call_tool(tool, args)
            assert not result.is_error, text(result)

        async with anyio.create_task_group() as tasks:
            tasks.start_soon(call_first)
            try:
                with anyio.fail_after(5):
                    await paused.wait()
                    tasks.start_soon(
                        submit_write,
                        app,
                        session,
                        "supply",
                        lambda: app.commit_bench("supply", candidate, "after-first"),
                    )
                    await wait_for(lambda: worker.state.queued == 1)
                assert worker.state.busy == tool
                assert not publications and not sim.master
                assert path.read_bytes() == old_bytes
                assert app.limits_revision["supply"] == 0
            finally:
                release.set()
        assert publications == [("after-first", first == "output_on", 12.0)]
        assert path.read_bytes() == candidate.text
        assert app.limits_revision["supply"] == 1


@pytest.mark.parametrize("invalid", ["channel set", "policy", "driver"])
async def test_swap_refuses_a_new_channel_set(tmp_path, unit_config, invalid):
    app = from_file(write_bench(tmp_path))
    async with running(app):
        await settle(app)
        config = app.config
        old = config.units["supply"]
        limits = dict(old.limits)
        driver = old.driver
        if invalid == "channel set":
            limits.pop("CH3")
        elif invalid == "driver":
            driver = "other"
        else:
            limits["CH1"] = policy("none")
        new = unit_config(limits=limits, driver=driver)
        with pytest.raises(ConfigError):
            app.swap_unit(
                "supply", config.model_copy(update={"units": {"supply": new}})
            )
        assert app.frozen_reason
        assert app.config is config
        assert app.drivers["supply"].unit is app.workers["supply"].unit is old
        assert app.limits_revision == {"supply": 0}


@pytest.mark.parametrize("layout", ["2230", "2220"])
async def test_frozen_refuses_all_but_turning_off(
    tmp_path, session, set_live_enabled, layout
):
    body = EXAMPLE.read_text()
    if layout == "2220":
        lines = body.splitlines()
        body = "\n".join(line for line in lines if not line.startswith("CH3"))
    app = from_file(write_bench(tmp_path, body), model=f"{layout}-30-1")
    sim = app.sims["supply"]
    blocked = {
        "supply_configure": {"channels": {"CH1": {"volts": 1.0}}},
        "supply_output_on": {
            "channels": ["CH1"],
            "expect": {"CH1": {"volts": 0.0, "amps": 0.1}},
            "timer_s": 10,
        },
        "supply_set_live": {
            "channel": "CH1",
            "volts": 1.0,
            "expect_before": {"volts": 0.0, "amps": 0.1},
            "timer_s": 10,
        },
        "command_set": {"instrument": "supply", "command": "VOLT 1"},
    }
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        result = await client.call_tool("supply_configure", blocked["supply_configure"])
        assert not result.is_error and sim.remote
        app.frozen_reason = "the rename could not be published"
        mark = len(sim.sent)
        for name, args in blocked.items():
            result = await client.call_tool(name, args)
            assert result.is_error and RESTART in text(result), (name, text(result))
        assert sim.sent[mark:] == []
        assert not app.journal.operations()
        with pytest.raises(ToolError, match="beamfind restart"):
            app.check_writable_bench()
        released = await client.call_tool("bench_release", {"instruments": ["supply"]})
        assert not released.is_error, text(released)
        await settle(app)
        assert not sim.remote
        sim.panel_set_vlimit("CH2", 10.0, True)
        sim.gone = True
        sim.gone = False
        for name in ("supply_output_off", "bench_safe"):
            commands.panel_on(sim, "CH1")
            assert sim.master
            result = await client.call_tool(name, {})
            assert not result.is_error, text(result)
            assert not sim.master
        assert sim.channels["CH2"].vlimit == 10.0
        status = await client.call_tool("supply_status", {})
        assert not status.is_error, text(status)
        assert status.structured_content["channels"]["CH1"]["live"] == "off"


async def test_frozen_refuses_command_live(fake_app, session):
    fake_app.frozen_reason = "the rename could not be published"
    async with connected(fake_app, "legacy", session) as client:
        result = await client.call_tool(
            "command_live", {"instrument": "fake", "command": "BOOS 5"}
        )
    assert result.is_error and RESTART in text(result)
    assert b"BOOST 5\n" not in commands.received(fake_app)


async def test_commit_check_refuses_when_freeze_follows_admission(
    tmp_path, session, monkeypatch
):
    app = from_file(write_bench(tmp_path))
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        sim = app.sims["supply"]
        sim.panel_set("CH1", volts=0.0, amps=0.1)
        intent = app.journal.intent

        def record_intent(*args, **kwargs):
            intent(*args, **kwargs)
            app.frozen_reason = "a second worker could not publish"

        monkeypatch.setattr(app.journal, "intent", record_intent)
        result = await client.call_tool(
            "supply_output_on",
            {
                "channels": ["CH1"],
                "expect": {"CH1": {"volts": 0.0, "amps": 0.1}},
                "timer_s": 10,
            },
        )
        assert result.is_error and RESTART in text(result)
        assert not sim.master
        assert len(app.journal.operations()) == 1


@pytest.mark.parametrize(
    ("failure", "new_ch1", "cap_ch1", "expected_ch1", "live_ch3"),
    [
        ("folder sync", 13.0, 20.0, 12, False),
        ("rename notification", 8.0, 20.0, 8, False),
        ("publication", 13.0, 7.0, 7, True),
    ],
)
async def test_frozen_connect_installs_only_candidate_caps(
    tmp_path, session, monkeypatch, failure, new_ch1, cap_ch1, expected_ch1, live_ch3
):
    body = EXAMPLE.read_text().replace(
        "CH3 = { volts = 0.0, amps = 0.1, supply_volts_cap = true }",
        "CH3 = { volts = 0.0, amps = 0.1, supply_volts_cap = false }",
    )
    assert body != EXAMPLE.read_text()
    path = write_bench(tmp_path, body)

    def fail(*args):
        raise OSError("the change stopped after the rename")

    app = from_file(
        path, **({"on_rename": fail} if failure == "rename notification" else {})
    )
    sim = app.sims["supply"]
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        candidate = edit_for(
            app,
            {
                "CH1": {"volts": new_ch1},
                "CH2": {"supply_volts_cap": False},
                "CH3": {"volts": 3.0, "supply_volts_cap": True},
            },
            kind="limits_raise",
        )
        with monkeypatch.context() as patch:
            if failure == "publication":
                patch.setattr(app, "_write_limits_record", fail)
            if failure == "folder sync":
                from beamfind import benchfile

                sync = benchfile._sync_folder

                def sync_folder(folder):
                    if folder == path.parent:
                        fail()
                    sync(folder)

                patch.setattr(benchfile, "_sync_folder", sync_folder)
            with pytest.raises(RenamedButUnfinished):
                app.commit_bench("supply", candidate, "frozen")
        assert app.frozen_reason
        assert path.read_bytes() == candidate.text
        assert not app.bench_file.unchanged()
        with pytest.raises(ToolError, match="beamfind restart"):
            app.check_writable_bench()

        sim.panel_set_vlimit("CH1", cap_ch1, not live_ch3)
        sim.panel_set_vlimit("CH2", 5.0, True)
        sim.panel_set_vlimit("CH3", 4.0, False)
        if live_ch3:
            commands.panel_on(sim, "CH3")
        sim.gone = True
        sim.gone = False
        mark = len(sim.sent)
        result = await client.call_tool("supply_status", {})
        assert not result.is_error, text(result)
        writes = [
            (sent.channel, sent.text)
            for sent in sim.sent[mark:]
            if sent.text.startswith("VOLTAGE:LIMIT")
            and "?" not in sent.text
            and not sent.discarded
        ]
        expected = [
            ("CH1", f"VOLTAGE:LIMIT {expected_ch1}"),
            ("CH1", "VOLTAGE:LIMIT:STATE ON"),
        ]
        if not live_ch3:
            expected += [
                ("CH3", "VOLTAGE:LIMIT 3"),
                ("CH3", "VOLTAGE:LIMIT:STATE ON"),
            ]
        assert writes == expected
        assert sim.channels["CH2"].vlimit == 5.0 and sim.channels["CH2"].vlimit_on
        assert result.structured_content["channels"]["CH2"]["vlimit"] == 5.0
        assert "taken back" not in text(result)


async def test_unmanaged_candidate_cap_is_reported_as_unmanaged(tmp_path, session):
    def fail(op_id):
        raise OSError("stopped before publication")

    app = from_file(write_bench(tmp_path), on_rename=fail)
    sim = app.sims["supply"]
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        candidate = edit_for(
            app, {"CH2": {"supply_volts_cap": False}}, kind="limits_raise"
        )
        with pytest.raises(RenamedButUnfinished):
            await submit_write(
                app,
                session,
                "supply",
                lambda: app.commit_bench("supply", candidate, "remove-cap"),
            )
        assert app.frozen_reason and sim.channels["CH2"].vlimit_on
        sim.gone = True
        sim.gone = False
        result = await client.call_tool("supply_status", {})
        assert not result.is_error, text(result)
        cap = result.structured_content["channels"]["CH2"]
        assert cap["vlimit"] == 6.0
        assert cap["cap"] == "found, not managed by Beamfind"


@pytest.mark.parametrize("reconnect", [False, True], ids=["existing", "reconnect"])
async def test_frozen_status_reads_old_layout_after_rename_failure(
    tmp_path, session, reconnect
):
    def fail_before_swap(op_id):
        raise OSError("injected failure before the swap can reject the new layout")

    body = EXAMPLE.read_text().replace('CH3 = "nothing"\n', "")
    path = write_bench(tmp_path, body)
    app = from_file(path, on_rename=fail_before_swap)
    sim = app.sims["supply"]

    def change_layout(doc):
        del doc["units"]["supply"]["limits"]["CH3"]
        set_limits(doc, "supply", "CH1", {"volts": 5.0})

    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        before = await client.call_tool("supply_status", {})
        assert not before.is_error, text(before)
        assert before.structured_content["channels"]["CH3"]["cap"] == "managed"
        generation = app.workers["supply"].state.generation
        checked = app.bench_file.prepare(
            "limits_lower", change_layout, in_force=app.config, allowed=anything
        )
        assert checked.config.units["supply"].limits.keys() == {
            "CH1",
            "CH2",
            "V1+V2",
            "I1+I2",
        }

        with pytest.raises(RenamedButUnfinished, match="failure before the swap"):
            await submit_write(
                app,
                session,
                "supply",
                lambda: app.commit_bench("supply", checked, "change-layout"),
            )
        assert app.frozen_reason
        assert app.limits_revision == {"supply": 0}
        assert path.read_bytes() == checked.text
        if reconnect:
            sim.gone = True
            sim.gone = False
        mark = len(sim.sent)
        after = await client.call_tool("supply_status", {})
        assert not after.is_error, text(after)
        assert app.workers["supply"].state.generation == generation + reconnect
        channels = after.structured_content["channels"]
        assert channels.keys() == {"CH1", "CH2", "CH3"}
        assert channels["CH3"]["cap"] == "managed"
        assert channels["CH1"]["vlimit"] == 12.0
        assert not [
            sent.text
            for sent in sim.sent[mark:]
            if sent.text.startswith("VOLTAGE:LIMIT") and "?" not in sent.text
        ]


@pytest.mark.parametrize(
    ("old", "new", "cap3", "expected"),
    [
        (policy(5), policy(12), True, ["CH1 volts 5 12"]),
        (policy(5, cap=False), policy("none", cap=False), True, ["CH1 volts 5 none"]),
        (policy(5), policy(5, cap=False), True, ["CH1 supply_volts_cap true false"]),
        (
            policy(5),
            policy(12),
            False,
            ["CH1 volts 5 12", "CH3 supply_volts_cap true false"],
        ),
        (policy(15), policy(12), True, []),
    ],
)
async def test_hand_raised_limit_noticed(tmp_path, session, old, new, cap3, expected):
    body = EXAMPLE.read_text()
    if not cap3:
        ch3 = "CH3 = { volts = 0.0, amps = 0.1, supply_volts_cap = "
        body = body.replace(f"{ch3}true", f"{ch3}false")
    ch1 = "CH1 = { volts = 12.0, amps = 1.0, supply_volts_cap = true }"
    volts = json.dumps(new["volts"])
    cap = json.dumps(new["supply_volts_cap"])
    path = write_bench(
        tmp_path,
        body.replace(
            ch1, f"CH1 = {{ volts = {volts}, amps = 1.0, supply_volts_cap = {cap} }}"
        ),
    )
    app = from_file(path)
    recorded = {
        name: dict(app.drivers["supply"].policy(name))
        for name in ("CH1", "CH2", "CH3", "V1+V2", "I1+I2")
    }
    recorded["CH1"] = old
    recorded["CH3"]["supply_volts_cap"] = True
    record(limits_record(tmp_path), {"supply": recorded})
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        notices = app.hand_raised.get("supply", [])
        assert len(notices) == len(expected), notices
        for line, parts in zip(notices, expected, strict=True):
            assert all(part in line for part in ("raised by hand", *parts.split()))
        status = await client.call_tool("supply_status", {})
        bench = await client.call_tool("bench_status", {})
        assert not status.is_error and not bench.is_error
        for line in notices:
            assert line in status.structured_content["notices"]
            assert line in bench.structured_content["units"][0]["notices"]

        candidate = edit_for(app, {"CH1": {"volts": 4.0}})
        written = app.commit_bench("supply", candidate, "clear-notice")
        assert written.sha256_after == candidate.sha256_after
        assert app.bench_file.unchanged()
        app.check_writable_bench()
        assert not app.hand_raised.get("supply")
        for name in ("supply_status", "bench_status"):
            status = await client.call_tool(name, {})
            assert not status.is_error and "raised by hand" not in text(status)


def journal_raise(app, path, outcome):
    state_dir = app.config.state_dir
    recorded = {
        name: dict(app.drivers["supply"].policy(name))
        for name in ("CH1", "CH2", "CH3", "V1+V2", "I1+I2")
    }
    recorded["CH1"] = policy(5.0)
    record(state_dir / "limits-written.json", {"supply": recorded})
    journal = Journal(state_dir)
    op_id = journal.new_op_id()
    after = path.read_bytes()
    before = after.replace(b"volts = 12.0", b"volts = 5.0")
    journal.intent(
        op_id,
        session=None,
        label="supply_limits_raise",
        unit="supply",
        generation=1,
        effect=Effect.ENERGIZE,
        route="prompt",
        grant_id=None,
        channels=["CH1"],
        values={},
        detail={
            "kind": "limits_raise",
            "before": {"CH1": policy(5.0)},
            "after": {"CH1": policy(12.0)},
            "reason": "changed wiring",
            "sha256_before": hashlib.sha256(before).hexdigest(),
            "sha256_after": hashlib.sha256(after).hexdigest(),
            "caps_read": {},
            "wiring": {},
        },
    )
    if outcome is not None:
        journal.outcome(op_id, outcome, {})


@pytest.mark.parametrize("outcome", [None, "done", "unknown"])
async def test_crash_between_rename_and_record_is_not_a_hand_raise(tmp_path, outcome):
    path = write_bench(tmp_path)
    app = from_file(path)
    journal_raise(app, path, outcome)
    async with running(app):
        assert not app.hand_raised.get("supply")
        assert json.loads(limits_record(tmp_path).read_text())["supply"][
            "CH1"
        ] == policy(12.0)


async def test_failed_intent_is_not_adopted(tmp_path):
    path = write_bench(tmp_path)
    app = from_file(path)
    journal_raise(app, path, "done")
    journal_raise(app, path, "failed")
    async with running(app):
        assert any("raised by hand" in line for line in app.hand_raised["supply"])
        assert json.loads(limits_record(tmp_path).read_text())["supply"][
            "CH1"
        ] == policy(5.0)


async def test_first_start_records_the_file(tmp_path):
    app = from_file(write_bench(tmp_path))
    limits_path = limits_record(tmp_path)
    assert not limits_path.exists()
    async with running(app):
        assert not app.hand_raised.get("supply")
        assert json.loads(limits_path.read_text()) == {
            "supply": {
                name: dict(app.drivers["supply"].policy(name))
                for name in ("CH1", "CH2", "CH3", "V1+V2", "I1+I2")
            },
        }


async def test_start_up_hash_is_of_the_parsed_bytes(tmp_path, monkeypatch):
    path = write_bench(tmp_path)
    original = path.read_bytes()
    rewritten = original.replace(b"volts = 12.0", b"volts = 9.0")
    assert original != rewritten
    read_bytes = Path.read_bytes
    reads = []

    def read_and_rewrite(self):
        raw = read_bytes(self)
        if self == path:
            reads.append(raw)
            self.write_bytes(rewritten)
        return raw

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", read_and_rewrite)
        _, config, app = daemon._build(
            daemon._parser().parse_args(["--config", str(path), "--simulate"])
        )
    assert reads == [original]
    assert config.units["supply"].limits["CH1"]["volts"] == 12.0
    assert app.bench_file.sha256 == hashlib.sha256(original).hexdigest()
    assert not app.bench_file.unchanged()
    with pytest.raises(ToolError, match="changed on disk"):
        app.check_writable_bench()


def test_builder_checks_candidates_with_the_services_drivers_dir(tmp_path):
    body = EXAMPLE.read_text().replace(
        'driver = "keithley2230"', 'driver = "dropin2230"'
    )
    target = write_bench(tmp_path, body)
    services = tmp_path / "service"
    drivers = services / "instruments"
    drivers.mkdir(parents=True)
    (drivers / "bench2230.py").write_text(DROP_IN)
    path = services / "bench.toml"
    path.symlink_to(target)
    app = from_file(path)
    candidate = edit_for(app, {"CH1": {"volts": 5.0}})
    assert candidate.config.units["supply"].driver == "dropin2230"


def test_builder_enables_rename_kill_hooks_only_in_simulate_mode(tmp_path, monkeypatch):
    from beamfind.benchfile import KILL_AFTER_RENAME_ENV, KILL_BEFORE_RENAME_ENV

    monkeypatch.setenv(KILL_BEFORE_RENAME_ENV, "1")
    monkeypatch.setenv(KILL_AFTER_RENAME_ENV, "1")
    path = write_bench(tmp_path)
    normal = daemon.build_app(path, drivers_dir=path.parent / daemon.DRIVERS_FOLDER)
    assert not normal.bench_file._kill_before_rename
    assert not normal.bench_file._kill_after_rename
    simulated = from_file(path)
    assert simulated.bench_file._kill_before_rename
    assert simulated.bench_file._kill_after_rename


async def test_start_up_syncs_parent_of_state_directory(
    tmp_path, unit_config, monkeypatch
):
    from beamfind import benchfile

    synced = []
    config = BenchConfig(units={"supply": unit_config()}, state_dir=tmp_path / "state")
    sync_folder = benchfile._sync_folder

    def sync(path):
        if path == tmp_path:
            assert config.state_dir.is_dir()
        synced.append(path)
        sync_folder(path)

    monkeypatch.setattr(benchfile, "_sync_folder", sync)
    async with running(App(config, simulate=True, boot=time.monotonic)):
        assert tmp_path in synced


async def test_start_up_syncs_all_new_state_directory_entries(tmp_path, monkeypatch):
    from beamfind import benchfile

    path = write_bench(tmp_path)
    parent = tmp_path / "new-parent"
    child = parent / "new-child"
    nested = child / "state"
    path.write_text(
        path.read_text().replace(
            json.dumps(str(tmp_path / "state")), json.dumps(str(nested)), 1
        )
    )
    app = from_file(path)
    calls = []
    sync = benchfile._sync_folder

    def observe_sync(folder):
        calls.append(folder)
        sync(folder)

    monkeypatch.setattr(benchfile, "_sync_folder", observe_sync)
    async with running(app):
        # Each new directory entry is synced from the existing parent downward.
        first_new_entry = calls.index(tmp_path)
        assert calls[first_new_entry : first_new_entry + 3] == [tmp_path, parent, child]
        assert nested.is_dir()


async def test_startup_retry_syncs_ancestor_left_by_failed_start(tmp_path, monkeypatch):
    from beamfind import benchfile

    path = write_bench(tmp_path)
    parent = tmp_path / "new-parent"
    nested = parent / "state"
    path.write_text(
        path.read_text().replace(
            json.dumps(str(tmp_path / "state")), json.dumps(str(nested)), 1
        )
    )
    sync_folder = benchfile._sync_folder

    def fail_first_parent_sync(folder):
        if folder == tmp_path:
            assert parent.is_dir()
            raise OSError(errno.EIO, "injected ancestor fsync failure")
        sync_folder(folder)

    monkeypatch.setattr(benchfile, "_sync_folder", fail_first_parent_sync)
    failed_app = from_file(path)
    with pytest.raises(OSError, match="injected ancestor fsync failure"):
        await failed_app.start()
    assert failed_app.journal is None and not failed_app.workers

    retry_syncs = []

    def observe_retry_sync(folder):
        sync_folder(folder)
        retry_syncs.append(folder)

    monkeypatch.setattr(benchfile, "_sync_folder", observe_retry_sync)
    async with running(from_file(path)):
        expected = list(reversed(nested.parents))
        assert retry_syncs[: len(expected)] == expected, retry_syncs
        assert (nested / "limits-written.json").is_file()


@pytest.mark.parametrize("malformed", ["{ This is not JSON", '{"supply": {"CH1": 7}}'])
async def test_malformed_limits_written_doesnt_crash_start_up(
    tmp_path, session, malformed
):
    app = from_file(write_bench(tmp_path))
    limits_path = limits_record(tmp_path)
    limits_path.parent.mkdir()
    limits_path.write_text(malformed)
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        status = await client.call_tool("supply_status", {})
        assert not status.is_error
        assert "couldn't compare" in text(status) and "limits-written.json" in text(
            status
        )
        assert json.loads(limits_path.read_text())["supply"]["CH1"] == policy(12.0)


def record_bad_cap(app, path):
    driver = app.drivers["supply"]
    policies = {name: dict(driver.policy(name)) for name in driver.unit.limits}
    policies["CH1"]["supply_volts_cap"] = 1
    record(path, {"supply": policies})


async def test_malformed_numeric_cap_is_rewritten_as_a_boolean(tmp_path):
    app = from_file(write_bench(tmp_path))
    path = limits_record(tmp_path)
    record_bad_cap(app, path)
    async with running(app):
        assert "couldn't compare limits-written.json" in app.hand_raised["supply"][0]
        assert json.loads(path.read_text())["supply"]["CH1"]["supply_volts_cap"] is True


async def test_malformed_baseline_repair_preserves_the_next_hand_raise(tmp_path):
    bench = write_bench(tmp_path)
    app = from_file(bench)
    record_bad_cap(app, limits_record(tmp_path))
    async with running(app):
        assert "couldn't compare limits-written.json" in app.hand_raised["supply"][0]

    bench.write_text(bench.read_text().replace("volts = 12.0", "volts = 13.0"))
    restarted = from_file(bench)
    async with running(restarted):
        notices = restarted.hand_raised["supply"]
        assert any("CH1 volts raised by hand" in line for line in notices), notices


def test_check_writable_bench_refuses_without_a_file(tmp_path, unit_config):
    app = App(
        BenchConfig(units={"supply": unit_config()}, state_dir=tmp_path / "state")
    )
    with pytest.raises(ToolError, match="this service has no bench file to write"):
        app.check_writable_bench()


@pytest.mark.parametrize("failure", ["swap", "rename notification"])
async def test_unfinished_rename_freezes_when_running_driver_validation_raises(
    tmp_path, session, monkeypatch, failure
):
    """Sol's second re-review: the freeze comes before the frozen cap targets, so a
    check of the candidate that raises can't skip it, and the targets stay the
    running policies (ruling F1 refined, as for a refused swap)."""

    def fail_rename(op_id):
        raise OSError("stopped before publication")

    path = write_bench(tmp_path)
    app = from_file(
        path, **({"on_rename": fail_rename} if failure == "rename notification" else {})
    )
    sim = app.sims["supply"]

    def fail_validation(unit):
        raise RuntimeError("running driver's validation crashed")

    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        candidate = edit_for(app, {"CH1": {"volts": 5.0}})
        monkeypatch.setattr(app.drivers["supply"], "validate_unit", fail_validation)
        with pytest.raises(RenamedButUnfinished):
            await submit_write(
                app,
                session,
                "supply",
                lambda: app.commit_bench("supply", candidate, "failed-validation"),
            )
        assert path.read_bytes() == candidate.text
        assert app.frozen_reason
        assert app.config.units["supply"].limits["CH1"]["volts"] == 12.0
        mark = len(sim.sent)
        result = await client.call_tool(
            "supply_configure", {"channels": {"CH1": {"volts": 6.0}}}
        )
        assert result.is_error and RESTART in text(result), text(result)
        assert not [s.text for s in sim.sent[mark:] if s.text.startswith("VOLTAGE ")]

        # A replug while frozen keeps the running caps: CH1's stays at 12 V, not
        # the candidate's 5 V.
        sim.gone = True
        sim.gone = False
        mark = len(sim.sent)
        status = await client.call_tool("supply_status", {})
        assert not status.is_error, text(status)
        assert status.structured_content["channels"]["CH1"]["vlimit"] == 12.0
        assert not [
            sent.text
            for sent in sim.sent[mark:]
            if sent.text.startswith("VOLTAGE:LIMIT") and "?" not in sent.text
        ]


@NOT_ROOT
async def test_startup_through_search_only_ancestor(tmp_path, caplog):
    """Sol's second re-review: an ancestor Beamfind didn't make, which it may
    search but not read, is skipped when start-up syncs the ancestors, and the
    skip is logged at debug level."""
    ancestor = tmp_path / "search-only"
    parent = ancestor / "writable"
    parent.mkdir(parents=True)
    state = parent / "state"
    path = write_bench(tmp_path)
    path.write_text(
        path.read_text().replace(
            json.dumps(str(tmp_path / "state")), json.dumps(str(state)), 1
        )
    )
    app = from_file(path)
    ancestor.chmod(0o111)
    try:
        with caplog.at_level("DEBUG", logger="beamfind.benchfile"):
            async with running(app):
                assert (state / "limits-written.json").is_file()
        skipped = [
            r
            for r in caplog.records
            if r.name == "beamfind.benchfile" and str(ancestor) in r.getMessage()
        ]
        assert [r.levelname for r in skipped] == ["DEBUG"], skipped
    finally:
        ancestor.chmod(0o700)


@NOT_ROOT
@pytest.mark.parametrize("unreadable", ["parent", "new parent"])
async def test_startup_fails_loudly_when_a_required_entry_cant_be_synced(
    tmp_path, unreadable
):
    """The state directory's own entry, and each entry start-up makes, are synced
    or start-up fails: only older ancestors are best-effort."""
    parent = tmp_path / "parent"
    parent.mkdir()
    state = parent / "state" if unreadable == "parent" else parent / "new" / "state"
    if unreadable == "parent":
        state.mkdir(mode=0o700)
    path = write_bench(tmp_path)
    path.write_text(
        path.read_text().replace(
            json.dumps(str(tmp_path / "state")), json.dumps(str(state)), 1
        )
    )
    app = from_file(path)
    parent.chmod(0o300)
    try:
        with pytest.raises(PermissionError):
            await app.start()
        assert app.journal is None and not app.workers
    finally:
        parent.chmod(0o700)


class UnformattableFailure(Exception):
    """A failure whose message itself can't be formatted."""

    def __str__(self):
        raise RuntimeError("cannot format post-rename failure")


async def configure_is_frozen(app, client, sim):
    """A configure above the renamed 5 V limit is refused with the restart text
    and writes no voltage."""
    mark = len(sim.sent)
    result = await client.call_tool(
        "supply_configure", {"channels": {"CH1": {"volts": 6.0}}}
    )
    writes = [s.text for s in sim.sent[mark:] if s.text.startswith("VOLTAGE ")]
    assert result.is_error and RESTART in text(result) and writes == [], (
        f"frozen_reason={app.frozen_reason!r}, is_error={result.is_error},"
        f" voltage writes={writes}"
    )


@pytest.mark.parametrize("failure", ["rename notification", "publish validation"])
async def test_post_rename_failure_with_broken_str_still_freezes(
    tmp_path, session, monkeypatch, failure
):
    """Sol's third re-review: an error whose message can't be formatted, after
    the rename, still freezes the service."""

    def fail(_):
        raise UnformattableFailure()

    path = write_bench(tmp_path)
    app = from_file(
        path, **({"on_rename": fail} if failure == "rename notification" else {})
    )
    sim = app.sims["supply"]
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        candidate = edit_for(app, {"CH1": {"volts": 5.0}})
        if failure == "publish validation":
            monkeypatch.setattr(app.drivers["supply"], "validate_unit", fail)
        with pytest.raises(RenamedButUnfinished):
            await submit_write(
                app,
                session,
                "supply",
                lambda: app.commit_bench("supply", candidate, "broken-error-text"),
            )
        assert path.read_bytes() == candidate.text
        assert app.config.units["supply"].limits["CH1"]["volts"] == 12.0
        await configure_is_frozen(app, client, sim)


async def test_post_rename_driver_system_exit_still_freezes(
    tmp_path, session, monkeypatch
):
    """Sol's third re-review: a BaseException after the rename, here SystemExit
    during publication, propagates as itself but still freezes the service."""

    def fail(_):
        raise SystemExit("driver requested exit during publication")

    path = write_bench(tmp_path)
    app = from_file(path)
    sim = app.sims["supply"]
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        candidate = edit_for(app, {"CH1": {"volts": 5.0}})
        monkeypatch.setattr(app.drivers["supply"], "validate_unit", fail)
        with pytest.raises(
            (RuntimeError, SystemExit, RenamedButUnfinished),
            match="driver requested exit",
        ):
            await submit_write(
                app,
                session,
                "supply",
                lambda: app.commit_bench("supply", candidate, "driver-system-exit"),
            )
        assert path.read_bytes() == candidate.text
        assert app.config.units["supply"].limits["CH1"]["volts"] == 12.0
        await configure_is_frozen(app, client, sim)


async def test_failed_publication_with_broken_str_keeps_running_cap_targets(
    tmp_path, session, monkeypatch
):
    """Sol's third re-review: a swap refused with an error that can't be
    formatted still counts as refused, so the running caps stay the targets."""
    path = write_bench(tmp_path)
    app = from_file(path)
    driver = app.drivers["supply"]
    sim = app.sims["supply"]
    validate = driver.validate_unit
    attempts = 0

    def fail_first(unit):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise UnformattableFailure()
        return validate(unit)

    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        candidate = edit_for(app, {"CH1": {"volts": 5.0}})
        monkeypatch.setattr(driver, "validate_unit", fail_first)
        with pytest.raises(RenamedButUnfinished):
            await submit_write(
                app,
                session,
                "supply",
                lambda: app.commit_bench("supply", candidate, "failed-publication-str"),
            )
        assert path.read_bytes() == candidate.text
        assert driver.unit.limits["CH1"]["volts"] == 12.0 and app.frozen_reason
        sim.gone = True
        sim.gone = False
        status = await client.call_tool("supply_status", {})
        assert not status.is_error, text(status)
        vlimit = status.structured_content["channels"]["CH1"]["vlimit"]
        assert vlimit == 12.0, (
            f"failed publication retried validation {attempts} times and"
            f" reconnected with cap {vlimit} V"
        )


async def test_startup_propagates_fsync_permission_error_after_successful_ancestor_open(
    tmp_path, monkeypatch
):
    """Sol's third re-review: only an ancestor that can't be opened is skipped; a
    PermissionError from fsync on a folder that opened still fails start-up."""
    ancestor = tmp_path / "ancestor"
    state = ancestor / "writable" / "state"
    state.parent.mkdir(parents=True)
    path = write_bench(tmp_path)
    path.write_text(
        path.read_text().replace(
            json.dumps(str(tmp_path / "state")), json.dumps(str(state)), 1
        )
    )
    fsync = os.fsync
    inode = ancestor.stat().st_ino

    def fail_ancestor_fsync(fd):
        if os.fstat(fd).st_ino == inode:
            raise PermissionError(errno.EPERM, "fsync blocked after open succeeded")
        return fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_ancestor_fsync)
    app = from_file(path)
    with pytest.raises(PermissionError, match="fsync blocked after open succeeded"):
        await app.start()
    assert app.journal is None and not app.workers


def two_units(tmp_path, *, supply_ch1=12.0):
    """A bench file with ``supply`` (CH1 at ``supply_ch1``) and ``second``, whose
    CH1 is 12 V; and the App on it."""
    body = EXAMPLE.read_text()
    second = body.replace("units.supply", "units.second").replace("1234567", "7654321")
    first = body.replace("volts = 12.0", f"volts = {supply_ch1}", 1)
    path = write_bench(tmp_path, first + "\n" + second)
    return path, from_file(path, second_serial="7654321")


def record_both(app, tmp_path, *, supply_ch1, second_ch1):
    """limits-written.json as Beamfind last wrote it, CH1 of each unit given."""
    recorded = {
        name: {
            ch: dict(app.drivers[name].policy(ch))
            for ch in ("CH1", "CH2", "CH3", "V1+V2", "I1+I2")
        }
        for name in ("supply", "second")
    }
    recorded["supply"]["CH1"] = policy(supply_ch1)
    recorded["second"]["CH1"] = policy(second_ch1)
    record(limits_record(tmp_path), recorded)


def journal_lower(app, path, unit="supply"):
    """An unfinished limits_lower of ``unit``'s CH1, 12 V to 5 V, whose renamed
    file is the one on disk: a crash after the rename, before the record."""
    journal = Journal(app.config.state_dir)
    journal.intent(
        journal.new_op_id(),
        session=None,
        label=f"{unit}_limits_lower",
        unit=unit,
        generation=1,
        effect=Effect.CONFIGURE,
        route="none",
        grant_id=None,
        channels=["CH1"],
        values={},
        detail={
            "kind": "limits_lower",
            "before": {"CH1": policy(12.0)},
            "after": {"CH1": policy(5.0)},
            "reason": "lowered",
            "sha256_before": "0" * 64,
            "sha256_after": hashlib.sha256(path.read_bytes()).hexdigest(),
        },
    )


async def test_adoption_after_one_units_crash_keeps_another_units_hand_raise(tmp_path):
    """Opus review I1: a crash after the rename of ``supply``'s lower adopts only
    ``supply``'s limits. ``second``'s CH1, raised by hand from the 5 V Beamfind
    wrote, keeps its notice, and its record keeps 5 V."""
    path, app = two_units(tmp_path, supply_ch1=5.0)
    record_both(app, tmp_path, supply_ch1=12.0, second_ch1=5.0)
    journal_lower(app, path)
    async with running(app):
        assert not app.hand_raised.get("supply")
        lines = app.hand_raised.get("second", [])
        assert any("CH1 volts raised by hand: 5.0 → 12.0" in n for n in lines), lines
        saved = json.loads(limits_record(tmp_path).read_text())
        assert saved["supply"]["CH1"] == policy(5.0)
        assert saved["second"]["CH1"] == policy(5.0)


async def test_one_units_swap_keeps_another_units_hand_raise(tmp_path, session):
    """Opus review: a limits change on ``supply`` clears only ``supply``'s
    hand-raise lines; ``second``'s stands, in its status too."""
    _, app = two_units(tmp_path)
    record_both(app, tmp_path, supply_ch1=5.0, second_ch1=5.0)
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        [second_line] = app.hand_raised["second"]
        assert app.hand_raised["supply"]
        candidate = edit_for(app, {"CH1": {"volts": 4.0}})
        await submit_write(
            app,
            session,
            "supply",
            lambda: app.commit_bench("supply", candidate, "lower-supply"),
        )
        assert not app.hand_raised.get("supply")
        assert app.hand_raised["second"] == [second_line]
        bench = await client.call_tool("bench_status", {})
        assert not bench.is_error, text(bench)
        units = {u["name"]: u for u in bench.structured_content["units"]}
        assert second_line in units["second"]["notices"]
        assert not any("by hand" in n for n in units["supply"]["notices"])
        saved = json.loads(limits_record(tmp_path).read_text())
        assert saved["second"]["CH1"] == policy(5.0)


async def test_hand_raise_lines_survive_a_reconnect(tmp_path, session):
    """Opus review: a hand-raise line stands across a replug."""
    path = write_bench(tmp_path)
    app = from_file(path)
    recorded = {
        name: dict(app.drivers["supply"].policy(name))
        for name in ("CH1", "CH2", "CH3", "V1+V2", "I1+I2")
    }
    recorded["CH1"] = policy(5.0)
    record(limits_record(tmp_path), {"supply": recorded})
    sim = app.sims["supply"]
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        [line] = app.hand_raised["supply"]
        generation = app.workers["supply"].state.generation
        sim.gone = True
        sim.gone = False
        status = await client.call_tool("supply_status", {})
        assert not status.is_error, text(status)
        assert app.workers["supply"].state.generation == generation + 1
        assert line in status.structured_content["notices"]
        bench = await client.call_tool("bench_status", {})
        assert line in bench.structured_content["units"][0]["notices"]


@pytest.mark.parametrize("failure", ["rename notification", "publication"])
async def test_status_says_the_service_is_frozen(
    tmp_path, session, monkeypatch, caplog, failure
):
    """Opus review I2: once a real failure after the rename freezes the service,
    the freeze is logged as an error with its reason, and bench_status and every
    unit's status say so, with the reason and the restart, with no reconnect."""

    def fail(*args):
        raise OSError("stopped before publication")

    body = EXAMPLE.read_text()
    second = body.replace("units.supply", "units.second").replace("1234567", "7654321")
    path = write_bench(tmp_path, body + "\n" + second)
    app = from_file(
        path,
        second_serial="7654321",
        **({"on_rename": fail} if failure == "rename notification" else {}),
    )
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        generations = {n: w.state.generation for n, w in app.workers.items()}
        candidate = edit_for(app, {"CH1": {"volts": 5.0}})
        if failure == "publication":
            monkeypatch.setattr(app, "_write_limits_record", fail)
        with (
            caplog.at_level("ERROR", logger="beamfind.app"),
            pytest.raises(RenamedButUnfinished),
        ):
            await submit_write(
                app,
                session,
                "supply",
                lambda: app.commit_bench("supply", candidate, "lower"),
            )
        reason = app.frozen_reason
        assert reason and "stopped before publication" in reason
        logged = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
        assert any(reason in m and "beamfind restart" in m for m in logged), logged

        def frozen(notices):
            return [n for n in notices if reason in n and "beamfind restart" in n]

        bench = await client.call_tool("bench_status", {})
        assert not bench.is_error, text(bench)
        assert len(frozen(bench.structured_content["notices"])) == 1
        for unit in bench.structured_content["units"]:
            assert len(frozen(unit["notices"])) == 1, unit["notices"]
        for name in ("supply_status", "second_status"):
            status = await client.call_tool(name, {})
            assert not status.is_error, text(status)
            assert len(frozen(status.structured_content["notices"])) == 1
        assert {n: w.state.generation for n, w in app.workers.items()} == generations


async def test_frozen_connect_reports_a_target_cap_it_couldnt_install(
    tmp_path, session
):
    """Opus review M1: after a failure before publication, a frozen connect that
    can't install the candidate's tighter cap on a live channel says so, and its
    notice isn't withdrawn in the same connect against the running policy."""

    def fail(op_id):
        raise OSError("stopped before publication")

    app = from_file(write_bench(tmp_path), on_rename=fail)
    sim = app.sims["supply"]
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        candidate = edit_for(app, {"CH1": {"volts": 5.0}})
        with pytest.raises(RenamedButUnfinished):
            await submit_write(
                app,
                session,
                "supply",
                lambda: app.commit_bench("supply", candidate, "lower"),
            )
        commands.panel_on(sim, "CH1")
        sim.gone = True
        sim.gone = False
        result = await client.call_tool("supply_status", {})
        assert not result.is_error, text(result)
        ch1 = result.structured_content["channels"]["CH1"]
        notices = result.structured_content["notices"]
        assert sim.channels["CH1"].vlimit == 12.0  # not installed: CH1 is live
        assert any("CH1 is on: its cap isn't installed" in n for n in notices), (
            ch1["cap"],
            ch1["vlimit"],
            notices,
        )


@pytest.mark.parametrize(
    ("stored", "volts", "said"),
    [
        (None, 8.0, "CH1's setpoint was 8 V, above its 5 V limit"),
        (4.0, 4.5, "CH1's setpoint was 4.5 V, above the 4 V cap"),
    ],
    ids=["above-the-target", "above-a-tighter-stored-cap"],
)
async def test_frozen_connect_says_when_its_cap_lowers_a_setpoint(
    tmp_path, session, stored, volts, said
):
    """The 2230 lowers a setpoint to a cap that goes active below it (bench
    2026-12-15). A frozen connect installing the candidate's tighter cap on an off
    channel reads the setpoint back and says so, naming the bound it installed for,
    not the running policy's; or, where it kept a tighter stored cap that was off,
    that cap."""

    def fail(op_id):
        raise OSError("stopped before publication")

    app = from_file(write_bench(tmp_path), on_rename=fail)
    sim = app.sims["supply"]
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        candidate = edit_for(app, {"CH1": {"volts": 5.0}})
        with pytest.raises(RenamedButUnfinished):
            await submit_write(
                app,
                session,
                "supply",
                lambda: app.commit_bench("supply", candidate, "lower"),
            )
        if stored is not None:
            sim.panel_set_vlimit("CH1", stored, False)
        sim.panel_set("CH1", volts=volts)
        sim.gone = True
        sim.gone = False
        result = await client.call_tool("supply_status", {})
        assert not result.is_error, text(result)
        ch1 = result.structured_content["channels"]["CH1"]
        notices = result.structured_content["notices"]
        cap = 5.0 if stored is None else stored
        assert (sim.channels["CH1"].vlimit, sim.channels["CH1"].volts) == (cap, cap)
        assert sim.channels["CH1"].vlimit_on
        assert ch1["volts_set"] == cap
        assert f"{said}; installing the cap lowered it to {cap:g} V" in notices, notices


async def test_a_unit_missing_from_the_record_gets_one_line(tmp_path):
    """Opus review M4: a unit added to the bench file since the record was
    written gets one line saying none of its limits are recorded yet, not a
    "couldn't compare" line per channel; and it is recorded now."""
    _, app = two_units(tmp_path)
    recorded = {
        ch: dict(app.drivers["supply"].policy(ch))
        for ch in ("CH1", "CH2", "CH3", "V1+V2", "I1+I2")
    }
    record(limits_record(tmp_path), {"supply": recorded})
    async with running(app):
        assert not app.hand_raised.get("supply")
        [line] = app.hand_raised["second"]
        assert "no limits are recorded" in line and "couldn't compare" not in line
        saved = json.loads(limits_record(tmp_path).read_text())
        assert saved["second"] == {
            ch: dict(app.drivers["second"].policy(ch))
            for ch in ("CH1", "CH2", "CH3", "V1+V2", "I1+I2")
        }


ADD_SUPPLY2 = {
    "instrument": "supply2",
    "after": {
        "driver": "keithley2230",
        "usb_serial": "7654321",
        "instrument_serial": "7654321",
        "wiring_date": "2026-12-19",
        "limits": LIMITS_2220,
        "wiring": WIRING_2220,
    },
    "reason": "a second supply",
}


async def test_startup_records_an_added_unit_quietly(tmp_path, session):
    """A file bench_file_edit wrote is Beamfind's own: at the next start the unit
    it added, which the limits record doesn't have yet, is recorded with no notice.
    ``supply``, which the record has, is compared as before: its standing
    hand-raise line, from before the edit, stays."""
    path = write_bench(tmp_path)
    first = from_file(path)
    recorded = {
        ch: dict(first.drivers["supply"].policy(ch))
        for ch in ("CH1", "CH2", "CH3", "V1+V2", "I1+I2")
    }
    recorded["CH1"] = policy(5.0)
    record(limits_record(tmp_path), {"supply": recorded})
    async with (
        running(first, session),
        connected(first, "legacy", session) as client,
    ):
        await settle(first)
        [line] = first.hand_raised["supply"]
        added = await client.call_tool("bench_file_edit", ADD_SUPPLY2)
        assert not added.is_error, text(added)
    second = from_file(path)
    async with running(second):
        assert "supply2" in second.drivers
        assert "supply2" not in second.hand_raised
        assert second.hand_raised["supply"] == [line]
        saved = json.loads(limits_record(tmp_path).read_text())
        assert saved["supply"]["CH1"] == policy(5.0)
        assert saved["supply2"] == {
            ch: dict(second.drivers["supply2"].policy(ch)) for ch in LIMITS_2220
        }


# Drop-in serial drivers whose simulator builders differ only in how they take a
# clock, each annotated with a name that exists only for a type checker: building
# its signature must not evaluate the annotations, and the App passes its clock
# only where a keyword can take it.
HIDDEN_BUILDER = '''\
import time
from typing import TYPE_CHECKING

from tests.instruments.test_base import SerialMeter, _simulated_meter

if TYPE_CHECKING:
    from beamfind.sim.fluke45 import SimDMM4020


{builder}


class DropInMeter(SerialMeter):
    """The tests' serial driver, as a drop-in file."""

    model = "serialmeter"
    simulator = build
'''
CALL = "    return _simulated_meter(unit, state_file, kill_after, stall_after{})"
# Each builder's signature after the four positionals, its body's extra arguments,
# and whether the App gives it a clock.
BUILDERS = {
    "keyword": (", clock=time.monotonic", ", clock=clock", True),
    "keyword_only": (", *, clock: Clock = time.monotonic", ", clock=clock", True),
    "var_keyword": (", **options: Clock", ", **options", True),
    "positional_only": (", clock=None, /", "", False),
    "no_clock": ("", "", False),
}


@pytest.mark.parametrize("shape", list(BUILDERS))
def test_app_gives_its_clock_to_a_simulator_that_takes_one(tmp_path, shape):
    rest, passed, takes_clock = BUILDERS[shape]
    builder = (
        f"def build(unit, state_file, kill_after, stall_after{rest}) -> SimDMM4020:\n"
        + CALL.format(passed)
    )
    path = write_bench(tmp_path, EXAMPLE.read_text() + SERIAL_UNIT_TABLE)
    folder = path.parent / daemon.DRIVERS_FOLDER
    folder.mkdir()
    (folder / "serialmeter.py").write_text(HIDDEN_BUILDER.format(builder=builder))
    app = from_file(path)
    meter = app.sims["meter"]
    assert isinstance(meter, SimDMM4020)
    meter.turn("rate", "M")
    [when] = {event.t for event in meter.log if event.origin == "panel"}
    assert (when == app.monotonic()) is takes_clock, (when, app.monotonic())


@pytest.mark.parametrize("driver", ["serialmeter", "fluke45"])
async def test_app_simulates_a_serial_unit(tmp_path, session, driver):
    """A unit on a serial driver runs simulated: its driver's simulator builds the
    instrument at the cable's far end, once, on the App's own clock, and each open
    puts a SerialTransport and a simulated serial port at the unit's line settings
    around it, with the family's stream test from its framing, as its own
    open_transport passes it. With the tests' serial driver, a meter streaming PRINT
    readings has them set aside as stream lines, never taken as a reply; the shipped
    meter family's connect sequence stops the stream (PRINT 0) before anything
    reads."""
    table = SERIAL_UNIT_TABLE.replace('driver = "serialmeter"', f'driver = "{driver}"')
    path = write_bench(tmp_path, EXAMPLE.read_text() + table)
    folder = path.parent / daemon.DRIVERS_FOLDER
    folder.mkdir()
    (folder / "serialmeter.py").write_text(SERIAL_DROP_IN)
    app = from_file(path)
    built = app.sims["meter"]
    assert isinstance(built, SimDMM4020)
    unit = app.config.units["meter"]
    assert built.state.serial == unit.instrument_serial
    assert built.state.line_settings == app.drivers["meter"].line_settings_for(unit)
    # The meter the App built streams every reading at rate M (one every 50 ms, from
    # about 1.1 s after the rate changes), as PRINT 1 left it: on the App's fake
    # clock, so the readings come as the App's time passes.
    meter = built
    meter.turn("rate", "M")
    meter.turn("print_rate", 1)
    panel = [event.t for event in meter.log if event.origin == "panel"]
    assert panel and set(panel) == {app.monotonic()}  # the App's time, not the host's
    async with running(app, session):
        await settle(app)
        worker = app.workers["meter"]
        assert worker.state.health is Health.OK, worker.state.health_reason

        def read_status(ctx) -> tuple[str, list]:
            ctx.query("common.esr")
            app.sleep(6.0)  # readings start, and stream meanwhile
            return ctx.query("common.esr"), ctx.transport.take_unsolicited()

        reply, aside = await worker.submit(
            read_status,
            label="read the event status",
            authority=Authority(session.token, session.label, "none"),
            writes=False,
            deadline_s=30,
        )
        assert 0 <= int(reply) <= 255
        if driver == "fluke45":
            # The shipped family's connect sequence stops the stream (PRINT 0)
            # before anything reads, so nothing streams to be set aside.
            assert aside == [] and meter.state.print_rate == 0, aside
        else:
            assert aside and {kind for kind, _ in aside} == {"stream"}, aside
    # The open's Ctrl-C came first, then the identity query, then the queries.
    lines = [
        event.detail.get("text") if event.kind == "line" else event.kind
        for event in meter.log
        if event.kind in ("clear", "line")
    ]
    if driver == "fluke45":
        # (A meter just powered up reports bit 7, so it is identified again.)
        assert lines[:3] == ["clear", "*IDN?", "*ESR?"], lines
        assert lines.index("PRINT 0") < lines.index("LOCS") < len(lines) - 2, lines
        assert lines[-2:] == ["*ESR?", "*ESR?"], lines
    else:
        assert lines == ["clear", "*IDN?", "*ESR?", "*ESR?"]
