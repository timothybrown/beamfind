"""Direct evidence after the owner takes the panel back, and direct writes
whose after-snapshot stops early, on both supply layouts."""

import pytest

from tests.instruments import test_supply_explanations as e
from tests.instruments.test_supply_cap_targets import targets
from tests.instruments.test_supply_limits_lower import ON, lower, supply_notices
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


async def held_after_takeover(app, sim, client, *, live=False):
    """CH2 keeps a tighter 2 V cap and CH1 is capped at 3 V (or enabled with
    1.2 A, for ``live``), all confirmed by status; then the owner presses Menu
    and selects CH1 between calls."""
    sim.panel_set_vlimit("CH2", 2, True)
    if live:
        sim.panel_set(CH, amps=1.2)
        args = {"channels": {CH: {"enabled": True}}}
        assert not (await client.call_tool("supply_configure", args)).is_error
    else:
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


async def test_panel_reading_shows_a_live_channel(bench):
    async with bench(audit=True) as (app, sim, _, client):
        before, _ = await held_after_takeover(app, sim, client, live=True)
        assert e.OFF_ADVICE in before
        sim.panel_on(CH)
        mark = len(sim.sent)
        result = await direct(client, "CHANNEL:OUTPUT?")
        assert not result.is_error, text(result)
        reentered_and_selected(sim, mark, "CHANNEL:OUTPUT?")
        assert float(result.structured_content["reply"]) == 1
        lines = await supply_notices(client)
        fresh = await e.status(client)
        assert not (await client.call_tool("bench_safe", {})).is_error
    assert [n for n in fresh if e.EXCESS in n] == [LIVE_ADVICE]
    assert [n for n in lines if e.EXCESS in n] == [LIVE_ADVICE]


# EX-34: an output verdict from before the takeover doesn't feed the advice.


@pytest.mark.parametrize("live", [True, False])
async def test_setting_reading_after_takeover_has_neutral_advice(bench, live):
    async with bench(audit=True) as (app, sim, _, client):
        if live:
            args = {"channels": {CH: {"enabled": True}}}
            assert not (await client.call_tool("supply_configure", args)).is_error
        else:
            assert not (await sim.approved_on(client, e.ON)).is_error
        await e.status(client)
        assert app.workers["supply"].state.remote == "held"
        sim.press_menu()
        sim.panel_select(CH)
        if not live:
            sim.panel_press_output()
        sim.panel_set(CH, amps=1.2)
        if live:
            sim.panel_on(CH)
        assert (CH in sim.live()) == live
        assert await e.query(client, "CURRENT?") == 1.2
        lines = await supply_notices(client)
        fresh = await e.status(client)
        assert not (await client.call_tool("bench_safe", {})).is_error
    assert current_warnings(lines) == [POSSIBLE]
    assert current_warnings(fresh) == [LIVE_ADVICE if live else e.OFF_ADVICE]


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


# B-EX-25: a completed direct set supersedes its setting's warning even when
# the after-snapshot stops before reading it.


def garble_after(sim, monkeypatch, command):
    handle = sim.handle

    def inject(message):
        handle(message)
        if sim.received[-1] == command:
            sim.garble_next("INSTRUMENT:SELECT?")

    monkeypatch.setattr(sim, "handle", inject)


async def views_after_reconnect(client, sim):
    """Cached notices now, then after a reconnect and a stop."""
    immediate = await supply_notices(client)
    sim.gone = True
    sim.gone = False
    assert not (await client.call_tool(e.OFF, {})).is_error
    return immediate, await supply_notices(client)


async def test_interrupted_direct_write(bench, monkeypatch):
    async with bench(audit=True) as (_, sim, _, client):
        sim.panel_set(CH, amps=1.2)
        assert e.OFF_ADVICE in await e.status(client)
        garble_after(sim, monkeypatch, "CURRENT 0.5")
        result = await client.call_tool(
            "command_set", {"instrument": "supply", "command": "CURRENT 0.5"}
        )
        assert not result.is_error, text(result)
        assert result.structured_content["after"] is None
        assert sim.channels[CH].amps == 0.5
        monkeypatch.undo()
        views = await views_after_reconnect(client, sim)
        assert not any(e.EXCESS in n for n in await e.status(client))
    assert [any(e.EXCESS in n for n in view) for view in views] == [False, False]


async def test_interrupted_direct_voltage_write(bench, monkeypatch):
    excess = "CH1's setpoint, 6 V, is above its limit, 5 V"
    async with bench(audit=True) as (_, sim, _, client):
        # The cap installed at 5 V would hold the setpoint down.
        sim.panel_set_vlimit(CH, 30, False)
        sim.panel_set(CH, volts=6)
        assert sim.channels[CH].volts == 6
        assert any(n.startswith(excess) for n in await e.status(client))
        garble_after(sim, monkeypatch, "VOLTAGE 4")
        result = await client.call_tool(
            "command_set", {"instrument": "supply", "command": "VOLTAGE 4"}
        )
        assert not result.is_error, text(result)
        assert result.structured_content["after"] is None
        assert sim.channels[CH].volts == 4
        monkeypatch.undo()
        views = await views_after_reconnect(client, sim)
        assert not any(excess in n for n in await e.status(client))
    assert [any(excess in n for n in view) for view in views] == [False, False]


# Controls (B-d, B-e, B-g): no superseding write keeps the last known warning.


@pytest.mark.parametrize(
    "write,error",
    [
        (None, False),
        ("CURRENT:STEP 0.5", False),
        ("CURRENT 1.5", False),
        # The 2230 reports an error for the write: it may not have taken it.
        ("CURRENT 0.5", True),
    ],
)
async def test_warning_kept_without_a_superseding_write(
    bench, monkeypatch, write, error
):
    async with bench(audit=True) as (_, sim, _, client):
        sim.panel_set(CH, amps=1.2)
        assert e.OFF_ADVICE in await e.status(client)
        if write is not None:
            garble_after(sim, monkeypatch, write)
            if error:
                sim.error_on_next(write, -222, "Data out of range")
            mark = len(sim.received)
            result = await client.call_tool(
                "command_set", {"instrument": "supply", "command": write}
            )
            monkeypatch.undo()
            if write == "CURRENT 1.5":
                # Refused before anything is sent: above the 1 A limit.
                assert result.is_error
                assert write not in sim.received[mark:]
            else:
                assert not result.is_error, text(result)
                assert result.structured_content["after"] is None
                if error:
                    assert result.structured_content["errors"] == [
                        '-222, "Data out of range"'
                    ]
                else:
                    assert sim.channels[CH].amps_step == 0.5
        if not error:
            assert sim.channels[CH].amps == 1.2
        views = await views_after_reconnect(client, sim)
    assert [e.OFF_ADVICE in view or e.NEUTRAL in view for view in views] == [
        True,
        True,
    ]
    assert [any(e.EXCESS in n for n in view) for view in views] == [True, True]


# An ordinary hand-back: between calls the panel is the user's.


async def released(app, sim, client):
    """A status, then the unit handed back (a 2230 is back in local already)."""
    before = await e.status(client)
    if app.workers["supply"].state.remote == "held":
        result = await client.call_tool("bench_release", {"instruments": ["supply"]})
        assert not result.is_error, text(result)
        await settle(app)
    assert app.workers["supply"].state.remote == "local" and not sim.remote
    return before


def excess(lines):
    return [n for n in lines if e.EXCESS in n]


@pytest.mark.parametrize("start_live", [False, True])
async def test_setpoint_after_a_release_has_neutral_advice(bench, start_live):
    async with bench(audit=True) as (app, sim, _, client):
        if start_live:
            assert not (await sim.approved_on(client, ON)).is_error
        before = await released(app, sim, client)
        sim.panel_set(CH, amps=1.2)
        if start_live:
            sim.panel_press_output()
        else:
            sim.panel_enable(CH, True)
            sim.panel_on(CH)
        assert (CH in sim.live()) != start_live
        result = await direct(client, "CURRENT?")
        assert not result.is_error, text(result)
        assert float(result.structured_content["reply"]) == 1.2
        lines = await supply_notices(client)
        fresh = await e.status(client)
        live = CH in sim.live()
        assert not (await client.call_tool("bench_safe", {})).is_error
    assert not excess(before)
    # The only output reading predates the hand-back: the advice is neutral.
    assert excess(lines) == [e.NEUTRAL]
    assert excess(fresh) == [LIVE_ADVICE if live else e.OFF_ADVICE]


@pytest.mark.parametrize(
    "reader", ["supply_status", "CHANNEL:OUTPUT?", "supply_output_off", "bench_safe"]
)
async def test_output_reading_after_a_release_restores_advice(bench, reader):
    async with bench(audit=True) as (app, sim, _, client):
        await released(app, sim, client)
        sim.panel_set(CH, amps=1.2)
        sim.panel_enable(CH, True)
        sim.panel_on(CH)
        assert not (await direct(client, "CURRENT?")).is_error
        assert excess(await supply_notices(client)) == [e.NEUTRAL]
        if reader == "CHANNEL:OUTPUT?":
            sim.panel_select(CH)
            result = await direct(client, reader)
            assert not result.is_error, text(result)
            assert float(result.structured_content["reply"]) == 1
        else:
            result = await client.call_tool(reader, {})
            assert not result.is_error, text(result)
        lines = await supply_notices(client)
        live = CH in sim.live()
        fresh = await e.status(client)
        assert not (await client.call_tool("bench_safe", {})).is_error
    reads_only = reader in ("supply_status", "CHANNEL:OUTPUT?")
    assert live == reads_only
    assert excess(lines) == [LIVE_ADVICE if reads_only else e.OFF_ADVICE]
    assert excess(fresh) == excess(lines)


@pytest.mark.parametrize("was_on", [False, True])
@pytest.mark.parametrize("query", [e.VALUE, "*IDN?", "CURRENT?", "CHANNEL:OUTPUT?"])
async def test_unrelated_read_after_hand_back(bench, was_on, query):
    async with bench(audit=True) as (_, sim, _, client):
        sim.panel_set(CH, amps=1.2)
        sim.panel_enable(CH, True)
        if was_on:
            sim.panel_on(CH)
        assert excess(await e.status(client)) == [
            LIVE_ADVICE if was_on else e.OFF_ADVICE
        ]
        assert not sim.remote
        if was_on:
            sim.panel_press_output()
        else:
            sim.panel_on(CH)
        if query in ("CURRENT?", "CHANNEL:OUTPUT?"):
            sim.panel_select("CH2")
        for _ in range(2):
            mark = len(sim.sent)
            result = await direct(client, query)
            assert not result.is_error, text(result)
            wire = [(m.text, m.channel) for m in sim.sent[mark:]]
            assert (query, sim.selected) in wire and ("CHANNEL:OUTPUT?", CH) not in wire
            assert excess(await supply_notices(client)) == [e.NEUTRAL]
        assert excess(await e.status(client)) == [
            e.OFF_ADVICE if was_on else LIVE_ADVICE
        ]
        assert not (await client.call_tool("bench_safe", {})).is_error


@pytest.mark.parametrize("live", [False, True])
async def test_refused_write_returns_its_own_advice(bench, live):
    async with bench(audit=True) as (app, sim, _, client):
        sim.panel_set(CH, amps=1.2)
        sim.panel_enable(CH, True)
        if live:
            sim.panel_on(CH)
        assert excess(await e.status(client)) == [LIVE_ADVICE if live else e.OFF_ADVICE]
        mark = len(sim.received)
        result = await client.call_tool("supply_output_on", e.ON)
        assert result.is_error
        await settle(app)
        wire = sim.received[mark:]
        assert ("CHANNEL:OUTPUT?" in wire) != live
        assert "OUTPUT ON" not in wire and "SYSTEM:LOCAL" in wire
        assert excess(await supply_notices(client)) == [
            e.NEUTRAL if live else e.OFF_ADVICE
        ]
        assert not (await direct(client, "*IDN?")).is_error
        assert excess(await supply_notices(client)) == [e.NEUTRAL]
        assert not (await client.call_tool("bench_safe", {})).is_error


@pytest.mark.parametrize("route", ["release", "refusal", "unproven", "proof"])
async def test_standing_advice_after_a_hold(bench, route):
    async with bench(audit=True) as (app, sim, _, client):
        sim.panel_set(CH, amps=1.2)
        args = {"channels": {CH: {"enabled": True}}}
        assert not (await client.call_tool("supply_configure", args)).is_error
        assert excess(await e.status(client)) == [e.OFF_ADVICE]
        state = app.workers["supply"].state
        assert state.remote == "held"
        mark = len(sim.received)
        if route == "release":
            result = await client.call_tool(
                "bench_release", {"instruments": ["supply"]}
            )
            assert not result.is_error
            await settle(app)
            assert state.remote == "local"
        else:
            if route == "proof":
                sim.error_on_next("*CLS", -200, "Execution error")
            else:
                sim.press_menu()
            if route == "unproven":
                state.remote = "unknown"
                assert not (await direct(client, "*IDN?")).is_error
            else:
                result = await client.call_tool("supply_output_on", e.ON)
                assert result.is_error and state.remote != "held"
        assert "CHANNEL:OUTPUT?" not in sim.received[mark:]
        assert "OUTPUT ON" not in sim.received[mark:]
        assert excess(await supply_notices(client)) == [e.NEUTRAL]
        sim.panel_on(CH)
        assert excess(await e.status(client)) == [LIVE_ADVICE]
        assert not (await client.call_tool(e.OFF, {})).is_error
        assert excess(await supply_notices(client)) == [e.OFF_ADVICE]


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
