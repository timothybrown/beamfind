"""HP's 3456A behind a network adapter, through the real service, the real VXI-11
transport and a pretend adapter in memory."""

from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest

from beamfind import daemon
from beamfind.config import ConfigError
from beamfind.instruments.base import IdentitySequence, check_driver
from beamfind.instruments.hp3456a import HP3456A, NO_UNIT, SHOULD_BE_NEW
from beamfind.sim.hp3456a import sim_adapter
from beamfind.sim.vxi11 import SimAnswerer
from beamfind.transports.base import ReplyContract, ReplyKind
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
            lambda: b.meter.panel(shows=b"?"),
            lambda: b.meter.panel(running=False),
        )
        filed = (await b.call("bench_file_read")).structured_content
        entry = filed["units"]["dvm"]
        assert entry["address"] == "192.0.2.10" and "instrument_serial" not in entry
        assert "by hand" in str(filed["notes"])
        written = b.path.read_bytes()
        for fault in faults:
            fault()
            for mode in ("latest", "fresh", "burst", "settled"):
                await b.read(mode)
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
            assert "by hand" in text(refused) and b.path.read_bytes() == written
        assert {(c.procedure, c.link) for c in b.server.calls} == {
            ("create_link", "inst0"),
            ("device_write", "inst0"),
            ("device_read", "inst0"),
            ("create_link", LINK),
            ("device_read", LINK),
        }
        wrote = {c.arguments for c in b.server.calls if c.procedure == "device_write"}
        assert wrote == {(b"*IDN?\n", True)} and b.meter.written == []


@pytest.mark.parametrize(
    ("what", "says"),
    [
        ("another adapter", "isn't the one the bench file names"),
        ("no answer for itself", "needs an adapter that answers *IDN?"),
        ("the meter first", "identity hasn't been checked"),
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
            monkeypatch.setattr(HP3456A, "identify", lambda _, ctx: ctx.listen(line))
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
        (b"+1.234567E+0,+1.234567E+0", "several readings for one trigger"),
        (b"1", "Something else may be at that address"),  # the terminals' switch
        (b"+1.23456E+0", "Something else"),
        (b"+2.345678E+0", "Something else"),  # its first digit is 0 or 1
        (b"1.234567", "Something else"),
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
        b.server.spoil = lambda answer: None
        assert "ambiguous read" in text(await b.read())
        assert b.state.health is Health.ABSENT
        b.clock.sleep(5)
        b.meter.panel(shows=b"+1.500000E+0")
        assert value(await b.read()) == 1.5
        assert (b.state.health, b.state.generation) == (Health.OK, connection + 1)
        log = (await b.call("bench_log", limit=50)).structured_content["records"]
        heard = [r for r in log if r.get("command") == "listened, nothing sent"]
        assert [bool(r["errors"]) for r in heard] == [False, False, True, False, False]


# What is wrong with the entry -> what the check says.
ANOTHER = ENTRY.replace("units.dvm", "units.dvm2")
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
        'driver = "tek_mso2000"\nusb_serial = "1"\ninstrument_serial = "1"\n',
        "can't give address, link, gateway_serial",
    ),
    ENTRY: (ENTRY + ANOTHER, "two instruments have address 192.0.2.10, link gpib0,1"),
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
        (Framed, {"models": (row,), "vid": None, "checked_text": None}, "has outputs"),
        (HP3456A, {"models": (row, replace(row, idn_model="B"))}, "one model"),
        (HP3456A, {"identity_sequence": IdentitySequence()}, "one model"),
    ):
        attributes = {"model": "bad", "transport_kind": "vxi11", **attributes}
        with pytest.raises(TypeError, match=says):
            check_driver(type("Bad", (base,), attributes))
