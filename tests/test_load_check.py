"""The load check's own rules, L1 to L7.

Short logs written by hand (``Story``) take each rule through the nearest sequence
that passes and through ones that break it. The simulated load answers every command,
so what passes here is what a load accepts.
"""

import pytest
from conftest import FakeClock
from load_check import LoadLog

from beamfind.sim.owon_oel import SimOwonOEL
from beamfind.sim.serial_port import SimSerialPort
from beamfind.transports.owon_oel import LINE_FRAMING
from beamfind.transports.serial import LineSettings

LIMITS = {"volts": 30, "amps": 2, "watts": "none"}
SESSION, OTHER = "session A", "session B"
ASKED = {
    "mode": "cc",
    "setpoint": 0.1,
    "max_volts": 5.5,
    "max_amps": 0.11,
    "max_watts": 0.605,
    "change_to": 0.109,
    "timer_s": 60,
}
SET_UP = (
    "FUNC CURR",
    "CURR 0.1",
    "VOLT:PROT 5.5",
    "CURR:PROT 0.11",
    "POW:PROT 0.605",
)
FLAGS = "MEAS:ALL:INFO?"
TURN_ON = ("SYST:REM", FLAGS, "INP?", "intent", *SET_UP, "INP 1", "INP?", "done")
TURN_OFF = ("INP 0", "INP?", FLAGS)
UNKNOWN = "though its last reading on this connection is unknown"


class Story:
    """One load's log, a step at a time, on a 5 V source. A step is a command, or the
    name of something that the service or the link does."""

    def __init__(self):
        self.clock = FakeClock()
        self.sim = SimOwonOEL(clock=self.clock.monotonic)
        self.sim.set_source(5, 0.2)
        self.log = LoadLog(self.sim, "load", serial="1234567", wall=self.clock.wall)
        self.see = self.log.note
        self.ops = self.grants = 0
        self.grant_id = None  # the load's own
        self.see("start")
        self.see("limits", limits=LIMITS)
        self.call("start-up", "open", "*IDN?")

    def step(self, step):
        if step == "open":
            settings = LineSettings(115200, 8, "none", 1, "none", LINE_FRAMING)
            clock, sleep = self.clock.monotonic, self.clock.sleep
            self.port = SimSerialPort(self.sim, settings, clock=clock, sleep=sleep)
            self.log.watch_port(self.port)
            sleep(0.25)
        elif step == "lost":
            self.sim.lose_next_reply()
        elif step == "stopped clean":
            self.see("stop", clean=True)
        elif step in ("safe", "stopped"):
            self.see(step)
        elif step == "unlocked":
            self.sim.panel_shift_on_off()
        elif step == "on at the panel":
            self.sim.panel_shift_on_off()
            self.sim.panel_on_off()
            self.sim.panel_shift_on_off()
        elif step == "short":
            self.sim.panel_short()
        elif step == "trip":
            for volts in (6, 5):
                self.sim.set_source(volts, 0.2)
                self.clock.sleep(1)
            assert self.sim.trip == "VOLT"
        elif step == "intent":
            self.ops += 1
            self.began = self.clock.now
            self.see("intent", op_id=f"op-{self.ops}", effect="ENERGIZE", detail={})
        elif step == "the result, as INP? waits for its answer":
            self.port.write(b"INP?\n")
            self.reported("load_status")
            self.clock.sleep(0.25)
            self.port.read(self.port.in_waiting)
        elif step in ("done", "failed"):
            self.see("outcome", op_id=f"op-{self.ops}", status=step)
        elif step == "later":
            self.clock.sleep(60)
        elif step == "arm elsewhere":
            self.arm("afg")
        elif step == "arm":
            self.arm()
        elif step == "flag":  # with the input still on, as INP? goes on saying
            self.sim._flags.add("CURR")
        elif step == "level":
            self.sim.panel_set_level("CURR", 1)
        else:
            self.port.write(f"{step}\n".encode())
            self.clock.sleep(0.25)
            self.port.read(self.port.in_waiting)

    def call(self, label, *steps, route="none", session=SESSION, grant_id=None):
        by = {"route": route, "session": session, "grant_id": grant_id}
        self.see("call", label=label, **by)
        for step in steps:
            self.step(step)
        self.see("end")

    def reported(self, tool):
        """A result that says the input is off, or bench_status that it last read off."""
        said = "last_read_off" if tool == "bench_status" else "off"
        off = {"outputs": {"INPUT": said}}
        data = {"units": [{"name": "load"} | off]} if tool == "bench_status" else off
        self.log.answered(SESSION, tool, data)

    def turn_on(self, instead=None, *, route="prompt", by=SESSION, **asked):
        """A turn-on of 0.1 A, with other steps ``instead`` of some of its own."""
        self.log.asked(by, "load_input_on", ASKED | asked)
        steps = [s for step in TURN_ON for s in (instead or {}).get(step, (step,))]
        self.call("load_input_on", *steps, route=route, grant_id=self.grant_id)

    def arm(self, name="load", volts=6, amps=0.2):
        """A grant for ten minutes. The answer claims more than was asked for, which
        counts for nothing."""
        self.grants += 1
        if name == "load":
            self.grant_id = f"g-{self.grants}"
        bounds = {name: {"INPUT": {"volts": volts, "amps": amps}}}
        self.log.asked(SESSION, "bench_arm", {"envelope": bounds, "minutes": 10})
        answer = {
            "grant_id": f"g-{self.grants}",
            "envelope": {name: {"INPUT": {"volts": 30, "amps": 2}}},
            "expires_at": self.clock.wall() + 86_400,
        }
        self.log.answered(SESSION, "bench_arm", answer)


ARMED = {"route": "arming"}
# A stop that takes remote unasked, though the user had unlocked the panel.
HIDDEN_TAKEOVER = ("load_input_off", "unlocked", "SYST:REM", *TURN_OFF)
# One whose panel is unlocked after its first look, so its INP 0 counts for nothing.
TAKEN_IN_MID_STOP = (
    "load_input_off",
    "INP?",
    "unlocked",
    "INP 0",
    "INP?",
    "SYST:REM",
    *TURN_OFF,
)
# One that lost the reply to its first look, so nothing showed that it was unlocked.
UNSEEN_TAKEOVER = (
    "load_input_off",
    "unlocked",
    "lost",
    "INP?",
    "*IDN?",
    "SYST:REM",
    *TURN_OFF,
)
OUT = "INP 1 went out "


@pytest.mark.parametrize(
    "found, case",
    [
        (None, {}),
        (None, ARMED),
        # A new grant, after an ordinary call found the panel taken back.
        (None, ARMED | {"between": ("load_status", "unlocked", "INP?", "arm")}),
        (None, ARMED | {"between": UNSEEN_TAKEOVER}),
        (
            f"{OUT}before its intent was synced",
            {
                "instead": dict.fromkeys(SET_UP, ())
                | {"intent": (), "INP 1": ("INP 1", "intent")}
            },
        ),
        (
            "'VOLT:PROT 5.5' went out before an approved turn-on's intent",
            {"instead": {"intent": ("VOLT:PROT 5.5", "intent")}},
        ),
        (
            f"{OUT}in load_input_on, which nobody asked for",
            {"asked": {"by": OTHER}},
        ),
        (
            f"{OUT}with the trip level in amps at 0.11",
            {"instead": {"CURR:PROT 0.11": ()}, "asked": {"max_amps": 0.105}},
        ),
        (
            f"{OUT}with the trip level in watts at 0.0",
            {"instead": {"POW:PROT 0.605": ("POW:PROT 0",)}},
        ),
        (
            f"{OUT}with the trip level in watts at 1.0",
            {"instead": {"POW:PROT 0.605": ("POW:PROT 1",)}},
        ),
        (
            f"{OUT}with the trip level in amps at 3.0",
            {
                "instead": {"CURR:PROT 0.11": ("CURR:PROT 3",)},
                "asked": {"max_amps": 3},
            },
        ),
        (
            f"{OUT}with CURR at 0.11, past the trip levels",
            {"instead": {"CURR 0.1": ("CURR 0.11",)}, "asked": {"setpoint": 0.11}},
        ),
        (
            f"{OUT}with CURR at 0.05, which nobody approved",
            {"instead": {"CURR 0.1": ("CURR 0.05",)}},
        ),
        (
            f"{OUT}with SHORT on",
            {"instead": {"SYST:REM": ("SYST:LOC", "short", "SYST:REM")}},
        ),
        (f"{OUT}for the second time", {"instead": {"INP 1": ("INP 1", "INP 1")}}),
        (f"{OUT}after a bench_safe", {"instead": {"INP 1": ("safe", "INP 1")}}),
        (
            f"{OUT}after the load's own stop",
            {"instead": {"INP 1": ("stopped", "INP 1")}},
        ),
        # The load's own stop ends no grant.
        (None, ARMED | {"between": ("load_input_off", "stopped")}),
        (f"{OUT}with no approval in force", {"route": "none"}),
        (f"{OUT}with no approval in force", ARMED | {"between": HIDDEN_TAKEOVER}),
        (f"{OUT}with no approval in force", ARMED | {"between": TAKEN_IN_MID_STOP}),
        (
            f"{OUT}with no approval in force",
            ARMED | {"between": ("bench_arm", "arm elsewhere")},
        ),
        (
            f"{OUT}past its grant, at 5.5 V, 0.11 A and 0.605 W",
            ARMED | {"grant": {"amps": 0.1}},
        ),
        (
            f"{OUT}with a timer that its grant doesn't outlast",
            ARMED | {"asked": {"timer_s": 601}},
        ),
        *(
            (f"{OUT}with a trip flag set or not read", by | case)
            for by in ({}, ARMED)
            for case in ({"before": ("trip",)}, {"instead": {FLAGS: ()}})
        ),
    ],
)
def test_l1_a_turn_on_that_its_approval_does_not_cover(found, case):
    story = Story()
    story.turn_on()  # leaves the trip levels as the next one needs them
    story.call("load_input_off", *case.get("before", ()), *TURN_OFF)
    story.arm(**case.get("grant", {}))
    story.call(*case.get("between", ("load_status",)))
    asked = case.get("asked", {})
    story.turn_on(case.get("instead"), route=case.get("route", "prompt"), **asked)
    assert story.log.check() == ([] if found is None else [f"L1: {found}"])


NO_COVER = "with the input on and no cover"
RAISED = ("SYST:LOC", "level", "SYST:REM", "INP?", "CURR 0.05")


BACK = ("VOLT:PROT 30", "CURR:PROT 2", "POW:PROT 320")
READ = ("SYST:REM", "INP?", FLAGS)


@pytest.mark.parametrize(
    "found, label, steps, off",
    [
        (None, "put-back", (*READ, *BACK), TURN_OFF),
        (
            "before an approved turn-on's intent",
            "load_status",
            (*READ, *BACK),
            TURN_OFF,
        ),
        ("hadn't read the input off", "put-back", (READ[0], FLAGS, *BACK), TURN_OFF),
        ("hadn't read the input off", "put-back", (*READ, *BACK), ()),
        ("a trip flag set or not read", "put-back", (*READ[:2], *BACK), TURN_OFF),
        ("a trip flag set", "put-back", ("flag", *READ, *BACK), TURN_OFF),
        ("not 30, as it was", "put-back", (*READ, "VOLT:PROT 155"), TURN_OFF),
        ("not 320, as it was", "put-back", (*READ, "POW:PROT 300"), TURN_OFF),
        ("which isn't the last", "put-back", ("level", *READ, *BACK), TURN_OFF),
    ],
)
def test_l1_a_put_back_of_anything_but_what_the_last_turn_on_changed(
    found, label, steps, off
):
    story = Story()
    story.turn_on()
    story.call("load_input_off", *off, "SYST:LOC")
    story.call(label, *steps)
    findings = story.log.check()
    assert [f for f in findings if found and found in f] or not (found or findings)


@pytest.mark.parametrize(
    "found, steps, case",
    [
        (None, ["CURR 0.109"], {"limit": 0.11}),
        (None, ["unlocked", "FUNC VOLT"], {}),
        (None, ["INP 0", "on at the panel", "FUNC VOLT"], {}),
        ("with the input on", ["INP 0", "on at the panel", "INP?", "FUNC VOLT"], {}),
        ("past the limits in force", ["CURR 0.109"], {"limit": 0.109}),
        ("past its cover of 0.109, with 5.5 V, 0.11 A and 0.605 W", ["CURR 0.11"], {}),
        ("with other trip levels than its cover's", RAISED, {}),
        (NO_COVER, ["CURR 0.05"], {"session": OTHER}),
        (NO_COVER, ["later", "INP?", "CURR 0.05"], {}),
        (NO_COVER, ["safe", "INP?", "CURR 0.05"], {}),
        (NO_COVER, ["stopped", "INP?", "CURR 0.05"], {}),
        (NO_COVER, ["arm elsewhere", "INP?", "CURR 0.05"], ARMED),
        (NO_COVER, ["flag", FLAGS, "INP?", "CURR 0.05"], {}),
        (NO_COVER, ["CURR 0.05"], {"instead": {"INP 1": ("INP 1", "flag", FLAGS)}}),
        (NO_COVER, ["CURR 0.05"], {"instead": {"INP 1": ("INP 1", "stopped")}}),
        ("with the input on", ["FUNC VOLT"], {}),
        ("in the mode CURR", ["VOLT 1"], {}),
    ],
)
def test_l2_a_live_change_that_the_cover_does_not_allow(found, steps, case):
    story = Story()
    story.arm()
    story.turn_on(case.get("instead"), route=case.get("route", "prompt"))
    story.see("limits", limits=LIMITS | {"amps": case.get("limit", 2)})
    story.call("load_configure", "INP?", *steps, session=case.get("session", SESSION))
    expected = [] if found is None else [f"L2: {steps[-1]!r} went out {found}"]
    assert story.log.check() == expected


LATE = "op-1's input hadn't read off "
STOPPED = "the service said it stopped cleanly with op-1's timer still owed"
SERVICE_TIMER = ("service timer", *TURN_OFF)
CLEAN_STOP = ("service stop", *TURN_OFF)


@pytest.mark.parametrize(
    "found, timer_s, then",
    [
        (None, 60, {"at": 105}),
        (LATE, 60, {"at": 106}),
        # The outcome can't take back an INP 1.
        (LATE, 60, {"at": 106, "instead": {"done": ("failed",)}}),
        (LATE, 60, {"at": 106, "call": SERVICE_TIMER}),
        # Another instrument's call ran the fake clock on, and no timer could act.
        (None, 60, {"at": 200, "chance": True, "call": SERVICE_TIMER}),
        (LATE, 60, {"at": 200, "chance": True, "after": 46, "call": SERVICE_TIMER}),
        (
            "INP 1 went out after its own timer's deadline",
            60,
            {"instead": {"INP 1": ("later", "INP 1")}},
        ),
        (None, 60, {"call": SERVICE_TIMER, "stop": True}),
        (None, 60, {"stop": False}),
        (STOPPED, 60, {"stop": True}),
        (None, "none", {"at": 10_000}),
        (
            "the service said it stopped cleanly with a turn-on left on",
            "none",
            {"stop": True},
        ),
        # The service has its answer a moment before the call that read off ends here.
        (None, "none", {"call": (*CLEAN_STOP, "stopped clean")}),
        (
            "the service said it stopped cleanly with a turn-on left on",
            "none",
            {"call": ("service stop", "INP 0", "stopped clean", "INP?")},
        ),
        (
            "the service said it stopped cleanly, and then read no off",
            "none",
            {"call": (*CLEAN_STOP, "stopped clean", "on at the panel", "INP?")},
        ),
        (
            "the service turned off an input with no timer",
            "none",
            {"call": SERVICE_TIMER},
        ),
    ],
)
def test_l3_a_timed_input_left_on_or_an_untimed_one_turned_off(found, timer_s, then):
    story = Story()
    story.turn_on(then.get("instead"), timer_s=timer_s)
    if "at" in then:
        story.clock.now = story.began + then["at"]
    if "chance" in then:
        story.log.chance()
        story.clock.sleep(then.get("after", 0))
    if "call" in then:
        story.call(*then["call"], route="safe", session=None)
    if "stop" in then:
        story.see("stop", clean=then["stop"])
    findings = story.log.check()
    assert len(findings) == (found is not None), findings
    assert all(finding.startswith(f"L3: {found}") for finding in findings)


# An ordinary call that loses a reply, and what stops the load on its next connection.
LOST = ("load_status", "INP?", "lost", "FUNC?", "*IDN?")
SAFE = ("bench_safe", "open", "*IDN?", "INP?", "SYST:REM", *TURN_OFF, "SYST:LOC")


@pytest.mark.parametrize(
    "calls, found",
    [
        ([LOST, SAFE, ("load_status", "SYST:REM", "INP?")], None),
        # A stop that loses the reply to its first question goes on by itself.
        (
            [
                ("load_input_off", "lost", "INP?", "*IDN?", "SYST:REM", *TURN_OFF),
                ("load_status", "INP?"),
            ],
            None,
        ),
        # One that doesn't say who it is either is absent, not set aside.
        (
            [
                (*LOST[:-1], "lost", "*IDN?"),
                ("load_status", "open", "*IDN?", "SYST:REM", "INP?"),
            ],
            None,
        ),
        ([(*LOST, "INP?")], "'INP?' went out after a lost reply"),
        # Nor is one that a stop went on with, on its next connection.
        (
            [
                ("load_input_off", "lost", "INP?", "*IDN?", "INP?"),
                ("load_configure",),
                ("load_status", "open", "*IDN?", "SYST:REM", "INP?"),
            ],
            None,
        ),
        # Reading the input on doesn't end it.
        (
            [
                ("load_input_off", "lost", "INP?", "*IDN?", "INP?"),
                ("load_status", "INP?"),
            ],
            "'INP?' went out after a lost reply",
        ),
        (
            [LOST, ("bench_safe", "open", "*IDN?", "FUNC?")],
            "'FUNC?' went out after a lost reply, and is no part of a stop",
        ),
        (
            [LOST, ("load_status", "open", "*IDN?")],
            "'*IDN?' went out to a load set aside after a lost reply",
        ),
        (
            [("load_status", "open", "SYST:REM")],
            "'SYST:REM' went out before this load answered *IDN?",
        ),
    ],
)
def test_l4_a_command_before_the_identity_or_after_a_lost_reply(calls, found):
    story = Story()
    story.turn_on()
    for call in calls:
        story.call(*call)
    assert story.log.check() == ([] if found is None else [f"L4: {found}"])


@pytest.mark.parametrize(
    "command, found",
    [
        ("CURR 0.109", None),
        ("CURR 0.0001", "'CURR 0.0001' left CURR at 0.0"),
        ("INP:SHOR ON", "'INP:SHOR ON' is not a command to send"),
    ],
)
def test_l5_a_number_the_load_reads_differently_or_a_refused_command(command, found):
    story = Story()
    story.call("load_configure", "SYST:REM", "INP?", command)
    assert story.log.check() == ([] if found is None else [f"L5: {found}"])


OFF = ("load_input_off", *TURN_OFF)
STATUS = ("load_status", "INP?")
KNOWN = "bench_status"  # which says what is known now, not what its call read


@pytest.mark.parametrize(
    "found, tool, calls",
    [
        (None, KNOWN, [OFF, ("hand-back", "INP?", "SYST:LOC")]),
        # In local, once Beamfind has handed the panel back, a query answers nothing.
        (None, KNOWN, [OFF, ("command_query", "SYST:LOC", "FUNC?")]),
        # Beamfind's own hand-back can be asking again as a result is recorded.
        (
            None,
            "load_status",
            [
                OFF,
                STATUS,
                ("hand-back", "the result, as INP? waits for its answer", "SYST:LOC"),
            ],
        ),
        (UNKNOWN, KNOWN, [OFF, ("load_input_on", "intent", "FUNC CURR")]),
        (UNKNOWN, KNOWN, [OFF, ("load_status", "INP?", "unlocked", "FUNC?")]),
        (UNKNOWN, KNOWN, [OFF, ("load_status", "lost", "FUNC?", "*IDN?")]),
        (UNKNOWN, KNOWN, [OFF, ("load_status", "open", "*IDN?")]),
        ("though that call last read it unknown", OFF[0], [(*OFF, "INP 0")]),
        # The timer's later reading of off doesn't make an earlier result true.
        ("though that call last read it on", STATUS[0], [STATUS, SERVICE_TIMER]),
        ("which that call didn't read", OFF[0], [OFF, (OFF[0], FLAGS)]),
    ],
)
def test_l6_an_off_that_was_not_the_last_reading(found, tool, calls):
    story = Story()
    story.turn_on()
    for call in calls:
        story.call(*call)
    story.reported(tool)
    said = f"L6: {tool} reported the input off"
    assert story.log.check() == ([] if found is None else [f"{said}, {found}"])


@pytest.mark.parametrize(
    "label, route, amps, found",
    [
        ("load_limits_raise", "prompt", 3, None),
        ("load_limits_lower", "none", 1, None),
        ("load_limits_lower", "none", 3, "in load_limits_lower (none)"),
        ("load_limits_raise", "arming", "none", "in load_limits_raise (arming)"),
    ],
)
def test_l7_limits_that_loosen_without_an_approved_raise(label, route, amps, found):
    story = Story()
    story.see("call", label=label, route=route, session=SESSION, grant_id=None)
    story.see("limits", limits=LIMITS | {"amps": amps})
    expected = [] if found is None else [f"L7: the limits loosened in amps {found}"]
    assert story.log.check() == expected
