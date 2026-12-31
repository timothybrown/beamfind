"""HP's 3457A behind a network adapter, through the real service, the real VXI-11 transport
and a pretend adapter in memory."""

from contextlib import asynccontextmanager
from math import inf
from types import SimpleNamespace

import pytest

from beamfind import daemon
from beamfind.sim.hp3457a import AUTO, EXT, HOLD, MATHS, sim_adapter
from tests.conftest import FakeClock
from tests.test_benchfile import write_bench
from tests.test_server import connected, new_session, running, settle, text

pytestmark = pytest.mark.anyio

LINK, SERIAL = "gpib0,22", "0123456789ABCDEF"
ENTRY = f"""
[units.dmm]
driver = "hp3457a"
address = "192.0.2.10"
link = "{LINK}"
gateway_serial = "{SERIAL}"
unconfirmed = true
wiring_date = 2026-12-31
wiring = {{ volts = "supply CH1", current = "nothing", vm_comp = "nothing" }}
"""


@asynccontextmanager
async def bench(tmp_path, **has):
    """The service with the meter alone in its bench file, and a client."""
    clock = FakeClock()
    server = sim_adapter(LINK, SERIAL, clock=clock.monotonic, sleep=clock.sleep)
    vars(server.devices[LINK]).update(has)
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

        async def call(name, **arguments):
            result = await client.call_tool(f"dmm_{name}", arguments)
            await settle(app)
            return result

        meter = server.devices[LINK]
        yield SimpleNamespace(call=call, meter=meter, clock=clock, app=app)


def sets(meter):
    return [command for command in meter.received if not command.endswith("?")]


@pytest.mark.parametrize("name", ["HP3456A", "HP3488A", "+1.2345678E+00", ""])
async def test_what_isnt_a_3457a_gets_no_setting(tmp_path, name):
    async with bench(tmp_path, name=name) as b:
        for tool, asked in (("measure", {"function": "dc_volts"}), ("read", {})):
            assert (await b.call(tool, **asked)).is_error
        assert set(b.meter.received) == {"ID?"}
        # A reading in the name's place says nothing of another one, so it's asked again.
        b.meter.name = "HP3457A"
        assert (await b.call("read")).is_error is not name.startswith("+")


FIRST = "TRIG HOLD,INBUF OFF,TARM AUTO,NRDGS 1/AUTO,MEM OFF,OFORMAT ASCII,MATH OFF"
AC = "ACBAND 20"
FROM_CURRENT = {"range": 0.3, "signal": "current", "lowest_hz": 400}
# What's asked, what goes out for it behind FIRST, and the value, unit and range.
ORDERS = [
    ({"function": "dc_volts"}, "DCV AUTO,NPLC 10,DELAY", 1.5, "V", 3),
    (
        {"function": "dc_volts", "range": 0.03},
        "DCV 0.03,NPLC 10,DELAY",
        0.012,
        "V",
        0.03,
    ),
    (
        {"function": "dc_volts", "line_periods": 100},
        "DCV AUTO,NPLC 100,DELAY",
        25,
        "V",
        30,
    ),
    (
        {"function": "dc_volts", "autozero": False},
        "DCV AUTO,NPLC 10,AZERO OFF,DELAY",
        9,
        "V",
        30,
    ),
    ({"function": "dc_volts", "range": 3}, "DCV 3,NPLC 10,DELAY", None, "V", 3),
    (
        {"function": "ac_volts", "range": 300},
        f"{AC},ACV 300,NPLC 10,DELAY",
        230,
        "V",
        300,
    ),
    ({"function": "ac_dc_volts"}, f"{AC},ACDCV AUTO,NPLC 10,DELAY", 2, "V", 3),
    (
        {"function": "ohms_2w", "range": 3e9},
        "FIXEDZ OFF,OHM 3000000000,NPLC 10,DELAY",
        1e9,
        "ohm",
        3e9,
    ),
    ({"function": "ohms_4w"}, "FIXEDZ OFF,OHMF AUTO,NPLC 10,DELAY", 99, "ohm", 300),
    (
        {"function": "dc_current", "range": 3e-4},
        "DCI 0.0003,NPLC 10,DELAY",
        1e-4,
        "A",
        3e-4,
    ),
    ({"function": "dc_current", "range": 1.5}, "DCI 1.5,NPLC 10,DELAY", 1.2, "A", 1.5),
    ({"function": "ac_current"}, f"{AC},ACI AUTO,NPLC 10,DELAY", 0.5, "A", 1),
    ({"function": "ac_dc_current"}, f"{AC},ACDCI AUTO,NPLC 10,DELAY", 0.02, "A", 0.03),
    (
        {"function": "frequency"},
        f"FSOURCE ACV,{AC},FREQ AUTO,NPLC 10,DELAY",
        50,
        "Hz",
        None,
    ),
    (
        {"function": "period"} | FROM_CURRENT,
        "FSOURCE ACI,ACBAND 400,PER 0.3,NPLC 10,DELAY",
        *(0.001, "s", None),
    ),
    ({"function": "dc_volts", "range": 10}, None, "has no range of 10", None, None),
    ({"function": "ac_current", "range": 1.5}, None, "has no range of 1.5", None, None),
    (
        {"function": "dc_volts", "line_periods": 2},
        None,
        "no 2 line periods",
        None,
        None,
    ),
    ({"function": "dc_volts"} | FROM_CURRENT, None, "frequency and period", None, None),
]


@pytest.mark.parametrize(("asked", "sent", "value", "unit", "span"), ORDERS)
async def test_an_order_gives_a_new_reading_in_its_unit(
    tmp_path, asked, sent, value, unit, span
):
    async with bench(tmp_path) as b:
        b.meter.function, b.meter.fsource = "OHM", "ACDCI"
        measures = dict.fromkeys(("DCV", "ACV", "ACDCV", "OHM", "DCI", "ACI", "ACDCI"))
        measures |= dict.fromkeys(("FREQ", "PER"))
        b.meter.inputs = dict.fromkeys(measures, value if sent and value else 9.0)
        result = await b.call("measure", **asked)
        if sent is None:
            assert result.is_error and value in text(result) and sets(b.meter) == []
            return
        said = result.structured_content
        [reading] = said["readings"]
        got = [reading.get(name) for name in ("value", "unit", "range", "function")]
        assert got == [value, unit, span, asked["function"]], text(result)
        assert reading["validity"] == ("ok" if value is not None else "overload")
        order = [c.replace("/", ",") for c in f"{FIRST},{sent}".split(",")]
        [chosen] = [c for c in order if c.split()[0] in (*measures, "OHMF")]
        assert sets(b.meter) == [*order, "TRIG SYN", "TRIG AUTO"]
        b.meter.received.clear()
        await b.call("measure", **asked, count=2)
        assert sets(b.meter)[-4:] == ["TRIG SYN", chosen, "TRIG SYN", "TRIG AUTO"]
        assert said["stopped"] is None and b.meter.trig == AUTO
        # Each command that the meter doesn't know: no reading, and it says so.
        for lost in {command.split()[0] for command in order} - {"TRIG"}:
            b.meter.refuses, b.meter.errors = {lost}, 0
            said = (await b.call("measure", **asked)).structured_content
            assert said["readings"] == [] and "doesn't know a comm" in said["stopped"]
            assert b.meter.trig == AUTO


V = {"function": "dc_volts"}


def has(**values):
    return lambda meter: [setattr(meter, *each) for each in values.items()]


def at(command, nth, act):
    """Do ``act`` just before this command comes the nth time. "" is a request."""

    def prepare(meter):
        seen = []

        def before(now):
            seen.extend([now] if now == command else [])
            if now == command and len(seen) == nth:
                act(meter)

        meter.before = before

    return prepare


def volts(value, then):
    return lambda meter: (meter.inputs.update(DCV=value), then(meter))


def loses_errors(meter):
    """A reading takes the place of the first answer to ERR?, and not of the next."""
    meter.errors, meter.nplc = 512, 0.1
    at("ERR?", 1, has(nplc=10.0))(meter)


FAST = has(nplc=0.1)


def stored(meter):
    meter.storing, meter.trig = True, HOLD
    meter.memory.extend([b"+9.9999999E+00\r\n"] * 3)


def stores(meter):
    stored(meter)
    meter.trig = AUTO


def nulled(meter):
    meter.math, meter.offset = (MATHS["NULL"], MATHS["DB"]), 1.0


KEPT = [1.5] * 3
# What happens, the call, the values that it gives, and what it says.
EVENTS = [
    (stored, "measure", V, KEPT, "memory has 3 readings"),
    # So fast that its readings take the place of its answers
    (at("TRIG?", 1, FAST), "measure", V, KEPT, ""),
    (at("TERM?", 1, FAST), "read", {}, None, "take the place of its answers"),
    (at("TERM?", 1, FAST), "status", {}, None, "take the place of its"),
    # Readings that would do for an answer
    (volts(5.0, at("TRIG?", 1, FAST)), "measure", V, [5.0] * 3, ""),
    (volts(0.0, at("TERM?", 1, FAST)), "read", {}, None, "take the place of its"),
    (at("ERR?", 1, loses_errors), "read", {}, KEPT, "may have been lost"),
    (has(long_answers=True), "read", {}, KEPT, "No unit"),
    (at("RANGE?", 1, has(fixed_range=3.03)), "measure", V, KEPT, ""),
    (has(format="SINT", buffered=True, trig=EXT, tarm=HOLD), "measure", V, KEPT, ""),
    (has(nrdgs=(5, EXT), delay=9.0), "measure", V, KEPT, ""),
    (
        nulled,
        "measure",
        V,
        KEPT,
        "math (NULL and DB), which MATH CONT,CONT brings back",
    ),
    (
        lambda m: (has(fixedz=1)(m), m.inputs.update(OHM=inf)),
        *("measure", {"function": "ohms_2w"}, [None] * 3, "fixed input of 10 megohms"),
    ),
    # Somebody at the panel
    (at("DCV AUTO", 3, has(function="OHM")), "measure", V, KEPT, ""),
    (at("", 2, has(math=(MATHS["DB"], 0))), "measure", V, [1.5], "chose math (DB)"),
    (
        at("", 2, has(fixed_range=30.0)),
        *("measure", V | {"range": 3}, [1.5], "chose another range"),
    ),
    (
        at("ERR?", 3, has(trig=AUTO)),
        "measure",
        V,
        [1.5],
        "trigger event reads 1 and not 5",
    ),
    (has(mute=True), "measure", V, None, "gave no reading within"),
    (at("TRIG AUTO", 1, has(refuses={"TRIG"})), "measure", V, KEPT, "may stand still"),
    # What the meter says
    (has(errors=1), "measure", V, KEPT, "a hardware error. AUXERR?"),
    (has(errors=512), "measure", V, KEPT, "isn't calibrated"),
    (has(errors=1024 + 16), "read", {}, KEPT, "needs its autocal"),
    (has(terminals=2), "measure", V, KEPT, "its rear terminals"),
    (has(terminals=0), "measure", V, None, "all its terminals switched off"),
    (has(card=44491, scan=4), "measure", V, None, "list of channels to scan"),
    (has(card=44491, scan=4, trig=EXT), "measure", V, None, "of channels to scan"),
    (has(card=44491), "read", {}, KEPT, "No unit"),
    # ``read`` sends no setting
    (has(), "read", {}, KEPT, "No unit"),
    (has(delay=9.0), "read", {}, KEPT, "No unit"),  # one is under way as it begins
    (has(has_end=True), "read", {}, KEPT, "No unit"),
    (nulled, "read", {}, [2.0065] * 3, "math changed it: NULL and DB"),
    (stores, "read", {}, None, "readings in its own memory"),
    (has(trig=HOLD), "read", {}, None, "doesn't measure by itself"),
    (has(tarm=HOLD), "read", {}, None, "doesn't measure by itself"),
    (has(nrdgs=(1, EXT)), "read", {}, None, "doesn't measure by itself"),
    (has(format="SINT"), "read", {}, None, "didn't finish in time"),
    (stored, "status", {}, None, "It can't say its function"),
]


@pytest.mark.parametrize(("event", "tool", "asked", "values", "says"), EVENTS)
async def test_no_reading_is_old_or_wrong_and_each_says_what_it_should(
    tmp_path, event, tool, asked, values, says
):
    async with bench(tmp_path) as b:
        event(b.meter)
        b.clock.sleep(20)  # so a reading waits
        kept, trigger = len(b.meter.memory), b.meter.trig
        began = b.clock.monotonic()
        result = await b.call(
            tool, **asked, **({} if tool == "status" else {"count": 3})
        )
        assert says in text(result), text(result)
        assert ("stand still" in text(result)) is ("stand still" in says)
        assert result.is_error is (values is None and "can't say" not in says), text(
            result
        )
        assert len(b.meter.memory) >= kept
        if tool == "measure" and "stand still" not in says and b.meter.received[-1:]:
            assert b.meter.trig == (trigger if "to scan" in says else AUTO)
        else:
            assert tool == "measure" or sets(b.meter) == []
        if values is None:
            return
        readings = result.structured_content["readings"]
        got = [reading["value"] for reading in readings]
        assert got == [v if v is None else pytest.approx(v, rel=1e-3) for v in values]
        assert all(at >= began for *_, at in b.meter.taken[-len(values) :])
        if tool == "read":
            assert {reading["unit"] for reading in readings} == {None}
