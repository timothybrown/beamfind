"""The simulated HP 3478A against its manuals' own tables, byte for byte, since a driver and
its simulator could share a wrong reading of them."""

import pytest
from conftest import INTERNAL, FakeClock, sim_assumptions

from beamfind.sim.hp3478a import Sim3478A

SOURCES = "(OM ", "(SM ", "the listing", "owner's program", "uess"
# Settings, the input, the first byte of the status (OM 61), the reading (SM 3-13), and how
# long it takes (SM 1-2 and 1-3).
TABLE = [
    (b"F1R-2N5Z1", 0.0123456, 0b001_001_01, b"+12.3456E-3", 1 / 2.3),
    (b"F1R2N4Z1", -123.456, 0b001_101_10, b"-123.460E+0", 1 / 20),
    (b"F2R-1N3Z1", 0.25, 0b010_001_11, b"+250.000E-3", 1 / 1.4),
    (b"F2R0RAN5Z1", 25.0, 0b010_010_01, b"+25.0000E+0", 1.6),  # from 3 V, one up
    (b"F3R4N5Z1", 12345.0, 0b011_100_01, b"+12.3450E+3", 1 / 2.3),
    (b"F4R7N5Z1", 2e7, 0b100_111_01, b"+20.0000E+6", 1 / 2.3 + 0.3),
    (b"F5R0N5Z1", -1.5, 0b101_010_01, b"-1.50000E+0", 1 / 2.3),
    (b"F6R-1N5Z1", 0.1, 0b110_001_01, b"+100.000E-3", 1.0),
    # A range that the function lacks (OM 59), and an overload at each number of digits
    (b"F5R7N5Z1", 9.0, 0b101_010_01, b"+9.99999E+9", 1 / 2.3),
    (b"F2R-2N4Z1", -9.0, 0b010_001_10, b"+9.99990E+9", 1 / 1.4),
    (b"F3R-1N3Z1", 5e3, 0b011_001_11, b"+9.99900E+9", 1 / 60),
]


def test_it_answers_as_its_manuals_have_it():
    clock = FakeClock()

    def said(meter, message, wait_s=8.0):
        meter.hear(message + b"\r\n", True)
        return meter.say(64, wait_s)

    for settings, value, first, reading, takes_s in TABLE:
        meter = Sim3478A(clock=clock.monotonic)
        meter.inputs = dict.fromkeys(meter.inputs, value)
        clock.sleep(5)  # a reading waits by now, and B takes its place
        assert len(said(meter, b"B")[1]) == 5 and meter.say(64, 0.0) is None
        second = 0b0001_0100 | (b"RA" in settings) << 1
        status = bytes((first, second, 0, 0, 10))
        assert said(meter, b"T4" + settings + b"B") == (0.0, status, True), settings
        assert meter.say(64, 8.0) is None  # hold
        after, message, ended = said(meter, b"T3")
        assert (message, ended) == (reading + b"\r\n", True), settings
        assert after == pytest.approx(takes_s), settings
    # T4 ends a measurement, a wrong code leaves no trace, and B clears the errors.
    meter.errors = 0b10_0001
    assert said(meter, b"T3T4Q9", 60.0) is None
    assert [said(meter, b"B")[1][3] for _ in "12"] == [0b10_0001, 0]
    for code in (b"C", b"W\x00", b"T4X"):
        meter = Sim3478A(clock=clock.monotonic)
        for message in (code, b"B"):  # and it doesn't get over it
            with pytest.raises(AssertionError, match="calibration"):
                meter.hear(message, True)
    for assumed in sim_assumptions("hp3478a"):
        assert "Not yet settled" in assumed and not INTERNAL.search(assumed), assumed
        assert any(source in assumed for source in SOURCES), assumed
