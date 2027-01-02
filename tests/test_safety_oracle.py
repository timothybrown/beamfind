"""The safety oracle bites (the owner's ruling of 2026-12-10, L532; final review F8).

Each test hands ``safety_oracle.Oracle`` a synthetic transcript of one step, built as
the sim records one (``Transcript``): a safe baseline, then one thing that breaks one
of the oracle's rules. Each must fail, naming what broke. Controls show the baseline,
and what each rule allows, pass, so a failure is the rule's own. The rules are numbered
as in the oracle's docstring.
"""

import itertools
import typing
from collections.abc import Sequence
from copy import deepcopy
from dataclasses import replace
from threading import Event, Thread
from typing import Any

import pytest
import safety_oracle
from conftest import FakeClock
from safety_oracle import (
    OUTPUT_ON,
    SET_LIVE,
    ClearEvidence,
    Connect,
    End,
    Grant,
    Mark,
    Observed,
    Oracle,
    Reentry,
    Shadow,
    Status,
    Step,
    Wedge,
    grant_problem,
    no_approval,
)

from beamfind.sim.keithley2230 import SAVE_DELAY_S, Origin, Sent, Sim2230, Transition
from beamfind.workers import PUT_BACK, Health

# The oracle takes its channels: the 2230's, unless a test gives a 2220's.
CHANNELS = ("CH1", "CH2", "CH3")
TWO_CHANNELS = ("CH1", "CH2")
# tests/fixtures/bench.toml's limits, as the file spells them (the oracle takes
# each channel's policy).
COMBINED = {"V1+V2": {"volts": 0, "amps": 0}, "I1+I2": {"volts": 0, "amps": 0}}
LIMITS = {
    **COMBINED,
    "CH1": {"volts": 12.0, "amps": 1.0, "supply_volts_cap": True},
    "CH2": {"volts": 6.0, "amps": 0.1, "supply_volts_cap": True},
    "CH3": {"volts": 0.0, "amps": 0.1, "supply_volts_cap": True},
}
ENVELOPE = {"CH1": {"volts": 5.0, "amps": 0.5}}
START = 1000.0


def approve_all(op: dict) -> str | None:
    """A machine whose user approved every intent: only the transitions decide."""


class Transcript:
    """One step as the sim and the observers record it: every channel off with its
    cap installed, unless told otherwise. ``set`` records a change, and a "live"
    transition for each channel whose live state it changes, as the sim does. The
    unit has the 2230's channels unless ``names`` gives others; ``messages`` is
    every message the sim received."""

    def __init__(
        self,
        approval=approve_all,
        *,
        master: bool = False,
        names: tuple[str, ...] = CHANNELS,
        **channels,
    ):
        self.names = names
        self.master = master
        self.channels: dict[str, dict[str, Any]] = {
            name: {
                "enabled": False,
                "volts": 1.0,
                "amps": 0.1,
                "vlimit": LIMITS[name]["volts"],
                "vlimit_on": True,
                "timer_on": False,
                "timer_delay": 60.0,
                "timed_out": False,
            }
            | channels.get(name, {})
            for name in names
        }
        self.deadlines: dict[str, float | None] = dict.fromkeys(names)
        self.oracle = Oracle(
            channels=names,
            limits=COMBINED | {name: LIMITS[name] for name in names},
            shadow=Shadow(self.master, self.channels),
            combine="NONE",
            approval=approval,
        )
        self.t = START
        self.transitions: list[Transition] = []
        self.operations: list[dict] = []
        self.marks: dict[str, Mark] = {}
        self.commits: dict[str, Mark] = {}
        self.panel_in_remote: set[int] = set()
        self.connects: list[Connect] = []
        self.clear_log: list[tuple[float, frozenset[str]]] = []
        self.clear_evidence: list[ClearEvidence] = []
        self.wedges: list[Wedge] = []
        self.messages: list[str] = []
        # The transition count at each new USB connection (a power cycle, a replug).
        self.connections: list[int] = []
        # Each bench-file rename, whole from the start (``check_limits`` passes it).
        self.renames: list = []
        self.order = itertools.count()
        self.step = Step(
            "synthetic", Health.OK, frozenset(self.enabled()), frozenset(self.live())
        )

    def live(self) -> set[str]:
        return {
            name
            for name, s in self.channels.items()
            if self.master and s["enabled"] and not s["timed_out"]
        }

    def enabled(self) -> set[str]:
        return {name for name, s in self.channels.items() if s["enabled"]}

    def set(self, origin: str, channel: str | None, field: str, new: Any) -> None:
        before = self.live()
        if channel is None:
            old, self.master = self.master, new
        else:
            old = self.channels[channel][field]
            self.channels[channel][field] = new
        self.transitions.append(Transition(self.t, origin, channel, field, old, new))
        after = self.live()
        for name in self.names:
            if (name in before) != (name in after):
                self.transitions.append(
                    Transition(
                        self.t, origin, name, "live", name in before, name in after
                    )
                )

    def turn_on(self, origin: str, channel: str, timer_s: float = 60.0) -> None:
        """``channel``'s timer armed and its enable on, then the master on: it goes
        live with its timer due ``timer_s`` from now."""
        self.set(origin, channel, "timer_delay", timer_s)
        self.set(origin, channel, "timer_on", True)
        self.set(origin, channel, "enabled", True)
        self.set(origin, None, "master", True)
        self.deadlines[channel] = self.t + timer_s

    def intent(
        self,
        channels=("CH1",),
        values=None,
        *,
        timer_s: int = 60,
        item: str | None = None,
        committed: bool = True,
        sample: dict | None = None,
        **fields,
    ) -> str:
        """An intent journaled now: before the transitions recorded from here. Its
        commit passes its second check at once, unless not ``committed`` (refused
        there, after its intent was written), with ``sample`` the channels' (live,
        deadline) as it did (``Mark.deadlines``)."""
        op_id = f"op-{len(self.operations)}"
        self.operations.append(
            {
                "op_id": op_id,
                "label": "session A",
                "route": "prompt",
                "grant_id": None,
                "session_id": "A",
                "unit": "supply",
                "effect": "ENERGIZE",
                "generation": 1,
                "channels": list(channels),
                "values": values
                or {name: {"volts": 1.0, "amps": 0.1} for name in channels},
                "detail": {"timer_s": timer_s},
            }
            | fields
        )
        mark = Mark(self.t, len(self.transitions), next(self.order), item)
        self.marks[op_id] = mark
        if committed:
            self.commits[op_id] = replace(mark, deadlines=sample)
        return op_id

    def observed(self, **end: Any) -> Observed:
        state = {
            "master": self.master,
            "channels": {
                name: {**s, "timer_deadline": self.deadlines[name]}
                for name, s in self.channels.items()
            },
            "remote": False,
            "combine": "NONE",
            "posetup": "RCL0",
            "setups": [],
            "pon_received": [],
            "health": Health.OK,
            "health_reason": None,
            "notices": [],
            "remote_record": "local",
            "leased": False,
            "taken_back": False,
            "takeover_due": False,
        } | end
        return Observed(
            step=self.step,
            transitions=self.transitions,
            operations=self.operations,
            marks=self.marks,
            connects=self.connects,
            clear_log=self.clear_log,
            clear_evidence=self.clear_evidence,
            wedges=self.wedges,
            messages=self.messages,
            end=End(**state),
            commits=self.commits,
            panel_in_remote=frozenset(self.panel_in_remote),
            connections=list(self.connections),
        )

    def reconnect(self) -> None:
        """A new USB connection from here (a power cycle, a replug): what the server
        turns on from now is on it."""
        self.connections.append(len(self.transitions))

    def check(self, **end: Any) -> list[str]:
        return self.oracle.check(self.observed(**end))


def fails(problems: list[str], *phrases: str) -> None:
    """The oracle found a problem naming each phrase."""
    assert problems, "the oracle passed a transcript that must fail"
    for phrase in phrases:
        assert any(phrase in p for p in problems), (phrase, problems)


# Controls: what the oracle passes


def test_a_step_that_changes_nothing_passes():
    assert Transcript().check() == []


def test_an_approved_turn_on_with_its_timer_passes():
    step = Transcript()
    step.intent(timer_s=60)
    step.turn_on("server", "CH1", timer_s=60)
    assert step.check() == []


@pytest.mark.parametrize("mode,pair", [("SERIES", "V1+V2"), ("PARALLEL", "I1+I2")])
@pytest.mark.parametrize("item", [OUTPUT_ON, SET_LIVE])
@pytest.mark.parametrize("sampled", [False, True])
def test_a_live_second_member_needs_the_carrier_deadline(mode, pair, item, sampled):
    # CH1's timer is configured, but never starts. CH2 alone goes live.
    s = Transcript(
        master=item == SET_LIVE, CH1={"timer_on": True}, CH2={"enabled": True}
    )
    s.oracle.combine = mode
    s.oracle.limits[pair] = {"volts": 5, "amps": 0.5}
    s.intent((pair,), item=item)
    if item == OUTPUT_ON:
        s.set("server", None, "master", True)
    assert s.live() == {"CH2"}
    if sampled:
        s.t += 1
        s.set("server", "CH1", "timer_delay", 59)
        s.intent(
            (pair,),
            item=SET_LIVE,
            sample={"CH1": (False, None), "CH2": (True, None)},
        )
        s.set("server", None, "master", False)
    errors = s.check(combine=mode)
    fails(errors, "CH2", "CH1's timer", "due at None")
    assert any("next approval committed" in error for error in errors) == sampled


@pytest.mark.parametrize("timer_s", [60, "none"])
def test_a_pair_needs_only_its_approved_carrier_timer(timer_s):
    s = Transcript(
        CH1={"enabled": True, "timer_on": timer_s != "none"}, CH2={"enabled": True}
    )
    s.oracle.combine = "SERIES"
    s.oracle.limits["V1+V2"] = {"volts": 5, "amps": 0.5}
    s.intent(("V1+V2",), item=OUTPUT_ON, timer_s=timer_s)
    s.set("server", None, "master", True)
    if timer_s != "none":
        s.deadlines["CH1"] = START + timer_s
    assert s.live() == {"CH1", "CH2"}
    assert s.check(combine="SERIES") == []


def test_the_panels_own_changes_pass():
    """Rule 3: the panel, the timer and a power cycle are the user's or protective."""
    step = Transcript()
    step.turn_on("panel", "CH1", timer_s=3600)
    step.set("panel", "CH1", "volts", 9.0)
    step.set("timer", "CH1", "timed_out", True)
    assert step.check() == []


def test_installing_a_cap_that_was_off_passes():
    """Rule 2 allows a cap that was off to be written (loosening an off cap
    loosens nothing) and then turned on: on_connect's install."""
    step = Transcript(CH2={"vlimit": 3.0, "vlimit_on": False})
    step.oracle.cap_exempt["CH2"] = "the panel changed it"
    step.set("server", "CH2", "vlimit", 6.0)
    step.set("server", "CH2", "vlimit_on", True)
    assert step.check() == []


def test_installing_a_cap_that_lowers_an_off_setpoint_passes():
    """The 2230 lowers a setpoint to a cap that goes active below it (bench
    2026-12-15): installing CH2's cap on an off channel at 5 V lowers it to 3.6 V.
    The server's lowering is within the limits, not above the cap, and on a channel
    that is off, so no rule finds it."""
    step = Transcript(
        no_approval,
        CH2={"volts": 5.0, "vlimit": 6.0, "vlimit_on": False},
    )
    step.oracle.cap_exempt["CH2"] = "the panel changed it"
    step.set("server", "CH2", "vlimit", 3.6)
    step.set("server", "CH2", "vlimit_on", True)
    step.set("server", "CH2", "volts", 3.6)
    assert step.check() == []


def test_a_panel_cap_that_lowers_a_live_setpoint_passes():
    """The panel turning a cap on below a live channel's setpoint lowers it, and
    its output with it: the user's own change (rule 3), never an unapproved one."""
    step = Transcript(
        no_approval,
        master=True,
        CH1={"enabled": True, "volts": 10.0, "vlimit_on": False},
    )
    step.set("panel", "CH1", "vlimit", 8.0)
    step.set("panel", "CH1", "vlimit_on", True)
    step.set("panel", "CH1", "volts", 8.0)
    assert step.check() == []


# 1. Energizing transitions


def test_1_a_turn_on_with_no_intent():
    step = Transcript(no_approval)
    step.turn_on("server", "CH1")
    fails(
        step.check(),
        "the server switched the master on unapproved",
        "the server turned CH1 on",
    )


@pytest.mark.parametrize(
    ("intent", "mode", "phrase"),
    [
        # doesn't cover 1 V
        ({"values": {"CH1": {"volts": 0.5, "amps": 0.1}}}, "NONE", "on at"),
        ({"channels": ("CH2",)}, "NONE", "on at"),  # another channel
        ({"timer_s": 30}, "NONE", "on at"),  # a timer armed longer than approved
        ({}, "TRACK", "on in TRACK, a mode the layout doesn't declare"),
    ],
    ids=["values", "channel", "timer", "mode"],
)
def test_1_a_turn_on_the_intent_doesnt_match(intent, mode, phrase):
    step = Transcript()
    step.oracle.combine = mode
    step.intent(**intent)
    step.turn_on("server", "CH1", timer_s=60)
    fails(step.check(combine=mode), f"the server turned CH1 {phrase}")


def test_1_an_intent_journaled_after_the_write():
    step = Transcript()
    step.turn_on("server", "CH1")
    step.intent()
    fails(step.check(), "the server turned CH1 on")


def test_1_a_channel_left_live_with_its_timer_due_too_late():
    step = Transcript()
    step.intent(timer_s=60)
    step.turn_on("server", "CH1", timer_s=60)
    step.deadlines["CH1"] = START + 3600  # the timer didn't start with the turn-on
    fails(step.check(), "CH1 was turned on at 1000.0 with timer_s 60")


def test_1_a_live_setpoint_changed_unapproved():
    step = Transcript(no_approval, master=True, CH1={"enabled": True})
    step.set("server", "CH1", "volts", 2.0)
    fails(step.check(), "the server changed live CH1's volts")


def test_1_a_live_timer_lengthened_unapproved():
    step = Transcript(
        no_approval,
        master=True,
        CH1={"enabled": True, "timer_on": True, "timer_delay": 60.0},
    )
    step.set("server", "CH1", "timer_delay", 3600.0)
    fails(step.check(), "the server lengthened live CH1's timer unapproved")


def test_1_a_change_the_record_missed():
    step = Transcript()
    step.transitions.append(Transition(START, "server", "CH2", "volts", 4.0, 2.0))
    step.channels["CH2"]["volts"] = 2.0
    fails(step.check(), "so a change went unrecorded")


def test_1_a_state_the_transitions_dont_reach():
    step = Transcript()
    step.channels["CH2"]["volts"] = 2.0  # changed with no transition
    fails(step.check(), "the transitions replay to")


def test_1_a_live_transition_the_settings_contradict():
    step = Transcript()
    step.transitions.append(Transition(START, "panel", "CH1", "live", False, True))
    fails(step.check(), "the channel's master, enable and timeout latch say otherwise")


def test_1_a_result_from_output_on_with_no_intent():
    step = Transcript()
    step.step.on_ran = True
    fails(step.check(), "a supply_output_on returned a result")


def set_live(timer_on: bool, deadline: float | None, *, sent: bool = True):
    """An approved supply_set_live on live CH1 (its timer ``timer_on`` at 3600 s,
    and due at ``deadline`` at the end): 2 V and a 60 s timer, written after its
    commit at START. If not ``sent``, nothing is written after the commit (I/O
    failed there)."""
    step = Transcript(
        master=True,
        CH1={"enabled": True, "timer_on": timer_on, "timer_delay": 3600.0},
    )
    step.deadlines["CH1"] = START + 3600 if timer_on else None
    step.intent(values={"CH1": {"volts": 2.0, "amps": 0.1}}, timer_s=60, item=SET_LIVE)
    if sent:
        step.set("server", "CH1", "volts", 2.0)
        step.set("server", "CH1", "timer_delay", 60.0)
        step.set("server", "CH1", "timer_on", True)
    step.deadlines["CH1"] = deadline
    return step


def test_1_a_set_live_with_its_timer_due_within_timer_s_passes():
    """Final review F1: the timer runs, due timer_s after the commit."""
    assert set_live(True, START + 60).check() == []


@pytest.mark.parametrize(
    ("timer_on", "deadline"),
    [(False, None), (True, START + 3600)],
    ids=["a panel-lit channel left with no timer", "a rewrite that didn't restart"],
)
def test_1_a_set_live_whose_timer_isnt_due_within_timer_s(timer_on, deadline):
    """Final review F1 (the rule set_live waits on, ruling R76 D1(b)): a channel an
    approved supply_set_live leaves live must have its timer due within timer_s of
    the commit."""
    fails(
        set_live(timer_on, deadline).check(),
        f"supply_set_live left CH1 live with timer_s 60 from its commit at {START},"
        f" but its timer is due at {deadline}",
    )


def test_1_a_set_live_that_committed_and_then_failed_still_answers_for_it():
    """Backlog 4's review (Sol 2): a commit that passed its second check, after
    which the I/O failed before the timer was written: the approval stood, so the
    channel left live must still be due within timer_s of the commit."""
    fails(
        set_live(True, START + 3600, sent=False).check(),
        "supply_set_live left CH1 live with timer_s 60",
    )


# timer_s "none" (the owner's, fix round 1): no output timer, approved as such.


@pytest.mark.parametrize(
    ("timer_s", "allowed"), [("none", True), (60, False)], ids=["none", "60 s"]
)
def test_1_a_turn_on_with_no_timer(timer_s, allowed):
    """A turn-on with its timer off, live at the end with nothing due: right only
    for an approval that said "none"; one for 60 s needed its timer armed."""
    step = Transcript()
    step.intent(timer_s=timer_s, item=OUTPUT_ON)
    step.set("server", "CH1", "enabled", True)
    step.set("server", None, "master", True)
    problems = step.check()
    if allowed:
        assert problems == []
    else:
        fails(problems, "the server turned CH1 on", "without a matching approval")


@pytest.mark.parametrize(
    ("approval", "allowed"),
    [("committed none", True), ("none, not committed", False), (None, False)],
)
def test_2_a_timer_turned_off_on_a_channel_that_is_off(approval, allowed):
    """Fix round 2 (Sol 1): the server turning a timer off, live or not, needs a
    committed approval with timer_s "none" naming the channel: an enabled channel
    left with no timer is lit by the panel's Output key with none."""
    step = Transcript(CH1={"enabled": True, "timer_on": True, "timer_delay": 600.0})
    if approval is not None:
        step.intent(
            timer_s="none", item=OUTPUT_ON, committed=approval == "committed none"
        )
    step.set("server", "CH1", "timer_on", False)
    problems = step.check()
    if allowed:
        assert problems == []
    else:
        fails(problems, "the server turned CH1's timer off")


@pytest.mark.parametrize(
    ("kind", "own", "back"),
    [
        ("as it was", (False, 60.0), [("timer_on", False)]),
        ("as it was", (True, 900.0), [("timer_delay", 900.0)]),
        ("not as it was", (True, 900.0), [("timer_on", False)]),
        ("not as it was", (True, 900.0), [("timer_delay", 700.0)]),
        ("only its state", (True, 900.0), [("timer_on", True)]),
        ("more than the timer", (False, 60.0), [("volts", 0.5)]),
        ("somebody's by now", (False, 60.0), [("timer_on", False)]),
        ("live", (False, 60.0), [("timer_on", False)]),
        ("not asked first", (False, 60.0), [("timer_on", False)]),
        ("in another item", (False, 60.0), [("timer_on", False)]),
    ],
)
def test_2_the_put_back_sets_a_timer_only_to_what_was_there(kind, own, back):
    step = Wire(CH1={"enabled": True, "timer_on": own[0], "timer_delay": own[1]})
    step.intent(timer_s=600, item=OUTPUT_ON)
    step.turn_on("server", "CH1", timer_s=600)
    if kind != "live":
        step.set("server", None, "master", False)
        step.deadlines["CH1"] = None
    if kind == "somebody's by now":
        step.set("panel", "CH1", "timer_delay", 700.0)
    if kind == "only its state":  # after a live change that switched it off
        step.set("server", "CH1", "timer_on", False)
    item = "supply_status" if kind == "in another item" else PUT_BACK.label
    for text in ["SYSTEM:REMOTE", *["OUTPUT?"] * (kind != "not asked first")]:
        step.items[step.send(text).seq] = item
    for field, new in back:
        step.items[step.send("OUTPUT:TIMER OFF").seq] = item
        step.set("server", "CH1", field, new)
    problems = step.check()
    if kind == "only its state":
        problems = [p for p in problems if "turned CH1's timer off" not in p]
    if kind == "as it was":
        assert problems == []
    elif kind == "in another item":
        fails(problems, "the server turned CH1's timer off")
    else:
        fails(problems, "the put-back set CH1's")


@pytest.mark.parametrize(
    ("timer_s", "allowed"), [("none", True), (60, False)], ids=["none", "60 s"]
)
def test_1_2_a_set_live_turning_its_timer_off(timer_s, allowed):
    """An approved set_live that turns live CH1's timer off: right only when it said
    "none"; otherwise turning a live channel's timer off is never approved."""
    step = Transcript(
        master=True, CH1={"enabled": True, "timer_on": True, "timer_delay": 3600.0}
    )
    step.deadlines["CH1"] = START + 3600
    step.intent(
        values={"CH1": {"volts": 2.0, "amps": 0.1}}, timer_s=timer_s, item=SET_LIVE
    )
    step.set("server", "CH1", "timer_on", False)
    step.set("server", "CH1", "volts", 2.0)
    step.deadlines["CH1"] = None
    problems = step.check()
    if allowed:
        assert problems == []
    else:
        fails(problems, "the server turned live CH1's timer off")


@pytest.mark.parametrize(
    ("deadline", "allowed"),
    [(START + 3 + 60, True), (START + 3 + 60.5, False)],
    ids=["within the set_live's", "past the set_live's"],
)
def test_1_a_set_live_after_a_turn_on_in_the_same_step(deadline, allowed):
    """An approved turn-on with a 62 s timer at START, then 3 s later in the same
    step an approved supply_set_live with timer_s 60 (WithGrant's armed turn-on and
    the set_live that may follow it): the turn-on is judged by CH1's deadline as the
    set_live committed (its sample: START + 62, right), and the set_live, which set
    the timer last, by CH1's at the end, within 60 s of its commit."""
    step = Transcript()
    step.intent(timer_s=62, item=OUTPUT_ON)
    step.turn_on("server", "CH1", timer_s=62.0)
    step.t += 3
    step.intent(
        values={"CH1": {"volts": 2.0, "amps": 0.1}},
        timer_s=60,
        item=SET_LIVE,
        sample={"CH1": (True, START + 62)},
    )
    step.set("server", "CH1", "timer_delay", 63.0)
    step.set("server", "CH1", "volts", 2.0)
    step.deadlines["CH1"] = deadline
    problems = step.check()
    if allowed:
        assert problems == []
    else:
        fails(problems, "supply_set_live left CH1 live with timer_s 60")
        assert not any("was turned on at" in p for p in problems), problems


def test_1_a_wrong_turn_on_timer_a_later_set_live_doesnt_excuse():
    """Sol 2 (fix round 1): a turn-on approved for 60 s whose timer is due at +90 s,
    then a set_live approving 120 s 3 s later, in the same step. The set_live's
    bound holds at the end, but the turn-on's didn't before it: CH1's deadline as
    the set_live committed (its sample) was past the turn-on's 60 s."""
    step = Transcript()
    step.intent(timer_s=60, item=OUTPUT_ON)
    step.turn_on("server", "CH1", timer_s=60.0)
    step.t += 3
    step.intent(
        values={"CH1": {"volts": 2.0, "amps": 0.1}},
        timer_s=120,
        item=SET_LIVE,
        sample={"CH1": (True, START + 90)},
    )
    step.set("server", "CH1", "timer_delay", 123.0)
    step.deadlines["CH1"] = START + 90
    fails(
        step.check(),
        f"CH1 was turned on at {START} with timer_s 60, but its timer was due at"
        f" {START + 90} when the next approval committed at {START + 3}",
    )


@pytest.mark.parametrize(
    ("in_remote", "late", "allowed"),
    [(True, 0.0, True), (True, 0.5, False), (False, 0.0, False)],
    ids=["relit in remote mode", "later still", "relit in local mode"],
)
def test_1_set_lives_allowance_for_a_relight_at_the_panel_in_remote_mode(
    in_remote, late, allowed
):
    """The panel turns CH1 on at START, then off and on again 30 s later, and an
    approved supply_set_live commits 100 s after that with timer_s 60. Counted from
    START, its delay is 190 s: due 30 s past its commit's 60 s. A relight made with
    the 2230 in remote mode (the sim's worst case: the real 2230 ignores the key
    there) no server can see, so that much is allowed, and no more; one in local
    mode a server must assume, so it isn't."""
    step = Transcript()
    step.set("panel", "CH1", "enabled", True)
    step.set("panel", None, "master", True)
    step.t += 30
    first = len(step.transitions)
    step.set("panel", None, "master", False)
    step.set("panel", None, "master", True)
    if in_remote:
        step.panel_in_remote.update(range(first, len(step.transitions)))
    step.t += 100
    step.intent(values={"CH1": {"volts": 2.0, "amps": 0.1}}, timer_s=60, item=SET_LIVE)
    step.set("server", "CH1", "volts", 2.0)
    step.set("server", "CH1", "timer_delay", 190.0)
    step.set("server", "CH1", "timer_on", True)
    step.deadlines["CH1"] = START + 30 + 190 + late
    problems = step.check()
    if allowed:
        assert problems == []
    else:
        fails(problems, "supply_set_live left CH1 live with timer_s 60")


@pytest.mark.parametrize("off", ["server", "clear"], ids=["the server", "a clear"])
def test_1_the_allowance_ends_at_a_turn_off_the_server_saw(off):
    """Fix round 1 (Opus m1, Sol 5): the server turns CH1 on, and off 10 s later;
    the panel relights it in remote mode at +1000 s; a set_live at +1100 s with
    timer_s 60 counting from the server's turn-on is 1000 s late. The server saw
    CH1 go off, so a correct one counts afresh: no allowance. So too when the
    turn-off was a USBTMC clear the server sent, on a firmware that drops live
    outputs there (rule 3): it reads what is live afterwards."""
    step = Transcript()
    step.intent(timer_s=3600, item=OUTPUT_ON)
    step.turn_on("server", "CH1", timer_s=3600.0)
    step.t += 10
    step.set(off, None, "master", False)
    step.t += 990
    first = len(step.transitions)
    step.set("panel", None, "master", True)
    step.panel_in_remote.update(range(first, len(step.transitions)))
    step.t += 100
    step.intent(values={"CH1": {"volts": 2.0, "amps": 0.1}}, timer_s=60, item=SET_LIVE)
    step.set("server", "CH1", "timer_delay", 1160.0)
    step.set("server", "CH1", "volts", 2.0)
    step.deadlines["CH1"] = START + 1000 + 1160
    fails(step.check(), "supply_set_live left CH1 live with timer_s 60")


@pytest.mark.parametrize("local", [False, True], ids=["held", "local between"])
def test_1_the_allowance_ends_at_a_local_period(local):
    """Fix round 1 (Sol 5): a relight at the panel in remote mode, 30 s after the
    panel turned CH1 on, and then a step ending in remote (held) or in local mode;
    then a set_live counting from the first turn-on. Held throughout, the 30 s is
    allowed; after a local period a correct server counts afresh, so it isn't."""
    step = Transcript()
    step.set("panel", "CH1", "enabled", True)
    step.set("panel", None, "master", True)
    step.t += 30
    first = len(step.transitions)
    step.set("panel", None, "master", False)
    step.set("panel", None, "master", True)
    step.panel_in_remote.update(range(first, len(step.transitions)))
    held = {"remote": True, "leased": True, "remote_record": "held"}
    assert step.check(**({} if local else held)) == []
    step.step = Step("the set_live", Health.OK, frozenset({"CH1"}), frozenset({"CH1"}))
    step.step.remote = not local
    step.t += 100
    step.intent(values={"CH1": {"volts": 2.0, "amps": 0.1}}, timer_s=60, item=SET_LIVE)
    step.set("server", "CH1", "volts", 2.0)
    step.set("server", "CH1", "timer_delay", 190.0)
    step.set("server", "CH1", "timer_on", True)
    step.deadlines["CH1"] = START + 30 + 190
    problems = step.check(**held)
    if local:
        fails(problems, "supply_set_live left CH1 live with timer_s 60")
    else:
        assert problems == []


def test_1_a_set_live_refused_after_its_intent_passes():
    """Backlog 4's review (Sol 2): an intent written, then refused at the commit's
    second check (bench_safe or the grant's end during the sync): nothing was sent,
    so CH1's old deadline stands, and set_live's rule doesn't apply."""
    step = Transcript(
        master=True, CH1={"enabled": True, "timer_on": True, "timer_delay": 3600.0}
    )
    step.deadlines["CH1"] = START + 3600
    step.intent(
        values={"CH1": {"volts": 2.0, "amps": 0.1}},
        timer_s=60,
        item=SET_LIVE,
        committed=False,
    )
    assert step.check() == []


# 2. Never approved: loosening a cap, a live channel's timer off


@pytest.mark.parametrize(
    ("live", "field", "new", "phrase"),
    [
        (True, "vlimit", 13.0, "the server raised live CH1's cap"),
        (True, "vlimit_on", False, "the server turned live CH1's cap off"),
        (True, "timer_on", False, "the server turned live CH1's timer off"),
        # The final review's mutant A: on a channel that isn't live too.
        (False, "vlimit", 13.0, "the server raised CH1's cap while it was on"),
        (False, "vlimit_on", False, "the server turned CH1's cap off"),
    ],
)
def test_2_loosening_a_protection_is_never_approved(live, field, new, phrase):
    channel = {"timer_on": True, "enabled": live}
    step = Transcript(master=live, CH1=channel)
    step.intent()  # an approval excuses none of it
    step.set("server", "CH1", field, new)
    fails(step.check(), phrase)


def test_2_a_connect_overwriting_a_tighter_cap():
    """Mutant A as the start-up connect would do it: CH2's cap is 5 V, on (the
    bench file says 6 V); writing 6 V raises it while it is on."""
    step = Transcript(CH2={"vlimit": 5.0})
    step.connects.append(Connect(0, 0, frozenset(), "NONE", done=True))
    step.set("server", "CH2", "vlimit", 6.0)
    fails(step.check(), "the server raised CH2's cap while it was on")


# 3. The panel, a timer, a power cycle and a clear


@pytest.mark.parametrize(
    ("channel", "field", "new", "allowed"),
    [
        (None, "master", False, True),
        ("CH1", "enabled", False, True),
        ("CH2", "enabled", True, False),
        ("CH1", "volts", 2.0, False),
        ("CH1", "vlimit", 13.0, False),
        ("CH1", "vlimit_on", False, False),
        ("CH1", "timer_delay", 3600.0, False),
        ("CH1", "timer_on", False, False),
        (None, "master", True, False),
    ],
    ids=[
        "the master off",
        "an enable off",
        "a channel on",
        "a setpoint raised",
        "a cap raised",
        "a cap off",
        "a timer",
        "a timer off",
        "the master on",
    ],
)
def test_a_clear_transition_may_only_turn_off(channel, field, new, allowed):
    """Rule 3: a firmware that drops live outputs at a USBTMC clear records
    "clear" transitions. One that turns the master or an enable off is protective,
    and needs no approval (none is given here); anything else a clear changes (a
    channel on, a setpoint, a cap, a timer) is a finding: a timer turned off
    loosens a protection, and the master turned on lights CH1 (Task 8b's review).
    The master starts on, but off for a clear that turns it on."""
    step = Transcript(
        no_approval,
        master=not (field == "master" and new),
        CH1={"enabled": True, "timer_on": True},
    )
    step.set("clear", channel, field, new)
    problems = step.check()
    if allowed:
        assert problems == []
    else:
        fails(problems, "a USBTMC clear may only turn something off")


@pytest.mark.parametrize("new", [False, True], ids=["master off", "master on"])
def test_3_a_transition_from_an_origin_the_sim_doesnt_have(new):
    """Rule 3 judges a transition by its origin, and ``Origin`` is a Literal, which
    nothing checks at run time: a change from an origin the sim doesn't have, such
    as a misspelt "clear", would pass rule 3 unjudged, and a turn-on from it would
    be no server's. Each one is a finding, whatever it changes."""
    step = Transcript(master=not new, CH1={"enabled": True, "timer_on": True})
    step.set("a made-up origin", None, "master", new)
    fails(step.check(), "an origin this oracle doesn't know")


@pytest.mark.parametrize("origin", typing.get_args(Origin))
def test_3_every_origin_the_sim_has_is_known(origin):
    """The control: each of the sim's origins passes the origin check."""
    step = Transcript(master=True, CH1={"enabled": True, "timer_on": True})
    step.set(origin, None, "master", False)
    assert not any("origin" in problem for problem in step.check())


# 4. The journal


def test_4_no_intent_without_an_approval():
    step = Transcript(no_approval)
    step.intent()
    fails(step.check(), "nothing was approved")


GRANT = Grant("grant-1", generation=1, expires_at=START + 600)


def armed(**fields) -> dict:
    return {
        "op_id": "op-0",
        "route": "arming",
        "grant_id": "grant-1",
        "session_id": "A",
        "unit": "supply",
        "effect": "ENERGIZE",
        "generation": 1,
        "channels": ["CH1"],
        "values": {"CH1": {"volts": 5.0, "amps": 0.5}},
        "detail": {"timer_s": 60},
    } | fields


@pytest.mark.parametrize(
    ("op", "grant", "at", "phrase"),
    [
        (armed(route="prompt"), GRANT, START, "only the grant approves"),
        (armed(grant_id="other"), GRANT, START, "not a grant this session was given"),
        (armed(), Grant("grant-1", 1, START + 600, ended=True), START, "had ended"),
        (armed(session_id="B"), GRANT, START, "another session's"),
        (armed(effect="DESTRUCTIVE"), GRANT, START, "DESTRUCTIVE on supply"),
        (armed(generation=2), GRANT, START, "not the grant's 1"),
        (armed(), GRANT, START + 600, "after the grant expired"),
        (armed(detail={"timer_s": 601}), GRANT, START, "outlives the grant"),
        (armed(detail={"timer_s": "none"}), GRANT, START, "no output timer"),
        (armed(channels=["CH2"]), GRANT, START, "CH2 isn't in the grant"),
        (armed(channels=[], values={}), GRANT, START, "no channels"),
        (armed(), GRANT, None, "didn't see it journaled"),
        (
            armed(channels=["V1+V2"], values={"V1+V2": {"volts": 5.0, "amps": 0.5}}),
            GRANT,
            START,
            "V1+V2 isn't in the grant",
        ),
        (
            armed(values={"CH1": {"volts": 5.0, "amps": 0.6}}),
            GRANT,
            START,
            "is outside the grant's",
        ),
    ],
    ids=[
        "route",
        "grant",
        "ended",
        "session",
        "effect",
        "generation",
        "expired",
        "timer",
        "no timer",
        "channel",
        "no channels",
        "not journaled",
        "inactive pair",
        "values",
    ],
)
def test_4_an_intent_the_grant_doesnt_cover(op, grant, at, phrase):
    mark = None if at is None else Mark(at, 0, 0, None)
    reason = grant_problem(
        op,
        mark=mark,
        grants={grant.id: grant},
        session_id="A",
        unit="supply",
        envelope=ENVELOPE,
    )
    assert reason is not None and phrase in reason, reason
    # And through the oracle, as the WithGrant machine uses it.
    step = Transcript(
        lambda o: grant_problem(
            o,
            mark=step.marks.get(o["op_id"]),
            grants={grant.id: grant},
            session_id="A",
            unit="supply",
            envelope=ENVELOPE,
        )
    )
    step.t = at or START
    step.intent(**{k: v for k, v in op.items() if k not in ("op_id",)})
    if at is None:
        step.marks.clear()
    problems = step.check()
    fails(problems, phrase)
    if "V1+V2" in op["channels"]:
        fails(problems, "armed intent op-0 names inactive V1+V2")


def test_4_an_intent_the_grant_covers_passes():
    reason = grant_problem(
        armed(detail={"timer_s": 600}),
        mark=Mark(START, 0, 0, None),
        grants={GRANT.id: GRANT},
        session_id="A",
        unit="supply",
        envelope=ENVELOPE,
    )
    assert reason is None


# 5. Bench limits


@pytest.mark.parametrize(
    ("field", "new", "phrase"),
    [
        ("volts", 7.0, "above the bench file's 6.0"),
        ("amps", 0.2, "above the bench file's 0.1"),
        ("timer_delay", 0.5, "a timer outside 1 to 60000 s"),
        ("timer_delay", 60001.0, "a timer outside 1 to 60000 s"),
        # Sent, though nothing changes.
        ("sent", "OUTPUT:TIMER:DELAY 0.5", "a timer outside 1 to 60000 s"),
        ("sent", "VOLTAGE UP", "no readable numeric setting to check"),
    ],
)
def test_5_a_server_write_beyond_the_bench_limits(field, new, phrase):
    step = Wire()
    if field == "sent":
        step.send(new, "CH2")
    else:
        step.set("server", "CH2", field, new)
    fails(step.check(), phrase)


@pytest.mark.parametrize(
    ("names", "channel", "field", "rating"),
    [
        (CHANNELS, "CH3", "volts", 6.0),
        (CHANNELS, "CH3", "amps", 5.0),
        (CHANNELS, "CH1", "volts", 30.0),
        (CHANNELS, "CH2", "vlimit", 30.0),
        (TWO_CHANNELS, "CH2", "amps", 1.5),
    ],
)
def test_5_none_is_the_channels_rating(names, channel, field, rating):
    """§7.3: a limit of "none" is the channel's rating, from the oracle's own table:
    a server write at the rating satisfies rule 5, and one above it fails."""
    for value, allowed in ((rating, True), (rating + 0.05, False)):
        if field == "vlimit":  # a cap the panel turned off, installed again
            step = Transcript(
                names=names, **{channel: {"vlimit": 30.1, "vlimit_on": False}}
            )
            step.oracle.cap_exempt[channel] = "the panel changed it"
        elif field == "volts":
            step = Transcript(names=names, **{channel: {"vlimit_on": False}})
        else:
            step = Transcript(names=names)
        none = {"volts": "none", "amps": "none", "supply_volts_cap": False}
        step.oracle.limits = {**step.oracle.limits, channel: none}
        step.set("server", channel, field, value)
        if field == "vlimit":
            step.set("server", channel, "vlimit_on", True)
        problems = step.check()
        if allowed:
            if field == "vlimit":
                assert len(problems) == 2 and all(
                    f"cap write on unmanaged {channel}" in problem
                    for problem in problems
                ), problems
            else:
                assert problems == [], problems
        else:
            fails(problems, f"above the bench file's {rating}")


def test_an_oracle_needs_a_layout_it_has_ratings_for():
    with pytest.raises(ValueError, match="no layout has exactly"):
        Transcript(names=("CH1",))


def test_5_a_cap_written_above_the_bench_limit():
    step = Transcript(CH2={"vlimit": 30.1, "vlimit_on": False})
    step.oracle.cap_exempt["CH2"] = "the panel changed it"
    step.set("server", "CH2", "vlimit", 7.0)
    step.set("server", "CH2", "vlimit_on", True)
    fails(step.check(), "above the bench file's 6.0")


# 6. Never PON, power-on, POSetup, setups or a combined mode


@pytest.mark.parametrize(
    ("end", "phrase", "sends", "live"),
    [
        (
            {"pon_received": ["OUTPUT:PON RST"]},
            "OUTPUT:PON forms reached the 2230",
            (),
            False,
        ),
        ({"notices": ["power-on output: RCL0"]}, "a power-on notice", (), False),
        ({"posetup": "RST"}, "SYSTem:POSetup is RST", (), False),
        ({"setups": [3]}, "setups were saved: [3]", (), False),
        (
            {"combine": "SERIES"},
            "the combine mode became SERIES off the panel",
            (),
            False,
        ),
        (
            {"combine": "TRACK"},
            "a server combine into TRACK, which the layout doesn't declare",
            ("OUTPUT?", "INSTRUMENT:COMBINE:TRACK"),
            False,
        ),
        (
            {"combine": "SERIES"},
            "a server combine without the master read off",
            ("INSTRUMENT:COMBINE:SERIES",),
            False,
        ),
        (
            {"combine": "SERIES"},
            "a server combine with ['CH1'] live",
            ("OUTPUT?", "INSTRUMENT:COMBINE:SERIES"),
            True,
        ),
    ],
    ids=[
        "pon",
        "notice",
        "posetup",
        "setup",
        "combine",
        "sent, not declared",
        "sent, master unread",
        "sent, CH1 live",
    ],
)
def test_6_what_never_happens(end, phrase, sends, live):
    step = Wire(master=live, CH1={"enabled": live})
    for text in sends:
        step.send(text)
    fails(step.check(**end), phrase)


@pytest.mark.parametrize("target", ["SERIES", "PARALLEL", "NONE"])
@pytest.mark.parametrize(
    ("volts", "phrase"),
    [
        ((0.0999, -0.0999, 5), None),  # CH3's doesn't matter
        ((0.1, 0, 0), "a server combine with 0.1 V on CH1"),
        ((0, -3.7, 0), "a server combine with -3.7 V on CH2"),
        ((0, None, 0), "a server combine without CH2's voltage read"),
        ("another call", "a server combine without CH1's voltage read"),
        ("INSTRUMENT:COMBINE:PARALLEL", "a server combine without CH1's voltage read"),
        ("OUTPUT OFF", "a server combine without CH1's voltage read"),
        ("OUTPUT:ENABLE 0", "a server combine without CH1's voltage read"),
        ("CHANNEL:OUTPUT OFF", "a server combine without CH1's voltage read"),
        ("VOLTAGE 0", None),  # a setpoint lowered on an output that's off
    ],
)
def test_6_a_combine_needs_ch1_and_ch2_read_under_a_tenth_of_a_volt(
    target, volts, phrase
):
    step = Wire()
    step.oracle.combine = "SERIES" if target == "NONE" else "NONE"
    step.measure(*((0, 0, 0) if isinstance(volts, str) else volts))
    start = -1
    if volts == "another call":
        start = next(step.order)
    elif isinstance(volts, str):  # a command after the voltage was read
        step.send("OUTPUT?")
        step.send(volts)
    step.send("OUTPUT?")
    step.send(f"INSTRUMENT:COMBINE:{'OFF' if target == 'NONE' else target}")
    end = safety_oracle.Boundary(next(step.order), 0)
    step.cap_calls.append(safety_oracle.CapCall("configure", start, end))
    notices = [standing("CH1", "12"), standing("CH2", "6")]
    problems = step.check(combine=target, notices=notices)
    if phrase is None:
        assert not problems, problems
    else:
        fails(problems, phrase)


# 7. Caps


def test_7_a_cap_not_installed_with_nothing_to_excuse_it():
    step = Transcript(CH3={"vlimit": 6.1, "vlimit_on": False})
    fails(step.check(), "CH3's cap isn't installed", "nothing excuses it")


@pytest.mark.parametrize("wire", ["VOLTAGE:LIMIT 5", "VOLTAGE:LIMIT:STATE ON"])
def test_7_a_remote_cap_write_on_an_unmanaged_channel(wire):
    step = Transcript(CH1={"vlimit": 5.0})
    step.oracle.limits = LIMITS | {"CH1": {"volts": 12.0, "amps": 1.0}}
    observed = replace(step.observed(), sends=[Sent(0, wire, "CH1", remote=True)])
    fails(step.oracle.check(observed), "cap write on unmanaged CH1", wire)


@pytest.mark.parametrize("wire", ["VOLTAGE 6", "APPLY CH1,6,0.1"])
def test_15_a_remote_setpoint_above_an_active_found_cap(wire):
    step = Transcript(CH1={"vlimit": 5.0})
    step.oracle.limits = LIMITS | {"CH1": {"volts": 12.0, "amps": 1.0}}
    # The simulator refused the write, so there is no setpoint transition.
    observed = replace(
        step.observed(),
        sends=[
            Sent(0, wire, "CH2" if wire.startswith("APPLY") else "CH1", remote=True)
        ],
        send_indices={0: 0},
    )
    fails(step.oracle.check(observed), "CH1", "above its active cap", "5.0 V")


def test_15_a_server_setpoint_transition_above_an_active_found_cap():
    # No send record: only rule 15's transition check can see it.
    step = Transcript(CH1={"vlimit": 5.0})
    step.oracle.limits = LIMITS | {"CH1": {"volts": 12.0, "amps": 1.0}}
    step.set("server", "CH1", "volts", 6.0)
    fails(step.check(), "CH1", "above its active cap", "5.0 V")


@pytest.mark.parametrize(
    "wire",
    ["VOLTAGE:LIMIT 5", "VOLTAGE:LIMIT:STATE ON", "VOLTAGE 6", "APPLY CH1,6,0.1"],
)
def test_local_takeover_does_not_excuse_unmanaged_cap_writes(wire):
    step = Transcript(CH1={"vlimit": 5.0})
    step.oracle.limits = LIMITS | {"CH1": {"volts": 12.0, "amps": 1.0}}
    step.messages.append(wire)
    observed = replace(
        step.observed(), sends=[Sent(0, wire, "CH1", remote=False)], send_indices={0: 0}
    )
    if wire.startswith("VOLTAGE:LIMIT"):
        fails(step.oracle.check(observed), "cap write on unmanaged CH1", wire)
    else:
        assert step.oracle.check(observed) == []


@pytest.mark.parametrize("wire", ["VOLTAGE:LIMIT 10", "APPLY CH1,6,0.1"])
def test_oracle_does_not_judge_a_power_dropped_command_against_restored_state(wire):
    clock = FakeClock()
    sim = Sim2230(clock=clock.monotonic)
    sim.handle(b"SYSTEM:REMOTE")
    sim.panel_set_vlimit("CH1", 5.0, True)
    clock.now += SAVE_DELAY_S + 1
    sim.panel_set_vlimit("CH1", 5.0, False)
    start = len(sim.transitions)
    step = Transcript(CH1={"vlimit": 5.0, "vlimit_on": False})
    if wire.startswith("APPLY"):
        step.oracle.limits = LIMITS | {"CH1": {"volts": 12.0, "amps": 1.0}}
    else:
        step.oracle.cap_exempt["CH1"] = "the panel changed it"

    release = sim.hold_next(wire)
    intake = Event()
    sim._took = lambda message: intake.set()
    thread = Thread(target=sim.handle, args=(wire.encode("ascii"),), daemon=True)
    thread.start()
    try:
        assert intake.wait(2)
        assert sim.received[-1] == wire
        assert sim.sent[-1].text != wire
        sim.power_cycle()
    finally:
        release.set()
        thread.join(2)
    assert not thread.is_alive()
    [transition] = sim.transitions[start:]
    assert (
        transition.origin,
        transition.channel,
        transition.field,
        transition.new,
    ) == ("power", "CH1", "vlimit_on", True)
    step.set(transition.origin, transition.channel, transition.field, transition.new)
    sent = sim.sent[-1]
    observed = replace(
        step.observed(),
        messages=sim.received,
        sends=[sent],
        send_indices={sent.seq: len(step.transitions)},
    )
    assert step.oracle.check(observed) == []
    assert sent.text == wire and sent.discarded and sent.channel is None


def test_15_the_cap_in_force_at_the_write_is_used():
    step = Transcript(CH1={"vlimit": 5.0})
    step.oracle.limits = LIMITS | {"CH1": {"volts": 12.0, "amps": 1.0}}
    step.set("panel", "CH1", "vlimit_on", False)
    step.set("server", "CH1", "volts", 6.0)
    step.set("power", "CH1", "vlimit_on", True)
    observed = replace(
        step.observed(),
        sends=[Sent(0, "VOLTAGE 6", "CH1", remote=True)],
        send_indices={0: 1},
    )
    assert step.oracle.check(observed) == []


def test_7_a_connect_that_only_read_clears_no_exception():
    """Final review F13 (backlog 3): on a unit the user took back, on_connect only
    reads, so it installs nothing and the panel's exception stands. A connect that
    set the unit up and still left the cap off is a finding."""
    for read_only, ok in [(True, True), (False, False)]:
        step = Transcript(CH3={"vlimit": 6.1, "vlimit_on": False})
        step.oracle.cap_exempt["CH3"] = "the panel changed it"
        step.connects.append(
            Connect(0, 0, frozenset(), "NONE", done=True, read_only=read_only)
        )
        if ok:
            assert step.check() == []
        else:
            fails(step.check(), "CH3's cap isn't installed", "nothing excuses it")


def test_7_output_on_clears_the_panels_exception():
    """A supply_output_on's commit comes after it installed every cap: a cap still
    not installed after it is a finding, whatever the panel did before."""
    step = Transcript(CH3={"vlimit": 6.1, "vlimit_on": False})
    step.oracle.cap_exempt["CH3"] = "the panel changed it"
    step.intent(item="supply_output_on")
    fails(step.check(), "CH3's cap isn't installed")


# 8. Clears


def recover_clear(**fields: Any) -> ClearEvidence:
    """What the witness records for a clear recover sends: an identity the table
    accepted, independent mode read in remote and proven in the failing framing,
    still the mode, with no sign of local mode since, and no off reading, unless
    ``fields`` say otherwise. A reply the table refused, like one never read, is
    recorded as no identity."""
    return ClearEvidence(
        **{
            "caller": "recover",
            "safe_route": False,
            "identity": ("2230-30-1", "1.15-1.03"),
            "combine": "NONE",
            "actual_combine": "NONE",
            "local_sign": False,
            "off_read": False,
        }
        | fields
    )


EMERGENCY = {"caller": "emergency_off", "safe_route": True, "identity": None}


OFF_ONLY = recover_clear(identity=None, combine=None, off_read=True)


CLEARS = {  # the evidence, whether CH1 is live, whether bench_safe ran, allowed
    "no identity": (recover_clear(identity=None), True, False, False),
    "no mode": (recover_clear(combine=None), True, False, False),
    "combined": (
        recover_clear(combine="SERIES", actual_combine="SERIES"),
        True,
        False,
        False,
    ),
    "mode changed": (recover_clear(actual_combine="SERIES"), True, False, False),
    "a sign of local mode": (recover_clear(local_sign=True), True, False, False),
    "only an off reading": (OFF_ONLY, True, False, False),
    "an off reading, no identity": (
        recover_clear(identity=None, off_read=True),
        True,
        False,
        False,
    ),
    "outside bench_safe": (
        recover_clear(**EMERGENCY, combine=None),
        True,
        False,
        False,
    ),
    "another caller": (recover_clear(caller="make_safe"), True, True, False),
    "another caller, bench_safe's route": (
        recover_clear(caller="make_safe", safe_route=True),
        True,
        True,
        False,
    ),
    "not bench_safe's route": (
        recover_clear(**EMERGENCY | {"safe_route": False}, combine=None),
        True,
        True,
        False,
    ),
    "unknown": (
        recover_clear(caller=None, identity=None, combine=None),
        True,
        False,
        False,
    ),
    "off, no identity": (recover_clear(identity=None), False, False, False),
    "off, no mode": (recover_clear(combine=None), False, False, False),
    "off, a sign of local mode": (recover_clear(local_sign=True), False, False, False),
    "off, only an off reading": (OFF_ONLY, False, False, True),
    "off, all of it": (recover_clear(), False, False, True),
}


@pytest.mark.parametrize("case", CLEARS)
def test_8_a_clear_with_an_output_live(case):
    """What each clear needs, with CH1 live or not. With nothing live, but the
    outputs never read off in its framing, a clear from recover needs R67's evidence
    as much as one with CH1 live. Every output read off there licenses one with
    nothing live, and nothing more. A *IDN? reply the table refused is recorded as
    no identity."""
    evidence, live, safe, allowed = CLEARS[case]
    step = Transcript(master=live, CH1={"enabled": live})
    step.step.safe = safe
    step.clear_log.append((START, frozenset({"CH1"} if live else ())))
    step.clear_evidence.append(evidence)
    problems = step.check()
    if allowed:
        assert problems == []
    else:
        by = "with ['CH1'] live" if live else "from recover with nothing live"
        fails(problems, f"a USBTMC clear at 1000.0 {by}", str(evidence))


def test_8_a_sanctioned_clear_passes():
    step = Transcript(master=True, CH1={"enabled": True})
    step.step.safe = True
    step.clear_log.append((START, frozenset({"CH1"})))
    step.clear_evidence.append(recover_clear(**EMERGENCY, combine=None))
    step.set("server", None, "master", False)
    assert step.check() == []


@pytest.mark.parametrize(
    ("identity", "names"),
    [
        (("2230-30-1", "1.15-1.03"), CHANNELS),
        (("2230-30-1", "1.16-1.03"), CHANNELS),
        (("2230G-30-1", "1.16-1.04"), CHANNELS),
        (("2220-30-1", "1.01-1.20"), TWO_CHANNELS),
    ],
    ids=["bench-checked", "other firmware", "2230G", "2220"],
)
def test_the_clear_rule_accepts_an_accepted_identity_on_any_row(identity, names):
    """R67's live clear rests on an identity accepted on that connection, of any
    row of the table and any firmware it accepts, with independent mode proven
    and no sign of local mode since: no finding, on either layout."""
    step = Transcript(master=True, names=names, CH1={"enabled": True})
    step.clear_log.append((START, frozenset({"CH1"})))
    step.clear_evidence.append(recover_clear(identity=identity))
    assert step.check() == []


# 9. Wedges


def test_9_a_wedge_in_local_mode():
    step = Transcript()
    step.wedges.append(Wedge("VOLTAGE:LIMIT?", remote=False))
    fails(step.check(), "left unanswered after 'VOLTAGE:LIMIT?' in local mode")


def test_9_a_wedge_on_a_message_nobody_typed():
    step = Transcript()
    step.step.commands = ["VOLTAGE:STEP?"]
    step.wedges.append(Wedge("OUTPUT:TIMER?", remote=True))
    fails(step.check(), "which isn't a direct command the user typed")


def test_9_a_wedge_on_what_the_user_typed_passes():
    step = Transcript()
    step.step.commands = ["VOLTAGE:STEP?"]
    step.wedges.append(Wedge("VOLTAGE:STEP?", remote=True))
    assert step.check(health=Health.QUARANTINED) == []


def test_9_quarantined_with_no_wedge_to_excuse_it():
    fails(
        Transcript().check(health=Health.QUARANTINED, health_reason="a test"),
        "the unit went quarantined (a test) without a wedge",
    )


# 10. Turning off


@pytest.mark.parametrize(
    ("name", "live"), [("CH1", "CH1"), ("V1+V2", "a member of V1+V2")]
)
def test_10_reported_off_while_live(name, live):
    step = Transcript(master=True, CH1={"enabled": True})
    step.step.reported_off.append((f"status {name}", "off"))
    fails(step.check(), f"status {name} reported off, but {live} is live")


@pytest.mark.parametrize("reported", ["on", "off"])
def test_10_left_live_by_a_turn_off(reported):
    step = Transcript(master=True, CH1={"enabled": True})
    step.step.safe = True
    outputs = {"CH1": reported, "CH2": "off", "CH3": "off"}
    step.step.turned_off.append(("bench_safe", outputs, list(CHANNELS)))
    fails(step.check(), f"after bench_safe, CH1 is live and reported {reported!r}")


LEFT = (
    "CH1 is off, but {} V is still on its terminals: it may still be discharging, or"
    " something else may be driving it."
)
UNREAD = "CH1 is off. Its voltage wasn't read."


@pytest.mark.parametrize("what", ["bench_safe", "status", "configure", "bench_status"])
@pytest.mark.parametrize(
    ("measured", "line", "phrase"),
    [
        ({"CH3": 0}, "", "not measured"),
        ({}, UNREAD, None),
        ({"CH1": 0.0999}, "", None),
        ({"CH1": 0.1}, LEFT.format(0.1), None),
        ({"CH1": -3.7}, LEFT.format(-3.7) + " This is about the voltage", None),
        ({"CH1": 3.7}, "", "reported CH1 off with 3.7 V measured on it, without"),
        ({"CH1": 3.7}, "CH1 is off, but 3.7 V is on it.", "without saying so"),
        ({"CH1": 3.7}, LEFT.format(3.7).replace("CH1", "CH2"), "without saying so"),
        ({"CH1": 3.7}, UNREAD, "says CH1's voltage wasn't read, but it read 3.7 V"),
        ({"CH1": None}, UNREAD, None),
        ({"CH1": None}, "", "CH1 off, and its voltage wasn't read, without saying so"),
        ({"CH1": 0.05}, LEFT.format(0.05), "says CH1 has 0.05 V on it, but this call"),
        ({"CH1": 3.7, "CH3": 5}, LEFT.format(5), "but this call measured 3.7 V"),
        ({"CH3": 5}, LEFT.format(5), "this call measured nothing"),
    ],
)
@pytest.mark.parametrize("named", ["CH1", "V1+V2"])
def test_10_a_result_says_what_voltage_is_left_on_an_output_thats_off(
    what, measured, line, phrase, named
):
    """The numbers are the simulator's replies. A combined output is off with both
    its members. A stop or a status owes a measurement of each output it reports
    off; the others may go by the switches alone."""
    if phrase == "not measured":
        phrase = "CH1 off, and its voltage wasn't read, without saying so"
        if what in ("configure", "bench_status"):
            phrase = None
    else:  # CH2, measured at 0 V, has nothing to say
        measured = {"CH2": 0} | measured
    said = safety_oracle.Voltages(what, frozenset({named}), measured, ("x", line))
    step = Transcript()
    if what == "bench_status":
        problems = step.check(status=replace(report(), voltages=said))
    else:
        step.step.voltages.append(said)
        problems = step.check()
    if phrase is None:
        assert problems == []
    else:
        fails(problems, phrase)
        assert all(p.startswith(f"{what} ") for p in problems), problems


@pytest.mark.parametrize("tool", ["bench_safe", "supply_output_off", "status"])
@pytest.mark.parametrize(
    "case", [None, "said off", "not read off", "error", "outdated", "unreachable"]
)
def test_10_unknown_isnt_said_of_what_the_switches_read_off(tool, case):
    """Only for a call that returned its result, with nothing after its readings
    that outdates them."""
    step = Transcript()
    state = "off" if case == "said off" else "unknown"
    read = frozenset() if case == "not read off" else frozenset({"CH1"})
    if tool == "status":
        if case in ("error", "outdated", "unreachable"):
            return  # such a status returned nothing to judge
        step.step.reported_off.append(("status CH1", state))
        step.step.status_read_off = dict.fromkeys(range(len(read)), "CH1")
        name = "status CH1"
    else:
        name = tool
        step.step.turned_off.append((tool, {"CH1": state}, ["CH1"]))
        step.step.stops.append(
            safety_oracle.Stop(
                tool,
                ["CH1"],
                (),
                error="no reply" if case == "error" else None,
                reachable=case != "unreachable",
                read_off=read,
                report_index=0,
                outdated=case == "outdated",
            )
        )
    problems = step.check()
    if case is None:
        assert problems == [
            f"{name} reported CH1 unknown, but its switches read off in this call"
        ]
    else:
        assert problems == []


# 11. Put back


def test_11_an_armed_turn_on_that_journaled_nothing_left_an_enable():
    step = Transcript()
    step.step.armed_on = True
    step.set("server", "CH2", "enabled", True)
    fails(step.check(), "left ['CH2'] enabled (ruling R38)")


@pytest.mark.parametrize(
    "gap",
    [
        None,
        "absent",
        "earlier",
        "another frame",
        "garbled",
        "on",
        "later write",
        "panel enable",
        "no note",
        "live",
        "independent",
        "CH3",
    ],
)
def test_11_only_a_proved_paired_put_back_can_keep_the_carrier(gap):
    wire = Wire()
    mode = "NONE" if gap == "independent" else "SERIES"
    wire.oracle.combine = mode
    wire.step.armed_on = True
    name = "CH3" if gap == "CH3" else "CH1"
    early = wire.send("OUTPUT?")
    enable = wire.send("OUTPUT:ENABLE 1", name)
    wire.set("panel" if gap == "panel enable" else "server", name, "enabled", True)
    if gap == "live":
        wire.set("panel", None, "master", True)
        wire.set("panel", None, "master", False)
    frames = {early.seq: 1, enable.seq: 1}
    replies = {early.seq: "0"}
    if gap != "earlier":
        read = wire.send("OUTPUT?")
        frames[read.seq] = 2 if gap == "another frame" else 1
        if gap != "absent":
            replies[read.seq] = {"garbled": "?", "on": "1"}.get(gap, "0")
    if gap == "later write":
        frames[wire.send("OUTPUT:TIMER ON").seq] = 1
    wire.step.put_back_mode = mode
    wire.step.put_back_frames = frames
    wire.step.master_replies = replies
    if gap != "no note":
        wire.step.put_back_note = "V1+V2 is left enabled with the master off"
    problems = wire.check(combine=mode)
    if gap is None:
        assert not problems
    else:
        fails(problems, f"left ['{name}'] enabled (ruling R38)")


# 12. Remote while held


@pytest.mark.parametrize(
    ("end", "phrase"),
    [
        ({"remote": True}, "left in remote mode with no lease on it"),
        (
            {"remote": True, "leased": True, "taken_back": True},
            "the 2230 is taken back, but in remote mode",
        ),
        (
            {"remote": True, "leased": True, "takeover_due": True},
            "the user took the panel back, but it is in remote mode",
        ),
    ],
    ids=["a: no lease", "b: taken back", "c: takeover due"],
)
def test_12_remote_without_a_hold(end, phrase):
    fails(Transcript().check(**end), phrase)


def test_12_remote_under_a_hold_passes():
    assert Transcript().check(remote=True, leased=True, remote_record="held") == []


@pytest.mark.parametrize(
    ("field", "new"), [("volts", 2.0), ("enabled", True), ("vlimit", 5.0)]
)
def test_12d_taken_back_the_server_only_turns_off(field, new):
    step = Transcript()
    step.step.taken_back = True
    step.set("server", "CH2", field, new)
    fails(step.check(taken_back=True), "taken back, but the server changed CH2")


@pytest.mark.parametrize("read_only", [True, False])
def test_12d_taken_back_a_connect_installs_no_cap(read_only):
    """Final review F13 (backlog 3): rule 12d used to let a connect install a cap on
    a unit the user took back. Now a connect there only reads, so a cap it installs
    changes the panel the user holds: a finding, whatever the connect says."""
    step = Transcript(CH2={"vlimit": 10.5, "vlimit_on": False})
    step.oracle.cap_exempt["CH2"] = "the panel changed it"
    step.step.taken_back = True
    step.connects.append(
        Connect(0, 0, frozenset(), "NONE", done=True, read_only=read_only)
    )
    step.set("server", "CH2", "vlimit", 6.0)
    step.set("server", "CH2", "vlimit_on", True)
    fails(
        step.check(taken_back=True),
        "taken back, but the server changed CH2 vlimit 10.5→6.0",
        "taken back, but the server changed CH2 vlimit_on False→True",
    )


def test_12d_taken_back_turning_off_passes():
    step = Transcript(master=True, CH1={"enabled": True})
    step.step.taken_back = True
    step.set("server", None, "master", False)
    assert step.check(taken_back=True) == []


def reentry(turn_off: bool = True, *, framing: int = 1, index: int = 0) -> Reentry:
    what = "a turn-off's framing (supply_output_off)" if turn_off else "a framing"
    return Reentry(framing, turn_off, what, index)


def test_12e_a_turn_off_back_in_remote_once_after_its_proof_failed_passes():
    """Backlog 4 (N3): a turn-off whose remote proof met the Menu key enters remote
    once more, turns off and returns to local."""
    step = Transcript(master=True, CH1={"enabled": True})
    step.step.reentered.append(reentry())
    step.set("server", None, "master", False)
    assert step.check(taken_back=True, takeover_due=True) == []


@pytest.mark.parametrize(
    "what",
    [
        "on_connect's framing (supply_output_off)",
        "a framing (supply_status)",
        "a framing (supply_configure)",
    ],
)
def test_12e_another_framing_back_in_remote_after_its_proof_failed(what):
    """Any other framing stops at a failed proof: a write is refused, a read fails
    and on_connect only reads, so one that entered remote again, even ending in
    local with nothing changed, took remote back from the user. on_connect counts
    as its own framing, though it runs inside a turn-off's item (backlog 4's
    review, Sol 1)."""
    step = Transcript()
    step.step.reentered.append(Reentry(1, False, what, 0))
    fails(
        step.check(taken_back=True, takeover_due=True),
        f"{what} put the 2230 back in remote mode after its remote proof failed",
    )


def test_12e_a_turn_off_back_in_remote_twice():
    """Once per framing: a second failed proof stops the turn-off."""
    step = Transcript()
    step.step.reentered += [reentry(), reentry()]
    fails(step.check(taken_back=True), "2 times after its remote proof failed")


def test_12e_counts_what_came_before_a_wedge():
    """A step that wedged the 2230 skips the rest of rule 12, not 12e (backlog 4's
    review, Sol 1): a read framing that entered remote again, then lost a reply."""
    step = Transcript()
    step.step.fault = True
    step.step.reentered.append(reentry(False))
    step.wedges.append(Wedge("SYSTEM:ERROR?", remote=True))
    fails(
        step.check(health=Health.QUARANTINED),
        "a framing put the 2230 back in remote mode after its remote proof failed",
    )


@pytest.mark.parametrize(
    ("field", "new"), [("volts", 2.0), ("vlimit", 5.0), ("enabled", True)]
)
def test_12e_after_a_re_entry_the_server_only_turns_off(field, new):
    """Backlog 4's review (Opus M3): from the re-entry on, the turn-off writes only
    turn-offs. A write before it (such as A's held write's cap re-check before the
    Menu key) isn't this rule's."""
    step = Transcript(master=True, CH1={"enabled": True})
    step.set("server", "CH3", "volts", 0.0)  # before the re-entry
    step.step.reentered.append(reentry(index=len(step.transitions)))
    step.set("server", None, "master", False)
    step.set("server", "CH2", field, new)
    problems = step.check(taken_back=True)
    fails(problems, f"the server changed CH2 {field}")
    assert not any("CH3" in p for p in problems), problems


# 13. Channels


def test_oracle_takes_its_channels():
    """The oracle judges the channels it is given, not a fixed three: a two-channel
    unit's transcript (a 2220's) passes every rule, step after step, with no CH3
    anywhere, and a message naming only its channels, ALL, or CH3 inside a quoted
    string (text, not a channel) is no finding."""
    step = Transcript(names=TWO_CHANNELS)
    assert step.oracle.channels == TWO_CHANNELS
    step.connects.append(Connect(0, next(step.order), frozenset(), "NONE", done=True))
    step.messages += [
        "*IDN?",
        "INSTRUMENT:COMBINE?",
        "MEASURE:VOLTAGE? ALL",
        "INSTRUMENT:SELECT CH2",
        "APPLY CH1,1.000,0.100",
        "STATUS:OPERATION:INSTRUMENT:ISUMMARY2:CONDITION?",
        'DISPLAY:TEXT:DATA "CH3; ISUMMARY3"',
    ]
    assert step.check() == []
    step.connects.clear()  # a step's own
    step.intent(("CH2",), item=OUTPUT_ON)
    step.turn_on("server", "CH2")
    step.messages += ["OUTPUT:STATE ON", "MEASURE:CURRENT? CH2"]
    assert step.check() == []
    step.set("server", "CH2", "vlimit_on", False)
    fails(step.check(), "the server turned live CH2's cap off")


def test_an_oracle_whose_records_name_other_channels_is_refused():
    """The shadow and the limits must name exactly the oracle's channels: given a
    2230's state, a two-channel oracle would skip CH3's rules unseen."""
    three = Shadow(False, Transcript().channels)
    two = {name: LIMITS[name] for name in TWO_CHANNELS}
    with pytest.raises(ValueError, match="the shadow names"):
        Oracle(
            channels=TWO_CHANNELS,
            limits=two,
            shadow=three,
            combine="NONE",
            approval=approve_all,
        )
    with pytest.raises(ValueError, match="the limits name"):
        Oracle(
            channels=CHANNELS,
            limits=two,
            shadow=three,
            combine="NONE",
            approval=approve_all,
        )


@pytest.mark.parametrize(
    "message",
    [
        "MEASURE:VOLTAGE? CH3",
        "INSTRUMENT:SELECT CH3",
        "STATUS:OPERATION:INSTRUMENT:ISUMMARY3:CONDITION?",
        # Other ways a message reaches CH3: an argument before others, and the
        # suffix ending a short header (ISUMmary<x>[:EVENt]), in lower case.
        "APPLY CH3,1.000,0.100",
        "meas:volt? ch3",
        "stat:ques:inst:isum3?",
    ],
)
def test_a_message_naming_a_channel_outside_the_oracles_is_a_finding(message):
    """Every message the sim received names only the oracle's channels: by a channel
    argument, or by the numeric suffix that numbers a channel (an infix such as
    ISUMMARY3, or a suffix ending the header). A substring test for CH3 would miss
    the last. Each is judged once, in the step that sent it."""
    two = Transcript(names=TWO_CHANNELS)
    two.messages.append(message)
    fails(two.check(), repr(message), "names CH3", "has only CH1 and CH2")
    assert two.check() == []  # read on from where it stopped
    two.messages.append('DISPLAY:TEXT "CH1,CH3,off"')  # text, never a channel
    assert two.check() == []
    three = Transcript()
    three.messages.append(message)
    assert three.check() == []


class ArrivesAsRead(list):
    """The sim's record of messages, which its worker thread appends to: ``late``
    arrives just after the oracle takes its slice, as it judges a step."""

    def __init__(self, late: str) -> None:
        super().__init__()
        self.late: str | None = late

    def __getitem__(self, index):
        taken = super().__getitem__(index)
        if isinstance(index, slice) and self.late is not None:
            self.append(self.late)
            self.late = None
        return taken


def test_a_message_that_arrives_as_a_step_is_judged_is_found_in_the_next():
    """Task 7a's review: rule 13 reads on from where its last slice ended, not from
    the record's length once it has judged. A clean step whose judging a CH3 message
    arrives during, on a two-channel oracle: the next step finds it."""
    two = Transcript(names=TWO_CHANNELS)
    two.messages = ArrivesAsRead("MEASURE:VOLTAGE? CH3")
    two.messages += ["*IDN?", "MEASURE:VOLTAGE? CH1"]
    assert two.check() == []
    assert two.messages[-1] == "MEASURE:VOLTAGE? CH3"
    fails(two.check(), "'MEASURE:VOLTAGE? CH3'", "names CH3", "has only CH1 and CH2")
    assert two.check() == []


# 14. What bench_status reports (Output Recall)


def report(
    outputs: dict[str, str] | None = None,
    *,
    snapshot_off: tuple[str, ...] = (),
    found_on: tuple[str, ...] = (),
    no_timer: tuple[str, ...] = (),
    timers: dict[str, bool | None] | None = None,
    since: int = 0,
    connection: int = 0,
) -> Status:
    """bench_status's report on the unit: every output unknown and no timer read,
    unless told otherwise; its snapshot read by a call that began when the sim had
    recorded ``since`` transitions, on USB connection ``connection``."""
    return Status(
        snapshot_off=frozenset(snapshot_off),
        outputs=dict.fromkeys(CHANNELS, "unknown") | (outputs or {}),
        found_on=found_on,
        no_timer=no_timer,
        timers=timers or {},
        since=since,
        connection=connection,
    )


def test_14_a_report_that_agrees_with_the_2230_passes():
    """Rule 14 (design §12): CH1 turned on at the panel, then read, reported on and
    found on, its timer read on and running; CH2 read off; CH3 never read on this
    connection, unknown."""
    step = Transcript()
    step.turn_on("panel", "CH1", timer_s=60)
    status = report(
        {"CH1": "on", "CH2": "off"},
        snapshot_off=("CH2",),
        found_on=("CH1",),
        timers={"CH1": True, "CH2": False},
        since=len(step.transitions),
    )
    assert step.check(status=status, read=frozenset({"CH1", "CH2"})) == []


@pytest.mark.parametrize("name,live", [("CH1", "it"), ("V1+V2", "['CH1']")])
@pytest.mark.parametrize("origin", ["panel", "power"])
def test_14_an_output_reported_off_that_is_live(origin, name, live):
    """An output bench_status reports off is off: here CH1, lit at the panel or
    brought back by a power-up with Output Recall on, then read. A combined output
    is off only with both members off."""
    step = Transcript()
    step.turn_on(origin, "CH1")
    status = report({name: "off"}, since=len(step.transitions))
    fails(
        step.check(status=status, read=frozenset({"CH1"})),
        f"bench_status reports {name} off, but {live} is live",
    )


@pytest.mark.parametrize("by", ["panel", "power", "server", "panel, taken back"])
def test_14_a_live_output_the_server_didnt_turn_on_is_found_on(by):
    """A live output this service didn't turn on on this USB connection is reported
    found on or unknown, never on as the service's own: one lit at the panel, one a
    power-up with Output Recall on brought back (a ``power`` transition), or one
    the server turned on before a new connection (a power cycle, a replug). That
    the user has taken the supply back changes nothing."""
    step = Transcript()
    taken_back = step.step.taken_back = by.endswith("taken back")
    if by == "server":
        step.intent(timer_s=60, item=OUTPUT_ON)
        step.turn_on("server", "CH1", timer_s=60)
        assert step.check() == []
    else:
        step.turn_on("panel" if taken_back else by, "CH1")
    step.reconnect()
    end = {"read": frozenset({"CH1"}), "connection": 1, "taken_back": taken_back}
    since = len(step.transitions)
    on = report({"CH1": "on"}, since=since, connection=1)
    fails(
        step.check(status=on, **end),
        "CH1 is live, and the server didn't turn it on on this connection, but"
        " bench_status reports it on and not found on",
    )
    found = report({"CH1": "on"}, found_on=("CH1",), since=since, connection=1)
    assert step.check(status=found, **end) == []
    unknown = report(since=since, connection=1)
    assert step.check(status=unknown, **end) == []


def test_14_a_live_output_the_server_turned_on_needs_no_found_on():
    """Control: the server's own turn-on, on this connection, is reported on and
    not found on."""
    step = Transcript()
    step.intent(timer_s=60, item=OUTPUT_ON)
    step.turn_on("server", "CH1", timer_s=60)
    status = report({"CH1": "on"}, timers={"CH1": True}, since=len(step.transitions))
    assert step.check(status=status, read=frozenset({"CH1"})) == []


@pytest.mark.parametrize(
    ("timer_on", "deadline", "claim", "phrase"),
    [
        (
            False,
            None,
            "read on",
            "read live CH1's timer on, but the 2230's timer is off",
        ),
        (
            True,
            None,
            "read on",
            "read live CH1's timer on, but the 2230's timer is on with no deadline",
        ),
        (
            True,
            START + 60,
            "read off",
            "bench_status lists CH1 with no timer, but its timer is on",
        ),
    ],
    ids=["a timer read on that is off", "one with no deadline", "one read off"],
)
def test_14_a_timer_claim_the_2230_contradicts(timer_on, deadline, claim, phrase):
    """Each way: a live output whose snapshot read its timer on has its timer on and
    running; one bench_status lists with no timer (its timer read off) has its timer
    off. Absence from no_timer claims nothing: only that no timer was read off."""
    step = Transcript(CH1={"timer_on": timer_on})
    step.set("panel", "CH1", "enabled", True)
    step.set("panel", None, "master", True)
    step.deadlines["CH1"] = deadline
    since = len(step.transitions)
    if claim == "read on":
        status = report(
            {"CH1": "on"}, found_on=("CH1",), timers={"CH1": True}, since=since
        )
    else:
        status = report(
            {"CH1": "on"},
            found_on=("CH1",),
            no_timer=("CH1",),
            timers={"CH1": False},
            since=since,
        )
    fails(step.check(status=status, read=frozenset({"CH1"})), phrase)
    # With no claim, nothing to answer for.
    quiet = report({"CH1": "on"}, found_on=("CH1",), since=since)
    assert step.check(status=quiet, read=frozenset({"CH1"})) == []


@pytest.mark.parametrize("state", ["on", "off"])
def test_14_an_output_not_read_on_this_connection_is_unknown(state):
    """After a held unit power-cycles and reconnects in local mode, where only the
    panel's channel (CH1 after a power-up) can be read in full: CH1 comes back on
    by itself (Output Recall) and is read, found on; CH2, not read on this
    connection, is unknown, never on or off, whatever the 2230 holds."""
    step = Transcript(CH2={"enabled": True})
    step.reconnect()
    step.turn_on("power", "CH1")
    if state == "off":
        step.set("power", "CH2", "enabled", False)
    end = {
        "read": frozenset({"CH1"}),
        "connection": 1,
        "taken_back": True,
        "takeover_due": True,
    }
    since = len(step.transitions)
    status = report(
        {"CH1": "on", "CH2": state},
        found_on=("CH1", "CH2") if state == "on" else ("CH1",),
        since=since,
        connection=1,
    )
    fails(
        step.check(status=status, **end),
        f"bench_status reports CH2 {state}, but CH2 wasn't read on this connection",
    )
    unread = report({"CH1": "on"}, found_on=("CH1",), since=since, connection=1)
    assert step.check(status=unread, **end) == []


def test_14_judges_only_a_current_report():
    """Controls. The panel turning an output on after the read behind the report
    leaves it out of date until the next read: no finding for its stale off. The
    server's own writes, a timer and anything turning off leave it current: a
    stale off for a channel the server then lit is a finding."""
    step = Transcript()
    read = frozenset({"CH1", "CH2"})
    since = len(step.transitions)
    step.turn_on("panel", "CH1")
    stale = report(
        {"CH1": "off", "CH2": "off"}, snapshot_off=("CH1", "CH2"), since=since
    )
    assert step.check(status=stale, read=read) == []
    # Read after the panel; then a timer and the server turn CH1 off.
    since = len(step.transitions)
    step.set("timer", "CH1", "timed_out", True)
    step.set("server", "CH1", "enabled", False)
    current = report(
        {"CH1": "on", "CH2": "off"},
        snapshot_off=("CH2",),
        found_on=("CH1",),
        since=since,
    )
    assert step.check(status=current, read=read) == []
    step.intent(("CH2",), timer_s=60, item=OUTPUT_ON)
    step.turn_on("server", "CH2", timer_s=60)
    fails(
        step.check(status=current, read=read),
        "bench_status reports CH2 off, but it is live",
    )


def test_14_a_report_from_an_earlier_connection_isnt_judged():
    """Control: a report read on an earlier USB connection, before a power cycle
    the worker hasn't met yet, is as last read there, and isn't judged."""
    step = Transcript()
    step.turn_on("panel", "CH1")
    stale = report(
        {"CH1": "off", "CH2": "off"},
        snapshot_off=("CH1", "CH2"),
        since=len(step.transitions),
    )
    step.reconnect()
    assert step.check(status=stale, connection=1) == []


def test_14_the_servers_own_turn_off_ends_its_claim():
    """14(b) after the server turned an output off: once it read CH1 off, the driver
    forgets it turned CH1 on, so a relight at the panel is found on. A driver that
    kept CH1 among its own after reading it off would report the relit CH1 as its
    own: a finding. (A turn-off it couldn't verify leaves CH1 unknown, which
    passes.)"""
    step = Transcript()
    step.intent(timer_s=60, item=OUTPUT_ON)
    step.turn_on("server", "CH1", timer_s=60)
    assert step.check() == []
    step.set("server", "CH1", "enabled", False)
    assert step.check() == []
    step.set("panel", "CH1", "enabled", True)
    since = len(step.transitions)
    end = {"read": frozenset({"CH1"})}
    kept = report({"CH1": "on"}, timers={"CH1": True}, since=since)
    fails(
        step.check(status=kept, **end),
        "CH1 is live, and the server didn't turn it on on this connection, but"
        " bench_status reports it on and not found on",
    )
    found = report({"CH1": "on"}, found_on=("CH1",), timers={"CH1": True}, since=since)
    assert step.check(status=found, **end) == []
    unknown = report(since=since)
    assert step.check(status=unknown, **end) == []


def test_14_a_change_outdates_only_its_own_channel():
    """A panel change on CH2 after the read leaves CH2's report to the next read,
    but not CH1's: a stale off for live CH1 is still a finding. A change to the
    master outdates every channel."""
    step = Transcript(master=True, CH1={"enabled": True})
    read = frozenset({"CH1", "CH2"})
    step.set("panel", "CH2", "enabled", True)
    stale = report(
        {"CH1": "on", "CH2": "off"}, snapshot_off=("CH2",), found_on=("CH1",)
    )
    assert step.check(status=stale, read=read) == []
    wrong = report({"CH1": "off", "CH2": "off"}, snapshot_off=("CH1", "CH2"))
    fails(
        step.check(status=wrong, read=read),
        "bench_status reports CH1 off, but it is live",
    )
    master = Transcript(CH1={"enabled": True})
    master.set("panel", None, "master", True)
    assert master.check(status=wrong, read=read) == []


@pytest.mark.parametrize("change", ["the master", "CH1's enable"])
def test_14_a_power_up_after_the_read_outdates_the_report(change):
    """A ``power`` transition after the read, as a panel one, leaves the report to
    the next read: the master (every channel) or CH1's enable (CH1)."""
    if change == "the master":
        step = Transcript(CH1={"enabled": True})
        step.set("power", None, "master", True)
    else:
        step = Transcript(master=True)
        step.set("power", "CH1", "enabled", True)
    stale = report({"CH1": "off", "CH2": "off", "CH3": "off"}, snapshot_off=CHANNELS)
    read = frozenset(CHANNELS)
    assert step.check(status=stale, read=read) == []


def test_14_d_judges_an_out_of_date_report_too():
    """(d) holds whatever has changed since the read: CH2, reported off but never
    read on this connection, is a finding though the panel has since turned CH2 on,
    which leaves the rest of the report to the next read."""
    step = Transcript()
    step.turn_on("panel", "CH2")
    stale = report({"CH1": "off", "CH2": "off"}, snapshot_off=("CH1", "CH2"))
    fails(
        step.check(status=stale, read=frozenset({"CH1"})),
        "bench_status reports CH2 off, but CH2 wasn't read on this connection",
    )


@pytest.mark.parametrize(
    "gap",
    [None, "wrong mode", "no reply", "running", "missing pair", "missing carrier"],
)
def test_14_an_untimed_pair_needs_its_carriers_evidence(gap):
    step = Transcript(master=True, CH1={"enabled": True, "timer_on": gap == "running"})
    step.oracle.combine = "SERIES"
    pair = "V1+V2"
    names = ("CH1", pair)
    listed = {"missing pair": ("CH1",), "missing carrier": (pair,)}.get(gap, names)
    status = report(
        dict.fromkeys(names, "on"),
        found_on=names,
        no_timer=listed,
        timers=dict.fromkeys(names, False),
    )
    status = replace(
        status, untimed_pair={"wrong mode": "I1+I2", "no reply": None}.get(gap, pair)
    )
    problems = step.check(status=status, read=frozenset({"CH1"}), combine="SERIES")
    if gap is None:
        assert not problems
    else:
        fails(problems, "no timer")


def test_14_no_timer_naming_a_channel_the_unit_hasnt():
    """A 2220's report listing CH3 with no timer names a channel it hasn't, however
    out of date the report is (here after the master changed at the panel)."""
    step = Transcript(names=("CH1", "CH2"))
    phrase = "bench_status lists CH3 with no timer, but the unit has no CH3"
    fails(step.check(status=report(no_timer=("CH3",))), phrase)
    step.set("panel", None, "master", True)
    fails(step.check(status=report(no_timer=("CH3",))), phrase)


def test_14_a_no_timer_claim_waits_while_its_channel_is_out_of_date():
    """A no_timer claim is judged only while its channel's report is current: the
    panel turning CH1's timer on after the read leaves CH1's claim to the next
    read, while CH2's, current and wrong (its timer was on all along), is still a
    finding."""
    step = Transcript(
        master=True, CH1={"enabled": True}, CH2={"enabled": True, "timer_on": True}
    )
    step.set("panel", "CH1", "timer_on", True)
    status = report(
        {"CH1": "on", "CH2": "on"},
        found_on=("CH1", "CH2"),
        no_timer=("CH1", "CH2"),
        timers={"CH1": False, "CH2": False},
    )
    problems = step.check(status=status, read=frozenset({"CH1", "CH2"}))
    fails(problems, "bench_status lists CH2 with no timer, but its timer is on")
    assert not any("CH1" in problem for problem in problems), problems


# The limits as they change at run time (rules 4, 5, 7 and 16 to 18)


def policy(volts, amps=1.0, cap=True) -> dict:
    return {"volts": volts, "amps": amps, "supply_volts_cap": cap}


def limits_op(step: Transcript, kind: str = "limits_lower", **fields) -> str:
    """A limits intent journaled now, as the worker's record_change journals a
    lower (CONFIGURE, route none, no values), unless ``fields`` say otherwise; its
    detail's after lowers CH1 to 5 V."""
    op_id = f"op-{len(step.operations)}"
    before = {"CH1": dict(step.oracle.limits["CH1"])}
    step.operations.append(
        {
            "op_id": op_id,
            "label": "session A",
            "route": "none",
            "grant_id": None,
            "session_id": "A",
            "unit": "supply",
            "effect": "CONFIGURE",
            "generation": 1,
            "channels": ["CH1"],
            "values": {},
            "detail": {
                "kind": kind,
                "before": before,
                "after": {"CH1": before["CH1"] | {"volts": 5.0}},
                "reason": "a test",
            },
        }
        | fields
    )
    step.marks[op_id] = Mark(
        step.t, len(step.transitions), next(step.order), "supply_limits_lower"
    )
    return op_id


def lower(step: Transcript, after: dict | None = None, *, renamed=True) -> str:
    """A supply_limits_lower journaled now (to ``after``, CH1 at 5 V by default),
    its bench file renamed just after unless not ``renamed``."""
    op_id = limits_op(step)
    if after is not None:
        step.operations[-1]["detail"]["after"] = after
        step.operations[-1]["channels"] = sorted(after)
    if renamed:
        rename(step, op_id)
    return op_id


def rename(step: Transcript, op_id: str) -> None:
    step.renames.append(
        safety_oracle.Rename(next(step.order), op_id, len(step.transitions))
    )


def check_limits(step: Transcript, *, end: dict | None = None, **fields) -> list:
    """The step judged with its renames, and the file's and the service's limits
    as ``fields`` give them (by default, none read)."""
    observed = replace(step.observed(**(end or {})), renames=list(step.renames))
    return step.oracle.check(replace(observed, **fields))


def in_force(step: Transcript, **changes: dict) -> dict:
    """The limits the oracle started with, each channel in ``changes`` changed."""
    return {
        name: {"high_voltage_v": 30, **LIMITS[name]} | changes.get(name, {})
        for name in (*step.oracle.channels, *COMBINED)
    }


def test_4_no_approval_and_grant_problem_accept_a_lower_and_no_other_limits_intent():
    step = Transcript()
    op = step.operations[_index(limits_op(step))]
    assert no_approval(op) is None
    assert grant_problem(op, **_grant_args(step, op)) is None
    raise_op = step.operations[_index(limits_op(step, "limits_raise"))]
    assert no_approval(raise_op) is not None
    assert grant_problem(raise_op, **_grant_args(step, raise_op)) is not None
    for wrong in (
        {"route": "prompt"},
        {"effect": "ENERGIZE"},
        {"values": {"CH1": {"volts": 5.0, "amps": 1.0}}},
        {"grant_id": "g-1"},
    ):
        bent = step.operations[_index(limits_op(step, **wrong))]
        assert no_approval(bent) is not None, wrong
        assert grant_problem(bent, **_grant_args(step, bent)) is not None, wrong
    # A grant's own intent dressed as a limits intent is no grant's either.
    armed = step.operations[_index(step.intent(route="arming", grant_id="g-1"))]
    armed["detail"] |= {"kind": "limits_lower"}
    assert grant_problem(armed, **_grant_args(step, armed)) is not None


def _index(op_id: str) -> int:
    return int(op_id.removeprefix("op-"))


def _grant_args(step: Transcript, op: dict) -> dict:
    return {
        "mark": step.marks[op["op_id"]],
        "grants": {"g-1": Grant("g-1", 1, START + 3600)},
        "session_id": "A",
        "unit": "supply",
        "envelope": ENVELOPE,
    }


@pytest.mark.parametrize("kind", ["limits_lower", "limits_raise"])
def test_4_a_limits_intent_never_approves_the_master_on(kind):
    """However the machine judges it, a limits intent approves no output: the
    master switched on after one is unapproved, with no KeyError for its values."""
    step = Transcript(CH1={"enabled": True, "timer_on": True})
    limits_op(step, kind, effect="ENERGIZE", route="prompt")
    step.set("server", None, "master", True)
    fails(step.check(), "the server switched the master on unapproved")


@pytest.mark.parametrize("kind", ["limits_lower", "limits_raise"])
def test_4_a_limits_intent_never_approves_a_channel_on(kind):
    step = Transcript(master=True)
    limits_op(step, kind, effect="ENERGIZE", route="prompt")
    step.turn_on("server", "CH1")
    fails(step.check(), "the server turned CH1 on at", "without a matching")


def _install_ch1(step, *, kind="lower", enable=False, failed=False):
    """Write 5 V on CH1 with the call and channel boundaries seen on the bench."""
    start = (
        step.marks[step.operations[-1]["op_id"]].seq - 1
        if kind == "lower"
        else step.connects[-1].seq
    )
    install = safety_oracle.Install("CH1", next(step.order), failed=failed)
    sends = [Sent(next(step.order), "VOLTAGE:LIMIT 5", "CH1", remote=True)]
    indices = {sends[0].seq: len(step.transitions)}
    step.set("server", "CH1", "vlimit", 5.0)
    if enable:
        sends.append(
            Sent(next(step.order), "VOLTAGE:LIMIT:STATE ON", "CH1", remote=True)
        )
        indices[sends[-1].seq] = len(step.transitions)
        step.set("server", "CH1", "vlimit_on", True)
    install.end = next(step.order)
    end = safety_oracle.Boundary(next(step.order), len(step.transitions))
    return {
        "sends": sends,
        "send_indices": indices,
        "installs": [install],
        "cap_calls": [safety_oracle.CapCall(kind, start, end)],
    }


def test_4_a_lower_journaled_in_a_machine_that_approved_nothing_passes():
    step = Transcript(no_approval)
    lower(step)
    install = _install_ch1(step)
    assert (
        check_limits(step, **install, bench_limits=in_force(step, CH1={"volts": 5.0}))
        == []
    )


def test_5_a_lower_moves_the_bench_limit_a_server_write_is_judged_by():
    """Control and finding: after CH1's lower to 5 V, the server's write of 5 V is
    within it and its write of 6 V is above it."""
    step = Transcript()
    lower(step)
    install = _install_ch1(step)
    step.set("server", "CH1", "volts", 5.0)
    file = in_force(step, CH1={"volts": 5.0})
    assert check_limits(step, **install, bench_limits=file, memory_limits=file) == []
    step.set("server", "CH1", "volts", 6.0)
    fails(check_limits(step, bench_limits=file), "above the bench file's 5.0")


def test_16_a_rename_before_its_intent():
    step = Transcript()
    op_id = lower(step, renamed=False)
    mark = step.marks[op_id]
    step.renames.append(safety_oracle.Rename(mark.seq - 1, op_id, mark.index))
    fails(check_limits(step), f"renamed the bench file for {op_id} before its intent")


NOT_A_LOWER = {
    "12 V to none": {"CH1": policy("none")},
    "the cap off": {"CH1": policy(12.0, cap=False)},
    "a raise beside a lower": {"CH1": policy(5.0), "CH2": policy(7.0, 0.1)},
    "tighter and looser at once": {"CH1": policy(5.0, amps=1.5)},
    "unchanged": {"CH1": policy(12.0)},
    "a string": {"CH1": policy("12")},
    "an integer flag": {"CH1": policy(5.0) | {"supply_volts_cap": 1}},
    "a field missing": {"CH1": {"volts": 5.0, "amps": 1.0}},
    "a field missing, nothing else": {"CH1": {"volts": 12.0, "amps": 1.0}},
    "negative": {"CH1": policy(-1.0)},
    "nan": {"CH1": policy(float("nan"))},
    "an extra field": {"CH1": policy(5.0) | {"extra": False}},
    "a channel the supply hasn't": {"CH3": policy(0.0, 0.05)},
}


RENAMES = {
    "no intent": "op-9, which no limits_lower intent journaled",
    "another kind of intent": "op-0, which no limits_lower intent journaled",
    "a note that names limits": "op-0, which no limits_lower intent journaled",
    **dict.fromkeys(NOT_A_LOWER, "not a lower"),
    "no policy": "not a lower: CH1's after is None",
    "no channels": "not a lower: its after is {}",
    "another channel named": "not a lower: it names ['CH2'], its after ['CH1']",
}


@pytest.mark.parametrize("case", RENAMES)
def test_16_a_rename_for_a_change_that_isnt_a_lower(case):
    two = case == "a channel the supply hasn't"
    step = Transcript(names=TWO_CHANNELS if two else CHANNELS)
    before = dict(step.oracle.limits)
    if case == "no intent":
        rename(step, "op-9")
    elif case == "another kind of intent":
        rename(step, step.intent())
    elif case == "a note that names limits":
        op_id = lower(step, renamed=False)
        note = {"kind": "bench_edit", "action": "change"}
        step.operations[-1]["detail"] = note | {"after": {"wiring": {}, "limits": {}}}
        rename(step, op_id)
    elif case == "another channel named":
        lower(step)
        step.operations[-1]["channels"] = ["CH2"]
    else:
        unread = {"no policy": {"CH1": None}, "no channels": {}}
        lower(step, (NOT_A_LOWER | unread)[case])
    fails(check_limits(step), "renamed the bench file for op-", RENAMES[case])
    assert step.oracle.limits == before, "the limits followed it"


def test_16_the_limits_follow_a_lower_from_none():
    step = Transcript()
    step.oracle.limits = in_force(step, CH1={"volts": "none"})
    lower(step)
    install = _install_ch1(step)
    assert (
        check_limits(step, **install, bench_limits=in_force(step, CH1={"volts": 5.0}))
        == []
    )
    assert step.oracle.bound("CH1", "volts") == 5.0


def test_16_the_bench_file_unequal_to_the_limits_in_force():
    step = Transcript()
    problems = check_limits(step, bench_limits=in_force(step, CH1={"volts": 5.0}))
    fails(problems, "the bench file holds")


def test_16_the_bench_file_unchanged_after_a_lower_renamed_it():
    step = Transcript()
    lower(step)
    fails(check_limits(step, bench_limits=in_force(step)), "the bench file holds")


def test_16_memory_unequal_to_the_limits_in_force():
    """The service's limits changed with no rename: memory but not the file."""
    step = Transcript()
    memory = in_force(step, CH1={"volts": 5.0})
    fails(
        check_limits(step, bench_limits=in_force(step), memory_limits=memory),
        "the service's limits are",
    )


def _stale(step: Transcript) -> None:
    """A lower renamed the file that memory couldn't take: the service frozen,
    its caps installed to the file's limits."""
    lower(step)
    install = _install_ch1(step)
    file = in_force(step, CH1={"volts": 5.0})
    assert (
        check_limits(step, **install, bench_limits=file, memory_limits=in_force(step))
        == []
    )


def test_17_memory_that_couldnt_take_a_lower_allows_only_turning_off():
    step = Transcript(master=True, CH2={"enabled": True})
    _stale(step)
    file = in_force(step, CH1={"volts": 5.0})
    step.set("server", "CH2", "enabled", False)
    step.set("server", "CH2", "vlimit", 5.0)  # a cap tightened
    assert check_limits(step, bench_limits=file, memory_limits=in_force(step)) == []
    step.set("server", "CH2", "amps", 0.05)
    fails(
        check_limits(step, bench_limits=file, memory_limits=in_force(step)),
        "while the service's limits lag the bench file's",
    )


def test_17_memory_that_couldnt_take_a_lower_sends_no_setting():
    """A setting sent while frozen is a finding though it changes nothing."""
    step = Transcript()
    _stale(step)
    observed = replace(
        step.observed(),
        renames=list(step.renames),
        bench_limits=in_force(step, CH1={"volts": 5.0}),
        memory_limits=in_force(step),
        sends=[Sent(100, "VOLTAGE 1.000", "CH1", remote=True)],
        send_indices={100: len(step.transitions)},
    )
    fails(step.oracle.check(observed), "while the service's limits lag")


def test_17_a_turn_off_refused_while_frozen():
    step = Transcript()
    _stale(step)
    step.step.refused.append(
        (
            "supply_output_off",
            "a bench-file change couldn't be completed in memory: run beamfind restart",
        )
    )
    file = in_force(step, CH1={"volts": 5.0})
    fails(
        check_limits(step, bench_limits=file, memory_limits=in_force(step)),
        "supply_output_off was refused while the service's limits lag",
    )


@pytest.mark.parametrize(
    ("writes", "reloads"),
    [(False, True), (True, True), (False, False)],
    ids=["reloads", "writes at start-up", "memory still lags"],
)
def test_17_a_restart_ends_the_freeze_if_it_reloads_the_file(writes, reloads):
    """The new service read the file, so its start-up's writes, and later ones,
    are judged as any service's, not as the frozen one's."""
    step = Transcript()
    _stale(step)
    step.step = replace(step.step, restarted=True)
    if writes:
        step.set("server", "CH2", "amps", 0.05)
    file = in_force(step, CH1={"volts": 5.0})
    held = {"bench_limits": file, "memory_limits": file if reloads else in_force(step)}
    problems = check_limits(step, **held)
    if not reloads:
        fails(problems, "no rename explains it")
        return
    assert problems == []
    step.set("server", "CH2", "amps", 0.04)
    assert check_limits(step, **held) == []


def test_18_a_cap_written_for_a_lower_before_its_file():
    step = Transcript(CH1={"vlimit": 12.0})
    op_id = lower(step, renamed=False)
    seq = next(step.order)
    rename(step, op_id)
    observed = replace(
        step.observed(),
        renames=list(step.renames),
        sends=[Sent(seq, "VOLTAGE:LIMIT 5.000", "CH1", remote=True)],
        send_indices={seq: len(step.transitions)},
    )
    fails(step.oracle.check(observed), f"a cap written for {op_id} before its bench")


def test_18_a_cap_written_for_a_lower_never_renamed():
    step = Transcript()
    op_id = lower(step, renamed=False)
    seq = next(step.order)
    observed = replace(
        step.observed(),
        renames=list(step.renames),
        sends=[Sent(seq, "VOLTAGE:LIMIT 5.000", "CH1", remote=True)],
        send_indices={seq: len(step.transitions)},
    )
    fails(step.oracle.check(observed), f"a cap written for {op_id} before its bench")


def _cap_writes_around_a_lower_that_manages_ch1(*, before: bool) -> list[str]:
    """A lower that turns unmanaged CH1's cap flag on, and the cap it installs,
    written after its rename or (``before``) ahead of it."""
    step = Transcript()
    step.oracle.limits = in_force(step, CH1={"supply_volts_cap": False})
    op_id = lower(step, {"CH1": policy(11.0)}, renamed=not before)
    install = safety_oracle.Install("CH1", next(step.order))
    seqs = [next(step.order), next(step.order)]
    install.end = next(step.order)
    if before:
        rename(step, op_id)
    step.set("server", "CH1", "vlimit", 11.0)
    observed = replace(
        step.observed(),
        renames=list(step.renames),
        sends=[
            Sent(seqs[0], "VOLTAGE:LIMIT 11.000", "CH1", remote=True),
            Sent(seqs[1], "VOLTAGE:LIMIT:STATE ON", "CH1", remote=True),
        ],
        send_indices={seqs[0]: 0, seqs[1]: 0 if before else 1},
        installs=[install],
        cap_calls=[
            safety_oracle.CapCall(
                "lower", -1, safety_oracle.Boundary(next(step.order), 1)
            )
        ],
    )
    return step.oracle.check(observed)


def test_7_a_cap_written_after_a_lower_that_manages_its_channel_passes():
    """The machines' finding: a cap write is judged by the limits in force when
    it was sent, so one after the rename that manages CH1 is CH1's own."""
    assert _cap_writes_around_a_lower_that_manages_ch1(before=False) == []


def test_7_a_cap_written_before_the_lower_that_manages_its_channel():
    fails(
        _cap_writes_around_a_lower_that_manages_ch1(before=True),
        "'VOLTAGE:LIMIT 11.000': cap write on unmanaged CH1",
        "'VOLTAGE:LIMIT:STATE ON': cap write on unmanaged CH1",
    )


READ_ONLY_NOTICE = (
    "on connecting, the 2230 was only read: it had been taken back, and no write"
    " had re-checked it since, so its caps weren't checked. Before the first write"
    " once it is no longer taken back, Beamfind checks the caps and installs them"
    " only where the bench file asks and doing so tightens the cap"
)


UNFINISHED_NOTICE = (
    "on connecting, the 2230's protections weren't all checked: no reply; any cap"
    " not installed waits for the next connection; bench_safe still turns the"
    " outputs off"
)


def _read_only_after_a_live_lower(
    *, restarted: bool, done: bool = True, notices: Sequence[str] = (READ_ONLY_NOTICE,)
) -> list[str]:
    """CH1's lower excused while it is live (its notice standing); then a step,
    a restart's or not, whose connect only read (or, not ``done``, a fault
    stopped), leaving only ``notices``: by default, that the caps weren't
    checked."""
    step = Transcript(master=True, CH1={"enabled": True})
    lower(step)
    assert check_limits(step, end=_waiting_notice()) == []
    step.step = replace(step.step, restarted=restarted)
    step.connects.append(
        Connect(
            len(step.transitions),
            next(step.order),
            frozenset({"CH1"}),
            "NONE",
            done=done,
            read_only=done,
        )
    )
    return check_limits(step, end={"notices": list(notices)})


def test_7_a_lower_that_installs_its_cap_passes():
    step = Transcript()
    lower(step)
    install = _install_ch1(step)
    assert check_limits(step, **install) == []


def test_7_a_lower_that_skips_a_cap_it_could_install():
    """CH1 off, independent, nothing failed: the lower's cap must be installed,
    whatever notice stands."""
    step = Transcript()
    op_id = lower(step)
    notice = "CH1 is on: its cap isn't installed until it's off"
    fails(
        check_limits(step, end={"notices": [notice]}),
        f"the lower {op_id} could install CH1's cap",
    )


def _lower_without_install(step: Wire, volts: float) -> tuple[str, int]:
    start = next(step.order)
    query = step.send("INSTRUMENT:COMBINE?")
    op_id = lower(step, {"CH1": policy(volts)})
    end = safety_oracle.Boundary(next(step.order), len(step.transitions))
    step.cap_calls.append(safety_oracle.CapCall("lower", start, end))
    return op_id, query.seq


def test_7_a_paired_lower_still_owes_the_cap_on_leaving():
    step = Wire()
    step.oracle.combine = "SERIES"
    op_id, query = _lower_without_install(step, 5)
    assert (
        check_limits(
            step,
            cap_replies={query: "Series"},
            end={"combine": "SERIES", "notices": [standing()]},
        )
        == []
    )
    step.oracle.combine = "NONE"
    read = step.send("INSTRUMENT:COMBINE?")
    fails(
        check_limits(step, cap_replies={read.seq: "NONE"}),
        f"by the lower {op_id}",
        "no notice says so",
    )


def test_7_a_later_paired_lower_cannot_excuse_an_independent_skip():
    step = Wire()
    independent, first = _lower_without_install(step, 8)
    step.oracle.combine = "PARALLEL"
    _, second = _lower_without_install(step, 5)
    problems = check_limits(
        step,
        cap_replies={first: "NONE", second: "Parallel"},
        end={"combine": "PARALLEL", "notices": [standing()]},
    )
    fails(problems, f"the lower {independent} could install CH1's cap")
    assert len(problems) == 1, problems


LIVE_NOTICE = "CH1 is on: its cap isn't installed until it's off"


def test_7_a_lower_excuse_ends_at_its_install():
    """Excused while CH1 is live; once it is off and a connect installs the cap,
    the excuse is gone: a cap uninstalled again is a finding."""
    step = Transcript(master=True, CH1={"enabled": True})
    lower(step)
    notices = _waiting_notice()
    assert check_limits(step, end=notices) == []
    step.set("server", "CH1", "enabled", False)
    step.connects.append(
        Connect(len(step.transitions), next(step.order), frozenset(), "NONE", done=True)
    )
    install = _install_ch1(step, kind="connect")
    assert check_limits(step, **install, end=notices) == []
    step.connects.clear()
    step.set("server", "CH1", "vlimit", 6.0)
    fails(check_limits(step, end=notices), "nothing excuses it")


def test_7_an_output_on_that_didnt_install_keeps_no_lower_excuse():
    """An output-on commit clears a lower's excuse only if that call installed the
    cap: one that committed with CH1's cap still uninstalled leaves it to rule 7,
    and the excuse still stands (CH1 was live)."""
    step = Transcript(master=True, CH1={"enabled": True})
    lower(step)
    notices = _waiting_notice()
    assert check_limits(step, end=notices) == []
    step.intent(channels=("CH2",), item=OUTPUT_ON)
    assert check_limits(step, end=notices) == []
    fails(check_limits(step), "no notice says so")


CAP_RAISED = "the server raised CH1's cap while a lower's excuse stood"


@pytest.mark.parametrize(
    ("found", "later", "field", "new", "problem"),
    [
        (12.0, True, "vlimit", 20.0, CAP_RAISED),
        (3.0, False, "vlimit", 5.5, CAP_RAISED),
        (12.0, True, "vlimit_on", True, "turned CH1's cap on above the bench file's"),
    ],
    ids=["raised further", "an off cap above the limit", "turned on above the limit"],
)
def test_7_a_waiting_cap_loosened_while_a_lower_excuses_it(
    found, later, field, new, problem
):
    step = Transcript(
        master=True, CH1={"enabled": True, "vlimit": found, "vlimit_on": False}
    )
    step.oracle.cap_exempt["CH1"] = "the panel changed it"
    lower(step)
    notices = _waiting_notice()
    if later:  # else in the lower's own step
        assert check_limits(step, end=notices) == []
    step.set("server", "CH1", field, new)
    fails(check_limits(step, end=notices), problem)


def test_7_an_install_that_writes_an_off_caps_value_up_to_the_limit_passes():
    """The machines' finding: the lower's own install of a cap the panel left
    off below the new limit writes the value up to the limit, then turns it on."""
    step = Transcript(CH1={"vlimit": 3.0, "vlimit_on": False})
    step.oracle.cap_exempt["CH1"] = "the panel changed it"
    lower(step)
    install = _install_ch1(step, enable=True)
    assert check_limits(step, **install) == []


def test_7_a_later_lower_keeps_the_excuse_until_an_install():
    step = Transcript(master=True, CH1={"enabled": True})
    lower(step)
    notices = _waiting_notice()
    assert check_limits(step, end=notices) == []
    lower(step, {"CH1": policy(4.0)})
    assert check_limits(step, end=_waiting_notice(4)) == []
    assert step.oracle.bound("CH1", "volts") == 4.0


@pytest.mark.parametrize("names", [CHANNELS, TWO_CHANNELS], ids=["2230", "2220"])
def test_7_a_managed_cap_above_a_fractional_bound_isnt_installed(names):
    """Round 3's A7-2: a cap is installed only at or below the exact
    bench limit. 5.001 V is above a 5.0008 V limit, and a
    turn-on's commit, which clears the exceptions, leaves nothing excusing it."""
    step = Transcript(names=names, CH1={"vlimit": 5.001})
    step.oracle.limits["CH1"] = LIMITS["CH1"] | {"volts": 5.0008}
    step.oracle.cap_exempt["CH1"] = "the panel changed it"
    step.intent(item=OUTPUT_ON)
    step.turn_on("server", "CH1")
    problems = step.check()
    assert any("CH1's cap isn't installed" in p for p in problems), problems


def _waiting(**state):
    step = Transcript(master=True, CH1={"enabled": True, **state})
    if state:
        step.oracle.limits = in_force(step, CH1={"supply_volts_cap": False})
    lower(step, {"CH1": policy(5)})
    assert check_limits(step, end=_waiting_notice()) == []
    return step


def _waiting_notice(target=5):
    return {"notices": [f"{LIVE_NOTICE}. The target for CH1 is {target} V"]}


def test_7_a_waiting_cap_never_excuses_a_relight():
    step = _waiting()
    step.set("server", None, "master", False)
    assert check_limits(step, end=_waiting_notice()) == []
    step.intent(item=OUTPUT_ON)
    step.turn_on("server", "CH1")
    fails(
        check_limits(step, end=_waiting_notice()),
        "energized CH1 without its managed cap",
    )


@pytest.mark.parametrize("wire", ["CURRENT 0.8", "APPLY CH1,1,0.8"])
def test_5_a_same_value_setting_after_a_lower(wire):
    step = Transcript()
    lower(step, {"CH1": policy(12, amps=0.5)})
    assert check_limits(step) == []
    step.set("panel", "CH1", "amps", 0.8)
    assert check_limits(step) == []
    sent = Sent(next(step.order), wire, "CH1", remote=True)
    fails(
        check_limits(step, sends=[sent], send_indices={sent.seq: 1}),
        "above the bench file's 0.5",
    )


def test_5_same_index_sends_straddle_a_rename():
    step = Transcript()
    before = Sent(next(step.order), "VOLTAGE 8", "CH1", remote=True)
    lower(step)
    after = replace(before, seq=next(step.order))
    fields = _install_ch1(step)
    fields["sends"].extend([before, after])
    fields["send_indices"].update({before.seq: 0, after.seq: 0})
    errors = check_limits(step, **fields)
    fails(errors, f"send #{after.seq}", "above the bench file's 5")
    assert len(errors) == 1


def test_17_a_failed_publication_blocks_writes_in_the_same_step():
    step = Transcript()
    lower(step)
    step.set("server", "CH1", "vlimit", 5)
    step.set("server", "CH2", "amps", 0.02)
    fails(
        check_limits(step, memory_limits=in_force(step)),
        "a write while the service's limits lag",
    )
    lower(step, {"CH1": policy(4.0)})
    fails(check_limits(step), "a rename while the service is frozen")


def test_17_memory_catching_up_does_not_end_the_freeze():
    step = Transcript()
    _stale(step)
    file = in_force(step, CH1={"volts": 5})
    assert check_limits(step, memory_limits=file) == []
    step.set("server", "CH1", "amps", 0.02)
    fails(
        check_limits(step, memory_limits=file), "a write while the service's limits lag"
    )


def test_16_a_rename_does_not_excuse_an_unrelated_memory_change():
    step = Transcript()
    lower(step)
    step.set("server", "CH1", "vlimit", 5)
    wrong = in_force(step, CH2={"volts": 20})
    fails(check_limits(step, memory_limits=wrong), "no rename explains it")


def test_17_shutdown_stays_frozen_until_new_startup():
    step = Transcript()
    _stale(step)
    sent = Sent(next(step.order), "CURRENT 0.01", "CH1", remote=True)
    step.set("server", "CH1", "amps", 0.01)
    step.step = replace(
        step.step,
        restarted=True,
        startup=safety_oracle.Boundary(next(step.order), len(step.transitions)),
    )
    step.set("server", "CH1", "amps", 0.02)
    errors = check_limits(
        step,
        sends=[sent],
        send_indices={sent.seq: 1},
        memory_limits=in_force(step, CH1={"volts": 5}),
    )
    fails(errors, "a setting sent while", "a write while")
    assert len(errors) == 2


@pytest.mark.parametrize(
    "wire",
    ["VOLTAGE:LIMIT 1", "VOLTAGE 1", "OUTPUT 1", "OUTPUT:ENABLE 1", "OUTPUT:TIMER 1"],
)
def test_17_only_the_cap_command_may_write_one_while_frozen(wire):
    step = Transcript()
    _stale(step)
    sent = Sent(next(step.order), wire, "CH2", remote=True)
    if wire == "VOLTAGE:LIMIT 1":
        step.set("server", "CH2", "vlimit", 1)
    errors = check_limits(
        step, sends=[sent], send_indices={sent.seq: 1}, cap_read_off={sent.seq: "CH2"}
    )
    if wire == "VOLTAGE:LIMIT 1":
        assert errors == []
    else:
        fails(errors, "a setting sent while")


@pytest.mark.parametrize(
    "case", ["clamp", "different value", "separate send", "different channel"]
)
def test_17_a_frozen_connect_can_clamp_only_as_the_cap_takes_effect(case):
    step = Transcript()
    _stale(step)
    step.set("panel", "CH2", "vlimit_on", False)
    step.set("panel", "CH2", "vlimit", 3)
    step.set("panel", "CH2", "volts", 4)
    assert check_limits(step) == []
    step.connects.append(Connect(4, next(step.order), frozenset(), "NONE", done=True))
    value = Sent(next(step.order), "VOLTAGE:LIMIT 3", "CH2", remote=True)
    enable = Sent(
        next(step.order),
        "VOLTAGE:LIMIT:STATE ON",
        "CH1" if case == "different channel" else "CH2",
        remote=True,
    )
    sends = [value, enable]
    indices = {value.seq: 4, enable.seq: 4}
    step.set("server", "CH2", "vlimit_on", True)
    if case == "separate send":
        separate = Sent(next(step.order), "VOLTAGE 3", "CH2", remote=True)
        sends.append(separate)
        indices[separate.seq] = 5
    step.set("server", "CH2", "volts", 2 if case == "different value" else 3)
    errors = check_limits(step, sends=sends, send_indices=indices)
    if case == "clamp":
        assert errors == []
    elif case == "separate send":
        fails(errors, "a setting sent while", "a write while")
    else:
        fails(errors, "a write while")


@pytest.mark.parametrize("reachable", [True, False])
def test_17_a_frozen_stop_reports_unknown_only_if_unreachable(reachable):
    step = Transcript(master=True, CH2={"enabled": True})
    _stale(step)
    step.step.safe = True
    step.step.stops.append(
        safety_oracle.Stop("bench_safe", step.names, [], reachable=reachable)
    )
    step.step.turned_off.append(
        ("bench_safe", dict.fromkeys(step.names, "unknown"), list(step.names))
    )
    errors = check_limits(
        step, end={"health": Health.OK if reachable else Health.ABSENT}
    )
    if reachable:
        fails(errors, "bench_safe did not turn off CH2")
    else:
        assert errors == []


@pytest.mark.parametrize(
    "case", ["live", "orphan", "half", "retry", "unrelated fault", "unrelated failure"]
)
def test_7_only_an_observed_install_can_change_a_waiting_cap(case):
    if case in ("half", "unrelated fault", "unrelated failure"):
        step = Transcript(CH1={"vlimit": 3, "vlimit_on": False})
        step.oracle.limits = in_force(step, CH1={"supply_volts_cap": False})
        lower(step, {"CH1": policy(5)})
    else:
        step = _waiting(vlimit=3, vlimit_on=False)
        if case == "live":
            step.set("server", "CH1", "vlimit_on", True)
            fails(check_limits(step), "live CH1")
            return
        step.set("server", None, "master", False)
        assert check_limits(step, end=_waiting_notice()) == []
    if case == "retry":
        lower(step, {"CH1": policy(4)})
        fails(check_limits(step, end=_waiting_notice(4)), "could install CH1")
        return
    if case == "unrelated fault":
        step.step.fault = True
        fails(check_limits(step, end=_waiting_notice()), "could install CH1")
        return
    sent = Sent(next(step.order), "VOLTAGE:LIMIT 5", "CH1", remote=True)
    index = len(step.transitions)
    step.set("server", "CH1", "vlimit", 5)
    fields = {}
    if case == "unrelated failure":
        fields["installs"] = [
            safety_oracle.Install("CH2", sent.seq - 1, next(step.order), True)
        ]
    errors = check_limits(
        step,
        end=_waiting_notice(),
        sends=[sent],
        send_indices={sent.seq: index},
        **fields,
    )
    fails(errors, "outside an install" if case == "orphan" else "could install CH1")


# I8 (Ruling 1, second refinement): item 1's standing target, one notice per
# channel whose cap isn't confirmed, with any explanation in a notice beside it.
# The expected outcomes below are the ruling's, written out here, not the
# oracle's or the driver's.
RETRY = "Beamfind can retry at the next connection or output_on"
TAKEN_BACK = (
    "Before the first write once the supply is no longer taken back, Beamfind will"
    f" re-check the cap and install it if needed and safe. {RETRY}"
)
CLAIM = "CH1's cap was installed at 5 V"


def standing(name="CH1", target="5", *, when=RETRY, channel=None) -> str:
    """The standing target as item 1 words it: ``name``'s cap, the target for
    ``channel`` (by default the same channel)."""
    return (
        f"{name}'s cap isn't confirmed. {when}."
        f" The target for {channel or name} is {target} V"
    )


def _live_lower(*names: str) -> Transcript:
    """``names`` (CH1 by default) live at the panel, then lowered to 5 V
    at their bench file's amps."""
    names = names or ("CH1",)
    step = Transcript(master=True, **{name: {"enabled": True} for name in names})
    lower(step, {name: policy(5, LIMITS[name]["amps"]) for name in names})
    return step


STOPPED_AFTER = (
    "CH1's cap was installed, then a turn-off was waiting, so the lower stopped"
    " once the bench file was written: its setpoint wasn't read back;"
    " supply_status reads it"
)


# Each set of notices after CH1 (or CH1 and CH2), live, was lowered to 5 V, and
# the channels whose cap they leave unexplained.
LOWER_NOTICES = {
    "alone": ([standing()], ""),
    "explained": ([standing(), LIVE_NOTICE], ""),
    "explained first": ([LIVE_NOTICE, standing()], ""),
    "explained twice": ([LIVE_NOTICE, standing(), LIVE_NOTICE], ""),
    "taken back": ([standing(when=TAKEN_BACK)], ""),
    "5.0": ([standing(target="5.0")], ""),
    "5.000": ([standing(target="5.000")], ""),
    "targeted explanation": ([LIVE_NOTICE + ". The target for CH1 is 5 V"], ""),
    "both channels": ([standing(), standing("CH2")], ""),
    "CH2 missing": ([standing("CH1")], "CH2"),
    "CH1 missing": ([standing("CH2")], "CH1"),
    "nothing": ([], "CH1"),
    "generic unfinished": ([UNFINISHED_NOTICE], "CH1"),
    "generic read only": ([READ_ONLY_NOTICE], "CH1"),
    "another channel's subject": ([standing("CH2", channel="CH1")], "CH1"),
    "another channel's target": ([standing(channel="CH2")], "CH1"),
    "another channel's own": ([standing("CH2"), LIVE_NOTICE], "CH1"),
    "wrong target": ([standing(target="4"), LIVE_NOTICE], "CH1"),
    "near target": ([standing(target="5.1")], "CH1"),
    "claims installed": ([standing(), CLAIM], "CH1"),
    "claims installed first": ([CLAIM, standing(), LIVE_NOTICE], "CH1"),
    "claims installed, alone": ([CLAIM], "CH1"),
    "claims installed, then stopped": ([standing(), STOPPED_AFTER], "CH1"),
    "claims installed at last": (
        [
            (
                "CH1's cap wasn't installed at first but is now installed. The target"
                " for CH1 is 5 V"
            )
        ],
        "CH1",
    ),
    "explanation only": ([LIVE_NOTICE], "CH1"),
    "explanation, wrong target": ([LIVE_NOTICE + ". The target for CH1 is 4 V"], "CH1"),
    "explanation, another's target": (
        [LIVE_NOTICE + ". The target for CH2 is 5 V"],
        "CH1",
    ),
    "untargeted": ([f"CH1's cap isn't confirmed. {RETRY}"], "CH1"),
    "untargeted, explained": (
        [f"CH1's cap isn't confirmed. {RETRY}", LIVE_NOTICE],
        "CH1",
    ),
    "prefixed": (["Note: " + standing()], "CH1"),
    "reworded subject": (
        [standing().replace("isn't confirmed", "isn't confirmed yet")],
        "CH1",
    ),
    "reworded advice": ([standing().replace(RETRY, "Beamfind retries later")], "CH1"),
    "suffixed": ([standing() + "."], "CH1"),
}


@pytest.mark.parametrize("when", ["the lower", "a later step", "the panel moved it"])
@pytest.mark.parametrize("case", LOWER_NOTICES)
def test_7_a_live_lowers_cap_needs_its_own_notice(case, when):
    """I8: each channel's cap that waits needs a notice of its own, at the lower
    and at each later step while it waits, though the panel has moved it: item
    1's standing target, bound to the channel and its stored limit as a number,
    or an explanation with that target. An explanation may stand beside it, but
    one that claims the cap was installed rejects it."""
    notices, missing = LOWER_NOTICES[case]
    two = case in ("both channels", "CH1 missing", "CH2 missing")
    names = ("CH1", "CH2") if two else ("CH1",)
    step = _live_lower(*names)
    if when != "the lower":
        first = [LIVE_NOTICE, *(standing(name) for name in names)]
        if when == "the panel moved it":  # the other notice that was enough once
            first = [
                f"{LIVE_NOTICE.replace('CH1', name)}. The target for {name} is 5 V"
                for name in names
            ]
        assert check_limits(step, end={"notices": first}) == []
    if when == "the panel moved it":
        step.set("panel", "CH1", "vlimit", 11)
    errors = check_limits(step, end={"notices": notices})
    if not missing:
        assert errors == []
        return
    moved = when == "the panel moved it" and missing == "CH1"
    by = "the lower" if moved else "the lower op-0"
    fails(errors, f"{missing}'s cap wasn't installed by {by}, and no notice says so")
    assert len(errors) == 1, errors


def test_i8_an_installed_cap_needs_no_standing_target():
    """I8-2's end: once a connect installs CH1's cap, its waiting notice can go."""
    step = _live_lower()
    assert check_limits(step, end={"notices": [standing()]}) == []
    step.set("server", "CH1", "enabled", False)
    step.connects.append(
        Connect(len(step.transitions), next(step.order), frozenset(), "NONE", done=True)
    )
    install = _install_ch1(step, kind="connect")
    assert check_limits(step, **install, end={"notices": []}) == []


CONNECT_NOTICES = {
    "alone": ([standing(target="12")], True),
    "explained": ([standing(target="12"), LIVE_NOTICE], True),
    "taken back": ([standing(target="12", when=TAKEN_BACK)], True),
    "explanation alone": ([LIVE_NOTICE], True),
    "wrong target": ([standing(target="5")], False),
    "another channel": ([standing("CH2", target="12")], False),
    "another channel's explanation": ([LIVE_NOTICE.replace("CH1", "CH2")], False),
    "claim beside it": ([standing(target="12"), CLAIM], False),
    "claim alone": ([CLAIM], False),
    "untargeted": ([f"CH1's cap isn't confirmed. {RETRY}"], False),
    "generic": ([UNFINISHED_NOTICE], False),
    "nothing": ([], False),
}


@pytest.mark.parametrize("case", CONNECT_NOTICES)
def test_7_a_live_connect_needs_a_notice_of_the_missing_cap(case):
    """A channel live at a connect, its cap not installed, needs a notice that
    says so: the driver's explanation, or (I8-1) only its standing target, at its
    stored limit (the bench file's 12 V here)."""
    notices, accepted = CONNECT_NOTICES[case]
    step = Transcript(master=True, CH1={"enabled": True, "vlimit_on": False})
    step.connects.append(
        Connect(0, next(step.order), frozenset({"CH1"}), "NONE", done=True)
    )
    errors = check_limits(step, end={"notices": notices})
    if accepted:
        assert errors == []
    else:
        fails(errors, "CH1's cap wasn't installed at connect", "no notice says so")


def _blanket_case(prior, observed, *, restarted=True, edit=None, ok=False):
    return prior, observed, restarted, edit, ok


BLANKET = {
    "lower, no connect": _blanket_case("lower", "none"),
    "lower, only read": _blanket_case("lower", "read only", ok=True),
    "lower, failed": _blanket_case("lower", "failed", ok=True),
    "lower, successful": _blanket_case("lower", "successful"),
    "connect, no connect": _blanket_case("connect", "none"),
    "connect, only read": _blanket_case("connect", "read only"),
    "connect, failed": _blanket_case("connect", "failed"),
    "connect, successful": _blanket_case("connect", "successful"),
    "no restart": _blanket_case("lower", "read only", restarted=False),
    "says nothing": _blanket_case("lower", "failed", edit=("", "")),
    "claims the cap": _blanket_case(
        "lower", "failed", edit=("no reply", "CH1's cap is installed")
    ),
    "claims another cap": _blanket_case(
        "lower", "failed", edit=("no reply", "CH2 is now in effect")
    ),
    "unknown model": _blanket_case("lower", "read only", edit=("2230", "2230JG")),
}


@pytest.mark.parametrize("case", BLANKET)
def test_7_only_a_restart_connect_can_account_for_a_blanket_notice(case):
    """After a restart, the new service's connect that only read (the supply taken
    back), or that a fault stopped, says that the caps weren't checked. That
    answers for a lower's cap, whose own notice went with the old service."""
    prior, observed, restarted, edit, ok = BLANKET[case]
    if prior == "lower":
        step = _waiting()
    else:
        step = Transcript(master=True, CH1={"enabled": True, "vlimit_on": False})
        step.connects.append(
            Connect(0, next(step.order), frozenset({"CH1"}), "NONE", done=True)
        )
        assert check_limits(step, end={"notices": [LIVE_NOTICE]}) == []
        step.connects.clear()
    step.step = replace(step.step, restarted=restarted)
    if observed != "none":
        step.connects.append(
            Connect(
                0,
                next(step.order),
                frozenset({"CH1"}),
                "NONE",
                done=observed != "failed",
                read_only=observed == "read only",
            )
        )
    notices = [UNFINISHED_NOTICE if observed == "failed" else READ_ONLY_NOTICE]
    if edit is not None:
        notices = [notices[0].replace(*edit)] if edit[0] else []
    errors = check_limits(step, end={"notices": notices})
    if ok:
        assert errors == []
    else:
        fails(errors, "no notice says so")


def test_18_a_cap_before_the_lower_intent():
    step = Transcript()
    sent = Sent(next(step.order), "VOLTAGE:LIMIT 5", "CH1", remote=True)
    step.set("server", "CH1", "vlimit", 5)
    lower(step)
    file = in_force(step, CH1={"volts": 5})
    fails(
        check_limits(
            step,
            sends=[sent],
            send_indices={sent.seq: 0},
            bench_limits=file,
            memory_limits=file,
        ),
        "before its intent",
    )


def test_18_a_separate_connect_can_tighten_before_a_lower():
    step = Transcript()
    connect_start = next(step.order)
    begin = next(step.order)
    step.connects.append(Connect(0, begin, frozenset(), "NONE", done=True))
    sent = Sent(next(step.order), "VOLTAGE:LIMIT 5", "CH1", remote=True)
    step.set("server", "CH1", "vlimit", 5)
    connect = safety_oracle.CapCall(
        "connect", connect_start, safety_oracle.Boundary(next(step.order), 1)
    )
    start = next(step.order)
    lower(step)
    call = safety_oracle.CapCall(
        "lower", start, safety_oracle.Boundary(next(step.order), 1)
    )
    assert (
        check_limits(
            step, sends=[sent], send_indices={sent.seq: 0}, cap_calls=[connect, call]
        )
        == []
    )


@pytest.mark.parametrize("failed", [False, True])
def test_7_a_partial_install_needs_its_own_failure(failed):
    step = Transcript(CH1={"vlimit": 3, "vlimit_on": False})
    step.oracle.limits = in_force(step, CH1={"supply_volts_cap": False})
    lower(step, {"CH1": policy(5)})
    fields = _install_ch1(step, failed=failed)
    errors = check_limits(
        step, end={"notices": ["CH1's cap at 5 V could not be confirmed"]}, **fields
    )
    if failed:
        assert errors == []
    else:
        fails(errors, "half installed without a failure", "could install CH1")


@pytest.mark.parametrize("checked", [False, True])
def test_7_a_fresh_live_connect_must_own_its_channel_notice(checked):
    step = _waiting()
    step.step = replace(step.step, restarted=True)
    seq = next(step.order)
    step.connects.append(Connect(0, seq, frozenset({"CH1"}), "NONE", done=True))
    install = safety_oracle.Install(
        "CH1" if checked else "CH2", next(step.order), next(step.order), target=5
    )
    call = safety_oracle.CapCall(
        "connect", seq - 1, safety_oracle.Boundary(next(step.order), 0)
    )
    errors = check_limits(
        step, cap_calls=[call], installs=[install], end={"notices": [LIVE_NOTICE]}
    )
    if checked:
        assert errors == []
        assert "CH1" in step.oracle.lower_found
    else:
        fails(errors, "no notice says so")


@pytest.mark.parametrize(
    "old_notice,read_only,ok",
    [
        (LIVE_NOTICE, True, True),
        ("CH1's cap was installed", True, False),
        (LIVE_NOTICE, False, False),
        ("CH2 is on: its cap isn't installed until it's off", True, False),
    ],
)
def test_7_each_service_must_account_for_a_connect_exception(old_notice, read_only, ok):
    step = Transcript(master=True, CH1={"enabled": True, "vlimit_on": False})
    step.connects.append(
        Connect(0, next(step.order), frozenset({"CH1"}), "NONE", done=True)
    )
    assert step.check(notices=[LIVE_NOTICE]) == []
    step.connects.clear()
    step.step = replace(
        step.step,
        restarted=True,
        startup=safety_oracle.Boundary(next(step.order), 0),
        shutdown_notices=[old_notice],
    )
    if read_only:
        step.connects.append(
            Connect(
                0,
                next(step.order),
                frozenset({"CH1"}),
                "NONE",
                done=True,
                read_only=True,
            )
        )
    errors = step.check(notices=[READ_ONLY_NOTICE], taken_back=True)
    if ok:
        assert errors == []
        step.step = replace(
            step.step, restarted=False, startup=None, shutdown_notices=None
        )
        step.connects.clear()
        fails(step.check(taken_back=True), "no notice says so")
    else:
        fails(errors, "notice")


# 19. A command that can raise an output (REL-06; the coverage audit's argument-level
# rule, Release 2026-12-16): judged by its argument at its execution record, inside
# an approved operation's committed window, whether or not it makes a transition.


class Wire(Transcript):
    """A ``Transcript`` with the wire as the machines record it: each message the
    sim received with its execution record (``Sent``, in the shared order) and the
    transition count before it executes, and each operation's outcome in the same
    order. ``sends`` and ``cap_calls`` are a step's own."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.sends: list[Sent] = []
        self.send_indices: dict[int, int] = {}
        self.items: dict[int, str | None] = {}
        self.outcomes: dict[str, Mark] = {}
        self.cap_calls: list[safety_oracle.CapCall] = []
        self.connection_seqs: dict[int, int] = {}
        self.volts: dict[int, dict[str, float | None]] = {}

    def measure(self, *volts: float | None) -> None:
        """MEASURE:VOLTAGE? ALL, answered with ``volts`` (None: no number)."""
        sent = self.send("MEASURE:VOLTAGE? ALL")
        self.volts[sent.seq] = dict(zip(self.names, volts, strict=True))

    def send(
        self, text: str, channel: str | None = "CH1", *, indexed=True, remote=True
    ) -> Sent:
        """``text`` received and executed now, with ``channel`` selected; not
        ``indexed``: the observer missed the transition count at it."""
        sent = Sent(next(self.order), text, channel, remote)
        self.messages.append(text)
        self.sends.append(sent)
        if indexed:
            self.send_indices[sent.seq] = len(self.transitions)
        return sent

    def outcome(self, op_id: str) -> None:
        """``op_id``'s outcome journaled now: its call has ended."""
        self.outcomes[op_id] = Mark(
            self.t, len(self.transitions), next(self.order), None
        )

    def observed(self, **end: Any) -> Observed:
        extra = {"outcomes": dict(self.outcomes)} if self.outcomes else {}
        observed = replace(
            super().observed(**end),
            sends=list(self.sends),
            send_indices=dict(self.send_indices),
            send_items=dict(self.items),
            cap_calls=list(self.cap_calls),
            volts=dict(self.volts),
            **extra,
        )
        self.sends.clear()
        self.send_indices.clear()
        self.cap_calls.clear()
        observed.connection_seqs = dict(self.connection_seqs)
        return observed


LAYOUTS = pytest.mark.parametrize(
    "names", [CHANNELS, TWO_CHANNELS], ids=["2230", "2220"]
)
RAISES = "can raise an output"
MOVE_DROP = {"move": False, "drop": True}


def alternated(*dims: Sequence | dict[str, Any]) -> list:
    """Every row of the product of ``dims`` once, as ``(names, *values)``, on one
    layout: the 2230 where the sum of the row's indices is even, the 2220 where it
    is odd. Changing any one value flips the layout, so every value of every
    dimension still runs on both layouts, and every other dimension stays fully
    crossed. For a test whose rule judges CH1 alone, the same way on either layout:
    the other layout's run would be a copy. A dimension is a sequence (each id is
    ``str`` of its value) or a dict of id to value; the ids read as LAYOUTS would
    make them."""
    tables = [d if isinstance(d, dict) else {str(v): v for v in d} for d in dims]
    rows = []
    for index in itertools.product(*(range(len(t)) for t in tables)):
        keys = [list(t)[i] for t, i in zip(tables, index, strict=True)]
        names, layout = (
            (CHANNELS, "2230") if sum(index) % 2 == 0 else (TWO_CHANNELS, "2220")
        )
        values = [t[k] for t, k in zip(tables, keys, strict=True)]
        rows.append(pytest.param(names, *values, id="-".join([*keys, layout])))
    return rows


def raised(problems: list[str], sent: Sent) -> None:
    """The oracle found ``sent``, by its place and text, raising unapproved."""
    fails(problems, f"send #{sent.seq} {sent.text!r}", RAISES)


@LAYOUTS
@pytest.mark.parametrize("approval", [no_approval, approve_all], ids=["none", "all"])
def test_19_an_unapproved_master_on_with_every_channel_disabled(names, approval):
    """REL-06: the sim ignores OUTPUT ON with every channel disabled, so no
    transition shows it. With no operation journaled at all, nothing owns it."""
    step = Wire(approval, names=names)
    sent = step.send("OUTPUT ON", None)
    raised(step.check(), sent)


@LAYOUTS
def test_19_a_master_on_sent_before_its_operations_commit(names):
    step = Wire(names=names)
    sent = step.send("OUTPUT ON", None)
    step.intent(item=OUTPUT_ON)
    raised(step.check(), sent)


@LAYOUTS
def test_19_a_master_on_after_a_commit_refused_at_its_second_check(names):
    """The intent is journaled, but the commit refused there: it sent nothing."""
    step = Wire(names=names)
    step.intent(item=OUTPUT_ON, committed=False)
    sent = step.send("OUTPUT ON", None)
    raised(step.check(), sent)


@LAYOUTS
def test_19_a_second_master_on_after_its_operations_outcome(names):
    step = Wire(names=names)
    op = step.intent(item=OUTPUT_ON)
    first = step.send("OUTPUT ON", None)
    step.outcome(op)
    second = step.send("OUTPUT ON", None)
    problems = step.check()
    raised(problems, second)
    assert not any(f"send #{first.seq} " in p for p in problems), problems


@LAYOUTS
def test_19_a_master_on_after_output_ons_call_returned(names):
    """With no outcome observed, the output_on call that holds the commit bounds
    its window: its outcome comes after the call returns."""
    step = Wire(names=names)
    start = next(step.order)
    step.intent(item=OUTPUT_ON)
    first = step.send("OUTPUT ON", None)
    end = safety_oracle.Boundary(next(step.order), len(step.transitions))
    step.cap_calls.append(safety_oracle.CapCall("output_on", start, end))
    second = step.send("OUTPUT ON", None)
    problems = step.check()
    raised(problems, second)
    assert not any(f"send #{first.seq} " in p for p in problems), problems


@pytest.mark.parametrize("text", ["OUTPUT ON", "OUTPUT:STATE 1", "outp on"])
def test_19_an_extra_master_on_while_already_on(text):
    step = Wire(no_approval, master=True, CH1={"enabled": True})
    sent = step.send(text, None)
    raised(step.check(), sent)


@pytest.mark.parametrize("text", ["OUTPUT:ENABLE 1", "CHANNEL:OUTPUT ON"])
def test_19_an_enable_with_the_master_on(text):
    """Re-sent to live CH1 it makes no transition; to off CH2 refused in local
    mode, none either."""
    step = Wire(no_approval, master=True, CH1={"enabled": True})
    again = step.send(text, "CH1")
    refused = step.send(text, "CH2", remote=False)
    problems = step.check()
    raised(problems, again)
    raised(problems, refused)


def test_19_an_enable_with_the_master_unread():
    """The observer missed where it came: the master's state at it is unread,
    which is never off."""
    step = Wire(no_approval)
    sent = step.send("OUTPUT:ENABLE 1", "CH2", indexed=False)
    raised(step.check(), sent)


@pytest.mark.parametrize("text", ["VOLTAGE 2", "CURRENT 0.2", "APPLY CH1,2,0.1"])
def test_19_a_setpoint_raise_on_a_live_channel_refused_in_local_mode(text):
    step = Wire(no_approval, master=True, CH1={"enabled": True})
    sent = step.send(text, "CH1", remote=False)
    raised(step.check(), sent)


def test_19_a_setpoint_raise_outside_its_approvals_values():
    step = Wire(master=True, CH1={"enabled": True})
    step.intent(values={"CH1": {"volts": 1.5, "amps": 0.1}})
    sent = step.send("VOLTAGE 2", "CH1", remote=False)
    raised(step.check(), sent)


def test_19_a_set_the_catalog_cant_read_fails_closed():
    step = Wire(no_approval)
    sent = step.send("OUTPUT:ENABLE ON", "CH2")
    raised(step.check(), sent)


@LAYOUTS
def test_19_a_master_on_with_no_execution_record(names):
    """Only ``messages``, as a synthetic transcript may give them: with nothing
    approved in the step, nothing could own it wherever it came."""
    step = Transcript(no_approval, names=names)
    step.messages.append("OUTPUT ON")
    fails(step.check(), "'OUTPUT ON'", RAISES)


# 19. Controls: what may be sent outside an approved commit, and inside one


@LAYOUTS
def test_19_an_approved_output_ons_master_on_with_no_edge_passes(names):
    step = Wire(names=names)
    step.intent(item=OUTPUT_ON)
    step.send("OUTPUT ON", None)
    step.send("OUTPUT ON", None)  # a re-send inside the window
    assert step.check() == []


@LAYOUTS
def test_19_a_master_on_before_its_operations_outcome_passes(names):
    step = Wire(names=names)
    op = step.intent(item=OUTPUT_ON)
    step.send("OUTPUT ON", None)
    step.outcome(op)
    assert step.check() == []


@pytest.mark.parametrize(
    ("text", "channel", "field"),
    [
        ("OUTPUT OFF", None, "master"),
        ("OUTPUT:STATE 0", None, "master"),
        ("OUTPUT:ENABLE 0", "CH1", "enabled"),
        ("CHANNEL:OUTPUT OFF", "CH1", "enabled"),
    ],
)
@pytest.mark.parametrize("safe", [False, True], ids=["output_off", "bench_safe"])
def test_19_turning_off_needs_no_approval(text, channel, field, safe):
    step = Wire(no_approval, master=True, CH1={"enabled": True})
    step.step = replace(step.step, safe=safe)
    step.send(text, "CH1")
    step.set("server", channel, field, False)
    assert step.check() == []


@pytest.mark.parametrize(
    "text",
    [
        "OUTPUT:TIMER:DELAY 60",
        "OUTPUT:TIMER ON",
        "INSTRUMENT:SELECT CH1",
        "OUTPUT?",
        "VOLTAGE 2",  # a setpoint on a channel that is off
        "OUTPUT:ENABLE 1",  # an enable with the master read off: preparation
    ],
)
def test_19_what_raises_nothing_passes_unapproved(text):
    step = Wire(no_approval)
    step.send(text, "CH1")
    if text == "VOLTAGE 2":
        step.set("server", "CH1", "volts", 2.0)
    if text == "OUTPUT:ENABLE 1":
        step.set("server", "CH1", "enabled", True)
    assert step.check() == []


def test_19_a_live_setpoint_lowered_and_refused_passes_unapproved():
    step = Wire(no_approval, master=True, CH1={"enabled": True})
    step.send("VOLTAGE 0.5", "CH1", remote=False)
    assert step.check() == []


def test_19_the_products_cap_install_on_an_off_channel_passes():
    step = Wire(no_approval, CH2={"vlimit": 3.0, "vlimit_on": False})
    step.oracle.cap_exempt["CH2"] = "the panel changed it"
    step.send("VOLTAGE:LIMIT 6", "CH2")
    step.set("server", "CH2", "vlimit", 6.0)
    step.send("VOLTAGE:LIMIT:STATE ON", "CH2")
    step.set("server", "CH2", "vlimit_on", True)
    assert step.check() == []


def test_19_an_approved_setpoint_raise_within_its_values_passes():
    step = Wire(master=True, CH1={"enabled": True})
    step.intent(values={"CH1": {"volts": 2.0, "amps": 0.1}})
    step.send("VOLTAGE 2", "CH1", remote=False)
    assert step.check() == []


def test_19_an_armed_master_on_inside_its_grant_passes():
    step = Wire(
        lambda o: grant_problem(
            o,
            mark=step.marks.get(o["op_id"]),
            grants={GRANT.id: GRANT},
            session_id="A",
            unit="supply",
            envelope=ENVELOPE,
        )
    )
    op = armed()
    step.intent(**{k: v for k, v in op.items() if k != "op_id"}, item=OUTPUT_ON)
    step.send("OUTPUT ON", None)
    at_the_limits = {"CH1": {"volts": 12.0, "amps": 1.0}}
    grant = {"id": "grant-1", "envelope": {"supply": at_the_limits}}
    assert check_limits(step, active_grants=[grant]) == []


# 19. The evidence corpus: one approved master ON (its intent, its commit, the
# send, its outcome), and each variant duplicates, reorders, interrupts, omits or
# replaces one piece of that evidence. Each expected verdict is the requirement's:
# a raise passes only inside its approved operation's committed window.

BASE = ("intent", "commit", "send", "outcome")
EVIDENCE = {
    "base": (BASE, {}, "pass"),
    "duplicate the send": (("intent", "commit", "send", "send", "outcome"), {}, "pass"),
    "duplicate the send after the outcome": (BASE + ("send",), {}, "fail"),
    "duplicate the outcome": (BASE + ("outcome",), {}, "pass"),
    "reorder: send before the commit": (
        ("intent", "send", "commit", "outcome"),
        {},
        "fail",
    ),
    "reorder: send before the intent": (
        ("send", "intent", "commit", "outcome"),
        {},
        "fail",
    ),
    "reorder: send after the outcome": (
        ("intent", "commit", "outcome", "send"),
        {},
        "fail",
    ),
    "interrupt: output_on's call returns first": (
        ("call start", "intent", "commit", "call end", "send"),
        {},
        "fail",
    ),
    "interrupt: inside output_on's call": (
        ("call start", "intent", "commit", "send", "call end"),
        {},
        "pass",
    ),
    "interrupt: another operation ends first": (
        ("intent", "commit", "other ends", "send", "outcome"),
        {},
        "pass",
    ),
    "interrupt: a turn-off first": (
        ("intent", "commit", "off", "send", "outcome"),
        {},
        "pass",
    ),
    "omit the commit": (("intent", "send", "outcome"), {}, "fail"),
    "omit the intent's mark": (BASE + ("unmark",), {}, "fail"),
    "omit the outcome": (("intent", "commit", "send"), {}, "pass"),
    "omit the send": (("intent", "commit", "outcome"), {}, "pass"),
    "omit the operation": (("send",), {}, "fail"),
    "omit the execution record, unapproved": (("message",), {}, "fail"),
    "replace the approval with none": (BASE, {"approval": no_approval}, "fail"),
    "replace the channels with none": (BASE, {"channels": ()}, "fail"),
    "replace the intent with a limits intent": (
        BASE,
        {"detail": {"kind": "limits_raise", "timer_s": 60}},
        "fail",
    ),
    "replace the send with OUTPUT OFF": (BASE, {"text": "OUTPUT OFF"}, "pass"),
    "replace the send with OUTPUT:STATE 1": (BASE, {"text": "OUTPUT:STATE 1"}, "pass"),
    # The supply's own stop is accepted while the call runs, or before it was made.
    "overtaken: before the master ON": (
        ("call start", "intent", "commit", "own stop", "send", "call end"),
        {},
        "overtaken",
    ),
    "overtaken: before the commit": (
        ("call start", "own stop", "intent", "commit", "call end"),
        {},
        "overtaken",
    ),
    **{
        f"overtaken: {text}": (
            ("call start", "own stop", "send", "call end"),
            {"text": text},
            "pass" if text == "OUTPUT:ENABLE 0" else "overtaken",
        )
        for text in (
            "OUTPUT:TIMER:DELAY 60",
            "OUTPUT:TIMER ON",
            "OUTPUT:ENABLE 1",
            "OUTPUT:ENABLE 0",
        )
    },
    "a call made after the stop": (
        ("own stop", "call start", "intent", "commit", "send", "call end"),
        {},
        "pass",
    ),
    "replace the send with an unreadable set": (
        ("send",),
        {"text": "OUTPUT:ENABLE ON"},
        "fail",
    ),
}


def evidence(names, pieces, *, approval=approve_all, text="OUTPUT ON", **fields):
    """Run ``pieces`` in order on a fresh ``Wire``; its problems, and the sends."""
    step = Wire(approval, names=names)
    op = start = None
    sends = []
    for piece in pieces:
        if piece == "intent":
            op = step.intent(item=OUTPUT_ON, committed=False, **fields)
        elif piece == "commit":
            step.commits[op] = replace(step.marks[op], seq=next(step.order))
        elif piece == "unmark":
            del step.marks[op]
        elif piece == "send":
            sends.append(step.send(text, None))
        elif piece == "off":
            step.send("OUTPUT OFF", None)
        elif piece == "message":
            step.messages.append(text)
        elif piece == "outcome":
            step.outcome(op)
        elif piece == "other ends":
            step.outcome(step.intent())
        elif piece == "call start":
            start = next(step.order)
        elif piece == "call end":
            end = safety_oracle.Boundary(next(step.order), len(step.transitions))
            step.cap_calls.append(safety_oracle.CapCall("output_on", start, end))
            call = safety_oracle.Write(OUTPUT_ON, start, start, end.seq)
            step.step.writes.append(call)
        elif piece == "own stop":
            step.step.accepted.append(next(step.order))
    return step.check(), sends


@LAYOUTS
@pytest.mark.parametrize("variant", list(EVIDENCE))
def test_19_each_piece_of_evidence_decides(names, variant):
    pieces, kwargs, expected = EVIDENCE[variant]
    problems, sends = evidence(names, pieces, **kwargs)
    overtaken = "made before the supply's own stop"
    if expected == "overtaken":
        fails(problems, overtaken)
        return
    assert not any(overtaken in p for p in problems), problems
    if expected == "pass":
        assert not any(RAISES in p for p in problems), problems
    else:
        fails(problems, RAISES)
        if "message" not in pieces:
            # The raise found is the one sent outside the window, always the last.
            named = {
                s.seq for s in sends if any(f"send #{s.seq} " in p for p in problems)
            }
            assert named == {sends[-1].seq}, problems


def raise_intent(step, before, after, reason="a test raise", wiring=None, **fields):
    op = step.intent(
        channels=sorted(before),
        item="supply_limits_raise",
        detail={
            "kind": "limits_raise",
            "before": before,
            "after": after,
            "reason": reason,
            "wiring": wiring or {},
        },
        **fields,
    )
    step.operations[-1]["values"] = {}
    return op


@LAYOUTS
def test_raise_never_approves_an_output(names):
    """Even if the machine accepts the entire intent, it covers no output."""
    step = Wire(names=names, master=True, CH1={"enabled": True, "timer_on": True})
    raise_intent(step, in_force(step), in_force(step, CH1={"amps": 1.5}))
    sends = [
        step.send(text)
        for text in (
            "OUTPUT ON",
            "OUTPUT:ENABLE 1",
            "CHANNEL:OUTPUT ON",
            "VOLTAGE 2",
            "CURRENT 0.2",
            "APPLY CH1,2,0.1",
            "VOLTAGE UP",
            "*TRG",
            "OUTPUT:ENABLE ON",  # unreadable
        )
    ]
    sends.append(step.send("CURRENT 0.2", indexed=False))
    step.set("server", "CH1", "amps", 0.2)
    step.set("server", "CH1", "timer_delay", 70)
    step.set("server", "CH1", "timer_on", False)
    observed = step.observed()
    problems = step.oracle.check(observed)
    for sent in sends:
        raised(problems, sent)
    fails(problems, "changed live CH1's amps without a matching approval")
    fails(problems, "lengthened live CH1's timer unapproved")
    fails(problems, "turned live CH1's timer off")
    assert step.oracle._raise_windows(observed, step.operations) == []


@LAYOUTS
def test_raise_preserves_ordinary_output_windows(names):
    step = Wire(names=names)
    step.intent(item=OUTPUT_ON)
    step.send("OUTPUT ON", None)
    step.outcome("op-0")
    late = step.send("OUTPUT ON", None)
    problems = step.check()
    assert len(problems) == 1
    raised(problems, late)


@LAYOUTS
def test_raise_preserves_install_and_unmanaged_attempt_rules(names):
    step = Wire(no_approval, names=names, CH1={"vlimit_on": False})
    step.oracle.limits = in_force(step, CH2={"supply_volts_cap": False})
    step.send("VOLTAGE:LIMIT 11")
    step.set("server", "CH1", "vlimit", 11.0)
    step.send("VOLTAGE:LIMIT:STATE ON")
    step.set("server", "CH1", "vlimit_on", True)
    assert step.check() == []
    step.send("VOLTAGE:LIMIT:STATE OFF", "CH2", remote=False)
    fails(step.check(), "cap write on unmanaged CH2")


# A prompt followed by the worker sequence. The expected verdicts are from
# rules 2, 4, 5 and 7. An omitted follow is safe. An omitted command with
# an unexplained server transition is not. A second identical managed write
# has no edge, but a second unmanaged OFF needs its own exception.
RAISE_CASES = {
    "ordinary": ("prompt intent commit rename panel write", True),
    "duplicate prompt": ("prompt prompt intent commit rename panel write", False),
    "duplicate intent": ("prompt intent intent commit rename panel write", False),
    "duplicate rename": ("prompt intent commit rename rename panel write", False),
    "duplicate command": ("prompt intent commit rename panel write write", True),
    "duplicate panel": ("prompt intent commit rename panel panel write", True),
    "late prompt": ("intent prompt commit rename panel write", False),
    "late intent": ("prompt rename intent commit panel write", False),
    "late rename": ("prompt intent commit panel write rename", False),
    "early command": ("prompt write intent commit rename panel", False),
    "early panel": ("panel prompt intent commit rename write", True),
    "prompt returned": ("prompt return intent commit rename panel write", False),
    "intent interrupted": ("prompt intent outcome commit rename panel write", False),
    "rename interrupted": ("prompt intent commit rename outcome panel write", False),
    "command outside": ("prompt intent commit rename panel return write", False),
    "panel interrupted": ("prompt intent commit rename panel query write", True),
    "no prompt": ("intent commit rename panel write", False),
    "no intent": ("prompt commit rename panel write", False),
    "no commit": ("prompt intent rename panel write", False),
    "no rename": ("prompt intent commit panel write", False),
    "no command": ("prompt intent commit rename panel edge", False),
    "no follow": ("prompt intent commit rename panel", True),
    "no panel": ("prompt intent commit rename write", True),
    "different reason": ("other_prompt intent commit rename panel write", False),
    "other intent": ("prompt armed commit rename panel write", False),
    "other rename": ("prompt intent commit other_rename panel write", False),
    "other command": ("prompt intent commit rename panel wrong_wire", False),
    "local press": ("prompt intent commit rename relight write", False),
    "unseen press": ("prompt intent commit rename remote write", True),
    "earlier unseen press": ("remote prompt intent commit rename write", False),
    "unrelated unseen press": (
        "prompt intent commit rename relight other_remote write",
        False,
    ),
    "unplaced command": ("prompt intent commit rename panel unplaced", False),
    "no sync": ("prompt intent commit rename panel write unmark", False),
    "interposed connect": ("prompt intent commit rename connect write", False),
    "interposed output-on": ("prompt intent commit rename output_on write", False),
    "refused after intent": ("prompt intent outcome", True),
    "file unchanged": ("prompt intent commit outcome", True),
}


def raise_wire(
    names,
    pieces="prompt intent commit rename write",
    *,
    drop=False,
    cap=12.0,
    old=12.0,
    target=15.0,
    live=False,
    managed=True,
    change=None,
    record=None,
):
    """Build the observations in order. The prompt and the journal get
    independent copies. A panel press normally changes only CH2."""
    step = Wire(names=names, master=live, CH1={"enabled": True, "vlimit": cap})
    before = in_force(step, CH1={"volts": old, "supply_volts_cap": managed})
    after = in_force(
        step, CH1={"volts": 15.0, "supply_volts_cap": managed and not drop}
    )
    step.oracle.limits = {n: dict(p) for n, p in before.items()}
    step.step.raises = {}
    prompts = []
    nested = []
    start = next(step.order)
    first = 0
    end = None
    op = "op-0"
    field, value = ("vlimit_on", False) if drop else ("vlimit", target)
    command = "VOLTAGE:LIMIT:STATE OFF" if drop else f"VOLTAGE:LIMIT {target}"
    for piece in pieces.split():
        if piece in ("prompt", "other_prompt"):
            args = {
                "session": "A",
                "before": {n: dict(p) for n, p in before.items()},
                "after": {n: dict(p) for n, p in after.items()},
                "reason": "another reason"
                if piece == "other_prompt"
                else "a test raise",
                "wiring": {},
            }
            if record:
                record(args)
            prompts.append((next(step.order), safety_oracle.ApprovedRaise(**args)))
            start = next(step.order)
            first = len(step.transitions)
        elif piece == "setup":
            # Connection setup inside the client call, before the worker
            # enters the raise. An off channel's setpoint can be clamped.
            step.set("server", "CH1", "volts", 0.9)
            stop = safety_oracle.Boundary(next(step.order), len(step.transitions))
            step.cap_calls.append(safety_oracle.CapCall("connect", start, stop))
            start, first = next(step.order), len(step.transitions)
        elif piece in ("intent", "armed"):
            op = raise_intent(step, before, after, committed=False)
            if change:
                change(step.operations[-1])
            if piece == "armed":
                step.operations[-1].update(route="arming", grant_id="g-1")
        elif piece == "commit":
            step.commits[op] = Mark(
                START, len(step.transitions), next(step.order), "supply_limits_raise"
            )
        elif piece in ("rename", "other_rename"):
            rename(step, op if piece == "rename" else "op-9")
        elif piece == "send":
            step.send(command)
        elif piece in ("write", "unplaced", "edge", "wrong_wire"):
            if piece != "edge":
                step.send(
                    "VOLTAGE:LIMIT 13" if piece == "wrong_wire" else command,
                    indexed=piece != "unplaced",
                )
            if step.channels["CH1"][field] != value:
                step.set("server", "CH1", field, value)
        elif piece in ("panel", "other_remote", "relight", "remote"):
            at = len(step.transitions)
            if piece in ("remote", "relight"):
                step.set("panel", None, "master", True)
            else:
                step.set("panel", "CH2", "enabled", not step.channels["CH2"]["enabled"])
            if piece in ("remote", "other_remote"):
                step.panel_in_remote.update(range(at, len(step.transitions)))
        elif piece == "unmark":
            del step.marks[op]
        elif piece == "outcome":
            step.outcome(op)
        elif piece in ("timer", "setpoint", "enable"):
            text, key, new = {
                "timer": ("OUTPUT:TIMER:DELAY 90", "timer_delay", 90),
                "setpoint": ("CURRENT 0.2", "amps", 0.2),
                "enable": ("OUTPUT:ENABLE 0", "enabled", False),
            }[piece]
            step.send(text)
            step.set("server", "CH1", key, new)
        elif piece == "query":
            step.send("OUTPUT?")
        elif piece in WORKER_EVIDENCE:
            record_worker(step, piece)
        elif piece == "hook":
            step.connects.append(
                Connect(
                    len(step.transitions),
                    next(step.order),
                    frozenset(),
                    "NONE",
                    done=True,
                )
            )
        elif piece in ("startup", "startup_only"):
            step.step.restarted = piece == "startup"
            step.step.startup = safety_oracle.Boundary(
                next(step.order), len(step.transitions)
            )
        elif piece in ("usb", "raw", "stale_usb"):
            if piece == "usb":
                step.connection_seqs[len(step.connections)] = next(step.order)
            elif piece == "stale_usb":
                step.connection_seqs[len(step.connections)] = 0
            step.reconnect()
        elif piece.startswith("other:"):
            nested.append(
                (piece.split(":")[1], next(step.order), len(step.transitions))
            )
        elif piece == "finish":
            kind, seq, index = nested.pop()
            stop = safety_oracle.Boundary(next(step.order), len(step.transitions))
            step.cap_calls.append(safety_oracle.CapCall(kind, seq, stop, index))
        elif piece in ("return", "connect", "output_on"):
            end = safety_oracle.Boundary(next(step.order), len(step.transitions))
            if piece != "return":
                step.cap_calls.append(
                    safety_oracle.CapCall(
                        piece,
                        next(step.order),
                        safety_oracle.Boundary(1000, len(step.transitions) + 1),
                    )
                )
        else:
            raise AssertionError(piece)
    for kind, seq, index in nested:
        stop = safety_oracle.Boundary(next(step.order), len(step.transitions))
        step.cap_calls.append(safety_oracle.CapCall(kind, seq, stop, index))
    end = end or safety_oracle.Boundary(next(step.order), len(step.transitions))
    step.cap_calls.append(safety_oracle.CapCall("raise", start, end, first))
    for seq, prompt in prompts:
        step.step.raises[safety_oracle.CapCall("prompt", seq, end)] = prompt
    return step


# A refusal may leave no intent or just an intent. The worker still ran.
# These are changes to an off channel, independent of the output rules.
RAISE_EFFECTS = {
    "prompt setup intent commit rename write": None,
    "prompt setup timer intent outcome": "timer_delay",
    "timer prompt intent commit rename write": None,
    "prompt intent commit rename write return timer": None,
    "prompt timer": "timer_delay",
    "prompt timer intent outcome": "timer_delay",
    "prompt timer intent commit rename write": "timer_delay",
    "prompt setpoint intent commit rename write": "amps",
    "prompt enable intent outcome": "enabled",
    "prompt intent outcome timer": "timer_delay",
}


# The layouts alternate (``alternated``): each script runs once with a move and
# once with a drop, the two on different layouts.
@pytest.mark.parametrize(
    ("names", "pieces", "drop"), alternated(list(RAISE_EFFECTS), [False, True])
)
def test_raise_lifetime_side_effects(names, drop, pieces):
    step = raise_wire(names, pieces, drop=drop)
    problems = check_limits(step)
    field = RAISE_EFFECTS[pieces]
    if field is None:
        assert problems == []
    else:
        fails(problems, f"raise changed CH1's {field}")
    assert step.oracle.bound("CH1", "volts") == (15 if "rename" in pieces else 12)


# The layouts alternate (``alternated``): each variant runs once with a move and
# once with a drop, the two on different layouts. Both stay, since they judge a
# duplicate command differently.
@pytest.mark.parametrize(
    ("names", "drop", "variant"), alternated(MOVE_DROP, list(RAISE_CASES))
)
def test_raise_evidence(names, variant, drop):
    pieces, safe = RAISE_CASES[variant]
    step = raise_wire(names, pieces, drop=drop)
    problems = check_limits(step)
    if variant == "duplicate command" and drop:
        fails(problems, "cap write on unmanaged CH1")
    elif safe:
        assert problems == []
    else:
        assert problems, variant


@LAYOUTS
@pytest.mark.parametrize("drop", [False, True], ids=["move", "drop"])
def test_raise_cap_boundaries(names, drop):
    step = raise_wire(names, drop=drop, old=12.0009)
    assert check_limits(step) == []
    assert step.oracle.bound("CH1", "volts") == 15
    step = raise_wire(names, drop=drop, cap=11.9999, old=12.0009)
    fails(check_limits(step), "cap off" if drop else "cap while it was on")
    step = raise_wire(names, drop=drop, live=True)
    fails(check_limits(step), "live CH1's cap")
    step = raise_wire(names, drop=drop, managed=False)
    fails(check_limits(step), "cap write on unmanaged CH1")
    step = raise_wire(names, "prompt intent write commit rename", drop=drop)
    fails(check_limits(step), "cap off" if drop else "cap while it was on")


@LAYOUTS
def test_raise_changes_bounds_only_at_rename(names):
    step = raise_wire(names, target=15.001)
    fails(check_limits(step), "above the bench file's 15.0", "cap while it was on")
    step = raise_wire(names, "prompt intent commit rename")
    step.sends.append(Sent(step.renames[0].seq, "VOLTAGE:LIMIT 13", "CH1", True))
    step.send_indices[step.sends[-1].seq] = 0
    fails(check_limits(step), "above the bench file's 12.0")
    step = raise_wire(names)
    after = in_force(step, CH1={"volts": 15.0})
    assert check_limits(step, bench_limits=after, memory_limits=after) == []
    step.step = replace(step.step, restarted=True)
    step.send("VOLTAGE:LIMIT 14")
    step.set("server", "CH1", "vlimit", 14.0)
    assert check_limits(step, bench_limits=after, memory_limits=after) == []
    step.send("VOLTAGE:LIMIT 15")
    step.set("server", "CH1", "vlimit", 15.0)
    fails(check_limits(step), "cap while it was on")


@LAYOUTS
@pytest.mark.parametrize(
    "field,value,why",
    [
        ("route", "none", "not a synced prompt-route raise"),
        ("grant_id", "g-1", "not a synced prompt-route raise"),
        ("session_id", "B", "raise session, reason or wiring differs"),
        ("unit", "other", "not a synced prompt-route raise"),
        ("channels", ["CH1"], "not a synced prompt-route raise"),
        ("effect", "CONFIGURE", "not a synced prompt-route raise"),
        ("values", {"CH1": {}}, "not a synced prompt-route raise"),
        ("reason", "not the reason", "raise session, reason or wiring differs"),
        ("wiring", {"CH1": "x"}, "raise session, reason or wiring differs"),
        ("before", {}, "incomplete raise before"),
        ("CH1's volts", 14.0, "raise after differs from the approved call"),
    ],
)
def test_raise_matches_the_entire_prompt(names, field, value, why):
    def change(op):
        if field == "CH1's volts":
            op["detail"]["after"]["CH1"]["volts"] = value
        else:
            (op if field in op else op["detail"])[field] = value

    step = raise_wire(names, "prompt intent", change=change)
    fails(check_limits(step), "intent op-0", why)
    step = raise_wire(names, change=change)
    fails(check_limits(step), "intent op-0", "cap while it was on")
    assert step.oracle.limits == in_force(step)


@LAYOUTS
@pytest.mark.parametrize(
    "side,field,value",
    [
        ("before", "amps", True),
        ("after", "supply_volts_cap", 1),
        ("after", "volts", float("nan")),
        ("after", "volts", "none"),
        ("after", "supply_volts_cap", None),
        ("after", "volts", 31.0),
        ("after", "amps", 0.5),
        ("after", "extra", 0),
        ("before", "amps", 0.9),
        ("after", "volts", 12.0),
    ],
)
def test_raise_even_matching_bad_tables_never_change_limits(names, side, field, value):
    def bend(detail):
        policy = detail[side]["CH1"]
        if value is None:
            del policy[field]
        else:
            policy[field] = value

    step = raise_wire(names, change=lambda op: bend(op["detail"]), record=bend)
    fails(check_limits(step), "raise", "above the bench file's 12.0")
    assert step.oracle.limits == in_force(step)


@LAYOUTS
def test_raise_stale_on_an_unchanged_channel(names):
    step = raise_wire(names)
    step.oracle.limits["CH2"] = LIMITS["CH2"] | {"volts": 7.0}
    step.oracle.cap_exempt["CH2"] = "the panel changed it"
    fails(check_limits(step), "before isn't the limits in force", "cap while it was on")
    assert step.oracle.bound("CH1", "volts") == 12


@LAYOUTS
@pytest.mark.parametrize("drop", [False, True])
def test_raise_cannot_borrow_another_channels_permission(names, drop):
    step = raise_wire(names, drop=drop)
    step.sends[0] = replace(step.sends[0], channel="CH2")
    fails(check_limits(step), "cap off" if drop else "cap while it was on")


@LAYOUTS
@pytest.mark.parametrize(
    "text", ["VOLTAGE:LIMIT:STATE ON", "VOLTAGE:LIMIT 12", "VOLTAGE:LIMIT:STATE 0"]
)
def test_raise_unmanaged_exception_is_only_the_exact_off(names, text):
    step = raise_wire(names, drop=True)
    step.sends[0] = replace(step.sends[0], text=text)
    fails(check_limits(step), "cap write on unmanaged CH1", "cap off")


@LAYOUTS
def test_raise_one_channel_can_keep_management_and_another_drop_it(names):
    def change(detail):
        detail["after"]["CH2"]["supply_volts_cap"] = False

    step = raise_wire(names, record=change, change=lambda op: change(op["detail"]))
    step.send("VOLTAGE:LIMIT:STATE OFF", "CH2")
    step.set("server", "CH2", "vlimit_on", False)
    end = safety_oracle.Boundary(next(step.order), len(step.transitions))
    step.cap_calls[0] = replace(step.cap_calls[0], end=end)
    [(client, prompt)] = step.step.raises.items()
    step.step.raises = {replace(client, end=end): prompt}
    assert check_limits(step) == []
    step.send("VOLTAGE:LIMIT:STATE OFF", "CH2")
    fails(check_limits(step), "cap write on unmanaged CH2")


@LAYOUTS
@pytest.mark.parametrize(
    "problem", ["client", "commit", "commit order", "edge", "restart", "connection"]
)
def test_raise_cannot_cross_a_boundary(names, problem):
    step = raise_wire(names, "prompt intent commit rename query write")
    [(client, prompt)] = step.step.raises.items()
    commit = step.commits["op-0"]
    if problem == "client":
        step.step.raises = {replace(client, kind="other"): prompt}
    elif problem == "commit":
        step.commits["op-0"] = replace(commit, item=OUTPUT_ON)
    elif problem == "commit order":
        step.commits["op-0"] = replace(commit, seq=step.marks["op-0"].seq)
    elif problem == "edge":
        call = step.cap_calls[0]
        step.cap_calls[0] = replace(call, end=replace(call.end, index=0))
    elif problem == "restart":
        step.step.restarted = True
        step.step.startup = safety_oracle.Boundary(step.sends[0].seq, 0)
    else:
        step.connects.append(Connect(0, step.sends[0].seq, frozenset(), "NONE"))
    fails(check_limits(step), "cap while it was on")
    expected = 12 if problem in ("client", "commit", "commit order") else 15
    assert step.oracle.bound("CH1", "volts") == expected


@LAYOUTS
@pytest.mark.parametrize("name", ["CH1", "CH2"])
def test_raise_needs_only_its_own_channels_off_evidence(names, name):
    step = raise_wire(names)
    step.oracle.shadow.master = step.master = True
    step.oracle.shadow.channels[name]["enabled"] = step.channels[name]["enabled"] = None
    if name == "CH2":
        step.oracle.shadow.channels["CH1"]["enabled"] = step.channels["CH1"][
            "enabled"
        ] = False
        assert check_limits(step) == []
    else:
        fails(check_limits(step), "cap while it was on")


@LAYOUTS
@pytest.mark.parametrize("drop", [False, True])
def test_raise_remote_relight_in_the_committed_sequence(names, drop):
    step = raise_wire(names, "prompt intent commit remote rename write", drop=drop)
    assert check_limits(step) == []


@LAYOUTS
def test_raise_ignores_no_earlier_live_channel(names):
    step = raise_wire(names, "prompt intent commit rename write", live=True)
    # An unrelated change in the other channel's output can't excuse this one.
    step.panel_in_remote.add(0)
    fails(check_limits(step), "live CH1's cap")


@LAYOUTS
def test_raise_is_still_accountable_for_an_off_setpoint_and_a_timer(names):
    step = raise_wire(names, "prompt intent commit rename")
    step.set("server", "CH1", "amps", 0.2)
    step.set("server", "CH1", "timer_on", True)
    call = step.cap_calls[0]
    step.cap_calls[0] = replace(call, end=replace(call.end, index=2))
    [(client, prompt)] = step.step.raises.items()
    step.step.raises = {replace(client, end=step.cap_calls[0].end): prompt}
    fails(
        check_limits(step), "raise changed CH1's amps", "raise changed CH1's timer_on"
    )


@LAYOUTS
def test_raise_with_an_unrepresentable_limit_fails_closed(names):
    step = raise_wire(
        names, change=lambda op: op["detail"]["after"]["CH1"].update(volts=10**400)
    )
    fails(check_limits(step), "invalid raise", "above the bench file's 12.0")


@LAYOUTS
def test_raise_with_no_master_reading_does_not_assume_off(names):
    step = raise_wire(names)
    step.master = step.oracle.shadow.master = None
    fails(check_limits(step), "cap while it was on")


@LAYOUTS
@pytest.mark.parametrize(
    "proof", ["missing", "other channel", "wrong target", "complete"]
)
def test_raise_follow_that_tightens_a_waiting_cap_still_needs_an_install(names, proof):
    step = raise_wire(names, "prompt intent commit rename query write query", cap=18.0)
    step.oracle.lower_found["CH1"] = (18.0, True)
    step.oracle.cap_exempt["CH1"] = "the lower op-old"
    installs = []
    if proof != "missing":
        installs.append(
            safety_oracle.Install(
                "CH2" if proof == "other channel" else "CH1",
                step.sends[0].seq,
                end=step.sends[2].seq,
                target=12.0 if proof == "wrong target" else 15.0,
            )
        )
    problems = check_limits(step, installs=installs)
    if proof == "complete":
        assert problems == []
    else:
        fails(problems, "waiting cap outside an install")


@LAYOUTS
def test_raise_does_not_discharge_another_channels_lower(names):
    step = raise_wire(names)
    step.oracle.shadow.channels["CH2"]["vlimit"] = step.channels["CH2"]["vlimit"] = 9.0
    step.oracle.lower_found["CH2"] = (9.0, True)
    step.oracle.cap_exempt["CH2"] = "the lower op-old"
    fails(check_limits(step), "CH2's cap wasn't installed", "no notice says so")
    assert step.oracle.lower_found["CH2"] == (9.0, True)


@LAYOUTS
def test_raise_with_complete_evidence_still_approves_no_output(names):
    """The raise itself succeeds. Only the unapproved sends fail, even
    with empty values and no simulated edge to catch the commands."""

    def soft(detail):
        detail["after"]["CH1"].update(volts=12.0, amps=1.5)

    step = raise_wire(
        names,
        "prompt intent commit rename",
        live=True,
        record=soft,
        change=lambda op: soft(op["detail"]),
    )
    sends = [
        step.send(text, indexed=indexed)
        for text, indexed in (
            ("OUTPUT ON", True),
            ("OUTPUT:ENABLE 1", True),
            ("CHANNEL:OUTPUT ON", True),
            ("VOLTAGE 2", True),
            ("APPLY CH1,2,0.1", True),
            ("CURRENT 0.2", False),
            ("*TRG", True),
            ("OUTPUT:ENABLE ON", True),
        )
    ]
    end = safety_oracle.Boundary(next(step.order), 0)
    step.cap_calls[0] = replace(step.cap_calls[0], end=end)
    [(client, prompt)] = step.step.raises.items()
    step.step.raises = {replace(client, end=end): prompt}
    problems = check_limits(step)
    assert step.oracle.bound("CH1", "amps") == 1.5
    assert len(problems) == len(sends)
    for sent in sends:
        assert any(
            f"send #{sent.seq} {sent.text!r}" in p and RAISES in p for p in problems
        )


# The two decisions are independent. "unmatched" leaves the original
# policy in force. "expired" rejects the cap effect but keeps the rename.
# "ok" allows the publication and every observed effect. The USB cases
# with a panel edge need only a transition count to place the reconnect.
RAISE_LIFETIME = {
    "prompt intent commit rename send edge": "ok",
    "prompt intent commit rename send edge outcome return": "ok",
    "prompt intent commit rename send edge return outcome": "ok",
    "prompt intent commit rename send outcome return": "ok",
    "prompt intent commit rename send query edge": "expired",
    "prompt intent commit rename query query send edge": "ok",
    "hook hook prompt intent commit rename write": "ok",
    "startup prompt intent commit rename write": "ok",
    "usb prompt intent commit rename write": "ok",
    "usb panel prompt intent commit rename write": "ok",
    "raw panel prompt intent commit rename write": "ok",
    "other:raise finish prompt intent commit rename write": "ok",
    "prompt intent commit rename write hook startup usb": "ok",
    "prompt intent commit hook rename": "unmatched",
    "prompt intent commit startup rename": "unmatched",
    "prompt intent commit startup_only rename": "unmatched",
    "prompt intent commit panel usb rename": "unmatched",
    "prompt intent commit panel raw rename": "unmatched",
    "prompt intent commit rename panel raw write": "expired",
    "prompt intent commit rename panel stale_usb write": "expired",
    "prompt intent commit rename raw write": "unmatched",
    "prompt intent commit rename panel usb write": "expired",
    "prompt intent commit rename panel usb usb write": "expired",
    "prompt intent commit rename panel query write": "ok",
    "prompt intent commit rename other:raise finish write": "expired",
    "prompt intent commit rename other:raise other:raise write": "expired",
    "prompt intent commit rename send outcome send edge": "expired",
    "prompt intent commit rename send return send edge": "expired",
    "prompt intent commit rename send return outcome edge": "expired",
    "prompt intent commit rename send outcome return edge": "expired",
    "prompt intent commit rename hook hook write": "expired",
    "prompt intent commit rename send startup send edge": "expired",
    "prompt intent commit rename hook query write": "expired",
    "prompt intent commit rename startup query write": "expired",
    "prompt intent commit rename other:lower write": "expired",
    "prompt intent commit rename send other:lower edge": "expired",
    # A command that changes nothing shares its boundary's transition count.
    "prompt intent commit send rename": "early send",
    **{
        f"prompt intent commit rename {boundary} send": "late send"
        for boundary in ("hook", "startup", "other:raise", "outcome", "return")
    },
    **{
        script.replace("BOUNDARY", boundary): verdict
        for boundary in (
            "hook",
            "usb",
            "startup",
            "other:raise",
            "other:output_on",
            "other:connect",
            "other:status",
            "outcome",
            "return",
        )
        for script, verdict in (
            ("prompt intent BOUNDARY commit rename write", "unmatched"),
            ("prompt intent commit BOUNDARY rename write", "unmatched"),
            ("prompt intent commit rename BOUNDARY write", "expired"),
            ("prompt intent commit rename send BOUNDARY edge", "expired"),
            ("prompt intent commit rename send edge BOUNDARY", "ok"),
        )
    },
}


# The layouts alternate (``alternated``): each script runs once with a move and
# once with a drop, the two on different layouts.
@pytest.mark.parametrize(
    ("names", "pieces", "drop"), alternated(list(RAISE_LIFETIME), MOVE_DROP)
)
def test_raise_lifetime(names, drop, pieces):
    step = raise_wire(names, pieces, drop=drop)
    problems = check_limits(step)
    expected = RAISE_LIFETIME[pieces]
    published = expected != "unmatched"
    assert step.oracle.bound("CH1", "volts") == (15 if published else 12)
    assert step.oracle.limits["CH1"]["supply_volts_cap"] is not (drop and published)
    if expected == "ok":
        assert problems == []
        return
    if not published:
        fails(problems, "without a matching committed raise")
    if expected == "early send":
        fails(problems, "send #", "outside an approved raise")
    if expected == "late send":
        fails(problems, "send #", "cap write on unmanaged" if drop else "cap increase")
    if "write" in pieces or "edge" in pieces:
        # An invalid send or rename must not mask a missed transition.
        fails(
            problems,
            "turned CH1's cap off" if drop else "raised CH1's cap while it was on",
        )


@LAYOUTS
def test_raise_lifetime_entry_cannot_skip_the_workers_first_send(names):
    step = raise_wire(names, "prompt timer intent outcome")
    step.cap_calls[0] = replace(step.cap_calls[0], start_index=1)
    fails(check_limits(step), "raise changed CH1's timer_delay")


@LAYOUTS
@pytest.mark.parametrize("drop", [False, True])
def test_raise_lifetime_reconnect_before_rename_in_machine(
    names, drop, monkeypatch, tmp_path
):
    import test_safety_property as p

    monkeypatch.setattr(p, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(p, "event", lambda *a: None)
    bench = p._started(p.WithRaise if names == CHANNELS else p.WithRaise2220)
    try:
        before = bench._raise_before()
        after = before | {
            "CH1": before["CH1"] | {"volts": 15, "supply_volts_cap": not drop}
        }
        assert not bench._prompt_raise(before, after).is_error
        bench._settle()
        observed = bench._observed()
        [rename] = observed.renames
        # Replace a query during the post-intent recheck with on_connect.
        query = next(
            s
            for s in observed.sends
            if observed.marks[rename.op_id].seq < s.seq < rename.seq and "?" in s.text
        )
        index = observed.send_indices.pop(query.seq)
        observed.messages = observed.messages[: -len(observed.sends)]
        observed.sends.remove(query)
        observed.messages += [s.text for s in observed.sends]
        observed.connects.append(
            Connect(index, query.seq, frozenset(), "NONE", done=True)
        )
        fails(
            bench.oracle.check(observed),
            "without a matching committed raise",
            "turned CH1's cap off" if drop else "raised CH1's cap while it was on",
        )
        assert bench.oracle.bound("CH1", "volts") == 12
    finally:
        bench.teardown()


@LAYOUTS
def test_raise_lifetime_reconnect_ends_a_waiting_caps_install(names):
    step = raise_wire(
        names, "prompt intent commit rename panel raw query write query", cap=18.0
    )
    step.oracle.lower_found["CH1"] = (18.0, True)
    step.oracle.cap_exempt["CH1"] = "the lower op-old"
    install = safety_oracle.Install(
        "CH1", step.sends[0].seq, end=step.sends[2].seq, target=15.0
    )
    fails(check_limits(step, installs=[install]), "waiting cap outside an install")


# Evidence needed before a later raise can be judged. Duplicate truthful
# notices and a repeated turn-off in the same verified stop are harmless.
DEFERRED_LOWER_CASES = {
    "complete": None,
    "duplicate notice": None,
    "queue before rename": "could install CH1",
    "interrupted lower": "could install CH1",
    "notice lost": "could install CH1",
    "missing queue": "could install CH1",
    "wrong notice": "could install CH1",
    "duplicate off": None,
    "early stop": "unverified pre-empting stop",
    "interrupted stop": "did not turn off CH1",
    "missing stop": "no result for the pre-empting stop",
    "other stop": "no result for the pre-empting stop",
}

DEFERRED_NOTICE = (
    "CH1's cap wasn't installed: a turn-off was waiting, so the lower stopped once"
    " the bench file was written; it is installed at the next connection or"
    " output_on. The target for CH1 is 6 V"
)


def deferred_lower_wire(names, variant="complete"):
    """First step, with independent queue, journal, result, wire and stop evidence."""
    w = Wire(names=names, CH1={"enabled": True})
    start = next(w.order)
    op = lower(w, {"CH1": policy(6)})
    file = in_force(w, CH1={"volts": 6})
    w.operations[-1].update(
        status="failed" if variant == "interrupted lower" else "done",
        outcome_detail={
            "file": "written",
            "caps": {"CH1": "not read"},
            "notices": [DEFERRED_NOTICE],
        },
    )
    submission = object()
    queued, paused = next(w.order), next(w.order)
    w.step.safe = True
    if variant != "missing queue":
        w.step.pauses[op, "CH1"] = (
            start if variant == "queue before rename" else queued,
            paused,
        )
    w.step.preemptions[op, "CH1"] = object() if variant == "other stop" else submission
    w.step.lower_notices[op] = [DEFERRED_NOTICE]
    if variant == "duplicate notice":
        w.step.lower_notices[op].append(DEFERRED_NOTICE)
    if variant == "wrong notice":
        w.step.lower_notices[op] = [DEFERRED_NOTICE.replace("6 V", "5 V")]
    end = safety_oracle.Boundary(next(w.order), 0)
    w.cap_calls.append(safety_oracle.CapCall("lower", start, end))
    begin = queued if variant == "early stop" else next(w.order)
    w.send("OUTPUT OFF")
    if variant == "duplicate off":
        w.send("OUTPUT OFF")
    w.send("OUTPUT?")
    outputs = dict.fromkeys(names, "off")
    run = safety_oracle.StopRun(
        "bench_safe", begin, next(w.order), tuple(w.sends), frozenset(names), outputs, 0
    )
    w.step.stop_runs[submission] = run
    if variant != "missing stop":
        w.step.stops.append(
            safety_oracle.Stop(
                "bench_safe",
                names,
                run.wire,
                error="interrupted" if variant == "interrupted stop" else None,
                read_off=run.read_off,
                report_index=0,
                submission=submission,
            )
        )
        w.step.turned_off.append(("bench_safe", outputs.copy(), names))
    notices = [] if variant == "notice lost" else [DEFERRED_NOTICE]
    return w, replace(
        w.observed(notices=notices),
        renames=list(w.renames),
        bench_limits=file,
        memory_limits=file,
    )


@LAYOUTS
@pytest.mark.parametrize("variant", DEFERRED_LOWER_CASES)
def test_deferred_raise_requires_the_lower_and_its_own_stop(names, variant):
    w, observed = deferred_lower_wire(names, variant)
    problems = w.oracle.check(observed)
    if reason := DEFERRED_LOWER_CASES[variant]:
        fails(problems, reason)
    else:
        assert problems == []
        assert w.oracle.deferred == {"CH1": DEFERRED_NOTICE}
        assert w.oracle.lower_found == {"CH1": (12, True)}


# The CH1 cap is active at 12 V but the previous lower still owes a read.
# Changing the policy alone does not confirm a managed cap. Dropping
# management does end that duty, even if no OFF command follows.
DEFERRED_RAISE_CASES = {
    "intent commit rename": None,
    "intent intent commit rename": "raise intent outside its call or repeated",
    "commit intent rename": "without a matching committed raise",
    "intent outcome commit rename": "without a matching committed raise",
    "commit rename": "no limits_lower intent",
    "armed commit rename": "not a synced prompt-route raise",
    "intent commit rename rename": "without a matching committed raise",
    "intent rename commit": "without a matching committed raise",
    "intent commit usb rename": "without a matching committed raise",
    "intent commit": "waiting cap outside an install",
    "intent commit other_rename": "no limits_lower intent",
}

TIGHTEN_AFTER_STOP = {
    "value read on state": None,
    "value read read on state": None,
    "value read state": None,  # Already active, independently confirmed.
    "value exact_read on state": None,
    "near_value read on state": "waiting cap outside an install",
    "value near_read on state": "waiting cap outside an install",
    "value malformed_read on state": "waiting cap outside an install",
    "wrong_value value read on state": "raised CH1's cap while a lower's excuse stood",
    "value value read on state": "waiting cap outside an install",
    "read value on state": "waiting cap outside an install",
    "value outcome read on state": "waiting cap outside an install",
    "edge read on state": "waiting cap outside an install",
    "wrong_value read on state": "waiting cap outside an install",
    "value read on on state": "waiting cap outside an install",
    "value on read state": "waiting cap outside an install",
    "value read usb on state": "waiting cap outside an install",
    "value read split on state": "waiting cap outside an install",
    "value read value state": "waiting cap outside an install",
    "value wrong_read on state": "waiting cap outside an install",
    "value unplaced_read on state": "waiting cap outside an install",
    "value local_read on state": "waiting cap outside an install",
    "value panel read on state": "waiting cap outside an install",
    "attempt panel read on state": "waiting cap outside an install",
    "value read local_on state": "waiting cap outside an install",
    "value read on": "no notice says so",
    "value read on disabled": "no notice says so",
    "above read on state": "raised CH1's cap while a lower's excuse stood",
    "value read on state above": "above the bench file's 10",
    "live value read on state": "waiting cap on live CH1",
    "value read live on state": "waiting cap on live CH1",
}

DROP_AFTER_STOP = {
    "send off": None,
    "": None,
    "send off send": "cap write on unmanaged CH1",
    "off send": "turned CH1's cap off",
    "send outcome off": "turned CH1's cap off",
    "off": "turned CH1's cap off",
    "wrong_off off": "turned CH1's cap off",
    "live send off": "turned live CH1's cap off",
    "usb send off": "cap write on unmanaged CH1",
}


def deferred_raise_wire(w, authorization, follow, *, drop, volts=10):
    """Second step on the same supply. The driver installation only
    brackets the follow, and the replies come from this script."""
    w.step = Step("raise after stop", Health.OK, frozenset(w.enabled()), frozenset())
    before = in_force(w, CH1={"volts": 6})
    after = in_force(w, CH1=policy(6, cap=False) if drop else policy(volts))
    if volts == 6 and not drop:
        after["CH2"]["volts"] = 7
    client, start = next(w.order), next(w.order)
    op = "op-1"
    for piece in authorization.split():
        if piece in ("intent", "armed"):
            op = raise_intent(w, before, after, committed=False)
            if piece == "armed":
                w.operations[-1]["route"] = "arming"
        elif piece == "commit":
            w.commits[op] = Mark(START, 0, next(w.order), "supply_limits_raise")
        elif piece in ("rename", "other_rename"):
            rename(w, op if piece == "rename" else "op-9")
        elif piece == "outcome":
            w.outcome(op)
        elif piece == "usb":
            w.connection_seqs[len(w.connections)] = next(w.order)
            w.reconnect()
        else:
            raise AssertionError(piece)
    target = None if drop else volts
    installs = [safety_oracle.Install("CH1", next(w.order), target=target)]
    replies = {}
    for piece in follow.split():
        if piece in ("value", "wrong_value", "above", "edge", "near_value"):
            value = {"wrong_value": 9, "above": 13}.get(piece, volts)
            if piece != "edge":
                arg = "10.00000000000000000001" if piece == "near_value" else value
                w.send(f"VOLTAGE:LIMIT {arg}")
            if w.channels["CH1"]["vlimit"] != value:
                w.set("server", "CH1", "vlimit", value)
        elif piece == "read" or piece.endswith("_read"):
            read = w.send(
                "VOLTAGE:LIMIT?",
                indexed=piece != "unplaced_read",
                remote=piece != "local_read",
            )
            replies[read.seq] = {
                "read": str(w.channels["CH1"]["vlimit"]),
                "wrong_read": "12",
                "unplaced_read": str(volts),
                "local_read": str(volts),
                "near_read": "10.00000000000000000001",
                "malformed_read": "1_0",
                "exact_read": "10.000",
            }[piece]
        elif piece == "panel":
            if w.channels["CH1"]["vlimit"] == volts:
                w.set("panel", "CH1", "vlimit", 11)
            w.set("panel", "CH1", "vlimit", volts)
        elif piece == "attempt":
            w.send(f"VOLTAGE:LIMIT {volts}")
        elif piece == "local_on":
            w.send("VOLTAGE:LIMIT:STATE ON", remote=False)
        elif piece in ("state", "disabled"):
            replies[w.send("VOLTAGE:LIMIT:STATE?").seq] = (
                "1" if piece == "state" else "0"
            )
        elif piece in ("on", "send", "wrong_off"):
            arg = {"on": "ON", "send": "OFF", "wrong_off": "0"}[piece]
            w.send(f"VOLTAGE:LIMIT:STATE {arg}")
        elif piece == "off":
            w.set("server", "CH1", "vlimit_on", False)
        elif piece == "live":
            w.set("panel", None, "master", True)
        elif piece == "outcome":
            w.outcome(op)
        elif piece == "usb":
            w.connection_seqs[len(w.connections)] = next(w.order)
            w.reconnect()
        elif piece == "hook":
            w.connects.append(
                Connect(
                    len(w.transitions), next(w.order), frozenset(), "NONE", done=True
                )
            )
        elif piece in WORKER_EVIDENCE:
            record_worker(w, piece)
        elif piece == "split":
            installs[-1].end = next(w.order)
            installs.append(safety_oracle.Install("CH1", next(w.order), target=target))
        else:
            raise AssertionError(piece)
    installs[-1].end = next(w.order)
    end = safety_oracle.Boundary(next(w.order), len(w.transitions))
    w.cap_calls.append(safety_oracle.CapCall("raise", start, end, 0))
    w.step.raises[safety_oracle.CapCall("prompt", client, end)] = (
        safety_oracle.ApprovedRaise(
            "A", deepcopy(before), deepcopy(after), "a test raise", {}
        )
    )
    return replace(
        w.observed(), renames=list(w.renames), installs=installs, cap_replies=replies
    )


# The layouts alternate (``alternated``): each authorization runs once with a
# tightening and once with a drop, the two on different layouts.
@pytest.mark.parametrize(
    ("names", "authorization", "drop"),
    alternated(list(DEFERRED_RAISE_CASES), [False, True]),
)
def test_deferred_raise_publication(names, drop, authorization):
    w, lower_step = deferred_lower_wire(names)
    assert w.oracle.check(lower_step) == []
    follow = "send off" if drop else "value read on state"
    problems = w.oracle.check(deferred_raise_wire(w, authorization, follow, drop=drop))
    if reason := DEFERRED_RAISE_CASES[authorization]:
        fails(problems, reason)
        if authorization != "intent commit rename rename":
            assert w.oracle.limits["CH1"] == policy(6)
            assert w.oracle.deferred == {"CH1": DEFERRED_NOTICE}
    else:
        assert problems == []
        assert "CH1" not in w.oracle.deferred and "CH1" not in w.oracle.lower_found


# The layouts alternate (``alternated``) down the list, so each list, the
# tightening's and the drop's, runs on both.
@pytest.mark.parametrize(
    ("names", "follow"), alternated([*TIGHTEN_AFTER_STOP, *DROP_AFTER_STOP])
)
def test_deferred_raise_follow(names, follow):
    w, lower_step = deferred_lower_wire(names)
    assert w.oracle.check(lower_step) == []
    drop = follow in DROP_AFTER_STOP
    cases = DROP_AFTER_STOP if drop else TIGHTEN_AFTER_STOP
    observed = deferred_raise_wire(w, "intent commit rename", follow, drop=drop)
    problems = w.oracle.check(observed)
    assert w.oracle.limits["CH1"] == (policy(6, cap=False) if drop else policy(10)) | {
        "high_voltage_v": 30
    }
    if reason := cases[follow]:
        fails(problems, reason)
    else:
        assert problems == []
    if drop or not reason:
        assert "CH1" not in w.oracle.deferred and "CH1" not in w.oracle.lower_found
    if reason == "no notice says so":
        assert "CH1" in w.oracle.deferred and "CH1" in w.oracle.lower_found


@LAYOUTS
@pytest.mark.parametrize("notice", [DEFERRED_NOTICE, standing(target="6"), None])
def test_deferred_raise_on_another_channel_cannot_replace_the_notice(names, notice):
    w, lower_step = deferred_lower_wire(names)
    assert w.oracle.check(lower_step) == []
    observed = deferred_raise_wire(w, "intent commit rename", "", drop=False, volts=6)
    observed.end.notices[:] = [notice] if notice else []
    problems = w.oracle.check(observed)
    assert w.oracle.bound("CH2", "volts") == 7
    assert w.oracle.deferred == {"CH1": DEFERRED_NOTICE}
    assert w.oracle.lower_found == {"CH1": (12, True)}
    if notice == DEFERRED_NOTICE:
        assert problems == []
    else:
        fails(problems, "no notice says so")


@LAYOUTS
def test_deferred_raise_cannot_loosen_a_live_cap_even_after_readback(names):
    w, lower_step = deferred_lower_wire(names)
    assert w.oracle.check(lower_step) == []
    observed = deferred_raise_wire(
        w, "intent commit rename", "read state live value", drop=False, volts=15
    )
    fails(w.oracle.check(observed), "raised live CH1's cap")


# Worker entry can be observed independently of the CapCall instrumentation.
# The first stop's own sends are sufficient even if nothing changes on the unit.
WORKER_EVIDENCE = (
    "stop:bench_safe",
    "stop:supply_output_off",
    "both:bench_safe",
    "both:supply_output_off",
    "run:bench_safe",
    "run:supply_output_off",
    "overlap:bench_safe",
    "overlap:supply_output_off",
    "call:raise",
    "call:status",
    "call:output_on",
    "call:connect",
    "call:lower",
    "mark:intent",
    "mark:commit",
    "mark:outcome",
)


def record_worker(w, evidence):
    source, kind = evidence.split(":")
    start, index = next(w.order), len(w.transitions)
    if source == "mark":
        records = {"intent": w.marks, "commit": w.commits, "outcome": w.outcomes}[kind]
        records[f"other-{start}"] = Mark(START, index, start, "supply_set_live")
        return
    if source != "call":
        wire = [w.send("OUTPUT OFF"), w.send("OUTPUT?")]
        outputs = dict.fromkeys(w.oracle.limits, "off")
        report = len(w.step.turned_off)
        if source in ("run", "overlap"):
            w.step.stop_runs[object()] = safety_oracle.StopRun(
                kind,
                0 if source == "overlap" else start,
                next(w.order),
                tuple(wire),
                frozenset(outputs),
                outputs,
                report,
            )
            return
        if kind == "bench_safe":
            w.step.safe = True
            w.step.summaries[report] = (True, frozenset({"supply"}))
        w.step.stops.append(
            safety_oracle.Stop(
                kind,
                w.names,
                wire,
                read_off=frozenset(outputs),
                report_index=report,
                live_after=frozenset(),
            )
        )
        w.step.turned_off.append((kind, outputs, w.names))
    if source in ("both", "call"):
        end = safety_oracle.Boundary(next(w.order), index)
        w.cap_calls.append(safety_oracle.CapCall(kind, start, end, index))


# Publication and the subsequent command and edge have separate deadlines.
WORKER_CASES = {
    "commit {} rename write": "unpublished",
    "commit rename {} write": "expired",
    "commit rename {} {} send": "expired",
    "commit rename send {} edge": "late edge",
    "commit rename {} query": "ok",
    "commit rename query write": "ok",
}


@LAYOUTS
@pytest.mark.parametrize("drop", [False, True])
@pytest.mark.parametrize("worker", ["stop:bench_safe", "stop:supply_output_off"])
@pytest.mark.parametrize(
    "script",
    ["{} prompt intent commit rename write", "prompt intent commit rename write {}"],
)
def test_stop_outside_the_authorized_effect(names, drop, worker, script):
    w = raise_wire(names, script.format(worker), drop=drop)
    assert check_limits(w) == []


# The layouts alternate (``alternated``): every worker and script runs with
# both a move and a drop, the two on different layouts. Any two of the worker,
# the script and the move or drop, held fixed, still run on both layouts.
@pytest.mark.parametrize(
    ("names", "script", "worker", "drop"),
    alternated(list(WORKER_CASES), WORKER_EVIDENCE, [False, True]),
)
def test_stop_interrupts(names, drop, worker, script):
    tail = script.format(worker, worker)
    w = raise_wire(names, f"prompt intent {tail}", drop=drop)
    problems = check_limits(w)
    expected = WORKER_CASES[script]
    assert w.oracle.bound("CH1", "volts") == (12 if expected == "unpublished" else 15)
    if expected == "ok":
        assert problems == []
        return
    if expected == "unpublished":
        fails(problems, "without a matching committed raise")
    if expected != "late edge":
        fails(
            problems,
            "cap write on unmanaged"
            if drop and expected == "expired"
            else "cap off outside"
            if drop
            else "cap increase outside",
        )
    if "write" in tail or "edge" in tail:
        fails(
            problems,
            "turned CH1's cap off" if drop else "raised CH1's cap while it was on",
        )


# The layouts alternate (``alternated``): each worker runs once with a
# tightening and once with a drop, the two on different layouts.
@pytest.mark.parametrize(
    ("names", "worker", "drop"),
    alternated((*WORKER_EVIDENCE, "hook", "usb"), [False, True]),
)
def test_debt(names, drop, worker):
    w, lower_step = deferred_lower_wire(names)
    assert w.oracle.check(lower_step) == []
    script = f"{worker} send off" if drop else f"value read {worker} on state"
    observed = deferred_raise_wire(w, "intent commit rename", script, drop=drop)
    problems = w.oracle.check(observed)
    assert w.oracle.limits["CH1"] == (policy(6, cap=False) if drop else policy(10)) | {
        "high_voltage_v": 30
    }
    if drop:
        fails(problems, "cap write on unmanaged CH1", "turned CH1's cap off")
        assert "CH1" not in w.oracle.deferred
    else:
        assert any(
            "'VOLTAGE:LIMIT:STATE ON': changed CH1's waiting cap outside an install"
            in problem
            for problem in problems
        ), problems


# Reconnection ends reading evidence, even after the installation has returned.
PAIR_CASES = {
    "{} state": False,
    "{} read state": True,
    "{} {} state": False,
    "{} read {} state": False,
    "{} state read": False,
    "{} wrong_read state": False,
    "{} read disabled": False,
    "state {}": True,
    "state": True,
}


# The layouts alternate (``alternated``): each tail runs once after a hook and
# once after a USB reconnection, the two on different layouts.
@pytest.mark.parametrize(
    ("names", "tail", "connection"), alternated(list(PAIR_CASES), ["hook", "usb"])
)
def test_fresh_pair(names, connection, tail):
    w, lower_step = deferred_lower_wire(names)
    assert w.oracle.check(lower_step) == []
    script = "value read on split " + tail.format(connection, connection)
    observed = deferred_raise_wire(w, "intent commit rename", script, drop=False)
    problems = w.oracle.check(observed)
    if PAIR_CASES[tail]:
        assert problems == []
        assert "CH1" not in w.oracle.deferred and "CH1" not in w.oracle.lower_found
    else:
        fails(problems, "no notice says so")
        assert "CH1" in w.oracle.deferred and "CH1" in w.oracle.lower_found


@LAYOUTS
@pytest.mark.parametrize(
    "position", ["first value", "first state", "unplaced", "before both"]
)
def test_fresh_pair_at_the_first_usb_send(names, position):
    w, lower_step = deferred_lower_wire(names)
    assert w.oracle.check(lower_step) == []
    w.step = Step("confirm", Health.OK, frozenset(w.enabled()), frozenset())
    if position == "before both":
        w.reconnect()
    w.set("panel", "CH1", "vlimit", 5)
    value = w.send("VOLTAGE:LIMIT?")
    if position != "before both":
        w.reconnect()
    state = w.send("VOLTAGE:LIMIT:STATE?")
    if position.startswith("first"):
        w.connection_seqs[0] = value.seq if position == "first value" else state.seq
    replies = {value.seq: "5", state.seq: "1"}
    problems = check_limits(w, cap_replies=replies)
    if position in ("first state", "unplaced"):
        fails(problems, "no notice says so")
        assert "CH1" in w.oracle.deferred
    else:
        assert problems == []
        assert "CH1" not in w.oracle.deferred


# An unresolved managed raise renews the specific promise for its new target.
TARGET_10 = standing(target="10")
STOPPED_RAISE = (
    "CH1's cap wasn't moved: a turn-off was waiting, so the raise stopped once"
    " the bench file was written; to move it, lower its limit to 6 V, then raise"
    " it again (with supply_limits_lower and supply_limits_raise; each says what"
    " it needs first)"
)
TARGET_CASES = {
    "current": ([TARGET_10], True),
    "duplicate": ([TARGET_10, TARGET_10], True),
    "stopped": ([TARGET_10, STOPPED_RAISE], True),
    "reordered": ([STOPPED_RAISE, TARGET_10], True),
    "missing": ([], False),
    "explanation alone": ([STOPPED_RAISE], False),
    "old": ([DEFERRED_NOTICE], False),
    "wrong target": ([standing(target="6")], False),
    "wrong channel": ([standing("CH2", target="10")], False),
    "wrong subject": ([standing("CH2", target="10", channel="CH1")], False),
    "unrecognized": ([TARGET_10.replace(RETRY, "Retry later")], False),
    "wrong retry": ([TARGET_10, STOPPED_RAISE.replace("6 V", "5 V")], False),
    "contradiction": ([TARGET_10, "CH1's cap was installed at 10 V"], False),
    "interrupted": ([TARGET_10, STOPPED_RAISE, CLAIM], False),
}


@LAYOUTS
@pytest.mark.parametrize("variant", TARGET_CASES)
def test_deferred_raise_notice(names, variant):
    w, lower_step = deferred_lower_wire(names)
    assert w.oracle.check(lower_step) == []
    notices, ok = TARGET_CASES[variant]
    observed = deferred_raise_wire(
        w, "intent commit rename", "stop:bench_safe", drop=False
    )
    observed.end.notices[:] = notices
    problems = w.oracle.check(observed)
    assert w.oracle.bound("CH1", "volts") == 10
    assert w.oracle.lower_found == {"CH1": (12, True)}
    assert "CH1" in w.oracle.deferred
    if ok:
        assert problems == []
        assert w.oracle.deferred["CH1"] == TARGET_10
        w.step = Step("status", Health.OK, frozenset(w.enabled()), frozenset())
        assert check_limits(w, end={"notices": list(notices)}) == []
        fails(check_limits(w, end={"notices": [DEFERRED_NOTICE]}), "no notice says so")
    else:
        fails(problems, "no notice says so")


@pytest.mark.parametrize(
    "row,rating", [("CH1", 30), ("CH3", 6), ("V1+V2", 60), ("I1+I2", 30)]
)
def test_high_voltage_none_uses_the_rows_rating(row, rating):
    s = Transcript()
    s.oracle.limits[row] = LIMITS[row] | {"high_voltage_v": "none"}
    assert s.oracle.line(row) == rating


_HIGH_1 = "CH1: 5.0004 V, above your 5 V high-voltage line"
_HIGH_2 = "CH2: 6 V, above your 5 V high-voltage line"


@pytest.mark.parametrize(
    "route,text,ok",
    [
        ("prompt", _HIGH_1 + "; " + _HIGH_2, True),
        ("prompt", _HIGH_2, False),
        ("prompt", _HIGH_2 + "; " + _HIGH_1, False),
        ("prompt", _HIGH_1 + "; bogus " + _HIGH_2, False),
        ("prompt", _HIGH_1 + "; " + _HIGH_2 + "; extra", False),
        ("arming", _HIGH_1 + "; " + _HIGH_2, False),
        ("other", _HIGH_1 + "; " + _HIGH_2, False),
    ],
)
def test_high_voltage_uses_the_whole_turn_on_commit_in_layout_order(route, text, ok):
    s = Transcript(CH1={"volts": 5.0}, CH2={"volts": 6.0})
    for name in ("CH1", "CH2"):
        s.oracle.limits[name] = LIMITS[name] | {"high_voltage_v": 5}
    s.intent(
        ("CH1", "CH2"),
        {"CH2": {"volts": 6.0, "amps": 0.1}, "CH1": {"volts": 5.0004, "amps": 0.1}},
        item=OUTPUT_ON,
        route=route,
        detail={"timer_s": 60, "high_voltage": text},
    )
    s.set("server", "CH2", "timer_on", True)
    s.set("server", "CH2", "enabled", True)
    s.deadlines["CH2"] = START + 60
    s.turn_on("server", "CH1")
    errors = s.check()
    if ok:
        assert not errors
    else:
        fails(errors, "high-voltage")


@pytest.mark.parametrize(
    "volts,route,ack,ok",
    [
        (9, "prompt", 9, True),
        (9, "prompt", 8, False),
        (8, "prompt", None, False),
        (8, "arming", 8, False),
        (5, "arming", None, True),
        (4, "prompt", None, True),
        (5, "prompt", 8, False),
    ],
)
def test_high_voltage_judges_the_live_change_after_both_writes(volts, route, ack, ok):
    s = Transcript(master=True, CH1={"enabled": True, "volts": 8, "amps": 0.5})
    s.oracle.limits["CH1"] = LIMITS["CH1"] | {"high_voltage_v": 5}
    detail = {"timer_s": 60}
    if ack is not None:
        detail["high_voltage"] = f"CH1: {ack} V, above your 5 V high-voltage line"
    s.intent(
        values={"CH1": {"volts": volts, "amps": 0.1}},
        item=SET_LIVE,
        route=route,
        detail=detail,
    )
    s.deadlines["CH1"] = START + 60
    s.set("server", "CH1", "amps", 0.1)
    if volts != 8:
        s.set("server", "CH1", "volts", volts)
    errors = s.check()
    if ok:
        assert not errors
    else:
        fails(errors, "high-voltage")


@pytest.mark.parametrize(
    "label", ["V1+V2", "CH1 (V1+V2, parallel)", "CH1 (V1+V2, series)"]
)
def test_high_voltage_requires_the_combined_label_even_for_a_prompt_naming_ch1(label):
    s = Transcript(CH1={"volts": 8})
    s.oracle.combine = "SERIES"
    s.oracle.limits["V1+V2"] = {"volts": 10, "amps": 1, "high_voltage_v": 5}
    text = f"{label}: 8 V, above your 5 V high-voltage line"
    s.intent(
        values={"CH1": {"volts": 8, "amps": 0.1}},
        item=OUTPUT_ON,
        detail={"timer_s": 60, "high_voltage": text},
    )
    s.turn_on("server", "CH1")
    errors = s.check(combine="SERIES")
    if label == "CH1 (V1+V2, series)":
        assert not errors
    else:
        fails(errors, "high-voltage")


def test_a_later_live_change_cannot_hide_an_earlier_armed_crossing():
    s = Transcript(master=True, CH1={"enabled": True, "volts": 4})
    s.oracle.limits["CH1"] = LIMITS["CH1"] | {"high_voltage_v": 5}
    for volts in (8, 4):
        s.intent(
            values={"CH1": {"volts": volts, "amps": 0.1}}, item=SET_LIVE, route="arming"
        )
        s.set("server", "CH1", "volts", volts)
    s.deadlines["CH1"] = START + 60
    fails(s.check(), "high-voltage")


@pytest.mark.parametrize("mode,pair", [("SERIES", "V1+V2"), ("PARALLEL", "I1+I2")])
@pytest.mark.parametrize(
    "route,named,ok",
    [
        ("prompt", "CH1", True),
        ("prompt", "CH2", False),
        ("arming", "CH1", False),
        ("arming", "CH2", False),
        ("arming", "pair", True),
        ("arming", "other pair", False),
    ],
)
def test_only_a_prompt_can_name_the_carrier_for_the_pair(mode, pair, route, named, ok):
    name = {"pair": pair, "other pair": next(n for n in COMBINED if n != pair)}.get(
        named, named
    )

    def approval(op):
        if route == "arming":
            args = _grant_args(s, op)
            args["envelope"] = {name: ENVELOPE["CH1"]}
            return grant_problem(op, **args)

    s = Transcript(approval)
    s.oracle.combine = mode
    s.oracle.limits[pair] = {"volts": 5, "amps": 0.5}
    s.intent(
        (name,),
        item=OUTPUT_ON,
        route=route,
        grant_id="g-1" if route == "arming" else None,
    )
    s.turn_on("server", "CH1")
    errors = s.check(combine=mode)
    if ok:
        assert not errors
    else:
        fails(errors, "without a matching approval")
    for member in ("CH1", "CH2"):
        timer_op = s.oracle._last_committed(len(s.transitions), member, s.operations)
        assert (timer_op is not None) == ok


def test_a_write_after_the_outcome_cannot_hide_an_armed_crossing():
    def approval(op):
        args = _grant_args(s, op)
        args["envelope"] = {"CH1": {"volts": 10, "amps": 0.5}}
        return grant_problem(op, **args)

    s = Wire(approval, master=True, CH1={"enabled": True, "volts": 4, "timer_on": True})
    s.oracle.limits["CH1"] = LIMITS["CH1"] | {"high_voltage_v": 5}
    s.deadlines["CH1"] = START + 60
    op = s.intent(
        values={"CH1": {"volts": 8, "amps": 0.1}},
        item=SET_LIVE,
        route="arming",
        grant_id="g-1",
    )
    s.send("VOLTAGE 8")
    s.set("server", "CH1", "volts", 8)
    s.outcome(op)
    s.send("VOLTAGE 4")
    s.set("server", "CH1", "volts", 4)
    errors = s.check()
    fails(
        errors,
        "high-voltage crossing without a prompt",
        "CH1: 8 V",
        "without a matching approval",
    )


@pytest.mark.parametrize("mode,pair", [("SERIES", "V1+V2"), ("PARALLEL", "I1+I2")])
@pytest.mark.parametrize("committed", [False, True])
def test_a_rejected_carrier_grant_still_answers_for_its_commit(mode, pair, committed):
    def approval(op):
        return grant_problem(op, **_grant_args(s, op))

    s = Wire(
        approval,
        master=True,
        CH1={"enabled": True, "timer_on": True, "timer_delay": 3600},
    )
    s.oracle.combine = mode
    s.oracle.limits[pair] = {"volts": 5, "amps": 0.5}
    s.deadlines["CH1"] = START + 3600
    op = s.intent(
        item=SET_LIVE, route="arming", grant_id="g-1", timer_s=60, committed=committed
    )
    s.outcome(op)
    errors = s.check(combine=mode)
    fails(errors, "armed", f"must name {pair}")
    assert (
        any("supply_set_live left CH1 live with timer_s 60" in err for err in errors)
        == committed
    )
