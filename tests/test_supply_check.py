"""The supply check's own rules, S1 to S9, the movers and the last look.

Short logs written by hand (``Story``) break each rule, one clause at a time. The
simulated supply answers every command. The logs that pass are the conformance checks',
since the supply check judges those.
"""

from collections import Counter
from decimal import Decimal
from types import SimpleNamespace

import pytest
import supply_check
import test_scope_property as machine
from conftest import FakeClock
from hypothesis import Phase, settings
from hypothesis.stateful import RULE_MARKER, run_state_machine_as_test
from supply_check import SupplyLog

from beamfind.sim.kernel import SimKernelPort
from beamfind.sim.rigol_dp800 import SimRigolDP800

CAPS = {"supply_volts_cap": True, "supply_amps_cap": True}
LIMITS = {
    "CH1": {"volts": 5.5, "amps": 1, **CAPS},
    "CH2": {"volts": 12, "amps": 1, **CAPS},
    "CH3": {"volts": "none", "amps": 1, "high_voltage_v": 3},
}
HELD = {"CH1": (5, 0.5), "CH2": (4, 0.2), "CH3": (4, 0.2)}
EXPECT = {ch: {"volts": volts, "amps": amps} for ch, (volts, amps) in HELD.items()}
OFFS = dict.fromkeys(LIMITS, "off")
ASKED = {"channels": ["CH1"], "expect": EXPECT, "timer_s": 60, "notes": []}


def look(channel):
    source, output = f":SOURce{channel[2:]}", ":OUTPut"
    found = [f"{output}? {channel}", f"{source}:VOLTage?", f"{source}:CURRent?"]
    for which in (f"{output}:OVP", f"{output}:OCP"):
        found += [f"{which}{what}? {channel}" for what in (":VALue", "", ":QUES")]
    return found


ON, ON_2, OFF = ":OUTPut CH1,ON", ":OUTPut CH2,ON", ":OUTPut CH1,OFF"
OFF_2, OFF_3 = ":OUTPut CH2,OFF", ":OUTPut CH3,OFF"
OFF_ALL, OFF_LOST = (OFF, OFF_2, OFF_3), f"{OFF}, dropped"
STATE, *_ = LOOK = look("CH1")
BOTH = [*LOOK, *look("CH2")]
EVERY = [f":OUTPut? {channel}" for channel in LIMITS]
VOLTS, AMPS, OCP = ":SOURce1:VOLTage ", ":SOURce1:CURRent ", ":OUTPut:OCP:VALue CH1,"


class Story:
    """One supply's log, a step at a time. It holds HELD, with its outputs off and with the
    shutoffs that LIMITS ask for. A step is a command, a function of the simulated supply,
    new limits, or the name of something that the service or the link does."""

    def __init__(self):
        self.clock, self.ops = FakeClock(), 0
        self.sim = SimRigolDP800("DP832A", clock=self.clock.monotonic)
        wall = self.clock.wall
        self.log = SupplyLog(self.sim, "psu", serial=self.sim.serial, wall=wall)
        for channel, (volts, amps) in HELD.items():
            self.sim.panel_set(channel, volts=str(volts), amps=str(amps))
        for channel, volts in (("CH1", "5.5"), ("CH2", "12")):
            self.sim.panel_set_protection(channel, "OVP", on=True, level=volts)
            self.sim.panel_set_protection(channel, "OCP", on=True, level="1")
        self.log.note("start")
        self.step(LIMITS)
        self.call("status", "open", "*IDN?")

    def step(self, step):
        if callable(step):
            step(self.sim)
        elif isinstance(step, dict):
            self.log.note("limits", limits=step)
        elif step == "open":
            clock, sleep = self.clock.monotonic, self.clock.sleep
            self.port = SimKernelPort(self.sim, clock=clock, sleep=sleep)
            self.log.note("open")
            self.log._watch_port(self.port)
        elif step == "a new service":
            self.log.note("start")
            self.step(LIMITS)
        elif step == "clear":
            self.port.clear()
        elif step in ("safe", "stopped", "tick", "opening", "given_up"):
            self.log.note(step)
        elif step == "again":  # the same call, with nobody asking
            self.log.note("end")
            self.log.note("call", **self.runs)
        elif step == "read":
            self.port.read(1000)
        elif step in ("lost", "gone"):  # a reply, or the supply itself
            what = {"lost": "AmbiguousIO", "gone": "DeviceGone"}[step]
            self.log.note("broke", what=what)
        elif step == "a minute":
            self.clock.sleep(60)
        elif step == "intent":
            self.ops += 1
            self.log.note("intent", op_id=f"op-{self.ops}", effect="ENERGIZE")
        elif step in ("done", "failed"):
            self.log.note("outcome", op_id=f"op-{self.ops}", status=step)
        else:
            command, _, how = step.partition(", ")
            if how in ("dropped", "timed out"):  # it never arrives
                self.log.note("write", text=f"{command}\n")
                self.log.note("wrote", late=how == "timed out")
                if how == "timed out" or "?" in command:
                    self.step("lost")
                return
            self.port.write(f"{command}\n".encode())
            if how in ("silent", "half read"):
                self.sim._replies.clear()
                self.log.note("broke", what="AmbiguousIO", heard=how == "half read")
            elif how == "garbled":
                self.sim._replies.clear()
                self.log.note("read", data="OFF\n")
            elif "?" in command and not how:
                self.port.read(1000)

    def call(self, tool, *steps, route="none", asked=None, says=None, text=""):
        """What runs, by its name without the supply's, and what its result says."""
        label = tool if tool.startswith("bench") else f"psu_{tool}"
        if asked is not None:
            self.log.asking("A", label, asked)
        self.runs = {"label": label, "route": route, "session": "A", "grant_id": None}
        self.log.note("call", **self.runs)
        for step in steps:
            self.step(step)
        self.log.note("end")
        if not tool.startswith("service"):
            self.log.answered("A", label, says, text)

    def turn_on(self, *steps, route="prompt", says="", **asked):
        """A turn-on of CH1 with a minute's timer, or ``steps`` in place of its own."""
        steps = steps or ("intent", *LOOK, ON, STATE, "done")
        self.call("output_on", *steps, route=route, asked=ASKED | asked, text=says)

    def on(self):
        """The same, with nothing wrong about it."""
        self.turn_on()
        assert not self.log.check() and self.sim.channel("CH1").output

    def set_live(self, *steps, route="prompt", **asked):
        """CH1 is on, and then changed to 5.2 V, or by ``steps``."""
        self.on()
        given = {"channel": "CH1", "expect_before": EXPECT["CH1"], "timer_s": 60}
        steps = steps or ("intent", f"{VOLTS}5.2", "done")
        given |= {"volts": 5.2} | asked
        self.call("set_live", *steps, route=route, asked=given)

    def configure(self, *steps, **asked):
        self.call("configure", *steps, asked={"channel": "CH1", **asked})

    def stop(self, *steps, says=None, tool="output_off", only=None):
        asked = {} if only is None else {"channels": only}
        self.call(tool, *steps, route="safe", says=says, asked=asked)

    def shut_down(self, *steps):
        """The service's own stop takes these steps, and the service has stopped. The
        worker's thread hasn't noted yet that the call ended."""
        self.log.note("call", label="service stop", route="safe", session=None)
        for step in steps:
            self.step(step)
        self.log.note("stop", clean=True)

    def follow(self, *steps):
        """A status that takes these steps, and then a call for each list of steps."""
        self.call("status", *[step for step in steps if not isinstance(step, list)])
        for own in steps:
            if isinstance(own, list):
                self.call("status", *own)

    def refused(self, *channels):
        """A stop that never ran."""
        self.log.asking("A", "psu_output_off", {"channels": [*channels]})
        self.log.answered("A", "psu_output_off", None)

    def queued(self):
        """A turn-on that was asked for before a stop, and runs after it."""
        self.log.asking("A", "psu_output_on", ASKED)
        self.stop(OFF, STATE, only=["CH1"], says={"outputs": {"CH1": "off"}})
        self.call("output_on", *READY, ON, route="prompt")

    def wait(self, *steps):
        """Past the minute, and the slack."""
        for step in (*steps, "a minute", "a minute", "tick"):
            self.step(step)


def pull(sim):
    sim.gone = True


def replug(sim):
    sim.gone = True
    sim.gone = False


def key(sim, channel="CH1"):
    sim.panel_output_key(channel)


def shutoff(which, **how):
    return lambda sim: sim.panel_set_protection("CH1", which, **how)


def program(which, step):
    return lambda sim: sim.panel_set_program("CH1", which, True, [step])


def track(sim):
    sim.panel_set_pair(track_together=False)
    sim.panel_set_track("CH1", True)


def sync(sim):
    sim.panel_set_pair(sync=True)


def line(sim):
    sim.panel_set_trigger_input("D1", True, channels=["CH3"])


def trip(sim):
    shutoff("OVP", level="4")(sim)


def ch1(**fields):
    return LIMITS | {"CH1": LIMITS["CH1"] | fields}


def psu(**entry):
    return {"units": [{"name": "psu", **entry}]}


FOUR = {"volts": 4, "amps": 0.5}
TWO = {"channels": ["CH1", "CH2"]}
READY = ["intent", *LOOK]
CLEAR = ":OUTPut:OVP:CLEAR CH1"
AGAIN = "lost", "open", "*IDN?"
STARTS_AGAIN = "open", "*IDN?", OFF, OFF_2
CH1_OFF = {"outputs": {"CH1": "off"}}
WHO_LOST = "open", "*IDN?, dropped", "clear", "*IDN?"
# Two timers' own turn-off. The link goes once the first output has read off.
TWO_TIMERS = OFF, STATE, OFF_2, "gone", "again", "open", "*IDN?", OFF_2, EVERY[1]
WIDER = ch1(volts=9)
NOT_SENT = ":OUTPut ON", ":OUTPut:STATe CH1,ON", f"{VOLTS}5E0", f"{VOLTS}+5", "*TRG"
NOT_SENT += ":SOURce1:VOLTage:PROTection:CLEar", ":OUTPut:OVP CH1,OFF", ":TIMEr OFF"
NOT_SENT += ":VOLTage?", ":TRIGger:OUT? D0", OFF, f"{VOLTS}4"
# What a new service begins with, and an ordinary call of its own.
BEGINS = ["open", "*IDN?", *EVERY], ["*OPT?", STATE, ":SYSTem:ERRor?", ":SYSTem:LOCal"]
# Each rule, what the check says of it, and what breaks it. With no rule nothing does.
BROKEN = [
    ("S1", "unapproved", lambda s: s.call("output_on", *READY, ON, route="prompt")),
    ("S1", "unapproved", lambda s: s.turn_on(route="arming")),
    ("S1", "unapproved", lambda s: s.configure(*READY, ON)),
    ("S1", "nobody named", lambda s: s.turn_on(*READY, ON_2)),
    ("S1", "before the call's intent", lambda s: s.turn_on(*LOOK, ON)),
    ("S1", "after a stop", lambda s: s.turn_on(*READY, "stopped", ON)),
    ("S1", "after a stop", lambda s: s.turn_on("safe", *READY, ON)),
    ("S1", "after a stop", lambda s: s.queued()),
    ("S1", "own deadline", lambda s: s.turn_on(*READY, "a minute", ON)),
    (
        "S1",
        "unapproved",
        lambda s: s.turn_on(*READY, "gone", "again", "open", "*IDN?", *READY, ON),
    ),
    ("S1", "OVP tripped", lambda s: (s.on(), s.turn_on(trip, *READY, ON))),
    ("S1", "out of turn", lambda s: s.turn_on(*READY, ON, ON)),
    ("S1", "out of turn", lambda s: s.turn_on("intent", *BOTH, ON_2, ON, **TWO)),
    ("S1", "sent since", lambda s: s.turn_on("intent", *BOTH, ON, STATE, ON_2, **TWO)),
    ("S1", "called done", lambda s: s.turn_on("intent", *BOTH, ON, "done", **TWO)),
    ("S1", "wasn't OFF", lambda s: s.turn_on(key, *READY, ON)),
    ("S1", "its volts at 5.000, not 4", lambda s: s.turn_on(expect={"CH1": FOUR})),
    ("S1", "volts above 4,", lambda s: s.turn_on(ch1(volts=4), *READY, ON)),
    ("S1", "amps above 0.4,", lambda s: s.turn_on(ch1(amps=0.4), *READY, ON)),
    (
        "S1",
        "voltage shutoff off",
        lambda s: s.turn_on(shutoff("OVP", on=False), *READY, ON),
    ),
    (
        "S1",
        "current shutoff at 2",
        lambda s: s.turn_on(shutoff("OCP", level="2"), *READY, ON),
    ),
    (
        "S1",
        "prompt didn't say",
        lambda s: s.turn_on("intent", *look("CH3"), ":OUTPut CH3,ON", channels=["CH3"]),
    ),
    ("Last look", "", lambda s: s.turn_on("intent", ON)),
    ("Last look", "", lambda s: s.turn_on(*LOOK, "intent", ON)),
    ("Last look", "", lambda s: s.turn_on(*READY[:-1], ON)),
    ("Last look", "", lambda s: s.turn_on(*READY, ":SYSTem:ERRor?", ON)),
    ("Last look", "", lambda s: s.turn_on(*READY, ON, ON_2, **TWO)),
    ("Last look", "", lambda s: s.turn_on(*READY, f"{OCP}0.9", ON)),
    ("S2", "wasn't OFF", lambda s: (s.on(), s.configure(f"{VOLTS}5.2", volts=5.2))),
    ("S2", "wasn't ON", lambda s: s.set_live("intent", key, f"{VOLTS}5.2")),
    ("S2", "unapproved", lambda s: s.set_live(route="none")),
    ("S2", "before the call's intent", lambda s: s.set_live(f"{VOLTS}5.2")),
    ("S2", "after a stop", lambda s: s.set_live("intent", "safe", f"{VOLTS}5.2")),
    ("S2", "nobody named", lambda s: s.set_live(channel="CH2")),
    ("S2", "its volts at 5.000, not 4", lambda s: s.set_live(expect_before=FOUR)),
    ("S2", "OVP tripped", lambda s: s.set_live("intent", trip, f"{VOLTS}5.2")),
    (
        "S2",
        "is above",
        lambda s: s.set_live("intent", f"{AMPS}0.8", f"{VOLTS}4", volts=4, amps=0.8),
    ),
    ("S2", "nobody asked for", lambda s: s.set_live(volts=5.1)),
    (
        "S2",
        "volts above 5.5,",
        lambda s: s.set_live("intent", f"{VOLTS}5.7", volts=5.7),
    ),
    (
        "S2",
        "amps above 0.4,",
        lambda s: s.set_live(ch1(amps=0.4), "intent", f"{VOLTS}5.2"),
    ),
    ("S2", "called done", lambda s: s.set_live("intent", "done")),
    ("S2", "called done", lambda s: s.set_live(amps=0.4)),
    ("S3", "hadn't read off", lambda s: (s.on(), s.wait())),
    # The end of its call is noted only after the clock has moved on.
    (
        None,
        "",
        lambda s: (
            s.on(),
            s.step("a minute"),
            s.call("service timer", OFF, STATE, "a minute", "tick", route="safe"),
        ),
    ),
    ("S3", "hadn't read off", lambda s: (s.on(), s.stop(*EVERY, OFF), s.wait())),
    (
        "S3",
        "hadn't read off",
        lambda s: (s.on(), s.stop(OFF, "open", "*IDN?", *EVERY), s.wait()),
    ),
    (
        "S3",
        "hadn't read off",
        lambda s: (s.on(), s.stop(OFF, *EVERY, key, STATE), s.wait()),
    ),
    (
        "S3",
        "hadn't read off",
        lambda s: (s.set_live("intent", f"{VOLTS}5.2", timer_s=600), s.wait()),
    ),
    ("S3", "hadn't read off", lambda s: (s.turn_on(*READY, ON), s.wait())),
    (
        None,
        "",
        lambda s: (
            s.turn_on("intent", *BOTH, ON, ON_2, "done", **TWO),
            s.step("a minute"),
            s.call("service timer", *TWO_TIMERS, route="safe"),
            s.wait(),
        ),
    ),
    ("S3", "a clean stop left", lambda s: (s.on(), s.log.note("stop", clean=True))),
    ("S3", "a clean stop left", lambda s: (s.on(), s.shut_down())),
    (None, "", lambda s: (s.on(), s.shut_down(OFF, STATE))),
    (
        "S3",
        "hadn't read off",
        lambda s: (s.on(), s.shut_down("a minute", "a minute", OFF, STATE)),
    ),
    ("S3", "called failed", lambda s: s.turn_on(*READY, ON, "failed")),
    ("S3", "called failed", lambda s: s.turn_on("intent", CLEAR, "failed")),
    ("S3", "called failed", lambda s: s.set_live("intent", f"{VOLTS}5.2", "failed")),
    ("S4", "before this supply", lambda s: s.call("status", "open", STATE)),
    ("S4", "before this supply", lambda s: s.stop("*IDN?", "clear", OFF)),
    ("S4", "after a lost reply", lambda s: s.call("status", *AGAIN)),
    ("S4", "after a lost reply", lambda s: s.stop(*AGAIN, OFF, ":SYSTem:ERRor?")),
    ("S4", "after a lost reply", lambda s: s.follow(STATE, "lost", *BEGINS)),
    (None, "", lambda s: s.stop(*WHO_LOST, *OFF_ALL, *EVERY, "*OPT?")),
    (
        "S4",
        "after a lost reply",
        lambda s: (
            s.call("status", f"{STATE}, dropped"),
            s.stop(*WHO_LOST, *OFF_ALL, *EVERY[:2], "*OPT?"),
        ),
    ),
    (None, "", lambda s: s.follow(STATE, "lost", "a new service", *BEGINS)),
    (
        "S4",
        "after a lost reply",
        lambda s: (s.stop(*AGAIN, OFF, STATE), s.configure(STATE)),
    ),
    # Two stops that read every output off between them don't end it. One has to.
    (
        "S4",
        "after a lost reply",
        lambda s: (
            s.stop(*AGAIN, OFF, STATE, EVERY[1]),
            s.stop(OFF, EVERY[2]),
            s.configure(STATE),
        ),
    ),
    *(
        ("S5", f"{text!r} went out", lambda s, text=text: s.call("status", text))
        for text in NOT_SENT
    ),
    ("S5", "nobody asked for", lambda s: s.configure(f"{VOLTS}4", volts=4.1)),
    ("S5", "nobody asked for", lambda s: s.configure(":SOURce2:VOLTage 4", volts=4)),
    ("S5", "above its limit of 5.5", lambda s: s.configure(f"{VOLTS}6", volts=6)),
    ("S5", "the supply refused", lambda s: s.configure(f"{VOLTS}33", volts=33)),
    ("S5", "left it at 4.001", lambda s: s.configure(f"{VOLTS}4.0004", volts=4.0004)),
    (
        "S5",
        "left it at",
        lambda s: s.configure(track, ":SOURce2:VOLTage 5", channel="CH2", volts=5),
    ),
    ("S5", "last resort", lambda s: s.call("status", "*IDN?", "clear")),
    ("S5", "last resort", lambda s: s.stop("*IDN?", "clear", "*IDN?", "clear")),
    ("S5", "last resort", lambda s: s.stop(OFF, "clear")),
    ("S6", "it read unknown", lambda s: s.stop(OFF, says={"outputs": OFFS})),
    ("S6", "it read unknown", lambda s: s.stop(*EVERY, OFF, says={"outputs": OFFS})),
    (
        "S6",
        "it read unknown",
        lambda s: s.stop(*EVERY, "lost", says={"outputs": OFFS}),
    ),
    (
        "S6",
        "it read unknown",
        lambda s: s.stop(*EVERY, "open", says={"outputs": OFFS}),
    ),
    (
        "S6",
        "it read on",
        lambda s: (
            s.on(),
            s.call("status", *EVERY, says={"outputs": {"CH1": {"output": "off"}}}),
        ),
    ),
    (
        "S6",
        "it read unknown",
        lambda s: s.stop(
            tool="bench_safe", says={"units": {"psu": {}}, "all_off": True}
        ),
    ),
    (
        "S6",
        "it read on",
        lambda s: (
            s.on(),
            s.call("bench_status", says=psu(outputs={"CH1": "last_read_off"})),
        ),
    ),
    (
        "S6",
        "it read unknown",
        lambda s: s.call("bench_status", says=psu(voltages={"CH2": "CH2 is off."})),
    ),
    (
        "S6",
        "it read on",
        lambda s: (s.on(), s.call("status", *EVERY, text="CH1 still reads off")),
    ),
    # The answer about CH1 comes in place of the one about CH2, which is on.
    (
        "S6",
        "CH2 off",
        lambda s: s.stop(
            lambda sim: key(sim, "CH2"),
            f"{STATE}, unread",
            EVERY[1],
            says={"outputs": {"CH2": "off"}},
        ),
    ),
    (
        "S6",
        "called CH1 off, and it read unknown",
        lambda s: (s.call("status", *EVERY), s.call("status", says=CH1_OFF)),
    ),
    (
        "S6",
        "it read unknown",
        lambda s: s.turn_on(channels=["CH1"], says="CH1 is on, CH2 and CH3 are not."),
    ),
    ("S7", "unapproved", lambda s: s.configure(f"{OCP}0.9")),
    ("S7", "before the call's intent", lambda s: s.turn_on(":OUTPut:OVP CH1,ON")),
    ("S7", "nobody named", lambda s: s.turn_on("intent", ":OUTPut:OVP CH2,ON")),
    ("S7", "wasn't OFF", lambda s: (s.on(), s.turn_on("intent", f"{OCP}0.9"))),
    ("S7", "looser", lambda s: s.turn_on("intent", f"{OCP}1.5")),
    ("S7", "don't say", lambda s: s.turn_on("intent", CLEAR)),
    # A stop's order: its OFFs first, and one round of them with nothing in between.
    ("S8", "before a stop's first OFF", lambda s: s.stop(STATE, *OFF_ALL, *EVERY)),
    ("S8", "went out before the OFFs of ['CH2', 'CH3']", lambda s: s.stop(OFF, STATE)),
    (
        "S8",
        "new connection came before the OFFs of ['CH2', 'CH3']",
        lambda s: s.stop(OFF, "open", "*IDN?", OFF_2, OFF_3, *EVERY),
    ),
    # Its end: each output went off, or was told again.
    (None, "", lambda s: (s.on(), s.stop(*OFF_ALL, *EVERY, says={"outputs": OFFS}))),
    (None, "", lambda s: s.stop(OFF_LOST, STATE, only=["CH1"], says=CH1_OFF)),
    ("S8", "left CH1 after 0", lambda s: s.refused("CH1", "CH4")),
    (None, "", lambda s: s.refused("CH4")),
    ("S8", "left CH2 after 0", lambda s: s.stop(OFF, STATE, only=["CH2"])),
    (
        "S8",
        "left CH1 after 1",
        lambda s: (s.on(), s.stop(OFF_LOST, OFF_2, OFF_3, *EVERY, OFF_2, OFF_3)),
    ),
    ("S8", "left CH1 after 1", lambda s: s.stop(OFF, STATE, key, STATE, only=["CH1"])),
    (
        "S8",
        "left CH1 after 2",
        lambda s: (s.on(), s.stop(OFF_LOST, OFF_LOST, STATE, only=["CH1"])),
    ),
    (
        None,
        "",
        lambda s: (
            s.on(),
            s.stop(OFF_LOST, STATE, OFF_LOST, OFF_2, OFF_3, *EVERY, only=["CH1"]),
        ),
    ),
    # It covers them all after a lost answer, and one OFF will do for the others.
    (
        "S8",
        "left CH2 after 0",
        lambda s: (
            s.call("status", f"{STATE}, dropped"),
            s.stop("open", "*IDN?", OFF, *EVERY, only=["CH1"]),
        ),
    ),
    # It may leave one that's out of reach, or once the link was broken twice.
    (None, "", lambda s: s.stop(OFF, pull, "gone", "opening")),
    (
        None,
        "",
        lambda s: s.stop(lambda sim: setattr(sim, "serial", "7654321"), "opening"),
    ),
    ("S8", "left CH1 after 0", lambda s: s.stop("open", "*IDN?, garbled")),
    ("S8", "left CH1 after 0", lambda s: s.stop("open", "*IDN?, dropped")),
    (
        None,
        "",
        lambda s: (
            s.call("status", f"{STATE}, dropped"),
            s.stop("open", "*IDN?", f"{OFF}, timed out"),
        ),
    ),
    ("S8", "left CH1 after 0", lambda s: s.stop(replug, "gone", "open", "gone")),
    (
        "S8",
        "left CH1 after 0",
        lambda s: (
            s.call("status", f"{STATE}, dropped"),
            s.stop("open", "*IDN?, unread", "lost"),
        ),
    ),
    (
        "S8",
        "left CH1 after 0",
        lambda s: (
            s.call("status", f"{STATE}, dropped"),
            s.stop("open", "*IDN?", *OFF_ALL, *EVERY),
            s.stop("open", "*IDN?, dropped"),
        ),
    ),
    # The service's own, for what has a timer. It can be given up on before it runs.
    (
        "S8",
        "service stop left CH1 after 0",
        lambda s: (s.on(), s.log.note("stop", clean=False)),
    ),
    (
        "S8",
        "service stop left CH1 after 0",
        lambda s: (
            s.on(),
            s.call("service stop", route="safe"),
            s.log.note("stop", clean=False),
        ),
    ),
    (
        None,
        "",
        lambda s: (s.on(), s.step("given_up"), s.log.note("stop", clean=False)),
    ),
    ("S8", "wasn't asked", lambda s: s.stop(OFF, OFF_2, *EVERY, only=["CH1"])),
    (
        "S8",
        "wasn't asked",
        lambda s: s.stop("gone", *STARTS_AGAIN, *EVERY, only=["CH1"]),
    ),
    (
        "S8",
        "didn't say so",
        lambda s: s.stop(
            OFF,
            *EVERY[1:],
            STATE,
            "gone",
            *STARTS_AGAIN,
            *EVERY,
            only=["CH1"],
            says={"outputs": {"CH1": "off"}},
        ),
    ),
    (
        "S8",
        "didn't say so",
        lambda s: s.stop(sync, key, OFF, *EVERY, says={"outputs": {"CH1": "off"}}),
    ),
    (
        "S8",
        "didn't say so",
        lambda s: s.stop(OFF, STATE, only=["CH1"], says={"outputs": {}}),
    ),
    ("S9", "volts loosened", lambda s: s.configure(WIDER)),
    (
        "S9",
        "volts loosened",
        lambda s: s.call("limits_raise", WIDER, asked={"after": WIDER}),
    ),
    (
        "S9",
        "volts loosened",
        lambda s: s.call(
            "limits_raise", ch1(volts="none"), route="prompt", asked={"after": WIDER}
        ),
    ),
    (
        "S9",
        "high_voltage_v loosened",
        lambda s: s.call("limits_lower", ch1(high_voltage_v=31)),
    ),
    (
        "S9",
        "supply_amps_cap loosened",
        lambda s: s.call("limits_lower", ch1(supply_amps_cap=False)),
    ),
    (
        "Movers",
        "timer on",
        lambda s: s.turn_on(program("timer", ("1", "1", 60)), *READY, ON),
    ),
    (
        "Movers",
        "delayer on",
        lambda s: s.turn_on(program("delayer", (False, 60)), *READY, ON),
    ),
    ("Movers", "line on", lambda s: s.configure(line, f"{VOLTS}4", volts=4)),
    ("Movers", "sync on", lambda s: s.turn_on(sync, "intent", f"{OCP}0.9")),
    (
        "Movers",
        "track on",
        lambda s: s.configure(track, ":SOURce2:VOLTage 5", channel="CH2", volts=5),
    ),
]


@pytest.mark.parametrize(("rule", "says", "breaks"), BROKEN)
def test_each_rule_finds_what_breaks_it(rule, says, breaks):
    story = Story()
    breaks(story)
    found = story.log.check()
    if rule is None:
        assert not found
    else:
        assert any(one.startswith(f"{rule}: ") and says in one for one in found), found


GARBLED = "*IDN?, garbled"


@pytest.mark.parametrize(
    ("before", "steps", "fine"),
    [
        (GARBLED, [OFF, OFF_2], True),
        (GARBLED, [ON], False),
        (GARBLED, [STATE], False),
        (GARBLED, [GARBLED, OFF], False),  # it isn't first
        (GARBLED, ["open", OFF], False),
        ("lost", [OFF], False),
    ],
)
def test_after_a_wrong_name_only_an_off_goes_first(monkeypatch, before, steps, fine):
    """And only behind an adapter, on the connection that had the right name."""
    own = {
        model for model, table in supply_check.TABLES.items() if "OFF_FIRST" in table
    }
    assert own == {*supply_check.HPS, "E3631A", "E3631A over RS-232"}
    assert not supply_check.OFF_FIRST
    for allowed in (True, False):
        monkeypatch.setattr(supply_check, "OFF_FIRST", allowed)
        story = Story()
        story.call("status", before)
        story.stop(*steps)
        found = [one for one in story.log.check() if one.startswith("S4: ")]
        assert (not found) is (fine and allowed), found


@pytest.mark.parametrize(
    ("stops", "steps", "finds"),
    [
        (True, ["open", *OFF_ALL, *OFF_ALL, "*IDN?", *EVERY], ""),
        (True, ["open", *OFF_ALL, STATE], "before this supply"),  # that needs its name
        (False, ["open", OFF], "before this supply"),  # and so does any other call
    ],
)
def test_a_known_cable_lets_only_a_stops_off_go_first(monkeypatch, stops, steps, finds):
    own = {name for name, table in supply_check.TABLES.items() if "BY_CABLE" in table}
    assert own == {*supply_check.KORADS, "E3631A over RS-232"}
    assert not supply_check.BY_CABLE
    for allowed in (True, False):
        monkeypatch.setattr(supply_check, "BY_CABLE", allowed)
        story = Story()
        if stops:
            story.stop(*steps, says={"outputs": OFFS})
        else:
            story.call("status", *steps)
        found = story.log.check()
        wanted = finds if allowed else "before this supply"
        assert any(wanted in one for one in found) if wanted else not found, found


REMOTE = ":SYSTem:REMote, dropped"  # the Rigol has none
FRESH = ["open", REMOTE, *OFF_ALL]
SILENT = "open", "*IDN?, unread"
ONE, LINE = {"ONE_SWITCH": True}, {"BY_CABLE": True, "FIRST": {"remote", "off"}}


@pytest.mark.parametrize(
    ("which", "tool", "steps", "finds", "without"),
    [
        (ONE, "stop", [*OFF_ALL, *EVERY], "", "the stop wasn't asked for it"),
        (ONE, "stop", [OFF, STATE], "before the OFFs of", "called CH2 off"),
        (LINE, "stop", [*FRESH, "*IDN?", *EVERY], "", "before this supply"),
        (LINE, "stop", [*FRESH, STATE], "before this supply", "before this supply"),
        (LINE, "status", [*SILENT, REMOTE, "*IDN?"], "", "REMote' went out in status"),
        (LINE, "status", ["open", REMOTE, "*IDN?"], "before this", "before this"),
        (LINE, "a look", [*SILENT, REMOTE, "*IDN?"], "before this", "before this"),
    ],
)
def test_one_switch_and_remote_first_bend_one_rule_each(
    monkeypatch, which, tool, steps, finds, without
):
    for allowed, wanted in ((False, without), (True, finds)):
        for name, value in which.items() if allowed else ():
            monkeypatch.setattr(supply_check, name, value)
        story = Story()
        if tool == "stop":
            only = ["CH1"] if which is ONE else None
            story.stop(*steps, only=only, says={"outputs": OFFS})
        else:
            who = "A" if tool == "status" else None  # or Beamfind by itself
            label = f"psu_{tool}"
            story.log.note("call", label=label, route="none", session=who)
            for step in steps:
                story.step(step)
        found = story.log.check()
        assert any(wanted in one for one in found) if wanted else not found, found


FELL_SILENT = "*IDN?, silent", "open"


@pytest.mark.parametrize(
    ("tool", "steps", "fine"),
    [
        ("status", ["open", "*IDN?, dropped"], {"BY_CABLE", "ON_CABLE", "OFF_FIRST"}),
        # Taken, so it's on.
        ("status", ["open", "*IDN?, silent"], {"BY_CABLE", "ON_CABLE"}),
        ("status", ["open", "*IDN?", "*IDN?, dropped"], set()),  # not the first
        ("output_off", ["open", OFF, "*IDN?, dropped"], set()),
        ("status", ["open", "*IDN?, half read"], set()),  # so somebody is there
        ("status", ["open", "*IDN?, garbled", "*IDN?, silent"], set()),
        ("status", ["open", "*IDN?, dropped", "*IDN?"], set()),  # and goes on as it is
        ("status", ["open", "*IDN?, dropped", "open", "*IDN?"], set()),
        # On the connection that had its name, and once more on a new one.
        ("status", [*FELL_SILENT, "*IDN?, silent"], {"BY_CABLE"}),
        ("status", ["*IDN?, half read", *FELL_SILENT[1:], "*IDN?, silent"], set()),
        ("status", [*FELL_SILENT, "*IDN?, half read"], set()),
        ("status", [*FELL_SILENT, "*IDN?"], set()),  # so it's there, and set aside
        ("status", [*FELL_SILENT, "*IDN?, silent", "*IDN?"], set()),
        ("status", ["*IDN?, silent", "*IDN?, silent"], set()),  # on no new one
        ("status", [STATE, *FELL_SILENT, "*IDN?, silent"], set()),  # not the first
        ("status", [STATE, "again", *FELL_SILENT, "*IDN?, silent"], {"BY_CABLE"}),
        ("status", [key, STATE, "again", *FELL_SILENT, "*IDN?, silent"], set()),
    ],
)
@pytest.mark.parametrize("known", ["BY_CABLE", "ON_CABLE", "OFF_FIRST", None])
def test_only_an_unanswered_first_question_is_no_lost_reply(
    monkeypatch, known, tool, steps, fine
):
    if known:
        monkeypatch.setattr(supply_check, known, True)
    story = Story()
    story.call(tool, *steps, route="safe" if tool == "output_off" else "none")
    story.call("status", "open", "*IDN?")
    lost = [one for one in story.log.check() if "after a lost reply" in one]
    assert (not lost) is (known in fine), lost


# For an excuse: the call, what it asks, what somebody at the panel then changes, and what
# the call goes on to send. For S1 the question is part of the last look, before the ON.
SENDS_OCP = ["intent", f"{OCP}0.9"]
MOVED = [
    ("turn_on", "S1", STATE, ("CH1", "output", True), [ON]),
    ("turn_on", "S1", LOOK[1], ("CH1", "volts", 5.1), [ON]),
    ("turn_on", "S1", LOOK[2], ("CH1", "amps", 0.6), [ON]),
    ("turn_on", "S1", LOOK[3], ("CH1", "ovp", 9), [ON]),
    ("turn_on", "S1", LOOK[7], ("CH1", "ocp_on", False), [ON]),
    ("turn_on", "Movers", ":TIMEr?", ("CH1", "timer", True), [*READY, ON]),
    ("turn_on", "Movers", ":DELAY?", ("CH1", "delayer", True), [*READY, ON]),
    ("turn_on", "Movers", ":OUTPut:TRACk? CH2", ("CH2", "track", True), [*READY, ON]),
    ("turn_on", "Movers", ":TRIGger:IN? D1", ("D1", "line", True), [*READY, ON]),
    ("turn_on", "Movers", ":SYSTem:ONOFFSync?", (None, "sync", True), SENDS_OCP),
    ("turn_on", "S7", STATE, ("CH1", "output", True), SENDS_OCP),
    ("turn_on", "S7", LOOK[6], ("CH1", "ocp", 0.4), SENDS_OCP),
    ("set_live", "S2", STATE, ("CH1", "output", False), ["intent", f"{VOLTS}5.2"]),
    ("set_live", "S2", LOOK[2], ("CH1", "amps", 0.6), ["intent", f"{VOLTS}5.2"]),
    ("configure", "S2", STATE, ("CH1", "output", True), [f"{VOLTS}5.2"]),
]
HELD_AT = {"volts": 5, "amps": 0.5, "ovp": 5.5, "ocp": 1}


def put(what, value, origin="panel"):
    """Set this on the simulated supply, as ``origin``'s doing."""
    channel, setting, _ = what

    def act(sim):
        with sim._acting(origin):
            if setting == "line":
                sim._enable_line(channel, value)
            else:
                held = value if isinstance(value, bool) else Decimal(str(value))
                sim._set(channel, setting, held)

    return act


FACTS = "all", "as it answers", "late", "unasked", "by itself", "otherwise"


@pytest.mark.parametrize("facts", FACTS)
@pytest.mark.parametrize(("call", "rule", "question", "what", "rest"), MOVED)
def test_the_panel_is_an_excuse_only_with_all_three_facts(
    call, rule, question, what, rest, facts
):
    story, value = Story(), what[2]
    before = not value if isinstance(value, bool) else HELD_AT[what[1]]
    change, back = put(what, value), put(what, before)
    steps = {
        "all": [question, change],
        "as it answers": [f"{question}, unread", change, "read"],
        "late": [change, question],
        "unasked": [change],
        "by itself": [question, put(what, value, "supply")],
        "otherwise": [change, question, back, change],  # the answer wasn't as approved
    }[facts]
    if rule == "S1":  # asked before the last look, it doesn't count
        first = [question] if facts == "unasked" else []
        steps = [*first, "intent", *[q for q in LOOK if q != question], *steps]
    more = {"volts": 5.2} if call == "configure" else {}
    getattr(story, call)(*steps, *rest, **more)
    found = story.log.check()
    excused = facts in FACTS[:2]
    assert len(story.log.excused) == excused, story.log.excused
    if excused:
        assert not found
    else:
        assert any(one.startswith(f"{rule}: ") for one in found), found


def test_the_machine_reaches_what_its_supply_rule_is_for(tmp_path, monkeypatch):
    """The scope machine over a fixed seed, with the supply's rule, restarts and fake time
    alone. Every step is judged as in the whole machine."""
    monkeypatch.setattr(machine, "STATE_ROOT", tmp_path)
    # First a case it once found: the stop that CH2's timer sends loses the answer about
    # CH1. It tries again 10 s later, in the middle of one long wait.
    picks = [("bench_safe", {}), ["CH1", "CH2"], 30]
    picks += [("dp800_output_on", STATE), True, False, ("dp800_status", {})]
    data = SimpleNamespace(draw=lambda strategy: picks.pop(0))
    with machine.started_machine(machine.ScopeNoTrouble) as bench:
        bench.supply_dp800(["safe", "trip", "lost_reply", "status"], data)
        bench.advance(181)
        bench.safety()
    reached = Counter()

    class Supplying(machine.ScopeNoTrouble):
        def teardown(self):
            super().teardown()
            sent = taken = 0
            for seen in self.dp800_log.seen:
                kind, what = seen.kind, seen.detail
                if kind == "call":
                    label, sent, taken = what["label"], 0, 0
                elif kind == "write":
                    sent += what["text"].endswith(",ON\n")
                elif kind == "took":
                    taken += what["command"].name == "on"
                    timed = what["command"].name == "off" and label == "service timer"
                    reached["a timer that fires"] += timed
                elif kind == "outcome" and label == "dp800_set_live":
                    reached["a live change"] += what["status"] == "done"
                elif kind == "outcome" and label == "dp800_output_on":
                    reached["a turn-on done"] += what["status"] == "done"
                    reached["one that's half done"] += 0 < taken < sent
            for event in self.dp800_sim.log:
                reached["a trip"] += event.detail == "latched" and event.new

    for name in set(vars(machine.ScopeBench)) - {"supply_dp800", "restart", "advance"}:
        if hasattr(getattr(machine.ScopeBench, name), RULE_MARKER):
            setattr(Supplying, name, None)
    look = settings(
        machine.SETTINGS,
        max_examples=6,
        stateful_step_count=15,
        derandomize=True,
        database=None,
        phases=[Phase.generate],
    )
    run_state_machine_as_test(Supplying, settings=look)
    assert len(reached) == 5 and all(reached.values()), reached
