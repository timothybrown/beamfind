"""The simulated Rigol DS1000Z, against what its programming guide says and against the
guesses made where the guide says nothing, and the judge that goes by what it knows."""

from dataclasses import replace
from math import inf

import numpy as np
import pytest
from conftest import FakeClock
from scope_truth import Claim, ClaimedChannel, Judge

from beamfind.sim._scope_records import Signal
from beamfind.sim.kernel import SimKernelPort
from beamfind.sim.rigol_ds1000z import MODELS, Answers, SimRigolDS1000Z
from beamfind.transports.base import DeviceGone

NO_ERROR = '0,"No error"'
UNKNOWN = '-113,"Undefined header; command cannot be found"'
CONFLICT = '-221,"Settings conflict"'
OUT_OF_RANGE = '-222,"Data out of range"'
BAD_VALUE = '-224,"Illegal parameter value"'


class Scope:
    """A stopped scope, 1.2 ms and 12,000 points a record, triggering at 1.5 V."""

    def __init__(self, model="DS1054Z", **answers):
        self.clock = FakeClock()
        answers = Answers(**({"cut_after": inf} | answers))
        self.sim = SimRigolDS1000Z(model, clock=self.clock.monotonic, answers=answers)
        self.reopen()

    def reopen(self):
        self.port = SimKernelPort(self.sim, self.clock.monotonic, self.clock.sleep)

    def ready(self, *more):
        self.send(":TRIG:SWE NORM", ":STOP", ":TRIG:EDG:LEV 1.5", ":TIM:SCAL 1e-4")
        self.send(":ACQ:MDEP 12000", *more)
        return self

    def write(self, *texts):
        for text in texts:
            self.port.write(text.encode("ascii") + b"\n")

    def ask(self, text):
        self.write(text)
        return self.port.read(2000).decode("ascii").removesuffix("\n")

    def error_after(self, text):
        self.write(text)
        return self.ask(":SYST:ERR?")

    def send(self, *texts):
        for text in texts:
            assert self.error_after(text) == NO_ERROR, text

    def block(self, text=":WAV:DATA?", digits=9, line_feed=None):
        self.write(text)
        data = self.port.read(2_000_000)
        assert data[:2] == b"#%d" % digits
        start = 2 + digits
        end = start + int(data[2:start])
        if line_feed is None:
            line_feed = self.sim.answers.line_feed
        assert data[end:] == b"\n" * line_feed
        return data[start:end]

    def raw(self, channel, first, last):
        self.write(f":WAV:SOUR {channel}", ":WAV:MODE RAW", ":WAV:FORM BYTE")
        self.write(f":WAV:STAR {first}", f":WAV:STOP {last}")
        return np.frombuffer(self.block(), np.uint8)

    def silent(self, text):
        """No reply, which wedges the link until a clear."""
        self.write(text)
        with pytest.raises(TimeoutError):
            self.port.read(100)
        self.port.clear()
        self.write("*CLS")

    def state(self):
        return self.ask(":TRIG:STAT?"), int(self.ask(":TRIG:POS?"))

    def record(self, volts):
        """One whole record of a step to ``volts``, 2 s from now."""
        step = Signal("step", volts, 0.0, at=self.clock.now + 2, noise=2)
        self.sim.put("CHAN1", step)
        self.write(":SING")
        self.clock.sleep(4)
        assert self.sim.memory.whole and not self.sim.running
        return self.sim.memory


def test_identity_the_link_and_its_errors():
    for model, modelled in MODELS.items():
        scope = Scope(model)
        assert scope.ask("*IDN?") == f"RIGOL TECHNOLOGIES,{model},1234567,00.04.03.SP2"
        if not modelled:
            scope.silent(":TRIG:STAT?")
    scope = Scope()
    assert scope.error_after(":FOO 1") == UNKNOWN
    scope.write(":CHAN5:SCAL 1", ":CHAN1:SCAL 1V", ":TIM:SCAL 99")
    newest_first = [scope.ask(":SYSTem:ERRor:NEXT?") for _ in range(4)]
    assert newest_first == [OUT_OF_RANGE, BAD_VALUE, UNKNOWN, NO_ERROR]
    scope.write(":FOO", "*CLS")
    assert scope.ask(":SYST:ERR?") == NO_ERROR
    scope.write(":TRIG:SWE?")
    assert scope.ask(":TIM:MODE?") == "AUTO"  # the reply before, as nobody read it
    for how, clears, reopens in (("clear", 1, 0), ("reopen", 1, 1), ("nothing", 0, 0)):
        for reopen, works in ((False, clears), (True, reopens)):
            scope = Scope(recovers_by=how)
            scope.write(":FOO?")
            with pytest.raises(TimeoutError):
                scope.port.read(100)
            scope.reopen() if reopen else scope.port.clear()
            if works:
                assert scope.ask(":TIM:MODE?") == "MAIN"
            else:
                with pytest.raises(BrokenPipeError):
                    scope.write("*IDN?")
    scope.sim.power_cycle()
    with pytest.raises(DeviceGone):
        scope.write("*IDN?")
    scope.reopen()
    assert scope.ask(":SYST:ERR?") == NO_ERROR


@pytest.mark.parametrize(
    "before,sent,query,reply",
    [
        ("", ":CHANnel2:DISPlay ON", ":chan2:disp?", "1"),
        ("", ":CHAN1:SCAL 0.3", ":CHAN1:SCAL?", "2.000000e-01"),  # the nearer step
        (":CHAN1:VERN 1", ":CHAN1:SCAL 0.3", ":CHAN1:SCAL?", "3.000000e-01"),
        ("", ":CHAN1:SCAL 100", ":CHAN1:SCAL?", "1.000000e+02"),
        ("", ":CHAN1:SCAL 101", ":CHAN1:SCAL?", OUT_OF_RANGE),
        (":CHAN1:PROB 1", ":CHAN1:SCAL 0.001", ":CHAN1:SCAL?", "1.000000e-03"),
        (":CHAN1:PROB 1", ":CHAN1:SCAL 11", ":CHAN1:SCAL?", OUT_OF_RANGE),
        (":CHAN1:PROB 1000", ":CHAN1:SCAL 10000", ":CHAN1:SCAL?", "1.000000e+04"),
        (":CHAN1:PROB 2", ":CHAN1:SCAL 0.004", ":CHAN1:SCAL?", "4.000000e-03"),
        ("", ":CHAN1:OFFS 1E-100", ":CHAN1:OFFS?", "1.000000e-100"),
        ("", ":SYST:LOCK 0", ":TIM:DEL:ENAB?", "0"),
        ("", ":DISP:DATA? ON,OFF", ":SYST:LOCK?", BAD_VALUE),
        ("", ":CHAN1:PROB 3", ":CHAN1:PROB?", BAD_VALUE),
        ("", ":CHAN1:PROB 1", ":CHAN1:SCAL?", "1.000000e-01"),
        (":CHAN1:SCAL 5", ":CHAN1:OFFS 1000", ":CHAN1:OFFS?", "1.000000e+03"),
        (":CHAN1:SCAL 2", ":CHAN1:OFFS 20.1", ":CHAN1:OFFS?", OUT_OF_RANGE),
        ("", ":TIM:SCAL 0.0000003", ":TIM:SCAL?", "2.0000000e-07"),
        ("", ":TIM:OFFS 1.1", ":TIM:OFFS?", OUT_OF_RANGE),
        ("", ":TIM:OFFS -0.0000061", ":TIM:OFFS?", OUT_OF_RANGE),
        (":TIM:SCAL 0.5", ":TIM:OFFS 5", ":TIM:OFFS?", "5.0000000e+00"),
        (":STOP", ":TIM:OFFS -0.000012", ":TIM:OFFS?", "-1.2000000e-05"),
        (":CHAN1:OFFS 1", ":TRIG:EDG:LEV -6", ":TRIG:EDG:LEV?", "-6.000000e+00"),
        (":CHAN1:OFFS 1", ":TRIG:EDG:LEV 4.1", ":TRIG:EDG:LEV?", OUT_OF_RANGE),
        ("", ":TRIG:HOLD 15e-9", ":TRIG:HOLD?", OUT_OF_RANGE),
        ("", ":ACQ:MDEP 24000000", ":ACQ:MDEP?", "24000000"),
        ("", ":ACQ:MDEP 6000", ":ACQ:MDEP?", BAD_VALUE),
        (":ACQ:MDEP 12000", ":CHAN2:DISP 1", ":ACQ:MDEP?", "6000"),
        (":ACQ:MDEP 12000", ":CHAN2:DISP 1;:CHAN3:DISP 1", ":ACQ:MDEP?", UNKNOWN),
        (":TIM:SCAL 1e-3", ":ACQ:MDEP 12000", ":ACQ:SRAT?", "1.000000e+06"),
        (":TIM:SCAL 1e-8", ":CHAN2:DISP 1", ":ACQ:SRAT?", "5.000000e+08"),
        (":STOP", ":ACQ:MDEP 12000", ":ACQ:MDEP?", "AUTO"),  # from the next start
        ("", ":ACQ:TYPE HRES", ":ACQ:TYPE?", "HRES"),
        ("", ":SYST:LOCK 1", ":SYST:LOCK?", "1"),
        ("", ":CHAN1:BWL 20M", ":CHAN1:BWL?", "20M"),
        ("", ":TIM:SCAL 5E-9", ":TIM:SCAL?", "5.0000000e-09"),
        ("", ":STOR:IMAG:INVERT 1", ":STOR:IMAG:INVERT?", "ON"),  # in words
    ],
)
def test_a_setting_is_taken_or_refused(before, sent, query, reply):
    scope = Scope()
    if before:
        scope.send(before)
    was = scope.ask(query)
    error = scope.error_after(sent)
    if reply.startswith("-") and '"' in reply:
        assert (error, scope.ask(query)) == (reply, was)
    else:
        assert (error, scope.ask(query)) == (NO_ERROR, reply)


def test_a_single_from_start_to_end():
    """At 200 ms a division: 1.2 s before the trigger, and 1.2 s after it."""
    scope = Scope().ready(":TIM:SCAL 0.2")
    old = scope.record(3.0)
    clock, sim = scope.clock, scope.sim
    sim.reply_delay_s = 0
    began = clock.now
    sim.put("CHAN1", Signal("step", 4.0, 0.0, at=began + 3, noise=2))
    scope.write(":SING")
    seen = []
    for t in (0.1, 1.3, 1.5, 2.9, 3.1, 4.1, 4.3):
        clock.sleep(began + t - clock.now)
        if t == 0.1:
            scope.write(":TFOR")  # too early, so it's lost
        seen.append(scope.state())
    assert seen == [
        ("STOP", -2),  # late, though it runs
        ("STOP", -2),
        ("WAIT", -2),
        ("WAIT", -2),
        ("TD", 6001),
        ("TD", 6001),
        ("STOP", 6001),
    ]
    new = sim.memory
    assert (new.number, new.by, new.whole) == (old.number + 1, "trigger", True)
    assert [new.began, new.triggered, new.ended] == pytest.approx(
        [began, began + 3, began + 4.2], abs=1e-3
    )
    assert scope.ask(":TRIG:SWE?") == "SING"
    codes = scope.raw("CHAN1", 1, 12000)
    fmt, mode, points, count, dt, t0, _, dy, y0, yr = map(
        float, scope.ask(":WAV:PRE?").split(",")
    )
    assert (fmt, mode, points, count, dt, t0) == (0, 2, 12000, 1, 2e-4, 0)
    volts = (codes - y0 - yr) * dy
    assert np.array_equal(codes, new.codes("CHAN1"))
    noise = 2 * 1.0332 / 25  # two codes
    assert np.abs(volts[:6000]).max() == pytest.approx(noise)
    assert np.abs(volts[6000:] - 4).max() == pytest.approx(noise, abs=dy / 2)


# What is done 2 s into a wait of a Single, on which side: then the status and the
# position, whose points 1 and 12,000 are in memory (old, new or None), and how the
# attempt ended.
@pytest.mark.parametrize(
    "answers,act,state,memory,ended",
    [
        ({}, "stop", ("STOP", 5901), "old old", None),
        ({"stopped_position": "old"}, "stop", ("STOP", 6001), "old old", None),
        ({"stopped_position": "none"}, "stop", ("STOP", -2), "old old", None),
        ({"stopped_memory": "overwritten"}, "stop", ("STOP", 5901), "new new", None),
        ({"stopped_memory": "nothing"}, "stop", ("STOP", 5901), None, None),
        ({}, "force", ("STOP", 5901), "new new", "force key"),
        ({}, "single", ("WAIT", -2), "old old", None),
        ({"waiting_position": "old"}, "single", ("WAIT", 6001), "old old", None),
        ({}, "auto", ("STOP", -2), "new new", "auto"),
        ({"auto_position": "real"}, "auto", ("STOP", 5901), "new new", "auto"),
        ({}, "knob", ("WAIT", -2), "old old", None),
        ({}, "locked", ("WAIT", -2), "old old", None),
        ({}, "recording", ("WAIT", -2), "old old", None),
        ({}, "power", ("STOP", 5901), None, None),
        ({}, "replug", ("WAIT", -2), "old old", None),
    ],
)
def test_people_at_the_panel_during_a_wait(answers, act, state, memory, ended):
    scope = Scope(**answers).ready()
    old, sim = scope.record(3.0), scope.sim
    sim.put("CHAN1", Signal("level", 0.0, noise=2))
    scope.write(":TIM:OFFS 1e-5", ":SING")  # a hundred points
    scope.clock.sleep(2)
    attempt = sim.acquisitions[-1]
    if act == "stop":
        sim.panel_run_stop()
    elif act == "force":
        sim.panel_force()
    elif act == "single":
        sim.panel_single()
        scope.clock.sleep(0.1)
        assert attempt.ended and sim.acquisitions[-1] is not attempt
    elif act == "auto":
        sim.panel_set(sweep="AUTO")
        scope.clock.sleep(0.11)
        assert sim.memory is attempt
        sim.panel_run_stop()
    elif act == "knob":
        sim.panel_set("CHAN1", scale=2.0)
        assert attempt.ended and sim.acquisitions[-1].settings.channels[0].scale == 2
    elif act in ("locked", "recording"):
        scope.send(":SYST:LOCK 1") if act == "locked" else sim.panel_record(True)
        for press in (sim.panel_run_stop, sim.panel_single):
            press()
        assert sim.running and sim.acquisitions[-1] is attempt
    elif act == "power":
        sim.power_cycle()
        scope.reopen()
        assert sim.running
        sim.panel_run_stop()
    else:
        sim.gone = True
        scope.clock.sleep(1)
        sim.gone = False
        scope.reopen()
        assert sim.acquisitions[-1] is attempt
    scope.clock.sleep(0.01)
    assert scope.state() == state
    names = {old.number: "old", None: None}
    held = sim.memory and " ".join(
        names.get(piece.source.number, "new")
        for piece in (sim.memory.pieces[0], sim.memory.pieces[-1])
    )
    assert held == memory
    assert attempt.by == ended


def test_reading_a_record_and_what_is_not_there():
    scope = Scope().ready()
    sim, answers = scope.sim, scope.sim.answers
    older = scope.record(2.0)
    scope.send(":CHAN1:DISP 0", ":CHAN2:DISP 1", ":TRIG:EDG:SOUR CHAN2")
    scope.send(":TRIG:EDG:LEV 1.5")
    sim.put("CHAN2", Signal("square", 3.0, 0.0, hz=2000, noise=3))
    scope.write(":SING")
    scope.clock.sleep(2)
    record = sim.memory
    truth = record.codes("CHAN2")
    assert np.array_equal(scope.raw("CHAN2", 11, 500), truth[10:500])
    scope.write(":WAV:FORM WORD")
    assert np.array_equal(np.frombuffer(scope.block(), "<u2"), truth[10:500])

    scope.write(":WAV:FORM BYTE", ":WAV:SOUR CHAN1")
    scope.silent(":WAV:DATA?")
    answers.missing_channel = "empty"
    assert scope.block() == b""
    answers.missing_channel = "older"
    assert scope.block() == older.codes("CHAN1", 10, 500).tobytes()

    assert scope.error_after(":WAV:STOP 12001") == OUT_OF_RANGE
    scope.send(":ACQ:MDEP 120000")
    scope.write(":SING", ":STOP")  # the new depth counts, and the old record stays
    scope.write(":WAV:SOUR CHAN2", ":WAV:STAR 11991", ":WAV:STOP 12001")
    scope.silent(":WAV:DATA?")
    answers.missing_points, answers.line_feed = "empty", False
    assert scope.block() == b""
    assert scope.raw("CHAN2", 11991, 12000).tobytes() == truth[-10:].tobytes()

    # A channel that's off may answer with noise, and says so only in its increment.
    answers.missing_channel = "noise"
    assert len(set(scope.raw("CHAN1", 1, 1200))) > 100
    assert scope.ask(":WAV:YINC?") == "7.760000e+00"
    assert sim.reads[-1].record is None and sim.reads[-2].record is record

    # RAW and the screen have numbers of their own, and RAW's follow a knob. The first
    # row's are those that an owner has published.
    scope.write(":WAV:SOUR CHAN2", ":WAV:MODE NORM", ":WAV:STAR 1", ":WAV:STOP 1200")
    screen = np.frombuffer(scope.block(), np.uint8)
    drawn = (screen - 127.0) * 0.04
    assert np.abs(drawn - record.volts("CHAN2")[::10]).max() < 0.021

    def numbers(mode):
        scope.write(f":WAV:MODE {mode}")
        asked = (f":WAV:{name}?" for name in ("YOR", "YREF", "YINC", "XINC"))
        return [float(scope.ask(query)) for query in asked]

    assert numbers("RAW") == [0, 122, 0.041328, 1e-8]
    sim.panel_set("CHAN2", scale=0.5, offset=-1.52)
    assert numbers("NORM") == [-76, 127, 0.02, 1e-6]
    assert numbers("RAW") == [-72, 121, 0.0209375, 1e-8]
    answers.raw_numbers = "screen"
    assert numbers("RAW") == [-76, 127, 0.02, 1e-8]
    answers.raw_numbers, answers.numbers_follow = "own", "record"
    assert numbers("RAW") == [0, 122, 0.041328, 1e-7]
    sim.panel_set("CHAN2", offset=-2)
    assert scope.ask(":CHAN2:OFFS?") == "-2.000000e+00"

    answers.keys_while_reading = False
    scope.block()
    sim.panel_single()
    assert not sim.running
    scope.ask(":TRIG:STAT?")
    sim.panel_clear()  # which works again, and takes only the picture
    scope.write(":WAV:MODE NORM")
    assert scope.block() == b"" and sim.memory is record
    answers.clear_empties = True
    scope.write(":CLE", ":WAV:MODE RAW")
    assert scope.block() == b"" and sim.memory is None

    for invert in ("OFF", "0"):
        picture = scope.block(f":DISP:DATA? ON,{invert},PNG", 4, True)
        assert picture.startswith(b"\x89PNG")
        assert picture[16:24] == b"\0\0\x03\x20\0\0\x01\xe0"  # 800 by 480
    assert len(scope.block(":DISP:DATA?", 7, True)) == 1_152_054
    setup = scope.block(":SYST:SET?", 4)
    scope.send(":CHAN2:OFFS 1")
    assert len(setup) == 2077 and scope.block(":SYST:SET?", 4) != setup


def moved_offset(scope):
    """The position after the offset moved on a stopped scope, at once and later."""
    scope.write(":TIM:OFFS 1e-5")
    first = scope.state()[1]
    scope.clock.sleep(0.4)
    return first, scope.state()[1]


def right_after_the_stop(scope):
    """The status, whose points a read gets, and whose it gets later."""
    sim, clock = scope.sim, scope.clock
    old, sim.reply_delay_s = sim.memory, 0
    sim.put("CHAN1", Signal("step", 2.0, 0.0, at=clock.now + 1))
    scope.write(":SING")
    clock.sleep(1.001)
    word = scope.state()[0]
    for wait in (0, 0.4):
        clock.sleep(wait)
        scope.raw("CHAN1", 1, 10)
    return word, *("old" if r.record is old else "new" for r in sim.reads[-2:])


def early_edge(scope):
    """An edge 0.2 s into the 0.6 s that the part before the trigger takes."""
    scope.write(":TIM:SCAL 0.1")
    scope.sim.put("CHAN1", Signal("step", 2.0, 0.0, at=scope.clock.now + 0.2))
    scope.write(":SING")
    scope.clock.sleep(3)
    attempt = scope.sim.acquisitions[-1]
    return attempt.by, attempt.whole, attempt.filled, len(attempt.pieces)


def knob_in_the_fill(scope):
    """Whether the attempt goes on after a knob is turned, 0.1 s after its trigger."""
    sim, clock = scope.sim, scope.clock
    scope.write(":TIM:SCAL 0.1")
    sim.put("CHAN1", Signal("step", 2.0, 0.0, at=clock.now + 1))
    scope.write(":SING")
    clock.sleep(1.1)
    attempt = sim.acquisitions[-1]
    sim.panel_set("CHAN1", scale=2.0)
    clock.sleep(1)
    return sim.memory is attempt


def offset_after_a_slow_stop(scope):
    """The offset set right after a Stop, 0.6 s after one, and right after in roll."""
    scope.write(":TIM:SCAL 0.2")
    kept = []
    for wait, mode in ((0, "MAIN"), (0.6, "MAIN"), (0, "ROLL")):
        scope.write(f":TIM:MODE {mode}", ":TIM:OFFS 0", ":SING", ":STOP")
        scope.clock.sleep(wait)
        scope.write(":TIM:OFFS 0.1")
        kept.append(float(scope.ask(":TIM:OFFS?")) == 0.1)
        scope.clock.sleep(1)
    return tuple(kept)


def new_depth(scope):
    """The depth set on the stopped scope, before the next start and after it."""
    scope.send(":ACQ:MDEP 120000")
    before = scope.ask(":ACQ:MDEP?")
    scope.write(":SING")
    return before, scope.ask(":ACQ:MDEP?")


def raw_origin(scope):
    """At 100 ns a division, where the record is ten times as long as the screen."""
    scope.send(":TIM:SCAL 1e-7", ":WAV:MODE RAW")
    return float(scope.ask(":WAV:XOR?"))


def points_that_came(scope):
    scope.write(":WAV:DATA?")
    return len(scope.port.read(2000))


@pytest.mark.parametrize(
    "ask,normally,answers,otherwise",
    [
        (points_that_came, 52, {"cut_after": inf}, 1212),
        (moved_offset, (6001, 6001), {"position_follows": "at once"}, (5901, 5901)),
        (moved_offset, (6001, 6001), {"position_follows": "late"}, (6001, 5901)),
        (
            right_after_the_stop,
            ("STOP", "new", "new"),
            {"memory_late_s": 0.3, "late_stop_s": 0.5, "stale_s": 0.0},
            ("TD", "old", "new"),
        ),
        (
            early_edge,
            (None, False, (0, 0), 0),
            {"early_trigger": True},
            ("trigger", False, (4000, 12000), 2),
        ),
        (knob_in_the_fill, True, {"fill_restarts": True}, False),
        (
            offset_after_a_slow_stop,
            (False, True, True),
            {"slow_stop_s": 0.0},
            (True, True, True),
        ),
        (
            new_depth,
            ("12000", "120000"),
            {"stopped_depth": "at once"},
            ("120000", "120000"),
        ),
        (
            new_depth,
            ("12000", "120000"),
            {"stopped_depth": "ignored"},
            ("12000", "12000"),
        ),
        (raw_origin, 0, {"raw_origin": "screen"}, -6e-7),
        (raw_origin, 0, {"raw_origin": "record"}, -6e-6),
    ],
)
def test_both_answers_to_an_open_question(ask, normally, answers, otherwise):
    for side, expected in (({}, normally), (answers, otherwise)):
        scope = Scope().ready()
        scope.record(3.0)
        scope.sim.answers = Answers(**side)
        assert ask(scope) == expected, side


def test_the_judge_finds_each_wrong_word():
    scope = Scope(stopped_memory="overwritten").ready(":CHAN2:DISP 1", ":ACQ:MDEP 6000")
    sim, both = scope.sim, ("CHAN1", "CHAN2")
    sim.put("CHAN2", Signal("level", 1.0))  # clean, so all its records look alike
    calls = []

    def taken(channels=both):
        for name in channels:
            scope.raw(name, 1, 6000)
        return sim.memory

    old = scope.record(3.0)
    taken()
    calls.append(scope.clock.now)
    one = scope.record(3.0)
    taken(["CHAN1"])
    two = scope.record(3.0)
    taken(["CHAN2"])
    calls.append(scope.clock.now)
    new = scope.record(3.0)
    taken()
    scope.write(":WAV:SOUR CHAN1", ":WAV:MODE NORM", ":WAV:STAR 1", ":WAV:STOP 1200")
    sim.panel_set(time_scale=5e-5)
    scope.block()
    sim.panel_set(time_scale=0.5)
    calls.append(scope.clock.now)
    scope.write(":SING")
    scope.clock.sleep(3.5)
    scope.write(":TFOR")
    scope.clock.sleep(1)
    sim.panel_run_stop()  # 2 s before the end
    cut = taken()
    assert [p.source for p in cut.pieces] == [cut, new]  # its end is the older one's
    sim.answers.missing_channel = "noise"
    noise = (scope.raw("CHAN3", 1, 100) - 249.0) * 7.76

    def says(record, **changes):
        true = record.settings
        channels = {
            name: ClaimedChannel(
                record.volts(name), true.start_s, 1 / true.rate, {"scale": 1.0}
            )
            for name in both
        }
        settings = {"time_scale": true.time_scale, "depth": "6000"}
        claim = Claim(both, channels, True, "trigger or key", 0.0, settings)
        return replace(claim, **changes)

    def channel(claim, name="CHAN1", **changes):
        changed = {name: replace(claim.channels[name], **changes)}
        return replace(claim, channels=dict(claim.channels) | changed)

    first, call, last = calls
    right, volts = says(new), new.volts("CHAN1")
    start, step = new.settings.start_s, 2e-7
    swapped = volts.copy()
    swapped[[0, 5000]] = volts[[5000, 0]]
    vague = {"new": False, "triggered": None, "ran_to_s": None}
    forced = {"triggered": "forced by Beamfind"}
    window = {"volts": volts[1000:2000], "first": 1001}
    beyond = {"volts": volts[[-1, -1]], "first": 6000, "start_s": start + 5999 * step}
    mixed = channel(says(two), volts=one.volts("CHAN1"))
    shown = ClaimedChannel(
        (sim.reads[-4].codes - 127.0) * 0.04, -3e-4, 5e-7, {"scale": "1.0", "on": "1"}
    )
    screen = Claim(("CHAN1",), {"CHAN1": shown}, True, screen=True)
    rows = [
        (right, call, []),
        (channel(right, **window, start_s=start + 1000 * step), call, []),
        (channel(right, settings={"on": "1", "invert": 0, "unit": "VOLT"}), call, []),
        (screen, call, []),
        (says(new, ran_to_s=None), call, []),
        (says(cut, **forced, ran_to_s=2.1), last, []),
        (says(cut, **forced, ran_to_s=1.9), last, ["ran"]),
        (says(cut, **forced), last, ["ran"]),
        (says(cut, ran_to_s=None), last, ["triggered"]),
        (says(old, new=False), 0, []),
        (says(old), first, ["samples"]),  # it was read before the call
        (says(new), new.began + 1e-3, ["new"]),
        (says(new, **forced), call, ["triggered"]),
        # From two records, though CHAN2 looks the same in both.
        (mixed, first, ["samples"]),
        (says(new, **vague, settings={"time_scale": 2e-4}), call, ["settings"]),
        (channel(says(new, **vague), settings={"scale": 2.0}), call, ["settings"]),
        (channel(right, start_s=start + 1e-6), call, ["times"]),
        (channel(right, **window), call, ["times"]),
        (channel(right, step_s=2.001e-7), call, ["times"]),
        (channel(right, start_s=start + 1e-6, step_s=step - 1e-6 / 5999), call, ["times"]),
        (channel(right, volts=volts * 1.1), call, ["samples"]),
        (channel(right, volts=swapped), call, ["samples"]),
        (channel(right, volts=volts[1:]), call, ["samples"]),
        (channel(right, **beyond), call, ["samples"]),
        (channel(says(new, **vague), volts=old.volts("CHAN1")), call, ["samples"]),
        (Claim(("CHAN3",), {"CHAN3": ClaimedChannel(noise, 0, 1e-3)}), last, ["samples"]),
        (replace(screen, screen=False), call, ["samples"]),
        (replace(screen, channels={"CHAN1": replace(shown, step_s=1e-6)}), call, ["times"]),
        (channel(right, volts=volts[:0]), call, ["channels"]),
        (replace(right, channels={"CHAN2": right.channels["CHAN2"]}), call, ["channels"]),
        (Claim((), {}, settings={"rate": 7.0}), call, ["channels"]),
        (Claim((), {}, new=True), call, ["channels"]),
        (Claim(()), call, []),
    ]  # fmt: skip
    for row, (claim, began, wrong) in enumerate(rows):
        found = Judge().judge(sim, began, claim)
        assert [text.split(":")[0] for text in found] == wrong, (row, found)

    judge = Judge()
    for claim in (right, says(new, **vague), says(new, new=False)):
        judge.judge(sim, call, claim, signal="noise", sequence="plain")
    assert judge.claims == {("noise", "plain"): 3}
    assert judge.not_known == {
        ("noise", "plain", "new"): 2,
        ("noise", "plain", "triggered"): 1,
        ("noise", "plain", "ran_to_s"): 1,
    }
