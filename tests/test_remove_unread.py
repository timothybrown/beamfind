"""An instrument that can't be read is removed on what's known of its outputs, which the
user sees in the prompt, and doesn't hold up the restart."""

import asyncio
import re
import time
from unittest.mock import Mock

import pytest

from beamfind import daemon, setup_tools
from beamfind.instruments.base import ToolError
from beamfind.workers import Health, Refused
from tests.test_restart_absent import (
    Bench,
    a_timer,
    read_on,
    turned_off,
)
from tests.test_server import WAIT_S, new_session, open_connection, text
from tests.test_setup_tools import bench_edits, edit, edited, table, turn_on_ch1
from tests.test_setup_tools_serial import the_rename_fails

pytestmark = pytest.mark.anyio


@pytest.fixture
def bench(tmp_path):
    return Bench(tmp_path)


async def words(b, name):
    read = edited(await b.client.call_tool("bench_file_read"))
    return read.get("unread", {}).get(name)


async def remove(b, name, given=None, **more):
    whole = await table(b.client, name)
    given = {} if given is None else {"without_reading_outputs": given}
    return await edit(b.client, name, before=whole, **given, **more)


async def set_aside(b, name):
    await read_on(b, name)
    b.app.workers[name]._set_health(Health.QUARANTINED, "a lost reply")


async def another_serial(b, name):
    await b.lose(name)
    b.sims[name].serial, b.sims[name].gone = "7654321", False


async def another_model_on_its_cable(b, name):
    """The worker keeps the connection then, so that a stop can go first."""
    refused = Mock(side_effect=ToolError("another supply is on this cable"))
    b.app.drivers[name].outputs_not_off = refused
    b.app.drivers[name].idle_read = lambda: refused
    b.app.workers[name].state.snapshot = None


async def never_reads_off(b, name):
    b.sims[name].model = "OEL8511"
    await b.lose(name)
    b.sims[name].gone = False
    await b.call(f"{name}_status")


async def on_then_gone(b, name):
    await read_on(b, name)
    await b.lose(name)


async def off_then_gone(b, name):
    await turned_off(b, name)
    await b.lose(name)


async def timed_then_gone(b, name):
    await a_timer(b, name)
    await b.lose(name)


ON = "last read on, or was being turned on or changed"


@pytest.mark.parametrize(
    ("name", "happens", "known"),
    [
        ("supply", on_then_gone, f"CH1 {ON}"),
        ("supply", off_then_gone, "CH1 last read off at 20"),
        ("supply", set_aside, f"CH1 {ON}"),
        ("supply", another_serial, "CH1 last read off at 20"),
        ("supply", another_model_on_its_cable, "CH1 last read off at 20"),
        (
            "afg",
            timed_then_gone,
            "TRIGGER_OUT can't be read at all. Beamfind still means to turn CH1 off",
        ),
        ("load", never_reads_off, "so its outputs may be on. INPUT"),
    ],
)
async def test_one_that_cant_be_read_goes_with_the_words_and_frees_the_restart(
    bench, name, happens, known
):
    async with bench.serving() as b:
        assert await words(b, name) is None
        await happens(b, name)
        given = await words(b, name)
        assert known in given
        refused = await remove(b, name)
        assert refused.is_error and given in text(refused), text(refused)
        assert bench_edits(b.app) == []
        done = edited(await remove(b, name, given, restart=True))
        assert done["restarting"] is True and b.stop.is_set(), done
        assert any(
            line.startswith(f"{name}: was removed") for line in done["unreached"]
        )
        assert name not in b.app.file_config.units


async def read_off_again(b, name):
    b.sims[name].gone = False
    b.clock.sleep(60)
    assert not (await b.call(f"{name}_status")).is_error
    await b.lose(name)


async def read_on_since(b, name):
    b.sims[name].gone = False
    await read_on(b, name)
    await b.lose(name)


async def on_now(b, name):
    b.sims[name].gone = False
    b.press_on(name)


async def held(b, name):
    other, leases = new_session("session B"), b.app.leases
    await open_connection(b.app, other)
    lease = (other.token, other.label, 10.0, "a sweep")
    await b.app.lease_call(leases.reserve, [name], *lease)


async def another_time(b, name):
    given = await words(b, name)
    return re.sub(r"\d\d:\d\d:\d\d", "00:00:00", given)


async def nobody_tried(b, name):
    waited = Mock(side_effect=Refused("it waited over 300 s"))
    b.app.workers[name].submit = waited


async def turned_on_after_the_check(b, name):
    return lambda: turn_on_ch1(b.client)


async def read_on_after_the_check(b, name):
    """The words said already that it may be on."""
    await read_on_since(b, name)
    return lambda: b.client.call_tool(f"{name}_status")


def late(b, name, happens, monkeypatch):
    """The supply is back once the first check is over, and this happens between the last
    check and the rename."""
    loop, retire_if = asyncio.get_running_loop(), b.app.retire_if
    check = setup_tools._check_unread

    def back(*args):
        check(*args)
        b.sims[name].gone = False

    def and_then(*args, **more):
        asyncio.run_coroutine_threadsafe(happens(), loop).result(WAIT_S)
        return retire_if(*args, **more)

    monkeypatch.setattr(setup_tools, "_check_unread", back)
    monkeypatch.setattr(b.app, "retire_if", and_then)


@pytest.mark.parametrize(
    ("since", "why"),
    [
        (read_off_again, None),
        (read_on_since, "isn't what Beamfind knows now"),
        (on_now, "CH1 reads on"),
        (held, "session B"),
        (another_time, "isn't what Beamfind knows now"),
        (turned_on_after_the_check, "CH1 reads on now"),
        (read_on_after_the_check, "CH1 reads on now"),
        (the_rename_fails, "no room"),
        (nobody_tried, "it waited over"),
    ],
)
async def test_what_happened_since_the_words_refuses_only_if_it_matters(
    bench, monkeypatch, since, why
):
    async with bench.serving() as b:
        await off_then_gone(b, "supply")
        await b.call("bench_release", instruments=["supply"])
        given = await words(b, "supply")
        if since is the_rename_fails:
            await since(b.app, b.client, monkeypatch)
        elif since is another_time:
            given = await since(b, "supply")
        elif happens := await since(b, "supply"):
            given = await words(b, "supply")
            late(b, "supply", happens, monkeypatch)
        if why is None:
            assert await words(b, "supply") != given  # a later time
        done = await remove(b, "supply", given)
        if why is None:
            edited(done)
            return
        assert done.is_error and why in text(done), text(done)
        assert "supply" in b.app.file_config.units
        assert not b.app.workers["supply"].state.left_unread


async def test_a_turn_on_under_way_isnt_sent_once_its_instrument_is_removed(
    bench, monkeypatch
):
    """It was authorized before, and would commit after."""
    async with bench.serving() as b:
        authorize, seen = b.app.authorize, []

        def removed_right_after(*args, **more):
            authorize(*args, **more)
            seen.append(args)
            if len(seen) == 2:
                assert b.app.retire_if("supply", lambda _: True, unread=True)

        monkeypatch.setattr(b.app.workers["supply"], "_authorize", removed_right_after)
        with pytest.raises(AssertionError, match="removed from the bench file during"):
            await turn_on_ch1(b.client)
        assert b.sims["supply"].live() == set()


@pytest.mark.parametrize("unread", [True, False])
async def test_a_removed_one_holds_the_restart_only_while_it_reads_on(bench, unread):
    """Read off as it was removed, one that's on since is the user's."""
    async with bench.serving() as b:
        await a_timer(b, "afg")
        if unread:
            b.app.workers["afg"].state.begin(["CH1"], time.time())
            await b.lose("afg")
        done = edited(await remove(b, "afg", await words(b, "afg")))
        assert ("A timer goes on if" in str(done["notes"])) is not unread
        b.sims["afg"].gone = False
        await read_on(b, "afg")
        for health in (Health.QUARANTINED, Health.OK):  # set aside since, or not
            b.app.workers["afg"]._set_health(health, "a test")
            answer = await daemon.idle_answer(b.app, drain=True)
            assert ("Beamfind turned CH1 on" in str(answer.get("reasons"))) is unread
            b.app.draining = False
        # Another one on its cable answers, or nobody does.
        refused = Mock(side_effect=ToolError("another generator is on this cable"))
        b.app.drivers["afg"].idle_read = lambda: refused
        b.app.workers["afg"].state.snapshot = None
        assert (await daemon.idle_answer(b.app, drain=False))["idle"]
        await b.lose("afg")
        answer = await daemon.idle_answer(b.app, drain=True)
        assert answer["idle"] and "afg: was removed" in str(answer["unreached"])
