"""Lowering a running supply's limits through the server and its real file writer."""

import asyncio
import hashlib
import threading
from contextlib import asynccontextmanager

import pytest

from beamfind import daemon
from beamfind.app import App
from beamfind.benchfile import BenchFileChanged
from beamfind.config import ChannelLimit, load_bench
from beamfind.effects import Effect
from beamfind.instruments.base import CallContext, ToolError
from beamfind.journal import JournalError
from beamfind.sim.keithley2230 import Sim2230
from beamfind.transports.base import DeadlineExceeded
from beamfind.workers import Authority, Refused, SequenceContext, TurnOffFirst
from tests import test_server as server
from tests.conftest import FakeClock
from tests.instruments.test_supply_limits_raise import (
    CAP_STOPS,
    STOPPED_AS,
    optional_before_off,
    raise_to,
    stop_after_command,
    with_a_turn_off_waiting,
)
from tests.output_audit import check_off, check_stop
from tests.test_app_swap import EXAMPLE, edit_for, submit_write, write_bench
from tests.test_command_tools import panel_on
from tests.test_server import connected, running, settle, text, wait_for

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("output_audit")]
session = server.session
LOWER = "supply_limits_lower"
CHANGE = {"CH1": {"volts": 4}}


@pytest.fixture(params=["2230", "2220"])
def layout(request):
    return request.param


class NoticeSim(Sim2230):
    """Audit the whole transition log, including startup and gaps between calls."""

    checked = 0

    def check_edges(self, expected=()):
        self.tick()
        end = len(self.transitions)
        edges = [
            (t.origin, t.field, t.channel)
            for t in self.transitions[self.checked : end]
            if t.new and t.field in ("master", "live")
        ]
        assert edges == list(expected)
        self.checked = end

    def panel_on(self, *channels):
        self.check_edges()
        self.panel_press_output()
        self.check_edges(
            [("panel", "master", None), *(("panel", "live", ch) for ch in channels)]
        )

    async def approved_on(self, client, args):
        self.check_edges()
        result = await client.call_tool("supply_output_on", args)
        self.check_edges([("server", "master", None), ("server", "live", "CH1")])
        return result


@pytest.fixture
def bench(tmp_path, layout, session):
    @asynccontextmanager
    async def start(
        *, volts=5.0, managed=True, file=True, second=False, audit=False, **options
    ):
        body = EXAMPLE.read_text().replace("volts = 12.0", f"volts = {volts}")
        body = body.replace("volts = 6.0", "volts = 30.0").replace(
            "volts = 0.0", "volts = 5.0"
        )
        if layout == "2220":
            body = "\n".join(
                line for line in body.splitlines() if not line.startswith("CH3")
            )
        if not managed:
            body = body.replace(", supply_volts_cap = true", "")
        clock = FakeClock()
        model = f"{layout}-30-1"
        simulator = NoticeSim if audit else Sim2230
        sim = simulator(model=model, clock=clock.monotonic)
        sims = {"supply": sim}
        if second:
            body += "\n" + body.replace("units.supply", "units.second").replace(
                "1234567", "7654321"
            )
            sims["second"] = Sim2230(
                model=model, clock=clock.monotonic, serial="7654321"
            )
        path = write_bench(tmp_path, body)
        kwargs = {
            "simulate": True,
            "sims": sims,
            "monotonic": clock.monotonic,
            "sleep": clock.sleep,
            "wall": clock.wall,
            "hand_back_poll_s": options.pop("hand_back_poll_s", None),
        }
        if file:
            app = daemon.build_app(
                path, drivers_dir=tmp_path / daemon.DRIVERS_FOLDER, **kwargs, **options
            )
        else:
            app = App(load_bench(path), **kwargs)
        async with running(app, session), connected(app, "legacy", session) as client:
            await settle(app)
            yield app, sim, path, client
        if audit:
            sim.check_edges()

    return start


async def lower(client, limits=CHANGE, **extra):
    return await client.call_tool(LOWER, {"limits": limits, **extra})


def no_change(app, path, original):
    assert path.read_bytes() == original
    assert app.limits_revision["supply"] == 0
    assert app.journal.operations() == []


def grant(app, session, volts=5, amps=0.1):
    return app.arming.grant(
        session,
        "test",
        {"supply": {"CH1": ChannelLimit(volts=volts, amps=amps)}},
        5,
        {"supply": app.workers["supply"].state.generation},
    )


async def test_lower_writes_file_and_memory(bench, layout):
    channel = "CH3" if layout == "2230" else "CH1"
    async with bench() as (app, _sim, path, client):
        original = path.read_bytes()
        result = await lower(client, {channel: {"volts": 3.0}}, reason="breadboard")
        assert not result.is_error, text(result)
        data = result.structured_content
        assert path.read_bytes() == original.replace(
            f"{channel} = {{ volts = 5.0".encode(),
            f"{channel} = {{ volts = 3.0".encode(),
        )
        assert app.drivers["supply"].ceilings(channel).volts == 3
        assert app.limits_revision["supply"] == 1
        [op] = app.journal.operations()
        assert op["status"] == "done" and op["op_id"] == data["op_id"]
        assert (op["effect"], op["route"], op["values"]) == ("CONFIGURE", "none", {})
        assert data["before"][channel]["volts"] == 5
        assert data["after"][channel]["volts"] == 3
        assert op["detail"] == {
            "kind": "limits_lower",
            "before": data["before"],
            "after": data["after"],
            "reason": "breadboard",
            "sha256_before": hashlib.sha256(original).hexdigest(),
            "sha256_after": hashlib.sha256(path.read_bytes()).hexdigest(),
        }
        assert op["outcome_detail"]["file"] == "written"
        assert op["outcome_detail"]["caps"] == data["caps"]
        log = await client.call_tool("bench_log", {})
        assert any(
            r["type"] == "limits" and r["op_id"] == op["op_id"]
            for r in log.structured_content["records"]
        )


async def test_lower_refuses_a_raise(bench):
    async with bench() as (app, _sim, path, client):
        original = path.read_bytes()
        for change in (
            {"CH1": {"volts": 6}},
            {"CH1": {"volts": "none"}},
            {"CH2": {"volts": "none"}},
            {"CH1": {"supply_volts_cap": False}},
            {"CH1": {"volts": 6}, "CH2": {"volts": 4}},
        ):
            result = await lower(client, change)
            assert result.is_error and "supply_limits_raise" in text(result)
            no_change(app, path, original)


async def test_lower_that_changes_nothing(bench):
    async with bench() as (app, sim, path, client):
        original = path.read_bytes()
        sim.panel_set_vlimit("CH1", 4.0, True)
        sim.gone = True
        sim.gone = False
        stopped = await client.call_tool("bench_safe", {})
        check_stop(sim, stopped, "bench_safe")
        assert not stopped.is_error, text(stopped)
        limits = {"CH1": {"volts": 5}, "CH2": {"amps": 0.1}}
        result = await lower(client, limits)
        assert result.is_error
        assert "nothing changes in the bench file's limits" in text(result)
        assert "CH1 cap 4.0 V" in text(result) and "kept" in text(result)
        # The notice still stands in status, but setup didn't run on this call.
        again = await lower(client, limits)
        assert again.is_error and "CH1 cap" not in text(again)
        no_change(app, path, original)


async def test_lower_refuses_bad_input(bench, layout):
    async with bench(volts='"none"', managed=False) as (app, sim, path, client):
        original = path.read_bytes()
        if layout == "2220":
            mark = len(sim.sent)
            result = await lower(client, {"CH3": {"volts": 3}})
            assert result.is_error and "CH3" in text(result)
            assert sim.sent[mark:] == []
        for change in (
            {"supply_amps_cap": True},
            {"supply_volts_cap": True},
            {"volts": -1},
            {"volts": 31},
            {"volts": True},
            {"volts": 2**53 + 1},
            {"supply_volts_cap": 1},
        ):
            result = await lower(client, {"CH1": change})
            assert result.is_error and "CH1" in text(result), text(result)
        for args in ({"limits": {}}, {"reason": "a\nb"}, {"reason": "a" * 201}):
            result = await client.call_tool(LOWER, {"limits": CHANGE, **args})
            assert result.is_error and "invalid arguments" in text(result)
        # NaN isn't JSON. Exercise the typed handler without the protocol encoder.
        spec = app.registry.get(LOWER)
        call = CallContext(
            server.current_session.get(), app, Authority("test", "test", "none"), None
        )
        with pytest.raises(ToolError):
            await spec.handler(
                call, spec.input_model(limits={"CH1": {"volts": float("nan")}})
            )
        no_change(app, path, original)


async def test_lower_checks_changed_channels_setpoints(bench):
    async with bench(volts=12.0) as (app, sim, path, client):
        original = path.read_bytes()
        sim.panel_set("CH1", volts=6, amps=0.4)
        mark = len(sim.sent)
        for change, value in (({"volts": 5}, "6 V"), ({"amps": 0.3}, "0.4 A")):
            result = await lower(client, {"CH1": change})
            assert result.is_error and value in text(result)
            assert "CH1" in text(result) and "supply_configure" in text(result)
            assert "no less than" in text(result) and "off" in text(result)
        assert sim.channels["CH1"].volts == 6
        assert sim.channels["CH1"].vlimit == 12
        sim.panel_set("CH1", volts=3)
        panel_on(sim, "CH2")
        sim.garble_next("VOLTAGE?")
        unread = await lower(client)
        message = text(unread)
        assert unread.is_error and "CH1's volts setpoint couldn't be read" in message
        assert "the limits weren't lowered and the bench file wasn't changed" in message
        # This refusal has no cap readback to refresh the preflight snapshot.
        await assert_live_without_timer(client, "CH2")
        no_change(app, path, original)
        sim.panel_set("CH2", amps=0.4)
        result = await lower(client, {**CHANGE, "CH2": {"volts": 30}})
        assert not result.is_error, text(result)
        assert set(result.structured_content["after"]) == {"CH1"}
        reads = [s for s in sim.sent[mark:] if s.text in ("VOLTAGE?", "CURRENT?")]
        assert reads and all(s.channel == "CH1" and s.remote for s in reads)


async def test_lower_refuses_unknown_preflight_output(bench, monkeypatch):
    async with bench() as (app, sim, path, client):
        before = path.read_bytes()
        prepared = []
        prepare = app.bench_file.prepare

        def observe(*args, **kwargs):
            prepared.append(True)
            return prepare(*args, **kwargs)

        monkeypatch.setattr(app.bench_file, "prepare", observe)
        sim.garble_next("CHANNEL:OUTPUT?")
        result = await lower(client)
        assert result.is_error, (
            "lower wrote the file with an unreadable CH1 output state"
        )
        message = text(result)
        assert "CH1's output state couldn't be read" in message
        assert "the limits weren't lowered and the bench file wasn't changed" in message
        assert not prepared
        no_change(app, path, before)


@pytest.mark.parametrize(
    "preopen", [False, True], ids=["reopen-in-lower", "setup-pending-after-safe"]
)
async def test_unknown_preflight_refusal_accounts_for_reconnect_setup(
    bench, layout, monkeypatch, preopen
):
    async with bench() as (app, sim, path, client):
        before = path.read_bytes()
        driver = app.drivers["supply"]
        worker = app.workers["supply"]
        generation = worker.state.generation
        sim.panel_set_vlimit("CH1", 5.0, False)
        sim.panel_set("CH1", volts=8.0)
        channel = sim.channels["CH1"]
        sim.gone = True
        sim.gone = False
        if preopen:
            stopped = await client.call_tool("bench_safe", {})
            check_stop(sim, stopped, "bench_safe")
            assert not stopped.is_error, text(stopped)
            assert stopped.structured_content["all_off"]
            assert worker.state.generation == generation + 1
            assert worker.state.connected and not worker._on_connect_done
        assert not channel.vlimit_on and channel.volts == 8.0
        read_selected = driver._read_selected

        def garble_preflight(ctx, channels):
            # Let setup finish before spoiling the lower's own output reading.
            sim.garble_next("CHANNEL:OUTPUT?")
            return read_selected(ctx, channels)

        monkeypatch.setattr(driver, "_read_selected", garble_preflight)
        result = await lower(client, {"CH1": {"amps": 0.2}})
        message = text(result)
        assert result.is_error, message
        assert worker.state.generation == generation + 1
        assert channel.vlimit_on and channel.volts == 5.0
        no_change(app, path, before)
        assert (
            f"CH1's output state couldn't be read on the {layout}, so the limits"
            " weren't lowered and the bench file wasn't changed"
        ) in message
        assert "nothing was changed" not in message
        assert "CH1's setpoint was 8 V" in message
        assert "installing the cap lowered it to 5 V" in message
        assert "CH1 cap 5.0 V (off) → 5.0 V (on)" in message


@pytest.mark.parametrize("live", [False, True])
async def test_lower_installs_a_managed_cap(bench, layout, live):
    channel = "CH3" if layout == "2230" else "CH1"
    async with bench() as (_app, sim, _path, client):
        if live:
            panel_on(sim, channel)
        mark = len(sim.sent)
        result = await lower(client, {channel: {"volts": 3.0}})
        assert not result.is_error, text(result)
        data = result.structured_content
        state = sim.channels[channel]
        assert data["caps"][channel] == {
            "vlimit": 5 if live else 3,
            "on": True,
            "managed": True,
        }
        if live:
            assert state.vlimit == 5
            waits = (
                f"{channel} is on: its cap isn't installed until it's off."
                f" The target for {channel} is 3 V"
            )
            assert any(n.startswith(waits) for n in data["notices"]), data["notices"]
            assert not any(s.text.startswith("VOLTAGE:LIMIT ") for s in sim.sent[mark:])
            off = await client.call_tool("supply_output_off", {})
            check_stop(sim, off)
            assert not off.is_error, text(off)
            refused = await client.call_tool(
                "supply_configure", {"channels": {channel: {"volts": 3.5}}}
            )
            assert refused.is_error and "3.0 V" in text(refused), text(refused)
            on = await client.call_tool(
                "supply_output_on",
                {
                    "channels": [channel],
                    "expect": {channel: {"volts": 1, "amps": 0.1}},
                    "timer_s": 10,
                },
            )
            assert not on.is_error, text(on)
        assert state.vlimit == 3 and state.vlimit_on
        commands = [s.text for s in sim.sent[mark:] if s.channel == channel]
        assert (
            "VOLTAGE:LIMIT:STATE?"
            in commands[commands.index("VOLTAGE:LIMIT:STATE ON") + 1 :]
        )


async def test_a_live_channels_waiting_cap_stays_said_when_memory_refuses_a_lower(
    bench, layout, monkeypatch
):
    """The safety property test: a lower renames the file, but the running driver
    refuses the new limits, so the service freezes with the old ones as its
    targets. The lower still asks for the new cap, and the notice that a live
    channel's waits stands in the unit's status until a restart, though the old
    cap is within the old target."""
    channel = "CH3" if layout == "2230" else "CH1"
    async with bench() as (app, sim, _path, client):
        panel_on(sim, channel)

        def refuse(unit):
            raise RuntimeError("the swap refused")

        monkeypatch.setattr(app.drivers["supply"], "replace_unit", refuse)
        result = await lower(client, {channel: {"volts": 3.0}})
        assert result.is_error and app.frozen_reason is not None, text(result)
        waits = f"{channel} is on: its cap isn't installed until it's off"
        assert waits in text(result)
        assert sim.channels[channel].vlimit == 5
        notices = app.workers["supply"].state.notices
        assert any(n.startswith(waits) for n in notices), notices


async def test_lower_turns_a_cap_on(bench):
    async with bench(managed=False) as (_app, sim, _path, client):
        result = await lower(client, {"CH1": {"supply_volts_cap": True}})
        assert not result.is_error, text(result)
        assert sim.channels["CH1"].vlimit_on and sim.channels["CH1"].vlimit == 5


async def test_lower_ends_exceeding_grants(bench):
    async with bench() as (app, _sim, _path, client):
        high = grant(app, "high")
        current = grant(app, "current", 4, 0.4)
        kept = grant(app, "kept", 4)
        result = await lower(client, {"CH1": {"volts": 4, "amps": 0.3}})
        assert not result.is_error, text(result)
        assert set(result.structured_content["grants_ended"]) == {high.id, current.id}
        assert app.arming.active("kept") == kept
        assert app.arming.active("high") is app.arming.active("current") is None


async def test_lower_ends_grants_before_cap_io(bench, monkeypatch):
    async with bench() as (app, _sim, _path, client):
        high = grant(app, "high")
        driver = app.drivers["supply"]
        observed = []

        def fail(ctx, *args):
            observed.append(
                (app.arming.active("high"), driver.ceilings("CH1").volts, ctx.op_id)
            )
            raise ToolError("cap write failed")

        monkeypatch.setattr(driver, "_write_cap", fail)
        result = await lower(client)
        assert observed == [(None, 4, None)]
        assert not result.is_error, text(result)
        assert result.structured_content["grants_ended"] == [high.id]
        assert any(
            "cap write failed" in n for n in result.structured_content["notices"]
        )


ARM = {
    "label": "review",
    "minutes": 5,
    "envelope": {"supply": {"CH1": {"volts": 10.0, "amps": 0.1}}},
}


async def test_arm_cannot_publish_a_grant_above_a_limit_lowered_while_waiting(
    bench, session, monkeypatch
):
    async with bench(volts=12.0) as (app, _sim, _path, client):
        worker = app.workers["supply"]
        ensure_identified = worker.ensure_identified
        candidate = edit_for(app, {"CH1": {"volts": 5.0}})

        async def publish_before_identifying():
            await submit_write(
                app,
                session,
                "supply",
                lambda: app.commit_bench("supply", candidate, "lower-during-arm"),
            )
            return await ensure_identified()

        monkeypatch.setattr(worker, "ensure_identified", publish_before_identifying)
        result = await client.call_tool("bench_arm", ARM)
        assert app.drivers["supply"].ceilings("CH1").volts == 5.0
        assert result.is_error
        assert (
            "the instrument's limits changed while the grant was checked: arm again"
            in text(result)
        )
        assert "Nothing was granted, and" in text(result)
        assert app.arming.active(session.token) is None


async def test_arm_racing_a_lower(bench, session, monkeypatch):
    async with bench(volts=12.0) as (app, _sim, _path, client):
        worker = app.workers["supply"]
        ensure = worker.ensure_identified

        async def lower_first():
            changed = await lower(client)
            assert not changed.is_error, text(changed)
            return await ensure()

        monkeypatch.setattr(worker, "ensure_identified", lower_first)
        result = await client.call_tool("bench_arm", ARM)
        assert app.limits_revision["supply"] == 1
        assert result.is_error and "arm again" in text(result)
        assert app.arming.active(session.token) is None


async def test_grant_checks_still_under_lock(bench):
    async with bench() as (app, _sim, _path, _client):
        old = grant(app, "prior")
        checked = []

        def stale():
            checked.append(app.arming._lock.locked())
            return False

        with pytest.raises(ValueError, match="limits changed") as caught:
            app.arming.grant(
                "prior", "new", old.envelope, 5, old.generations, still=stale
            )
        assert type(caught.value) is ValueError
        assert checked == [True] and app.arming.active("prior") is None


async def test_lower_refused_when_file_changed(bench):
    async with bench() as (app, _sim, path, client):
        path.write_text(path.read_text() + "# hand edit\n")
        original = path.read_bytes()
        result = await lower(client)
        assert result.is_error and "changed on disk" in text(result)
        no_change(app, path, original)


async def test_hand_edit_isnt_adopted(bench):
    async with bench() as (app, _sim, path, client):
        path.write_text(path.read_text().replace("volts = 5.0", "volts = 12.0", 1))
        refused = await lower(client)
        assert refused.is_error and "changed on disk" in text(refused)
        result = await client.call_tool(
            "supply_configure", {"channels": {"CH1": {"volts": 8}}}
        )
        assert result.is_error and "5.0 V" in text(result)
        with pytest.raises(Refused, match="limit of 5 V"):
            app.authorize(
                Authority("test", "test", "prompt"),
                "supply",
                1,
                Effect.ENERGIZE,
                {"CH1": ChannelLimit(volts=8, amps=0.1)},
            )


async def test_lower_without_a_bench_file(bench):
    async with bench(file=False) as (app, _sim, _path, client):
        result = await lower(client)
        assert result.is_error and "this service has no bench file to write" in text(
            result
        )
        assert app.journal.operations() == []


@pytest.mark.parametrize("taken", [False, True])
async def test_lower_refused_when_held_or_taken_back(bench, taken):
    async with bench() as (app, sim, path, client):
        original = path.read_bytes()
        if taken:
            app.on_taken_back("supply", "test")
        else:
            other = server.new_session("session B")
            await server.open_connection(app, other)
            await app.lease_call(
                app.leases.reserve, ["supply"], other.token, other.label, 5, "test"
            )
        result = await lower(client)
        assert result.is_error and (
            "took the panel back" if taken else "session B"
        ) in text(result)
        no_change(app, path, original)
        if taken:
            mark = len(sim.sent)
            soft = await lower(client, {"CH1": {"high_voltage_v": 20}})
            # Only the first call appends the connection notices.
            assert soft.is_error and text(result).startswith(text(soft)), text(soft)
            assert "bench_reclaim" in text(soft)
            assert not sim.sent[mark:]
            no_change(app, path, original)


async def test_lower_is_unmarked(bench):
    async with bench() as (app, _sim, _path, client):
        spec = app.registry.get(LOWER)
        assert spec and spec.effect is Effect.CONFIGURE and not spec.marked
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        assert server.REQUIRES not in (tools[LOWER].meta or {})
        assert LOWER in server.UNMARKED.read_text().splitlines()


@pytest.mark.parametrize("stage", ["intent", "before rename", "after rename"])
async def test_lower_cancelled_after_the_intent(bench, session, monkeypatch, stage):
    async with bench() as (app, sim, path, _client):
        spec = app.registry.get(LOWER)
        assert spec
        original = path.read_bytes()
        grant(app, "high")
        call = CallContext(
            session, app, Authority(session.token, session.label, "none"), None
        )
        loop = asyncio.get_running_loop()
        paused = asyncio.Event()
        resume = threading.Event()
        # The commit reads the file twice, the second time just before the rename.
        obj, name, turn = {
            "intent": (app.journal, "intent", 1),
            "before rename": (app.bench_file, "_still", 2),
            "after rename": (app.bench_file, "_on_rename", 1),
        }[stage]
        step = getattr(obj, name)
        calls = []

        def pause(*args, **kwargs):
            result = step(*args, **kwargs)
            calls.append(name)
            if len(calls) == turn:
                loop.call_soon_threadsafe(paused.set)
                assert resume.wait(5)
            return result

        monkeypatch.setattr(obj, name, pause)
        task = asyncio.create_task(spec.handler(call, spec.input_model(limits=CHANGE)))
        try:
            await asyncio.wait_for(paused.wait(), 5)
            assert app.journal.operations()[0]["status"] == "pending"
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            resume.set()
        await settle(app)
        [op] = app.journal.operations()
        if stage == "after rename":
            assert op["status"] == "done"
            assert (
                app.limits_revision["supply"] == 1 and sim.channels["CH1"].vlimit == 4
            )
            assert app.arming.active("high") is None
        else:
            assert op["status"] == "failed" and "cancelled" in str(op["outcome_detail"])
            assert path.read_bytes() == original and app.limits_revision["supply"] == 0
            assert sim.channels["CH1"].vlimit == 5 and app.arming.active("high")


async def test_prepare_only_after_setpoints_and_only_requested_edits(
    bench, monkeypatch
):
    async with bench() as (app, sim, path, client):
        original = path.read_bytes()
        mark = len(sim.sent)
        prepare = app.bench_file.prepare

        def extra_edit(kind, edit, **kwargs):
            def both(doc):
                edit(doc)
                doc["units"]["supply"]["limits"]["CH2"]["amps"] = 0.5

            return prepare(kind, both, **kwargs)

        monkeypatch.setattr(app.bench_file, "prepare", extra_edit)
        result = await lower(client)
        assert result.is_error and "unexpected" in text(result)
        assert any(s.text == "CURRENT?" for s in sim.sent[mark:])
        no_change(app, path, original)


async def test_failed_intent_prevents_rename(bench, monkeypatch):
    async with bench() as (app, sim, path, client):
        original = path.read_bytes()

        def fail(*args, **kwargs):
            raise JournalError("intent sync failed")

        monkeypatch.setattr(app.journal, "intent", fail)
        result = await lower(client)
        assert path.read_bytes() == original and sim.channels["CH1"].vlimit == 5
        assert result.is_error and "intent sync failed" in text(result)


async def test_changed_at_commit_keeps_memory_grants_and_caps(bench, monkeypatch):
    async with bench() as (app, sim, path, client):
        original = path.read_bytes()
        grant(app, "high")

        def fail(*args, **kwargs):
            raise BenchFileChanged("changed during commit")

        monkeypatch.setattr(app.bench_file, "commit", fail)
        result = await lower(client)
        assert result.is_error and "changed during commit" in text(result)
        [op] = app.journal.operations()
        assert op["status"] == "failed"
        assert path.read_bytes() == original and app.limits_revision["supply"] == 0
        assert app.arming.active("high") and sim.channels["CH1"].vlimit == 5


def fail_swap(*args):
    raise OSError("swap interrupted")


@pytest.mark.parametrize("state", ["off", "on", "tighter", "unknown"])
async def test_failed_swap_uses_candidate_caps(bench, monkeypatch, state):
    async with bench(managed=False) as (app, sim, path, client):
        grant(app, "high")
        monkeypatch.setattr(app, "swap_unit", fail_swap)
        sim.panel_set_vlimit("CH1", 2 if state == "tighter" else 9, True)
        if state == "on":
            panel_on(sim, "CH1")
        elif state == "unknown":
            # Lose the reading on which installation depends, after both
            # changed channels' preflight reads.
            def fail_with_unknown_output(*args):
                sim.garble_next("CHANNEL:OUTPUT?")
                fail_swap(*args)

            monkeypatch.setattr(app, "swap_unit", fail_with_unknown_output)
        mark = len(sim.sent)
        result = await lower(
            client, {"CH1": {"volts": 4, "supply_volts_cap": True}, "CH2": {"volts": 4}}
        )
        assert result.is_error and "restart" in text(result)
        assert app.frozen_reason and app.limits_revision["supply"] == 0
        assert load_bench(path).units["supply"].limits["CH1"]["volts"] == 4
        assert app.arming.active("high") is None
        writes = [
            s.channel for s in sim.sent[mark:] if s.text.startswith("VOLTAGE:LIMIT ")
        ]
        assert writes == (["CH1"] if state == "off" else [])
        assert (
            sim.channels["CH1"].vlimit
            == {"off": 4, "on": 9, "tighter": 2, "unknown": 9}[state]
        )
        if state in ("on", "unknown"):
            assert "CH1" in text(result) and "4" in text(result)
        [op] = app.journal.operations()
        assert op["status"] == "unknown"


async def test_freeze_precedes_grant_ends_even_if_they_fail(bench, monkeypatch):
    async with bench() as (app, _sim, _path, client):
        monkeypatch.setattr(app, "swap_unit", fail_swap)
        observed = []

        def fail(*args, **kwargs):
            observed.append(app.frozen_reason)
            raise RuntimeError("interrupted")

        monkeypatch.setattr(app.arming, "revoke_exceeding", fail)
        result = await lower(client)
        assert result.is_error and observed and observed[0] and app.frozen_reason
        assert app.journal.operations()[0]["status"] == "unknown"


@pytest.mark.parametrize("unfinished", [False, True])
async def test_deadline_after_rename_records_unknown(bench, monkeypatch, unfinished):
    async with bench() as (app, _sim, _path, client):
        grant(app, "high")
        if unfinished:
            monkeypatch.setattr(app, "swap_unit", fail_swap)

        def fail(*args, **kwargs):
            raise DeadlineExceeded("cap deadline")

        monkeypatch.setattr(app.drivers["supply"], "_tighten_caps", fail)
        result = await lower(client)
        assert result.is_error and app.arming.active("high") is None
        assert bool(app.frozen_reason) == unfinished
        [op] = app.journal.operations()
        assert op["status"] == "unknown"
        assert op["outcome_detail"]["file"] == ("renamed" if unfinished else "written")
        assert "CH1" in op["outcome_detail"]["caps"]
        assert any(r["type"] == "limits" for r in app.journal.recent_audit(100))


async def test_identity_refused_during_cap_install_after_rename(bench, monkeypatch):
    async with bench() as (app, sim, path, client):
        check = SequenceContext._check_identity

        def refuse_cap(ctx, form, kind):
            if kind == "set" and form.wire.upper() == "VOLTAGE:LIMIT":
                assert app.limits_revision["supply"] == 1
                raise Refused("identity changed during cap install")
            check(ctx, form, kind)

        monkeypatch.setattr(SequenceContext, "_check_identity", refuse_cap)
        result = await lower(client)
        message = text(result)
        assert result.is_error and "identity changed during cap install" in message
        assert load_bench(path).units["supply"].limits["CH1"]["volts"] == 4
        assert sim.channels["CH1"].vlimit == 5
        [op] = app.journal.operations()
        assert op["status"] == "unknown"
        assert op["outcome_detail"]["file"] == "written"
        assert op["outcome_detail"]["caps"]["CH1"] == "unknown"
        notice = "CH1's cap at 4 V could not be confirmed"
        assert notice in message
        assert f"Limits written to the bench file ({op['op_id']})" in message
        assert app.drivers["supply"]._conditions["cap-skipped:CH1"] == notice
        assert notice in app.workers["supply"].state.notices
        assert notice in op["outcome_detail"]["notices"]


async def test_failed_audit_follows_caps_and_still_records_outcome(bench, monkeypatch):
    async with bench() as (app, sim, _path, client):
        event = app.journal.event
        observed = []

        def fail(kind, *args, **kwargs):
            if kind == "limits":
                observed.append(
                    (sim.channels["CH1"].vlimit, app.journal.operations()[0]["status"])
                )
                raise JournalError("audit failed")
            return event(kind, *args, **kwargs)

        monkeypatch.setattr(app.journal, "event", fail)
        result = await lower(client)
        assert observed == [(4, "pending")]
        assert "audit failed" in text(result)
        assert app.journal.operations()[0]["status"] == "done"


async def test_deadline_ending_the_sequence_does_not_record_done(bench, monkeypatch):
    async with bench() as (app, sim, _path, client):
        driver = app.drivers["supply"]
        end_write = driver.end_write

        def fail(ctx):
            end_write(ctx)
            raise DeadlineExceeded("deadline after cap install")

        monkeypatch.setattr(driver, "end_write", fail)
        result = await lower(client)
        assert result.is_error and sim.channels["CH1"].vlimit == 4
        [op] = app.journal.operations()
        assert op["status"] == "unknown"
        assert op["outcome_detail"]["caps"]["CH1"]["vlimit"] == 4


@pytest.mark.parametrize("raising", [False, True], ids=["lower", "raise"])
async def test_partial_limits_read_replaces_the_old_off_snapshot(
    bench, monkeypatch, raising
):
    async with bench() as (app, sim, path, client):
        before = path.read_bytes()
        old = app.workers["supply"].state.snapshot
        panel_on(sim, "CH1", "CH2")
        spoil_selection_in(
            monkeypatch,
            sim,
            app.drivers["supply"],
            "_raise_readings" if raising else "_check_setpoints",
            ["CH1", "CH2"],
            "CH2",
            sim.garble_next,
        )
        if raising:
            result = await raise_to(
                app, client, {"CH1": {"volts": 6}, "CH2": {"supply_volts_cap": False}}
            )
        else:
            result = await lower(client, {**CHANGE, "CH2": {"volts": 20}})
        assert result.is_error and "INSTRUMENT:SELECT CH2" in text(result)
        no_change(app, path, before)
        assert sim.live() == {"CH1", "CH2"}
        status = await client.call_tool("bench_status", {})
        [unit] = status.structured_content["units"]
        assert all(c["live"] == "off" for c in old["channels"].values())
        assert unit["outputs"] == dict.fromkeys(
            (*sim.channel_names, "V1+V2", "I1+I2"), "unknown"
        ) | {"CH1": "on"}
        assert unit["snapshot"]["channels"]["CH1"]["vlimit"] == 5
        assert not (await daemon.idle_answer(app, drain=False))["idle"]


@pytest.mark.parametrize("step", ["_tighten_caps", "_read_caps"])
async def test_interrupted_cap_read_keeps_the_new_output(bench, monkeypatch, step):
    async with bench() as (app, sim, _, client):
        driver = app.drivers["supply"]
        read = getattr(driver, step)

        def turn_on_then_read(ctx, channels, *args):
            assert ctx.unit.snapshot["channels"]["CH1"]["live"] == "off"
            panel_on(sim, "CH1")
            return read(ctx, channels, *args)

        def interrupt(ctx, *args, **kwargs):
            raise TurnOffFirst

        monkeypatch.setattr(driver, step, turn_on_then_read)
        # Interrupt after CH1 was read, either at installation or during the
        # final refresh of CH2 (whose previous off reading mustn't carry over).
        if step == "_tighten_caps":
            monkeypatch.setattr(driver, "_install_cap", interrupt)
        else:
            select = driver._select

            def stop_at_ch2(ctx, name):
                if name == "CH2" and sim.master:
                    raise TurnOffFirst
                select(ctx, name)

            monkeypatch.setattr(driver, "_select", stop_at_ch2)
        result = await lower(client)
        assert not result.is_error, text(result)
        assert "turn-off" in text(result)
        status = await client.call_tool("bench_status", {})
        [unit] = status.structured_content["units"]
        assert unit["outputs"] == dict.fromkeys(
            (*sim.channel_names, "V1+V2", "I1+I2"), "unknown"
        ) | {"CH1": "on"}


@pytest.mark.parametrize("volts", [None, 0.1])
async def test_raise_caches_the_measured_verdict(bench, monkeypatch, volts):
    async with bench() as (app, sim, path, client):
        before = path.read_bytes()
        if volts is None:
            sim.garble_next("MEASURE:VOLTAGE?")
        else:
            query = SequenceContext.query

            def unsettled(ctx, entry_id, args=None):
                reply = query(ctx, entry_id, args)
                return str(volts) if entry_id == "measure.voltage" else reply

            monkeypatch.setattr(SequenceContext, "query", unsettled)
        result = await raise_to(app, client, {"CH1": {"volts": 6}})
        assert result.is_error and "CH1 reads unknown" in text(result)
        no_change(app, path, before)
        status = await client.call_tool("bench_status", {})
        [unit] = status.structured_content["units"]
        assert unit["outputs"]["CH1"] == "unknown"
        assert unit["snapshot"]["channels"]["CH1"]["volts"] == volts
        assert not (await daemon.idle_answer(app, drain=False))["idle"]


async def test_raise_interrupted_during_the_second_measurement(bench, monkeypatch):
    async with bench(hand_back_poll_s=0.05) as (app, sim, path, client):
        before = path.read_bytes()
        query = SequenceContext.query

        def interrupt(ctx, entry_id, args=None):
            if entry_id == "measure.voltage" and args["channel"] == "CH2":
                raise ToolError("interrupted before measuring CH2")
            return query(ctx, entry_id, args)

        monkeypatch.setattr(SequenceContext, "query", interrupt)
        result = await raise_to(
            app, client, {"CH1": {"volts": 6}, "CH2": {"supply_volts_cap": False}}
        )
        assert result.is_error and "interrupted before measuring CH2" in text(result)
        no_change(app, path, before)
        # The failed raise can answer before the worker hands the panel back.
        # Its idle poll retries if a busy lease lock skipped the first attempt.
        await wait_for(lambda: app.workers["supply"].state.remote == "local")
        assert not sim.remote
        status = await client.call_tool("bench_status", {})
        [unit] = status.structured_content["units"]
        assert unit["outputs"]["CH2"] == "unknown"
        cached = app.workers["supply"].state.snapshot["channels"]
        assert cached["CH1"]["live"] == "off"
        assert cached["CH2"]["live"] == "unknown"
        assert unit["remote"] == "local"
        assert unit["panel_handed_back_since_read"] is True
        assert unit["outputs"]["CH1"] == "off"
        assert unit["snapshot"]["channels"]["CH1"]["volts"] == 0


async def test_lower_reports_the_latest_state_to_bench_status(bench):
    async with bench() as (_app, sim, _path, client):
        panel_on(sim, "CH1")
        result = await lower(client)
        assert not result.is_error, text(result)
        status = await client.call_tool("bench_status", {})
        assert status.structured_content["units"][0]["outputs"]["CH1"] == "on"


async def assert_live_without_timer(client, channel):
    status = await client.call_tool("bench_status", {})
    [unit] = status.structured_content["units"]
    assert unit["outputs"][channel] == "on"
    assert channel in unit["found_on"]
    assert channel in unit["no_timer"]


@pytest.mark.parametrize("twice", [False, True], ids=["one-lower", "two-lowers"])
async def test_lower_preserves_untouched_live_output(bench, layout, twice):
    async with bench() as (_app, sim, _path, client):
        live = "CH3" if layout == "2230" else "CH2"
        panel_on(sim, live)
        status = await client.call_tool("supply_status", {})
        assert not status.is_error, text(status)
        await assert_live_without_timer(client, live)
        result = await lower(client)
        assert not result.is_error, text(result)
        if twice:
            # The 2220 has only one other channel to lower.
            change = (
                {"CH2": {"volts": 4}} if layout == "2230" else {"CH1": {"volts": 3}}
            )
            result = await lower(client, change)
            assert not result.is_error, text(result)
        assert sim.live() == {live}
        await assert_live_without_timer(client, live)


async def test_lower_ch1_then_ch2_preserves_live_ch1(bench):
    async with bench() as (_app, sim, _path, client):
        panel_on(sim, "CH1")
        for name in ("CH1", "CH2"):
            result = await lower(client, {name: {"volts": 4}})
            assert not result.is_error, text(result)
            assert sim.live() == {"CH1"}
            await assert_live_without_timer(client, "CH1")


@pytest.mark.parametrize("unreadable", [False, True])
async def test_read_caps_without_preflight_refreshes_other_outputs(
    bench, session, monkeypatch, unreadable
):
    async with bench() as (app, sim, _path, client):
        driver = app.drivers["supply"]
        worker = app.workers["supply"]
        before = worker.state.snapshot
        assert before["channels"]["CH2"]["live"] == "off"
        panel_on(sim, "CH2")
        if unreadable:
            select = driver._select

            def spoil_ch2(ctx, name):
                select(ctx, name)
                if name == "CH2":
                    sim.garble_next("CHANNEL:OUTPUT?")

            monkeypatch.setattr(driver, "_select", spoil_ch2)

        def read(ctx):
            with driver.write_sequence(ctx):
                return driver._read_caps(ctx, ["CH1"])

        caps = await worker.submit(
            read,
            label="read caps",
            authority=Authority(session.token, session.label, "none"),
            writes=True,
            deadline_s=5,
        )
        assert set(caps) == {"CH1"}
        assert before["channels"]["CH2"]["live"] == "off"
        if unreadable:
            assert worker.state.snapshot["channels"]["CH2"]["live"] == "unknown"
        else:
            await assert_live_without_timer(client, "CH2")


async def test_lower_with_an_unchanged_output_unread_and_the_master_off(
    bench, monkeypatch
):
    """The lower's refresh of an unchanged channel (output_only): the master off
    and CH2's output reply unreadable. The lower still succeeds, CH2's reading is
    missing, and its verdict is unknown, cached and reported, never off by the
    master. The control: CH1, the channel lowered, reads off."""
    async with bench() as (app, sim, _path, client):
        driver = app.drivers["supply"]
        worker = app.workers["supply"]
        read_settings = driver._read_settings
        spoiled = []

        def spoil(ctx, master, channel, name, *, output_only=False):
            if output_only and name == "CH2":
                spoiled.append(master)
                sim.garble_next("CHANNEL:OUTPUT?")
            read_settings(ctx, master, channel, name, output_only=output_only)

        monkeypatch.setattr(driver, "_read_settings", spoil)
        lowered = await lower(client)
        assert not lowered.is_error, text(lowered)
        # CH2 refreshed, each time with the master read off.
        assert spoiled and set(spoiled) == {False}, spoiled
        assert sim.master is False
        cached = worker.state.snapshot
        assert cached["master"] is False
        ch2 = cached["channels"]["CH2"]
        assert (ch2["channel_output"], ch2["live"]) == (None, "unknown")
        assert cached["channels"]["CH1"]["live"] == "off"
        status = await client.call_tool("bench_status", {})
        [unit] = status.structured_content["units"]
        assert unit["snapshot"]["master"] is False
        assert unit["snapshot"]["channels"]["CH2"]["channel_output"] is None
        assert unit["snapshot"]["channels"]["CH2"]["live"] == "unknown"
        assert unit["outputs"]["CH2"] == "unknown"
        assert unit["outputs"]["CH1"] == "off"


async def test_lower_preserves_earlier_changed_channels_in_status(bench):
    async with bench() as (_app, sim, _path, client):
        panel_on(sim, "CH1")
        result = await lower(client, {**CHANGE, "CH2": {"volts": 4}})
        assert not result.is_error, text(result)
        assert sim.live() == {"CH1"}
        status = await client.call_tool("bench_status", {})
        [unit] = status.structured_content["units"]
        assert unit["outputs"]["CH1"] == "on"
        assert "CH1" in unit["found_on"] and "CH1" in unit["no_timer"]
        assert unit["snapshot"]["channels"]["CH1"]["vlimit"] == 5
        assert unit["outputs"]["CH2"] == "off"
        assert unit["snapshot"]["channels"]["CH2"]["vlimit"] == 4


async def test_lower_ambiguous_cap_write_records_each_channel(bench, monkeypatch):
    from beamfind.transports.base import AmbiguousIO

    async with bench() as (app, sim, _path, client):
        driver = app.drivers["supply"]
        write = driver._write_cap

        def fail_second(ctx, name, *args):
            if name == "CH2":
                raise AmbiguousIO("write", "VOLTAGE:LIMIT", "lost reply")
            write(ctx, name, *args)

        monkeypatch.setattr(driver, "_write_cap", fail_second)
        result = await lower(client, {**CHANGE, "CH2": {"volts": 5}})
        assert result.is_error and sim.channels["CH1"].vlimit == 4
        [op] = app.journal.operations()
        assert op["status"] == "unknown"
        assert op["outcome_detail"]["caps"]["CH1"]["vlimit"] == 4
        assert op["outcome_detail"]["caps"]["CH2"] == "unknown"
        assert "CH2" in text(result) and "5 V" in text(result)


def spoil_selection_in(monkeypatch, sim, driver, step, requested, target, spoil):
    """Spoil ``target``'s selection reply while ``step`` runs for ``requested``."""
    method, select = getattr(driver, step), driver._select
    inside = False
    seen = []

    def wrapped(ctx, channels, *args):
        nonlocal inside
        inside = channels == requested
        try:
            return method(ctx, channels, *args)
        finally:
            if inside:
                seen.append(ctx.unit.snapshot["channels"][target]["live"])
            inside = False

    def spoiled(ctx, name):
        if inside and name == target:
            spoil("INSTRUMENT:SELECT?")
        return select(ctx, name)

    monkeypatch.setattr(driver, step, wrapped)
    monkeypatch.setattr(driver, "_select", spoiled)
    return seen


async def test_later_cap_is_installed_after_another_channels_status_read_fails(
    bench, layout, monkeypatch
):
    # The 2230's CH3 is untouched. The 2220 has no third channel, so its nearest
    # equivalent is CH2, read for status only during CH1's cap readback.
    other = "CH3" if layout == "2230" else "CH2"
    async with bench() as (app, sim, path, client):
        seen = spoil_selection_in(
            monkeypatch,
            sim,
            app.drivers["supply"],
            "_read_caps",
            ["CH1"],
            other,
            sim.garble_next,
        )
        result = await lower(client, {**CHANGE, "CH2": {"volts": 4}})
        assert load_bench(path).units["supply"].limits["CH2"]["volts"] == 4
        assert sim.channels["CH1"].vlimit == 4
        assert sim.channels["CH2"].vlimit == 4, text(result)
        assert not result.is_error, text(result)
        # Unknown, never the off read earlier in the sequence.
        assert seen == ["unknown"]
        [op] = app.journal.operations()
        assert op["status"] == "done"


async def test_lower_goes_ahead_when_an_unchanged_channels_preflight_read_fails(
    bench, monkeypatch
):
    async with bench() as (app, sim, path, client):
        seen = spoil_selection_in(
            monkeypatch,
            sim,
            app.drivers["supply"],
            "_check_setpoints",
            ["CH1"],
            "CH2",
            sim.garble_next,
        )
        result = await lower(client)
        assert not result.is_error, text(result)
        assert load_bench(path).units["supply"].limits["CH1"]["volts"] == 4
        assert sim.channels["CH1"].vlimit == 4
        assert seen == ["unknown"]


async def test_a_changed_channels_failed_read_stops_only_its_own_cap(
    bench, monkeypatch
):
    async with bench() as (app, sim, path, client):
        spoil_selection_in(
            monkeypatch,
            sim,
            app.drivers["supply"],
            "_tighten_caps",
            ["CH1"],
            "CH1",
            sim.garble_next,
        )
        result = await lower(client, {**CHANGE, "CH2": {"volts": 4}})
        message = text(result)
        assert result.is_error
        assert load_bench(path).units["supply"].limits["CH1"]["volts"] == 4
        assert sim.channels["CH1"].vlimit == 5
        assert sim.channels["CH2"].vlimit == 4
        notice = "CH1's cap at 4 V could not be confirmed"
        assert notice in message
        assert app.drivers["supply"]._conditions["cap-skipped:CH1"] == notice
        assert notice in app.workers["supply"].state.notices
        [op] = app.journal.operations()
        assert op["status"] == "unknown"
        assert op["outcome_detail"]["caps"]["CH1"] == "unknown"
        assert op["outcome_detail"]["caps"]["CH2"]["vlimit"] == 4


async def test_no_later_cap_is_sent_after_ambiguous_io_on_another_channel(
    bench, layout, monkeypatch
):
    # A selection query with no reply poisons the descriptor: nothing more is
    # sent on it, so CH2's cap stands as not installed, with its notice.
    other = "CH3" if layout == "2230" else "CH2"
    async with bench() as (app, sim, _path, client):
        spoil_selection_in(
            monkeypatch,
            sim,
            app.drivers["supply"],
            "_read_caps",
            ["CH1"],
            other,
            sim.ignore_next,
        )
        mark = len(sim.sent)
        result = await lower(client, {**CHANGE, "CH2": {"volts": 4}})
        message = text(result)
        assert result.is_error
        assert sim.channels["CH1"].vlimit == 4
        assert sim.channels["CH2"].vlimit == 30
        # The recovery that clears the descriptor afterwards only reads.
        assert not any(
            s.channel == "CH2" and s.text.startswith("VOLTAGE:LIMIT ")
            for s in sim.sent[mark:]
        )
        [op] = app.journal.operations()
        assert op["status"] == "unknown"
        # CH1 was verified before its final refresh failed at selection.
        # CH2's installation never ran. Both refresh results remain unknown.
        for name in ("CH1", "CH2"):
            assert op["outcome_detail"]["caps"][name] == "unknown"
        assert "CH1's final cap refresh was incomplete" in message
        assert "CH1's cap at 4 V could not be confirmed" not in message
        notice = "CH2's cap at 4 V could not be confirmed"
        assert notice in message
        assert app.drivers["supply"]._conditions["cap-skipped:CH2"] == notice
        assert notice in app.workers["supply"].state.notices


async def test_a_written_cap_isnt_shown_at_its_old_reading(bench, monkeypatch):
    # CH1's write was verified, then its final refresh fails. CH2's refresh
    # mustn't carry CH1's preflight cap into its newer snapshot.
    async with bench() as (app, sim, _path, client):
        driver = app.drivers["supply"]
        read_caps = driver._read_caps
        preflight = []

        def garble_ch1_readback(ctx, channels):
            if channels == ["CH1"]:
                preflight.append(ctx.unit.snapshot)
                assert ctx.unit.snapshot["channels"]["CH1"]["vlimit"] == 5
                assert sim.channels["CH1"].vlimit == 4
                sim.garble_next("INSTRUMENT:SELECT?")
            return read_caps(ctx, channels)

        monkeypatch.setattr(driver, "_read_caps", garble_ch1_readback)
        result = await lower(client, {**CHANGE, "CH2": {"volts": 4}})
        assert result.is_error
        assert sim.channels["CH1"].vlimit == sim.channels["CH2"].vlimit == 4
        assert "CH1's final cap refresh was incomplete" in text(result)
        assert "CH1's cap at 4 V could not be confirmed" not in text(result)
        [op] = app.journal.operations()
        assert (
            "CH1's final cap refresh was incomplete" in op["outcome_detail"]["notices"]
        )
        assert op["outcome_detail"]["caps"]["CH1"] == "unknown"

        status = await client.call_tool("bench_status", {})
        [unit] = status.structured_content["units"]
        assert unit["snapshot"]["observed_at"] > preflight[0]["observed_at"]
        ch1 = unit["snapshot"]["channels"]["CH1"]
        assert ch1["vlimit"] is None, f"CH1 shown at {ch1['vlimit']} V"
        assert ch1["vlimit_on"] is None
        # Enabling a cap can lower the setpoint, so its earlier reading goes too.
        assert ch1["volts_set"] is None


# A stalled writer holds its worker. An intent sync also holds the shared
# journal lock. In both cases prove the wait before releasing the writer.
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="Open Questions 25: a turn-off waits on another item's disk I/O",
)
@pytest.mark.parametrize("off_tool", ["bench_safe", "supply_output_off"])
async def test_a_pending_turn_off_isnt_held_by_its_units_bench_file_write(
    bench, monkeypatch, off_tool
):
    async with bench() as (app, sim, _path, client):
        panel_on(sim, "CH1")
        worker = app.workers["supply"]
        held, release = threading.Event(), threading.Event()
        keep = app.bench_file._keep

        def hold_history_sync(*args):
            held.set()
            if not release.wait(server.WAIT_S):
                raise TimeoutError("history hold was never released")
            return keep(*args)

        monkeypatch.setattr(app.bench_file, "_keep", hold_history_sync)
        lowering = asyncio.create_task(lower(client))
        stopping = None
        try:
            await wait_for(held.is_set)
            if sim.live() != {"CH1"}:
                pytest.fail("CH1 must be live before requesting a stop")
            stopping = asyncio.create_task(client.call_tool(off_tool, {}))
            await wait_for(lambda: worker.state.queued > 0 or stopping.done())
            live_while_held = set(sim.live())
        finally:
            release.set()
            changed = await lowering
            if stopping is not None:
                stopped = await stopping
                check_stop(sim, stopped, off_tool)
        if changed.is_error:
            pytest.fail(text(changed))
        if sim.live():
            pytest.fail("turn-off did not work even after the writer resumed")
    assert not live_while_held, (
        "the pending turn-off left CH1 on until the file writer resumed"
    )


@pytest.mark.parametrize("stop_tool", ["bench_safe", "supply_output_off"])
async def test_a_waiting_turn_off_goes_before_a_lowers_cap_work(
    bench, layout, session, stop_tool
):
    """Once the file is written, a turn-off queued for the unit stops the lower's
    cap tightening: the turn-off makes every channel safe now, and output_on (or
    the next connection) installs the cap before anything is turned on again."""
    channel, other = ("CH3", "CH1") if layout == "2230" else ("CH1", "CH2")
    async with bench() as (app, sim, _path, client):
        panel_on(sim, other)
        mark = len(sim.sent)
        lowered, stopped = await with_a_turn_off_waiting(
            app, session, stop_tool, lambda: lower(client, {channel: {"volts": 3.0}})
        )
        assert not stopped.is_error, text(stopped)
        assert not sim.live()
        writes = [
            s.text
            for s in sim.sent[mark:]
            if s.text.startswith("VOLTAGE:LIMIT") and "?" not in s.text
        ]
        assert writes == []
        assert not lowered.is_error, text(lowered)
        data = lowered.structured_content
        [notice] = [n for n in data["notices"] if n.startswith(channel)]
        assert "a turn-off was waiting" in notice, notice
        assert "installed at the next connection or output_on" in notice, notice
        assert data["caps"] == {}
        [op] = [
            o for o in app.journal.operations() if o["detail"]["kind"] == "limits_lower"
        ]
        assert (op["status"], op["outcome_detail"]["file"]) == ("done", "written")
        assert op["outcome_detail"]["caps"] == {channel: "not read"}
        assert sim.channels[channel].vlimit == 5
        # What the notice promises: output_on installs it before turning it on
        # (the master switch takes both enabled channels).
        both = sorted([channel, other])
        on = await client.call_tool(
            "supply_output_on",
            {
                "channels": both,
                "expect": {name: {"volts": 1, "amps": 0.1} for name in both},
                "timer_s": 10,
            },
        )
        assert not on.is_error, text(on)
        state = sim.channels[channel]
        assert (state.vlimit, state.vlimit_on) == (3, True)


@asynccontextmanager
async def restart_with_waiting_cap(
    bench, session, *, two_caps=False, startup=None, disable_second=False
):
    """Keep the instrument, the bench file and the takeover across a restart."""
    async with bench(managed=False, audit=True) as (app, sim, path, client):
        limits = {"CH1": {"supply_volts_cap": True}}
        if two_caps:
            limits["CH2"] = {"supply_volts_cap": True, "volts": 4.1256}
        managed = await lower(client, limits)
        assert not managed.is_error, text(managed)
        lowered, stopped = await with_a_turn_off_waiting(
            app,
            session,
            "supply_output_off",
            lambda: lower(client, {"CH1": {"volts": 3}}),
        )
        assert not stopped.is_error, text(stopped)
        assert not lowered.is_error, text(lowered)
        assert "CH1's cap wasn't installed: a turn-off was waiting" in text(lowered)
        assert sim.remote
        sim.press_menu()
        refused = await client.call_tool(
            "supply_configure", {"channels": {"CH1": {"volts": 1}}}
        )
        assert refused.is_error and "bench_reclaim" in text(refused)
        assert app.leases.taken_back("supply") is not None

    sim.panel_select("CH1")
    if disable_second:
        sim.panel_set_vlimit("CH2", 4.125, False)
    again = daemon.build_app(
        path,
        drivers_dir=path.parent / daemon.DRIVERS_FOLDER,
        simulate=True,
        sims={"supply": sim},
        monotonic=app.monotonic,
        sleep=app.sleep,
        wall=app.wall,
        hand_back_poll_s=None,
    )
    mark = len(sim.received)
    if startup == "lost":
        sim.ignore_next("VOLTAGE:LIMIT?")
    release = sim.hold_next("VOLTAGE:LIMIT?") if startup == "held" else None
    async with running(again, session), connected(again, "legacy", session) as client:
        try:
            if release:
                await wait_for(lambda: "VOLTAGE:LIMIT?" in sim.received[mark:])
            else:
                await settle(again)
            assert again.drivers["supply"].ceilings("CH1").volts == 3
            notices = again.workers["supply"].state.notices
            if startup is None:
                assert any("was only read" in n for n in notices)
            assert "VOLTAGE:LIMIT?" in sim.received[mark:]
            state = sim.channels["CH1"]
            assert (state.vlimit, state.vlimit_on) == (5, True)
            assert not sim.master
            yield again, sim, client
        finally:
            if release:
                release.set()
    sim.check_edges()


async def supply_notices(client):
    status = await client.call_tool("bench_status", {})
    assert not status.is_error, text(status)
    [unit] = status.structured_content["units"]
    return unit["notices"]


TARGET = ". The target for CH1 is 3 V"
ON = {
    "channels": ["CH1"],
    "expect": {"CH1": {"volts": 1, "amps": 0.1}},
    "timer_s": 10,
}


@pytest.mark.parametrize("startup", ["lost", "held"])
async def test_waiting_caps_stand_during_first_local_read(bench, session, startup):
    async with restart_with_waiting_cap(
        bench, session, two_caps=True, startup=startup
    ) as (_, sim, client):
        notices = await supply_notices(client)
        targets = [n for n in notices if "The target for" in n]
        assert len(targets) == 2, notices
        assert any(n.endswith(TARGET) for n in targets)
        assert any(n.endswith(". The target for CH2 is 4.1256 V") for n in targets)
        assert not any("CH3" in n for n in targets)
        if startup == "lost":
            refused = await client.call_tool("supply_output_on", ON)
            assert refused.is_error and not sim.master
            assert set(targets) <= set(await supply_notices(client))


@pytest.mark.parametrize(
    "case", ["busy", "combine", "reply", "configure", "replug", "again"]
)
async def test_waiting_cap_stands_until_confirmed(bench, session, case):
    async with restart_with_waiting_cap(bench, session) as (_, sim, client):
        assert any(n.endswith(TARGET) for n in await supply_notices(client))
        status = await client.call_tool("supply_status", {})
        assert not status.is_error, text(status)
        assert any(n.endswith(TARGET) for n in await supply_notices(client))
        if case == "combine":
            sim.panel_combine("SERIES")
        reclaimed = await client.call_tool("bench_reclaim", {"instruments": ["supply"]})
        assert reclaimed.structured_content["reclaimed"] == ["supply"]
        assert any(n.endswith(TARGET) for n in await supply_notices(client))
        mark = len(sim.received)
        ch1 = sim.channels["CH1"]
        if case == "busy":
            release = sim.hold_next("VOLTAGE:LIMIT?")
            writing = asyncio.create_task(sim.approved_on(client, ON))
            try:
                await wait_for(lambda: "VOLTAGE:LIMIT?" in sim.received[mark:])
                assert ch1.vlimit == 5
                during = await supply_notices(client)
            finally:
                release.set()
                on = await writing
            assert any(n.endswith(TARGET) for n in during), during
            assert not on.is_error, text(on)
            assert (ch1.vlimit, ch1.vlimit_on) == (3, True)
            assert not any(n.endswith(TARGET) for n in await supply_notices(client))
            return
        if case in ("replug", "again"):
            sim.gone = True
            try:
                assert (await client.call_tool("supply_status", {})).is_error
            finally:
                sim.gone = False
            sim.panel_select("CH1")
            if case == "replug":
                sim.ignore_next("VOLTAGE:LIMIT?")
            result = await client.call_tool("supply_status", {})
            assert "*IDN?" in sim.received[mark:]
            if case == "again":
                assert any("was only read" in n for n in await supply_notices(client))
        elif case == "configure":
            sim.garble_next("VOLTAGE:LIMIT?")
            result = await client.call_tool(
                "supply_configure", {"channels": {"CH1": {"volts": 1}}}
            )
        else:
            if case == "reply":
                sim.ignore_next("INSTRUMENT:COMBINE?")
            result = await client.call_tool("supply_output_on", ON)
        assert result.is_error == (case not in ("configure", "again")), text(result)
        assert not sim.master and "OUTPUT ON" not in sim.received[mark:]
        assert ch1.vlimit == 5
        if case == "reply":
            assert "VOLTAGE:LIMIT?" not in sim.received[mark:]
        current = await supply_notices(client)
        assert any(n.endswith(TARGET) for n in current), current
        if case in ("configure", "combine", "reply"):
            [pending] = [n for n in current if n.endswith(TARGET)]
            assert "next connection" in pending and "output_on" in pending


@pytest.mark.parametrize("unread", ["VOLTAGE:LIMIT?", "VOLTAGE:LIMIT:STATE?"])
async def test_a_lower_leaves_a_cap_that_may_be_on(bench, monkeypatch, unread):
    """The panel set CH1's cap to 2 V. A lower to 3 V that can't read the value, or
    whether the cap is on, leaves it: writing 3 V could loosen it."""
    async with bench() as (app, sim, _path, client):
        sim.panel_set_vlimit("CH1", 2, True)
        commit = app.commit_bench

        def commit_then_garble(*args):
            written = commit(*args)
            sim.garble_next(unread)
            return written

        monkeypatch.setattr(app, "commit_bench", commit_then_garble)
        result = await lower(client, {"CH1": {"volts": 3}})
        assert not result.is_error, text(result)
        cap = sim.channels["CH1"]
        assert (cap.vlimit, cap.vlimit_on) == (2, True)
        notices = result.structured_content["notices"]
        assert any("CH1's cap couldn't be read" in n for n in notices), notices


@pytest.mark.parametrize("change", ["raise", "drop", "lower"])
async def test_waiting_cap_follows_the_new_policy_even_if_a_stop_is_queued(
    bench, session, change
):
    async with restart_with_waiting_cap(bench, session) as (app, sim, client):
        reclaimed = await client.call_tool("bench_reclaim", {"instruments": ["supply"]})
        assert reclaimed.structured_content["reclaimed"] == ["supply"]
        # The first write can't install the cap. The limits tool changes policy
        # but yields to a turn-off before it can follow or read back the cap.
        sim.garble_next("VOLTAGE:LIMIT?")
        configured = await client.call_tool(
            "supply_configure", {"channels": {"CH1": {"volts": 1}}}
        )
        assert not configured.is_error, text(configured)
        assert any(n.endswith(TARGET) for n in await supply_notices(client))

        async def change_policy():
            if change == "lower":
                return await lower(client, {"CH1": {"volts": 2}})
            fields = {"supply_volts_cap": False} if change == "drop" else {"volts": 4}
            return await raise_to(app, client, {"CH1": fields})

        changed, stopped = await with_a_turn_off_waiting(
            app, session, "supply_output_off", change_policy
        )
        assert not changed.is_error, text(changed)
        assert not stopped.is_error and not sim.master
        assert sim.channels["CH1"].vlimit == 5
        targets = [n for n in await supply_notices(client) if "The target for" in n]
        if change == "drop":
            assert targets == []
        elif change == "lower":
            assert len(targets) == 1
            assert targets[0].endswith(". The target for CH1 is 2 V")
        else:
            assert len(targets) == 1
            assert targets[0].endswith(". The target for CH1 is 4 V")


@pytest.mark.parametrize(
    "two_caps,disable_second",
    [(False, False), (True, False), (True, True)],
    ids=["one-cap", "two-caps", "second-disabled"],
)
async def test_restart_reports_waiting_caps_until_rechecked(
    bench, session, two_caps, disable_second
):
    async with restart_with_waiting_cap(
        bench, session, two_caps=two_caps, disable_second=disable_second
    ) as (
        _,
        sim,
        client,
    ):
        # Local mode could only read CH1. The fresh startup snapshot also
        # reads CH2 and can confirm its cap only if it is enabled.
        expected = {"CH1": "3"}
        if two_caps:
            ch2 = sim.channels["CH2"]
            assert (ch2.vlimit, ch2.vlimit_on) == (4.125, not disable_second)
        if disable_second:
            expected["CH2"] = "4.1256"  # the file's value, before flooring
        before = await supply_notices(client)
        [generic] = [n for n in before if "was only read" in n]
        pending = [n for n in before if "The target for" in n]
        assert len(pending) == len(expected), before
        for name, volts in expected.items():
            [notice] = [n for n in pending if n.startswith(f"{name}'s cap")]
            assert "isn't confirmed" in notice
            assert "first write" in notice and "no longer taken back" in notice
            assert "installed" not in notice
            assert notice.endswith(f". The target for {name} is {volts} V")
        for name in sim.channels.keys() - expected.keys():
            assert not any(name in n and "cap" in n for n in before)

        reclaimed = await client.call_tool("bench_reclaim", {"instruments": ["supply"]})
        assert not reclaimed.is_error, text(reclaimed)
        standing = [generic, *pending]
        assert set(standing) <= set(await supply_notices(client))
        ch1 = sim.channels["CH1"]
        assert (ch1.vlimit, ch1.vlimit_on) == (5, True)
        written = await client.call_tool(
            "supply_configure", {"channels": {"CH1": {"volts": 1}}}
        )
        assert not written.is_error, text(written)
        assert (ch1.vlimit, ch1.vlimit_on) == (3, True)
        after = await supply_notices(client)
        assert not any("was only read" in n or "The target for" in n for n in after)
        assert "CH1 cap 5.0 V (on) → 3.0 V (on)" in after


async def test_output_on_refuses_a_waiting_cap_that_stays_too_high(bench, session):
    async with restart_with_waiting_cap(bench, session) as (app, sim, client):
        state = app.workers["supply"].state
        assert any(n.endswith(". The target for CH1 is 3 V") for n in state.notices)
        assert not (await client.call_tool("supply_status", {})).is_error
        assert any(n.endswith(TARGET) for n in await supply_notices(client))
        reclaimed = await client.call_tool("bench_reclaim", {"instruments": ["supply"]})
        assert not reclaimed.is_error, text(reclaimed)
        assert reclaimed.structured_content["reclaimed"] == ["supply"]
        assert any(n.endswith(TARGET) for n in await supply_notices(client))
        # Lose both attempts, the re-check's and output_on's own.
        sim.ignore_next("VOLTAGE:LIMIT 3")
        sim.ignore_next("VOLTAGE:LIMIT 3")
        mark = len(sim.transitions)
        start = len(sim.received)
        refused = await client.call_tool("supply_output_on", ON)
        assert refused.is_error and "couldn't be verified" in text(refused)
        assert not any(t.field == "master" for t in sim.transitions[mark:])
        assert sim.channels["CH1"].vlimit == 5
        assert any("CH1's cap read back 5.0 V" in n for n in state.notices)
        assert not sim.master and "OUTPUT ON" not in sim.received[start:]
        assert any(n.endswith(TARGET) for n in await supply_notices(client))
        retried = await sim.approved_on(client, ON)
        assert not retried.is_error, text(retried)
        ch1 = sim.channels["CH1"]
        assert (ch1.vlimit, ch1.vlimit_on) == (3, True)
        assert not any(n.endswith(TARGET) for n in await supply_notices(client))


async def test_output_on_after_restart_with_waiting_cap(bench, session):
    async with restart_with_waiting_cap(bench, session) as (_, sim, client):
        mark = len(sim.transitions)
        start = len(sim.sent)
        refused = await client.call_tool("supply_output_on", ON)
        assert refused.is_error and "bench_reclaim" in text(refused)
        assert not any(t.field == "master" for t in sim.transitions[mark:])
        assert len(sim.sent) == start
        reclaimed = await client.call_tool("bench_reclaim", {"instruments": ["supply"]})
        assert not reclaimed.is_error, text(reclaimed)
        assert reclaimed.structured_content["reclaimed"] == ["supply"]
        assert sim.channels["CH1"].vlimit == 5 and not sim.master
        on = await sim.approved_on(client, ON)
        # Check every master edge, even if the call failed or turned back off.
        volts, active = 5, True
        for change in sim.transitions[mark:]:
            if change.channel == "CH1" and change.field == "vlimit":
                volts = change.new
            if change.channel == "CH1" and change.field == "vlimit_on":
                active = change.new
            if change.field == "master" and change.new:
                assert (volts, active) == (3, True)
        assert not on.is_error, text(on)
        assert sim.live() == {"CH1"}
        sent = sim.sent[start:]
        end = next(i for i, s in enumerate(sent) if s.text == "OUTPUT ON")
        wire = [s.text for s in sent[:end] if s.channel == "CH1"]
        written = wire.index("VOLTAGE:LIMIT 3")
        assert wire.index("VOLTAGE:LIMIT?", written) < wire.index(
            "VOLTAGE:LIMIT:STATE?", written
        )
        state = sim.channels["CH1"]
        assert (state.vlimit, state.vlimit_on) == (3, True)


@pytest.mark.parametrize("stop_tool", ["bench_safe", "supply_output_off"])
@pytest.mark.parametrize("stop", ["reading", *CAP_STOPS])
async def test_a_waiting_turn_off_stops_a_lower_at_its_next_command(
    bench, layout, session, stop_tool, stop
):
    """A turn-off queued at any point of the lower's cap work once the file is
    written goes before the next command: no more cap or setpoint command is sent
    before OUTPUT OFF. The result says what the cap was left as, and output_on
    installs a cap the lower didn't confirm before turning anything on."""
    channel, other = ("CH3", "CH1") if layout == "2230" else ("CH1", "CH2")
    entry = ("voltage.limit.state?", 1) if stop == "reading" else CAP_STOPS[stop]
    async with bench() as (app, sim, _path, client):
        panel_on(sim, other)
        lowered, stopped, mark = await stop_after_command(
            app,
            sim,
            session,
            stop_tool,
            *entry,
            lambda: lower(client, {channel: {"volts": 3.0}}),
        )
        assert not stopped.is_error, text(stopped)
        assert not sim.live()
        assert optional_before_off(sim, mark) == []
        assert not lowered.is_error, text(lowered)
        data = lowered.structured_content
        [op] = [
            o for o in app.journal.operations() if o["detail"]["kind"] == "limits_lower"
        ]
        assert (op["status"], op["outcome_detail"]["file"]) == ("done", "written")
        assert op["outcome_detail"]["caps"] == {channel: "not read"}
        assert data["caps"] == {}
        notices = " ".join(data["notices"])
        assert "a turn-off was waiting" in notices, notices
        conditions = app.drivers["supply"]._conditions
        state = sim.channels[channel]
        if stop == "reading":
            assert (state.vlimit, state.vlimit_on) == (5, True)
            assert f"{channel}'s cap wasn't installed" in notices, notices
        else:
            assert (state.vlimit, state.vlimit_on) == (3, True)
        if stop in ("state-read", "setpoint-read"):
            assert f"cap-skipped:{channel}" not in conditions
            assert f"cap-target:{channel}" not in conditions
        else:
            [notice] = [n for n in data["notices"] if n.startswith(f"{channel}'s cap")]
            if stop != "reading":
                assert STOPPED_AS[stop].format(v=3) in notice, notice
            assert "installed at the next connection or output_on" in notice, notice
            assert conditions[f"cap-target:{channel}"] == notice
        if stop == "state-read":
            assert STOPPED_AS[stop].format(v=3) in notices, notices
        # The next step: output_on installs the cap before turning it on (the
        # master switch takes both enabled channels).
        both = sorted([channel, other])
        on = await client.call_tool(
            "supply_output_on",
            {
                "channels": both,
                "expect": {name: {"volts": 1, "amps": 0.1} for name in both},
                "timer_s": 10,
            },
        )
        assert not on.is_error, text(on)
        assert (state.vlimit, state.vlimit_on) == (3, True)


async def test_a_setpoint_a_lowers_cap_lowered_is_in_its_result(bench, layout):
    """The panel raises an off channel's setpoint after the lower's checks: the
    tighter cap still goes in, and the lower's own result says it lowered the
    setpoint (not only status)."""
    channel = "CH3" if layout == "2230" else "CH1"
    async with bench() as (app, sim, _path, client):
        commit = app.commit_bench

        def commit_then_panel(*args):
            committed = commit(*args)
            sim.panel_set(channel, volts=4.0)
            return committed

        app.commit_bench = commit_then_panel
        lowered = await lower(client, {channel: {"volts": 3.0}})
        app.commit_bench = commit
        assert not lowered.is_error, text(lowered)
        state = sim.channels[channel]
        assert (state.volts, state.vlimit, state.vlimit_on) == (3, 3, True)
        [notice] = [n for n in lowered.structured_content["notices"] if "setpoint" in n]
        assert f"{channel}'s setpoint was 4 V" in notice, notice
        assert "installing the cap lowered it to 3 V" in notice, notice


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="Open Questions 25: a turn-off waits on another item's disk I/O",
)
@pytest.mark.parametrize("off_tool", ["bench_safe", "second_output_off"])
async def test_other_units_stop_survives_a_lower_intent_sync(
    bench, monkeypatch, off_tool
):
    async with bench(second=True) as (app, _sim, _path, client):
        sim = app.sims["second"]
        panel_on(sim, "CH1")
        other = app.workers["second"]
        journal = app.journal
        stalled, audited, release = (
            threading.Event(),
            threading.Event(),
            threading.Event(),
        )
        append, audit = journal._append, journal.audit

        def wait_in_sync(path, kind, build, *, sync):
            if (
                kind == "intent"
                and sync
                and build()["detail"]["kind"] == "limits_lower"
            ):
                stalled.set()
                if not release.wait(server.WAIT_S):
                    raise TimeoutError("intent hold was never released")
            return append(path, kind, build, sync=sync)

        def wait_in_audit(session, unit, command, *args, **kwargs):
            if unit == "second" and stalled.is_set() and not release.is_set():
                audited.set()
            return audit(session, unit, command, *args, **kwargs)

        monkeypatch.setattr(journal, "_append", wait_in_sync)
        monkeypatch.setattr(journal, "audit", wait_in_audit)
        lowering = asyncio.create_task(lower(client))
        stopping = None
        try:
            await wait_for(stalled.is_set)
            if sim.live() != {"CH1"}:
                pytest.fail("second's CH1 must be live before requesting a stop")
            stopping = asyncio.create_task(client.call_tool(off_tool, {}))
            await wait_for(lambda: audited.is_set() or stopping.done())
            if not stopping.done():
                # The other worker is auditing its first command. Advance the
                # shared fake clock past its deadline before releasing the lock.
                app.sleep(other._current.deadline_s + 1)
        finally:
            release.set()
            if stopping is not None:
                stopped = await stopping
            await lowering
        live_after = set(sim.live())
    assert not live_after, (
        f"{off_tool} left second's CH1 on after the lower stopped stalling"
    )
    assert stopping is not None
    if off_tool == "bench_safe":
        assert not stopped.is_error and stopped.structured_content["all_off"]
        for name, device in app.sims.items():
            check_off(device, stopped.structured_content["units"][name]["outputs"])
    else:
        check_stop(sim, stopped, off_tool)


@pytest.mark.parametrize("layout", ["2230"])
@pytest.mark.parametrize(
    "entry, count",
    [
        pytest.param("queued", 0, id="before-any-cap-work"),
        pytest.param("voltage.limit", 1, id="first-cap-just-written"),
        pytest.param("voltage.limit", 2, id="second-cap-just-written"),
        # CH1 and CH2 are on, so neither cap is written.
        pytest.param("output.state?", 4, id="live-second-just-read"),
    ],
)
async def test_a_stopped_lower_reports_each_cap_it_left_uninstalled(
    bench, session, entry, count
):
    """CH1's cap is known to be missing before the lower, CH2's is found missing by
    it and CH3's is on below its limit. The turn-off is queued after this command."""
    async with bench(audit=True) as (app, sim, _, client):
        sim.panel_set_vlimit("CH1", 5, False)
        assert not (await client.call_tool("supply_status", {})).is_error
        [old] = [n for n in await supply_notices(client) if "The target" in n]
        for name in sim.channels:
            sim.panel_set(name, amps=0.01)
        sim.panel_set_vlimit("CH2", 30, False)
        sim.panel_set_vlimit("CH3", 2, True)
        if entry == "output.state?":
            sim.panel_enable("CH1", True)
            sim.panel_enable("CH2", True)
            sim.panel_on("CH1", "CH2")
        changes = {name: {"amps": 0.05} for name in sim.channels}

        async def change():
            return await lower(client, changes)

        if entry == "queued":
            result, off = await with_a_turn_off_waiting(
                app, session, "supply_output_off", change
            )
        else:
            result, off, mark = await stop_after_command(
                app, sim, session, "supply_output_off", entry, count, change
            )
            assert optional_before_off(sim, mark) == []
        assert not result.is_error and not off.is_error, text(result)
        assert sim.channels["CH1"].vlimit_on == (count == 2)
        *first, second = [
            n for n in result.structured_content["notices"] if "The target" in n
        ]
        assert second.startswith("CH2's cap wasn't ")
        assert second.endswith(". The target for CH2 is 30 V")
        lines = [n for n in await supply_notices(client) if "The target" in n]
        if count != 2:
            assert len(first) == 1, result.structured_content["notices"]
            assert first[0].startswith(("CH1's cap wasn't ", "CH1 is on: "))
            assert first[0].endswith(". The target for CH1 is 5 V")
            assert sorted(lines) == sorted([old, second])
        else:
            assert first == [] and lines == [second]
