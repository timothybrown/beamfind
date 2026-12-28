"""What Keithley's 195A has beyond the 197: a function that a message can choose, and current
that none may touch. The rest is in ``test_keithley197.py``."""

import pytest

from beamfind.sim.keithley_x import ACA, DCA, OHM
from tests.instruments.test_keithley197 import bench, text

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize(
    ("panel", "asked", "sent", "expected"),
    [
        ({}, {"function": "VDC"}, "F0R0S6P0B0G4T0X", (1.5, "V", "auto")),
        (
            {"range": 3},
            {"function": "VDC", "range": "2V", "digits": 4.5, "average": 16},
            "F0R3S5P0B0G4T0X",
            (1.5, "V", "2V"),
        ),
        (
            {"function": OHM, "range": 7},
            {"function": "VAC", "range": "700V", "digits": 3.5},
            "F1R6S0P0B0G4T0X",
            (120, "V", "700V"),
        ),
        (
            {},
            {"function": "OHMS", "average": 8},
            "F2R0S9P0B0G4T0X",
            (1e6, "ohm", "auto"),
        ),
        ({"DCV": 2.5}, {"function": "VDC", "range": "2V"}, "F0R3S6P0B0G4T0X", None),
        (
            {},
            {"function": "VDC", "rel": True},
            "F0R0S6P0Z0B0G4T0X Z1X",
            (0, "V", "auto"),
        ),
        ({"trigger": 0}, {"function": "VDC"}, "F0R0S6P0B0G4X", (1.5, "V", "auto")),
        # In auto its word may have the range in use, as a 197A's has.
        ({"range_in_use": 1}, {"function": "VDC"}, "F0R0S6P0B0G4T0X", (1.5, "V", "2V")),
        # FILTER at the panel: one from before the call takes 4 s, and is still under way.
        ({"filter": 1}, {"function": "VDC"}, "F0R0S6P0B0G4T0X", (1.5, "V", "auto")),
        ({}, {"function": "VAC", "range": "20mV"}, "", "20mV isn't a range of VAC"),
        (
            {},
            {"function": "VDC", "digits": 3.5, "average": 2},
            "",
            "3.5 digits and an average of 2",
        ),
    ],
)
async def test_measure_sends_every_setting_and_gives_only_what_began_after_that(
    tmp_path, panel, asked, sent, expected
):
    """The meter keeps an old reading, and one that begins right after a change of function
    is wrong. The user's filter and rate were others."""
    async with bench(tmp_path, "195A") as b:
        panel = dict(panel)
        b.meter.filter = panel.pop("filter", 3)
        b.meter.range_in_use = panel.pop("range_in_use", False)
        b.meter.trigger = woke = panel.pop("trigger", 6)
        b.clock.sleep(5)
        b.meter.panel(**({"DCV": 1.5, "ACV": 120.0, "OHM": 1e6} | panel))
        b.meter.source = 1
        if "function" in panel:  # which has a baseline, and what's asked for has none
            b.meter.baseline = panel["function"], 5.0
        written = len(b.meter.written)
        result = await b.call("measure", **asked)
        messages = [m.decode().strip() for m in b.meter.written[written:]]
        if not sent:
            assert result.is_error and expected in text(result), text(result)
            assert messages == []
            return
        assert [m for m in messages if m != "U0X"] == sent.split()
        assert ("on the external trigger before" in text(result)) is (woke == 6)
        # It's asked right before each of them.
        assert all(messages[messages.index(m) - 1] == "U0X" for m in sent.split())
        said = result.structured_content
        [reading] = said["readings"]
        value, unit, now = expected or (None, "V", "2V")
        close = value and pytest.approx(value, rel=1e-4)
        assert reading["value"] == close
        assert (reading["unit"], said["range"]) == (unit, now)
        assert not reading["may_be_arbitrarily_old"] and b.meter.running
        assert said["digits"] == asked.get("digits", 5.5)
        assert ("was in OHMS" in text(result)) is (panel.get("function") == OHM)


@pytest.mark.parametrize("function", [DCA, ACA])
@pytest.mark.parametrize("when", [0, 1, 3, "temperature", "unreadable"])
async def test_in_current_no_setting_reaches_it_and_it_is_only_listened_to(
    tmp_path, when, function
):
    """AMPS is pressed before the call, before Z1 or after it."""
    async with bench(tmp_path, "195A") as b:
        say, talks = b.meter.say, []

        def pressed(size, wait_s):
            talks.extend([1] * (b.meter.trigger == 0))
            if len(talks) == when:
                b.meter.panel(function=function)
            return say(size, wait_s)

        b.meter.say = pressed
        if isinstance(when, str):
            digit = "6" if when == "temperature" else "x"
            b.meter.sends = [f"195A 6{digit}00002000100403=:".encode()] * 2
        elif not when:  # and the word after it is an old one
            b.meter.panel(function=function)
            now = b.meter._word().encode("latin-1")
            b.meter.sends = [now, b"195A 6000002000100403=:"]
        written = len(b.meter.written)
        refused = await b.call("measure", function="VDC", rel=True)
        assert refused.is_error and not b.meter.disturbed, text(refused)
        sent = [m for m in b.meter.written[written:] if m != b"U0X\n"]
        assert len(sent) == {1: 1, 3: 2}.get(when, 0)
        # It says nothing of a Z1 that never went out.
        assert "ZERO may still be on" not in text(refused)
        if isinstance(when, str):
            return
        assert when or "in current, where Beamfind only listens" in text(refused)
        b.meter.say, b.meter.sends = say, []
        status = (await b.call("status")).structured_content
        assert status["function"] == ("ADC" if function == DCA else "AAC")
        [_, last] = (await b.call("read")).structured_content["readings"]
        assert last["unit"] == "A" and last["may_be_arbitrarily_old"]
        assert not b.meter.disturbed
        assert b.meter.function == function


@pytest.mark.parametrize(
    ("asked", "takes_s"),
    [
        ({"average": 8}, 0.9),
        ({"filter": True}, 7.3),
        ({"digits": 4.5}, 1),  # it keeps a filter of its own, of 32 readings
        ({"digits": 4.5, "average": 4, "filter": True}, 7.7),
        ({"average": 2, "filter": True}, None),
    ],
)
async def test_a_slow_reading_is_waited_for_and_one_too_slow_for_a_call_is_refused(
    tmp_path, asked, takes_s
):
    async with bench(tmp_path, "195A") as b:
        own, put = takes_s == 1, b.meter._set
        b.meter._set = lambda letter, digit: own and letter == "P" or put(letter, digit)
        began, written = b.clock.monotonic(), len(b.meter.written)
        result = await b.call("measure", function="VDC", count=9, **asked)
        if takes_s is None:
            assert result.is_error and "15 s for each reading" in text(result)
            assert len(b.meter.written) == written
            # Another program's rate with the filter, and one is under way.
            b.meter.speed, b.meter.filter = 9, 1
            result = await b.call("measure", function="VDC")
            assert result.is_error and "about 58 s for each reading" in text(result)
            assert {*b.meter.written[written:]} == {b"U0X\n"}
            return
        said = result.structured_content
        assert not result.is_error and said["partial"] is (takes_s > 5), text(result)
        assert {r["value"] for r in said["readings"]} == {1.23456}
        assert ("not all as asked" in text(result)) is own
        spent = b.clock.monotonic() - began
        assert spent > takes_s * said["samples"]
        assert (
            spent - 2 * takes_s < 45
        )  # when the last one, and the one after it, began
        assert b.meter.running and (await b.call("read")).is_error is False
