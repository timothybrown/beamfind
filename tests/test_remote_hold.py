"""Remote while held, through a whole simulated App (Task 31; Design 5.2, the user's,
2026-12-11): the 2230 stays in remote while a session holds it (a lease or a claim),
is handed back when the last hold ends, and stays the user's once they take it back
with Menu, across a restart.

Each test runs a real App with ``simulate=True`` and a Sim2230 on one FakeClock (the
wall clock too, so leases expire in fake time) and no idle poll
(``hand_back_poll_s=None``): the test calls ``request_hand_backs`` where the poll
would. It settles before each assertion on the sim.
"""

import json
import threading
from typing import Self
from unittest.mock import patch

import anyio
import anyio.to_thread
import pytest
import test_server as srv
from conftest import LIMITS_2220, WIRING_2220, FakeClock, make_unit_config

from beamfind import daemon
from beamfind.app import App
from beamfind.config import ChannelLimit
from beamfind.instruments.keithley2230 import LAYOUT_2220, LAYOUT_2230
from beamfind.leases import LEASES_FILE, UNUSABLE_FILE, UNUSABLE_FILE_CAUSE
from beamfind.sim.keithley2230 import Sim2230
from beamfind.workers import TAKEN_BACK, TREATED_AS_TAKEN_BACK, SequenceContext

pytestmark = pytest.mark.anyio

session = srv.session  # the fixture: session A
example_config = srv.example_config

SUPPLY = {"instruments": ["supply"]}
PAIR_UNKNOWN = {"V1+V2": "unknown", "I1+I2": "unknown"}
RESERVE = SUPPLY | {"minutes": 10, "purpose": "bring-up", "label": "session A"}
CONFIGURE = {"channels": {"CH1": {"volts": 1.0, "amps": 0.2}}}
ARM = {
    "envelope": {"supply": {"CH1": {"volts": 5.0, "amps": 0.5}}},
    "minutes": 30,
    "label": "a grant for the tests",
}
JOIN_S = 10.0  # real seconds to wait for a stopped worker's thread


def bench_on(config, layout=LAYOUT_2230):
    """``(build, clock, sim)``: ``build()`` makes an App on ``config`` and the one
    simulated supply, all on ``clock``. On the 2220's layout the supply's limits and
    wiring are the example's CH1 and CH2, and the sim plays a 2220-30-1."""
    clock = FakeClock()
    if layout is LAYOUT_2220:
        unit = make_unit_config(limits=LIMITS_2220, wiring=WIRING_2220)
        config = config.model_copy(update={"units": {"supply": unit}})
        sim = Sim2230(loads={"CH1": 10.0}, clock=clock.monotonic, model="2220-30-1")
    else:
        sim = srv.sim_on(clock)

    def build() -> App:
        return App(
            config,
            simulate=True,
            sims={"supply": sim},
            wall=clock.wall,
            monotonic=clock.monotonic,
            boot=clock.monotonic,
            sleep=clock.sleep,
            hand_back_poll_s=None,
        )

    return build, clock, sim


@pytest.fixture
def bench(example_config):
    """``build()`` makes an App on the example bench, its state directory and the
    one simulated supply, all on ``clock``."""
    return bench_on(example_config)


async def ok(client, tool: str, args: dict | None = None) -> dict:
    result = await client.call_tool(tool, args)
    assert not result.is_error, srv.text(result)
    return result.structured_content


async def hand_backs(app: App) -> None:
    """What the idle poll does, then a settle."""
    await anyio.to_thread.run_sync(app.request_hand_backs)
    await srv.settle(app)


async def joined(app: App) -> None:
    """Wait, in real time, for every stopped worker's thread: under a fake clock,
    stop() waits in fake time, so the clean stop's hand-back may still be running
    when it returns."""
    for worker in app.workers.values():
        thread = worker._thread
        if thread is not None:
            await anyio.to_thread.run_sync(thread.join, JOIN_S)
            assert not thread.is_alive()


async def test_a_write_holds_remote_until_its_lease_ends(bench, session):
    build, clock, sim = bench
    async with srv.running(build(), session) as app:
        async with srv.connected(app, "legacy", session) as a:
            await ok(a, "supply_configure", CONFIGURE)
        await srv.settle(app)
        assert sim.remote
        # The automatic lease lasts 3 minutes after the last write (AUTO_MINUTES).
        clock.sleep(179)
        await hand_backs(app)
        assert sim.remote
        clock.sleep(2)
        await hand_backs(app)
        assert not sim.remote
        assert app.workers["supply"].state.remote == "local"


@pytest.mark.parametrize("ending", ["release", "goodbye", "grace"])
async def test_release_goodbye_and_grace_hand_back(bench, session, ending):
    build, clock, sim = bench
    async with srv.running(build(), session) as app:
        async with srv.connected(app, "legacy", session) as a:
            await ok(a, "bench_reserve", RESERVE)
            await ok(a, "supply_configure", CONFIGURE)
            await srv.settle(app)
            assert sim.remote
            if ending == "release":
                await ok(a, "bench_release", SUPPLY)  # it asks for the hand-back
                await srv.settle(app)
            elif ending == "goodbye":
                await app.lease_call(app.leases.session_ended, session.token)
                await hand_backs(app)
            else:
                await app.lease_call(
                    app.leases.connection_closed, session.token, session.connection_id
                )
                clock.sleep(299)
                await hand_backs(app)
                assert sim.remote  # the grace still runs
                clock.sleep(1)
                await hand_backs(app)
        assert not sim.remote


async def test_only_a_write_takes_remote(bench, session):
    build, _, sim = bench
    other = srv.new_session("session B")
    async with srv.running(build(), session, other) as app:
        async with srv.connected(app, "legacy", session) as a:
            await ok(a, "bench_reserve", RESERVE)
            await ok(a, "supply_status")
            await srv.settle(app)
            assert not sim.remote  # a reservation alone takes nothing
            await ok(a, "supply_configure", CONFIGURE)
        await srv.settle(app)
        assert sim.remote
        mark = len(sim.received)
        async with srv.connected(app, "legacy", other) as b:
            await ok(b, "supply_status")  # a read on a unit A holds in remote
        await srv.settle(app)
        assert sim.remote
        # Ruling R76 (D5): its takeover check proved remote, so SYSTEM:REMOTE isn't
        # sent again (it would undo a Menu press made since the check).
        assert "SYSTEM:REMOTE" not in sim.received[mark:]
        assert "SYSTEM:LOCAL" not in sim.received[mark:]


async def test_a_refused_write_leaves_no_lease_and_no_remote(bench, session):
    build, _, sim = bench
    async with srv.running(build(), session) as app:
        await srv.settle(app)
        sim.panel_combine("SERIES")
        async with srv.connected(app, "legacy", session) as a:
            refused = await a.call_tool("supply_configure", CONFIGURE)
        assert refused.is_error and "series" in srv.text(refused)
        await srv.settle(app)
        assert app.leases.snapshot() == []
        assert not sim.remote


async def test_outputs_stay_on_after_the_hand_back(bench, session):
    build, _, sim = bench
    async with (
        srv.running(build(), session) as app,
        srv.connected(app, "legacy", session) as a,
    ):
        await ok(a, "supply_configure", CONFIGURE)
        plan = await ok(a, "supply_preview_output_on", {"channels": ["CH1"]})
        on = await ok(
            a,
            "supply_output_on",
            {
                "channels": plan["will_go_live"],
                "expect": plan["expect"],
                "timer_s": plan["timer_s"],
            },
        )
        assert on["approved_via"] == "prompt"
        await srv.settle(app)
        deadline = sim.channels["CH1"].timer_deadline
        assert deadline is not None and sim.remote
        assert sim.live() == {"CH1"}
        await ok(a, "bench_release", SUPPLY)
        await srv.settle(app)
        assert not sim.remote
        assert sim.live() == {"CH1"}
        assert sim.channels["CH1"].timer_deadline == deadline


async def take_back(app: App, a, sim) -> None:
    """A configures (held), then the user presses Menu and A configures again: the
    takeover check finds it, and the write is refused."""
    await ok(a, "supply_configure", CONFIGURE)
    await srv.settle(app)
    assert sim.remote
    sim.press_menu()
    refused = await a.call_tool("supply_configure", CONFIGURE)
    assert refused.is_error
    assert srv.text(refused).startswith(TAKEN_BACK), srv.text(refused)
    await srv.settle(app)


@pytest.fixture(params=[LAYOUT_2230, LAYOUT_2220], ids=["2230", "2220"])
async def panel(request, example_config, session):
    build, _, sim = bench_on(example_config, request.param)
    async with (
        srv.running(build(), session) as app,
        srv.connected(app, "legacy", session) as client,
    ):
        status = await ok(client, "supply_status")
        await srv.settle(app)
        assert all(c["live"] == "off" for c in status["channels"].values())
        assert not sim.remote
        yield app, client, sim


async def test_a_new_hold_does_not_confirm_an_earlier_off(panel, monkeypatch):
    app, client, sim = panel
    sim.panel_enable("CH1", True)
    sim.panel_press_output()
    state = app.workers["supply"].state
    with monkeypatch.context() as patch:
        patch.setattr(state, "remote", "held")
        patch.setattr(state, "remote_since", state.snapshot_at + 1)
        [unit] = (await ok(client, "bench_status"))["units"]
        expected = dict.fromkeys(sim.channels, "unknown") | PAIR_UNKNOWN
        assert unit["outputs"] == expected
        channels = unit["snapshot"]["channels"]
        assert {name: row["live"] for name, row in channels.items()} == expected
        assert daemon.busy_reasons(app, []) == [
            f"supply: {name} unknown" for name in (*sim.channels, *PAIR_UNKNOWN)
        ]


@pytest.mark.parametrize("output", PAIR_UNKNOWN)
async def test_an_unknown_combined_output_alone_blocks_a_drain(
    panel, monkeypatch, output
):
    app, _, sim = panel
    state = app.workers["supply"].state
    # Synthetic observation under a continuous hold. Every other row is off.
    snapshot = state.snapshot
    channels = snapshot["channels"] | {output: {"live": "unknown"}}
    mark = len(sim.received)
    with monkeypatch.context() as patch:
        patch.setattr(state, "remote", "held")
        patch.setattr(state, "remote_since", state.snapshot_at)
        patch.setattr(state, "snapshot", snapshot | {"channels": channels})
        answer = await daemon.idle_answer(app, drain=True)
        assert answer == {"idle": False, "reasons": [f"supply: {output} unknown"]}
        assert not app.draining
        assert sim.received[mark:] == []


async def test_idle_after_takeover_names_every_unknown_output(panel):
    app, client, sim = panel
    await take_back(app, client, sim)
    for name in sim.channels:
        sim.panel_enable(name, True)
    sim.panel_press_output()
    assert sim.live() == set(sim.channels)
    mark = len(sim.received)
    answer = await daemon.idle_answer(app, drain=True)
    assert not answer["idle"] and not app.draining
    assert answer["reasons"] == [
        f"supply: {name} unknown" for name in (*sim.channels, *PAIR_UNKNOWN)
    ]
    assert sim.received[mark:] == []


async def test_idle_keeps_on_read_after_takeover(panel):
    app, client, sim = panel
    await take_back(app, client, sim)
    sim.panel_enable("CH1", True)
    sim.panel_press_output()
    await ok(client, "supply_status")
    mark = len(sim.received)
    answer = await daemon.idle_answer(app, drain=False)
    assert not answer["idle"] and "supply: CH1 on" in answer["reasons"]
    assert sim.received[mark:] == []


async def test_idle_sees_a_panel_turn_on_after_status(panel):
    app, _, sim = panel
    sim.panel_enable("CH2", True)
    sim.panel_press_output()
    assert sim.live() == {"CH2"}
    answer = await daemon.idle_answer(app, drain=True)
    assert answer == {
        "idle": False,
        "reasons": ["supply: CH2 on", "supply: V1+V2 unknown", "supply: I1+I2 unknown"],
    }
    assert not app.draining and not sim.remote


async def test_idle_reads_each_output_before_draining(panel):
    app, _, sim = panel
    mark = len(sim.received)
    assert await daemon.idle_answer(app, drain=True) == {"idle": True}
    assert app.draining and not sim.remote
    assert sim.received[mark:].count("CHANNEL:OUTPUT?") == len(sim.channels)


async def test_idle_refreshes_unknown_combinations_after_a_panel_turn_off(panel):
    app, client, sim = panel
    sim.panel_enable("CH1", True)
    sim.panel_press_output()
    await ok(client, "supply_status")
    state = app.workers["supply"].state
    channels = state.snapshot["channels"]
    assert channels["CH1"]["live"] == "on"
    assert channels["V1+V2"]["live"] == channels["I1+I2"]["live"] == "unknown"
    sim.panel_press_output()
    mark = len(sim.received)
    assert await daemon.idle_answer(app, drain=True) == {"idle": True}
    assert app.draining and not sim.remote
    assert sim.received[mark:].count("CHANNEL:OUTPUT?") == len(sim.channels)
    channels = state.snapshot["channels"]
    assert {name: row["live"] for name, row in channels.items()} == dict.fromkeys(
        (*sim.channels, *PAIR_UNKNOWN), "off"
    )


async def test_idle_preserves_a_failed_voltage_check_on_a_member(panel):
    app, client, sim = panel
    sim.garble_next("MEASURE:VOLTAGE?")
    result = await ok(client, "bench_safe")
    outputs = result["units"]["supply"]["outputs"]
    assert outputs["CH1"] == outputs["V1+V2"] == outputs["I1+I2"] == "unknown"
    state = app.workers["supply"].state
    previous = state.snapshot
    mark = len(sim.received)
    answer = await daemon.idle_answer(app, drain=True)
    assert not answer["idle"] and not app.draining
    assert "supply: CH1 unknown" in answer["reasons"]
    assert state.snapshot is previous
    assert sim.received[mark:] == ["SYSTEM:ERROR?"]  # worker error collection only


async def test_idle_keeps_ch2_unverified_after_a_panel_uncombine(panel, monkeypatch):
    app, client, sim = panel
    sim.panel_combine("SERIES")
    reading = sim._reading

    def read(call, quantity, paired_measure=False):
        if sim.combine == "SERIES" and quantity == "volts" and call.args == ("ALL",):
            return ",".join("?" if name == "CH2" else "0" for name in sim.channels)
        return reading(call, quantity, paired_measure)

    monkeypatch.setattr(sim, "_reading", read)
    result = await ok(client, "bench_safe")
    outputs = result["units"]["supply"]["outputs"]
    assert outputs["CH2"] == outputs["V1+V2"] == "unknown"
    sim.panel_combine("NONE")
    answer = await daemon.idle_answer(app, drain=True)
    assert not answer["idle"] and not app.draining
    assert "supply: CH2 unknown" in answer["reasons"]
    await ok(client, "supply_status")
    assert await daemon.idle_answer(app, drain=True) == {"idle": True}


async def test_idle_refreshes_unread_states_after_a_settled_all_voltage_reply(panel):
    app, client, sim = panel
    sim.panel_combine("SERIES")
    query = SequenceContext.query

    def expire_after_ch1(ctx, entry, *args, **kwargs):
        reply = query(ctx, entry, *args, **kwargs)
        if entry == "measure.current":
            ctx.deadline = ctx.clock() - 1
        return reply

    with patch.object(SequenceContext, "query", expire_after_ch1):
        result = await ok(client, "bench_safe")
    error = result["units"]["supply"]["details"]["error"]
    assert "deadline passed before 'INSTRUMENT:SELECT CH2'" in error
    channels = app.workers["supply"].state.snapshot["channels"]
    assert channels["CH1"]["live"] == "off"
    for name in sim.channels:
        if name != "CH1":
            assert channels[name]["live"] == "unknown"

    sim.panel_combine("NONE")
    mark = len(sim.received)
    assert await daemon.idle_answer(app, drain=True) == {"idle": True}
    assert sim.received[mark:].count("CHANNEL:OUTPUT?") == len(sim.channels)
    assert all(channels[name]["volts"] == 0 for name in sim.channels)


@pytest.mark.parametrize("fault", ["unreadable", "failed"])
async def test_idle_cannot_reuse_off_after_a_failed_read(panel, fault):
    app, _, sim = panel
    if fault == "unreadable":
        sim.garble_next("CHANNEL:OUTPUT?")
    else:
        sim.error_on_next("*CLS", -200, "Execution error")
    answer = await daemon.idle_answer(app, drain=True)
    assert not answer["idle"] and not app.draining
    assert "supply: CH1 unknown" in answer["reasons"]


async def test_bench_status_shows_every_output_unknown_during_takeover(panel):
    app, client, sim = panel
    await take_back(app, client, sim)
    sim.panel_enable("CH1", True)
    sim.panel_press_output()
    expected = dict.fromkeys(sim.channels, "unknown") | PAIR_UNKNOWN
    # Before a fresh read, both combined rows were last read off.
    cached = app.workers["supply"].state.snapshot["channels"]
    assert cached["V1+V2"]["live"] == cached["I1+I2"]["live"] == "off"
    mark = len(sim.received)
    [unit] = (await ok(client, "bench_status"))["units"]
    assert sim.received[mark:] == []
    assert unit["outputs"] == expected
    channels = unit["snapshot"]["channels"]
    assert {name: row["live"] for name, row in channels.items()} == expected
    status = await ok(client, "supply_status")
    assert status["channels"]["CH1"]["live"] == "on"
    mark = len(sim.received)
    [unit] = (await ok(client, "bench_status"))["units"]
    assert sim.received[mark:] == []
    assert unit["remote"] == "taken_back"
    assert unit["outputs"] == expected
    assert all(c["live"] == "unknown" for c in unit["snapshot"]["channels"].values())


async def test_bench_status_dates_the_last_reading_after_hand_back(panel):
    _, client, sim = panel
    sim.panel_enable("CH1", True)
    sim.panel_press_output()
    status = await ok(client, "supply_status")
    sim.panel_enable("CH2", True)
    assert "CH2" in sim.live()
    mark = len(sim.received)
    result = await client.call_tool("bench_status", {})
    assert not result.is_error, srv.text(result)
    assert sim.received[mark:] == []
    for report in (result.structured_content, json.loads(srv.text(result))):
        [unit] = report["units"]
        assert unit["remote"] == "local"
        assert unit["observed_at"] == status["observed_at"]
        assert unit["panel_handed_back_since_read"] is True
        assert unit["outputs"] == (
            dict.fromkeys(sim.channels, "off") | {"CH1": "on"} | PAIR_UNKNOWN
        )
        assert unit["found_on"] == unit["no_timer"] == ["CH1"]


@pytest.mark.parametrize("takeover", [False, True], ids=["hand-back", "takeover"])
async def test_supply_status_reads_outputs_after_panel_access(panel, takeover):
    app, client, sim = panel
    if takeover:
        await take_back(app, client, sim)
    sim.panel_enable("CH1", True)
    sim.panel_press_output()
    mark = len(sim.received)
    status = await ok(client, "supply_status")
    assert sim.received[mark:].count("CHANNEL:OUTPUT?") == len(sim.channels)
    assert status["channels"]["CH1"]["live"] == "on"
    sim.garble_next("CHANNEL:OUTPUT?")
    status = await ok(client, "supply_status")
    assert status["channels"]["CH1"]["live"] == "unknown"


async def test_takeover_ends_leases_and_grants_and_refuses_reserve(bench, session):
    build, _, sim = bench
    async with srv.running(build(), session) as app:
        await srv.settle(app)
        async with srv.connected(app, "legacy", session) as a:
            await ok(a, "supply_configure", CONFIGURE)
            app.arming.grant(
                session.token,
                session.label,
                {"supply": {"CH1": ChannelLimit(volts=2.0, amps=0.2)}},
                10,
                {"supply": app.workers["supply"].state.generation},
            )
            assert len(app.arming.snapshot()) == 1
            await take_back(app, a, sim)
            assert not sim.remote
            assert app.leases.snapshot() == []
            assert app.arming.snapshot() == []
            refused = await a.call_tool("bench_reserve", RESERVE)
            assert refused.is_error and "bench_reclaim" in srv.text(refused)
            assert app.leases.snapshot() == []
            log = await ok(a, "bench_log", {"limit": 200})
        [event] = [r for r in log["records"] if r["type"] == "taken_back"]
        assert event["unit"] == "supply"
        [ended] = event["detail"]["ended"]
        assert ended["holder_id"] == session.public_id
        assert session.token not in str(event)
        [notice] = [
            n for n in app.workers["supply"].state.notices if n.startswith(TAKEN_BACK)
        ]
        assert session.public_id in notice and "bench_reclaim" in notice


async def test_taken_back_lasts_across_a_restart(bench, session):
    build, _, sim = bench
    async with (
        srv.running(build(), session) as app,
        srv.connected(app, "legacy", session) as a,
    ):
        await take_back(app, a, sim)
    async with srv.running(build(), session) as app:
        await srv.settle(app)
        assert app.leases.taken_back("supply") is not None
        async with srv.connected(app, "legacy", session) as a:
            refused = await a.call_tool("supply_configure", CONFIGURE)
            assert refused.is_error
            assert srv.text(refused).startswith(TAKEN_BACK)
            await ok(a, "supply_status")
        await srv.settle(app)
        assert not sim.remote
        notices = app.workers["supply"].state.notices
        assert any(
            n.startswith(TAKEN_BACK) and "before this start" in n for n in notices
        )


async def test_clean_restart_while_held_is_no_takeover(bench, session):
    """Review Focus 9: a clean stop hands the panel back whoever holds it, so the
    next start finds local mode, not a takeover, and A's lease still stands."""
    build, _, sim = bench
    app = build()
    await app.start()
    await srv.open_connection(app, session)
    async with srv.connected(app, "legacy", session) as a:
        await ok(a, "supply_configure", CONFIGURE)
    await srv.settle(app)
    assert sim.remote
    assert await app.stop(5)
    await joined(app)
    assert not sim.remote
    async with srv.running(build(), session) as again:
        await srv.settle(again)
        assert not sim.remote  # start-up leaves local
        [lease] = again.leases.snapshot()
        assert lease["holder_id"] == session.public_id
        async with srv.connected(again, "legacy", session) as a:
            await ok(a, "supply_configure", CONFIGURE)
        await srv.settle(again)
        assert sim.remote
        assert again.leases.taken_back("supply") is None


# An unusable lease file (backlog 3; final review F14)


@pytest.mark.parametrize(
    "content",
    [b"{not json", b'{"version": 3, "leases": {}}', None],
    ids=["corrupt", "unknown version", "unreadable"],
)
async def test_an_unusable_lease_file_takes_every_unit_back(
    bench, session, example_config, content
):
    """A lease file set aside at start-up may have held a takeover, now lost. So
    every unit in the bench file is taken back, recorded as at a takeover (the
    leases, the audit log) with a standing notice saying why: writes need
    bench_reclaim, as after any takeover, and start-up only read (F13). It lasts
    across a restart, until the user approves bench_reclaim. Its refusals
    (supply_configure, bench_reserve, bench_arm) give that reason, never the panel,
    with the same next step (backlog 3's review, Minor 2)."""
    build, _, sim = bench
    path = example_config.state_dir / LEASES_FILE
    if content is None:
        path.mkdir()  # reading it fails
    else:
        path.write_bytes(content)
    sim.panel_set_vlimit("CH1", 10.5, False)
    async with (
        srv.running(build(), session) as app,
        srv.connected(app, "legacy", session) as a,
    ):
        await srv.settle(app)
        assert (example_config.state_dir / f"{LEASES_FILE}.bad").exists()
        assert app.leases.taken_back("supply")["detail"] == UNUSABLE_FILE
        [notice] = [
            n
            for n in app.workers["supply"].state.notices
            if n.startswith(TREATED_AS_TAKEN_BACK)
        ]
        assert UNUSABLE_FILE in notice
        assert not [m for m in sim.received if m.startswith("VOLTAGE:LIMIT ")]
        assert sim.channels["CH1"].vlimit_on is False
        mark = len(sim.received)
        refused = await a.call_tool("supply_configure", CONFIGURE)
        assert refused.is_error
        assert srv.text(refused).startswith(TREATED_AS_TAKEN_BACK)
        reserved = await a.call_tool("bench_reserve", RESERVE)
        armed = await a.call_tool("bench_arm", ARM)
        for result in (refused, reserved, armed):
            text = srv.text(result)
            assert result.is_error and UNUSABLE_FILE_CAUSE in text, text
            assert "bench_reclaim" in text, text
            assert "panel" not in text and "power switch" not in text, text
        await srv.settle(app)
        assert sim.received[mark:] == []
        assert app.leases.snapshot() == [] and app.arming.snapshot() == []
        status = await ok(a, "bench_status")
        [unit] = [u for u in status["units"] if u["name"] == "supply"]
        assert unit["remote"] == "taken_back"
        log = await ok(a, "bench_log", {"limit": 200})
        [event] = [r for r in log["records"] if r["type"] == "taken_back"]
        assert (event["unit"], event["detail"]["detail"]) == ("supply", UNUSABLE_FILE)
        since = app.leases.taken_back("supply")["since_epoch"]
    async with srv.running(build(), session) as app:
        await srv.settle(app)
        assert app.leases.set_aside is None  # the file the takeover saved
        assert app.leases.taken_back("supply") == {
            "since_epoch": since,
            "detail": UNUSABLE_FILE,
        }
        worker = app.workers["supply"]
        assert [n for n in worker.state.notices if UNUSABLE_FILE in n]
        async with srv.connected(app, "legacy", session) as a:
            result = await ok(a, "bench_reclaim", SUPPLY)
            assert result["reclaimed"] == ["supply"]
            assert not [n for n in worker.state.notices if UNUSABLE_FILE in n]
            await ok(a, "supply_configure", CONFIGURE)
        await srv.settle(app)
        assert sim.channels["CH1"].vlimit_on is True
        assert sim.remote


async def test_bench_safe_follows_the_hold(bench, session):
    build, _, sim = bench
    async with srv.running(build(), session) as app:
        await srv.settle(app)
        async with srv.connected(app, "legacy", session) as a:
            # Nothing held: it ends in local.
            result = await ok(a, "bench_safe")
            await srv.settle(app)
            assert result["all_off"] and not sim.remote
            # While A holds it in remote: it turns off and leaves it A's.
            await ok(a, "supply_configure", CONFIGURE)
            await srv.settle(app)
            assert sim.remote
            result = await ok(a, "bench_safe")
            await srv.settle(app)
            assert result["all_off"] and sim.remote
            # After a takeover: it turns off and returns to local.
            sim.press_menu()
            result = await ok(a, "bench_safe")
            await srv.settle(app)
            assert result["all_off"] and not sim.remote
            assert app.leases.taken_back("supply") is not None


# Fix round 1 (ruling R73)


async def turn_on_armed(a) -> dict:
    """bench_armed_call supply_output_on for CH1, from the preview."""
    plan = await ok(a, "supply_preview_output_on", {"channels": ["CH1"]})
    return await ok(
        a,
        "bench_armed_call",
        {
            "tool": "supply_output_on",
            "arguments": {
                "channels": plan["will_go_live"],
                "expect": plan["expect"],
                "timer_s": 600,
            },
        },
    )


async def test_the_users_stop_mid_body_ends_the_grant(bench, session):
    """C1, the reviewer's reproduction: A is armed, CH1 is live and held; the user
    presses Menu, then Output, while A's configure is mid-body (just before its
    VOLTAGE setting). The takeover is recorded: A's lease and grant end, the armed
    output_on is refused, and so is the prompted one, as taken back."""
    build, _, sim = bench
    async with (
        srv.running(build(), session) as app,
        srv.connected(app, "legacy", session) as a,
    ):
        await ok(a, "bench_arm", ARM)
        await ok(a, "supply_configure", CONFIGURE)
        on = await turn_on_armed(a)
        assert on["result"]["approved_via"] == "arming"
        await srv.settle(app)
        assert sim.live() == {"CH1"} and sim.remote
        original = sim.handle
        stopped = []

        def handle(message: bytes) -> None:
            if not stopped and message.startswith(b"VOLTAGE "):
                stopped.append(message)
                sim.press_menu()
                sim.panel_press_output()  # How We Work: "Menu first, then Output"
            original(message)

        with patch.object(sim, "handle", handle):
            mid = await a.call_tool(
                "supply_configure", {"channels": {"CH2": {"volts": 2.0}}}
            )
        assert stopped and mid.is_error
        await srv.settle(app)
        assert app.leases.taken_back("supply") is not None
        assert app.arming.snapshot() == []
        assert app.leases.snapshot() == []
        assert sim.live() == set() and not sim.remote
        armed = await a.call_tool(
            "bench_armed_call",
            {
                "tool": "supply_output_on",
                "arguments": {
                    "channels": ["CH1"],
                    "expect": {"CH1": {"volts": 1.0, "amps": 0.2}},
                    "timer_s": 600,
                },
            },
        )
        assert armed.is_error  # the takeover ended the grant
        prompted = await a.call_tool(
            "supply_output_on",
            {
                "channels": ["CH1"],
                "expect": {"CH1": {"volts": 1.0, "amps": 0.2}},
                "timer_s": 600,
            },
        )
        assert prompted.is_error
        assert srv.text(prompted).startswith(TAKEN_BACK)
        await srv.settle(app)
        assert sim.live() == set() and not sim.remote


class MenuAfter(Sim2230):
    """The user presses Menu just after the 2230 has handled the ``count``-th
    message from now that starts with ``prefix`` (``menu_after``)."""

    menu_after: tuple[bytes, int] | None = None

    def handle(self, message: bytes) -> None:
        super().handle(message)
        if self.menu_after is not None and message.startswith(self.menu_after[0]):
            prefix, count = self.menu_after
            self.menu_after = (prefix, count - 1) if count > 1 else None
            if count == 1:
                self.press_menu()


async def test_menu_after_a_passing_takeover_check_refuses_an_armed_call(
    example_config, session
):
    """Ruling R76 (D5), the final review's interleaving (F3): A holds the unit in
    remote and is armed; the user presses Menu after the takeover check has passed
    (its second SYSTEM:ERROR?) and before the next command. Nothing takes remote back
    (no SYSTEM:REMOTE), so the remote proof (*CLS) fails: the takeover is recorded,
    the armed output_on is refused as taken back, and nothing goes live."""
    clock = FakeClock()
    sim = MenuAfter(loads={"CH1": 10.0}, clock=clock.monotonic)
    app = App(
        example_config,
        simulate=True,
        sims={"supply": sim},
        wall=clock.wall,
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
        hand_back_poll_s=None,
    )
    async with (
        srv.running(app, session),
        srv.connected(app, "legacy", session) as a,
    ):
        await ok(a, "supply_configure", CONFIGURE)
        await ok(a, "bench_arm", ARM)
        await srv.settle(app)
        assert sim.remote and app.workers["supply"].state.remote == "held"
        mark = len(sim.received)
        sim.menu_after = (b"SYSTEM:ERROR?", 2)  # the takeover check's verdict
        armed = await a.call_tool(
            "bench_armed_call",
            {
                "tool": "supply_output_on",
                "arguments": {
                    "channels": ["CH1"],
                    "expect": {"CH1": {"volts": 1.0, "amps": 0.2}},
                    "timer_s": 120,
                },
            },
        )
        await srv.settle(app)
        sent = sim.received[mark:]
        assert sim.menu_after is None, sent  # Menu was pressed
        assert sent[:3] == ["SYSTEM:ERROR?", "INSTRUMENT:SELECT CH1", "SYSTEM:ERROR?"]
        assert armed.is_error, (armed.structured_content, sim.live())
        assert srv.text(armed).startswith(TAKEN_BACK), srv.text(armed)
        assert sim.live() == set() and not sim.master
        assert "SYSTEM:REMOTE" not in sent
        assert app.leases.taken_back("supply") is not None
        assert app.arming.snapshot() == []
        assert not sim.remote


@pytest.mark.parametrize("layout", [LAYOUT_2230, LAYOUT_2220], ids=["2230", "2220"])
@pytest.mark.parametrize(
    "menu_at", [b"INSTRUMENT:COMBINE?", b"*CLS"], ids=["the mode read", "the proof"]
)
@pytest.mark.parametrize("tool", ["bench_safe", "supply_output_off"])
async def test_menu_during_a_turn_offs_framing_doesnt_stop_it(
    example_config, session, tool, menu_at, layout
):
    """Backlog 4 (the re-review's Opus N3 and Sol 2): A holds the unit in remote,
    armed, with CH1 on. The user presses Menu while the turn-off's mode read or
    *CLS is on its way, after its takeover check passed, so its remote proof fails:
    a takeover. The first call still turns CH1 off: it enters remote once more,
    turns off, verifies (CH1 below OFF_VOLTS) and returns to local, and says so.
    The takeover is recorded with its notice, A's lease and grant end, and the next
    unmarked write is refused as taken back."""
    build, _, sim = bench_on(example_config, layout)
    async with (
        srv.running(build(), session) as app,
        srv.connected(app, "legacy", session) as a,
    ):
        await ok(a, "supply_configure", CONFIGURE)
        await ok(a, "bench_arm", ARM)
        await turn_on_armed(a)
        await srv.settle(app)
        assert sim.live() == {"CH1"} and sim.remote
        assert app.workers["supply"].state.remote == "held"
        original = sim.handle
        pressed = []

        def handle(message: bytes) -> None:
            if not pressed and message.strip() == menu_at:
                pressed.append(message)
                sim.press_menu()
            original(message)

        mark = len(sim.received)
        with patch.object(sim, "handle", handle):
            result = await ok(a, tool)
        await srv.settle(app)
        assert pressed
        if tool == "bench_safe":
            assert result["all_off"], result
            outputs = result["units"]["supply"]["outputs"]
            notes = result["units"]["supply"]["notes"]
        else:
            outputs, notes = result["outputs"], result["notes"]
        assert outputs == dict.fromkeys((*layout.channels, "V1+V2", "I1+I2"), "off"), (
            result
        )
        assert any("entered remote mode once more" in n for n in notes), notes
        assert sim.live() == set() and not sim.master
        assert sim.measured("CH1")[0] < 0.1  # OFF_VOLTS
        assert sim.received[mark:].count("SYSTEM:REMOTE") == 1
        assert sim.received[mark:][-2:] == ["SYSTEM:LOCAL", "SYSTEM:ERROR?"]
        assert not sim.remote
        worker = app.workers["supply"]
        assert worker.state.remote == "local"
        assert app.leases.taken_back("supply") is not None
        assert any(n.startswith(TAKEN_BACK) for n in worker.state.notices)
        assert app.leases.snapshot() == [] and app.arming.snapshot() == []
        mark = len(sim.received)
        refused = await a.call_tool("supply_configure", CONFIGURE)
        assert refused.is_error
        assert srv.text(refused).startswith(TAKEN_BACK), srv.text(refused)
        await srv.settle(app)
        assert sim.received[mark:] == []


async def test_a_lost_reply_in_bench_safe_on_a_held_unit_still_turns_off(
    bench, session
):
    """Ruling R76 (D3), the final review's C2: A holds the unit in remote with CH1 on
    (an armed output_on). bench_safe's first query, its takeover check's drain,
    loses its reply. The same bench_safe escalates once to the emergency route
    (clear, identify, OUTPUT OFF, verify): every output off, the unit healthy, and
    the escalation in its report."""
    build, _, sim = bench
    async with (
        srv.running(build(), session) as app,
        srv.connected(app, "legacy", session) as a,
    ):
        await ok(a, "supply_configure", CONFIGURE)
        await ok(a, "bench_arm", ARM)
        await turn_on_armed(a)
        await srv.settle(app)
        assert sim.live() == {"CH1"} and sim.remote
        mark = len(sim.received)
        sim.ignore_next("SYSTEM:ERROR?")
        result = await ok(a, "bench_safe")
        await srv.settle(app)
        sent = sim.received[mark:]
        assert result["all_off"], result
        assert sim.live() == set() and not sim.master
        assert sent[0] == "SYSTEM:ERROR?" and "OUTPUT OFF" in sent
        assert [live for _, live in sim.clear_log] == [frozenset({"CH1"})]
        notes = result["units"]["supply"]["notes"]
        assert any("escalated once to its emergency route" in n for n in notes), notes
        assert app.workers["supply"].state.health == "ok"


@pytest.mark.parametrize("layout", [LAYOUT_2230, LAYOUT_2220], ids=["2230", "2220"])
async def test_draining_turn_off_names_the_working_stop(
    example_config, session, layout
):
    build, _, sim = bench_on(example_config, layout)
    async with (
        srv.running(build(), session) as app,
        srv.connected(app, "legacy", session) as client,
    ):
        await srv.settle(app)
        assert (await daemon.idle_answer(app, drain=True))["idle"]
        sim.panel_enable("CH1", True)
        sim.panel_press_output()
        refused = await client.call_tool("supply_output_off", {})
        assert refused.is_error and sim.live() == {"CH1"}
        safe = await ok(client, "bench_safe")
        assert safe["all_off"] and not sim.live()
        assert "restarting" in srv.text(refused)
        assert (
            "Try bench_safe to stop all switchable outputs. Check that they read off"
            in srv.text(refused)
        )


@pytest.mark.parametrize("layout", [LAYOUT_2230, LAYOUT_2220], ids=["2230", "2220"])
async def test_off_read_before_local_doesnt_license_a_clear_after_it(
    example_config, session, layout
):
    """Final review F5 (Sol's C4; the merge's probe c4, ``takenback``): on a unit the
    user took back, with CH1 enabled, supply_output_off reads every output off and
    returns to local. At the SYSTEM:LOCAL, the user selects SERIES at the panel and
    presses Output, and the worker's next SYSTEM:ERROR? is lost. The off reading was
    this framing's, and the panel has been the user's since: recovery quarantines,
    and never clears with CH1 live. On each layout (mutant L's groups)."""
    build, _, sim = bench_on(example_config, layout)
    async with (
        srv.running(build(), session) as app,
        srv.connected(app, "legacy", session) as a,
    ):
        enabled = {"channels": {"CH1": {"volts": 1.0, "amps": 0.2, "enabled": True}}}
        await ok(a, "supply_configure", enabled)
        await srv.settle(app)
        sim.press_menu()
        await ok(a, "supply_status")  # the takeover check finds it
        assert app.leases.taken_back("supply") is not None
        mark = len(sim.received)
        held = sim.hold_next("SYSTEM:LOCAL")
        results: dict = {}
        try:
            async with anyio.create_task_group() as tg:
                tg.start_soon(
                    srv.call_as, session, a, "supply_output_off", {}, results, "off"
                )
                await srv.wait_for(lambda: "SYSTEM:LOCAL" in sim.received[mark:])
                sim.panel_combine("SERIES")
                sim.panel_press_output()  # CH1 enabled: live, in SERIES
                assert "CH1" in sim.live()
                sim.ignore_next("SYSTEM:ERROR?")
                held.set()
        finally:
            held.set()
        await srv.settle(app)
        off = results["off"]
        assert not off.is_error, srv.text(off)
        assert off.structured_content["outputs"]["CH1"] == "off"  # as it read them
        assert sim.clear_log == []
        assert sim.received[mark:][-2:] == ["SYSTEM:LOCAL", "SYSTEM:ERROR?"]
        assert "CH1" in sim.live()
        assert app.workers["supply"].state.health == "quarantined"


class LeasesLockHeld:
    """Another thread holds the leases' lock (as a save that hangs on the disk would)
    until ``release``."""

    def __init__(self, app: App) -> None:
        self._lock = app.leases._lock
        self._taken = threading.Event()
        self._release = threading.Event()
        self._thread = threading.Thread(target=self._hold)

    def _hold(self) -> None:
        with self._lock:
            self._taken.set()
            self._release.wait(JOIN_S)

    async def __aenter__(self) -> Self:
        self._thread.start()
        assert await anyio.to_thread.run_sync(self._taken.wait, JOIN_S)
        return self

    async def release(self) -> None:
        self._release.set()
        await anyio.to_thread.run_sync(self._thread.join, JOIN_S)

    async def __aexit__(self, *exc) -> None:
        await self.release()


@pytest.mark.parametrize("menu", [False, True])
async def test_bench_safe_completes_while_the_leases_lock_is_held(bench, session, menu):
    """M1: bench_safe never waits on the leases' lock. Unable to tell who holds the
    unit, it hands the panel back (the safe direction). A takeover it finds is
    recorded once the lock is free again."""
    build, _, sim = bench
    async with (
        srv.running(build(), session) as app,
        srv.connected(app, "legacy", session) as a,
    ):
        await ok(a, "supply_configure", CONFIGURE)
        await srv.settle(app)
        sim.panel_enable("CH1", True)
        sim.panel_press_output()
        assert sim.live() == {"CH1"} and sim.remote
        if menu:
            sim.press_menu()
        async with LeasesLockHeld(app) as held:
            with anyio.fail_after(JOIN_S):
                result = await ok(a, "bench_safe")
            assert result["all_off"]
            assert sim.live() == set() and not sim.remote
            await held.release()
        await srv.settle(app)
        assert (app.leases.taken_back("supply") is not None) is menu


# Fix round 2 (ruling R74)


async def test_bench_safe_answers_with_the_idle_poll_on_and_the_lock_busy(
    example_config, session
):
    """M1, the re-review's probe: the idle poll on (as in production, only shorter),
    a held unit, and another thread holding the leases' lock. The worker's own hold
    lookups wait at most HOLD_LOOKUP_S, and a busy lock skips the hand-back for this
    round, so nothing is handed back on a guess; bench_safe answers well under a
    second."""
    clock = FakeClock()
    sim = srv.sim_on(clock)
    app = App(
        example_config,
        simulate=True,
        sims={"supply": sim},
        wall=clock.wall,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        hand_back_poll_s=0.05,
    )
    async with (
        srv.running(app, session),
        srv.connected(app, "legacy", session) as a,
    ):
        await ok(a, "supply_configure", CONFIGURE)
        await srv.settle(app)
        assert sim.remote
        mark = len(sim.received)
        async with LeasesLockHeld(app) as held:
            await anyio.sleep(0.5)  # ten idle polls with the lock busy
            assert sim.received[mark:] == []  # no hand-back on a guess
            assert sim.remote and app.workers["supply"].state.remote == "held"
            started = anyio.current_time()
            with anyio.fail_after(JOIN_S):
                result = await ok(a, "bench_safe")
            elapsed = anyio.current_time() - started
            assert result["all_off"]
            assert elapsed < 0.6, f"bench_safe took {elapsed:.2f} s"
            await held.release()
        await srv.settle(app)
