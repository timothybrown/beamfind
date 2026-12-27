"""The simulated Siglent SDS800X HD, against what its programming guide says and against
the guesses made where the guide says nothing. What it shares with the DS1000Z is tested
there."""

import struct

import numpy as np
import pytest
from conftest import FakeClock

from beamfind.sim._scope_records import Signal
from beamfind.sim.kernel import SimKernelPort
from beamfind.sim.siglent_sds import Answers, SimSiglentSDS


class Scope:
    """A stopped scope, 1 ms and 10,000 points a record, triggering at 1 V."""

    def __init__(self, **answers):
        self.clock = FakeClock()
        self.sim = SimSiglentSDS(clock=self.clock.monotonic, answers=Answers(deaf_s=0))
        self.port = SimKernelPort(self.sim, self.clock.monotonic, self.clock.sleep)
        self.write(":TIM:SCAL 1E-4", ":ACQ:MDEP 10K")
        self.write(":CHAN1:PROB VAL,10", ":CHAN1:SCAL 5E-1", ":CHAN1:OFFS -1")
        self.write(":TRIG:EDGE:LEV 1")
        self.write(":TRIG:MODE NORM", ":WAV:WIDT WORD")
        self.sim.put("C1", Signal("sine", 2.0, 0.0, hz=1500, noise=2))
        self.clock.sleep(2)
        self.write(":TRIG:STOP")
        self.sim.answers = Answers(**({"deaf_s": 0} | answers))

    def write(self, *texts):
        for text in texts:
            self.port.write(text.encode("ascii") + b"\n")

    def ask(self, text):
        self.write(text)
        return self.port.read(4_000_000).decode("latin-1").removesuffix("\n")

    def bytes(self, text):
        return self.ask(text).encode("latin-1")


def wait_and_stop(scope):
    """What a read gives after a Stop in the wait of a Single."""
    scope.sim.put("C1", Signal())
    scope.write(":TRIG:MODE SING", ":TRIG:STOP")
    return scope.bytes(":WAV:DATA?")[:11], scope.bytes(":WAV:PRE?")[11:] == bytes(
        346
    ) + b"\n"


def read_in_a_wait(scope):
    scope.sim.put("C1", Signal())
    scope.write(":TRIG:MODE SING")
    return scope.bytes(":WAV:DATA?")


def forced(scope):
    """The mode after a force, and whether the scope stops."""
    scope.sim.put("C1", Signal())
    scope.write(":TRIG:MODE SING")
    scope.clock.sleep(1)
    scope.write(":TRIG:MODE FTRIG")
    scope.clock.sleep(1)
    return scope.ask(":TRIG:MODE?"), scope.sim.memory.by, scope.sim.running


def after_a_time_base(scope):
    scope.write(":TIM:SCAL 1E-3", ":ACQ:MDEP 100K")
    return scope.ask(":ACQ:MDEP?")


def off_channel(scope):
    scope.write(":WAV:SOUR C2")
    return scope.bytes(":WAV:DATA?")[:5], scope.ask(":CHAN2:SWIT?")


def lock_after_a_read(scope):
    return scope.bytes(":WAV:DATA?")[:2], scope.ask(":SYST:REM?")


def says(*queries):
    return lambda scope: tuple(scope.ask(query) for query in queries)


def sets(text, query):
    return lambda scope: (scope.write(text), scope.ask(query))[1]


@pytest.mark.parametrize(
    "ask,answers,expected",
    [
        (wait_and_stop, {}, (b"C1:WF\n", True)),
        (wait_and_stop, {"nothing_there": "zero"}, (b"#9000000000", True)),
        (wait_and_stop, {"stopped_memory": "old"}, (b"#9000010000", False)),
        (read_in_a_wait, {"stopped_memory": "old"}, b"C1:WF\n"),
        (forced, {}, ("FTRIG", "force command", False)),
        (forced, {"after_force": "runs on"}, ("NORMal", "force command", True)),
        (after_a_time_base, {}, "100k"),
        (after_a_time_base, {"deaf_s": 0.5}, "10k"),
        (off_channel, {}, (b"C1:WF", "ON")),
        (off_channel, {"switches_on": False}, (b"C1:WF", "OFF")),
        (lock_after_a_read, {}, (b"#9", "ON")),
        (lock_after_a_read, {"locks": False}, (b"#9", "OFF")),
        (says(":TRIG:STAT?", ":TRIG:EDGE:SLOP?"), {}, ("Stop", "RISing")),
        (says(":CHAN1:SCAL?", ":ACQ:POIN?"), {}, ("5.00E-01", "1.00E+04")),
        (sets(":FORM:DATA CUST,7", ":CHAN1:SCAL?"), {}, "5.000000E-01"),
        (sets(":CHAN1:PROB VAL,1", ":CHAN1:SCAL?"), {}, "5.00E-02"),
        (sets(":CHAN1:SCAL 1000", ":CHAN1:SCAL?"), {}, "5.00E-01"),
        (sets(":CHAN1:SCAL 1000", ":CHAN1:SCAL?"), {"out_of_range": "nearest"}, "1.00E+02"),
        (sets(":TIM:DEL -6E-4", ":TIM:DEL?"), {}, "0.00E+00"),  # 5 divisions, p. 687
        (sets(":TIM:DEL 5E-1", ":TIM:DEL?"), {}, "5.00E-01"),
        (sets(":CHAN2:SWIT ON", ":ACQ:MDEP?"), {}, "10k"),
    ],
)  # fmt: skip
def test_what_it_answers(ask, answers, expected):
    scope = Scope(**answers)
    assert ask(scope) == expected


@pytest.mark.parametrize(
    "length_in,order,width",
    [("points", "LSB", 2), ("bytes", "MSB", 2), ("bytes", "LSB", 1)],
)
def test_a_recording_and_its_numbers(length_in, order, width):
    """The volts and the times that follow from the guide's formulas (p. 1036)."""
    scope = Scope(length_in=length_in)
    scope.write(":TIM:DEL 2E-4", ":TRIG:MODE SING")  # two divisions later
    scope.clock.sleep(2)
    scope.write(f":WAV:BYT {order}", f":WAV:WIDT {'WORD' if width == 2 else 'BYTE'}")
    reply, about = scope.bytes(":WAV:DATA?"), scope.bytes(":WAV:PRE?")[11:]
    count = 10_000 * (width if length_in == "bytes" else 1)
    assert reply[:11] == b"#9%09d" % count
    assert reply[11 + 10_000 * width :] == b"\n"  # and one more, which ask took
    codes = np.frombuffer(reply[11:-1], f"{'<' if order == 'LSB' else '>'}i{width}")
    scale, offset, a_div = struct.unpack_from("<3f", about, 156)
    step_s, delay_s = struct.unpack_from("<fd", about, 176)
    [probe] = struct.unpack_from("<f", about, 328)
    assert (scale, offset, a_div, probe) == pytest.approx((0.05, -0.1, 7680, 10))
    record = scope.sim.memory
    volts = (codes * scale / a_div - offset) * probe
    if width == 1:  # its codes are 256 times smaller, and the numbers are the same
        volts = (codes * 256.0 * scale / a_div - offset) * probe
    assert np.abs(volts - record.volts("C1")).max() < (0.02 if width == 1 else 1e-6)
    assert (
        delay_s - 5e-4 == pytest.approx(record.settings.start_s) == pytest.approx(-3e-4)
    )
    # The signal goes through the level at 0, by its own clock.
    assert record.settings.start_s + 10_000 * step_s == pytest.approx(7e-4)
    assert set(codes.tolist()) <= {
        c for c in range(-32768, 32768) if width == 1 or not c % 16
    }
