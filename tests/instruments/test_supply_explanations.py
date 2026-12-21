"""Standing explanations from selected readings, on both supply layouts."""

import asyncio

import pytest

from beamfind.config import load_bench
from beamfind.workers import SequenceContext
from tests.instruments import test_supply_limits_lower as lowers
from tests.instruments.test_supply_cap_readbacks import stopped_install
from tests.instruments.test_supply_cap_targets import pending, target_text, targets
from tests.instruments.test_supply_limits_lower import ON, lower, supply_notices
from tests.instruments.test_supply_limits_raise import (
    garble_caps_after_the_rename,
    raise_to,
    stop_after_command,
    with_a_turn_off_waiting,
)
from tests.test_server import text, wait_for

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("output_audit")]
bench, session = lowers.bench, lowers.session
CH, STATUS, OFF = "CH1", "supply_status", "supply_output_off"
VALUE, STATE = "VOLTAGE:LIMIT?", "VOLTAGE:LIMIT:STATE?"
LIVE = "CH1 is on: its cap isn't installed until it's off"
EXCESS = "CH1's setpoint, 1.2 A, is above its limit, 1 A"
OFF_ADVICE = (
    EXCESS + ": supply_output_on refuses CH1 until it is lowered (supply_configure)"
)
NEUTRAL = EXCESS + ": its output state is unknown; check supply_status"


@pytest.fixture(params=["2230"])
def layout(request):
    return request.param


async def query(client, command):
    result = await client.call_tool(
        "command_query", {"instrument": "supply", "command": command}
    )
    assert not result.is_error, text(result)
    return float(result.structured_content["reply"])


async def status(client):
    result = await client.call_tool(STATUS, {})
    assert not result.is_error, text(result)
    data = result.structured_content
    assert data["notices"] == await supply_notices(client)
    return data["notices"]


@pytest.mark.parametrize("command,reply", [(VALUE, 6), (STATE, 0)])
@pytest.mark.parametrize("op", [None, "lower", "raise"])
async def test_direct(bench, session, command, reply, op):
    async with bench(audit=True, volts=5 if op else 3) as (app, sim, _, client):
        limit, line = 3, None
        if op:
            limit, line = await stopped_install(app, sim, session, client, op)
        assert not targets(await supply_notices(client))
        sim.panel_select(CH)
        sim.panel_set_vlimit(CH, 6 if reply else limit, bool(reply))
        start = len(sim.sent)
        assert await query(client, command) == reply
        wire = [(m.text, m.channel) for m in sim.sent[start:]]
        assert wire.index(("INSTRUMENT:SELECT?", CH)) < wire.index((command, CH))
        assert [m for m in wire if m[0].startswith("VOLTAGE:LIMIT")] == [(command, CH)]
        cached = await supply_notices(client)
        expected = [f"{limit:g} V"]
        assert (line in cached, targets(cached)) == (False, expected)
        assert targets(await status(client)) == expected
        sim.panel_set_vlimit(CH, limit, True)
        confirmed = await status(client)
        assert not targets(confirmed) and line not in confirmed


@pytest.mark.parametrize("source", ["connect", "status", "lower", "raise", "on"])
@pytest.mark.parametrize("order", [(3, 5, 4), (5, 4, 5)])
async def test_kept_at_each_snapshot(bench, source, order):
    """Same physical readings and final policy, different origins and returns."""
    async with bench(audit=True, volts=3.6 if source == "raise" else 5) as (
        app,
        sim,
        _,
        client,
    ):
        for index, cap in enumerate(order):
            sim.panel_set_vlimit(CH, cap, True)
            if index or source == "status":
                lines = await status(client)
            else:
                if source == "connect":
                    sim.gone = True
                    sim.gone = False
                    result = await client.call_tool(
                        "command_query", {"instrument": "supply", "command": "*IDN?"}
                    )
                elif source == "lower":
                    result = await lower(client, {CH: {"amps": 0.5}})
                elif source == "raise":
                    result = await raise_to(app, client, {CH: {"volts": 5}})
                else:
                    result = await sim.approved_on(client, ON)
                assert not result.is_error, text(result)
                lines = await supply_notices(client)
                if source == "on":
                    assert not (await client.call_tool(OFF, {})).is_error
                    assert lines == await supply_notices(client)
            kept = [n for n in lines if n.startswith("CH1 cap ") and "is tighter" in n]
            assert not targets(lines) and len(kept) == int(cap < 5)
            if kept:
                assert (
                    f"CH1 cap {cap}.0 V" in kept[0] and "bench file's 5.0 V" in kept[0]
                )
                assert "" not in lines


async def test_kept_bound(bench):
    async with bench(audit=True, volts=3.6) as (app, sim, path, client):
        sim.panel_set_vlimit(CH, 3, True)
        result = await raise_to(app, client, {CH: {"volts": 5.5}})
        assert not result.is_error
        assert load_bench(path).units["supply"].limits[CH]["volts"] == 5.5
        for lines in (result.structured_content["notices"], await status(client)):
            [line] = [n for n in lines if "is tighter" in n]
            assert "bench file's 5.5 V" in line and "lower its limit to 3 V" in line


@pytest.mark.parametrize("reconnect", [False, True])
async def test_repeated_live(bench, reconnect):
    async with bench(audit=True) as (_, sim, _, client):
        sim.panel_enable(CH, True)
        sim.panel_on(CH)
        assert not (await lower(client, {CH: {"volts": 3}})).is_error
        assert LIVE in await supply_notices(client)
        if reconnect:
            sim.gone = True
            sim.gone = False
            sim.garble_next("CHANNEL:OUTPUT?")
        else:
            assert not (await client.call_tool(OFF, {})).is_error
            assert LIVE not in await supply_notices(client)
            sim.panel_on(CH)
        lines = await status(client)
        assert sim.live() == {CH} and sim.channels[CH].vlimit == 5
        assert targets(lines) == ["3 V"] and LIVE in lines


async def test_direct_advice(bench):
    async with bench(audit=True) as (_, sim, _, client):
        sim.panel_select(CH)
        sim.panel_set(CH, amps=1.2)
        assert await query(client, "CURRENT?") == 1.2
        # The output was read before the panel was the user's: unknown since.
        lines = [n for n in await supply_notices(client) if EXCESS in n]
        assert lines == [NEUTRAL]
        sim.panel_enable(CH, True)
        sim.panel_on(CH)
        assert await query(client, "CHANNEL:OUTPUT?") == 1
        assert any(
            "1.2 A" in n and "supply_set_live" in n
            for n in await supply_notices(client)
        )
        sim.panel_set(CH, amps=1)
        assert await query(client, "CURRENT?") == 1
        assert not any("1.2 A" in n for n in await supply_notices(client))


async def test_unknown_advice(bench):
    async with bench(audit=True) as (_, sim, _, client):
        sim.panel_set(CH, amps=1.2)
        sim.panel_enable(CH, True)
        sim.panel_on(CH)
        assert any("while it is on" in n for n in await status(client))
        sim.garble_next("CHANNEL:OUTPUT?")
        lines = await status(client)
        assert CH in sim.live()
        [line] = [n for n in lines if "1.2 A" in n]
        assert "unknown" in line and "supply_configure" not in line


async def test_advice_bound(bench, session):
    async with bench(audit=True) as (app, sim, path, client):
        sim.panel_set(CH, amps=1.2)
        assert any("1.2 A" in n for n in await status(client))
        result, off = await with_a_turn_off_waiting(
            app, session, OFF, lambda: raise_to(app, client, {CH: {"amps": 1.4}})
        )
        assert not result.is_error and not off.is_error
        assert load_bench(path).units["supply"].limits[CH]["amps"] == 1.4
        lines = await supply_notices(client)
        args = ON | {"expect": {CH: {"volts": 1, "amps": 1.2}}}
        assert not (await sim.approved_on(client, args)).is_error
        assert not (await client.call_tool(OFF, {})).is_error
        assert not any("1.2 A" in n for n in lines)


@pytest.mark.parametrize("op", ["raise", "lower"])
async def test_known_after_stop(bench, session, op):
    raising = op == "raise"
    async with bench(audit=True, volts=3 if raising else 5) as (app, sim, _, client):
        if raising:
            command, count, detail = "voltage.limit", 1, "cap reading isn't known"
        else:
            sim.panel_set_vlimit(CH, 5, False)
            sim.ignore_next("VOLTAGE:LIMIT:STATE ON")
            command, count, detail = "voltage.limit.state?", 2, "read back 3.0 V (off)"
        result, off, _ = await stop_after_command(
            app,
            sim,
            session,
            OFF,
            command,
            count,
            lambda: (
                raise_to(app, client, {CH: {"volts": 4}})
                if raising
                else lower(client, {CH: {"volts": 3}})
            ),
        )
        assert not result.is_error and not off.is_error
        before = await supply_notices(client)
        [line] = [n for n in before if detail in n]
        sim.panel_set_vlimit(CH, 5 if raising else 4, True)
        lines = await status(client)
        assert targets(lines) == (["4 V"] if raising else ["3 V"])
        assert line not in lines
        assert [n for n in before if "The target" in n] == [
            n for n in lines if "The target" in n
        ]


async def test_stopped_install_needs_a_readable_setpoint(bench, session, monkeypatch):
    async with bench(audit=True) as (app, sim, _, client):
        send = SequenceContext.send
        replies = []
        query = SequenceContext.query

        def garble(ctx, entry, args=None):
            send(ctx, entry, args)
            if entry == "voltage.limit.state":
                sim.garble_next("VOLTAGE?")

        def read(ctx, entry, *a, **k):
            value = query(ctx, entry, *a, **k)
            if entry == "source.voltage":
                replies.append(value.strip())
            return value

        monkeypatch.setattr(SequenceContext, "send", garble)
        monkeypatch.setattr(SequenceContext, "query", read)
        result, off, _ = await stop_after_command(
            app,
            sim,
            session,
            OFF,
            "source.voltage?",
            2,
            lambda: lower(client, {CH: {"volts": 3}}),
        )
        assert not result.is_error and not off.is_error
        assert replies[-1] == "?#!"
        assert not targets(await supply_notices(client))
        lines = result.structured_content["notices"]
        assert any("setpoint" in n for n in lines), (replies, lines)


async def test_refusal_does_not_claim_a_write_to_a_kept_cap(bench, monkeypatch):
    async with bench(audit=True) as (app, sim, _, client):
        sim.panel_set_vlimit(CH, 3, True)
        driver = app.drivers["supply"]
        prepare = driver._prepare_channel

        def after(*args):
            prepare(*args)
            sim.panel_set_vlimit(CH, 6, True)

        monkeypatch.setattr(driver, "_prepare_channel", after)
        mark = len(sim.sent)
        result = await client.call_tool("supply_output_on", ON)
        assert result.is_error and not sim.master
        assert not any(m.text.startswith("VOLTAGE:LIMIT ") for m in sim.sent[mark:])
        assert "preparation installed it at 5.0 V" not in text(result), text(result)


async def test_deadline_before_first_cap_query(bench, monkeypatch):
    async with bench(audit=True) as (app, sim, _, client):
        deadline = SequenceContext._io_deadline
        stops = []

        def expire(ctx, command):
            if command == "VOLTAGE:LIMIT?" and app.limits_revision["supply"] == 1:
                stops.append(len(sim.sent))
                ctx.deadline = ctx.clock()
            return deadline(ctx, command)

        monkeypatch.setattr(SequenceContext, "_io_deadline", expire)
        assert (await lower(client, {CH: {"volts": 3}})).is_error
        assert stops and not any(
            m.text.startswith("VOLTAGE:LIMIT") for m in sim.sent[stops[0] :]
        )
        lines = await supply_notices(client)
        assert targets(lines) == ["3 V"]
        recorded = app.journal.operations()[0]["outcome_detail"]["notices"]
        assert not [n for n in lines + recorded if "could not be confirmed" in n]


async def test_same_install(bench, session):
    async with bench(audit=True) as (app, sim, path, client):
        _, original = await stopped_install(app, sim, session, client, "lower")
        result, off, _ = await stop_after_command(
            app,
            sim,
            session,
            OFF,
            "voltage.limit.state?",
            2,
            lambda: raise_to(app, client, {CH: {"volts": 3.0006}}),
        )
        assert not result.is_error and not off.is_error
        assert load_bench(path).units["supply"].limits[CH]["volts"] == 3.0006
        [new] = [
            n for n in result.structured_content["notices"] if "it is installed" in n
        ]
        assert new != original
        status = (await client.call_tool(STATUS, {})).structured_content
        ch = status["channels"][CH]
        assert (ch["vlimit"], ch["vlimit_on"]) == (3, True)
        for lines in (status["notices"], await supply_notices(client)):
            assert new in lines and not targets(lines)
            assert original in lines, lines


@pytest.mark.parametrize("value", [3, 2])
async def test_direct_control(bench, value):
    """A single benign reply neither opens nor pays off a target."""
    async with bench(audit=True, volts=3) as (_, sim, _, client):
        sim.panel_select(CH)
        sim.panel_set_vlimit(CH, value, True)
        assert await query(client, VALUE) == value
        assert not targets(await supply_notices(client))
        sim.panel_set_vlimit(CH, 4, True)
        assert targets(await status(client)) == ["3 V"]
        sim.panel_set_vlimit(CH, value, True)
        for command in (STATE, VALUE):
            assert await query(client, command) == (1 if command == STATE else value)
            assert targets(await supply_notices(client)) == ["3 V"]
        assert not targets(await status(client))


@pytest.mark.parametrize("ignore", [True, False])
async def test_release_control(bench, ignore):
    async with bench(audit=True, volts=3) as (app, sim, _, client):
        sim.panel_set_vlimit(CH, 6, True)
        if ignore:
            sim.ignore_next("VOLTAGE:LIMIT 3")
        start = len(sim.sent)
        result = (
            await client.call_tool("supply_output_on", ON)
            if ignore
            else await sim.approved_on(client, ON)
        )
        wire = [
            m.text
            for m in sim.sent[start:]
            if m.channel == CH and m.text.startswith("VOLTAGE:LIMIT")
        ]
        pair = [VALUE, STATE]
        assert wire[:4] == [*pair, "VOLTAGE:LIMIT 3", VALUE]
        if ignore:
            assert (
                result.is_error and not sim.master and "OUTPUT ON" not in sim.received
            )
            assert wire == [*pair, "VOLTAGE:LIMIT 3", VALUE]
            assert not app.journal.operations()
            assert targets(await supply_notices(client)) == ["3 V"]
        else:
            assert not result.is_error and sim.live() == {CH}
            assert wire[4:10] == ["VOLTAGE:LIMIT:STATE ON", STATE, *pair, *pair]
            assert not targets(await supply_notices(client))
            assert app.journal.operations()[0]["route"] == "prompt"
        stop = len(sim.sent)
        assert not (await client.call_tool("bench_safe", {})).is_error
        assert not sim.master and not sim.live()
        assert not any(m.text.startswith("VOLTAGE:LIMIT") for m in sim.sent[stop:])


@pytest.mark.parametrize("command", [VALUE, STATE])
async def test_direct_change_ends_raise_instructions(bench, command):
    async with bench(audit=True, volts=3.6) as (app, sim, _, client):
        sim.panel_set_vlimit(CH, 3, True)
        assert not (await raise_to(app, client, {CH: {"volts": 5}})).is_error
        assert any("then raise" in n for n in await supply_notices(client))
        sim.panel_select(CH)
        sim.panel_set_vlimit(CH, 5, command == VALUE)
        assert await query(client, command) == (5 if command == VALUE else 0)
        lines = await supply_notices(client)
        assert not any("then raise" in n for n in lines)
        assert targets(lines) == ([] if command == VALUE else ["5 V"])
        sim.panel_set_vlimit(CH, 2, True)
        [kept] = [n for n in await status(client) if "is tighter" in n]
        assert "2.0 V" in kept and "then raise" not in kept


async def test_a_garbled_read_cannot_bridge_contradictory_failures(bench):
    async with bench(audit=True) as (_, sim, _, client):
        sim.panel_set_vlimit(CH, 5, False)
        sim.ignore_next("VOLTAGE:LIMIT:STATE ON")
        assert not (await lower(client, {CH: {"volts": 3}})).is_error
        [failure] = [
            n for n in await supply_notices(client) if "read back 3.0 V (off)" in n
        ]
        sim.garble_next(STATE)
        await status(client)
        sim.panel_set_vlimit(CH, 3, True)
        lines = await status(client)
        assert not targets(lines) and failure not in lines
        sim.panel_set_vlimit(CH, 3, False)
        lines = await status(client)
        assert targets(lines) == ["3 V"] and failure not in lines


async def test_direct_enable_retires_a_failed_enable_reading(bench):
    async with bench(audit=True) as (_, sim, _, client):
        sim.panel_set_vlimit(CH, 5, False)
        sim.ignore_next("VOLTAGE:LIMIT:STATE ON")
        assert not (await lower(client, {CH: {"volts": 3}})).is_error
        [failure] = [
            n for n in await supply_notices(client) if "read back 3.0 V (off)" in n
        ]
        sim.panel_select(CH)
        sim.panel_set_vlimit(CH, 3, True)
        assert await query(client, STATE) == 1
        lines = await supply_notices(client)
        assert failure not in lines and targets(lines) == ["3 V"]
        assert not targets(await status(client))


async def test_direct_selection_isolates_channels(bench):
    async with bench(audit=True) as (_, sim, _, client):
        sim.panel_select("CH2")
        assert not (await lower(client, {"CH2": {"volts": 3}})).is_error
        sim.panel_select("CH2")
        sim.panel_set_vlimit("CH2", 6, True)
        assert await query(client, VALUE) == 6
        lines = await supply_notices(client)
        assert targets(lines, "CH2") == ["3 V"] and not targets(lines)
        # Menu releases the held selection, so the second call actually reads CH1.
        sim.press_menu()
        sim.panel_select(CH)
        assert await query(client, VALUE) == 5
        after = await supply_notices(client)
        assert targets(after, "CH2") == ["3 V"] and not targets(after)


@pytest.mark.parametrize("command", ["OUTPUT?", "OUTPUT:ENABLE?"])
async def test_direct_bit_can_disprove_live_without_confirming_off(bench, command):
    async with bench(audit=True) as (_, sim, _, client):
        sim.panel_enable(CH, True)
        sim.panel_on(CH)
        assert not (await lower(client, {CH: {"volts": 3}})).is_error
        sim.panel_set(CH, amps=1.2)
        assert LIVE in await status(client)
        if command == "OUTPUT?":
            sim.panel_press_output()
        else:
            sim.panel_enable(CH, False)
        assert await query(client, command) == 0
        lines = await supply_notices(client)
        assert targets(lines) == ["3 V"] and LIVE not in lines
        [line] = [n for n in lines if "1.2 A" in n]
        assert "unknown" in line and "supply_configure" not in line
        assert any("supply_configure" in n for n in await status(client))


async def test_new_write_hides_old_install_before_its_reply(
    bench, session, monkeypatch
):
    async with bench(audit=True) as (app, sim, _, client):
        _, line = await stopped_install(app, sim, session, client, "lower")
        send = SequenceContext.send
        held = []

        def after_value(ctx, entry, args=None):
            send(ctx, entry, args)
            if entry == "voltage.limit":
                held.append(sim.hold_next(VALUE))

        monkeypatch.setattr(SequenceContext, "send", after_value)
        task = asyncio.create_task(raise_to(app, client, {CH: {"volts": 4}}))
        try:
            await wait_for(lambda: held and sim.received[-1] == VALUE)
            assert sim.channels[CH].vlimit == 4
            during = await supply_notices(client)
        finally:
            for release in held:
                release.set()
            result = await task
        assert not result.is_error
        assert line not in during and targets(during) == ["4 V"]


@pytest.mark.parametrize("layout", ["2230", "2220"])
async def test_paired_channel_has_no_fresh_off_verdict(bench):
    async with bench(audit=True) as (_, sim, _, client):
        sim.panel_set("CH2", amps=0.3)
        assert any(
            "0.3 A" in n and "supply_configure" in n for n in await status(client)
        )
        sim.panel_combine("SERIES")
        result = await client.call_tool(STATUS, {})
        assert not result.is_error
        # Off by the master and ALL (design §8), but its setpoint isn't fresh.
        assert result.structured_content["channels"]["CH2"]["live"] == "off"
        for lines in (
            result.structured_content["notices"],
            await supply_notices(client),
        ):
            [line] = [n for n in lines if "CH2's setpoint, 0.3 A" in n]
            assert "unknown" in line and "supply_configure" not in line


@pytest.mark.parametrize(
    "commands", [("OUTPUT?",), ("OUTPUT:ENABLE?",), ("OUTPUT?", "OUTPUT:ENABLE?")]
)
async def test_direct_master(bench, commands):
    async with bench(audit=True) as (_, sim, _, client):
        sim.panel_select(CH)
        sim.panel_enable(CH, True)
        if len(commands) == 1:
            sim.panel_set(CH, amps=1.2)
            assert OFF_ADVICE in await status(client)
        else:
            await status(client)
            sim.panel_set(CH, amps=1.2)
        sim.panel_on(CH)
        for command in commands:
            assert await query(client, command) == 1
        if len(commands) == 1:
            assert NEUTRAL in await supply_notices(client)
        assert await query(client, "CURRENT?") == 1.2
        lines = await supply_notices(client)
        assert sim.live() == {CH}
        args = {"channels": {CH: {"amps": 0.5}}}
        assert (await client.call_tool("supply_configure", args)).is_error
        assert not (await client.call_tool(OFF, {})).is_error
    assert NEUTRAL in lines and not any("supply_configure" in n for n in lines), lines


@pytest.mark.parametrize("direct", [False, True])
async def test_unread_setpoint(bench, direct):
    async with bench(audit=True) as (_, sim, _, client):
        sim.panel_select(CH)
        sim.panel_set(CH, amps=1.2)
        assert OFF_ADVICE in await status(client)
        sim.garble_next("CURRENT?")
        if direct:
            result = await client.call_tool(
                "command_query", {"instrument": "supply", "command": "CURRENT?"}
            )
            assert result.structured_content["reply"].strip() == "?#!"
        else:
            assert OFF_ADVICE in await status(client)
        lines = [n for n in await supply_notices(client) if EXCESS in n]
        # A direct query reads no output: the status's verdict predates the
        # hand-back, so the advice is neutral until the next output reading.
        assert lines == [NEUTRAL if direct else OFF_ADVICE]
        sim.panel_set(CH, amps=1)
        assert OFF_ADVICE not in await status(client)


async def test_frozen_advice(bench, monkeypatch):
    def fail(*args):
        raise OSError("swap failed")

    async with bench(audit=True) as (app, sim, path, client):
        sim.panel_set(CH, amps=1.2)
        assert OFF_ADVICE in await status(client)
        monkeypatch.setattr(app.drivers["supply"], "replace_unit", fail)
        result = await raise_to(app, client, {CH: {"amps": 1.4}})
        assert result.is_error and app.frozen_reason
        assert load_bench(path).units["supply"].limits[CH]["amps"] == 1.4
        data = (await client.call_tool(STATUS, {})).structured_content
        channel = data["channels"][CH]
        assert (channel["amps_set"], channel["limits"]["amps"]) == (1.2, 1)
        assert OFF_ADVICE in data["notices"]
        assert OFF_ADVICE in await supply_notices(client)


def assert_no_skip(lines):
    assert not [
        line
        for line in lines
        if "is on: its cap isn't installed" in line
        or "wasn't installed" in line
        or "couldn't be read, so it wasn't written" in line
    ]


@pytest.mark.parametrize("source", ["typed", "direct", "combined"])
@pytest.mark.parametrize("layout", ["2230", "2220"])
async def test_no_invented_skip(bench, source):
    async with bench(audit=True) as (_, sim, _, client):
        if source == "combined":
            sim.panel_combine("SERIES")
        else:
            assert not (await sim.approved_on(client, ON)).is_error
        mark = len(sim.sent)
        sim.garble_next(VALUE)
        if source == "direct":
            result = await client.call_tool(
                "command_query", {"instrument": "supply", "command": VALUE}
            )
            assert result.structured_content["reply"].strip() == "?#!"
        else:
            await status(client)
        lines = await supply_notices(client)
        assert not any(m.text.startswith("VOLTAGE:LIMIT ") for m in sim.sent[mark:])
        assert sim.channels[CH].vlimit_on and sim.channels[CH].vlimit == 5
        assert not (await client.call_tool("bench_safe", {})).is_error
    assert targets(lines) == ["5 V"]
    assert_no_skip(lines)


async def test_before_stock(bench, session):
    async with pending(bench, session, "write-held") as (_, _, _, client):
        lines = await supply_notices(client)
        assert targets(lines) == ["3 V"]
    assert_no_skip(lines)


async def test_only_read(bench, session):
    async with pending(bench, session) as (_, sim, _, client):
        assert sim.channels["CH2"].vlimit_on
        lines = await supply_notices(client)
    assert_no_skip(lines)


@pytest.mark.parametrize("layout", ["2230", "2220"])
async def test_skip_reason_requires_that_obstruction(bench):
    async with bench(audit=True) as (_, sim, _, client):
        sim.panel_enable(CH, True)
        sim.panel_on(CH)
        assert not (await lower(client, {CH: {"volts": 3}})).is_error
        assert LIVE in await supply_notices(client)
        assert not (await client.call_tool(OFF, {})).is_error
        sim.panel_combine("SERIES")
        lines = await status(client)
        assert targets(lines) == ["3 V"]
        assert_no_skip(lines)


async def test_connect_wording(bench, monkeypatch):
    async with bench(audit=True) as (app, sim, _, client):
        sim.gone = True
        sim.gone = False
        sim.panel_set_vlimit(CH, 6, True)
        driver = app.drivers["supply"]
        live = driver._channel_live

        def garble(ctx, master):
            sim.garble_next("CHANNEL:OUTPUT?")
            return live(ctx, master)

        monkeypatch.setattr(driver, "_channel_live", garble)
        result = await client.call_tool(
            "command_query", {"instrument": "supply", "command": "*IDN?"}
        )
        assert not result.is_error and sim.channels[CH].vlimit == 6
        lines = await supply_notices(client)
    expected = (
        "CH1's cap wasn't installed at connect (its state was unknown: its readings"
        " were missing or contradicted each other); it is installed at the next"
        " connection or output_on"
    )
    assert expected in lines, [n for n in lines if "wasn't installed" in n]


@pytest.mark.parametrize("tool", [OFF, "bench_safe"])
async def test_replug_stop(bench, session, tool):
    async with bench(audit=True) as (app, sim, _, client):
        _, line = await stopped_install(app, sim, session, client, "lower")
        generation = app.workers["supply"].state.generation
        sim.gone = True
        sim.gone = False
        sim.panel_set_vlimit(CH, 6, False)
        mark = len(sim.sent)
        assert not (await client.call_tool(tool, {})).is_error
        assert app.workers["supply"].state.generation > generation
        assert not any(m.text.startswith("VOLTAGE:LIMIT") for m in sim.sent[mark:])
        lines = await supply_notices(client)
    assert (line in lines, targets(lines)) == (False, ["3 V"])


async def test_replug_awaiting_identity(bench, session):
    async with bench(audit=True) as (app, sim, _, client):
        _, line = await stopped_install(app, sim, session, client, "lower")
        sim.gone = True
        sim.gone = False
        mark = len(sim.received)
        release = sim.hold_next("*IDN?")
        task = asyncio.create_task(client.call_tool(OFF, {}))
        try:
            await wait_for(lambda: "*IDN?" in sim.received[mark:])
            lines = await supply_notices(client)
        finally:
            release.set()
            result = await task
        assert not result.is_error
        assert (line in lines, targets(lines)) == (False, ["3 V"])


@pytest.mark.parametrize("command", [VALUE, STATE])
@pytest.mark.parametrize("layout", ["2230", "2220"])
async def test_lost(bench, session, command):
    async with bench(audit=True) as (app, sim, _, client):
        _, line = await stopped_install(app, sim, session, client, "lower")
        sim.panel_combine("SERIES")
        sim.panel_set_vlimit(CH, 6, False)
        sim.ignore_next(command)
        result = await client.call_tool(
            "command_query", {"instrument": "supply", "command": command}
        )
        assert result.is_error
        lines = await supply_notices(client)
        assert not (await client.call_tool("bench_safe", {})).is_error
    assert (line in lines, targets(lines)) == (False, ["3 V"])


@pytest.mark.parametrize("layout", ["2230", "2220"])
async def test_continuous(bench, layout):
    async with bench(audit=True) as (app, sim, _, client):
        sim.panel_set_vlimit(CH, 3, True)
        assert not (await raise_to(app, client, {CH: {"volts": 6}})).is_error
        assert any("then raise" in n for n in await supply_notices(client))
        assert not (await lower(client, {CH: {"volts": 4}})).is_error
        lines = await status(client)
        assert (
            f"CH1 cap 3.0 V on the {layout} is tighter than the bench file's 4.0 V,"
            " so it was kept; to move it, lower its limit to 3 V, then raise it again"
            " (with supply_limits_lower and supply_limits_raise; each says what it needs first)"
        ) in lines


@pytest.mark.parametrize("layout", ["2230", "2220"])
async def test_retired_step(bench, layout):
    async with bench(audit=True) as (app, sim, _, client):
        sim.panel_set_vlimit(CH, 3, True)
        undo = garble_caps_after_the_rename(app, sim, CH, read_back=False)
        try:
            result = await raise_to(app, client, {CH: {"volts": 6}})
        finally:
            undo()
        assert not result.is_error
        [old] = [n for n in result.structured_content["notices"] if "wasn't moved" in n]
        sim.panel_set_vlimit(CH, 6, True)
        assert old not in await status(client)
        sim.panel_set_vlimit(CH, 3, True)
        lines = await status(client)
    assert old not in lines, old
    assert (
        f"CH1 cap 3.0 V on the {layout} is tighter than the bench file's 6.0 V; kept"
        in lines
    )


async def test_contradicted_failure_does_not_return(bench):
    async with bench(audit=True) as (_, sim, _, client):
        sim.panel_set_vlimit(CH, 5, False)
        sim.ignore_next("VOLTAGE:LIMIT:STATE ON")
        assert not (await lower(client, {CH: {"volts": 3}})).is_error
        [failure] = [
            n for n in await supply_notices(client) if "read back 3.0 V (off)" in n
        ]
        for cap in (4, 3):
            sim.panel_set_vlimit(CH, cap, False)
            lines = await status(client)
            assert targets(lines) == ["3 V"] and failure not in lines


@pytest.mark.parametrize("omit", [False, True])
async def test_missing_text(bench, monkeypatch, omit):
    async with bench(audit=True) as (app, sim, _, client):
        assert not (await lower(client, {"CH2": {"volts": 3}})).is_error
        sim.panel_set_vlimit(CH, 3, True)
        driver = app.drivers["supply"]
        if omit:
            explain = driver._explanations

            def missing(ctx, name):
                lines = explain(ctx, name)
                lines.pop("cap-kept:CH1", None)
                return lines

            monkeypatch.setattr(driver, "_explanations", missing)
        result = await raise_to(app, client, {CH: {"volts": 6}, "CH2": {"volts": 4}})
        assert driver.ceilings("CH2").volts == 4
        actual = result.is_error, sim.channels["CH2"].vlimit
        assert actual == (False, 4)
        assert any(
            "lower its limit to 3 V, then raise" in line
            for line in result.structured_content["notices"]
        )
        assert sim.channels["CH2"].vlimit_on


async def test_lower_result_without_standing_skip(bench, monkeypatch):
    async with bench(audit=True) as (app, sim, _, client):
        sim.panel_enable(CH, True)
        sim.panel_on(CH)
        driver = app.drivers["supply"]
        explain = driver._explanations

        def omit(ctx, name):
            lines = explain(ctx, name)
            lines.pop("cap-skipped:CH1", None)
            return lines

        monkeypatch.setattr(driver, "_explanations", omit)
        result = await lower(client, {CH: {"volts": 3}, "CH2": {"volts": 4}})
        assert not result.is_error and sim.channels["CH2"].vlimit == 4
        assert not (await client.call_tool(OFF, {})).is_error
        expected = LIVE + ". The target for CH1 is 3 V"
        assert expected in result.structured_content["notices"]
        assert expected in app.journal.operations()[0]["outcome_detail"]["notices"]


async def test_partial_cap_check(bench, monkeypatch):
    async with bench(audit=True) as (app, sim, _, client):
        deadline = SequenceContext._io_deadline

        def expire(ctx, command):
            if command == STATE and app.limits_revision["supply"] == 1:
                assert sim.sent[-1].text == VALUE
                ctx.deadline = ctx.clock()
            return deadline(ctx, command)

        monkeypatch.setattr(SequenceContext, "_io_deadline", expire)
        assert (await lower(client, {CH: {"volts": 3}})).is_error
        lines = await supply_notices(client)
        recorded = app.journal.operations()[0]["outcome_detail"]["notices"]
    failure = "CH1's cap at 3 V could not be confirmed"
    assert failure in lines and failure in recorded, (lines, recorded)
    assert targets(lines) == ["3 V"]


@pytest.mark.parametrize("followed", ["left", "unconfirmed"])
async def test_missing_follow_message(bench, monkeypatch, followed):
    async with bench(audit=True) as (app, sim, _, client):
        driver = app.drivers["supply"]
        follow = driver._follow_raised_cap
        removed = []

        def omit(*args):
            action, notice, reason = follow(*args)
            removed.append((action, notice))
            return action, None, reason

        monkeypatch.setattr(driver, "_follow_raised_cap", omit)
        if followed == "left":
            undo = garble_caps_after_the_rename(app, sim, CH, read_back=False)
        else:
            sim.ignore_next("VOLTAGE:LIMIT 6")
        try:
            result = await raise_to(app, client, {CH: {"volts": 6}})
        finally:
            if followed == "left":
                undo()
        [(action, notice)] = removed
        assert action == followed and notice
        [op] = app.journal.operations()
        assert op["outcome_detail"]["caps"][CH]["vlimit"] == 5
        if followed == "left":
            assert not result.is_error and op["status"] == "done"
            assert "read afterwards" in text(result)
        else:
            assert result.is_error and op["status"] == "unknown"
            assert "CH1's cap at 6 V could not be confirmed" in text(result)


@pytest.mark.parametrize("tool", ["supply_configure", "command_set", "supply_set_live"])
async def test_unread_after_setting_written(bench, monkeypatch, tool):
    async with bench(audit=True) as (_, sim, _, client):
        sim.panel_select(CH)
        sim.panel_set(CH, amps=1.2)
        assert OFF_ADVICE in await status(client)
        transact = SequenceContext._transact
        replies = []

        def garble_after_write(ctx, command, **transaction):
            reply = transact(ctx, command, **transaction)
            if command == "CURRENT 0.5":
                sim.garble_next("CURRENT?")
            elif command == "CURRENT?" and sim.sent[-1].channel == CH:
                replies.append(reply.strip())
            return reply

        monkeypatch.setattr(SequenceContext, "_transact", garble_after_write)
        if tool == "supply_set_live":
            sim.panel_enable(CH, True)
            sim.panel_on(CH)
            args = {
                "channel": CH,
                "amps": 0.5,
                "expect_before": {"volts": 1, "amps": 1.2},
                "timer_s": 60,
            }
        elif tool == "supply_configure":
            args = {"channels": {CH: {"amps": 0.5}}}
        else:
            args = {"instrument": "supply", "command": "CURRENT 0.5"}
        result = await client.call_tool(tool, args)
        assert not result.is_error, text(result)
        assert sim.channels[CH].amps == 0.5
        assert replies[-1] == b"?#!"
        lines = await supply_notices(client)
        assert not (await client.call_tool(OFF, {})).is_error
        assert not any(EXCESS in n for n in lines)


@pytest.mark.parametrize("layout", ["2230", "2220"])
async def test_lost_before_recovery_pair(bench, session):
    async with bench(audit=True) as (app, sim, _, client):
        _, line = await stopped_install(app, sim, session, client, "lower")
        mark = len(sim.received)
        sim.ignore_next(VALUE)
        release = sim.hold_next("*IDN?")
        task = asyncio.create_task(
            client.call_tool(
                "command_query", {"instrument": "supply", "command": VALUE}
            )
        )
        try:
            await wait_for(lambda: "*IDN?" in sim.received[mark:])
            lines = await supply_notices(client)
        finally:
            release.set()
            result = await task
        assert result.is_error
        assert (line in lines, targets(lines)) == (False, ["3 V"])
        recovered = await supply_notices(client)
        assert line in recovered and not targets(recovered)


@pytest.mark.parametrize("stop", [OFF, "bench_safe", "named"])
@pytest.mark.parametrize("damage", ["missing", "damaged", "intact"])
async def test_stop_does_not_need_explanations(bench, monkeypatch, stop, damage):
    async with bench(audit=True) as (app, sim, _, client):
        sim.panel_enable(CH, True)
        sim.panel_on(CH)
        driver = app.drivers["supply"]
        records = driver._readings
        original = records[CH]
        explain = driver._explanations
        early = []
        named = stop == "named"
        command = "CHANNEL:OUTPUT OFF" if named else "OUTPUT OFF"
        sim.gone = True
        sim.gone = False
        mark = len(sim.received)

        def observe(ctx, name):
            if not ctx.unit.off_verified or command not in sim.received[mark:]:
                early.append(name)
            return explain(ctx, name)

        with monkeypatch.context() as patch:
            patch.setattr(driver, "_explanations", observe)
            if damage == "missing":
                del records[CH]
            elif damage == "damaged":
                records[CH] = object()
            try:
                result = await client.call_tool(
                    OFF if named else stop, {"channels": [CH]} if named else {}
                )
                wire = sim.received[mark:]
                actual = "*IDN?" in wire, command in wire, sim.live()
                if stop == "bench_safe" and sim.live():
                    data = result.structured_content
                    assert not data["all_off"]
                    assert data["units"]["supply"]["outputs"][CH] == "unknown"
            finally:
                records[CH] = original
                if sim.master:
                    assert not (await client.call_tool("bench_safe", {})).is_error
        assert actual == (True, True, set())
        assert wire.index("*IDN?") < wire.index(command)
        assert not early
        assert not result.is_error, text(result)
        data = result.structured_content
        if stop == "bench_safe":
            assert data["all_off"]
            data = data["units"]["supply"]
        assert data["outputs"][CH] == "off"


@pytest.mark.parametrize("emergency", [False, True])
@pytest.mark.parametrize("layout", ["2230", "2220"])
async def test_damaged_evidence_cannot_interrupt_off_verification(bench, emergency):
    async with bench(audit=True) as (app, sim, _, client):
        sim.panel_enable(CH, True)
        sim.panel_on(CH)
        if emergency:
            sim.garble_next("INSTRUMENT:COMBINE?")
            sim.ignore_next("OUTPUT?")
            assert (await client.call_tool(STATUS, {})).is_error
        records = app.drivers["supply"]._readings
        original = records[CH]
        mark = len(sim.received)
        try:
            # Even a record of the right type can fail on use.
            records[CH].attempt = object()
            result = await client.call_tool("bench_safe", {})
        finally:
            original.attempt = None
            records[CH] = original
        assert not result.is_error and not sim.live()
        wire = sim.received[mark:]
        assert "OUTPUT OFF" in wire
        if emergency:
            assert sim.clears == 1 and wire[0] == "*IDN?"
        data = result.structured_content
        assert data["all_off"]
        assert data["units"]["supply"]["outputs"] == dict.fromkeys(
            (*sim.channels, "V1+V2", "I1+I2"), "off"
        )


@pytest.mark.parametrize("stop", [OFF, "bench_safe"])
async def test_stop_first_keeps_the_excessive_setting(bench, stop):
    async with bench(audit=True) as (app, sim, _, client):
        sim.panel_set(CH, amps=1.2)
        assert OFF_ADVICE in await status(client)
        sim.gone = True
        sim.gone = False
        mark = len(sim.received)
        release = sim.hold_next("*IDN?")
        task = asyncio.create_task(client.call_tool(stop, {}))
        try:
            await wait_for(lambda: "*IDN?" in sim.received[mark:])
            pending = await supply_notices(client)
        finally:
            release.set()
            result = await task
        assert not result.is_error, text(result)
        assert not any(m.startswith("CURRENT") for m in sim.received[mark:])
        assert sim.channels[CH].amps == 1.2
        channel = app.workers["supply"].state.snapshot["channels"][CH]
        assert channel["amps_set"] is None and channel["live"] == "off"
        assert OFF_ADVICE in await supply_notices(client)
        assert NEUTRAL in pending and OFF_ADVICE not in pending
        sim.garble_next("CURRENT?")
        assert OFF_ADVICE in await status(client)
        sim.panel_set(CH, amps=1)
        assert OFF_ADVICE not in await status(client)


async def test_missing_record_cannot_leave_off_advice_after_an_unverified_stop(bench):
    async with bench(audit=True) as (app, sim, _, client):
        sim.panel_set(CH, amps=1.2)
        assert OFF_ADVICE in await status(client)
        sim.panel_enable(CH, True)
        sim.panel_on(CH)
        sim.garble_next("MEASURE:VOLTAGE?")
        records = app.drivers["supply"]._readings
        original = records.pop(CH)
        try:
            result = await client.call_tool("bench_safe", {})
            lines = await supply_notices(client)
        finally:
            records[CH] = original
        assert not sim.live()
        data = result.structured_content
        assert not data["all_off"]
        assert data["units"]["supply"]["outputs"][CH] == "unknown"
        assert NEUTRAL in lines and OFF_ADVICE not in lines


@pytest.mark.parametrize("stop", [OFF, "named", "bench_safe"])
@pytest.mark.parametrize("replug", [False, True])
async def test_stop_without_notice_table(bench, monkeypatch, stop, replug):
    async with bench(audit=True) as (app, sim, _, client):
        sim.panel_enable(CH, True)
        sim.panel_on(CH)
        if replug:
            sim.gone = True
            sim.gone = False
        mark = len(sim.received)
        named = stop == "named"
        with monkeypatch.context() as patch:
            patch.delattr(app.drivers["supply"], "_readings")
            result = await client.call_tool(
                OFF if named else stop, {"channels": [CH]} if named else {}
            )
            wire, live = sim.received[mark:], set(sim.live())
        if live:
            assert not (await client.call_tool("bench_safe", {})).is_error
        command = "CHANNEL:OUTPUT OFF" if named else "OUTPUT OFF"
        assert (wire[:1] == ["*IDN?"], command in wire, live) == (replug, True, set())
        assert not result.is_error, text(result)
        data = result.structured_content
        if stop == "bench_safe":
            assert data["all_off"]
            data = data["units"]["supply"]
        assert data["outputs"][CH] == "off"


@pytest.mark.parametrize("layout", ["2230", "2220"])
async def test_refused_setup_keeps_each_target(bench, layout, monkeypatch):
    async with bench(audit=True) as (app, sim, _, client):

        def refuse(*args, **kwargs):
            raise lowers.ToolError("setup refused")

        monkeypatch.setattr(app.drivers["supply"], "begin_write", refuse)
        sim.gone = True
        sim.gone = False
        mark = len(sim.received)
        assert (await client.call_tool(STATUS, {})).is_error
        assert sim.received[mark:][0] == "*IDN?"
        lines = await supply_notices(client)
        assert (
            f"on connecting, the {layout}'s protections weren't all checked: setup refused;"
            " any cap not installed waits for the next connection; bench_safe still turns the outputs off"
        ) in lines
        limits = {"CH1": 5, "CH2": 30, "CH3": 5}
        assert [n for n in lines if "The target for" in n] == [
            target_text(limits[name], name) for name in sim.channels
        ]


@pytest.mark.parametrize("stop", [OFF, "bench_safe"])
async def test_unresolved_stop_after_master_off(bench, stop):
    async with bench(audit=True) as (_, sim, _, client):
        sim.panel_enable(CH, True)
        sim.panel_on(CH)
        assert not (await lower(client, {CH: {"volts": 3}})).is_error
        assert LIVE in await supply_notices(client)
        sim.garble_next("MEASURE:VOLTAGE?")
        data = (await client.call_tool(stop, {})).structured_content
        if stop == "bench_safe":
            assert not data["all_off"]
            data = data["units"]["supply"]
        assert data["outputs"][CH] == "unknown" and not sim.master
        assert "OUTPUT? 0" in data["details"][CH]
        lines = await supply_notices(client)
        assert [
            n for n in lines if n.startswith("CH1 is on") or "target for CH1" in n
        ] == [target_text(3)]


@pytest.mark.parametrize(
    "field,command,value", [("amps", "CURRENT 0.5", 0.5), ("volts", "VOLTAGE 4", 4)]
)
@pytest.mark.parametrize("sent", [True, False])
async def test_configure_deadline(bench, monkeypatch, field, command, value, sent):
    async with bench(audit=True) as (app, sim, _, client):
        sim.panel_set_vlimit(CH, 30, False)
        sim.panel_set(CH, volts=6, amps=1.2)
        sim.panel_set("CH2", amps=0.4)
        volts = EXCESS.replace("1.2 A", "6 V").replace("1 A", "5 V")
        other = (
            EXCESS.replace(CH, "CH2").replace("1.2 A", "0.4 A").replace("1 A", "0.1 A")
        )
        expected = {EXCESS, volts, other}

        def warnings(lines):
            return sorted(n for n in lines if "'s setpoint," in n)

        def advice(template, *, other_off=False):
            return sorted(
                (OFF_ADVICE if other_off and line == other else template)
                .replace(EXCESS, line)
                .replace("refuses CH1", f"refuses {line[:3]}")
                for line in expected
            )

        assert warnings(await status(client)) == advice(OFF_ADVICE)
        mark = len(sim.received)
        original = SequenceContext._io_deadline

        def expire(ctx, text):
            if (text == command and not sent) or sim.received[-1] == command:
                ctx.deadline = ctx.clock()
            return original(ctx, text)

        with monkeypatch.context() as patch:
            patch.setattr(SequenceContext, "_io_deadline", expire)
            result = await client.call_tool(
                "supply_configure", {"channels": {CH: {field: value}}}
            )
        assert result.is_error, text(result)
        assert (command in sim.received[mark:]) == sent
        assert (getattr(sim.channels[CH], field) == value) == sent
        if sent:
            expected.remove(EXCESS if field == "amps" else volts)
        if not sent:
            # No automatic lease. The worker hands back the panel separately.
            await wait_for(lambda: app.workers["supply"].state.remote == "local")
        immediate = await supply_notices(client)
        sim.gone = True
        sim.gone = False
        assert not (await client.call_tool(OFF, {})).is_error
        assert warnings(immediate) == advice(NEUTRAL, other_off=not sent)
        assert warnings(await supply_notices(client)) == advice(OFF_ADVICE)


@pytest.mark.parametrize("stop", [OFF, "bench_safe"])
async def test_failed_stop_entry_retires_off_advice(bench, stop):
    async with bench(audit=True) as (_, sim, _, client):
        sim.panel_set(CH, amps=1.2)
        assert OFF_ADVICE in await status(client)
        sim.panel_enable(CH, True)
        sim.panel_on(CH)
        for _ in range(2):
            sim.error_on_next("*CLS", -200, "Execution error")
        mark = len(sim.received)
        result = await client.call_tool(stop, {})
        assert "OUTPUT OFF" not in sim.received[mark:] and sim.live() == {CH}
        if stop == "bench_safe":
            assert not result.structured_content["all_off"]
        else:
            assert result.is_error
        lines = await supply_notices(client)
        assert not (await client.call_tool("bench_safe", {})).is_error
        assert [line for line in lines if EXCESS in line] == [NEUTRAL]
