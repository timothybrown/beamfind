"""The simulated Siglent SDS1000X-E, against what its programming guide and its owners say.
What it shares with the DS1000Z is tested there."""

import numpy as np
import pytest
from conftest import FakeClock

from beamfind.sim._scope_records import Signal
from beamfind.sim.kernel import SimKernelPort
from beamfind.sim.siglent_sds1000xe import Answers, SimSiglentSDS1000XE


class Scope:
    """1 ms a division and 14,000 points a record, triggering at 1 V in normal mode."""

    def __init__(self, **answers):
        self.clock = FakeClock()
        self.sim = SimSiglentSDS1000XE(
            clock=self.clock.monotonic, answers=Answers(**({"deaf_s": 0} | answers))
        )
        self.port = SimKernelPort(self.sim, self.clock.monotonic, self.clock.sleep)
        self.write("TDIV 1E-3S", "MSIZ 14K", "C1:VDIV 5E-1", "C1:OFST -1")
        self.write("C1:TRLV 1", "TRMD NORM")
        self.sim.put("C1", Signal("sine", 2.0, 0.0, hz=150, noise=2))
        self.clock.sleep(2)

    def write(self, *texts):
        for text in texts:
            self.port.write(text.encode("ascii") + b"\n")

    def ask(self, text):
        self.write(text)
        return self.port.read(4_000_000).decode("latin-1").removesuffix("\n")


def says(*queries, after=()):
    return lambda scope: (scope.write(*after), [scope.ask(q) for q in queries])[1]


def twice_single(scope):
    scope.sim.put("C1", Signal())
    scope.write("TRMD SINGLE", "TRMD SINGLE")
    said = scope.ask("TRMD?")
    scope.write("SAST?")
    with pytest.raises(TimeoutError):
        scope.port.read(100)
    return said


@pytest.mark.parametrize(
    "ask,answers,expected",
    [
        (says("C1:VDIV?", "TDIV?", "SARA?"), {}, ["C1:VDIV 5.00E-01V", "TDIV 1.00E-03S", "SARA 1.00E+06Sa/s"]),
        (says("C1:VDIV?", "SARA?"), {"header": "LONG"}, ["C1:VOLT_DIV 5.00E-01V", "SAMPLE_RATE 1.00E+06Sa/s"]),
        (says("C1:VDIV?", "SARA?"), {"header": "OFF"}, ["5.00E-01", "1.00E+06"]),
        (says("BWL?", "TRSE?"), {}, ["BWL C1,OFF,C2,OFF,C3,OFF,C4,OFF", "TRSE EDGE,SR,C1,HT,OFF"]),
        (says("TRSE?", after=["TRSE EDGE,SR,LINE,HT,TI,HV,1E-3"]), {}, ["TRSE EDGE,SR,LINE,HT,TI,HV,1.00E-03S"]),
        # The scale takes the offset with it, and a length goes by the channels that are on.
        (says("C1:OFST?", after=["C1:VDIV 1"]), {}, ["C1:OFST -2.00E+00V"]),
        (says("MSIZ?", after=["C2:TRA ON", "MSIZ 14K", "MSIZ 70K"]), {}, ["MSIZ 70K"]),
        (says("MSIZ?", "TRMD?", after=["STOP", "MSIZ 140K"]), {}, ["MSIZ 14K", "TRMD STOP"]),
        (says("TRMD?", after=["STOP"]), {"stopped_says": "as it was"}, ["TRMD NORM"]),
        (says("MSIZ?", after=["TDIV 1E-4S", "MSIZ 140K"]), {"deaf_s": 0.5}, ["MSIZ 14M"]),
        (twice_single, {}, "TRMD STOP"),
    ],
)  # fmt: skip
def test_what_it_answers(ask, answers, expected):
    assert ask(Scope(**answers)) == expected


@pytest.mark.parametrize("shows,way", [("earlier", -1), ("later", 1)])
def test_a_recording_goes_by_the_guides_formulas(shows, way):
    """Its volts (p. 248), and its times (p. 249) with the delay on either side."""
    scope = Scope(delay_shows=shows)
    scope.write("TRDL 2E-3S", "TRMD SINGLE")
    scope.clock.sleep(2)
    reply = scope.ask("C1:WF? DAT2").encode("latin-1")
    assert reply[:22] == b"C1:WF DAT2,#9000014000" and reply[-1:] == b"\n"
    codes = np.frombuffer(reply[22:-1], "i1")
    record = scope.sim.memory
    assert np.abs(codes * 0.5 / 25 + 1 - record.volts("C1")).max() < 1e-6
    start = -7e-3 + way * 2e-3
    assert record.settings.start_s == pytest.approx(start)
    # The signal goes through the level at 0, by its own clock.
    at = round(-start / 1e-6)
    volts = codes[at - 200 : at + 200] * 0.5 / 25 + 1
    assert volts[0] < 1 < volts[-1] and abs(volts[200] - 1) < 0.1
    scope.write("WFSU SP,2,NP,3,FP,5")
    assert scope.ask("C1:WF? DAT2").encode("latin-1")[22:-1] == codes[5:11:2].tobytes()
