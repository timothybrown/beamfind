"""What direct replies and writes show once the panel may have been used, and
whose settings can't be read afterwards."""

import pytest

from beamfind.workers import SequenceContext
from tests.instruments import test_supply_explanations as e
from tests.instruments.test_supply_cap_targets import targets
from tests.instruments.test_supply_limits_lower import lower, supply_notices
from tests.test_server import settle, text

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("output_audit")]
bench, session = e.bench, e.session
CH = e.CH
KEPT = "CH2 cap 2.0 V on"
# The standing target's form while the unit is taken back.
TARGET = (
    "CH1's cap isn't confirmed. Before the first write once the supply is no"
    " longer taken back, Beamfind will re-check the cap and install it if needed"
    " and safe. Beamfind can retry at the next connection or output_on. The"
    " target for CH1 is 3 V"
)
LIVE_ADVICE = (
    e.EXCESS + ", while it is on: lower it (supply_set_live) or turn it off"
    " (supply_output_off)"
)
POSSIBLE = (
    "CURRENT? read 1.2 A after a panel takeover. If CH1 was still selected,"
    " this exceeds its limit of 1 A. Check supply_status for the channel and output state"
)


@pytest.fixture(params=["2230"])
def layout(request):
    return request.param


def current_warnings(lines):
    return [n for n in lines if "'s setpoint," in n or n.startswith("CURRENT? read")]


def others(layout):
    return ["CH2", "CH3"] if layout == "2230" else ["CH2"]


async def held_after_takeover(app, sim, client):
    """CH2 keeps a tighter 2 V cap and CH1 is capped at 3 V, both confirmed by
    status. Then someone presses Menu and selects CH1 between calls."""
    sim.panel_set_vlimit("CH2", 2, True)
    assert not (await lower(client, {CH: {"volts": 3}})).is_error
    before = await e.status(client)
    [kept] = [n for n in before if n.startswith(KEPT)]
    assert not targets(before, "CH2") and not targets(before)
    assert app.workers["supply"].state.remote == "held"
    sim.press_menu()
    sim.panel_select(CH)
    return before, kept


async def direct(client, command):
    result = await client.call_tool(
        "command_query", {"instrument": "supply", "command": command}
    )
    return result


def reentered_and_selected(sim, mark, command):
    """Remote entry, then a verified selection of CH1, just before the query."""
    wire = [(m.text, m.channel) for m in sim.sent[mark:]]
    idx = wire.index((command, CH))
    assert ("SYSTEM:REMOTE", CH) in wire[:idx]
    assert wire[idx - 2][0] == "INSTRUMENT:SELECT CH1"
    assert wire[idx - 1] == ("INSTRUMENT:SELECT?", CH)


# A-EX-24: a valid direct reply after re-entry and a verified selection.


@pytest.mark.parametrize("query,reply", [(e.VALUE, 6), (e.STATE, 0), ("CURRENT?", 1.2)])
async def test_panel_reading_updates_the_channel(bench, query, reply):
    async with bench(audit=True) as (app, sim, _, client):
        _, kept = await held_after_takeover(app, sim, client)
        if query == "CURRENT?":
            sim.panel_set(CH, amps=1.2)
        else:
            sim.panel_set_vlimit(CH, 6, False)
        mark = len(sim.sent)
        result = await direct(client, query)
        assert not result.is_error, text(result)
        reentered_and_selected(sim, mark, query)
        assert float(result.structured_content["reply"]) == reply
        lines = await supply_notices(client)
        fresh = await e.status(client)
        assert not (await client.call_tool("bench_safe", {})).is_error
    assert kept in lines and not targets(lines, "CH2")
    if query == "CURRENT?":
        # After a takeover both the selection and the output may have changed.
        assert current_warnings(lines) == [POSSIBLE]
        assert current_warnings(fresh) == [e.OFF_ADVICE]
        assert not targets(lines)
    else:
        assert TARGET in lines and TARGET in fresh
        assert targets(lines) == targets(fresh) == ["3 V"]


# A-EX-23: a failed direct cap read after re-entry and a verified selection.


@pytest.mark.parametrize("fault", ["malformed", "overlong"])
@pytest.mark.parametrize("command", [e.VALUE, e.STATE])
@pytest.mark.parametrize("layout", ["2230", "2220"])
async def test_panel_failed_cap_read_concerns_one_channel(
    bench, layout, monkeypatch, command, fault
):
    async with bench(audit=True) as (app, sim, _, client):
        _, kept = await held_after_takeover(app, sim, client)
        if fault == "malformed":
            sim.garble_next(command)
        else:
            transfer = sim.next_transfer

            def overlong(size):
                reply = transfer(size)
                return (b"x" * size, True) if sim.received[-1] == command else reply

            monkeypatch.setattr(sim, "next_transfer", overlong)
        mark = len(sim.sent)
        result = await direct(client, command)
        monkeypatch.undo()
        if fault == "malformed":
            assert not result.is_error, text(result)
            assert result.structured_content["reply"].strip() == "?#!"
        else:
            assert result.is_error and "over its 256-byte cap" in text(result)
        reentered_and_selected(sim, mark, command)
        lines = await supply_notices(client)
        fresh = await e.status(client)
        assert not (await client.call_tool("bench_safe", {})).is_error
    assert kept in fresh and not targets(fresh)
    assert (kept in lines, targets(lines, "CH2"), targets(lines)) == (
        True,
        [],
        ["3 V"],
    )
    assert TARGET in lines
    for name in others(layout):
        assert not targets(lines, name), name
    assert not any("installed at" in n for n in lines if n.startswith("CH1"))


# Control (A5): after the same takeover, a selection not proven since the
# latest remote proof still withdraws across every channel.


@pytest.mark.parametrize("selection", ["garbled", "moved"])
@pytest.mark.parametrize("layout", ["2230", "2220"])
async def test_panel_unproven_selection_withdraws_every_channel(
    bench, layout, monkeypatch, selection
):
    async with bench(audit=True) as (app, sim, _, client):
        _, kept = await held_after_takeover(app, sim, client)
        if selection == "garbled":
            # The selection read after the re-entry is unreadable.
            sim.garble_next("INSTRUMENT:SELECT?")
        else:
            # The move away from CH1 reads back CH1: a sign of local mode after
            # the remote proof, with a channel still recorded as selected.
            transfer = sim.next_transfer
            seen = []

            def moved(size):
                reply = transfer(size)
                if sim.received[-1] == "INSTRUMENT:SELECT?":
                    seen.append(reply)
                    if len(seen) == 2:
                        return b"CH1\n", True
                return reply

            monkeypatch.setattr(sim, "next_transfer", moved)
        sim.garble_next(e.VALUE)
        result = await direct(client, e.VALUE)
        monkeypatch.undo()
        assert not result.is_error, text(result)
        assert result.structured_content["reply"].strip() == "?#!"
        lines = await supply_notices(client)
        assert not (await client.call_tool("bench_safe", {})).is_error
    assert (kept in lines, targets(lines, "CH2"), targets(lines)) == (
        False,
        ["30 V"],
        ["3 V"],
    )
    if layout == "2230":
        # The fixture's bench file limits CH3 to 5 V.
        assert targets(lines, "CH3") == ["5 V"]


# EX-35: a valid cap reply with the selection unproven withdraws each
# confirmation it contradicts, and credits no channel with it.


@pytest.mark.parametrize(
    "command,panel,withdrawn",
    [
        # CH2's cap disabled: every active cap is contradicted.
        (e.STATE, (2, False), {"CH1", "CH2", "CH3"}),
        # CH2's cap at 3 V: CH1's 3 V agrees; CH2's 2 V and CH3's 5 V don't.
        (e.VALUE, (3, True), {"CH2", "CH3"}),
        # Agreeing with every confirmation: nothing is withdrawn.
        (e.STATE, (2, True), set()),
    ],
)
@pytest.mark.parametrize("layout", ["2230", "2220"])
async def test_unproven_selection_valid_cap_reply(
    bench, layout, command, panel, withdrawn
):
    async with bench(audit=True) as (app, sim, _, client):
        _, kept = await held_after_takeover(app, sim, client)
        sim.panel_select("CH2")
        sim.panel_set_vlimit("CH2", *panel)
        sim.garble_next("INSTRUMENT:SELECT?")
        mark = len(sim.sent)
        result = await direct(client, command)
        assert not result.is_error, text(result)
        assert (command, "CH2") in [(m.text, m.channel) for m in sim.sent[mark:]]
        expected = {e.VALUE: panel[0], e.STATE: int(panel[1])}[command]
        assert float(result.structured_content["reply"]) == expected
        lines = await supply_notices(client)
        assert not (await client.call_tool("bench_safe", {})).is_error
    expect = {"CH1": ["3 V"], "CH2": ["30 V"], "CH3": ["5 V"]}
    for name in ["CH1", *others(layout)]:
        assert targets(lines, name) == (expect[name] if name in withdrawn else [])
    assert (kept in lines) == ("CH2" not in withdrawn)
    # No channel is credited with the reply, CH2 (where it came from) included.
    assert not any(n.startswith("CH2 cap 3.0 V") for n in lines)


# A setpoint above its limit: what the advice says, and what ends the warning.


def excess(lines):
    return [n for n in lines if e.EXCESS in n]


@pytest.mark.parametrize(
    "why", ["unreadable", "local", "released", "taken back", "proof", "stop failed"]
)
async def test_advice_is_neutral_until_the_output_is_read_again(bench, why):
    """CH1, set to 1.2 A, is read off and then turned on at the panel. Once that
    reading can't be trusted, no advice for an off output may stand."""
    async with bench(audit=True) as (app, sim, _, client):
        sim.panel_set(CH, amps=1.2)
        sim.panel_enable(CH, True)
        if why in ("released", "taken back", "proof"):
            # A write keeps the 2230 in remote mode.
            args = {"channels": {CH: {"volts": 1}}}
            assert not (await client.call_tool("supply_configure", args)).is_error
        assert excess(await e.status(client)) == [e.OFF_ADVICE]
        if why == "released":
            args = {"instruments": ["supply"]}
            assert not (await client.call_tool("bench_release", args)).is_error
            await settle(app)
            assert excess(await supply_notices(client)) == [e.NEUTRAL]
        sim.panel_select(CH)
        sim.panel_on(CH)
        if why == "unreadable":
            sim.garble_next("CHANNEL:OUTPUT?")
            await e.status(client)
        elif why == "local":  # neither query says anything about the output
            sim.garble_next("CURRENT?")
            for command in ("*IDN?", "CURRENT?"):
                assert not (await direct(client, command)).is_error
                assert excess(await supply_notices(client)) == [e.NEUTRAL], command
        elif why in ("taken back", "proof"):  # Menu, before the write or during it
            if why == "taken back":
                sim.press_menu()
            else:
                sim.error_on_next("*CLS", -200, "Execution error")
            assert (await client.call_tool("supply_output_on", e.ON)).is_error
        elif why == "stop failed":  # neither attempt gets past its first command
            for _ in range(2):
                sim.error_on_next("*CLS", -200, "Execution error")
            assert (await client.call_tool(e.OFF, {})).is_error
        assert excess(await supply_notices(client)) == [e.NEUTRAL]
        assert sim.live() == {CH}


async def test_a_setpoint_warning_follows_the_output_until_the_limit(bench):
    """CH1, set to 1.2 A, is read off, turned on at the panel, then turned off."""
    async with bench(audit=True) as (_, sim, _, client):
        sim.panel_set(CH, amps=1.2)
        sim.panel_enable(CH, True)
        assert excess(await e.status(client)) == [e.OFF_ADVICE]
        sim.panel_select(CH)
        sim.panel_on(CH)
        assert await e.query(client, "CHANNEL:OUTPUT?") == 1
        assert excess(await supply_notices(client)) == [LIVE_ADVICE]
        await client.call_tool(e.OFF, {"channels": ["CH2"]})
        assert excess(await supply_notices(client)) == [LIVE_ADVICE]
        # A stop reads no setpoint, even as the first call on a new connection.
        sim.gone = True
        sim.gone = False
        assert not (await client.call_tool(e.OFF, {})).is_error
        assert excess(await supply_notices(client)) == [e.OFF_ADVICE]
        assert excess(await e.status(client)) == [e.OFF_ADVICE]
        sim.panel_set(CH, amps=1)  # its limit
        assert await e.query(client, "CURRENT?") == 1
        assert not excess(await supply_notices(client))


async def test_configure_refuses_even_to_lower_a_live_setpoint(bench):
    async with bench(audit=True) as (_, sim, _, client):
        sim.panel_set(CH, amps=1.2)
        sim.panel_enable(CH, True)
        sim.panel_on(CH)
        args = {"channels": {CH: {"amps": 0.5}}}
        assert (await client.call_tool("supply_configure", args)).is_error
        assert sim.live() == {CH} and sim.channels[CH].amps == 1.2
        assert not (await client.call_tool(e.OFF, {})).is_error


async def test_a_setpoint_read_before_pairing_keeps_its_own_limit(bench):
    """In series CH2 can't be read by itself, so its old warning stands."""
    async with bench(audit=True) as (_, sim, _, client):
        sim.panel_set("CH2", amps=0.3)
        old = "CH2's setpoint, 0.3 A, is above its limit, 0.1 A"
        assert any(n.startswith(old) for n in await e.status(client))
        sim.panel_combine("SERIES")
        [line] = [n for n in await e.status(client) if "0.3 A" in n]
        assert line.startswith(old) and "unknown" in line


def warned(lines):
    """What is said of CH1's setpoints above their limits, without the advice."""
    found = [n for n in lines if n.startswith("CH1's setpoint,")]
    return {n.partition(":")[0].removesuffix(", while it is on") for n in found}


AMPS, VOLTS = e.EXCESS, "CH1's setpoint, 6 V, is above its limit, 5 V"
APPLY = "APPLY CH1,2,0.5"
STEP = "CURRENT:STEP 0.5"
LOWER_AMPS = {"channels": {CH: {"amps": 0.5}}}
SET_LIVE = {
    "channel": CH,
    "amps": 0.5,
    "expect_before": {"volts": 1, "amps": 1.2},
    "timer_s": 60,
}


@pytest.mark.parametrize(
    "tool, args, written, fault, ended",
    [
        ("command_set", {"command": "CURRENT 0.5"}, "CURRENT 0.5", None, {AMPS}),
        ("command_set", {"command": "VOLTAGE 4"}, "VOLTAGE 4", None, {VOLTS}),
        ("command_set", {"command": APPLY}, APPLY, None, {VOLTS, AMPS}),
        ("command_set", {"command": STEP}, STEP, None, set()),
        ("supply_set_live", SET_LIVE, "CURRENT 0.5", None, {AMPS}),
        ("supply_configure", LOWER_AMPS, "CURRENT 0.5", None, {AMPS}),
        # The readings stop before the setpoints.
        ("command_set", {"command": "CURRENT 0.5"}, "CURRENT 0.5", "stopped", {AMPS}),
        # The 2230 reports an error: it may not have taken the write.
        ("command_set", {"command": "CURRENT 0.5"}, "CURRENT 0.5", "error", set()),
        # The deadline passes before the write is sent, or just after.
        ("supply_configure", LOWER_AMPS, "CURRENT 0.5", "unsent", set()),
        ("supply_configure", LOWER_AMPS, "CURRENT 0.5", "sent", {AMPS}),
    ],
    ids=[
        "direct-amps",
        "direct-volts",
        "direct-apply",
        "direct-step",
        "live-amps",
        "configure-amps",
        "readings-stopped",
        "error",
        "deadline-before-the-write",
        "deadline-after-the-write",
    ],
)
async def test_only_a_setting_that_was_written_ends_its_warning(
    bench, monkeypatch, tool, args, written, fault, ended
):
    """Neither setpoint can be read after the write. After an error, the readings
    stop even before them."""
    async with bench(audit=True, managed=False) as (_, sim, _, client):
        live = tool == "supply_set_live"
        # A cap of 30 V lets the panel set 6 V, above the 5 V limit.
        sim.panel_set_vlimit(CH, 30, True)
        sim.panel_set(CH, volts=1 if live else 6, amps=1.2)
        sim.panel_select("CH2" if written == APPLY else CH)
        if live:
            sim.panel_enable(CH, True)
            sim.panel_on(CH)
        before = {AMPS} if live else {VOLTS, AMPS}
        assert warned(await e.status(client)) == before
        handle, deadline = sim.handle, SequenceContext._io_deadline
        unread = ["VOLTAGE?", "CURRENT?"]
        if fault in ("error", "stopped"):
            unread = ["INSTRUMENT:SELECT?"]

        def unreadable_after(message):
            handle(message)
            if sim.received[-1] == written:
                for query in unread:
                    sim.garble_next(query)

        def expire(ctx, command):
            late = sim.received[-1] == written and fault == "sent"
            if late or (command == written and fault == "unsent"):
                ctx.deadline = ctx.clock()
            return deadline(ctx, command)

        monkeypatch.setattr(sim, "handle", unreadable_after)
        monkeypatch.setattr(SequenceContext, "_io_deadline", expire)
        if fault == "error":
            sim.error_on_next(written, -222, "Data out of range")
        if tool == "command_set":
            args = args | {"instrument": "supply"}
        result = await client.call_tool(tool, args)
        assert result.is_error == (fault in ("unsent", "sent")), text(result)
        assert (written in sim.received) == (fault != "unsent")
        if fault == "error":
            assert result.structured_content["errors"] == ['-222, "Data out of range"']
        lines = await supply_notices(client)
        assert not (await client.call_tool(e.OFF, {})).is_error
        assert warned(lines) == before - ended


@pytest.mark.parametrize("move", [False, True])
async def test_selection_after_last_readback(bench, monkeypatch, move):
    async with bench(audit=True) as (app, sim, _, client):
        sim.panel_set_vlimit("CH2", 2, True)
        assert not (await lower(client, {CH: {"volts": 3}})).is_error
        await e.status(client)
        assert await e.query(client, "CURRENT?") == 0.1
        assert app.workers["supply"].state.remote == "held"
        sim.press_menu()
        sim.panel_select(CH)
        sim.panel_set("CH2" if move else CH, amps=1.2)
        handle = sim.handle

        def select(message):
            if move and message.strip() == b"CURRENT?":
                sim.press_menu()
                sim.panel_select("CH2")
            handle(message)

        mark = len(sim.sent)
        with monkeypatch.context() as patch:
            patch.setattr(sim, "handle", select)
            assert await e.query(client, "CURRENT?") == 1.2
        wire = [(m.text, m.channel) for m in sim.sent[mark:]]
        at = wire.index(("CURRENT?", "CH2" if move else CH))
        assert wire[at - 1] == ("INSTRUMENT:SELECT?", CH)
        lines = await supply_notices(client)
        fresh = await e.status(client)
        assert not (await client.call_tool("bench_safe", {})).is_error
        assert current_warnings(lines) == [POSSIBLE]
        confirmed = e.OFF_ADVICE.replace(CH, "CH2").replace(
            "limit, 1 A", "limit, 0.1 A"
        )
        assert current_warnings(fresh) == [confirmed if move else e.OFF_ADVICE]
