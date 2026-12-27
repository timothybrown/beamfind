"""HP's 5335A behind a network adapter, through the real service, the real VXI-11
transport and a pretend adapter in memory."""

import asyncio
import threading
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from beamfind import daemon
from beamfind.instruments.base import CallContext
from beamfind.instruments.hp5335a import _own_reading, _parse
from beamfind.sim.hp5335a import Signal, sim_adapter
from beamfind.sim.vxi11 import SimAnswerer
from beamfind.workers import Authority
from tests.conftest import FakeClock
from tests.test_benchfile import write_bench
from tests.test_server import (
    connected,
    current_session,
    new_session,
    running,
    settle,
    text,
)

pytestmark = pytest.mark.anyio

LINK, SERIAL = "gpib0,2", "0123456789ABCDEF"
ENTRY = f"""
[units.counter]
driver = "hp5335a"
address = "192.0.2.10"
link = "{LINK}"
gateway_serial = "{SERIAL}"
unconfirmed = true
wiring_date = 2026-12-25
wiring = {{ input_a = "the generator", input_b = "nothing", rear = "nothing" }}
"""
FIXED = "WA0SR0SO0DR0MD0SD0SM0SS0RH0XE0CY1CO0GM0"
firmwares = pytest.mark.parametrize("firmware", ["1.0", "1.1"])


@asynccontextmanager
async def bench(tmp_path, firmware="1.0"):
    """The service with the counter alone in its bench file, and a client."""
    clock = FakeClock()
    server = sim_adapter(LINK, SERIAL, clock=clock.monotonic, sleep=clock.sleep)
    counter = server.devices[LINK]
    counter.firmware = firmware
    app = daemon.build_app(
        write_bench(tmp_path, ENTRY),
        drivers_dir=tmp_path / "drivers",
        simulate=True,
        sims={"counter": server},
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

        async def measure(**arguments):
            return await call("counter_measure", **{"max_v": 3.3, **arguments})

        yield SimpleNamespace(
            app=app,
            server=server,
            counter=counter,
            clock=clock,
            call=call,
            measure=measure,
        )


def values(result) -> list:
    assert not result.is_error, text(result)
    return [(r["value"], r["unit"]) for r in result.structured_content["readings"]]


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (b"F   +999.999607E+03\r", ("F", 999999.607)),
        (b"SF   +999.999607E+03\r", ("F", 999999.607)),  # firmware 1.1
        (b"S         +.001E+00\r", ("S", 0.001)),  # firmware 1.0
        (b"B        +0.500E+00\r", ("B", 0.5)),
        (b"T          +12.E+03\r", ("T", 12000)),
        (b"        +12.500E+00\r", (" ", 12.5)),  # 1/time, a duty cycle or a phase
        (b"S       +12.500E+00\r", ("S", 12.5)),
        (b"T       +12.500E+00", None),
        (b"F  +999.999607E+03\r", None),
        (b"Q   +999.999607E+03\r", None),
        (b"F              E+03\r", None),
        (b"F             +E+03\r", None),
        (b"F   +999.9x9607E+03\r", None),
        (b"+1.234567E+0\r", None),
    ],
)
async def test_only_a_reading_is_taken_for_a_number(reply, expected):
    assert _parse(reply) == expected
    assert (_own_reading(reply) is None) == (expected is None)


@pytest.mark.parametrize(
    ("asked", "sent"),
    [
        ({}, "FN1 {} GA.1 BZ0BX1 AS0AA0AX0AF0AZ0 TR0AP1BP1AU1|RE"),
        (
            {"input": "B", "impedance": "50ohm", "slope": "-", "gate_s": 1},
            "FN17 {} GA1 AZ0AX1 BS1BA0BX0BF0BZ1 TR0AP1BP1AU1|RE",
        ),
        (
            {"max_v": 24, "coupling": "AC", "lowpass": True, "trigger": -1.7},
            "FN1 {} GA.1 BZ0BX1 AS0AA1AX1AF1AZ0 AP0BP0AU0TR1|AT -0.17|RE",
        ),
        (
            {"function": "period", "gate_s": 0.01},
            "FN9 {} GA.01 BZ0BX1 AS0AA0AX0AF0AZ0 TR0AP1BP1AU1|RE",
        ),
        (
            {"function": "total", "count": 2, "trigger": 1},
            "FN3 {} GA.1 BZ0BX1 AS0AA0AX0AF0AZ0 AP0BP0AU0TR1|AT 1|CY3WA1RE|RE",
        ),
        (
            {"function": "trigger_levels", "input": "B", "max_v": 5},
            "FN17 {} GA.1 AZ0AX1 BS0BA0BX0BF0BZ0 TR0AP1BP1AU1|WA1FN14",
        ),
        ({"function": "total", "input": "B"}, "on input A only"),
        ({"gate_s": 0.5}, "no gate of 0.5 s"),
        ({"trigger": 5.1}, "outside -5 to 5 V"),
        ({"max_v": True}, "valid number"),
        ({"trigger": 51, "max_v": 50}, "outside -50 to 50 V"),
    ],
)
async def test_an_order_has_every_setting_and_a_wrong_one_sends_nothing(
    tmp_path, asked, sent
):
    async with bench(tmp_path) as b:
        b.counter.connect("A", Signal(1000, -3.3, 3.3))
        b.counter.connect("B", Signal(1000, -3.3, 3.3))
        result = await b.measure(**asked)
        written = [message.decode().strip() for message in b.counter.written]
        if "FN" not in sent:
            assert result.is_error and sent in text(result) and not written
            return
        ends = "AZ0BZ0FN1WA0CY1" if "WA1" in sent else "AZ0BZ0"
        expected = [
            part if part.startswith("AT") else part.format(FIXED).replace(" ", "")
            for part in sent.split("|")
        ]
        assert written == [*expected, ends]
        assert values(result) and not b.counter.error and not b.counter.hung
        given = result.structured_content["trigger"]
        assert given == asked.get("trigger", "auto")


@pytest.mark.parametrize("fails", [None, "no signal", "refused", "link lost"])
async def test_50_ohms_is_only_for_up_to_5_v_and_only_during_the_call(tmp_path, fails):
    async with bench(tmp_path) as b:
        b.counter.connect("A", Signal(1000, 0, 24))
        for wrong in (
            {"max_v": 5.1, "impedance": "50ohm"},
            {"max_v": 5.1, "impedance": "50ohm", "attenuator": "x10"},
            {"max_v": 24, "attenuator": "x1"},
            {"max_v": 51},
        ):
            refused = await b.measure(**wrong)
            assert refused.is_error and "'the generator'" in text(refused)
        assert b.counter.written == []
        b.counter.connect("A", Signal(1000, 0, 5) if fails != "no signal" else None)
        if fails == "link lost":
            hear = b.counter.hear

            def lost(data, end):
                if data.startswith(b"RE"):
                    b.server.spoil = lambda answer: None
                return hear(data, end)

            b.counter.hear = lost
        if fails == "refused":  # so it goes on with what the panel had
            b.counter.panel(FN=9, TR=1, AT=1)
            b.counter.refuses = {b"FN1"}
        result = await b.measure(max_v=5, impedance="50ohm")
        assert result.is_error is (fails is not None)
        assert ("another kind of reading" in text(result)) is (fails == "refused")
        still = b.counter.settings["AZ"] == 1
        assert still is (fails == "link lost")
        assert ("may still have 50 ohms" in text(result)) is still
        assert not b.counter.damaged
        # Until a call has set it back, everything says so.
        b.counter.refuses, b.counter.hear = (
            set(),
            type(b.counter).hear.__get__(b.counter),
        )
        b.counter.connect("A", Signal(1000, -1, 3))
        for name in ("counter_status", "counter_read", "bench_status"):
            after = await b.call(name)
            assert not after.is_error, text(after)
            said = f"{text(after)} {after.structured_content}"
            assert ("may still have 50 ohms" in said) is still, name
        assert "may still" not in text(await b.measure())
        assert "may still" not in text(await b.call("counter_status"))


@firmwares
async def test_each_result_is_of_a_measurement_begun_after_the_settings(
    tmp_path, firmware
):
    """And in them: the panel had math on, a slow gate and another signal."""
    async with bench(tmp_path, firmware) as b:
        extra = 0.0015 if firmware == "1.0" else 0.0002
        total = round(2000 * (0.1 + extra))
        for asked, expected in (
            ({}, [(2000, "Hz")] * 3),
            ({"trigger": 1.5}, [(2000, "Hz")] * 3),
            ({"function": "period"}, [(0.0005, "s")] * 3),
            ({"function": "total"}, [(total, "counts")] * 3),
            ({"function": "trigger_levels"}, [(1.15, "V"), (0, "V")]),
            ({"function": "trigger_levels", "trigger": 0.5}, [(0.5, "V"), (0, "V")]),
        ):
            b.counter.panel(FN=1, MD=1, GA=6, WA=0, CY=1, TR=1, AU=0)
            b.counter.connect("A", Signal(1000, -1, 3.3))
            b.clock.sleep(5.5)
            b.counter.signals["A"] = Signal(2000, -1, 3.3)
            result = await b.measure(**asked)
            assert values(result) == expected, asked
            assert ("don't work out a frequency" in text(result)) is (
                asked.get("function") == "total"
            )
        # What it does afterwards is right on both, and only listening sends nothing.
        sent = len(b.counter.written)
        assert values(await b.call("counter_read", count=2)) == [(2000, "Hz")] * 2
        assert len(b.counter.written) == sent


@firmwares
async def test_silence_gives_no_number_and_the_next_call_works(tmp_path, firmware):
    async with bench(tmp_path, firmware) as b:
        b.counter.connect("A", None)
        silent = await b.call("counter_read")
        assert silent.is_error and "TRIGGER light" in text(silent)
        assert b.counter.written == []
        # Nothing but the question for its settings goes to what doesn't answer as one.
        for answer in (b"", b"+1.234567E+0\r\n"):
            other = SimAnswerer({b"PQ\n": answer})
            b.server.devices[LINK] = other
            assert "No setting was sent" in text(await b.measure())
            assert other.heard == [b"PQ\n"]
        b.server.devices[LINK] = b.counter
        silent = await b.measure()
        assert silent.is_error and "TRIGGER light" in text(silent)
        assert b.counter.written[0] == b"PQ\n"
        # With auto trigger B hears nothing either, for A's sake (bench).
        b.counter.connect("B", Signal(1000, -1, 1))
        silent = await b.measure(input="B")
        assert silent.is_error and "Give the level in volts" in text(silent)
        heard = await b.measure(input="B", trigger=0, count=1)
        assert values(heard) == [(1000, "Hz")]
        total = await b.measure(function="total", count=1)
        if firmware == "1.0":
            assert total.is_error and "no total of 0" in text(total)
        else:
            assert values(total) == [(0, "counts")]
        b.counter.connect("A", Signal(1000, -1, 3.3))
        assert values(await b.measure(count=1)) == [(1000, "Hz")]
        # A new connection may lead to something else.
        b.server.devices[LINK] = other = SimAnswerer({})
        b.server.hang_up()
        for _ in range(2):
            assert (await b.measure()).is_error
        assert set(other.heard) == {b"PQ\n"}


async def test_a_slow_gate_doesnt_fail_the_first_call(tmp_path):
    """Asked while it measures, the counter would send the reading and not its settings."""
    async with bench(tmp_path) as b:
        b.counter.panel(GA=6.45, FN=1)
        b.counter.connect("A", Signal(1000, -1, 3.3))
        assert values(await b.measure(count=1)) == [(1000, "Hz")]


async def test_a_call_given_up_in_its_first_wait_puts_no_50_ohms_on(tmp_path):
    async with bench(tmp_path) as b:
        b.counter.connect("A", None)
        waits, go_on = threading.Event(), threading.Event()

        def sleep(seconds):
            if seconds > 1:
                waits.set()
                assert go_on.wait(5)
            b.clock.sleep(seconds)

        b.server.sleep = sleep
        info = current_session.get()
        who = Authority(info.token, info.label, "none")
        tool = b.app.registry.get("counter_measure")
        asked = tool.input_model(max_v=3.3, impedance="50ohm")
        call = asyncio.create_task(
            tool.handler(CallContext(info, b.app, who, None), asked)
        )
        assert await asyncio.to_thread(waits.wait, 5)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        go_on.set()
        await settle(b.app)
        assert b"AZ1" not in b"".join(b.counter.written)


async def test_what_may_be_wrong_with_a_number_is_said(tmp_path):
    async with bench(tmp_path) as b:
        for hz, asked, word in (
            (1000, {}, None),
            (150e6, {}, None),
            (150e6, {"input": "B"}, "30 Hz to 1e+08 Hz"),
            (150e3, {"coupling": "AC", "impedance": "50ohm"}, "200000 Hz to"),
            (150e3, {"lowpass": True}, "to 100000 Hz"),
            (10, {}, "30 Hz to"),
            (10, {"trigger": 1}, None),
        ):
            b.counter.connect("A", Signal(hz, -3, 3))
            b.counter.connect("B", Signal(hz, -3, 3))
            said = text(await b.measure(**asked))
            assert ("a reading lies outside" in said) is (word is not None), (hz, asked)
            assert word is None or word in said
            assert "confirms no setting" in said and "differ by more" not in said

        began = b.clock.monotonic()

        class Drifting(Signal):
            hz = property(
                lambda self: 1000 * (b.clock.monotonic() - began + 1), lambda *_: None
            )

        b.counter.connect("A", Drifting(0, -3, 3))
        assert "differ by more than 0.1 %" in text(await b.measure())
