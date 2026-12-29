"""What Keithley's 195A has beyond the 197: a function that a message can choose, current too if
it has the option. The rest is in ``test_keithley197.py``."""

import pytest

from beamfind.meter.driver import MAY_HAVE_OPENED
from beamfind.sim.keithley_x import DCA, DCV, OHM
from tests.instruments.test_keithley197 import bench, text

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize(
    ("panel", "asked", "sent", "expected"),
    [
        ({}, {"function": "dc_volts"}, "F0R0S6P0B0G4T0X", (1.5, "V", "auto")),
        (
            {"range": 3},
            {"function": "dc_volts", "range": 2, "digits": 4.5, "average": 16},
            "F0R3S5P0B0G4T0X",
            (1.5, "V", 2),
        ),
        (
            {"function": OHM, "range": 7},
            {"function": "ac_volts", "range": 700, "digits": 3.5},
            "F1R6S0P0B0G4T0X",
            (120, "V", 700),
        ),
        (
            {},
            {"function": "ohms", "average": 8},
            "F2R0S9P0B0G4T0X",
            (1e6, "ohm", "auto"),
        ),
        ({"DCV": 2.5}, {"function": "dc_volts", "range": 2}, "F0R3S6P0B0G4T0X", None),
        (
            {},
            {"function": "dc_volts", "rel": True},
            "F0R0S6P0Z0B0G4T0X Z1X",
            (0, "V", "auto"),
        ),
        ({"trigger": 0}, {"function": "dc_volts"}, "F0R0S6P0B0G4X", (1.5, "V", "auto")),
        # In auto its word may have the range in use, as a 197A's has.
        (
            {"range_in_use": 1},
            {"function": "dc_volts"},
            "F0R0S6P0B0G4T0X",
            (1.5, "V", 2),
        ),
        # FILTER at the panel: one from before the call takes 4 s, and is still under way.
        (
            {"filter": 1},
            {"function": "dc_volts"},
            "F0R0S6P0B0G4T0X",
            (1.5, "V", "auto"),
        ),
        # Into current the function goes alone, and then with all that's asked for.
        (
            {},
            {"function": "dc_current", "range": 2},
            "F3X F3R6S6P0B0G4T0X",
            (0.0123, "A", 2),
        ),
        (
            {"ACA": 1.5e-4},
            {"function": "ac_current", "range": 2e-4},
            "F4X F4R2S6P0B0G4T0X",
            (1.5e-4, "A", 2e-4),
        ),
        (
            {"function": DCA, "range": 2, "DCA": 1.5e-3},
            {"function": "dc_current", "range": 2e-3},
            "F3R3S6P0B0G4T0X",
            (1.5e-3, "A", 2e-3),
        ),
        (
            {"function": DCA, "range": 3},
            {"function": "dc_current", "range": 2e-3},
            "F3R3S6P0B0G4T0X",
            None,
        ),
        # While it settles, one waits in the meter and the next one has begun already.
        (
            {"trigger": 0, "DCA": 5e-3},
            {"function": "dc_current", "range": 0.02},
            "F3X F3R4S6P0B0G4X",
            (5e-3, "A", 0.02),
        ),
        (
            {"function": DCA},
            {"function": "dc_volts"},
            "F0R0S6P0B0G4T0X",
            (1.5, "V", "auto"),
        ),
        (
            {},
            {"function": "ac_current", "range": 2e-5},
            "",
            "2e-05 isn't a range of ac_current",
        ),
        (
            {},
            {"function": "ac_volts", "range": 0.02},
            "",
            "0.02 isn't a range of ac_volts",
        ),
        (
            {},
            {"function": "dc_volts", "digits": 3.5, "average": 2},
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
        if (
            panel.get("function") == OHM
        ):  # with a baseline, and what's asked for has none
            b.meter.baseline = OHM, 5.0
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
        amps = asked["function"] == "dc_current"
        value, unit, now = expected or (None, *(("A", 2e-3) if amps else ("V", 2)))
        # Not if it was in that function and range before.
        moved = "F3X" in sent or "F4" in sent or panel.get("function") == DCA
        moved &= panel.get("range") != 3 or not amps
        assert (MAY_HAVE_OPENED in text(result)) is moved
        close = value and pytest.approx(value, rel=1e-4)
        assert reading["value"] == close
        assert (reading["unit"], said["range"]) == (unit, now)
        assert not reading["may_be_arbitrarily_old"] and b.meter.running
        assert said["digits"] == asked.get("digits", 5.5)
        assert ("was in ohms" in text(result)) is (panel.get("function") == OHM)


@pytest.mark.parametrize("why", ["temperature", "unreadable", "no option"])
async def test_where_the_function_is_not_the_one_asked_for_no_other_setting_goes_out(
    tmp_path, why
):
    """A range of current would be one of volts then."""
    async with bench(tmp_path, "195A") as b:
        b.meter.option = why != "no option"
        if b.meter.option:
            digit = "6" if why == "temperature" else "x"
            b.meter.sends = [f"195A 6{digit}00002000100403=:".encode()]
        written = len(b.meter.written)
        refused = await b.call("measure", function="dc_current", range=2e-5)
        assert refused.is_error and not refused.structured_content, text(refused)
        sent = [m for m in b.meter.written[written:] if m != b"U0X\n"]
        assert sent == ([] if b.meter.option else [b"F3X\n"])
        says = "Beamfind only listens" if b.meter.option else "Model 1950 option"
        assert says in text(refused) and b.meter.function == DCV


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
        result = await b.call("measure", function="dc_volts", count=9, **asked)
        if takes_s is None:
            assert result.is_error and "15 s for each reading" in text(result)
            assert len(b.meter.written) == written
            # Another program's rate with the filter, and one is under way.
            b.meter.speed, b.meter.filter = 9, 1
            result = await b.call("measure", function="dc_volts")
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
