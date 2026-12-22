"""Evidence behind a lower's notices, through the worker on both layouts."""

import asyncio

import pytest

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
OFF = "supply_output_off"


@pytest.fixture(params=["2230"])
def layout(request):
    return request.param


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


@pytest.mark.parametrize(
    "command, cap",
    [
        pytest.param("VOLTAGE:LIMIT?", (5, False), id="before-the-first-reading"),
        pytest.param("VOLTAGE:LIMIT:STATE?", (5, False), id="between-value-and-state"),
        pytest.param("VOLTAGE:LIMIT?", (3, False), id="value-written-but-not-read"),
        pytest.param("VOLTAGE:LIMIT?", (3, True), id="before-the-extra-reading"),
    ],
)
async def test_a_deadline_in_a_lowers_cap_work(bench, monkeypatch, command, cap):
    """Only a cap that was read back on needs no target, and the target is the
    new limit."""
    async with bench(audit=True) as (app, sim, _, client):
        sim.panel_set_vlimit("CH1", 5, False)
        original = SequenceContext._io_deadline
        expired = []

        def expire(ctx, text):
            written = app.limits_revision["supply"] == 1
            ch = sim.channels["CH1"]
            if written and text == command and (ch.vlimit, ch.vlimit_on) == cap:
                expired.append(text)
                ctx.deadline = ctx.clock()
            return original(ctx, text)

        monkeypatch.setattr(SequenceContext, "_io_deadline", expire)
        assert (await lower(client, VOLTS)).is_error and expired == [command]
        ch = sim.channels["CH1"]
        assert (ch.vlimit, ch.vlimit_on) == cap
        lines = await supply_notices(client)
        assert targets(lines) == ([] if cap == (3, True) else ["3 V"])
        [op] = app.journal.operations()
        assert op["status"] == "unknown"
        assert op["outcome_detail"]["caps"] == {"CH1": "unknown"}
        partial = command == "VOLTAGE:LIMIT:STATE?" or cap == (3, False)
        for said in (lines, op["outcome_detail"]["notices"]):
            failed = [n for n in said if "be confirmed" in n]
            assert failed == ["CH1's cap at 3 V could not be confirmed"] * partial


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
        raised = app.journal.operations()[-1]["outcome_detail"]
        assert raised["caps"]["CH1"]["vlimit"] == 3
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
