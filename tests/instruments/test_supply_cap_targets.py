"""Standing voltage targets through the real server, worker and supply simulator."""

import asyncio
import threading
from contextlib import asynccontextmanager

import pytest

from beamfind import daemon
from beamfind.config import load_bench
from beamfind.transports.base import DeviceGone
from tests.instruments import test_supply_limits_lower as lowers
from tests.instruments.test_supply_limits_lower import ON, lower, supply_notices
from tests.instruments.test_supply_limits_raise import (
    optional_before_off,
    raise_to,
    stop_after_command,
    with_a_turn_off_waiting,
)
from tests.output_audit import check_stop
from tests.test_server import connected, running, settle, text, wait_for

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("output_audit")]
bench = lowers.bench
session = lowers.session
VALUES = [(1, 1), (3, 3), (3.6, 3.6), (4.1256, 4.125), (5.5, 5.5)]


@pytest.fixture(params=["2230"])
def layout(request):
    return request.param


def targets(lines, channel="CH1"):
    marker = f". The target for {channel} is "
    return [line.split(marker)[1] for line in lines if marker in line]


async def reclaim(client):
    result = await client.call_tool("bench_reclaim", {"instruments": ["supply"]})
    assert not result.is_error, text(result)
    assert result.structured_content["reclaimed"] == ["supply"]


async def queued(app, session, write):
    change, off = await with_a_turn_off_waiting(
        app, session, "supply_output_off", write
    )
    assert not change.is_error and not off.is_error, (text(change), text(off))
    assert "a turn-off was waiting" in text(change)
    return change


@asynccontextmanager
async def pending(bench, session, mode="local", limit=3):
    """Restart with a deferred lower, preserving the instrument and the file."""
    async with bench(audit=True, volts=6) as (old, sim, path, client):
        changed = await queued(
            old, session, lambda: lower(client, {"CH1": {"volts": limit}})
        )
        deferred = (
            "CH1's cap wasn't installed: a turn-off was waiting, so the lower stopped"
            " once the bench file was written; it is installed at the next connection"
            f" or output_on. The target for CH1 is {limit:g} V"
        )
        assert deferred in changed.structured_content["notices"]
        assert deferred in await supply_notices(client)
        assert load_bench(path).units["supply"].limits["CH1"]["volts"] == limit
        assert sim.channels["CH1"].vlimit == 6 and not sim.master
        if not mode.startswith("write"):
            # The stop left no lease: a write takes the supply into remote and holds it.
            hold = {"channels": {"CH1": {"enabled": False}}}
            assert not (await client.call_tool("supply_configure", hold)).is_error
            sim.press_menu()
            assert (await client.call_tool("supply_output_on", ON)).is_error
            assert old.leases.taken_back("supply")
    sim.panel_select("CH1")
    if mode == "write-skip":
        sim.panel_combine("SERIES")
    if mode == "write-fail":
        sim.ignore_next(f"VOLTAGE:LIMIT {limit:g}")
    if mode in ("equal", "tighter"):
        sim.panel_set_vlimit(
            "CH1", dict(VALUES)[limit] if mode == "equal" else 0.5, True
        )
    mark = len(sim.received)
    release = sim.hold_next("SYSTEM:REMOTE") if mode == "write-held" else None
    if mode == "hold":
        release = sim.hold_next("*IDN?")
    if mode == "lost":
        sim.ignore_next("*IDN?")
    app = daemon.build_app(
        path,
        drivers_dir=path.parent / daemon.DRIVERS_FOLDER,
        simulate=True,
        sims={"supply": sim},
        monotonic=old.monotonic,
        sleep=old.sleep,
        wall=old.wall,
        hand_back_poll_s=None,
    )
    async with running(app, session), connected(app, "legacy", session) as client:
        try:
            if mode == "hold":
                await wait_for(lambda: "*IDN?" in sim.received[mark:])
            elif release:
                await wait_for(lambda: "SYSTEM:REMOTE" in sim.received[mark:])
                identity = sim.received.index("*IDN?", mark)
                assert sim.received[identity:] == ["*IDN?", "SYSTEM:REMOTE"]
            else:
                await settle(app)
            yield app, sim, path, client
        finally:
            if release:
                release.set()
    sim.check_edges()


@pytest.mark.parametrize("mode", ["write-skip", "write-fail", "write-held"])
@pytest.mark.parametrize("layout", ["2230", "2220"])
async def test_writable_startup_publishes_targets(bench, session, mode):
    async with pending(bench, session, mode) as (_, sim, _, client):
        assert sim.channels["CH1"].vlimit == 6 and not sim.master
        lines = await supply_notices(client)
        if mode == "write-skip":
            assert any(
                "wasn't installed at connect" in n and "Series" in n for n in lines
            )
        if mode == "write-fail":
            assert any("couldn't be verified" in n for n in lines)
        assert targets(lines) == ["3 V"], lines


@pytest.mark.parametrize("reclaimed", [False, True])
async def test_fresh_pair_confirms_the_panel_correction(bench, session, reclaimed):
    async with pending(bench, session) as (_, sim, _, client):
        sim.panel_set_vlimit("CH1", 3, True)
        if reclaimed:
            await reclaim(client)
        assert targets(await supply_notices(client)) == ["3 V"]
        mark = len(sim.sent)
        result = await client.call_tool("supply_status", {})
        assert not result.is_error, text(result)
        wire = [s.text for s in sim.sent[mark:] if s.channel == "CH1"]
        assert wire.index("VOLTAGE:LIMIT?") < wire.index("VOLTAGE:LIMIT:STATE?")
        ch = result.structured_content["channels"]["CH1"]
        assert (ch["vlimit"], ch["vlimit_on"]) == (3, True)
        assert targets(await supply_notices(client)) == []
        assert targets(result.structured_content["notices"]) == []


@pytest.mark.parametrize("fault", ["off", "above", "value", "state"])
async def test_fresh_status_reopens_only_the_unconfirmed_target(bench, fault):
    async with bench(audit=True) as (_, sim, _, client):
        assert not targets(await supply_notices(client))
        sim.panel_select("CH1")
        sim.panel_set_vlimit("CH1", 5.001 if fault == "above" else 5, fault != "off")
        if fault == "value":
            sim.garble_next("VOLTAGE:LIMIT?")
        if fault == "state":
            sim.garble_next("VOLTAGE:LIMIT:STATE?")
        status = await client.call_tool("supply_status", {})
        assert not status.is_error, text(status)
        lines = await supply_notices(client)
        assert targets(lines) == ["5 V"]
        assert not targets(lines, "CH2")
        sim.panel_set_vlimit("CH1", 4.999, True)
        assert targets(await supply_notices(client)) == ["5 V"]
        assert not (await client.call_tool("supply_status", {})).is_error
        assert not targets(await supply_notices(client))


async def test_fresh_startup_snapshot_can_confirm_a_second_channel(bench, session):
    async with pending(bench, session) as (_, sim, _, client):
        lines = await supply_notices(client)
        assert targets(lines) == ["3 V"]
        assert sim.channels["CH2"].vlimit_on
        assert not targets(lines, "CH2")


@pytest.mark.parametrize(
    "case, expected",
    [
        ("off", ["3.6 V"]),
        ("unplug", []),
        ("queued", ["2.5 V"]),
        ("failed", ["2.5 V"]),
        ("replug", ["2 V"]),
        ("interrupted", ["2 V"]),
        ("confirmed", []),
        ("normal", []),
        ("drop", []),
    ],
)
@pytest.mark.parametrize("layout", ["2230", "2220"])
async def test_target_after_another_lower(bench, session, case, expected, monkeypatch):
    async with pending(bench, session) as (app, sim, path, client):
        ch = sim.channels["CH1"]
        down = {"CH1": {"volts": 2}}
        if case in ("off", "drop", "unplug"):
            sim.panel_set_vlimit("CH1", 6, False)
            sim.panel_enable("CH1", True)
            sim.panel_on("CH1")
            await reclaim(client)
            assert not (await lower(client, down)).is_error and not ch.vlimit_on
            off = await client.call_tool("supply_output_off", {})
            assert not off.is_error
            check_stop(sim, off)
        else:
            await reclaim(client)
            await queued(app, session, lambda: lower(client, down))
            assert ch.vlimit_on and ch.vlimit == 3
        before = targets(await supply_notices(client))
        assert set(before) == {"2 V"}
        mark = len(sim.received)
        if case == "replug":
            sim.gone = True
            sim.gone = False
            sim.panel_combine("SERIES")
            await client.call_tool("supply_status", {})
            assert "*IDN?" in sim.received[mark:] and ch.vlimit == 3
        elif case == "interrupted":
            release = sim.hold_next("VOLTAGE:LIMIT:STATE ON")
            task = asyncio.create_task(client.call_tool("supply_output_on", ON))
            try:
                await wait_for(lambda: "VOLTAGE:LIMIT:STATE ON" in sim.received[mark:])
                sim.gone = True
            finally:
                release.set()
                result = await task
                sim.gone = False
            assert result.is_error and not sim.master
            tail = sim.received[mark:]
            assert "VOLTAGE:LIMIT:STATE?" not in tail[tail.index("VOLTAGE:LIMIT 2") :]
        elif case == "confirmed":
            assert not (await sim.approved_on(client, ON)).is_error
            assert ch.vlimit == 2 and ch.vlimit_on
        else:
            fields = {"volts": 3.6 if case == "off" else 2.5}
            if case in ("drop", "unplug"):
                fields = {"supply_volts_cap": False}

            async def change():
                return await raise_to(app, client, {"CH1": fields})

            if case == "queued":
                await queued(app, session, change)
            else:
                if case == "unplug":
                    commit = app.commit_bench

                    def disconnect(*args):
                        written = commit(*args)
                        sim.gone = True
                        return written

                    monkeypatch.setattr(app, "commit_bench", disconnect)
                if case == "failed":
                    sim.ignore_next("VOLTAGE:LIMIT 2.5")
                result = await change()
                sim.gone = False
                assert result.is_error == (case in ("failed", "unplug")), text(result)
            stored = load_bench(path).units["supply"].limits["CH1"]
            assert all(stored[k] == v for k, v in fields.items())
            if case == "normal":
                assert ch.vlimit_on and ch.vlimit == 2.5
            if case in ("queued", "failed"):
                assert ch.vlimit == 3
        lines = await supply_notices(client)
        assert targets(lines) == expected, lines
        if case != "drop":
            assert before == ["2 V"]


async def test_frozen_raise_names_the_renamed_limit(bench, session, monkeypatch):
    async with pending(bench, session) as (app, sim, path, client):
        sim.panel_enable("CH1", True)
        sim.panel_on("CH1")
        await reclaim(client)
        assert not (await lower(client, {"CH2": {"volts": 5}})).is_error
        off = await client.call_tool("supply_output_off", {})
        assert not off.is_error
        check_stop(sim, off)
        assert targets(await supply_notices(client)) == ["3 V"]

        def fail(*args):
            raise OSError("limits record write failed")

        monkeypatch.setattr(app, "_write_limits_record", fail)
        result = await raise_to(app, client, {"CH1": {"volts": 3.6}})
        assert result.is_error and app.frozen_reason
        assert load_bench(path).units["supply"].limits["CH1"]["volts"] == 3.6
        assert targets(await supply_notices(client)) == ["3.6 V"]
        # The installation bound remains tighter than the displayed file target.
        sim.gone = True
        sim.gone = False
        status = await client.call_tool("supply_status", {})
        assert not status.is_error, text(status)
        assert sim.channels["CH1"].vlimit == 3
        assert targets(await supply_notices(client)) == []


@pytest.mark.parametrize(
    "mode,limit,expected",
    [
        ("equal", 1, 1),  # Panel cap matches the low limit.
        ("equal", 4.1256, 4.125),  # Panel cap matches the rounded limit.
        ("equal", 5.5, 5.5),  # Panel cap matches the highest limit.
        ("tighter", 3, 3),  # Keep the 0.5 V cap under a whole-volt limit.
        ("tighter", 3.6, 3.6),  # Keep the 0.5 V cap under a fractional limit.
        ("write", 3, 3),  # Install the exact limit.
        ("write", 4.1256, 4.125),  # Round down before installing.
    ],
)
async def test_confirmed_caps_have_no_target(bench, session, mode, limit, expected):
    async with pending(bench, session, mode, limit) as (_, sim, _, client):
        ch = sim.channels["CH1"]
        assert ch.vlimit_on and ch.vlimit == (0.5 if mode == "tighter" else expected)
        lines = await supply_notices(client)
        assert not targets(lines)
        assert any("was only read" in n for n in lines) == (mode != "write")


async def test_unmanaged_gets_no_target_or_cap_write(bench):
    async with bench(audit=True, managed=False, volts=5.5) as (_, sim, _, client):
        assert not any("The target for" in n for n in await supply_notices(client))
        assert not any(m.text.startswith("VOLTAGE:LIMIT ") for m in sim.sent)


@pytest.mark.parametrize("limit,expected", [*VALUES, (3, None)])
async def test_cap_at_every_master_edge(bench, session, limit, expected, monkeypatch):
    async with pending(bench, session, limit=limit) as (_, sim, _, client):
        ch = sim.channels["CH1"]
        start = len(sim.sent)
        edges = []
        original = sim._set

        def record(channel, name, value):
            if name == "master" and value:
                edges.append((ch.vlimit, ch.vlimit_on, len(sim.sent)))
            original(channel, name, value)

        monkeypatch.setattr(sim, "_set", record)
        assert targets(await supply_notices(client)) == [f"{limit:g} V"]
        refused = await client.call_tool("supply_output_on", ON)
        assert refused.is_error and "bench_reclaim" in text(refused)
        assert len(sim.sent) == start and not edges
        await reclaim(client)
        assert ch.vlimit == 6 and not sim.master
        if expected is None:
            for _ in range(2):
                sim.ignore_next("VOLTAGE:LIMIT 3")
            on = await client.call_tool("supply_output_on", ON)
            assert on.is_error and not edges and not sim.master and ch.vlimit == 6
            assert not any(s.text == "OUTPUT ON" for s in sim.sent[start:])
            assert targets(await supply_notices(client)) == ["3 V"]
            return
        on = await sim.approved_on(client, ON)
        assert not on.is_error and sim.live() == {"CH1"}, text(on)
        [(volts, active, end)] = edges
        assert active and volts == expected <= limit
        assert sim.sent[end - 1].text == "OUTPUT ON"
        wire = [
            s.text
            for s in sim.sent[start : end - 1]
            if s.channel == "CH1" and s.text.startswith("VOLTAGE:LIMIT")
        ]
        write = f"VOLTAGE:LIMIT {expected:g}"
        assert wire[wire.index(write) :] == [
            write,
            "VOLTAGE:LIMIT?",
            "VOLTAGE:LIMIT:STATE ON",
            "VOLTAGE:LIMIT:STATE?",
            "VOLTAGE:LIMIT?",
            "VOLTAGE:LIMIT:STATE?",
            "VOLTAGE:LIMIT?",
            "VOLTAGE:LIMIT:STATE?",
        ], wire
        assert not targets(await supply_notices(client))
        stopped = await client.call_tool("supply_output_off", {})
        assert not stopped.is_error and not sim.master and not sim.live()
        check_stop(sim, stopped)


async def test_rewriting_a_confirmed_cap_needs_a_new_state(bench):
    async with bench(audit=True, volts=3) as (app, sim, path, client):
        assert not targets(await supply_notices(client))
        release = sim.hold_next("VOLTAGE:LIMIT:STATE ON")
        mark = len(sim.received)
        task = asyncio.create_task(raise_to(app, client, {"CH1": {"volts": 4}}))
        try:
            await wait_for(lambda: "VOLTAGE:LIMIT:STATE ON" in sim.received[mark:])
            assert load_bench(path).units["supply"].limits["CH1"]["volts"] == 4
            assert sim.channels["CH1"].vlimit == 4
            during = await supply_notices(client)
        finally:
            release.set()
            result = await task
        assert not result.is_error, text(result)
        assert targets(during) == ["4 V"]
        assert not targets(await supply_notices(client))


@pytest.mark.parametrize("refused_swap", [False, True])
async def test_renamed_policy_manages_a_new_cap_while_frozen(
    bench, refused_swap, monkeypatch
):
    def fail(*args):
        raise OSError("after rename")

    options = {} if refused_swap else {"on_rename": fail}
    async with bench(audit=True, managed=False, **options) as (app, sim, path, client):
        driver = app.drivers["supply"]
        if refused_swap:
            monkeypatch.setattr(driver, "replace_unit", fail)
        result = await lower(client, {"CH1": {"supply_volts_cap": True}})
        assert result.is_error and app.frozen_reason
        assert load_bench(path).units["supply"].limits["CH1"]["supply_volts_cap"]
        assert not driver._managed("CH1")
        app.workers["supply"].mark_taken_back(app.wall())
        sim.gone = True
        sim.gone = False
        sim.panel_select("CH1")
        sim.panel_set_vlimit("CH1", 6, True)
        assert not (await client.call_tool("supply_status", {})).is_error
        assert targets(await supply_notices(client)) == ["5 V"]


@pytest.mark.parametrize("change", ["raise", "lower"])
@pytest.mark.parametrize("layout", ["2230", "2220"])
async def test_an_unsent_command_cannot_invalidate_a_fresh_pair(bench, session, change):
    async with bench(audit=True, volts=3) as (app, sim, _, client):
        if change == "raise":
            # The follow reads the old, tighter cap under the new policy, then
            # checks CH1 off just before it would replace the cap.
            count = len(sim.channels) + 1
            expected = 3

            async def write():
                return await raise_to(app, client, {"CH1": {"volts": 4}})
        else:
            # The lower verifies the install. Stop before its extra cap read.
            count = 4
            expected = 2

            async def write():
                return await lower(client, {"CH1": {"volts": 2}})

        mark = len(sim.sent)
        result, stopped, held = await stop_after_command(
            app, sim, session, "supply_output_off", "channel.output?", count, write
        )
        assert not result.is_error and not stopped.is_error, (
            text(result),
            text(stopped),
        )
        assert optional_before_off(sim, held) == [] and not sim.master
        wire = [s.text for s in sim.sent[mark:held] if s.channel == "CH1"]
        assert "VOLTAGE:LIMIT:STATE?" in wire
        if change == "raise":
            assert not any(s.startswith("VOLTAGE:LIMIT ") for s in wire)
        else:
            assert wire[wire.index("VOLTAGE:LIMIT 2") :][:4] == [
                "VOLTAGE:LIMIT 2",
                "VOLTAGE:LIMIT?",
                "OUTPUT?",
                "OUTPUT:ENABLE?",
            ]
            assert (
                "VOLTAGE:LIMIT:STATE?" in wire[wire.index("VOLTAGE:LIMIT:STATE ON") :]
            )
        ch = sim.channels["CH1"]
        assert (ch.vlimit, ch.vlimit_on) == (expected, True)
        assert targets(await supply_notices(client)) == []


async def test_frozen_drop_withdraws_a_target_without_any_follow(bench):
    def fail(*args):
        raise OSError("after rename")

    async with bench(audit=True, on_rename=fail) as (app, sim, path, client):
        sim.panel_set_vlimit("CH1", 6, True)
        assert not (await client.call_tool("supply_status", {})).is_error
        assert targets(await supply_notices(client)) == ["5 V"]
        result = await raise_to(app, client, {"CH1": {"supply_volts_cap": False}})
        assert result.is_error and app.frozen_reason
        assert not load_bench(path).units["supply"].limits["CH1"]["supply_volts_cap"]
        assert app.drivers["supply"]._managed("CH1")
        assert not targets(await supply_notices(client))


async def test_zero_target_survives_an_unrelated_missing_reading(bench):
    async with bench(audit=True) as (_, sim, _, client):
        sim.panel_set("CH1", volts=0)
        assert not (await lower(client, {"CH1": {"volts": 0}})).is_error
        sim.panel_set_vlimit("CH1", 0, False)
        sim.panel_set_vlimit("CH2", 1, False)
        assert not (await client.call_tool("supply_status", {})).is_error
        lines = await supply_notices(client)
        assert targets(lines) == ["0 V"] and targets(lines, "CH2") == ["30 V"]
        sim.panel_set_vlimit("CH1", 0, True)
        sim.garble_next("OUTPUT:TIMER?")
        status = await client.call_tool("supply_status", {})
        assert not status.is_error, text(status)
        assert status.structured_content["channels"]["CH1"]["timer_on"] is None
        lines = await supply_notices(client)
        assert not targets(lines) and targets(lines, "CH2") == ["30 V"]


async def test_another_units_freeze_cannot_publish_an_unwritten_target(
    bench, monkeypatch
):
    async with bench(audit=True) as (app, sim, path, client):
        sim.panel_set_vlimit("CH1", 7, True)

        def freeze_before_rename(*args):
            app._freeze(OSError("another unit froze the service"))
            raise OSError("this edit did not reach rename")

        monkeypatch.setattr(app, "commit_bench", freeze_before_rename)
        result = await raise_to(app, client, {"CH1": {"volts": 6}})
        assert result.is_error and app.frozen_reason
        assert load_bench(path).units["supply"].limits["CH1"]["volts"] == 5
        assert targets(await supply_notices(client)) == ["5 V"]


def target_text(volts, channel="CH1", *, taken_back=False):
    before = (
        "Before the first write once the supply is no longer taken back, Beamfind"
        " will re-check the cap and install it if needed and safe. "
        if taken_back
        else ""
    )
    return (
        f"{channel}'s cap isn't confirmed. {before}Beamfind can retry at the next"
        f" connection or output_on. The target for {channel} is {volts:g} V"
    )


@pytest.mark.parametrize("where", ["rename", "replace", "record", "damaged"])
async def test_raise_interrupted_after_rename(bench, monkeypatch, where):
    def interrupt(*args):
        if where == "damaged":
            monkeypatch.delitem(driver._readings, "CH1")
        raise SystemExit("interrupted publication")

    options = {"on_rename": interrupt} if where == "rename" else {}
    async with bench(audit=True, volts=3, **options) as (app, sim, path, client):
        driver = app.drivers["supply"]
        if where == "replace":
            monkeypatch.setattr(driver, "replace_unit", interrupt)
        if where in ("record", "damaged"):
            monkeypatch.setattr(app, "_write_limits_record", interrupt)
        # Catch the exit at the worker boundary so it cannot kill pytest.
        original = driver._raise
        exits = []

        def run(*args):
            try:
                return original(*args)
            except SystemExit as exc:
                exits.append(str(exc))
                raise lowers.ToolError("interrupted publication") from exc

        monkeypatch.setattr(driver, "_raise", run)
        sim.panel_set_vlimit("CH1", 6, True)
        result = await raise_to(app, client, {"CH1": {"volts": 5}})
        assert result.is_error and exits == ["interrupted publication"]
        assert app.frozen_reason and sim.channels["CH1"].vlimit == 6
        assert load_bench(path).units["supply"].limits["CH1"]["volts"] == 5
        lines = await supply_notices(client)
        assert [n for n in lines if "target for CH1" in n] == [target_text(5)]
        sim.gone = True
        sim.gone = False
        assert not (await client.call_tool("supply_status", {})).is_error
        assert sim.channels["CH1"].vlimit == 3
        assert not targets(await supply_notices(client))


@pytest.mark.parametrize("after", [False, True])
async def test_cap_write_loses_device(bench, monkeypatch, after):
    async with bench(audit=True, volts=3) as (app, sim, _, client):
        transport = app.workers["supply"]._transport
        port, send = transport._port, transport.send
        seen = []

        def fail(*args):
            seen.append(True)
            raise DeviceGone("unplugged")

        def attempt(command, deadline):
            if command != "VOLTAGE:LIMIT 4":
                return send(command, deadline)
            if after:
                send(command, deadline)
                fail()
            with monkeypatch.context() as patch:
                patch.setattr(port, "set_timeout", fail)
                send(command, deadline)

        monkeypatch.setattr(transport, "send", attempt)
        result = await raise_to(app, client, {"CH1": {"volts": 4}})
        assert result.is_error and seen == [True]
        assert (b"VOLTAGE:LIMIT 4\n" in port.writes) == after
        assert sim.channels["CH1"].vlimit == (4 if after else 3)
        lines = await supply_notices(client)
        assert [n for n in lines if "target for CH1" in n] == (
            [target_text(4)] if after else []
        )


@pytest.mark.parametrize("change", ["lower", "raise", "drop"])
async def test_target_during_publication(bench, session, change, monkeypatch):
    async with pending(bench, session) as (app, sim, path, client):
        sim.panel_enable("CH1", True)
        sim.panel_on("CH1")
        await reclaim(client)
        assert not (await lower(client, {"CH2": {"volts": 5}})).is_error
        assert not (await client.call_tool("supply_output_off", {})).is_error
        assert targets(await supply_notices(client)) == ["3 V"]
        ready, resume = threading.Event(), threading.Event()
        original = app._write_limits_record

        def paused(*args):
            ready.set()
            assert resume.wait(10)
            original(*args)

        monkeypatch.setattr(app, "_write_limits_record", paused)
        if change == "lower":
            write = lower(client, {"CH1": {"volts": 2}})
        else:
            fields = {"supply_volts_cap": False} if change == "drop" else {"volts": 3.6}
            write = raise_to(app, client, {"CH1": fields})
        task = asyncio.create_task(write)
        try:
            await wait_for(ready.is_set)
            status = await client.call_tool("bench_status", {})
            [unit] = status.structured_content["units"]
            policy = load_bench(path).units["supply"].limits["CH1"]
            assert {"high_voltage_v": 30, **policy} == unit["limits"]["CH1"]
            current = [n for n in unit["notices"] if "target for CH1" in n]
        finally:
            resume.set()
            result = await task
        assert not result.is_error and not targets(await supply_notices(client))
        assert current == ([] if change == "drop" else [target_text(policy["volts"])])


async def test_local_selection_moves_during_cap_query(bench, session):
    async with pending(bench, session) as (_, sim, _, client):
        sim.panel_set_vlimit("CH2", 2, True)
        sim.gone = True
        sim.gone = False
        sim.panel_select("CH1")
        mark, pos = len(sim.sent), len(sim.received)
        release = sim.hold_next("VOLTAGE:LIMIT?")
        task = asyncio.create_task(client.call_tool("supply_status", {}))
        try:
            await wait_for(lambda: "VOLTAGE:LIMIT?" in sim.received[pos:])
            assert not sim.remote
            sim.panel_select("CH2")
        finally:
            release.set()
            result = await task
        pairs = [
            m.channel for m in sim.sent[mark:] if m.text.startswith("VOLTAGE:LIMIT")
        ]
        assert pairs[:2] == ["CH2", "CH2"]
        assert not result.is_error and sim.channels["CH1"].vlimit == 6
        lines = await supply_notices(client)
        assert [n for n in lines if "target for CH1" in n] == [
            target_text(3, taken_back=True)
        ]


@pytest.mark.parametrize("mode", ["hold", "lost", "write-skip", "write-fail"])
@pytest.mark.parametrize("layout", ["2230", "2220"])
async def test_target_at_startup(bench, session, mode):
    async with pending(bench, session, mode) as (_, sim, _, client):
        assert sim.channels["CH1"].vlimit == 6 and not sim.master
        lines = await supply_notices(client)
        assert [n for n in lines if "target for CH1" in n] == [
            target_text(3, taken_back=mode in ("hold", "lost"))
        ]
