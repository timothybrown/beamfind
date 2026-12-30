"""HP's 3478A behind a network adapter, through the real service, the real VXI-11 transport
and a pretend adapter in memory."""

import re
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from beamfind import daemon
from beamfind.instruments.hp3456a import HP3456A
from beamfind.instruments.hp3478a import HP3478A
from beamfind.sim.hp3478a import ACV, DCV, sim_adapter
from tests.conftest import FakeClock
from tests.test_benchfile import write_bench
from tests.test_server import connected, new_session, running, settle, text

pytestmark = pytest.mark.anyio

LINK, SERIAL = "gpib0,23", "0123456789ABCDEF"
ENTRY = f"""
[units.dmm]
driver = "hp3478a"
address = "192.0.2.10"
link = "{LINK}"
gateway_serial = "{SERIAL}"
unconfirmed = true
wiring_date = 2026-12-29
wiring = {{ volts = "supply CH1", current = "nothing", vm_comp = "nothing" }}
"""


@asynccontextmanager
async def bench(tmp_path):
    """The service with the meter alone in its bench file, and a client."""
    clock = FakeClock()
    server = sim_adapter(LINK, SERIAL, clock=clock.monotonic, sleep=clock.sleep)
    app = daemon.build_app(
        write_bench(tmp_path, ENTRY),
        drivers_dir=tmp_path / "drivers",
        simulate=True,
        sims={"dmm": server},
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )
    session = new_session()
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)

        async def call(name, **arguments):
            result = await client.call_tool(f"dmm_{name}", arguments)
            await settle(app)
            return result

        yield SimpleNamespace(call=call, server=server, meter=server.devices[LINK])


@pytest.mark.parametrize(
    "answer",
    [
        *(None, b"ACME\r\n", b"+1.234567E+0\r\n", b"+1.23456E+0\r\n"),
        *(b"\x2d\x17\0\0", b"\x2d\x17\0\0\x0a\n"),  # a byte short, and one too many
        b"\x0d\x17\0\0\x0a",  # no function
        b"\x2c\x17\0\0\x0a",  # no digits
        *(b"\x21\x17\0\0\x0a", b"\x55\x17\0\0\x0a"),  # a range that it hasn't
        b"\x2d\x97\0\0\x0a",  # a bit that's always zero, and so on
        *(b"\x2d\x17\x40\0\x0a", b"\x2d\x17\0\x40\x0a", b"\x2d\x17\0\x80\x0a"),
        b"\x2d\x17\0\0\x40",  # no DAC value
        b"\x2d\x17\0\x04\x0a",  # a hardware fault
    ],
)
async def test_what_isnt_a_3478a_gets_no_setting(tmp_path, answer):
    async with bench(tmp_path) as b:
        say = b.meter.say
        b.meter.say = lambda size, wait_s: answer and (0.0, answer, True)
        for name in ("measure", "read", "status"):
            assert (await b.call(name)).is_error
        assert {*b.meter.written} == {b"B\n"}
        b.meter.say = say  # it's asked again, and then it's one
        result = await b.call("measure", function="dc_volts")
        assert result.structured_content["readings"][0]["value"] == 1.23456
    # Nor does setup take one of these meters for the other.
    for own, other, reading in (
        (HP3478A, HP3456A, b"+1.23456E+0\r"),
        (HP3456A, HP3478A, b"+1.234567E+0\r"),
        (HP3478A, HP3456A, b"+9.99999E+9\r"),
        (HP3456A, HP3478A, b"+1999999.E+9\r"),
    ):
        assert own.first_listen.knows(reading) and not other.first_listen.knows(reading)


VOLTS = {"function": "dc_volts"}
# What is asked for, the codes, and the value, unit and range that come.
ORDERS = [
    (VOLTS | {"range": 0.03}, "F1R-2", 0.0123456, "V", 0.03),
    (VOLTS | {"range": 0.3, "digits": 4.5}, "F1R-1N4", 0.12345, "V", 0.3),
    (VOLTS | {"range": 3, "digits": 3.5}, "F1R0N3", -1.234, "V", 3),
    (VOLTS | {"range": 30, "autozero": False}, "F1R1Z0", 12.3456, "V", 30),
    (VOLTS | {"range": 300, "autozero": True}, "F1R2Z1", 123.456, "V", 300),
    ({"function": "ac_volts", "range": 0.3}, "F2R-1", 0.123456, "V", 0.3),
    ({"function": "ac_volts", "range": "auto"}, "F2RA", 25.0, "V", 30),
    ({"function": "ac_volts"}, "F2RA", 25.0, "V", 30),  # no range from before
    ({"function": "ohms_2w", "range": 30}, "F3R1", 12.3456, "ohm", 30),
    ({"function": "ohms_2w", "range": 300}, "F3R2", 123.456, "ohm", 300),
    ({"function": "ohms_2w", "range": 3e3}, "F3R3", 1234.56, "ohm", 3e3),
    ({"function": "ohms_4w", "range": 3e4}, "F4R4", 12345.6, "ohm", 3e4),
    ({"function": "ohms_4w", "range": 3e5}, "F4R5", 123456.0, "ohm", 3e5),
    ({"function": "ohms_4w", "range": 3e6}, "F4R6", 1234560.0, "ohm", 3e6),
    ({"function": "ohms_4w", "range": 3e7}, "F4R7", 12345600.0, "ohm", 3e7),
    ({"function": "dc_current", "range": 0.3}, "F5R-1", 0.123456, "A", 0.3),
    ({"function": "ac_current", "range": 3}, "F6R0", 1.23456, "A", 3),
    ({"digits": 3.5, "count": 0}, "N3", None, None, None),
    ({"function": "ac_volts", "range": 0.03}, None, "has no range of 0.03", None, None),
    ({"function": "ohms_2w", "range": 3}, None, "has no range of 3", None, None),
    ({"digits": 5}, None, "no 5 digits", None, None),
]
# Keys that set something else than each code, so that one that got lost shows.
OTHER = {"F1": "F3", "R2": "R1", "R0": "R-2", "N4": "N5", "Z1": "Z0"}
OTHER |= {"F": "F1", "R": "R2", "N": "N4", "Z": "Z1"}


@pytest.mark.parametrize(("asked", "codes", "value", "unit", "span"), ORDERS)
async def test_an_order_is_read_back_and_gives_its_unit(
    tmp_path, asked, codes, value, unit, span
):
    async with bench(tmp_path) as b:
        b.meter.press("R2")  # DC volts, on a range of its own
        if codes and value:
            b.meter.inputs = dict.fromkeys(b.meter.inputs, value)
        result = await b.call("measure", **asked)
        if codes is None:
            assert result.is_error and value in text(result)
            assert b.meter.written == [b"B\n"]
            return
        order = [b"B\n", f"T4{codes}\n".encode(), b"B\n"]
        taken = [b"T3\n", b"B\n"] if value else []
        assert b.meter.written == [*order, *taken, b"T1\n", b"B\n"], text(result)
        said = result.structured_content
        got = [(r["value"], r["unit"], r["range"]) for r in said["readings"]]
        assert got == ([(value, unit, span)] if value else [])
        assert said["before"]["range"] == 300
        kept = said["before"] | {k: v for k, v in asked.items() if k in said["before"]}
        if span:
            kept |= {"range": span, "autorange": codes.endswith("RA")}
        assert said["after"] == kept and said["stopped"] is None
        # Each code lost on its way: no reading, and what differs is said.
        codes = re.findall(r"[FRNZ](?:-?\d|A)", codes)
        for lost in ("T4", *codes):
            b.meter.loses = set()
            b.meter.press(*(OTHER.get(code, OTHER[code[0]]) for code in codes))
            b.meter.loses = {lost.encode()}
            said = (await b.call("measure", **asked)).structured_content
            assert said["readings"] == [] and " and not " in said["stopped"], lost
            if lost[0] in "FR":  # a range code means another range in another function
                assert "range" not in " ".join(said["sent"]), lost


CHANGED = "settings changed during the measurement: "
ON_3_V = {"function": "dc_volts", "range": 3}


def at(message, nth, act):
    """Do ``act`` as this message comes the nth time, or None before the meter talks."""

    def prepare(meter):
        seen = []

        def before(now):
            seen.extend([now] if now == message else [])
            if now == message and len(seen) == nth:
                act(meter)

        meter.before = before

    return prepare


def has(**values):
    return lambda meter: [setattr(meter, *each) for each in values.items()]


def press(*keys):
    return lambda meter: meter.press(*keys)


def sees(volts):
    return lambda meter: meter.inputs.update({DCV: volts, ACV: volts})


def rear_until_t3(meter):
    meter.front = False
    at(b"T3\n", 1, has(front=True))(meter)


UNSURE = "couldn't make sure that the meter measures by itself"
OVER = [None]
EXTENDED = b"\xe5\x17\0\0\x0a"  # extended ohms, which only another program sets
# What happens, the call, the values that it gives, and what it says.
EVENTS = [
    # Nothing old, and nothing in other settings
    (has(loses={b"T3"}), "measure", ON_3_V, None, "gave no reading within 8 s"),
    (at(b"T3\n", 1, press("F3")), "measure", ON_3_V, None, "is ohms_2w and not"),
    (at(b"T3\n", 2, press("F2")), "measure", ON_3_V, [1.23456], f"{CHANGED}function"),
    (at(b"B\n", 3, press("R2")), "measure", ON_3_V, None, "range is 300.0 and not 3.0"),
    (at(b"B\n", 3, press("T2")), "measure", ON_3_V, None, "trigger is external"),
    (at(b"T3\n", 2, sees(25.0)), "measure", VOLTS, [1.23456, 25.0, 25.0], ""),
    (at(None, 4, sees(2.5)), "read", {}, [2.5] * 3, ""),  # after the dropped one
    (at(b"B\n", 3, press("F2")), "read", {}, [1.23456], f"{CHANGED}function"),
    (
        at(b"B\n", 3, has(range=1)),
        "read",
        {},
        [1.23456] * 3,
        "",
    ),  # already the next one's
    (at(b"B\n", 3, has(loses={b"B"})), "read", {}, [1.23456], "isn't the status of a"),
    (has(loses={b"T1"}), "measure", ON_3_V, [1.23456] * 3, "may wait in hold"),
    (at(b"T1\n", 1, has(loses={b"B"})), "measure", ON_3_V, [1.23456] * 3, UNSURE),
    (press("T2"), "read", {}, None, "LOCAL, then INT TRIG"),
    # What the meter says of a reading
    (sees(-9.0), "measure", ON_3_V | {"digits": 5.5}, OVER * 3, "overload"),
    (sees(9.0), "measure", ON_3_V | {"digits": 4.5}, OVER * 3, "overload"),
    (sees(9.0), "measure", ON_3_V | {"digits": 3.5}, OVER * 3, "overload"),
    (has(errors=1), "measure", ON_3_V, [1.23456] * 3, "calibration is in doubt"),
    (at(b"B\n", 4, has(errors=1)), "read", {}, [1.23456] * 3, "is in doubt"),
    (has(_status=lambda: EXTENDED), "read", {}, [1.23456] * 3, "megohms of its own"),
    (has(cal_enabled=True), "read", {}, [1.23456] * 3, "CAL ENABLE switch is on"),
    (at(b"B\n", 2, has(errors=8)), "measure", ON_3_V, [1.23456] * 3, "slope error"),
    # The terminals
    (has(front=False, rear={DCV: 2.0}), "read", {}, [2.0] * 3, "its rear terminals"),
    (at(b"T3\n", 3, has(front=False)), "measure", ON_3_V, [1.23456] * 2 + [0], "moved"),
    (has(front=False), "measure", {"function": "dc_current"}, None, "none for current"),
    (rear_until_t3, "measure", {"function": "dc_current"}, [0.0123] * 3, "Set and"),
]


@pytest.mark.parametrize(("event", "tool", "asked", "values", "says"), EVENTS)
async def test_no_reading_is_old_or_in_other_settings_and_each_says_what_it_should(
    tmp_path, event, tool, asked, values, says
):
    async with bench(tmp_path) as b:
        event(b.meter)
        result = await b.call(tool, count=3, **asked)
        assert says in text(result) and result.is_error is (values is None)
        assert tool == "read" or b.meter.written[-2:] == [b"T1\n", b"B\n"]
        b.meter.before, b.meter.loses = lambda message: None, set()
        if tool == "read":
            assert {*b.meter.written} == {b"B\n"}
        kept = (await b.call("status")).structured_content["last_reading"]
        if values is None:  # nor does the status keep it
            assert kept is None and "1.23456" not in text(result)
            return
        said = result.structured_content
        assert [r["value"] for r in said["readings"]] == values
        for r in said["readings"]:
            assert r["range"] == (
                0.3 if r["unit"] == "A" else 30 if (r["value"] or 0) > 3 else 3
            )
        if tool == "measure":
            now = {"may wait in hold": "hold", UNSURE: None}.get(says, "internal")
            assert (said["after"] or {"trigger": None})["trigger"] == now
        assert kept == said["readings"][-1] and said["partial"] is (len(values) < 3)
