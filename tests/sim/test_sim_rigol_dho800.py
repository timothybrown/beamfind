"""The simulated Rigol DHO800, against what its programming guide says, what owners found
and the guesses made where nobody says anything. What it shares with the DS1000Z is tested
there."""

import pytest
from conftest import FakeClock

from beamfind.sim._scope_records import Signal
from beamfind.sim.kernel import SimKernelPort
from beamfind.sim.rigol_dho800 import Answers, SimRigolDHO800


class Scope:
    """A scope that triggers at 1 V, at 1 ms a division, stopped with one recording."""

    def __init__(self, **answers):
        self.clock = FakeClock()
        self.sim = SimRigolDHO800(clock=self.clock.monotonic)
        self.port = SimKernelPort(self.sim, self.clock.monotonic, self.clock.sleep)
        self.write(":CHAN1:SCAL 5E-1", ":CHAN1:OFFS -1", ":TRIG:EDGE:LEV 1")
        self.write(":TIM:SCAL 1E-3", ":TIM:ROLL 0", ":WAV:FORM WORD")
        self.sim.put("CHAN1", Signal("sine", 2.0, 0.0, hz=150, noise=2))
        self.clock.sleep(2)
        self.write(":STOP")
        self.clock.sleep(2)
        self.sim.answers = Answers(**answers)

    def write(self, *texts):
        for text in texts:
            self.port.write(text.encode("ascii") + b"\n")

    def ask(self, text, size=5000):
        self.write(text)
        return self.port.read(size).decode("latin-1").removesuffix("\n")


def says(*queries):
    return lambda scope: tuple(scope.ask(query) for query in queries)


def sets(text, *queries):
    return lambda scope: (scope.write(text), says(*queries)(scope))[1]


def statuses(scale, *after):
    """What it says at these times after a Single, with a level that's crossed at once."""

    def ask(scope):
        scope.write(f":TIM:SCAL {scale}")
        scope.clock.sleep(2)
        scope.write(":SING")
        found, began = [], scope.clock.now
        for t in after:
            scope.clock.sleep(began + t - scope.clock.now)
            found.append(scope.ask(":TRIG:STAT?"))
        return found

    return ask


def single_without_an_edge(scope):
    """Whether it goes on, and the sweep then."""
    scope.sim.put("CHAN1", Signal())
    scope.write(":TRIG:SWE AUTO")
    scope.clock.sleep(2)
    scope.write(":SING")
    scope.clock.sleep(1)
    return scope.sim.running, scope.ask(":TRIG:SWE?")


def single_after_a_setting(scope):
    """How long after it the recording begins."""
    scope.write(":CHAN1:COUP AC", ":SING")
    return round(scope.sim.acquisitions[-1].began - scope.clock.now, 3)


def wait_and_stop(scope):
    scope.sim.put("CHAN1", Signal())
    scope.write(":TRIG:SWE NORM", ":SING")
    scope.clock.sleep(3)
    scope.write(":STOP", ":WAV:DATA?")
    scope.clock.sleep(1)
    return scope.sim.next_transfer(11)


def transfers(scope):
    """The sizes of a block's transfers, and which ends the message."""
    scope.write(":WAV:DATA?")
    scope.clock.sleep(1)
    return [
        (len(data), end)
        for data, end in iter(lambda: scope.sim.next_transfer(5000), None)
    ]


def too_big_a_request(scope):
    """Whether the link stays broken on a new connection, and an answer after a replug."""
    scope.write("*IDN?")
    with pytest.raises(OSError):
        scope.port.read(24_565)
    scope.port = SimKernelPort(scope.sim, scope.clock.monotonic, scope.clock.sleep)
    stalled = scope.sim.stalled
    scope.sim.gone = True
    scope.sim.gone = False
    scope.port = SimKernelPort(scope.sim, scope.clock.monotonic, scope.clock.sleep)
    return stalled, scope.ask("*OPC?")


def answer_after_a_clear(scope):
    scope.port.clear()
    scope.write(":TRIG:SWE?", "*OPC?")
    return scope.port.read(5000)


@pytest.mark.parametrize(
    "ask,answers,expected",
    [
        (statuses(1e-3, 0.0, 1.3, 1.5), {}, ["STOP", "STOP", "STOP"]),
        (statuses(0.1, 0.1, 0.51, 0.7, 0.9, 1.1), {"stale_s": 0}, ["RUN", "STOP", "STOP", "WAIT", "STOP"]),
        (statuses(0.1, 0.1, 0.51, 0.7, 0.9, 1.1), {"stale_s": 0, "false_stop_s": 0}, ["RUN", "WAIT", "WAIT", "WAIT", "STOP"]),
        (single_without_an_edge, {}, (False, "AUTO")),
        (single_without_an_edge, {"sweep_returns": False}, (False, "SING")),
        (single_without_an_edge, {"auto_single": False}, (True, "SING")),
        (single_after_a_setting, {}, 1.4),
        (single_after_a_setting, {"settles_s": 0}, 0.0),
        (wait_and_stop, {}, None),
        (wait_and_stop, {"nothing_there": "empty"}, (b"#9000000000", False)),
        (wait_and_stop, {"stopped_memory": "old"}, (b"#9000002000", False)),
        (transfers, {}, [(2011, False), (1, True)]),
        (transfers, {"line_feed_apart": False}, [(2012, True)]),
        (too_big_a_request, {}, (True, "0")),
        (too_big_a_request, {"breaks_over": 24_564, "recovers_by": "reopen"}, (True, "0")),
        (answer_after_a_clear, {}, b"0\n"),
        (sets(":ACQ:MDEP 50M", ":ACQ:MDEP?", ":SYST:ERR?"), {}, ("2.500E+07", '0,"No error"')),
        (sets(":ACQ:MDEP 50M", ":ACQ:MDEP?"), {"deep_depth": "refused"}, ("1.000E+04",)),
        (sets(":WAV:SOUR CHAN2", ":WAV:SOUR?", ":SYST:ERR?"), {}, ("CHAN1", '-200,"Command execute failed"')),
        (sets(":WAV:SOUR CHAN2", ":WAV:SOUR?"), {"off_source": "taken"}, ("CHAN2",)),
        (sets(":TIM:ROLL OFF", ":SYST:ERR?"), {}, ('-224,"Illegal parameter value"',)),
        (sets(":CHAN1:PROB 10", ":CHAN1:SCAL?", ":CHAN1:PROB?"), {}, ("5.000000E+00", "10")),
    ],
)  # fmt: skip
def test_what_it_answers(ask, answers, expected):
    assert ask(Scope(**answers)) == expected
