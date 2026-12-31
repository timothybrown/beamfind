"""The pretend HP 3457A by itself, against its Operating Manual (03457-90003)."""

import pytest
from conftest import INTERNAL, FakeClock, sim_assumptions

from beamfind.sim.hp3457a import SYN, Sim3457A


def test_a_request_gives_what_the_manual_says():
    clock = FakeClock()
    meter = Sim3457A(clock=clock.monotonic)

    def tell(*commands):
        for command in commands:
            meter.hear(command.encode() + b"\n", True)
        clock.sleep(1)

    tell("NPLC 1", "MEM OFF", "TRIG SYN", "TRIG?")
    assert meter.say(64, 5) == (0, b"5\r\n", False) and meter.trig == SYN
    clock.sleep(5)
    # The request starts the measurement, whose value is that of then (pp. 3-42, 4-27).
    meter.inputs["DCV"] = -2.5
    after, reading, ended = meter.say(64, 5)
    assert after == pytest.approx(2 / 60 + 1e-3) and not ended
    assert reading == b"-2.5000000E+00\r\n" and len(reading) == 16  # p. 3-29
    # An overload, and one taken out of the memory (pp. 2-35, 3-37).
    tell("DCV 0.03")
    assert meter.say(64, 5)[1] == b"+1.0000000E+38\r\n"
    meter.storing = True
    meter.memory.append(b"+7.0000000E+00\r\n")
    assert meter.say(64, 5)[1] == b"+7.0000000E+00\r\n" and not meter.memory
    tell("WHAT", "DCV 400")
    tell("ERR?")
    assert meter.say(64, 5)[1] == b"80\r\n"
    for assumed in sim_assumptions("hp3457a"):
        assert "Not yet settled" in assumed and not INTERNAL.search(assumed), assumed
        assert "(OM " in assumed or "uess" in assumed, assumed
