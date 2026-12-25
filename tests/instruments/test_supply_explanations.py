"""Standing explanations from selected readings, on both supply layouts."""

import asyncio

import pytest

from beamfind.config import load_bench
from beamfind.workers import SequenceContext
from tests.instruments import test_supply_limits_lower as lowers
from tests.instruments.test_supply_cap_readbacks import stopped_install
from tests.instruments.test_supply_cap_targets import target_text, targets
from tests.instruments.test_supply_limits_lower import ON, lower, supply_notices
from tests.instruments.test_supply_limits_raise import (
    cap_writes,
    raise_to,
    stop_after_command,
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
        mark = len(sim.sent)
        result = await raise_to(app, client, {CH: {"volts": 6}, "CH2": {"volts": 4}})
        assert {s.channel for s in cap_writes(sim, mark)} == {"CH2"}
        assert (sim.channels[CH].vlimit, sim.channels[CH].vlimit_on) == (3, True)
        assert driver.ceilings("CH2").volts == 4
        actual = result.is_error, sim.channels["CH2"].vlimit
        assert actual == (False, 4)
        assert any(
            "lower its limit to 3 V, then raise" in line
            for line in result.structured_content["notices"]
        )
        assert sim.channels["CH2"].vlimit_on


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
        command = "OUTPUT OFF"  # also by name, with no other channel enabled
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


@pytest.mark.parametrize("stop", [OFF, "named", "one of two", "bench_safe"])
@pytest.mark.parametrize("replug", [False, True])
async def test_stop_without_notice_table(bench, monkeypatch, stop, replug):
    async with bench(audit=True) as (app, sim, _, client):
        sim.panel_enable(CH, True)
        others = {"CH2"} if stop == "one of two" else set()
        for other in others:
            sim.panel_enable(other, True)
        sim.panel_on(CH, *others)
        if replug:
            sim.gone = True
            sim.gone = False
        mark = len(sim.received)
        named = stop in ("named", "one of two")
        with monkeypatch.context() as patch:
            patch.delattr(app.drivers["supply"], "_readings")
            result = await client.call_tool(
                OFF if named else stop, {"channels": [CH]} if named else {}
            )
            wire, live = sim.received[mark:], set(sim.live())
        if live:
            assert not (await client.call_tool("bench_safe", {})).is_error
        # By name too, with no other channel enabled.
        command = "CHANNEL:OUTPUT OFF" if others else "OUTPUT OFF"
        assert (wire[:1] == ["*IDN?"], command in wire, live) == (replug, True, others)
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
