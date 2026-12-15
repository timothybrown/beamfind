"""Bench-file publication, frozen workers and the recorded limits at start-up."""

import hashlib
import json
from pathlib import Path

import pytest

from beamfind import daemon
from beamfind.app import App
from beamfind.bench_tools import _envelope_problems
from beamfind.benchfile import RenamedButUnfinished, set_limits
from beamfind.config import BenchConfig, ChannelLimit, ConfigError
from beamfind.effects import Effect
from beamfind.instruments.base import ToolError
from beamfind.journal import Journal
from beamfind.workers import Authority, Refused
from tests import test_command_tools as commands
from tests.conftest import FakeClock
from tests.test_benchfile import DROP_IN, anything
from tests.test_benchfile import write_bench as write_test_bench
from tests.test_server import connected, running, settle, sim_on, text

pytestmark = pytest.mark.anyio

session = commands.session
fake_app = commands.fake_app
EXAMPLE = Path(__file__).parent / "fixtures" / "bench.toml"
RESTART = "a bench-file change couldn't be completed in memory: run beamfind restart"


def write_bench(tmp_path, body=None):
    return write_test_bench(tmp_path, EXAMPLE.read_text() if body is None else body)


def from_file(path, **options):
    clock = FakeClock()
    return daemon.build_app(
        path,
        drivers_dir=path.parent / daemon.DRIVERS_FOLDER,
        simulate=True,
        sims={"supply": sim_on(clock)},
        monotonic=clock.monotonic,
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
    return {"volts": volts, "amps": 1.0, "supply_volts_cap": cap}


def edit_for(app, policies, *, kind="limits_lower"):
    def edit(doc):
        for channel, fields in policies.items():
            set_limits(doc, "supply", channel, fields)

    return app.bench_file.prepare(kind, edit, in_force=app.config, allowed=anything)


async def test_swap_reaches_every_holder(tmp_path):
    app = from_file(write_bench(tmp_path))
    async with running(app):
        await settle(app)
        candidate = edit_for(app, {"CH1": {"volts": 5.0}})
        assert app.limits_revision == {"supply": 0}
        app.swap_unit("supply", candidate.config)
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


async def test_two_units_swaps_dont_undo_each_other(tmp_path, unit_config):
    config = BenchConfig(
        units={"supply": unit_config(), "second": unit_config(name="second")},
        state_dir=tmp_path / "state",
    )
    app = App(config, simulate=True)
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


async def test_frozen_refuses_all_but_turning_off(tmp_path, session, set_live_enabled):
    app = from_file(write_bench(tmp_path))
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
        "command_set": {"unit": "supply", "command": "VOLT 1"},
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
        released = await client.call_tool("bench_release", {"units": ["supply"]})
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
            "command_live", {"unit": "fake", "command": "BOOS 5"}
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


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        (policy(5), policy(12), ("volts", "5", "12")),
        (policy(5, cap=False), policy("none", cap=False), ("volts", "5", "none")),
        (policy(5), policy(5, cap=False), ("supply_volts_cap", "true", "false")),
        (policy(15), policy(12), ()),
    ],
)
async def test_hand_raised_limit_noticed(tmp_path, session, old, new, expected):
    body = EXAMPLE.read_text()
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
        name: dict(app.drivers["supply"].policy(name)) for name in ("CH1", "CH2", "CH3")
    }
    recorded["CH1"] = old
    record(limits_record(tmp_path), {"supply": recorded})
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        notices = app.hand_raised.get("supply", [])
        if expected:
            [line] = notices
            assert all(part in line for part in ("CH1", "raised by hand", *expected))
        else:
            assert not notices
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
        name: dict(app.drivers["supply"].policy(name)) for name in ("CH1", "CH2", "CH3")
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
                for name in ("CH1", "CH2", "CH3")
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
    async with running(App(config, simulate=True)):
        assert tmp_path in synced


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


def test_check_writable_bench_refuses_without_a_file(tmp_path, unit_config):
    app = App(
        BenchConfig(units={"supply": unit_config()}, state_dir=tmp_path / "state")
    )
    with pytest.raises(ToolError, match="this service has no bench file to write"):
        app.check_writable_bench()
