"""HP's 3456A behind a network adapter, through the real service, the real VXI-11
transport and a pretend adapter in memory."""

import re
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from beamfind import daemon
from beamfind.config import ConfigError
from beamfind.instruments.base import IdentitySequence, check_driver
from beamfind.instruments.hp3456a import HP3456A, NO_UNIT, SHOULD_BE_NEW
from beamfind.sim.hp3456a import sim_adapter
from beamfind.sim.vxi11 import SimAnswerer
from beamfind.transports.base import ReplyContract, ReplyKind
from beamfind.transports.open import Vxi11
from beamfind.workers import Health
from tests.conftest import FakeClock
from tests.instruments.test_base import Framed
from tests.test_benchfile import write_bench
from tests.test_server import connected, new_session, running, settle, text

pytestmark = pytest.mark.anyio

LINK, SERIAL = "gpib0,1", "0123456789ABCDEF"
ENTRY = f"""
[units.dvm]
driver = "hp3456a"
address = "192.0.2.10"
link = "{LINK}"
gateway_serial = "{SERIAL}"
unconfirmed = true
wiring_date = 2026-12-24
wiring = {{ input = "supply CH1" }}
"""


@asynccontextmanager
async def bench(tmp_path):
    """The service with the meter alone in its bench file, and a client."""
    clock = FakeClock()
    server = sim_adapter(LINK, SERIAL, clock=clock.monotonic, sleep=clock.sleep)
    path = write_bench(tmp_path, ENTRY)
    app = daemon.build_app(
        path,
        drivers_dir=tmp_path / "drivers",
        simulate=True,
        sims={"dvm": server},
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
            result = await client.call_tool(name, arguments)
            await settle(app)
            return result

        async def read(mode="fresh", **arguments):
            return await call("dvm_read", mode=mode, **arguments)

        yield SimpleNamespace(
            app=app,
            state=app.workers["dvm"].state,
            server=server,
            meter=server.devices[LINK],
            clock=clock,
            path=path,
            call=call,
            read=read,
        )


def value(result) -> float | None:
    assert not result.is_error, text(result)
    [reading] = result.structured_content["readings"]
    return reading["value"]


async def test_only_what_was_agreed_ever_reaches_the_adapter(tmp_path):
    """Its own ``*IDN?``, opening the meter's link and reading there, whatever is called
    and whatever goes wrong. The pretend server refuses any other program or version."""
    async with bench(tmp_path) as b:
        # Start-up asks only the adapter: nobody has confirmed this meter.
        assert {c.link for c in b.server.calls} == {"inst0"}
        b.app.scan_root = tmp_path / "sys"
        faults = (
            lambda: None,
            lambda: setattr(b.server, "spoil", lambda answer: None),
            b.server.hang_up,
            lambda: b.server.locked_by_another.add(LINK),
            b.server.locked_by_another.clear,
            lambda: b.server.taken.add(LINK),
            b.server.taken.clear,
            lambda: b.meter.panel(shows=b"?"),
            lambda: b.meter.panel(running=False),
        )
        filed = (await b.call("bench_file_read")).structured_content
        entry = filed["units"]["dvm"]
        assert entry["address"] == "192.0.2.10" and "instrument_serial" not in entry
        written = b.path.read_bytes()
        for fault in faults:
            fault()
            for mode in ("latest", "fresh", "burst", "settled"):
                result = await b.read(mode)
                # Nobody else is kept off the bus between calls.
                there = [s for s in b.server.connections if not (s.ended or s.closed)]
                opened = [name for stream in there for name in stream.links.values()]
                assert LINK not in opened
                if LINK in b.server.taken and mode != "settled":
                    assert "Close the other program or wait" in text(result)
            await b.call("dvm_status")
        for name in ("bench_status", "bench_safe", "bench_scan"):
            assert not (said := await b.call(name)).is_error, text(said)
        assert "doesn't search the network" in str(said.structured_content["notes"])
        for command in ("*IDN?", "F1", "H"):
            tool = "command_query" if command.endswith("?") else "command_set"
            assert (await b.call(tool, instrument="dvm", command=command)).is_error
        driver = {"driver": "hp3456a"}
        for edit in (
            {"instrument": "dvm", "before": driver},
            {"instrument": "dvm", "before": driver, "after": {"driver": "fluke45"}},
            {"instrument": "dvm2", "after": driver},
        ):
            refused = await b.call("bench_file_edit", reason="a test", **edit)
            assert refused.is_error and b.path.read_bytes() == written
        assert {(c.procedure, c.link) for c in b.server.calls} == {
            ("create_link", "inst0"),
            ("device_write", "inst0"),
            ("device_read", "inst0"),
            ("create_link", LINK),
            ("device_read", LINK),
            ("destroy_link", LINK),
        }
        wrote = {c.arguments for c in b.server.calls if c.procedure == "device_write"}
        assert wrote == {(b"*IDN?\n", True)} and b.meter.written == []


@pytest.mark.parametrize(
    ("what", "says"),
    [
        ("another adapter", "isn't the one the bench file names"),
        ("no answer for itself", "needs an adapter that answers *IDN?"),
        ("the meter first", "identity hasn't been checked"),
        ("a setting first", "identity hasn't been checked"),
    ],
)
async def test_the_meters_link_waits_for_the_adapters_serial(
    tmp_path, monkeypatch, what, says
):
    """On each connection, so also for an adapter that took the address over."""
    async with bench(tmp_path) as b:
        assert value(await b.read()) == 1.234567
        if what == "another adapter":
            other = SimAnswerer({b"*IDN?\n": b"ACME,GPIB adapter,1234567,1.0\n"})
            b.server.devices["inst0"] = other
        elif what == "no answer for itself":
            del b.server.devices["inst0"]
        else:
            line = ReplyContract(ReplyKind.LINE)
            listens = what == "the meter first"
            monkeypatch.setattr(
                HP3456A,
                "identify",
                lambda _, ctx: (
                    ctx.listen(line) if listens else ctx.send_codes(["code.t1"])
                ),
            )
        start = len(b.server.calls)
        if what == "another adapter":  # still connected: status asks again
            assert says in text(await b.call("dvm_status"))
        b.server.hang_up()
        for name in ("dvm_read", "dvm_status"):
            refused = await b.call(name)
            assert refused.is_error and says in text(refused)
        assert {c.link for c in b.server.calls[start:]} == {"inst0"}


@pytest.mark.parametrize(
    ("sent", "expected"),
    [
        (b"+1.234567E+0", 1.234567),
        (b"-012.3456E-3", -0.0123456),
        (b"+1234567.E+2", 123456700.0),  # the point can come last (p. 3-25)
        (b"+1999999.E9", None),
        (b"-1999999.E9", None),
        (
            b"+1999999.E+9",
            None,
        ),  # as a number is spelled, but it's far more likely this
        (b"+1.234567E+0,+1.234567E+0", "several readings for one trigger"),
        (b"1", "Something else may be at that address"),  # the terminals' switch
        (b"+1.23456E+0", "Something else"),
        (b"+2.345678E+0", "Something else"),  # its first digit is 0 or 1
        (b"1.234567", "Something else"),
        (b"+1.00\x00121E+0", "came damaged"),  # both as a real one sent them
        (b"+1>00#122E+0", "came damaged"),
        (b"+1999>99.E9", "came damaged"),
        (b"+1.234567E+0 V", "Something else"),
    ],
)
async def test_only_a_reading_is_taken_for_a_number_and_it_has_no_unit(
    tmp_path, sent, expected
):
    async with bench(tmp_path) as b:
        b.meter.shows = sent
        result = await b.read("latest")
        if isinstance(expected, str):
            assert result.is_error and expected in text(result)
            assert sent.decode()[:8] not in text(result) or sent == b"1"
            assert b.state.health is Health.OK
            return
        assert value(result) == expected
        [reading] = result.structured_content["readings"]
        assert reading["validity"] == ("ok" if expected is not None else "overload")
        assert reading["unit"] is None and "1999999" not in text(result)
        for shown in (text(result), result.structured_content["notes"]):
            assert (NO_UNIT in shown) is (expected is not None)


async def test_fresh_was_finished_after_the_call_began_and_hold_is_no_fault(tmp_path):
    async with bench(tmp_path) as b:
        for mode, expected in (("fresh", 1.5), ("latest", 1.25)):
            b.meter.panel(shows=b"+1.250000E+0")
            await b.read("latest")
            b.clock.sleep(5)  # one is finished and waits
            b.meter.panel(shows=b"+1.500000E+0")
            result = await b.read(mode)
            assert value(result) == expected
            [reading] = result.structured_content["readings"]
            # Nobody has seen on a real one that it sends each reading only once.
            assert reading["may_be_arbitrarily_old"]
            assert (SHOULD_BE_NEW in text(result)) is (mode == "fresh")
        # Hold, pressed in the middle of a burst: what came before it stands.
        say, left = b.meter.say, iter([True] * 3)

        def until_hold(size, wait_s):
            if not next(left, False):
                b.meter.panel(running=False)
            return say(size, wait_s)

        b.meter.say = until_hold
        burst = (await b.read("burst", count=5)).structured_content
        assert (burst["samples"], burst["partial"]) == (2, True)
        assert "press INT" in burst["reason"]
        start, connection = b.clock.monotonic(), b.state.generation
        held = await b.read()
        assert held.is_error and "Hold" in text(held) and "press INT" in text(held)
        assert "check that it's on" in text(held)
        assert b.clock.monotonic() - start <= 21
        assert (b.state.health, b.state.generation) == (Health.OK, connection)
        b.meter.say = say
        b.meter.panel(running=True)
        assert value(await b.read()) == 1.5


async def test_after_a_lost_reply_the_next_call_connects_and_drops_the_old_reading(
    tmp_path,
):
    async with bench(tmp_path) as b:
        await b.read()
        connection = b.state.generation

        def after_the_link(answer):
            b.server.spoil = lambda answer: None
            return answer

        b.server.spoil = after_the_link
        assert "ambiguous read" in text(await b.read())
        assert b.state.health is Health.ABSENT
        b.clock.sleep(5)
        b.meter.panel(shows=b"+1.500000E+0")
        assert value(await b.read()) == 1.5
        assert (b.state.health, b.state.generation) == (Health.OK, connection + 1)
        log = (await b.call("bench_log", limit=50)).structured_content["records"]
        heard = [r for r in log if r.get("command") == "listened, nothing sent"]
        assert [bool(r["errors"]) for r in heard] == [False, False, True, False, False]


def message(settings, trigger="", autozero=True) -> bytes:
    """What Beamfind sends for a reading: the same settings each time, then these. Auto
    zero goes off only after S0, since a shifted function refuses that (p. 3-4)."""
    fixed = "T4FL0Z1M0RS0SO0P0O1W1STNW-1STDS0R1"
    if not autozero:
        fixed = fixed.replace("Z1", "") + "Z0"
    return f"{fixed}{settings}{trigger}\n".encode()


def quick(settings, autozero=True) -> bytes:
    """The quick measurement that a call begins with, in the same function and range."""
    fast = re.sub(r"(FL1)?(R\d).*", r"\2W0.01STIW4STG", settings)
    return message(fast, "T3", autozero)


VOLTS = "F1R1W10STIW6STG"


@pytest.mark.parametrize(
    ("asked", "settings", "unit"),
    [
        ({"function": "VDC"}, VOLTS, "V"),
        (
            {"function": "VDC", "range": "100mV", "speed": 0.01},
            "F1R2W0.01STIW4STG",
            "V",
        ),
        ({"function": "VAC", "range": "1V", "speed": 0.1}, "F2FL1R3W0.1STIW5STG", "V"),
        ({"function": "VACDC", "range": "1000V", "speed": 1}, "F3FL1R6W1STIW6STG", "V"),
        ({"function": "OHMS_2WIRE", "range": "100ohm"}, "F4R2W10STIW6STG", "ohm"),
        (
            {"function": "OHMS_4WIRE", "range": "1Gohm", "speed": 100},
            "F5R9W100STIW6STG",
            "ohm",
        ),
        ({"function": "VDC", "filter": True}, VOLTS.replace("F1", "F1FL1"), "V"),
        ({"function": "VAC", "filter": False}, VOLTS.replace("F1", "F2"), "V"),
        ({"function": "VDC", "autozero": False}, VOLTS, "V"),
        ({"function": "OHMS_4WIRE", "filter": True}, None, "can't use its filter"),
        ({"function": "VAC", "range": "100mV"}, None, "VAC has no range"),
        ({"function": "VDC", "range": "1kohm"}, None, "VDC has no range"),
        ({"function": "OHMS_2WIRE", "range": "R2"}, None, "has no range"),
        ({"function": "VDC", "speed": 5}, None, "no speed of 5"),
    ],
)
async def test_an_order_has_every_setting_and_a_wrong_one_sends_nothing(
    tmp_path, asked, settings, unit
):
    async with bench(tmp_path) as b:
        calls = len(b.server.calls)
        result = await b.call("dvm_measure", **asked)
        if settings is None:
            assert result.is_error and unit in text(result)
            assert len(b.server.calls) == calls and b.meter.written == []
            return
        assert value(result) == 1.234567
        zero = asked.get("autozero", True)
        first = message(settings, "", zero)
        ordered = [first, message(settings, "T3", zero), b"SW1\n", b"T1\n"]
        assert b.meter.written == [first, quick(settings, zero), *ordered]
        assert ("Auto zero is off, and stays off" in text(result)) is not zero
        off_in_ac = asked["function"] == "VAC" and asked.get("filter") is False
        assert ("Below 400 Hz" in text(result)) is off_in_ac
        said = result.structured_content
        assert said["readings"][0]["unit"] == said["unit"] == unit
        assert {k: said[k] for k in asked} == asked
        assert "is overwritten" in text(result) and "but for the LOCAL" in text(result)
        assert "confirms no setting" in text(result)
        # It measures by itself again, and a plain reading still has no unit.
        status = text(await b.call("dvm_status"))
        assert f"1.234567 {unit}" in status and NO_UNIT not in status
        plain = await b.read()
        assert value(plain) == 1.234567 and NO_UNIT in text(plain)
        assert plain.structured_content["readings"][0]["unit"] is None
        assert len(b.meter.written) == 6


@pytest.mark.parametrize(
    "before",
    [
        {"shows": b"+1.000000E+0"},  # DC volts too, but another voltage
        {"F": 4},
        {"F": 5, "R": 9, "I": 100},  # which volts lack, and still under way
        {"F": 5, "R": 9, "I": 100, "restarts": False},  # under way until it's done
        {"M": 3},
        {"S": 1},
        {"S": 1, "autozero": False},  # which is refused in a shifted function
        {"N": 3},
        {"F": 4, "running": False},
    ],
)
async def test_a_reading_from_before_the_order_is_never_taken_for_it(tmp_path, before):
    """The pretend meter keeps a finished reading until somebody fetches it."""
    async with bench(tmp_path) as b:
        b.meter.gives = {4: b"+0.004000E+3", 5: b"+0.005000E+3"}
        await b.read()
        say, orders, keys = b.meter.say, [], dict(before)
        b.meter.restarts = keys.pop("restarts", True)
        zero = keys.pop("autozero", True)

        def at_the_panel():
            b.meter.panel(**keys)
            b.clock.sleep(5)  # one is finished and waits
            b.meter.panel(shows=b"+1.500000E+0")

        def after_the_first(size, wait_s):
            said = say(size, wait_s)
            if b.meter.written[-1:] == [message(VOLTS, "T3", zero)] and not orders:
                orders.append(said)
                if b.meter.restarts:  # or else nothing helps against the panel now
                    at_the_panel()
            return said

        hear, late = b.meter.hear, []

        def finishes_as_the_trigger_comes(data, end):
            if data.endswith(b"T3\n") and not late:
                late.append(ends := b.meter._ends)
                b.clock.sleep(max(0, (ends or 0) - b.clock.monotonic()))
            return hear(data, end)

        at_the_panel()
        b.meter.hear, b.meter.say = finishes_as_the_trigger_comes, after_the_first
        asked = {"function": "VDC", "autozero": zero}
        result = await b.call("dvm_measure", **asked, count=2)
        assert not result.is_error and orders, text(result)
        readings = result.structured_content["readings"]
        assert [(r["value"], r["unit"]) for r in readings] == [(1.5, "V")] * 2
        assert not any(r["may_be_arbitrarily_old"] for r in readings)
        # One that sends its last reading again and again can't be trusted at all.
        b.meter.say = lambda size, wait_s: (0.0, b"+1.500000E+0\r\n", True)
        again = await b.call("dvm_measure", **asked)
        assert again.is_error and "goes on sending in Hold" in text(again)
        assert b.meter.written[-2:] == [message(VOLTS, "", zero), b"T1\n"]


@pytest.mark.parametrize(
    ("first", "answer", "sent"),
    [
        (b"+1.234567E+0", None, 6),
        (b"+1999999.E9", None, 6),
        (b"ACME", None, 0),
        (None, b"1", 7),
        (None, b"0", 7),
        (None, b"ACME", 1),
        (None, None, 1),
    ],
)
async def test_no_setting_goes_out_before_a_reply_in_the_meters_own_form(
    tmp_path, first, answer, sent
):
    """On each connection. In Hold, where it says nothing, SW1 asks for one."""
    async with bench(tmp_path) as b:
        assert value(await b.call("dvm_measure", function="VDC")) == 1.234567
        b.server.hang_up()
        assert not (await b.call("dvm_status")).is_error  # connected again
        del b.meter.written[:]
        say = b.meter.say

        def speak(size, wait_s):
            if len(b.meter.written) > (first is None):  # it was taken for a 3456A
                return say(size, wait_s)
            said = answer if b.meter.written else first
            return None if said is None else (0.0, said + b"\r\n", True)

        b.meter.say = speak
        result = await b.call("dvm_measure", function="VDC")
        assert result.is_error is (sent < 6)
        ordered = [message(VOLTS), message(VOLTS, "T3"), b"SW1\n", b"T1\n"]
        whole = [b"SW1\n", message(VOLTS), quick(VOLTS), *ordered]
        assert b.meter.written == (whole[-sent:] if sent > 1 else whole[:sent])
        if result.is_error:
            assert "ACME" not in text(result) and "check" in text(result)


@pytest.mark.parametrize(
    ("what", "says"),
    [
        ("a refused code", "an E and a number is an error"),
        ("another form", "isn't one reading of a 3456A"),
        ("a lost reply", "ambiguous read"),
        ("a lost order", "ambiguous write"),
        ("a lost setting", "ambiguous write"),  # with a reading waiting
    ],
)
async def test_a_failed_order_gives_no_number_and_leaves_the_meter_measuring(
    tmp_path, what, says
):
    async with bench(tmp_path) as b:
        await b.read()
        hear, say, connection = b.meter.hear, b.meter.say, b.state.generation

        def hears(data, end):
            ordered = data.endswith(b"T3\n")
            if what == ("a lost order" if ordered else "a lost setting"):
                b.server.spoil = lambda answer: None
            return hear(data, end)

        def says_it(size, wait_s):
            ordered = b.meter.written[-1].endswith(b"T3\n")
            if what == "a lost reply" and ordered:
                b.server.spoil = lambda answer: None
            if what == "another form" and ordered:
                b.clock.sleep(1)  # so the ordered reading waits when T1 comes
                return 0.0, b"+1.23E+0\r\n", True
            return say(size, wait_s)

        b.meter.hear, b.meter.say = hears, says_it
        b.clock.sleep(1)
        if what == "a refused code":
            b.meter.refuses = {b"R3"}
        if what == "another form":
            b.meter.spoils = b"\x00"
        failed = await b.call("dvm_measure", function="VDC", range="1V")
        assert failed.is_error and says in text(failed)
        assert "1.23" not in text(failed) and "is overwritten" in text(failed)
        lost = what.startswith("a lost")
        assert (b.meter.written[-1] == b"T1\n") is not lost
        assert ("press LOCAL, then INT" in text(failed)) is lost
        b.meter.hear, b.meter.say, b.meter.refuses = hear, say, set()
        b.meter.shows = b"+1.500000E+0"
        if lost:  # as the error says: LOCAL, then INT
            b.meter.panel(running=True)
        # What waited when a message came may be spoilt, and may come twice.
        assert value(await b.read("latest")) == 1.5
        assert value(await b.call("dvm_measure", function="VDC")) == 1.5
        assert b.state.generation == connection + lost


@pytest.mark.parametrize(
    ("comes", "expected"),
    [  # after each trigger: seconds, and what
        ([(0.009, b"+1999999.E+9")] * 2, None),
        ([(0.009, b"+1999999.E+9"), (0.4, b"+0.998000E+3")], 998.0),
        ([(0.4, b"-0.980000E+8")], -9.8e7),
        ([(0.009, b"+0.998000E+3")], "sooner than it can measure"),
        (
            [(0.009, b"+1999999.E+9"), (0.009, b"+0.998000E+3")],
            "sooner than it can measure",
        ),
    ],
)
async def test_an_overload_may_come_at_once_and_a_number_may_not(
    tmp_path, comes, expected
):
    """With open leads in ohms a real one sends an overload after 9 ms."""
    async with bench(tmp_path) as b:
        say, orders = b.meter.say, list(comes)

        def speak(size, wait_s):
            if b.meter.written[-1:] != [message("F4R3W10STIW6STG", "T3")]:
                return say(size, wait_s)
            b.meter.panel(running=False)  # that was the measurement
            return (orders[0][0], orders.pop(0)[1] + b"\r\n", True) if orders else None

        b.meter.say = speak
        result = await b.call("dvm_measure", function="OHMS_2WIRE", range="1kohm")
        assert orders == []
        if isinstance(expected, str):
            assert result.is_error and expected in text(result)
            return
        assert value(result) == expected
        assert ("negative" in text(result)) is (expected == -9.8e7)


async def test_each_measurement_says_which_terminals_it_is_from(tmp_path):
    async with bench(tmp_path) as b:
        status = (await b.call("dvm_status")).structured_content
        assert (status["terminals"], status["terminals_read_at"]) == (None, None)
        for front, moved in ((True, ""), (False, "from front to rear"), (False, "")):
            b.meter.front = front
            result = await b.call("dvm_measure", function="VDC", count=2)
            side = "front" if front else "rear"
            said = result.structured_content
            assert said["terminals"] == side and f"{side} terminals" in text(result)
            assert ("has moved" in text(result)) is bool(moved)
            assert moved in text(result)
            status = (await b.call("dvm_status")).structured_content
            assert status["terminals"] == side and status["terminals_read_at"]


@pytest.mark.parametrize(
    ("comes", "side"),
    [  # after SW1
        ([b"+1.234567E+0", b"0"], "rear"),  # its last reading once more, first
        ([b"+1.0\x00121E+0", b"0"], "rear"),
        ([b"+0.000001E+0"], None),
        ([], None),
        ([None], None),  # a lost reply
    ],
)
async def test_the_answer_and_a_reading_are_never_taken_for_each_other(
    tmp_path, comes, side
):
    """And without an answer the reading stands."""
    async with bench(tmp_path) as b:
        say, left = b.meter.say, list(comes)

        def speak(size, wait_s):
            if b.meter.written[-1:] != [b"SW1\n"]:
                return say(size, wait_s)
            if left == [None]:
                b.server.spoil, left[0] = (lambda answer: None), b"0"
            return (0.0, left.pop(0) + b"\r\n", True) if left else None

        b.meter.say = speak
        result = await b.call("dvm_measure", function="VDC")
        assert value(result) == 1.234567
        assert result.structured_content["terminals"] == side
        assert ("didn't say whether" in text(result)) is (side is None)
        b.meter.say = say
        again = await b.call("dvm_measure", function="VDC")
        assert value(again) == 1.234567
        assert again.structured_content["terminals"] == "front"
        assert ("from rear to front" in text(again)) is (side == "rear")


# What is wrong with the entry -> what the check says.
ANOTHER = ENTRY.replace("units.dvm", "units.dvm2")
METER = (Path(__file__).parents[1] / "fixtures" / "meter.toml").read_text()
# One meter under both names of its driver, on another cable.
TWICE = METER + METER.replace("units.meter", "units.meter2").replace(
    '"fluke45"', '"dmm4020"'
).replace("A1B2C3D4", "SECOND")
WRONG = {
    f'address = "192.0.2.10"\nlink = "{LINK}"': ("", "leaves out address, link"),
    '"192.0.2.10"': ('"adapter.example"', "address: .*IPv4 address"),
    f'"{LINK}"': ('"gpib0,31"', "link: .*isn't a link, such as gpib0,1"),
    f'"{SERIAL}"': ('"two words"', "gateway_serial: .*adapter's"),
    'driver = "hp3456a"': (
        'driver = "hp3456a"\nusb_serial = "1234567"\ninstrument_serial = "1234567"',
        "can't give instrument_serial, usb_serial",
    ),
    'driver = "hp3456a"\n': (
        'driver = "tek_tds2000"\nusb_serial = "1"\ninstrument_serial = "1"\n',
        "can't give address, link, gateway_serial",
    ),
    ENTRY: (ENTRY + ANOTHER, "two instruments have address 192.0.2.10, link gpib0,1"),
    "[units.dvm]\n": (
        TWICE + "[units.dvm]\n",
        "meter and meter2 are the same instrument",
    ),
}


@pytest.mark.parametrize("right", WRONG)
def test_the_bench_file_names_one_meter_behind_one_adapter(tmp_path, right):
    wrong, says = WRONG[right]
    assert ENTRY.count(right) == 1
    path = write_bench(tmp_path, ENTRY.replace(right, wrong))
    with pytest.raises(ConfigError, match=says):
        daemon.check_bench(path, drivers_dir=None)


def test_a_driver_with_outputs_cant_be_known_by_its_adapter():
    [row] = HP3456A.models
    for base, attributes, says in (
        (
            Framed,
            {"models": (row,), "vid": None, "checked_text": None},
            "can't say who it is",
        ),
        (HP3456A, {"models": (row, replace(row, idn_model="B"))}, "one model"),
        (HP3456A, {"identity_sequence": IdentitySequence()}, "not both"),
        (HP3456A, {}, "must declare first_listen"),
        (
            HP3456A,
            {"first_listen": HP3456A.first_listen, "reached_by": (Vxi11(),)},
            "on a network port of its own, so it must declare identity_sequence",
        ),
    ):
        links = (Vxi11(behind_adapter=True),)
        attributes = {"model": "bad", "reached_by": links, **attributes}
        with pytest.raises(TypeError, match=says):
            check_driver(type("Bad", (base,), attributes))
