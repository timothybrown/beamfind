"""HP's 3488A behind a network adapter, through the real service, the real VXI-11 transport
and a pretend adapter in memory."""

import asyncio
import time
from contextlib import asynccontextmanager
from functools import partial
from types import SimpleNamespace

import anyio
import pytest

from beamfind import daemon
from beamfind.config import ConfigError, load_bench
from beamfind.sim.ar488 import SimAr488
from beamfind.sim.hp3488a import sim_adapter
from beamfind.sim.usbgpib import SimUsbGpib
from beamfind.workers import _ItemState
from tests import test_adapter_asks as asks
from tests.conftest import INTERNAL, FakeClock, sim_assumptions
from tests.test_benchfile import write_bench
from tests.test_server import connected, new_session, running, settle, text
from tests.test_setup_tools import edit, edited, served, table

pytestmark = pytest.mark.anyio

LINK, SERIAL = "gpib0,3", "0123456789ABCDEF"
ENTRY = f"""
[units.switch]
driver = "hp3488a"
address = "192.0.2.10"
link = "{LINK}"
gateway_serial = "{SERIAL}"
wiring_date = 2026-12-28
"""
BOARD = f"""
[units.switch]
driver = "hp3488a"
usb_vid = "1a86"
usb_pid = "7523"
usb_port = "1-2"
link = "{LINK}"
wiring_date = 2026-12-30
"""
USBGPIB = f"""
[units.switch]
driver = "hp3488a"
usb_serial = "GPIB_03_0123456789ABCDEF0123"
link = "{LINK}"
wiring_date = 2026-12-30
"""
PARTS = """
[units.switch.parts.meter]
common = "the 3456A"
positions = { "+6 V" = "306", "+18 V" = "307", "\N{MINUS SIGN}18 V" = "308", "ref_1" = "309" }
[units.switch.parts.scope]
common = "scope CH1"
positions = { "board A" = "100", "board B" = "101" }
[units.switch.parts.load]
common = "the load"
positions = { plus = ["200", "201"], minus = ["202", "204"] }
[units.switch.parts.reset]
relay = "205"
joins = "the board's reset pin to ground"
"""
ON_A_METER = f"""
[units.dvm]
driver = "hp3456a"
address = "192.0.2.10"
link = "gpib0,22"
gateway_serial = "{SERIAL}"
wiring_date = 2026-12-28
parts.x = {{ relay = "209", joins = "x" }}
"""
GROUP = "OPEN 100,OPEN 101,OPEN 102,OPEN 103"
LOAD = "OPEN 200,OPEN 201,OPEN 202,OPEN 204"
ASKED = ("VIEW", "ERROR", "CTYPE", "CPAIR", "REV", "ID?", "DISP", "DON")


@asynccontextmanager
async def bench(tmp_path, parts=PARTS, off=False, board=""):
    """The service with the relay switch alone in its bench file, and a client. ``board``
    puts it behind an AR488 or a UsbGpib."""
    clock = FakeClock()
    server = sim_adapter(LINK, SERIAL, clock=clock.monotonic, sleep=clock.sleep)
    unit = server.devices[LINK]
    unit.off = off
    if board == "AR488":
        server = SimAr488({3: unit})
    elif board:
        server = SimUsbGpib({3: unit}, clock=clock.monotonic)
    entry = {"": ENTRY, "AR488": BOARD, "UsbGpib": USBGPIB}[board]
    app = daemon.build_app(
        write_bench(tmp_path, entry + parts),
        drivers_dir=tmp_path / "drivers",
        simulate=True,
        sims={"switch": server},
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )
    session = new_session()
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)

        async def call(name, /, **arguments):
            result = await client.call_tool(f"switch_{name}", arguments)
            await settle(app)
            return result

        def moves():
            """What was sent that isn't a question."""
            return [c for c in unit.received if not c.startswith(ASKED)]

        yield SimpleNamespace(
            app=app, server=server, unit=unit, clock=clock, call=call, moves=moves
        )


@pytest.mark.parametrize(
    ("closed", "part", "position", "moves", "shown"),
    [
        ([], "meter", "+18 V", "CRESET 3,CLOSE 307", "+18 V"),
        ([306], "meter", "+18 V", "CRESET 3,CLOSE 307", "+18 V"),
        # A pair that the bench file doesn't name, and two at once.
        ([300], "meter", "\N{MINUS SIGN}18 V", "CRESET 3,CLOSE 308", "-18 V"),
        ([306, 307], "meter", "+18 V", "CRESET 3,CLOSE 307", "+18 V"),
        ([307], "meter", "+18 V", "", "+18 V"),
        ([307], "meter", "none", "CRESET 3", None),
        ([], "meter", "ref_1", "CRESET 3,CLOSE 309", "309"),
        ([100, 112], "scope", "board B", f"{GROUP},CLOSE 101", "BOARD B"),
        ([102], "scope", "board B", f"{GROUP},CLOSE 101", "BOARD B"),
        ([200, 201], "load", "minus", f"{LOAD},CLOSE 202,CLOSE 204", "MINUS"),
        ([200, 205], "reset", "open", "OPEN 205", None),
        ([200], "reset", "closed", "OPEN 205,CLOSE 205", "RESET CLOSED"),
    ],
)
async def test_select_opens_what_shares_the_common_before_it_closes(
    tmp_path, closed, part, position, moves, shown
):
    async with bench(tmp_path) as b:
        b.unit.panel(*closed)
        b.unit.joined.clear()
        b.unit.display = "AN OLD TEXT"
        result = await b.call("select", part=part, position=position)
        assert not result.is_error, text(result)
        assert ",".join(b.moves()) == moves
        assert b.unit.joined == set() and b.unit.display == shown
        want = b.app.config.units["switch"].parts[part].channels(position)
        said = [relay.split(" ")[0] for relay in result.structured_content["closed"]]
        assert said == want
        assert {*map(int, want)} <= b.unit.contacts
        checked = "CRESET" in moves or (part != "scope" and "CLOSE" in moves)
        assert result.structured_content["checked"] is checked
        noted = "doesn't name" in str(result.structured_content["notes"])
        assert noted is (closed in ([300], [102]))


@pytest.mark.parametrize(
    ("after", "command", "answer"),
    [
        ("CTYPE 3", "VIEW 306", b"OPEN 0\r\n"),  # the service manual's other form
        ("CTYPE 3", "VIEW 300", b"\xff\xff\xff\r\n"),
        ("CTYPE 3", "VIEW 309", None),
        ("CRESET 3", "VIEW 306", b"CLOSED 0\r\n"),
        ("CRESET 3", "VIEW 306", b"OPEN\r\n"),
        ("CRESET 3", "ERROR", b"+00002\r\n"),
        ("CRESET 3", "ERROR", b"+0000\r\n"),  # an 8 may be lost
        ("CRESET 3", "ERROR", b"?\r\n"),
    ],
)
async def test_nothing_closes_if_the_old_position_may_still_be_closed(
    tmp_path, after, command, answer
):
    async with bench(tmp_path) as b:
        await b.call("select", part="meter", position="+6 V")
        b.unit.before = lambda sent: (
            sent == after and b.unit.says.update({command: answer})
        )
        result = await b.call("select", part="meter", position="+18 V")
        assert result.is_error and "CLOSE 307" not in b.unit.received
        if answer is None:
            return  # a lost reply, which ends the connection
        assert "Nothing was closed" in text(result)
        assert "306" in text(result) or command == "ERROR"
        assert b.unit.display is None


@pytest.mark.parametrize("sticks", [False, True])
async def test_a_closed_relay_that_reads_open_is_not_joined_to_another(
    tmp_path, sticks
):
    """An answer that's wrong once, and a contact that sticks. On a 44470A both are found."""
    async with bench(tmp_path) as b:
        b.unit.panel(306)
        b.unit.says["VIEW 306"] = b"OPEN 1\r\n"
        b.unit.sticks = {306} if sticks else set()
        result = await b.call("select", part="meter", position="+18 V")
        assert b.unit.joined == set() and result.is_error is sticks
        assert b.unit.contacts == ({306} if sticks else {307})
        assert ("a relay didn't move" in text(result)) is sticks
        assert ("one may still be closed" in text(result)) is sticks


async def test_a_relay_that_does_not_close_is_not_reported_as_closed(
    tmp_path, monkeypatch
):
    async with bench(tmp_path) as b:
        b.unit.dead |= {204, 307}
        for part, position, relay in (("meter", "+18 V", 307), ("load", "minus", 204)):
            result = await b.call("select", part=part, position=position)
            assert result.is_error and f"{relay} may not be closed" in text(result)
            assert "a relay didn't move" in text(result) and b.unit.display is None
        assert "202 (minus): closed" in text(result)
        assert not b.unit.ordered  # or the next call would believe that they're closed
        b.unit.dead.clear()
        b.unit.before = lambda sent: sent == "CLOSE 204" and b.unit.reset()
        result = await b.call("select", part="load", position="minus")
        assert result.is_error  # 202 opened again after it had been checked


async def test_open_all_opens_relay_cards_alone_and_finds_one_that_sticks(
    tmp_path, monkeypatch
):
    def relays(result):
        return [c["relays"] for c in result.structured_content["cards"]]

    async with bench(tmp_path, parts="") as b:
        b.unit.panel(103, 205, 300)
        told, checked, none = "open, as the switch says", "open, checked", "not touched"
        first = await b.call("open_all")
        assert relays(first) == [told, checked, checked, none, none]
        assert not b.unit.contacts
        assert b.moves() == ["CRESET 1", "CRESET 2", "CRESET 3"]
        b.unit.says = {"VIEW 205": b"CLOSED 0\r\n"}
        assert relays(await b.call("open_all")) == [
            told,
            "unknown",
            checked,
            none,
            none,
        ]
        b.unit.panel(205, 300)
        b.unit.says = {"VIEW 205": None}  # a lost answer, after every card's reset
        assert (await b.call("open_all")).is_error and not b.unit.contacts
        b.unit.received.clear()
        b.unit.sticks |= {300}
        b.unit.panel(103, 300)
        b.unit.says = {"CTYPE 2": b"garbled\r\n", "VIEW 103": b"?\r\n"}
        b.unit.says["CTYPE 4"] = b"DIGITAL IO 44471\r\n"  # half of another answer
        second = await b.call("open_all")
        assert relays(second) == ["unknown", none, "not all open", none, none]
        assert "slot 2 (unclear: 'garbled')" in text(second)
        assert "CRESET 2" not in b.unit.received
        assert "CRESET 4" not in b.unit.received


@pytest.mark.parametrize("board", ["", "AR488", "UsbGpib"])
async def test_status_reads_every_position_again(tmp_path, board):
    async with bench(tmp_path, off=True, board=board) as b:
        absent = await b.call("status")
        assert absent.is_error and "The next call tries again." in text(absent)
        # With others on the bus it can't be told from one that's in use.
        assert ("the bus was busy or" in text(absent)) is (not board), text(absent)
        assert "switched off" in b.app.workers["switch"].state.health_reason
        b.unit.off = False  # and the next call works
        if board:  # also after one that got no answer, since it's alone there
            b.unit.says["ID?"] = None
            assert (await b.call("status")).is_error
            b.unit.says.clear()

        async def positions():
            got = (await b.call("status")).structured_content
            return {p["part"]: p["position"] for p in got["parts"]}, got

        await b.call("select", part="meter", position="+6 V")
        await b.call("select", part="load", position="plus")
        await b.call("select", part="reset", position="closed")
        b.unit.panel(113, 209)
        at, got = await positions()
        want = {"meter": "+6 V", "scope": "none", "load": "plus", "reset": "closed"}
        assert at == want and got["also_closed"] == ["113", "209"]
        assert got["firmware"] == "+02330" and got["cards"]["3"] == "44470 RELAY MUX"
        b.unit.says["VIEW 209"] = b"LOSED 0\r\n"  # its first character got lost
        at, got = await positions()
        assert at == want and got["also_closed"] == ["113"]
        assert "209, which no part has, isn't clear" in got["notes"][-1]
        b.unit.says.clear()
        b.unit.off = True
        assert (await b.call("status")).is_error and b.unit.contacts
        b.unit.off = False
        b.unit.reset()  # as it's switched on, or by another program
        at, _ = await positions()
        assert at == dict.fromkeys(at, "none") | {"reset": "open"}
        b.unit.panel(306, 307, 100)
        b.unit.says["VIEW 201"] = b"\xff\r\n"
        b.unit.cards[1] = "44474"
        at, got = await positions()
        assert at == {"meter": None, "scope": None, "load": None, "reset": "open"}
        why = [p["why"] or "" for p in got["parts"]]
        assert "306 (+6 V), 307 (+18 V)" in why[0] and "slot 1 has no relay" in why[1]
        assert "201 isn't clear" in why[2]
        if not board:
            return
        b.unit.says.clear()
        b.unit.received.clear()
        # It closed, and the answer to that is lost.
        setattr(b.server, "unplugs" if board == "AR488" else "cuts", b"CLOSE 205")
        assert (await b.call("select", part="reset", position="closed")).is_error
        assert (await b.call("status")).is_error
        setattr(b.server, "gone" if board == "AR488" else "unplugged", False)
        at, _ = await positions()
        assert at["reset"] == "closed" and b.unit.received.count("CLOSE 205") == 1
        asked = b.unit.received.count("ID?")
        await positions()  # each call asks it who it is
        assert b.unit.received.count("ID?") == asked + 1


@pytest.mark.parametrize(
    ("part", "problem"),
    [
        ('common = "x"\npositions = { a = "320" }', "320 isn't a relay"),
        ('common = "x"\npositions = { a = "300", b = "200" }', "different slots"),
        ('common = "x"\npositions = { a = "306" }', "in two parts"),
        ('common = "x"\npositions = { none = "300" }', "by itself"),
        ('common = "x"\npositions = { a = [] }', "number of a relay"),
        ('common = "x"', "a part is a selector"),
        ('common = "x"\npositions = { a = "300", b = ["300"] }', "the same relays"),
        (
            'common = "The 3456A"\npositions = { a = "400" }',
            "two parts have the common",
        ),
        ('relay = "209"\njoins = "x"\ncommon = "y"', "a part is a selector"),
        ('relay = "209"\njoins = "x\\ny"', "printable"),
        ('common = "x"\npositions = { "a\\u202E" = "300" }', "printable"),
        (f'relay = "209"\njoins = "x"\n{ON_A_METER}', "only a relay switch"),
    ],
)
async def test_a_part_that_cannot_be_right_stops_the_start(tmp_path, part, problem):
    with pytest.raises(ConfigError, match=problem):
        async with bench(tmp_path, f"{PARTS}\n[units.switch.parts.more]\n{part}"):
            pass


@pytest.mark.parametrize(
    ("part", "cards", "pairs", "problem"),
    [
        ('common = "x"\npositions = { a = "304" }', {}, [], "shares its common with"),
        ('common = "x"\npositions = { a = "102" }', {}, [], "shares its common with"),
        ('common = "x"\npositions = { a = "105" }', {}, [], "has no relay 105"),
        ('common = "x"\npositions = { a = "110", b = "103" }', {}, [], "same common"),
        ('common = "x"\npositions = { a = ["110", "111"] }', {}, [], "would be joined"),
        ('relay = "110"\njoins = "x"', {}, [], "make it a selector"),
        ('relay = "209"\njoins = "x"', {2: "44474"}, [], "no relay card"),
        ('relay = "209"\njoins = "x"', {2: "00000"}, [], "no relay card"),
        ('relay = "209"\njoins = "x"', {}, [(2, 4)], "paired"),
        ('relay = "209"\njoins = "x"', {}, [(1, 0)], "paired"),  # half an answer
    ],
)
async def test_a_part_that_does_not_fit_its_card_moves_nothing(
    tmp_path, part, cards, pairs, problem
):
    more = f"{PARTS}\n[units.switch.parts.more]\n{part}"
    async with bench(tmp_path, more) as b:
        b.unit.cards |= cards
        b.unit.pairs = pairs
        position = "closed" if "relay" in part else "a"
        result = await b.call("select", part="more", position=position)
        assert result.is_error and problem in text(result) and not b.moves()


async def test_a_cancelled_select_leaves_the_relays_as_they_were(tmp_path):
    async with bench(tmp_path) as b:
        await b.call("select", part="meter", position="+6 V")
        b.unit.received.clear()
        loop, scope = asyncio.get_running_loop(), anyio.CancelScope()
        gone = []

        def cancel(command):  # while it still reads what is closed
            if command == "VIEW 307" and not gone:
                gone.append(b.app.workers["switch"]._current)
                loop.call_soon_threadsafe(scope.cancel)
                end = time.monotonic() + 5  # for the service to hear of it
                while gone[0].state is not _ItemState.CANCELLED:
                    assert time.monotonic() < end
                    time.sleep(0.005)

        b.unit.before = cancel
        with scope:
            await b.call("select", part="meter", position="+18 V")
        await settle(b.app)
        assert not b.moves() and b.unit.contacts


async def test_another_instrument_at_the_address_gets_the_question_alone(
    tmp_path, monkeypatch
):
    async with bench(tmp_path) as b:
        await b.call("select", part="meter", position="+6 V")
        b.unit.received.clear()
        b.unit.says["ID?"] = b"HP3456A\r\n"
        for name, arguments in (
            ("select", {"part": "meter", "position": "none"}),
            ("open_all", {}),
        ):
            assert (await b.call(name, **arguments)).is_error
        assert {*b.unit.received} == {"ID?"}


@pytest.mark.parametrize("board", ["", "AR488"])
async def test_a_message_can_carry_no_command(tmp_path, board):
    async with bench(tmp_path, board=board) as b:
        await b.call("message", text="H" * 120)
        assert b.unit.display == "H" * 120
        await b.call("message", text="now -18 V (1/2), 0.5=x")
        assert b.unit.display == "NOW -18 V (1/2), 0.5=X" and not b.moves()
        await b.call("message", text="")
        assert b.unit.display is None
        b.unit.received.clear()
        for bad in ":;#\r\n\0\t\"'_%&*?!@\N{MINUS SIGN}é":
            result = await b.call("message", text=f"HI{bad}CLOSE 205")
            assert result.is_error and repr(bad) in text(result)
        for bad in (" HI", "HI ", "H" * 121):
            assert (await b.call("message", text=bad)).is_error
        assert b.unit.received == []


async def test_a_display_that_fails_changes_nothing_about_a_select(
    tmp_path, monkeypatch
):
    async with bench(tmp_path) as b:
        b.unit.display = "+6 V"
        await b.call("select", part="meter", position="+18 V", show=False)
        assert b.unit.display == "+6 V"
        b.unit.before = lambda sent: (
            sent.startswith("DISP") and b.unit.says.update({"ERROR": b"+00001\r\n"})
        )
        result = await b.call("select", part="meter", position="+6 V")
        assert not result.is_error
        assert "may not show the position" in str(result.structured_content["notes"])
        assert b.unit.contacts == {306}


async def test_settling_leaves_the_unit_and_its_bus_alone(tmp_path, monkeypatch):
    async with bench(tmp_path) as b:
        state, waited = b.app.workers["switch"].state, []
        monkeypatch.setattr(b.app, "sleep", lambda s: waited.append((s, state.busy)))
        result = await b.call("select", part="meter", position="+6 V", settle_s=2)
        assert [each for each in waited if each[0] == 2] == [(2, None)]
        assert "Waited 2 s" in text(result)
        waited.clear()

        def slowly(seconds):
            time.sleep(0.2)
            waited.append({*b.unit.contacts})

        monkeypatch.setattr(b.app, "sleep", slowly)
        async with anyio.create_task_group() as both:
            for position in ("+18 V", "ref_1"):
                move = partial(b.call, "select", part="meter", position=position)
                both.start_soon(move)
        assert {307} in waited and {309} in waited
        await b.call("select", part="meter", position="+6 V")
        too_long = await b.call("select", part="meter", position="none", settle_s=11)
        assert too_long.is_error and b.unit.contacts == {306}


async def test_setup_adds_the_unit_and_then_names_its_parts(tmp_path, monkeypatch):
    clock = FakeClock()
    server = sim_adapter(
        asks.LINK, asks.SERIAL, clock=clock.monotonic, sleep=clock.sleep
    )
    b, unit = SimpleNamespace(clock=clock, server=server), server.devices[asks.LINK]
    path = write_bench(tmp_path)
    async with served(path) as (app, client):
        ways = asks.reachable(monkeypatch, b, app, "hp3488a")
        call = await ways(client.call_tool)
        assert "ID? goes once to the instrument at link. Nothing else" in call["sends"]
        asked = edited(await client.call_tool("bench_identify_network", call))
        assert unit.received == ["ID?"] and asked["model"] == "HP 3488A"
        assert asked["add_also_needs"] == ["parts", "wiring_date"]
        entry = asked["add"] | {"wiring_date": "2026-12-28"}
        edited(await edit(client, "switch", after=entry))
        pairs = {"+6 V": "306", "+18 V": "307", "-18 V": "308"}
        meter = {"common": "the 3456A", "positions": pairs}
        moved = meter | {"positions": pairs | {"-18 V": "309"}}
        reset = {"relay": "205", "joins": "the reset pin to ground"}
        steps = [
            ({"meter": None}, {"meter": meter}),
            ({"meter": meter}, {"meter": moved}),
            ({"meter": moved, "reset": None}, {"meter": meter, "reset": reset}),
            ({"reset": reset}, {"reset": None}),
        ]
        for before, after in steps:
            result = await edit(
                client, "switch", before={"parts": before}, after={"parts": after}
            )
            changes = " ".join(edited(result)["changes"])
            assert "parts." in changes
            assert ('"-18 V": "309"' in changes) is (
                moved in after.values() or moved in before.values()
            )
        stale = await edit(
            client,
            "switch",
            before={"parts": {"meter": moved}},
            after={"parts": {"meter": meter}},
        )
        assert stale.is_error and "in the bench file, not" in text(stale)
        assert (await table(client, "switch"))["parts"] == {"meter": meter}
    assert load_bench(path).units["switch"].parts["meter"].channels("-18 V") == ["308"]


def test_the_assumptions_are_for_everybody():
    for simulator in ("hp3488a", "ar488", "usbgpib"):  # and of what it can be behind
        assert not [e for e in sim_assumptions(simulator) if INTERNAL.search(e)]
