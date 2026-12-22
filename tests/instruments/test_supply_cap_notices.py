"""Cap notice wording, explanations and evidence across worker calls."""

import pytest

from beamfind.config import load_bench
from beamfind.transports.base import DeviceGone
from beamfind.workers import Refused, SequenceContext
from tests.instruments import test_supply_limits_lower as lowers
from tests.instruments.test_supply_cap_targets import pending, reclaim, targets
from tests.instruments.test_supply_limits_lower import ON, lower, supply_notices
from tests.instruments.test_supply_limits_raise import (
    cap_writes,
    optional_before_off,
    raise_to,
    stop_after_command,
    with_a_turn_off_waiting,
)
from tests.output_audit import check_off, check_stop
from tests.test_server import settle, text

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("output_audit")]
bench = lowers.bench
session = lowers.session


@pytest.fixture(params=["2230"])
def layout(request):
    return request.param


@pytest.mark.parametrize("mode", ["status", "local", "series", "ignored", "recheck"])
@pytest.mark.parametrize("layout", ["2230", "2220"])
async def test_verbatim(bench, session, mode):
    async with bench(audit=True) as (app, sim, _, client):
        result, off = await with_a_turn_off_waiting(
            app,
            session,
            "supply_output_off",
            lambda: lower(client, {"CH1": {"volts": 3}}),
        )
        assert not result.is_error and not off.is_error
        line = (
            "CH1's cap wasn't installed: a turn-off was waiting, so the lower stopped"
            " once the bench file was written; it is installed at the next connection"
            " or output_on. The target for CH1 is 3 V"
        )
        assert line in result.structured_content[
            "notices"
        ] and line in await supply_notices(client)
        if mode in ("local", "recheck"):
            sim.press_menu()
            assert (await client.call_tool("supply_output_on", ON)).is_error
            assert app.leases.taken_back("supply")
        if mode == "status":
            assert not (await lower(client, {"CH2": {"volts": 5}})).is_error
        elif mode == "recheck":
            sim.panel_combine("SERIES")
            await reclaim(client)
            assert (await client.call_tool("supply_output_on", ON)).is_error
        else:
            sim.gone = True
            sim.gone = False
            sim.panel_select("CH1")
        if mode == "series":
            sim.panel_combine("SERIES")
        if mode == "ignored":
            sim.ignore_next("VOLTAGE:LIMIT 3")
        status = await client.call_tool("supply_status", {})
        assert not status.is_error and sim.channels["CH1"].vlimit == 5
        standing = await supply_notices(client)
        shown = status.structured_content["notices"]
        sim.panel_set_vlimit("CH1", 3, True)
        assert not (await client.call_tool("supply_status", {})).is_error
        final = targets(await supply_notices(client))
    assert line in standing, [n for n in standing if "The target for CH1" in n]
    assert line in shown
    assert targets(standing) == ["3 V"]
    # A paired carrier's cap is the combined output's: it never confirms CH1's
    # own target until the mode reads NONE (Plan 1.2 Task 3 review).
    assert final == (["3 V"] if mode in ("series", "recheck") else [])


async def test_live_result(bench, session):
    async with bench(audit=True) as (app, sim, _, client):
        sim.panel_enable("CH1", True)
        sim.panel_on("CH1")
        assert sim.live() == {"CH1"}
        result, off, _ = await stop_after_command(
            app,
            sim,
            session,
            "supply_output_off",
            "output.state?",
            2,
            lambda: lower(client, {"CH1": {"volts": 3}}),
        )
        assert not result.is_error and not off.is_error and not sim.master
        verified = await supply_notices(client)
        [op] = app.journal.operations()
        recorded = op["outcome_detail"]["notices"]
        read = await client.call_tool("supply_status", {})
        assert read.structured_content["channels"]["CH1"]["live"] == "off"
        standing = await supply_notices(client)
        result_lines = result.structured_content["notices"]
    assert targets(standing) == ["3 V"]
    for lines in (result_lines, recorded):
        assert targets(lines) == ["3 V"], lines
        assert any("CH1 is on:" in n for n in lines)
        assert any(
            "a turn-off was waiting" in n and n.endswith(". The target for CH1 is 3 V")
            for n in lines
        )
    for lines in (verified, standing):
        assert not [n for n in lines if n.startswith("CH1 is on:")]
        assert targets(lines) == ["3 V"]


@pytest.mark.parametrize("op", ["raise", "lower", "on"])
@pytest.mark.parametrize("fault", ["deadline", "refusal"])
async def test_unsent_cap_command(bench, monkeypatch, op, fault):
    async with bench(audit=True, volts=3) as (app, sim, path, client):
        original = SequenceContext._io_deadline
        expired = []

        def expire(ctx, command):
            if (
                (op == "raise" and command == "VOLTAGE:LIMIT 4")
                or (
                    op == "lower"
                    and command == "VOLTAGE:LIMIT?"
                    and "VOLTAGE:LIMIT 2" in sim.received[:-1]
                )
                or (
                    op == "on"
                    and command == "VOLTAGE:LIMIT?"
                    and sim.received[-1] == "VOLTAGE:LIMIT 3"
                )
            ):
                expired.append(command)
                if fault == "refusal":
                    raise Refused("command refused before transport I/O")
                ctx.deadline = ctx.clock()
            return original(ctx, command)

        monkeypatch.setattr(SequenceContext, "_io_deadline", expire)
        mark = len(sim.sent)
        if op == "raise":
            result = await raise_to(app, client, {"CH1": {"volts": 4}})
        elif op == "lower":
            result = await lower(client, {"CH1": {"volts": 2}})
        else:
            sim.panel_set_vlimit("CH1", 5, True)
            result = await client.call_tool("supply_output_on", ON)
        assert len(expired) == 1 and result.is_error and not sim.master
        stored = load_bench(path).units["supply"].limits["CH1"]["volts"]
        ch = sim.channels["CH1"]
        assert ch.vlimit_on and ch.vlimit <= stored
        wire = [
            m.text
            for m in sim.sent[mark:]
            if m.channel == "CH1" and m.text.startswith("VOLTAGE:LIMIT")
        ]
        observed = targets(await supply_notices(client))
        snap = app.workers["supply"].state.snapshot["channels"]["CH1"]
    if op == "on":
        assert wire[-1] == "VOLTAGE:LIMIT 3"
        assert snap["vlimit"] is None and snap["vlimit_on"] is None
        assert observed == ["3 V"]
    else:
        pair = ["VOLTAGE:LIMIT?", "VOLTAGE:LIMIT:STATE?"]
        if op == "raise":
            assert wire == pair * 3
        else:
            assert wire[-4:] == [
                "VOLTAGE:LIMIT 2",
                pair[0],
                "VOLTAGE:LIMIT:STATE ON",
                pair[1],
            ]
        assert observed == []


@pytest.mark.parametrize("mode", ["NONE", "PARALLEL"])
@pytest.mark.parametrize("layout", ["2230", "2220"])
async def test_a_changed_mode_retires_the_old_reason(bench, session, mode):
    async with pending(bench, session, "write-skip") as (_, sim, _, client):
        before = await supply_notices(client)
        [series] = [n for n in before if "CH1's cap" in n and "Series" in n]
        sim.panel_combine(mode)
        status = await client.call_tool("supply_status", {})
        assert not status.is_error, text(status)
        assert status.structured_content["combine"] == mode
        lines = await supply_notices(client)
        assert targets(lines) == ["3 V"]
        assert series not in lines


async def test_panel_off_withdraws_only_the_corresponding_live_reason(bench):
    async with bench(audit=True) as (_, sim, _, client):
        for name in ("CH1", "CH2"):
            sim.panel_enable(name, True)
        sim.panel_on("CH1", "CH2")
        assert sim.live() == {"CH1", "CH2"}
        result = await lower(client, {"CH1": {"volts": 3}, "CH2": {"volts": 5}})
        assert not result.is_error, text(result)
        before = await supply_notices(client)
        assert all(
            any(n.startswith(f"{name} is on:") for n in before)
            for name in ("CH1", "CH2")
        )
        sim.panel_enable("CH1", False)
        status = await client.call_tool("supply_status", {})
        assert not status.is_error and sim.live() == {"CH2"}
        lines = await supply_notices(client)
        assert targets(lines) == ["3 V"] and targets(lines, "CH2") == ["5 V"]
        assert any(n.startswith("CH2 is on:") for n in lines)
        assert not any(n.startswith("CH1 is on:") for n in lines)


async def test_off_keeps_over_limit_warning_without_live_advice(bench):
    async with bench(audit=True) as (_, sim, _, client):
        sim.panel_enable("CH1", True)
        sim.panel_on("CH1")
        sim.panel_set("CH1", amps=1.2)
        assert not (await client.call_tool("supply_status", {})).is_error
        assert any("while it is on" in n for n in await supply_notices(client))
        off = await client.call_tool("supply_output_off", {})
        check_stop(sim, off)
        assert not off.is_error and not sim.master
        [line] = [
            n for n in await supply_notices(client) if "CH1's setpoint, 1.2 A" in n
        ]
        assert "while it is on" not in line and "supply_set_live" not in line
        assert "supply_configure" in line


@pytest.mark.parametrize(
    "replug,limit,want",
    [
        (False, 1, 1),  # Release at the low limit.
        (True, 3, 3),  # Re-identify after a replug before stopping.
        (False, 3.6, 3.6),  # Represent the fractional limit exactly.
        (False, 4.1256, 4.125),  # Round down to a whole millivolt.
        (True, 5.5, 5.5),  # Replug after release at the high limit and 0.5 A.
        (False, 3, None),  # Two ignored writes prevent release.
    ],
)
async def test_release_at_the_representable_limit(bench, session, limit, want, replug):
    async with pending(bench, session, limit=limit) as (app, sim, path, client):
        stored = load_bench(path).units["supply"].limits["CH1"]["volts"]
        assert stored == limit
        assert any("was only read" in n for n in await supply_notices(client))
        assert not any(m.text == "OUTPUT ON" for m in sim.sent)
        setting = {"volts": want or limit, "amps": 0.5 if limit == 5.5 else 0.3}
        sim.panel_set("CH1", **setting)
        args = ON | {"expect": {"CH1": setting}}
        start = len(sim.received)
        denied = await client.call_tool("supply_output_on", args)
        assert denied.is_error and len(sim.received) == start and not sim.master
        await reclaim(client)
        ch = sim.channels["CH1"]
        assert (ch.vlimit, ch.vlimit_on, sim.master) == (6, True, False)
        if want is None:
            for _ in range(2):
                sim.ignore_next("VOLTAGE:LIMIT 3")
        assert not any(m.text == "OUTPUT ON" for m in sim.sent)
        mark, pos = len(sim.transitions), len(sim.sent)
        if want is None:
            on = await client.call_tool("supply_output_on", args)
        else:
            on = await sim.approved_on(client, args)
        cap, active, edges = 6, True, []
        for event in sim.transitions[mark:]:
            if event.channel == "CH1" and event.field == "vlimit":
                cap = event.new
            if event.channel == "CH1" and event.field == "vlimit_on":
                active = event.new
            if event.field in ("master", "live") and event.new:
                assert active and cap <= stored
                edges.append((event.field, event.channel, cap))
        wire = [m.text for m in sim.sent[pos:]]
        if want is None:
            assert on.is_error and not edges and "OUTPUT ON" not in wire
            assert wire.count("VOLTAGE:LIMIT 3") == 2 and ch.vlimit == 6
            return
        assert not on.is_error and sim.live() == {"CH1"}
        assert edges == [("master", None, want), ("live", "CH1", want)]
        assert wire.count("OUTPUT ON") == 1
        traffic = [
            m.text
            for m in sim.sent[pos : pos + wire.index("OUTPUT ON")]
            if m.channel == "CH1" and m.text.startswith("VOLTAGE:LIMIT")
        ]
        assert traffic[-8:] == [
            f"VOLTAGE:LIMIT {want:g}",
            "VOLTAGE:LIMIT?",
            "VOLTAGE:LIMIT:STATE ON",
            "VOLTAGE:LIMIT:STATE?",
            "VOLTAGE:LIMIT?",
            "VOLTAGE:LIMIT:STATE?",
            "VOLTAGE:LIMIT?",
            "VOLTAGE:LIMIT:STATE?",
        ]
        assert not targets(await supply_notices(client))
        assert any(
            op["tool"] == "supply_output_on"
            and op["route"] == "prompt"
            and op["effect"] == "ENERGIZE"
            for op in app.journal.operations()
        )
        if replug:
            sim.gone = True
            sim.gone = False
        mark = len(sim.received)
        safe = await client.call_tool("bench_safe", {})
        assert not safe.is_error
        check_stop(sim, safe, "bench_safe")
        assert not sim.master and not sim.live()
        stop = sim.received[mark:]
        if replug:
            assert "*IDN?" in stop[: stop.index("OUTPUT OFF")]
        assert not any(
            s.startswith("VOLTAGE:LIMIT") for s in stop[: stop.index("OUTPUT OFF")]
        )


@pytest.mark.parametrize(
    "change, fields, target",
    [
        ("lower", {"amps": 0.1}, 5),
        ("raise", {"amps": 1.2}, 5),
        ("raise", {"volts": 6}, 6),
    ],
)
@pytest.mark.parametrize("layout", ["2230", "2220"])
async def test_paired_limit_change_explains_the_pending_cap(
    bench, change, fields, target
):
    async with bench(audit=True) as (app, sim, _, client):
        sim.panel_combine("PARALLEL")
        mark = len(sim.sent)
        if change == "lower":
            result = await lower(client, {"CH1": fields})
        else:
            result = await raise_to(app, client, {"CH1": fields})
        assert not result.is_error, text(result)
        assert not cap_writes(sim, mark)
        lines = await supply_notices(client)
        assert targets(lines) == [f"{target} V"]
        [reason] = [n for n in lines if "CH1's cap wasn't installed" in n]
        assert "Parallel" in reason and "not NONE (independent)" in reason
        assert not (await client.call_tool("supply_status", {})).is_error
        assert reason in await supply_notices(client)
        sim.panel_combine("NONE")
        sim.panel_set_vlimit("CH1", target, True)
        assert not (await client.call_tool("supply_status", {})).is_error
        confirmed = await supply_notices(client)
        assert reason not in confirmed and not targets(confirmed)


@pytest.mark.parametrize("layout", ["2230", "2220"])
async def test_unchanged_mode_and_failed_write_keep_their_reasons(bench, session):
    async with pending(bench, session, "write-skip") as (_, sim, _, client):
        before = await supply_notices(client)
        [series] = [n for n in before if "CH1's cap" in n and "Series" in n]
        assert not (await client.call_tool("supply_status", {})).is_error
        assert series in await supply_notices(client)
        sim.garble_next("INSTRUMENT:COMBINE?")
        await client.call_tool("supply_status", {})
        assert series in await supply_notices(client)
    async with pending(bench, session, "write-fail") as (_, _, _, client):
        before = await supply_notices(client)
        [failure] = [n for n in before if "couldn't be verified" in n]
        assert not (await client.call_tool("supply_status", {})).is_error
        assert failure in await supply_notices(client)


async def test_ordinary_live_lower_keeps_its_reason_and_single_target(bench):
    async with bench(audit=True) as (app, sim, _, client):
        sim.panel_enable("CH1", True)
        sim.panel_on("CH1")
        result = await lower(client, {"CH1": {"volts": 3}})
        assert not result.is_error and sim.live() == {"CH1"}
        lines = result.structured_content["notices"]
        assert targets(lines) == ["3 V"]
        assert any("CH1 is on:" in n for n in lines)
        [op] = app.journal.operations()
        assert op["outcome_detail"]["notices"] == lines
        sim.garble_next("CHANNEL:OUTPUT?")
        status = await client.call_tool("supply_status", {})
        assert status.structured_content["channels"]["CH1"]["live"] == "unknown"
        assert any(n.startswith("CH1 is on:") for n in await supply_notices(client))


@pytest.mark.parametrize("layout", ["2230", "2220"])
async def test_first_write_retains_the_original_local_target(bench, session):
    async with pending(bench, session) as (_, sim, _, client):
        [original] = [
            n for n in await supply_notices(client) if "The target for CH1" in n
        ]
        await reclaim(client)
        sim.panel_combine("SERIES")
        refused = await client.call_tool("supply_output_on", ON)
        assert refused.is_error and not sim.master
        lines = await supply_notices(client)
        assert targets(lines) == ["3 V"]
        assert original in lines


@pytest.mark.parametrize("change", ["raise", "enable"])
async def test_late_live_check_retires_after_a_verified_stop(
    bench, monkeypatch, change
):
    async with bench(audit=True, volts=3) as (app, sim, _, client):

        def turn_on_at_panel():
            sim.panel_enable("CH1", True)
            sim.panel_on("CH1")

        if change == "raise":
            sim.panel_set_vlimit("CH1", 6, True)
            commit = app.commit_bench

            def after_commit(*args):
                written = commit(*args)
                turn_on_at_panel()
                return written

            monkeypatch.setattr(app, "commit_bench", after_commit)
            result = await raise_to(app, client, {"CH1": {"volts": 4}})
            expected = "4 V"
        else:
            sim.panel_set_vlimit("CH1", 6, False)
            send = SequenceContext.send

            def after_value(ctx, entry, args=None):
                send(ctx, entry, args)
                if entry == "voltage.limit":
                    turn_on_at_panel()

            monkeypatch.setattr(SequenceContext, "send", after_value)
            result = await lower(client, {"CH1": {"volts": 2}})
            expected = "2 V"
        assert not result.is_error and sim.live() == {"CH1"}, text(result)
        before = await supply_notices(client)
        [live] = [n for n in before if "reads on" in n]
        assert targets(before) == [expected]
        stopped = await client.call_tool("bench_safe", {})
        check_stop(sim, stopped, "bench_safe")
        assert not stopped.is_error and not sim.master
        after = await supply_notices(client)
        assert targets(after) == [expected]
        assert live not in after


async def test_setup_snapshot_cannot_retire_a_later_live_warning(bench, monkeypatch):
    async with bench(audit=True) as (_, sim, _, client):
        sim.panel_set_vlimit("CH1", 6, False)
        sim.gone = True
        sim.gone = False
        send = SequenceContext.send

        def after_value(ctx, entry, args=None):
            send(ctx, entry, args)
            if entry == "voltage.limit":
                sim.panel_enable("CH1", True)
                sim.panel_on("CH1")

        monkeypatch.setattr(SequenceContext, "send", after_value)
        status = await client.call_tool("supply_status", {})
        assert not status.is_error and sim.live() == {"CH1"}
        assert not sim.channels["CH1"].vlimit_on
        lines = await supply_notices(client)
        assert targets(lines) == ["5 V"]
        assert any("wasn't enabled because the channel reads on" in n for n in lines)


@pytest.mark.parametrize("change", ["lower", "reconnect", "unread"])
async def test_a_cap_is_not_switched_on_once_its_channel_is_live(
    bench, monkeypatch, change
):
    """A channel turned on at the panel just after its cap's value is written: a cap
    switched on there could drop its live voltage, so it stays off. That holds
    too for a lower that can't read whether the channel is on ("unread")."""
    async with bench(audit=True) as (_, sim, _, client):
        sim.panel_set_vlimit("CH1", 6, False)
        send = SequenceContext.send

        def on_after_the_value(ctx, entry, args=None):
            send(ctx, entry, args)
            if entry == "voltage.limit":
                sim.panel_enable("CH1", True)
                sim.panel_on("CH1")
                if change == "unread":
                    sim.garble_next("CHANNEL:OUTPUT?")

        monkeypatch.setattr(SequenceContext, "send", on_after_the_value)
        if change == "reconnect":
            sim.gone = True
            sim.gone = False
            result, value = await client.call_tool("supply_status", {}), 5
        else:
            result, value = await lower(client, {"CH1": {"volts": 2}}), 2
        assert not result.is_error, text(result)
        assert sim.live() == {"CH1"}
        assert sim.channels["CH1"].vlimit == value  # its value was written first
        assert not sim.channels["CH1"].vlimit_on, change


@pytest.mark.parametrize("off_before_readback", [False, True])
async def test_unread_cap_follow_does_not_make_a_live_reason_permanent(
    bench, monkeypatch, off_before_readback
):
    async with bench(audit=True, volts=3) as (app, sim, _, client):
        sim.panel_set_vlimit("CH1", 6, True)
        commit = app.commit_bench

        def after_commit(*args):
            written = commit(*args)
            sim.panel_enable("CH1", True)
            sim.panel_on("CH1")
            sim.garble_next("VOLTAGE:LIMIT?")
            return written

        monkeypatch.setattr(app, "commit_bench", after_commit)
        if off_before_readback:
            driver = app.drivers["supply"]
            read = driver._read_caps

            def after_stop(ctx, channels):
                if channels == ["CH1"]:
                    sim.panel_press_output()
                return read(ctx, channels)

            monkeypatch.setattr(driver, "_read_caps", after_stop)
        result = await raise_to(app, client, {"CH1": {"volts": 4}})
        assert not result.is_error
        if off_before_readback:
            assert not sim.live()
            lines = await supply_notices(client)
            assert targets(lines) == ["4 V"]
            assert not any("CH1 reads on" in n for n in lines)
            return
        assert sim.live() == {"CH1"}
        [live] = [n for n in await supply_notices(client) if "CH1 reads on" in n]
        assert "read afterwards" in live
        off = await client.call_tool("supply_output_off", {})
        assert not off.is_error
        check_stop(sim, off)
        lines = await supply_notices(client)
        assert targets(lines) == ["4 V"]
        assert live not in lines


async def test_a_send_with_no_return_is_not_a_pre_send_refusal(bench, monkeypatch):
    async with bench(audit=True, volts=3) as (app, sim, _, client):
        transport = app.workers["supply"]._transport
        send = transport.send
        port = transport._port

        def disconnect(command, deadline):
            send(command, deadline)
            if command == "VOLTAGE:LIMIT 4":
                raise DeviceGone("lost during cap write")

        monkeypatch.setattr(transport, "send", disconnect)
        result = await raise_to(app, client, {"CH1": {"volts": 4}})
        assert result.is_error and not sim.master
        assert b"VOLTAGE:LIMIT 4\n" in port.writes
        assert sim.channels["CH1"].vlimit == 4
        assert targets(await supply_notices(client)) == ["4 V"]


async def test_a_queued_stop_keeps_each_channels_reason_and_one_target(bench, session):
    async with bench(audit=True) as (app, sim, _, client):
        for name in ("CH1", "CH2"):
            sim.panel_enable(name, True)
        sim.panel_on("CH1", "CH2")
        result, off, held = await stop_after_command(
            app,
            sim,
            session,
            "supply_output_off",
            "output.state?",
            4,
            lambda: lower(client, {"CH1": {"volts": 3}, "CH2": {"volts": 5}}),
        )
        assert not result.is_error and not off.is_error and not sim.live()
        assert optional_before_off(sim, held) == []
        lines = result.structured_content["notices"]
        [op] = app.journal.operations()
        assert op["outcome_detail"]["notices"] == lines
        assert targets(lines) == ["3 V"] and targets(lines, "CH2") == ["5 V"]
        for name in ("CH1", "CH2"):
            assert any(n.startswith(f"{name} is on:") for n in lines)
        standing = await supply_notices(client)
        assert targets(standing) == ["3 V"] and targets(standing, "CH2") == ["5 V"]
        assert not any("is on:" in n for n in standing)


@pytest.mark.parametrize("call", ["supply_status", "supply_output_on"])
@pytest.mark.parametrize("layout", ["2230", "2220"])
async def test_track_read_retires_series_even_on_a_refusal(bench, session, call):
    async with pending(bench, session, "write-skip") as (_, sim, _, client):
        sim.panel_combine("TRACK")
        mark = len(sim.received)
        reading = call == "supply_status"
        result = await client.call_tool(call, {} if reading else ON)
        assert result.is_error != reading and not sim.master
        assert "INSTRUMENT:COMBINE?" in sim.received[mark:]
        lines = await supply_notices(client)
        assert targets(lines) == ["3 V"]
        assert not any("Series" in n for n in lines)


async def test_live_reason_survives_an_unchanged_replug(bench):
    async with bench(audit=True) as (_, sim, _, client):
        sim.panel_enable("CH1", True)
        sim.panel_on("CH1")
        assert not (await lower(client, {"CH1": {"volts": 3}})).is_error
        [live] = [n for n in await supply_notices(client) if n.startswith("CH1 is on:")]
        sim.gone = True
        sim.gone = False
        status = (await client.call_tool("supply_status", {})).structured_content
        assert status["channels"]["CH1"]["live"] == "on"
        assert sim.channels["CH1"].vlimit == 5
        lines = await supply_notices(client)
        assert targets(lines) == ["3 V"] and live in lines


@pytest.mark.parametrize("value,active", [(5, True), (6, True), (3, False)])
async def test_equal_higher_or_disabled_cap_is_no_longer_kept(bench, value, active):
    async with bench(audit=True) as (_, sim, _, client):
        sim.panel_set_vlimit("CH1", 3, True)
        sim.gone = True
        sim.gone = False
        assert not (await client.call_tool("supply_status", {})).is_error
        assert any("CH1 cap 3.0 V on" in n for n in await supply_notices(client))
        sim.panel_set_vlimit("CH1", value, active)
        assert not (await client.call_tool("supply_status", {})).is_error
        lines = await supply_notices(client)
        assert not any("CH1 cap" in n and "tighter" in n for n in lines)
        assert targets(lines) == ([] if active and value == 5 else ["5 V"])


@pytest.mark.parametrize("entry", ["connect", "raise"])
@pytest.mark.parametrize("new", [2, 4])
async def test_kept(bench, entry, new):
    async with bench(audit=True, volts=5 if entry == "connect" else 3.6) as (
        app,
        sim,
        _,
        client,
    ):
        sim.panel_set_vlimit("CH1", 3, True)
        if entry == "connect":
            sim.gone = True
            sim.gone = False
            assert not (await client.call_tool("supply_status", {})).is_error
        else:
            assert not (await raise_to(app, client, {"CH1": {"volts": 5}})).is_error
        [old] = [
            n for n in await supply_notices(client) if n.startswith("CH1 cap 3.0 V on")
        ]
        sim.panel_set_vlimit("CH1", new, True)
        status = (await client.call_tool("supply_status", {})).structured_content
        assert status["channels"]["CH1"]["vlimit"] == new
        lines = await supply_notices(client)
        assert old not in lines
        [updated] = [n for n in lines if "CH1 cap" in n and "tighter" in n]
        assert f"CH1 cap {new}.0 V on" in updated and "5.0 V" in updated
        assert not targets(lines)


@pytest.mark.parametrize("quantity,value", [("amps", 1.2), ("volts", 5.5)])
@pytest.mark.parametrize("start_live", [True, False])
async def test_advice(bench, quantity, value, start_live):
    async with bench(audit=True) as (app, sim, _, client):
        if quantity == "volts":
            sim.panel_set_vlimit("CH1", 6, True)
        sim.panel_set("CH1", **{quantity: value})
        sim.panel_enable("CH1", True)
        if start_live:
            sim.panel_on("CH1")
        assert not (await client.call_tool("supply_status", {})).is_error
        [initial] = [n for n in await supply_notices(client) if "CH1's setpoint" in n]
        assert ("while it is on" in initial) == start_live
        for _ in range(2):
            safe = await client.call_tool("bench_safe", {})
            assert not safe.is_error and not sim.master
            check_stop(sim, safe, "bench_safe")
            [off] = [n for n in await supply_notices(client) if "CH1's setpoint" in n]
            assert "supply_configure" in off and "while it is on" not in off
            sim.panel_on("CH1")
            assert sim.live() == {"CH1"}
            off = await client.call_tool("supply_output_off", {"channels": ["CH2"]})
            assert not off.is_error
            check_off(sim, off.structured_content["outputs"], ["CH2"])
            channel = app.workers["supply"].state.snapshot["channels"]["CH1"]
            assert channel["live"] == "on" and channel[f"{quantity}_set"] is None
            [live] = [n for n in await supply_notices(client) if "CH1's setpoint" in n]
            assert "while it is on" in live and "supply_set_live" in live
            if start_live:
                assert live == initial
        change = {"channels": {"CH1": {"amps": 0.5}}}
        assert (await client.call_tool("supply_configure", change)).is_error
        sim.panel_set("CH1", **{quantity: 0.5})
        assert not (await client.call_tool("supply_status", {})).is_error
        assert not any("CH1's setpoint" in n for n in await supply_notices(client))


@pytest.mark.parametrize(
    "garble,value,active",
    [
        ("VOLTAGE:LIMIT:STATE?", 4, True),
        ("VOLTAGE:LIMIT?", 3, False),
    ],
)
async def test_partial_read_cannot_keep_a_contradicted_value(
    bench, garble, value, active
):
    async with bench(audit=True) as (_, sim, _, client):
        sim.panel_set_vlimit("CH1", 3, True)
        sim.gone = True
        sim.gone = False
        assert not (await client.call_tool("supply_status", {})).is_error
        assert any("CH1 cap 3.0 V on" in n for n in await supply_notices(client))
        sim.panel_set_vlimit("CH1", value, active)
        sim.garble_next(garble)
        assert not (await client.call_tool("supply_status", {})).is_error
        lines = await supply_notices(client)
        assert targets(lines) == ["5 V"]
        assert not any("CH1 cap" in n and "tighter" in n for n in lines)


async def test_dropping_management_leaves_only_the_history_of_the_kept_cap(bench):
    async with bench(audit=True) as (app, sim, _, client):
        sim.panel_set_vlimit("CH1", 3, True)
        result = await raise_to(app, client, {"CH1": {"supply_volts_cap": False}})
        assert not result.is_error and sim.channels["CH1"].vlimit == 3
        assert any(
            "no longer manages" in n for n in result.structured_content["notices"]
        )
        sim.panel_set_vlimit("CH1", 6, True)
        assert not (await client.call_tool("supply_status", {})).is_error
        lines = await supply_notices(client)
        assert not targets(lines)
        assert not any("CH1 cap" in n and "is tighter" in n for n in lines)


@pytest.mark.parametrize("warning", ["unchanged", "tighter"])
async def test_lower_includes_each_setup_warning_once(bench, warning):
    async with bench(audit=True) as (_, sim, _, client):
        if warning == "unchanged":
            sim.panel_set("CH1", amps=1.2)
            wanted = "CH1's setpoint, 1.2 A, is above its limit"
        else:
            sim.panel_set_vlimit("CH1", 2, True)
            sim.gone = True
            sim.gone = False
            wanted = "CH1 cap 3.0 V on"
        assert not (await client.call_tool("supply_status", {})).is_error
        if warning == "tighter":
            sim.panel_set_vlimit("CH1", 3, True)
        sim.gone = True
        sim.gone = False
        result = await lower(client, {"CH2": {"volts": 5}})
        assert not result.is_error, text(result)
        notes = result.structured_content["notes"]
        assert sum(wanted in line for line in notes) == 1, notes


async def test_late_live_refusal_updates_advice_without_a_new_snapshot(
    bench, monkeypatch
):
    async with bench(audit=True) as (app, sim, _, client):
        sim.panel_set("CH1", amps=1.2)
        sim.panel_enable("CH1", True)
        driver = app.drivers["supply"]
        check = driver.live_predicates
        hand_back = driver.hand_back
        before_release = []

        def observe(ctx):
            before_release.extend(ctx.unit.notices)
            hand_back(ctx)

        def before_check(ctx, parsed):
            sim.panel_on("CH1")
            return check(ctx, parsed)

        monkeypatch.setattr(driver, "live_predicates", before_check)
        monkeypatch.setattr(driver, "hand_back", observe)
        result = await client.call_tool(
            "command_set", {"instrument": "supply", "command": "APPLY CH1,2,0.4"}
        )
        assert result.is_error and sim.live() == {"CH1"}, text(result)
        assert sim.channels["CH1"].amps == 1.2
        # The refusal leaves no automatic lease. Check its fresh reading
        # on both sides of the worker's automatic return to local.
        await settle(app)
        [line] = [n for n in before_release if "CH1's setpoint" in n]
        excess = "CH1's setpoint, 1.2 A, is above its limit, 1 A"
        assert line == (
            excess + ", while it is on: lower it (supply_set_live) or turn it off"
            " (supply_output_off)"
        )
        assert [n for n in await supply_notices(client) if "CH1's setpoint" in n] == [
            line
        ]


async def test_latest_setup_verdict_also_selects_the_limit_advice(bench, monkeypatch):
    async with bench(audit=True) as (_, sim, _, client):
        sim.panel_set("CH1", amps=1.2)
        sim.panel_set_vlimit("CH1", 6, False)
        sim.gone = True
        sim.gone = False
        send = SequenceContext.send

        def after_value(ctx, entry, args=None):
            send(ctx, entry, args)
            if entry == "voltage.limit":
                sim.panel_enable("CH1", True)
                sim.panel_on("CH1")

        monkeypatch.setattr(SequenceContext, "send", after_value)
        # A passive direct query leaves setup's snapshot in place.
        result = await client.call_tool(
            "command_query", {"instrument": "supply", "command": "*IDN?"}
        )
        assert not result.is_error and sim.live() == {"CH1"}
        lines = await supply_notices(client)
        assert targets(lines) == ["5 V"] and not sim.channels["CH1"].vlimit_on
        assert any("channel reads on" in n for n in lines)
        [warning] = [n for n in lines if "CH1's setpoint" in n]
        assert "while it is on" in warning and "supply_set_live" in warning


@pytest.mark.parametrize("replug", [False, True])
@pytest.mark.parametrize("new", [2, 4])
async def test_step(bench, replug, new):
    async with bench(audit=True, volts=3.6) as (app, sim, _, client):
        sim.panel_set_vlimit("CH1", 3, True)
        raised = await raise_to(app, client, {"CH1": {"volts": 5.5}})
        assert not raised.is_error
        [original] = [n for n in await supply_notices(client) if "then raise" in n]
        assert original in raised.structured_content["notices"]
        if replug:
            sim.gone = True
            sim.gone = False
        for value in (new, 3.6):
            sim.panel_set_vlimit("CH1", value, True)
            status = await client.call_tool("supply_status", {})
            assert not status.is_error
            assert status.structured_content["channels"]["CH1"]["vlimit"] == value
            for lines in (
                status.structured_content["notices"],
                await supply_notices(client),
            ):
                [line] = [n for n in lines if "CH1 cap" in n and "tighter" in n]
                assert line.startswith(f"CH1 cap {float(value)} V on")
                assert f"lower its limit to {value:g} V, then raise it again" in line
                assert "supply_limits_lower and supply_limits_raise" in line
                assert not targets(lines)


@pytest.mark.parametrize("origin", ["connect", "raise"])
async def test_kept_instruction_origin(bench, origin):
    async with bench(audit=True, volts=3.6) as (app, sim, _, client):
        sim.panel_set_vlimit("CH1", 3, True)
        if origin == "raise":
            assert not (await raise_to(app, client, {"CH1": {"volts": 5.5}})).is_error
        else:
            sim.gone = True
            sim.gone = False
            assert not (await client.call_tool("supply_status", {})).is_error
            sim.panel_set_vlimit("CH1", 2, True)
        status = await client.call_tool("supply_status", {})
        assert not status.is_error
        [line] = [n for n in await supply_notices(client) if "tighter" in n]
        if origin == "raise":
            assert "lower its limit to 3 V, then raise it again" in line
        else:
            assert "then raise" not in line
        assert line in status.structured_content["notices"]


async def test_updated_kept_step_moves_the_cap_and_ends_with_it(bench):
    async with bench(audit=True, volts=3.6) as (app, sim, _, client):
        sim.panel_set_vlimit("CH1", 3, True)
        higher = {"CH1": {"volts": 5.5}}
        assert not (await raise_to(app, client, higher)).is_error
        sim.panel_set_vlimit("CH1", 4, True)
        assert not (await client.call_tool("supply_status", {})).is_error
        assert any(
            "lower its limit to 4 V, then raise" in n
            for n in await supply_notices(client)
        )
        assert not (await lower(client, {"CH1": {"volts": 4}})).is_error
        assert not (await raise_to(app, client, higher)).is_error
        ch = sim.channels["CH1"]
        assert (ch.vlimit, ch.vlimit_on) == (5.5, True)
        assert not any("tighter" in n for n in await supply_notices(client))
        sim.panel_set_vlimit("CH1", 2, True)
        sim.gone = True
        sim.gone = False
        assert not (await client.call_tool("supply_status", {})).is_error
        [line] = [n for n in await supply_notices(client) if "tighter" in n]
        assert "2.0 V" in line and "then raise" not in line
