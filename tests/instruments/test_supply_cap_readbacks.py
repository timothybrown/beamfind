"""Evidence behind a lower's notices, through the worker on both layouts."""

import asyncio

import pytest

from beamfind.config import load_bench
from beamfind.workers import SequenceContext
from tests.instruments import test_supply_limits_lower as lowers
from tests.instruments.test_supply_cap_targets import targets
from tests.instruments.test_supply_limits_lower import lower, supply_notices
from tests.instruments.test_supply_limits_raise import (
    optional_before_off,
    raise_to,
    stop_after_command,
    with_a_turn_off_waiting,
)
from tests.test_server import text, wait_for

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("output_audit")]
bench = lowers.bench
session = lowers.session
VOLTS = {"CH1": {"volts": 3}}
AMPS = {"CH1": {"amps": 0.5}}
OFF = "supply_output_off"


@pytest.fixture(params=["2230"])
def layout(request):
    return request.param


@pytest.mark.parametrize("first", ["deferred", "status"])
async def test_twice(bench, session, first):
    async with bench(audit=True, volts=5 if first == "deferred" else 3) as (
        app,
        sim,
        path,
        client,
    ):
        sim.panel_set_vlimit("CH1", 5, False)
        if first == "deferred":
            result, off = await with_a_turn_off_waiting(
                app, session, OFF, lambda: lower(client, VOLTS)
            )
            assert not result.is_error and not off.is_error
            [line] = [
                n for n in result.structured_content["notices"] if "The target" in n
            ]
            assert "cap wasn't installed: a turn-off was waiting" in line
            assert line in await supply_notices(client)
        else:
            assert not (await client.call_tool("supply_status", {})).is_error
            [line] = [n for n in await supply_notices(client) if "The target" in n]
        second, off, mark = await stop_after_command(
            app, sim, session, OFF, "voltage.limit", 1, lambda: lower(client, AMPS)
        )
        assert not second.is_error and not off.is_error and not sim.master
        assert optional_before_off(sim, mark) == []
        stored = load_bench(path).units["supply"].limits["CH1"]
        assert stored["volts"] == 3 and stored["amps"] == 0.5
        ch = sim.channels["CH1"]
        assert (ch.vlimit, ch.vlimit_on) == (3, False)
        lines = await supply_notices(client)
        returned = second.structured_content["notices"]
        assert targets(returned) == ["3 V"]
        assert any("was sent but not read back" in n for n in returned)
        assert targets(lines) == ["3 V"] and line in lines


@pytest.mark.parametrize("cap", [5, 3.6])
async def test_already(bench, session, cap):
    async with bench(audit=True) as (app, sim, _, client):
        sim.panel_set_vlimit("CH1", cap, True)
        result, off = await with_a_turn_off_waiting(
            app, session, OFF, lambda: lower(client, AMPS)
        )
        assert not result.is_error and not off.is_error and not sim.master
        ch = sim.channels["CH1"]
        assert (ch.vlimit, ch.vlimit_on) == (cap, True)
        assert not targets(await supply_notices(client))
        lines = result.structured_content["notices"]
        [op] = app.journal.operations()
        assert op["outcome_detail"]["notices"] == lines
        assert op["outcome_detail"]["caps"] == {"CH1": "not read"}
        assert any("weren't read back" in n for n in lines)
        assert not targets(lines) and not any("wasn't installed" in n for n in lines)


@pytest.mark.parametrize("state", [False, True], ids=["value", "state"])
@pytest.mark.parametrize("fault", ["ignored", "garbled"])
async def test_bad_readback(bench, session, monkeypatch, state, fault):
    async with bench(audit=True) as (app, sim, _, client):
        sim.panel_set_vlimit("CH1", 5, False)
        command = "VOLTAGE:LIMIT:STATE ON" if state else "VOLTAGE:LIMIT 3"
        query = "voltage.limit.state?" if state else "voltage.limit?"
        if fault == "ignored":
            sim.ignore_next(command)
        else:
            send = SequenceContext.send

            def garble(ctx, entry, args=None):
                send(ctx, entry, args)
                if sim.received[-1] == command:
                    sim.garble_next(query.upper().replace(".", ":"))

            monkeypatch.setattr(SequenceContext, "send", garble)
        result, off, mark = await stop_after_command(
            app, sim, session, OFF, query, 2, lambda: lower(client, VOLTS)
        )
        assert not result.is_error and not off.is_error and not sim.master
        assert optional_before_off(sim, mark) == []
        ch = sim.channels["CH1"]
        assert ch.vlimit == (3 if state or fault == "garbled" else 5)
        assert ch.vlimit_on == (state and fault == "garbled")
        standing = await supply_notices(client)
        [op] = app.journal.operations()
        recorded = op["outcome_detail"]["notices"]
        assert recorded == result.structured_content["notices"]
        assert targets(standing) == ["3 V"] and targets(recorded) == ["3 V"]
        for lines in (standing, recorded):
            assert not any(
                "it is installed at 3 V" in n or "cap was installed" in n for n in lines
            )
            if not state:
                assert not any("its value reads back 3 V" in n for n in lines)
            detail = (
                "unreadable" if fault == "garbled" else ("(off)" if state else "5.0 V")
            )
            assert any(detail in n for n in lines)


async def test_redundant(bench, monkeypatch):
    async with bench(audit=True) as (app, sim, _, client):
        original = SequenceContext._io_deadline
        expired = []

        def expire(ctx, command):
            if command == "VOLTAGE:LIMIT?" and "VOLTAGE:LIMIT 3" in sim.received[:-1]:
                expired.append(command)
                ctx.deadline = ctx.clock()
            return original(ctx, command)

        monkeypatch.setattr(SequenceContext, "_io_deadline", expire)
        assert (await lower(client, VOLTS)).is_error
        assert expired == ["VOLTAGE:LIMIT?"]
        ch = sim.channels["CH1"]
        assert (ch.vlimit, ch.vlimit_on) == (3, True)
        lines = await supply_notices(client)
        assert not targets(lines)
        [op] = app.journal.operations()
        assert op["status"] == "unknown" and op["outcome_detail"]["caps"] == {
            "CH1": "unknown"
        }
        recorded = op["outcome_detail"]["notices"]
        assert not [n for n in lines + recorded if "could not be confirmed" in n]


@pytest.mark.parametrize("stop", [False, True])
async def test_final_pair_retires_a_skipped_targets_suffix(
    bench, session, monkeypatch, stop
):
    """A failed enable is real history, but a panel correction is read afterwards."""
    async with bench(audit=True) as (app, sim, _, client):
        sim.panel_set_vlimit("CH1", 5, False)
        sim.ignore_next("VOLTAGE:LIMIT:STATE ON")
        driver = app.drivers["supply"]
        read = driver._read_caps

        def corrected(ctx, channels):
            assert not sim.channels["CH1"].vlimit_on
            sim.panel_set_vlimit("CH1", 3, True)
            return read(ctx, channels)

        monkeypatch.setattr(driver, "_read_caps", corrected)
        if stop:
            result, off, mark = await stop_after_command(
                app,
                sim,
                session,
                OFF,
                "voltage.limit.state?",
                3,
                lambda: lower(client, VOLTS),
            )
            assert not off.is_error and optional_before_off(sim, mark) == []
        else:
            result = await lower(client, VOLTS)
        assert not result.is_error and not sim.master
        assert not targets(await supply_notices(client))
        lines = result.structured_content["notices"]
        assert any("3.0 V (off)" in n for n in lines)
        assert app.journal.operations()[0]["outcome_detail"]["notices"] == lines
        assert not targets(lines)
        assert not any("wasn't confirmed: a turn-off" in n for n in lines)


async def test_two_channels_need_independent_confirmation(bench, session):
    async with bench(audit=True) as (app, sim, _, client):
        sim.panel_set_vlimit("CH1", 3.6, True)
        changes = AMPS | {"CH2": {"volts": 5.5}}
        result, off = await with_a_turn_off_waiting(
            app, session, OFF, lambda: lower(client, changes)
        )
        assert not result.is_error and not off.is_error and not sim.master
        assert sim.channels["CH1"].vlimit == 3.6 and sim.channels["CH2"].vlimit == 30
        lines = result.structured_content["notices"]
        assert app.journal.operations()[0]["outcome_detail"]["notices"] == lines
        for surface in (lines, await supply_notices(client)):
            assert not targets(surface)
            assert targets(surface, "CH2") == ["5.5 V"]


async def test_sent_enable_without_readback_stays_unconfirmed(bench, session):
    async with bench(audit=True) as (app, sim, _, client):
        sim.panel_set_vlimit("CH1", 5, False)
        sim.ignore_next("VOLTAGE:LIMIT:STATE ON")
        result, off, mark = await stop_after_command(
            app,
            sim,
            session,
            OFF,
            "voltage.limit.state",
            1,
            lambda: lower(client, VOLTS),
        )
        assert not result.is_error and not off.is_error and not sim.master
        assert optional_before_off(sim, mark) == []
        assert not sim.channels["CH1"].vlimit_on
        lines = result.structured_content["notices"]
        assert app.journal.operations()[0]["outcome_detail"]["notices"] == lines
        for surface in (lines, await supply_notices(client)):
            assert targets(surface) == ["3 V"]
            assert not any("it was switched on" in n for n in surface)
            assert any(
                "its value reads back 3 V" in n and "state wasn't read back" in n
                for n in surface
            )


async def stopped_install(app, sim, session, client, op):
    limit = 3 if op == "lower" else 5.5
    change = {"CH1": {"volts": limit}}
    result, off, mark = await stop_after_command(
        app,
        sim,
        session,
        OFF,
        "voltage.limit.state?",
        2,
        lambda: (
            lower(client, change) if op == "lower" else raise_to(app, client, change)
        ),
    )
    assert not result.is_error and not off.is_error and not sim.master
    assert optional_before_off(sim, mark) == []
    lines = await supply_notices(client)
    [line] = [n for n in lines if f"it is installed at {limit:g} V (read back)" in n]
    assert not targets(lines) and line in result.structured_content["notices"]
    return limit, line


@pytest.mark.parametrize("op", ["lower", "raise"])
@pytest.mark.parametrize(
    "reading", ["both", "off", "above", "tighter", "value", "state"]
)
async def test_stale_install(bench, session, op, reading):
    async with bench(audit=True) as (app, sim, _, client):
        limit, line = await stopped_install(app, sim, session, client, op)
        value, active = {
            "both": (6, False),
            "off": (limit, False),
            "above": (limit + 0.001, True),
            "tighter": (1, True),
            "value": (None, False),
            "state": (6, None),
        }[reading]
        sim.panel_set_vlimit("CH1", value or limit, bool(active))
        if value is None:
            sim.garble_next("VOLTAGE:LIMIT?")
        if active is None:
            sim.garble_next("VOLTAGE:LIMIT:STATE?")
        assert line in await supply_notices(client)
        result = await client.call_tool("supply_status", {})
        assert not result.is_error
        status = result.structured_content
        ch = status["channels"]["CH1"]
        assert (ch["vlimit"], ch["vlimit_on"]) == (value, active)
        for lines in (status["notices"], await supply_notices(client)):
            assert targets(lines) == ([] if reading == "tighter" else [f"{limit:g} V"])
            assert line not in lines
            assert not any("CH1" in n and "it is installed at" in n for n in lines)
        [record] = app.journal.operations()
        assert line in record["outcome_detail"]["notices"]


@pytest.mark.parametrize("op", ["lower", "raise"])
async def test_unchanged_install_keeps_its_line(bench, session, op):
    async with bench(audit=True) as (app, sim, _, client):
        limit, line = await stopped_install(app, sim, session, client, op)
        sim.panel_set_vlimit("CH2", 6, False)
        assert not (await lower(client, {"CH2": {"volts": 5}})).is_error
        assert line in await supply_notices(client)
        for replug in (False, True):
            if replug:
                sim.gone = True
                sim.gone = False
            status = await client.call_tool("supply_status", {})
            assert not status.is_error
            ch = status.structured_content["channels"]["CH1"]
            assert (ch["vlimit"], ch["vlimit_on"]) == (limit, True)
            for lines in (
                status.structured_content["notices"],
                await supply_notices(client),
            ):
                assert lines.count(line) == 1 and not targets(lines)


@pytest.mark.parametrize("value", [3, 6])
async def test_install_while_state_reply_is_pending(bench, session, value):
    async with bench(audit=True) as (app, sim, _, client):
        _, line = await stopped_install(app, sim, session, client, "lower")
        sim.panel_set_vlimit("CH1", value, True)
        start = len(sim.received)
        release = sim.hold_next("VOLTAGE:LIMIT:STATE?")
        task = asyncio.create_task(client.call_tool("supply_status", {}))
        try:
            await wait_for(lambda: "VOLTAGE:LIMIT:STATE?" in sim.received[start:])
            lines = await supply_notices(client)
        finally:
            release.set()
            result = await task
        assert not result.is_error
        assert (line in lines) == (value == 3)


@pytest.mark.parametrize("change", ["lower", "move", "disable", "leave"])
async def test_stopped_install_after_another_change(bench, session, change):
    async with bench(audit=True) as (app, sim, _, client):
        _, line = await stopped_install(app, sim, session, client, "lower")

        async def edit():
            if change == "lower":
                return await lower(client, {"CH1": {"volts": 2}})
            fields = {"volts": 5.5} if change == "move" else {"supply_volts_cap": False}
            return await raise_to(app, client, {"CH1": fields})

        if change in ("leave", "lower"):
            result, off = await with_a_turn_off_waiting(app, session, OFF, edit)
            assert not off.is_error
        else:
            result = await edit()
        assert not result.is_error
        ch = sim.channels["CH1"]
        assert ch.vlimit == (5.5 if change == "move" else 3)
        assert ch.vlimit_on == (change != "disable")
        lines = await supply_notices(client)
        assert targets(lines) == (["2 V"] if change == "lower" else [])
        assert (line in lines) == (change == "leave")


@pytest.mark.parametrize("command", ["VOLTAGE:LIMIT 5.5", "VOLTAGE:LIMIT:STATE OFF"])
async def test_ignored_raise_still_reads_the_original_install(bench, session, command):
    async with bench(audit=True) as (app, sim, _, client):
        _, line = await stopped_install(app, sim, session, client, "lower")
        sim.ignore_next(command)
        fields = {"supply_volts_cap": False} if "OFF" in command else {"volts": 5.5}
        result = await raise_to(app, client, {"CH1": fields})
        assert result.is_error and not sim.master
        assert (sim.channels["CH1"].vlimit, sim.channels["CH1"].vlimit_on) == (3, True)
        status = await client.call_tool("supply_status", {})
        assert not status.is_error
        ch = status.structured_content["channels"]["CH1"]
        assert (ch["vlimit"], ch["vlimit_on"]) == (3, True)
        assert line in status.structured_content["notices"]
        assert line in await supply_notices(client)


@pytest.mark.parametrize("reading", ["different", "off", "unknown", "disable-sent"])
async def test_only_uncertainty_can_recover_the_same_install(bench, session, reading):
    async with bench(audit=True) as (app, sim, _, client):
        _, line = await stopped_install(app, sim, session, client, "lower")
        if reading == "disable-sent":
            result, off, mark = await stop_after_command(
                app,
                sim,
                session,
                OFF,
                "voltage.limit.state",
                1,
                lambda: raise_to(app, client, {"CH1": {"supply_volts_cap": False}}),
            )
            assert not result.is_error and not off.is_error
            assert optional_before_off(sim, mark) == []
            assert not sim.channels["CH1"].vlimit_on
        else:
            sim.panel_set_vlimit(
                "CH1", 6 if reading == "different" else 3, reading != "off"
            )
            if reading == "unknown":
                sim.garble_next("VOLTAGE:LIMIT:STATE?")
            assert not (await client.call_tool("supply_status", {})).is_error
        assert line not in await supply_notices(client)
        sim.panel_set_vlimit("CH1", 3, True)
        assert line not in await supply_notices(client)
        status = await client.call_tool("supply_status", {})
        assert not status.is_error
        ch = status.structured_content["channels"]["CH1"]
        assert (ch["vlimit"], ch["vlimit_on"]) == (3, True)
        for lines in (
            status.structured_content["notices"],
            await supply_notices(client),
        ):
            assert (line in lines) == (reading in ("unknown", "disable-sent"))


@pytest.mark.parametrize(
    "layout,stopped,fault,command",
    [
        # Unplug after the value reply of 6 V.
        ("2230", True, "gone", "VOLTAGE:LIMIT?"),
        # Exceed the reply cap while reading the disabled state.
        ("2230", False, "overlong", "VOLTAGE:LIMIT:STATE?"),
        # Return a malformed value after a stopped install.
        ("2230", True, "malformed", "VOLTAGE:LIMIT?"),
        # An unsent state query leaves the ordinary confirmation intact.
        ("2230", False, "unsent", "VOLTAGE:LIMIT:STATE?"),
        # An unsent value query also preserves the stopped install's notice.
        ("2230", True, "unsent", "VOLTAGE:LIMIT?"),
        # A missing state reply in SERIES requires bench_safe.
        ("2230", False, "lost", "VOLTAGE:LIMIT:STATE?"),
        # The same SERIES recovery with only two channels.
        ("2220", False, "lost", "VOLTAGE:LIMIT:STATE?"),
    ],
)
async def test_failed_direct_cap_read(
    bench, session, monkeypatch, command, fault, stopped
):
    async with bench(audit=True) as (app, sim, _, client):
        line = None
        if stopped:
            _, line = await stopped_install(app, sim, session, client, "lower")
        else:
            assert not (await lower(client, VOLTS)).is_error
        assert not targets(await supply_notices(client))
        sim.panel_select("CH1")
        sim.panel_set_vlimit("CH1", 6, False)
        transfer = sim.next_transfer
        lost = []

        def interrupt(size):
            reply = transfer(size)
            if sim.received[-1] == command:
                lost.append(float(reply[0]))
                if fault == "gone":
                    sim.gone = True
                else:
                    return b"x" * size, True
            return reply

        if fault in ("gone", "overlong"):
            monkeypatch.setattr(sim, "next_transfer", interrupt)
        elif fault == "malformed":
            sim.garble_next(command)
        elif fault == "lost":
            sim.panel_combine("SERIES")
            sim.ignore_next(command)
        else:
            deadline = SequenceContext._io_deadline

            def expire(ctx, message):
                if message == command:
                    ctx.deadline = ctx.clock()
                return deadline(ctx, message)

            monkeypatch.setattr(SequenceContext, "_io_deadline", expire)
        mark = len(sim.received)
        result = await client.call_tool(
            "command_query", {"instrument": "supply", "command": command}
        )
        sim.gone = False
        lines = await supply_notices(client)
        if fault == "malformed":
            assert (
                not result.is_error
                and result.structured_content["reply"].strip() == "?#!"
            )
        else:
            assert result.is_error
        if fault == "unsent":
            assert command not in sim.received[mark:]
            assert (line in lines, targets(lines)) == (stopped, [])
            return
        if fault in ("gone", "overlong"):
            assert lost == ([6] if command == "VOLTAGE:LIMIT?" else [0])
            why = "unplugged" if fault == "gone" else "over its 256-byte cap"
            assert why in text(result)
        if fault == "lost":
            assert not (await client.call_tool("bench_safe", {})).is_error
        assert (line in lines, targets(lines)) == (False, ["3 V"])
        assert (
            "CH1's cap isn't confirmed. Beamfind can retry at the next connection"
            " or output_on. The target for CH1 is 3 V"
        ) in lines
        assert not any("it is installed at" in n for n in lines)


@pytest.mark.parametrize("selection_known", [True, False])
@pytest.mark.parametrize("command", ["VOLTAGE:LIMIT?", "VOLTAGE:LIMIT:STATE?"])
@pytest.mark.parametrize("fault", ["malformed", "overlong"])
async def test_failed_cap_read_with_uncertain_selection(
    bench, session, monkeypatch, selection_known, command, fault
):
    async with bench(audit=True) as (app, sim, _, client):
        _, line = await stopped_install(app, sim, session, client, "lower")
        sim.panel_select("CH1")
        sim.panel_set_vlimit("CH1", 6, False)
        if not selection_known:
            sim.garble_next("INSTRUMENT:SELECT?")
        if fault == "malformed":
            sim.garble_next(command)
        else:
            transfer = sim.next_transfer

            def overlong(size):
                reply = transfer(size)
                return (b"x" * size, True) if sim.received[-1] == command else reply

            monkeypatch.setattr(sim, "next_transfer", overlong)
        result = await client.call_tool(
            "command_query", {"instrument": "supply", "command": command}
        )
        if fault == "overlong":
            assert result.is_error and "over its 256-byte cap" in text(result)
        else:
            assert result.structured_content["reply"].strip() == "?#!"
        lines = await supply_notices(client)
        assert (line in lines, targets(lines)) == (False, ["3 V"])
        assert targets(lines, "CH2") == ([] if selection_known else ["30 V"])
