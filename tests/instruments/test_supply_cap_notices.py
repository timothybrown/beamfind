"""Cap notice wording, explanations and evidence across worker calls."""

import pytest

from beamfind.config import load_bench
from beamfind.workers import SequenceContext
from tests.instruments import test_supply_limits_lower as lowers
from tests.instruments.test_supply_cap_targets import pending, reclaim, targets
from tests.instruments.test_supply_explanations import query
from tests.instruments.test_supply_limits_lower import ON, lower, supply_notices
from tests.instruments.test_supply_limits_raise import (
    cap_writes,
    raise_to,
    with_a_turn_off_waiting,
)
from tests.output_audit import check_off, check_stop
from tests.test_server import text

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("output_audit")]
bench = lowers.bench
session = lowers.session


@pytest.fixture(params=["2230"])
def layout(request):
    return request.param


@pytest.mark.parametrize(
    "mode", ["status", "first-managed", "local", "series", "ignored", "recheck"]
)
@pytest.mark.parametrize("layout", ["2230", "2220"])
async def test_verbatim(bench, session, mode):
    first = mode == "first-managed"
    async with bench(audit=True, managed=not first) as (app, sim, _, client):
        limit, fields = 3, {"volts": 3}
        if first:  # the cap is already at the limit, but off
            limit, fields = 5, {"supply_volts_cap": True}
            sim.panel_set_vlimit("CH1", 5, False)
        result, off = await with_a_turn_off_waiting(
            app, session, "supply_output_off", lambda: lower(client, {"CH1": fields})
        )
        assert not result.is_error and not off.is_error
        line = (
            "CH1's cap wasn't installed: a turn-off was waiting, so the lower stopped"
            " once the bench file was written; it is installed at the next connection"
            f" or output_on. The target for CH1 is {limit} V"
        )
        assert line in result.structured_content[
            "notices"
        ] and line in await supply_notices(client)
        if mode in ("local", "recheck"):
            # The stop left no lease: a write takes the supply into remote and holds it.
            hold = {"channels": {"CH1": {"enabled": False}}}
            assert not (await client.call_tool("supply_configure", hold)).is_error
            sim.press_menu()
            assert (await client.call_tool("supply_output_on", ON)).is_error
            assert app.leases.taken_back("supply")
        if mode in ("status", "first-managed"):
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
    assert targets(standing) == [f"{limit} V"]
    # A paired carrier's cap is the combined output's: it never confirms CH1's
    # own target until the mode reads NONE (Plan 1.2 Task 3 review).
    assert final == (["3 V"] if mode in ("series", "recheck") else [])


async def test_panel_off_withdraws_only_the_corresponding_live_reason(bench):
    async with bench(audit=True) as (app, sim, _, client):
        for name in ("CH1", "CH2"):
            sim.panel_enable(name, True)
        sim.panel_on("CH1", "CH2")
        assert sim.live() == {"CH1", "CH2"}
        result = await lower(client, {"CH1": {"volts": 3}, "CH2": {"volts": 5}})
        assert not result.is_error, text(result)
        lines = result.structured_content["notices"]
        assert app.journal.operations()[0]["outcome_detail"]["notices"] == lines
        assert targets(lines) == ["3 V"] and targets(lines, "CH2") == ["5 V"]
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


@pytest.mark.parametrize("then", ["replug", "stop-unread"])
async def test_a_live_channels_missing_cap_stays_missing(bench, then):
    """CH1 is on, so a lower to 3 V leaves its 5 V cap. It is still on at the next
    connection, or a stop can't read the master."""
    async with bench(audit=True) as (_, sim, _, client):
        sim.panel_enable("CH1", True)
        sim.panel_on("CH1")
        assert not (await lower(client, {"CH1": {"volts": 3}})).is_error
        if then == "replug":
            sim.gone = True
            sim.gone = False
            assert not (await client.call_tool("supply_status", {})).is_error
            assert sim.live() == {"CH1"}
        else:
            sim.garble_next("OUTPUT?")
            stopped = await client.call_tool("supply_output_off", {})
            assert stopped.structured_content["outputs"]["CH1"] == "unknown"
            assert not sim.master
        assert targets(await supply_notices(client)) == ["3 V"]


async def test_leaving_series_does_not_confirm_a_waiting_cap(bench, session):
    async with pending(bench, session, "write-skip") as (_, sim, _, client):
        assert any("Series" in n for n in await supply_notices(client))
        sim.panel_combine("TRACK")
        assert (await client.call_tool("supply_output_on", ON)).is_error
        assert not sim.master
        lines = await supply_notices(client)
        assert targets(lines) == ["3 V"]
        assert not any("Series" in n for n in lines)


@pytest.mark.parametrize("live", [False, True])
async def test_one_direct_reading_ends_a_reason_but_not_the_wait(bench, live):
    """A failed enable that now reads on, and a live channel that now reads
    disabled. Neither reply shows the 3 V cap on."""
    async with bench(audit=True) as (_, sim, _, client):
        if live:
            sim.panel_enable("CH1", True)
            sim.panel_on("CH1")
        else:
            sim.panel_set_vlimit("CH1", 5, False)
            sim.ignore_next("VOLTAGE:LIMIT:STATE ON")
        assert not (await lower(client, {"CH1": {"volts": 3}})).is_error
        reason = "CH1 is on:" if live else "read back 3.0 V (off)"
        assert any(reason in n for n in await supply_notices(client))
        sim.panel_select("CH1")
        if live:
            sim.panel_enable("CH1", False)
            assert await query(client, "OUTPUT:ENABLE?") == 0
        else:
            sim.panel_set_vlimit("CH1", 3, True)
            assert await query(client, "VOLTAGE:LIMIT:STATE?") == 1
        lines = await supply_notices(client)
        assert targets(lines) == ["3 V"]
        assert not any(reason in n for n in lines)


@pytest.mark.parametrize(
    "change, fields, target",
    [
        pytest.param("lower", {"amps": 0.1}, 5, id="lower-amps"),
        pytest.param("raise", {"amps": 1.2}, 5, id="raise-amps"),
        pytest.param("raise", {"volts": 6}, 6, id="raise-volts"),
    ],
)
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
        assert any("CH1's cap wasn't installed" in n and "Parallel" in n for n in lines)
        # The cap that a status reads on CH1 is now the pair's.
        assert not (await client.call_tool("supply_status", {})).is_error
        assert targets(await supply_notices(client)) == [f"{target} V"]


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
        assert targets(await supply_notices(client)) == [f"{value} V"]


@pytest.mark.parametrize(
    ("found", "change", "missing"),
    [
        (6, {"volts": 4}, ["4 V"]),
        (3, {"volts": 4}, []),  # within the new limit as it is
        (6, {"supply_volts_cap": False}, []),
    ],
    ids=["down", "up", "drop"],
)
@pytest.mark.parametrize("last", ["CHANNEL:OUTPUT?", "OUTPUT?", "live"])
async def test_a_raise_does_not_move_a_cap_once_its_channel_isnt_known_off(
    bench, monkeypatch, last, found, change, missing
):
    """CH1 reads off. Just before the raise would write its cap, CH1 can't be read, or
    is turned on at the panel: the cap stays as it was, and is said to be missing if
    it is looser than the bench file asks."""
    async with bench(audit=True, volts=3) as (app, sim, _, client):
        sim.panel_set_vlimit("CH1", found, True)
        query = SequenceContext.query

        def on_after_its_reading(ctx, entry, *args):
            reply = query(ctx, entry, *args)
            if entry == "measure.voltage" and app.limits_revision["supply"]:
                if last != "live":
                    sim.garble_next(last)
                else:
                    sim.panel_enable("CH1", True)
                    sim.panel_on("CH1")
            return reply

        monkeypatch.setattr(SequenceContext, "query", on_after_its_reading)
        result = await raise_to(app, client, {"CH1": change})
        cap = sim.channels["CH1"]
        assert (cap.vlimit, cap.vlimit_on) == (found, True)
        assert not result.is_error, text(result)
        assert sim.live() == ({"CH1"} if last == "live" else set())
        assert targets(await supply_notices(client)) == missing


@pytest.mark.parametrize("last", ["unknown", "live"])
async def test_a_cap_is_not_written_once_the_output_isnt_known_off(
    bench, monkeypatch, last
):
    """A connect reads CH1 off. Just before it would write the cap, CH1 can't be
    read, or reads on: the cap keeps its value, and is said to be missing."""
    async with bench(audit=True) as (app, sim, _, client):
        sim.gone = True
        sim.gone = False
        sim.panel_set_vlimit("CH1", 6, True)
        driver = app.drivers["supply"]
        live = driver._channel_live

        def last_check(ctx, master):
            if last == "unknown":
                sim.garble_next("CHANNEL:OUTPUT?")
            elif not sim.master:  # pressed just before the master is read
                sim.panel_enable("CH1", True)
                sim.panel_on("CH1")
            return live(ctx, sim.master)

        monkeypatch.setattr(driver, "_channel_live", last_check)
        # A direct query reads no cap after the connect.
        result = await client.call_tool(
            "command_query", {"instrument": "supply", "command": "*IDN?"}
        )
        assert not result.is_error and sim.channels["CH1"].vlimit == 6
        assert targets(await supply_notices(client)) == ["5 V"]


@pytest.mark.parametrize("off_again", [False, True], ids=["still-on", "off-again"])
async def test_a_later_cap_reading_above_the_limit_keeps_the_target(
    bench, monkeypatch, off_again
):
    """A raise that can't read a cap, on a channel just turned on at the panel, reads
    it afterwards: 6 V, above the new 4 V limit. The channel may be off by then."""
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
        driver = app.drivers["supply"]
        read = driver._read_caps

        def read_afterwards(ctx, channels):
            if off_again and channels == ["CH1"]:
                sim.panel_press_output()
            return read(ctx, channels)

        monkeypatch.setattr(driver, "_read_caps", read_afterwards)
        result = await raise_to(app, client, {"CH1": {"volts": 4}})
        assert not result.is_error and sim.live() == (set() if off_again else {"CH1"})
        lines = await supply_notices(client)
        why = [n for n in lines if "CH1 reads on" in n and "read afterwards" in n]
        assert len(why) == (not off_again)
        assert targets(lines) == ["4 V"]


@pytest.mark.parametrize(
    "cap, active, reading, kept, target",
    [
        pytest.param(2, True, "status", True, [], id="tighter"),
        pytest.param(3.6, True, "status", True, [], id="old-limit"),
        pytest.param(5.5, True, "status", False, [], id="new-limit"),
        pytest.param(3, False, "status", False, ["5.5 V"], id="off"),
        pytest.param(3, False, "direct", False, ["5.5 V"], id="off-direct"),
        pytest.param(4, True, "garbled", False, ["5.5 V"], id="unreadable"),
    ],
)
async def test_a_kept_caps_line_follows_the_cap(
    bench, cap, active, reading, kept, target
):
    """A raise to 5.5 V keeps a tighter 3 V cap. Then the panel changes it."""
    async with bench(audit=True, volts=3.6) as (app, sim, _, client):
        sim.panel_set_vlimit("CH1", 3, True)
        raised = await raise_to(app, client, {"CH1": {"volts": 5.5}})
        [line] = [n for n in raised.structured_content["notices"] if "tighter" in n]
        assert line in await supply_notices(client)
        assert line.startswith("CH1 cap 3.0 V on") and "bench file's 5.5 V" in line
        sim.panel_set_vlimit("CH1", cap, active)
        if reading == "direct":
            sim.panel_select("CH1")
            assert await query(client, "VOLTAGE:LIMIT:STATE?") == active
        else:
            if reading == "garbled":
                sim.garble_next("VOLTAGE:LIMIT:STATE?")
            assert not (await client.call_tool("supply_status", {})).is_error
        lines = await supply_notices(client)
        assert targets(lines) == target
        found = [n for n in lines if "tighter" in n]
        assert len(found) == kept, found
        if kept:
            assert found[0].startswith(f"CH1 cap {float(cap)} V on")
            assert f"lower its limit to {cap:g} V, then raise" in found[0]


async def test_a_kept_cap_does_not_hold_back_the_next_channels(bench):
    async with bench(audit=True) as (app, sim, _, client):
        assert not (await lower(client, {"CH2": {"volts": 3}})).is_error
        sim.panel_set_vlimit("CH1", 3, True)
        limits = {"CH1": {"volts": 6}, "CH2": {"volts": 4}}
        assert not (await raise_to(app, client, limits)).is_error
        caps = [(ch.vlimit, ch.vlimit_on) for ch in map(sim.channels.get, limits)]
        assert caps == [(3, True), (4, True)]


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
