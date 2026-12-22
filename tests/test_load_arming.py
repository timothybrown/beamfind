"""Turning a load's input on under a grant: bench_armed_call runs it with no prompt, so
the grant, its time and what the user was shown must bound it.

The source is 5 V, and the grant is 6 V and 0.2 A for ten minutes.
"""

from unittest.mock import patch

import pytest

from beamfind.config import ChannelLimit
from tests.instruments.test_owon_oel import ADAPTER
from tests.load.conformance import load_rig
from tests.test_server import text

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
    await load.arm(6.0, 0.2)
    call = await load.arguments(max_volts=30, max_amps=2)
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


@pytest.mark.parametrize(
    "reply, says",
    [
        (ADAPTER.trip_reply, "A grant doesn't cover it"),
        (ADAPTER.unread_flag, "A grant doesn't cover it"),
    ],
    ids=["set", "unreadable"],
)
async def test_an_armed_input_on_is_refused_while_a_trip_is_latched(load, reply, says):
    call = await load.arguments()
    await load.arm(6.0, 0.2)
    load.tap.answers[ADAPTER.measure] = [reply]
    refused = await armed(load, call)
    assert refused.is_error and says in text(refused), text(refused)
    assert ADAPTER.on not in load.sent and not load.app.journal.operations()


@pytest.mark.parametrize(
    "limit, watts",
    [
        (None, ""),
        (1, " The bench limit of 1 W is lower and applies."),
    ],
)
async def test_bench_arm_needs_the_loads_notes_from_its_preview_and_they_show_the_watts(
    load, limit, watts
):
    if limit is not None:
        await load.tool("load_limits_lower", limits={"INPUT": {"watts": limit}})
    notes = (await load.preview(grant=GRANT))["grant_notes"]
    assert notes[0] == (
        "load INPUT up to 6 V and 0.2 A, so at most 1.2 W. It covers every mode. In"
        " constant voltage (cv) and constant resistance (cr) any setpoint is allowed,"
        f" and only the load's own trips limit the current.{watts}"
    )
    assert notes[1] == (
        "load: each armed input-on's timer is due by the grant's end. It can act only"
        " while Beamfind is running, the computer is awake and the USB link is up."
    )
    refused = await arm(load, notes[1:])
    assert refused.is_error and notes[0] in text(refused)
    granted = await arm(load, notes)
    assert not granted.is_error, text(granted)
