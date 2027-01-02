"""A wrong serial number in the bench file: corrected, or its entry removed unread,
only while Beamfind can show that it never controlled the instrument."""

import asyncio
import os

import pytest

from beamfind.effects import Effect
from beamfind.setup_tools import LEFT_UNREAD
from tests.generator.test_timer import turn_on as start_timer
from tests.test_app_swap import from_file
from tests.test_benchfile import FIXTURE, write_bench
from tests.test_restart_absent import REST
from tests.test_server import WAIT_S, connected, new_session, running, settle, text
from tests.test_setup_tools import edit, edited, served, table, turn_on_ch1

pytestmark = pytest.mark.anyio

WRONG, STILL_WRONG, RIGHT = "1234576", "1234657", "1234567"
SERIAL = 'instrument_serial = "{}"'
NEVER_CONTROLLED = (
    "As far as its records show, Beamfind never controlled supply's outputs under this"
    " entry. This edit didn't read them, so they could be on: look at the instrument."
)


async def remove_unread(client, unit, **more):
    read = edited(await client.call_tool("bench_file_read"))
    words = {"without_reading_outputs": read["unread"][unit]}
    return await edit(client, unit, before=read["units"][unit], **words, **more)


async def change(client, unit, old, new, **more):
    before, after = ({"instrument_serial": serial} for serial in (old, new))
    return await edit(client, unit, before=before, after=after, **more)


UNREACHED = ["supply: hasn't been reached. Its outputs are unknown and may be on."]


async def restarting(**_) -> dict:
    """A restart's answer, with no restart."""
    return {"restarting": True, "unreached": UNREACHED}


@pytest.mark.parametrize(
    "way",
    [
        *("change", "restart", "swapped", "failed", "added", "remove"),
        "remove, with a restart that's refused",
    ],
)
async def test_a_wrong_serial_is_corrected_and_the_instrument_then_works(
    tmp_path, monkeypatch, way
):
    supply = FIXTURE.read_text().replace(SERIAL.format(RIGHT), SERIAL.format(WRONG))
    scope = REST[REST.index("[units.scope]") :]
    if way != "swapped":  # else the scope's entry has the supply's number
        scope = scope.replace(RIGHT, "7654321")
    path = write_bench(tmp_path, supply + scope)
    async with served(path) as (app, client):
        await settle(app)
        found = text(await client.call_tool("supply_status"))
        assert f"expected '{WRONG}', found '{RIGHT}'" in found
        whole = await table(client, "supply")
        if way != "swapped":
            await operated("scope", {})(app, client, None)  # on another instrument
        if way == "added":  # and not loaded yet; a scope has no outputs
            new = {**await table(client, "scope"), "usb_serial": "7654322"}
            new["instrument_serial"] = WRONG
            edited(await edit(client, "scope2", after=new))
            done = edited(await change(client, "scope2", WRONG, RIGHT))
            assert "outputs" not in done["next"]
        refused = "refused" in way
        if way.startswith("remove"):
            assert (await edit(client, "supply", before=whole)).is_error
            asked = {"restart": True} if refused else {}
            done = edited(await remove_unread(client, "supply", **asked))
            assert done.get("restarting") == (False if refused else None)
            after = {**whole, "instrument_serial": RIGHT}
            edited(await edit(client, "supply", after=after))
        else:
            app.restart = restarting
            asked = {"restart": True} if way == "restart" else {}
            # The second time, the journal holds the first edit under its name.
            for old, new in ((WRONG, STILL_WRONG), (STILL_WRONG, RIGHT)):
                done = edited(await change(client, "supply", old, new, **asked))
                assert done["changes"] == [f'instrument_serial: "{old}" → "{new}"']
        warned = LEFT_UNREAD if way.startswith("remove") else NEVER_CONTROLLED
        assert warned in done["saved" if "restart" in way else "next"]
        assert done.get("unreached") == (UNREACHED if way == "restart" else None)
        if way == "failed":  # one more edit, which changes nothing
            await the_rename_fails(app, client, monkeypatch)
            assert "no room" in text(await change(client, "supply", RIGHT, WRONG))
        # An instrument with the old serial turns up before the restart.
        app.sims["supply"].serial = WRONG
        with pytest.raises(AssertionError, match="Until Beamfind restarts, you can"):
            await turn_on_ch1(client)
        assert app.sims["supply"].live() == set()
        await client.call_tool("bench_release", {"instruments": ["supply"]})
    async with served(path) as (app, client):
        await settle(app)
        await turn_on_ch1(client)
        assert app.sims["supply"].live() == {"CH1"}


async def passed_and_gone(app, client, monkeypatch):
    """It matched, its output on from the panel, and then it was unplugged."""
    sim = app.sims["afg"]
    sim.serial = WRONG
    sim.panel_channel_on_off()
    assert not (await client.call_tool("afg_status")).is_error
    sim.gone = True
    assert (await client.call_tool("afg_status")).is_error


async def passes_in_the_last_check(app, client, monkeypatch):
    """It matches once the last check before the rename has begun."""
    loop, operations = asyncio.get_running_loop(), app.journal.operations
    checks = []

    def matched_meanwhile(**which):
        checks.append(which)
        if len(checks) == 2:
            app.sims["afg"].serial = WRONG
            status = client.call_tool("afg_status")
            read = asyncio.run_coroutine_threadsafe(status, loop).result(WAIT_S)
            assert not read.is_error, text(read)
        return operations(**which)

    monkeypatch.setattr(app.journal, "operations", matched_meanwhile)


async def the_rename_fails(app, client, monkeypatch):
    rename = os.replace

    def full(source, target):
        if target == app.bench_file.path:
            raise OSError("no room for the bench file")
        rename(source, target)

    monkeypatch.setattr(os, "replace", full)


def operated(unit, detail, effect=Effect.ENERGIZE):
    async def operation(app, client, monkeypatch):
        """An operation that failed before anything was sent counts too."""
        op_id = app.journal.new_op_id()
        app.journal.intent(
            op_id,
            session=None,
            label="an earlier session",
            unit=unit,
            generation=1,
            effect=effect,
            route="prompt",
            grant_id=None,
            channels=[],
            values={},
            detail=detail,
        )
        app.journal.outcome(op_id, "failed", {})

    return operation


async def a_timer(app, client, monkeypatch):
    start_timer(app.drivers["afg"].timer, "start", 600)


async def only_a_stop(app, client, monkeypatch):
    """It goes on, as over a network, since the instrument never read off."""
    app.drivers["afg"].timer.stop_asked(["CH1"])(["CH1"])


async def a_damaged_line(app, client, monkeypatch):
    app.journal._intents.write_bytes(b'{"type": "int\n')


async def no_journal(app, client, monkeypatch):
    """The audit log has an operation's command, and the journal has gone."""
    app.journal.audit(None, "afg", "OUTPUT1:STATE ON", None, [], op_id="1")


async def an_emptied_journal(app, client, monkeypatch):
    await no_journal(app, client, monkeypatch)
    app.journal._intents.touch()


async def an_unreadable_journal(app, client, monkeypatch):
    app.journal._intents.mkdir()


async def held(app, client, monkeypatch):
    app.leases.claim("afg", new_session().token, "another session")


async def taken_back(app, client, monkeypatch):
    app.on_taken_back("afg", "the panel")


# What a supply's setup_save records.
SAVED = {
    "slot": 1,
    "snapshot": {"master": False, "channels": {}},
    "instrument_serial": WRONG,
    "generation": 1,
}
CASES = [
    (passed_and_gone, "afg has passed its identity check since"),
    (passes_in_the_last_check, "afg has passed its identity check since"),
    (the_rename_fails, "no room for the bench file"),
    (operated("afg", {"serial": "7654322"}), "an operation on afg"),
    (operated("old", SAVED, Effect.DESTRUCTIVE), f"an operation on serial {WRONG}"),
    (operated("old", {"serial": WRONG}), f"an operation on serial {WRONG}"),
    (operated("old", {}), "doesn't say which serial"),
    (a_timer, "afg CH1's timer is pending"),
    (a_damaged_line, "line 1 isn't a record"),
    (no_journal, "holds no record"),
    (an_emptied_journal, "holds no record"),
    (an_unreadable_journal, "can't read it"),
    (held, "another session"),
    (taken_back, "took afg's front panel back"),
]


@pytest.mark.parametrize(
    ("missing", "reason"),
    [
        *CASES,
        # The serial it would be given.
        (operated("old", {"serial": "7654321"}), "on serial 7654321"),
        (only_a_stop, None),  # which turns nothing on, so the serial changes
    ],
)
async def test_a_serial_stays_if_beamfind_may_have_controlled_it(
    tmp_path, monkeypatch, missing, reason
):
    rest = REST.replace(SERIAL.format(RIGHT), SERIAL.format(WRONG), 1)  # the afg's
    path = write_bench(tmp_path, FIXTURE.read_text() + rest)
    app, session = from_file(path), new_session()
    app.sims["afg"].serial = "7654321"
    original = path.read_bytes()
    async with (
        running(app, session, confirms=missing is not only_a_stop),
        connected(app, "legacy", session) as client,
    ):
        await settle(app)
        await missing(app, client, monkeypatch)
        refused = await change(client, "afg", WRONG, "7654321")
        if reason is None:
            edited(refused)
            return
        assert refused.is_error and reason in text(refused), text(refused)
        assert path.read_bytes() == original
        assert app.retiring == set() and app.waiting_for_restart == []
