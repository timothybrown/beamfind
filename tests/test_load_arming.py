"""Turning a load's input on under a grant: bench_armed_call runs it with no prompt, so
the grant, its time and what the user was shown must bound it.

The source is 5 V, and the grant is 6 V and 0.2 A for ten minutes.
"""

from dataclasses import replace
from math import inf
from unittest.mock import patch

import pytest

from beamfind.config import ChannelLimit
from beamfind.transports.base import TransportError
from tests.instruments.test_owon_oel import ADAPTER
from tests.load.conformance import load_rig
from tests.test_bench_tools import CH1_GRANT, on_args
from tests.test_server import FIXTURE, text

pytestmark = pytest.mark.anyio

GRANT = {"INPUT": {"volts": 6.0, "amps": 0.2}}


@pytest.fixture
async def load(tmp_path):
    async with load_rig(ADAPTER, tmp_path) as rig:
        ADAPTER.set_source(rig.sim, 5, 0.2)
        yield rig


async def arm(r, notes):
    return await r.tool(
        "bench_arm", envelope={"load": GRANT}, minutes=10.0, label="test", notes=notes
    )


async def armed(r, call):
    return await r.tool("bench_armed_call", tool="load_input_on", arguments=call)


@pytest.mark.parametrize("earlier", [True, False])
async def test_arming_a_load_with_a_none_limit_waits_for_its_identification(
    load, earlier
):
    if earlier:
        await load.arm()
    notes = load.driver.grant_notes({"INPUT": ChannelLimit(**GRANT["INPUT"])})
    with patch.object(load.driver, "row", None):
        refused = await arm(load, notes)
    assert refused.is_error and "load_status" in text(refused)
    assert ("earlier grant still stands" in text(refused)) == earlier
    assert (load.app.arming.active(load.session.token) is not None) == earlier


async def test_an_armed_input_on_that_its_preview_proposes_runs(load):
    # A grant with no time limit leaves the preview its own timer.
    unlimited = ChannelLimit(**GRANT["INPUT"]), inf
    with patch.object(load.driver, "_session_grant", return_value=unlimited):
        assert (await load.arguments())["timer_s"] == 600
    await load.arm(6.0, 0.2)
    more = {"max_watts": 1.2, "change_to": 0.199}
    call = await load.arguments(max_volts=30, max_amps=2, **more)
    assert (call["max_volts"], call["max_amps"]) == (6, 0.2)
    result = await armed(load, call)
    assert not result.is_error, text(result)
    [op] = load.app.journal.operations()
    assert (op["route"], op["status"]) == ("arming", "done") and load.sim.input_on
    # The cover it leaves lasts no longer than the grant.
    load.app.arming.revoke_session(load.session.token)
    refused = await load.tool("load_configure", setpoint=0.05)
    assert refused.is_error and "the grant behind the turn-on has ended" in text(
        refused
    )


async def _user_turns_it_off_at_the_panel(r, call):
    assert not (await armed(r, call)).is_error
    ADAPTER.take_panel(r.sim)
    ADAPTER.on_off(r.sim)
    assert not (await r.tool("load_input_off")).is_error
    assert not (await r.tool("bench_reclaim", instruments=["load"])).is_error


@pytest.mark.parametrize(
    "asked, before, says",
    [
        ({"max_amps": 0.25}, None, "above the grant's 0.2 A"),
        ({"timer_s": 700}, None, "would outlive the grant"),
        ({"timer_s": "none"}, None, "never allowed under an arming grant"),
        ({"timer_s": 60}, _user_turns_it_off_at_the_panel, "no arming grant in force"),
    ],
    ids=["amps", "time", "no timer", "after a takeover"],
)
async def test_an_armed_input_on_beyond_its_grant_is_refused(load, asked, before, says):
    call = await load.arguments(**asked)
    await load.arm(6.0, 0.2)
    if before is not None:
        await before(load, call)
    load.mark()
    refused = await armed(load, call)
    assert refused.is_error and says in text(refused), text(refused)
    assert ADAPTER.on not in load.sent and not load.sim.input_on


async def _found_switched_off(r):
    ADAPTER.switch_off(r.sim)
    with pytest.raises(TransportError):
        await r.read()


async def _set_aside(r):
    ADAPTER.lose_reply(r.sim)
    with pytest.raises(TransportError):
        await r.read()


async def _found_switched_off_then_set_aside(r):
    await _found_switched_off(r)
    ADAPTER.switch_on(r.sim)
    r.clock.sleep(5)
    await _set_aside(r)


async def _found_switched_off_after_it_expired(r):
    r.clock.sleep(601)
    await _found_switched_off(r)


@pytest.mark.parametrize(
    "lose, says",
    [
        (
            _found_switched_off,
            "the approval ended because the load couldn't be reached)",
        ),
        (
            _set_aside,
            (
                "the approval ended because the load was set aside after a fault; if it"
                " still is, run bench_safe before arming again)"
            ),
        ),
        (
            _found_switched_off_then_set_aside,
            "the approval ended because the load couldn't be reached)",
        ),
        (_found_switched_off_after_it_expired, "or it expired"),
    ],
    ids=["absent", "set aside", "set aside later", "expired first"],
)
async def test_a_grant_ends_for_the_supply_too_once_its_load_is_lost(
    tmp_path, lose, says
):
    adapter = replace(ADAPTER, bench=FIXTURE.read_text() + ADAPTER.bench)
    async with load_rig(adapter, tmp_path) as r:
        channels = {"CH1": {"volts": 5.0, "amps": 0.2}}
        assert not (await r.tool("supply_configure", channels=channels)).is_error
        notes = r.driver.grant_notes({"INPUT": ChannelLimit(**GRANT["INPUT"])})
        both = {"envelope": CH1_GRANT | {"load": GRANT}, "notes": notes}
        for session, grant in (
            (r.session, both | {"minutes": 10.0}),
            (r.other, {"envelope": CH1_GRANT, "minutes": 30.0}),
        ):
            granted = await r.tool("bench_arm", session, label="test", **grant)
            assert not granted.is_error, text(granted)

        await lose(r)
        call = on_args() | {"timer_s": 60}
        refused = await r.tool(
            "bench_armed_call", tool="supply_output_on", arguments=call
        )
        assert "OUTPUT ON" not in r.app.sims["supply"].received
        assert refused.is_error and "bench_arm" in text(refused)
        assert says in text(refused)
        # A grant that doesn't cover the load stands.
        assert r.app.arming.active(r.other.token) is not None


@pytest.mark.parametrize(
    "reply, says",
    [
        (ADAPTER.trip_reply, "The load shut itself off for high current."),
        (ADAPTER.unread_flag, "couldn't read whether the load had shut itself off"),
    ],
    ids=["set", "unreadable"],
)
async def test_an_armed_input_on_is_refused_while_a_trip_is_latched(load, reply, says):
    # From before the trip: the preview gives no call by now.
    call = await load.arguments(timer_s=60)
    load.tap.answers[ADAPTER.measure] = [reply]
    await load.arm(6.0, 0.2)
    refused = await armed(load, call)
    assert ADAPTER.on not in load.sent
    assert refused.is_error and says in text(refused), text(refused)
    assert not load.app.journal.operations()


@pytest.mark.parametrize(
    "limit, watts",
    [
        (None, ""),
        (1, " The bench limit is 1 W now, so that applies."),
    ],
)
async def test_bench_arm_needs_the_loads_notes_from_its_preview_and_they_show_the_watts(
    load, limit, watts
):
    if limit is not None:
        await load.tool("load_limits_lower", limits={"INPUT": {"watts": limit}})
    notes = (await load.preview(grant=GRANT))["grant_notes"]
    assert notes[1] == (
        f"load: approved shutoff settings go up to 0.2 A, 6 V and 1.2 W.{watts}"
    )
    assert notes[-1] == (
        "load: INPUT can stay on past its timer if Beamfind fails, the computer sleeps or"
        " USB disconnects."
    )
    refused = await arm(load, notes[1:])
    assert refused.is_error and all(note in text(refused) for note in notes)
    granted = await arm(load, notes)
    assert not granted.is_error, text(granted)
