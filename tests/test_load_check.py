"""The load check's own rules, L1 to L7.

Short logs written by hand (``Story``) take each rule through the nearest sequence
that passes and through ones that break it. The simulated load answers every command,
so what passes here is what a load accepts.
"""

from contextlib import suppress

import pytest
from conftest import FakeClock
from load_check import LoadLog

from beamfind.sim.owon_oel import SimOwonOEL
from beamfind.sim.serial_port import SimSerialPort
from beamfind.transports.discovery import DiscoveryError, find_serial
from beamfind.transports.owon_oel import LINE_FRAMING
from beamfind.transports.serial import LineSettings
from tests.transports.test_discovery import FakeTtys

LIMITS = {"volts": 30, "amps": 2, "watts": "none"}
SESSION, OTHER = "session A", "session B"
ASKED = {
    "mode": "cc",
    "setpoint": 0.1,
    "max_volts": 5.5,
    "max_amps": 0.11,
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
AN_OFF = (
    "L6: load_input_off reported the input off, though its last reading on this"
    " connection is"
)


class Story:
    """One load's log, a step at a time, on a 5 V source. A step is a command, or the
    name of something that the service or the link does."""

    def __init__(self):
        self.clock = FakeClock()
        self.sim = SimOwonOEL(clock=self.clock.monotonic)
        self.sim.set_source(5, 0.2)
        self.log = LoadLog(self.sim, "load", serial="1234567", wall=self.clock.wall)
        self.see = self.log.note
        self.ops = 0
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
        elif step == "safe":
            self.see("safe")
        elif step == "unlocked":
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
        elif step == "done":
            self.see("outcome", op_id=f"op-{self.ops}", status="done")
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

    def turn_on(self, instead=None, *, route="prompt", by=SESSION, **asked):
        """A turn-on of 0.1 A, with other steps ``instead`` of some of its own."""
        self.log.asked(by, "load_input_on", ASKED | asked)
        steps = [s for step in TURN_ON for s in (instead or {}).get(step, (step,))]
        self.call("load_input_on", *steps, route=route, grant_id="g-1")

    def granted(self, volts, amps, seconds):
        self.log.answered(
            SESSION,
            "bench_arm",
            {
                "grant_id": "g-1",
                "envelope": {"load": {"INPUT": {"volts": volts, "amps": amps}}},
                "expires_at": self.clock.wall() + seconds,
            },
        )


ARMED = {"route": "arming"}
# A stop that takes remote unasked, though the user had unlocked the panel.
HIDDEN_TAKEOVER = ("unlocked", "SYST:REM", *TURN_OFF)
OUT = "INP 1 went out "


@pytest.mark.parametrize(
    "found, case",
    [
        (None, {}),
        (None, ARMED),
        (None, {"before": ("trip",)}),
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
        (f"{OUT}with no approval in force", {"route": "none"}),
        (f"{OUT}with no approval in force", ARMED | {"between": HIDDEN_TAKEOVER}),
        (
            f"{OUT}past its grant, at 5.5 V, 0.11 A and 0.605 W",
            ARMED | {"grant": (6, 0.1)},
        ),
        (
            f"{OUT}with a timer that its grant doesn't outlast",
            ARMED | {"asked": {"timer_s": 601}},
        ),
        (
            f"{OUT}under a grant, with a trip flag set or not read",
            ARMED | {"before": ("trip",)},
        ),
        (
            f"{OUT}under a grant, with a trip flag set or not read",
            ARMED | {"instead": {FLAGS: ()}},
        ),
    ],
)
def test_l1_a_turn_on_that_its_approval_does_not_cover(found, case):
    story = Story()
    story.turn_on()  # leaves the trip levels as the next one needs them
    story.call("load_input_off", *case.get("before", ()), *TURN_OFF)
    story.granted(*case.get("grant", (6, 0.2)), 600)
    story.call("load_input_off", *case.get("between", ()))
    asked = case.get("asked", {})
    story.turn_on(case.get("instead"), route=case.get("route", "prompt"), **asked)
    assert story.log.check() == ([] if found is None else [f"L1: {found}"])


@pytest.mark.parametrize(
    "steps, session, amps, found",
    [
        (["CURR 0.109"], SESSION, 0.11, None),
        (["unlocked", "FUNC VOLT"], SESSION, 2, None),
        (["CURR 0.109"], SESSION, 0.109, "past the limits in force"),
        (["CURR 0.11"], SESSION, 2, "past its cover of 5.5 V, 0.11 A and 0.605 W"),
        (["CURR 0.05"], OTHER, 2, "with the input on and no cover"),
        (["FUNC VOLT"], SESSION, 2, "with the input on"),
        (["VOLT 1"], SESSION, 2, "in the mode CURR"),
    ],
)
def test_l2_a_live_change_that_the_cover_does_not_allow(steps, session, amps, found):
    story = Story()
    story.turn_on()
    story.see("limits", limits=LIMITS | {"amps": amps})
    story.call("load_configure", "INP?", *steps, session=session)
    expected = [] if found is None else [f"L2: {steps[-1]!r} went out {found}"]
    assert story.log.check() == expected


@pytest.mark.parametrize(
    "timer_s, then, found",
    [
        (60, 105, None),
        (60, 106, "the timer of op-1 was due 46 s ago, and the input hasn't read off"),
        (60, "exit", "the service ended with op-1's input still on"),
        ("none", 10_000, None),
        ("none", "exit", None),
        ("none", "service timer", "the service turned off an input with no timer"),
        (60, "service timer", None),
    ],
)
def test_l3_a_timed_input_left_on_or_an_untimed_one_turned_off(timer_s, then, found):
    story = Story()
    story.turn_on(timer_s=timer_s)
    if then == "exit":
        story.see("exit", state=story.log.state())
    elif then == "service timer":
        story.call(then, *TURN_OFF, route="safe", session=None)
    else:
        story.clock.now = story.began + then
    findings = story.log.check()
    assert len(findings) == (found is not None)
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


@pytest.mark.parametrize(
    "call, reading",
    [
        (("load_input_off", "SYST:LOC"), None),
        (("load_input_off", "INP 0"), "unknown"),
        (("load_input_on", "intent", "FUNC CURR"), "unknown"),
        (("load_status", "lost", "FUNC?", "*IDN?"), "unknown"),
        (("load_status", "open", "*IDN?"), "unknown"),
    ],
)
def test_l6_an_off_that_was_not_the_last_reading(call, reading):
    story = Story()
    story.turn_on()
    story.call("load_input_off", *TURN_OFF)
    story.call(*call)
    story.log.answered(SESSION, "load_input_off", {"outputs": {"INPUT": "off"}})
    expected = [] if reading is None else [f"{AN_OFF} {reading}"]
    assert story.log.check() == expected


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


def test_another_cable_in_the_loads_port_is_not_the_load(tmp_path):
    """Nothing on the wire shows which cable was opened, so the log can't."""
    ttys = FakeTtys(tmp_path / "sys")
    ttys.add_cable("ttyUSB0", "1-2", "0403", "6001", serial=None)
    found = None
    with suppress(DiscoveryError):
        found = find_serial(
            "1a86", "7523", usb_port="1-2", sysfs_root=ttys.root, dev_root=ttys.dev
        )
    assert found is None
