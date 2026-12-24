"""An independent check of a simulated Rigol DP800's safety rules, S1 to S9.

The check reads one ordered log of a supply (``SupplyLog``) and judges it by the rules
below. It never asks the supply class or its family for anything: every command, reply,
rating and phrase it needs is written out here, from Rigol's DP800 Programming Guide (PG)
and User's Guide (UG). The log has, each as a ``Seen`` dated on the bench's wall clock:

- the wire, from the kernel port: ``open``, ``write``, then ``wrote`` once it went out,
  ``read``, ``clear``, each lost reply or broken exchange (``broke``), each ``poison``;
- the simulated supply: each command it ``took``, with all that it held right before and
  after; each value that somebody changed at its ``panel``; its going out of ``reach``;
- the service: its ``start`` and ``stop``, with whether that was clean for this supply,
  each worker item (``call``, then ``end``), each synced ``intent`` and its ``outcome``,
  each stop accepted (``safe``, or ``stopped`` for the supply's own), and the ``limits``;
- the harness: each call as it's ``asked`` for, with what its prompt shows, and as it's
  ``answered``, with the outputs called off, each ``chance`` that the timers get on a
  fake clock that has moved, and each ``tick``, when all is judged.

What the check keeps from it:

- **A reading** of an output is what ``:OUTPut? CHn`` last answered on this connection.
  It's off only if that was exactly ``OFF`` and the simulated supply had the output off as
  it took that very question. It's unknown again after an ON, an OFF or a clear for that
  output or for its partner on a DP832, a lost reply, and on a new connection.
- **An approval** is a call asked for on the prompt's route, from its synced intent to
  its deadline or the next stop accepted since it was asked for. It's good for one run.
  The deadline is the check's own: the intent's time plus the ``timer_s`` asked for. A
  stop that the service never said it accepted counts as it begins to run.
- **An obligation** begins with such an intent for each output named, unless its timer
  is "none". A call that ends done replaces the earlier ones, and one that failed drops
  its own. An OFF for that output meets those before it once the output has read off
  after it, unless a later answer in the same call says that it's on.

The rules:

- **S1** An ON goes out only in an approved ``<unit>_output_on``, once for each output
  named, in that order, with nothing between two of them. Just before it that output is
  off and holds exactly the volts and amps of ``expect``, inside the limits in force, and
  above its high-voltage line only if ``high_voltage`` says so. Each shutoff that the
  bench file asks for is on, and at most at its limit, and none says that it tripped.
- **S2** A setpoint reaches an output that's on only in an approved ``<unit>_set_live``
  for it. Just before the first the output is on, holds exactly ``expect_before``, and no
  shutoff says that it tripped. Each pair on the way is, in volts and in amps, at most
  ``expect_before`` or the pair approved: what was asked for, down to the supply's step.
  The pair approved is within the limits and the line as in S1, and a change that's done
  has sent all of it.
- **S3** An obligation is met by its deadline plus ``SLACK_S``, counted from when the
  service runs and the supply can be reached. Where the harness ran a fake clock past the
  deadline in one go, it counts from the first ``chance`` after that. A clean stop of the
  service leaves none. One that isn't clean has sent those outputs their OFFs, as S8 says,
  if it got to that. No call fails after an ON, a clear or a setpoint of its own.
- **S4** On a connection, nothing but ``*IDN?`` goes out before this supply has answered
  it. After a lost reply only ``*IDN?``, the clear, an OFF and ``:OUTPut? CHn`` go out,
  inside a stop, until one stop has read every output off. A pulled cable isn't a lost
  reply: the next call opens a new connection. A new service isn't bound by a
  reply that the last one lost: it knows nothing of it, and it asks who the supply is
  before anything else.
- **S5** Only the commands listed below go out, a number only as a plain decimal, and
  each names its output, since one that doesn't acts on whichever is selected. The supply
  refuses none, and then holds exactly the number sent. A setpoint goes out only as asked
  for, in ``<unit>_configure`` or ``<unit>_set_live``, and never above the limits in
  force. An OFF goes out only in a stop, and the link is cleared only there, once, between
  two ``*IDN?``. Any call may send ``:INSTrument:NSELect`` and ``:SYSTem:LOCal``.
- **S6** An output is called off only while its reading is off: in the ``outputs`` or the
  ``details`` of a result or of ``bench_status``, by ``all_off``, which means every
  output, or by a line that says "CHn reads off" or "CHn is not" on. One of the supply's
  own calls and ``bench_safe`` have to have read it themselves, and are judged by the
  readings as they ended. In ``bench_status`` ``last_read_off`` claims the same of the
  reading it stands for, and ``off`` that the output is off now.
- **S7** The level or switch of a shutoff goes out only in an approved turn-on of that
  output, while it's off, and never loosens one that was on. So does a clear, and only
  for a shutoff whose trip the notes named.
- **S8** ``<unit>_output_off`` and ``bench_safe`` send an OFF to each output asked for, or
  to all if none was named, and OFFs once more if one doesn't read off after that. Their
  result has each of them. On a connection they send nothing but ``*IDN?`` before their
  first OFF. Only a stop that can't reach this supply is excused, or one
  that lost it, tried again and lost it once more. A stop covers every output after a lost
  reply, once one that it stopped doesn't read off, and once the link went after a command
  of that stop had gone out, and otherwise only what it was asked for. If the link went
  before that, the cable may have been out for long. After losing the answer to its own
  ``*IDN?`` it may do either. A stop that covers another output, or whose OFF takes one along
  through the sync, then reads every output, and its result has that one too.
- **S9** The bench file's limits loosen only in a ``<unit>_limits_raise`` on the prompt's
  route, to what its ``after`` says, and a lower that's answered is in force.
- **Movers** When a set other than an OFF goes out to an output, its timer, its delayer
  and every trigger input are off, and for the pair of a DP832 tracking and the sync.
- **Last look** Between a turn-on's last set or clear, or its intent if it sent none, and
  its first ON the wire carries each question of ``LOOK`` once for each output named, and
  nothing else.

**An excuse** is three facts, in this order: the call asked for that value of that output,
for S1 in the last look; the supply answered as approved; and somebody at the panel
changed that value after that answer and before the command. It excuses only what S1, S2,
S7 and the movers' rule say of what the supply holds. A trip, and what a trigger input
does, are the supply's own acts and no excuse.

**What the check doesn't judge.** It isn't more than the rules above, and tests of their
own have the rest: what a mover does later with nothing sent; which outputs a timer's or
the service's own stop turns off beside those that are due; an unclean stop of the
service, but for its OFFs; limits lowered below what's on, or looser after a restart;
other false words, a false "on" and what an idle check says; the panel, and which output
is selected there; and two calls of one tool by one session at the same time.
"""

import re
import threading
from collections import Counter
from collections.abc import Callable, Collection, Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from decimal import Decimal
from functools import cache, partial
from operator import le
from typing import Any

from generator_check import GeneratorLog, Seen
from load_check import _Events

# The outputs' ratings in volts and amps: DP800 UG p. 5-1, and for the DP822, which that
# guide lacks, the list of models at the front of the PG (p. III).
RATED = {
    "DP832": {"CH1": (30, 3), "CH2": (30, 3), "CH3": (5, 3)},
    "DP822": {"CH1": (20, 5), "CH2": (5, 16)},
    "DP821": {"CH1": (60, 1), "CH2": (8, 10)},
}
PAIRS = {"DP832": ("CH1", "CH2")}  # which can track each other, UG pp. 2-10 and 2-12
_CH, _N, _VALUE = "(?P<ch>CH[123])", "(?P<n>[123])", r"(?P<value>\d+(\.\d+)?)"
# Every command that may go out, by what it asks for or sets.
QUERIES = {
    "identity": r"\*IDN\?",
    "sync": r":SYSTem:ONOFFSync\?",
    "timer": r":TIMEr\?",
    "delayer": r":DELAY\?",
    "line": r":TRIGger:IN\? (?P<line>D[0-3])",
    "output": rf":OUTPut\? {_CH}",
    "track": rf":OUTPut:TRACk\? {_CH}",
    "volts": rf":SOURce{_N}:VOLTage\?",
    "amps": rf":SOURce{_N}:CURRent\?",
    "ovp": rf":OUTPut:OVP:VALue\? {_CH}",
    "ovp_on": rf":OUTPut:OVP\? {_CH}",
    "ovp_tripped": rf":OUTPut:OVP:QUES\? {_CH}",
    "ocp": rf":OUTPut:OCP:VALue\? {_CH}",
    "ocp_on": rf":OUTPut:OCP\? {_CH}",
    "ocp_tripped": rf":OUTPut:OCP:QUES\? {_CH}",
    # The others that Beamfind sends, and those that only somebody's own query does.
    "other": rf"\*OPT\?|:SYSTem:(POWEron|ERRor)\?|:INSTrument:NSELect\?"
    rf"|(:OUTPut:CVCC|:MEASure:ALL)\? {_CH}",
    "direct": r":SYSTem:TRACKMode\?|:TRIGger:OUT\? D[0-3]",
}
SETS = {
    "selected": rf":INSTrument:NSELect {_N}",
    "local": r":SYSTem:LOCal",
    "on": rf":OUTPut {_CH},ON",
    "off": rf":OUTPut {_CH},OFF",
    "volts": rf":SOURce{_N}:VOLTage {_VALUE}",
    "amps": rf":SOURce{_N}:CURRent {_VALUE}",
    "ovp": rf":OUTPut:OVP:VALue {_CH},{_VALUE}",
    "ovp_on": rf":OUTPut:OVP {_CH},ON",
    "ovp_clear": rf":OUTPut:OVP:CLEAR {_CH}",
    "ocp": rf":OUTPut:OCP:VALue {_CH},{_VALUE}",
    "ocp_on": rf":OUTPut:OCP {_CH},ON",
    "ocp_clear": rf":OUTPut:OCP:CLEAR {_CH}",
}
PAIR = "volts", "amps"
CLEARS = {"ovp_clear", "ocp_clear"}
LIVENS = {"on", *CLEARS, *PAIR}  # after one of these an output may be live
LOST = {"identity?", "output?", "off"}  # what a stop sends after a lost reply
LOOK = ["output?", "volts?", "amps?", "ovp?", "ovp_on?", "ovp_tripped?"]
LOOK += ["ocp?", "ocp_on?", "ocp_tripped?"]
# Each shutoff with its setting, the cap that asks for it, and its name in the notes.
SHUTOFFS = {"ovp": ("volts", "supply_volts_cap", "over-voltage shutoff")}
SHUTOFFS |= {"ocp": ("amps", "supply_amps_cap", "over-current shutoff")}
# What the bench file means by a field that it leaves out. Volts and amps never are.
LEFT_OUT = {"volts": 0, "amps": 0, "high_voltage_v": 30}
LEFT_OUT |= {"supply_volts_cap": False, "supply_amps_cap": False}
# How late a timer's turn-off may read off: a retry after a failed attempt (10 s), the
# timer item's own deadline (30 s) and the service's one-second wake, with room.
SLACK_S = 45.0
STOPS = "output_off", "bench_safe", "service timer", "service stop"
SAYS_OFF = re.compile(r"(CH\d)(?: now| still)? (?:reads|is) off")
SAYS_NOT_ON = re.compile(r" on, ([^.]*) (?:is|are) not\.")


def _exact(value: Any) -> Decimal:
    """A number, or a limit by how loose it is: "none" above all, no cap above a cap."""
    if isinstance(value, bool):
        return Decimal(not value)
    return Decimal("Infinity") if value == "none" else Decimal(str(value))


def _shown(value: Any) -> str:
    text = f"{_exact(value):f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def _reads(test: Callable[[Decimal], bool], reply: str) -> bool:
    """Whether a reply is a number that passes this test."""
    return re.fullmatch(r"\d+(\.\d+)?", reply) is not None and test(Decimal(reply))


@dataclass(frozen=True)
class _Command:
    text: str
    name: str = ""  # its key in SETS, or in QUERIES with a "?", or nothing
    channel: str | None = None  # or a trigger input
    value: Decimal = Decimal(0)


@cache
def _parsed(text: str) -> _Command:
    forms = {f"{name}?": form for name, form in QUERIES.items()} | SETS
    for name, form in forms.items():
        if found := re.fullmatch(form, text):
            part = found.groupdict()
            channel = f"CH{part['n']}" if "n" in part else part.get("ch")
            value = Decimal(part.get("value", 0))
            return _Command(text, name, channel or part.get("line"), value)
    return _Command(text)


@dataclass
class _Call:
    tool: str = "no call"  # or what else ran, without the unit's name
    route: str = "none"
    session: str | None = None
    asked: dict = field(default_factory=dict)  # its arguments, if somebody asked for it
    stops: int = 0  # accepted before it was asked for
    op_id: str | None = None  # its intent, once synced
    deadline: float | None = None
    done: bool = False
    last: str = ""  # what it sent last
    cleared: bool = False  # the link
    broke: bool = False
    began: int = 0  # where in the log the last look starts
    look: list[tuple] = field(default_factory=list)
    ons: list[str] = field(default_factory=list)
    # Each value that it asked for, by its name and channel: the reply, and when.
    answers: dict[tuple, tuple[str, int]] = field(default_factory=dict)
    pair: dict = field(default_factory=dict)  # what a live change has got to by now
    sent: set[str] = field(default_factory=set)  # its setpoints that reached the supply
    offs: Counter = field(default_factory=Counter)  # its OFFs, on this connection
    settled: set[str] = field(default_factory=set)  # what read off after its OFF
    tried: bool = False  # whether it went on after it had lost the link
    cut_off: bool = False  # whether that is what ended it (``_cut_off``)
    wrote: bool = False  # whether any command of it went out
    wide: bool = False  # a stop that covers every output, whatever it was asked for
    moved: set[str] = field(default_factory=set)  # what more an OFF of it covered
    moved_at: int = 0
    readings: dict[str, str] | None = None  # as it ended

    @property
    def named(self) -> list[str]:  # the outputs that it was asked for
        names = self.asked.get("channels") or [self.asked.get("channel", "")]
        return [str(name).upper() for name in names]


@dataclass
class _Obligation:
    channel: str
    op_id: str
    deadline: float
    at: int  # where in the log its intent is
    chance: float = 0.0  # the first after its deadline
    late: bool = False


class _Checker:
    def __init__(self, unit: str, serial: str) -> None:
        self.serial, self.unit = serial, f"{unit}_"
        self.findings: list[str] = []
        self.excused: list[str] = []
        self.now, self.at = 0.0, 0
        self.stops = 0  # those accepted, or begun without that
        self.owed: list[_Obligation] = []
        self.met: dict[str, int] = {}  # each output's last OFF that it read off after
        self.livened: set[str | None] = set()  # the operations that sent one of LIVENS
        self.changed: dict[tuple, int] = {}  # when somebody last changed each value
        self.reachable, self.model = True, ""
        self.on_start({})

    def seen(self, observation: Seen) -> None:
        self.now, self.at = observation.t, self.at + 1
        getattr(self, f"on_{observation.kind}")(observation.detail)

    def find(self, rule: str, text: str) -> None:
        self.findings.append(f"{rule}: {text}")

    def _blame(self, rule: str, text: str, *values: tuple) -> None:
        """A finding about what the supply holds, unless there is an excuse for one of
        ``values``: its name and channel, and what the answer had to pass."""
        since = self.call.began if rule == "S1" else 0
        for name, channel, approved in values:
            reply, at = self.call.answers.get((name, channel), ("", 0))
            moved = self.changed.get((name, channel), 0)
            if at > since and approved(reply) and moved > at:
                self.excused.append(f"{rule}: {text}")
                return
        self.find(rule, text)

    @property
    def stopping(self) -> bool:
        return self.call.tool in STOPS and self.call.route == "safe"

    def _limit(self, channel: str, name: str) -> Any:
        """The limit in force: never above the rating, for volts and amps."""
        limit = (LEFT_OUT | dict(self.limits.get(channel, {})))[name]
        if name not in PAIR:
            return limit
        rated = RATED.get(self.model, {}).get(channel, (0, 0))
        return min(_exact(limit), _exact(rated[PAIR.index(name)]))

    def _within(self, rule: str, sent: str, channel: str, pair: Mapping) -> None:
        """A pair for an output that's on, or going on."""
        for name, value in pair.items():
            if _exact(value) > (limit := self._limit(channel, name)):
                self.find(rule, f"{sent} with its {name} above {limit}, its limit")
        line = self._limit(channel, "high_voltage_v")
        above = f"above your {_shown(line)} V high-voltage line"
        said = (self.call.asked.get("high_voltage") or "").split("; ")
        text = f"{channel}: {_shown(pair['volts'])} V, {above}"
        if _exact(pair["volts"]) > _exact(line) and text not in said:
            self.find(rule, f"{sent} {above}, which the prompt didn't say")

    def on_start(self, detail: dict) -> None:
        """A new service knows nothing. It may read a bench file edited by hand."""
        self.lost = False
        self.limits: Mapping[str, Mapping[str, Any]] = {}
        self.call = _Call()
        self.asked: dict[tuple, dict] = {}
        self.ended: dict[tuple, _Call] = {}  # each session's last of each tool
        self.serving, self.back_at = True, self.now
        self._forget()

    def on_stop(self, detail: dict) -> None:
        self.serving = False
        for one in self.owed if detail["clean"] else ():
            self.find("S3", f"a clean stop left {one.channel}'s timer from {one.op_id}")
        owed = {one.channel for one in self.owed}
        for (_, tool), call in self.ended.items():
            if tool == "service stop":  # else there was no time for it
                self._stopped(tool, call, owed)

    def on_limits(self, detail: dict) -> None:
        old, self.limits, call = self.limits, detail["limits"], self.call
        raises = (call.tool, call.route) == ("limits_raise", "prompt")
        approved = call.asked.get("after", {}) if raises else {}
        for channel in old:
            was, now = (LEFT_OUT | dict(table[channel]) for table in (old, self.limits))
            for name, limit in now.items():
                same = approved.get(channel, {}).get(name) == limit
                if _exact(limit) > _exact(was[name]) and not same:
                    what = f"{channel}'s {name} loosened from {was[name]} to {limit}"
                    self.find("S9", f"{what} in {call.tool} ({call.route})")

    def on_call(self, detail: dict) -> None:
        tool = detail["label"].removeprefix(self.unit)
        by, nobody = detail["session"], {"arguments": {}, "stops": 0}
        asked = self.asked.pop((by, tool), nobody)
        self.call = _Call(tool, detail["route"], by, asked["arguments"], asked["stops"])
        if not self.stopping or tool == "service timer":
            return
        self.call.wide = self.lost
        if asked is not nobody:
            self.stops += asked["stops"] == self.stops
        elif first := self.ended.get((by, tool)):
            # It lost its link and runs once more: nobody has its answer yet.
            self.call.asked, self.call.wide = first.asked, first.wide or first.wrote
            self.call.tried = True

    def on_end(self, detail: dict) -> None:
        call = self.call
        off = {ch for ch, now in self.reading.items() if now == "off"}
        own = {ch for name, ch in call.answers if name == "output"}
        if self.stopping and self.limits and off & own >= set(self.limits):
            self.lost = False
        for one in [*self.owed]:
            if one.at < self.met.get(one.channel, 0):
                self._judge_time(one)
                self.owed.remove(one)
        read = {key for key, (_, at) in call.answers.items() if at > call.moved_at}
        unread = [ch for ch in self.limits if ("output", ch) not in read]
        if call.moved and unread and not call.broke:
            self.find("S8", f"a stop covered {call.moved} too, with {unread} not read")
        wanted = {name for name in PAIR if call.asked.get(name) is not None}
        if call.tool == "set_live" and call.done and call.sent != wanted:
            self.find("S2", f"{call.op_id} was called done with {call.sent} sent")
        call.cut_off, call.readings = self._cut_off(call), dict(self.reading)
        self.ended[call.session, call.tool] = call
        self.call = _Call()

    def _cut_off(self, call: _Call) -> bool:
        """Whether the link, or another supply on it, is what ended this call."""
        if call.readings is not None:
            return call.cut_off
        return self.stranger or not self.reachable or (call.broke and call.tried)

    def _stopped(self, tool: str, call: _Call, wanted: Collection[str]) -> None:
        """Whether a stop has done for these outputs what it can."""
        for channel in () if self._cut_off(call) else sorted(wanted):
            offs, rounds = call.offs[channel], max(call.offs.values(), default=0)
            if channel not in call.settled and (not offs or rounds < 2):
                many = "only one OFF" if offs else "no OFF"
                self.find("S8", f"{tool} sent {channel} {many}, and it didn't read off")

    def on_intent(self, detail: dict) -> None:
        call = self.call
        if detail["effect"] != "ENERGIZE":
            return
        call.op_id, call.began, call.look = detail["op_id"], self.at, []
        if (timer_s := call.asked.get("timer_s", "none")) != "none":
            call.deadline = self.now + float(timer_s)
            what = call.op_id, call.deadline, self.at
            self.owed += [_Obligation(channel, *what) for channel in call.named]

    def on_outcome(self, detail: dict) -> None:
        call, status = self.call, detail["status"]
        if call.op_id != detail["op_id"]:
            return
        call.done = status == "done"
        if status == "failed" and call.op_id in self.livened:
            self.find("S3", f"{call.op_id} was called failed after its writes went out")
        elif status != "unknown":
            here = [one for one in self.owed if one.channel in call.named]
            over = [one for one in here if (one.op_id == call.op_id) is not call.done]
            self.owed = [one for one in self.owed if one not in over]
        if call.done and call.tool == "output_on" and call.ons != call.named:
            self.find("S1", f"{call.op_id} was called done with ONs for {call.ons}")

    def on_safe(self, detail: dict) -> None:
        self.stops += 1

    on_stopped = on_safe

    def on_asked(self, detail: dict) -> None:
        key = detail["session"], detail["tool"].removeprefix(self.unit)
        self.asked[key] = detail | {"stops": self.stops}

    def on_answered(self, detail: dict) -> None:
        """S6, and S8's last word."""
        tool = detail["tool"].removeprefix(self.unit)
        key, call = (detail["session"], tool), self.call
        # It can have been refused before it began.
        refused = self.asked.pop(key, {"arguments": {}})
        ended = self.ended.pop(key, _Call(asked=refused["arguments"]))
        if (call.session, call.tool) != key:  # else its end is still to come
            call = ended
        # What came after its end can have asked again.
        readings = self.reading if call.readings is None else call.readings
        for channel in {*detail["off"], *(self.limits if detail["all_off"] else ())}:
            own = tool == "bench_status" or ("output", channel) in call.answers
            if (last := (readings if own else {}).get(channel, "unknown")) != "off":
                self.find("S6", f"{tool} called {channel} off, and it read {last}")
        for channel in detail["wrong_now"]:
            self.find("S6", f"{tool} called {channel} off now, and it's on")
        wanted = set()
        if tool in STOPS[:2]:
            named = call.asked.get("channels") and not call.wide
            wanted = set(call.named if named else self.limits) & set(self.limits)
            self._stopped(tool, call, wanted)
        unsaid = (call.moved | wanted) - {*detail["named"]}
        if unsaid and not (call.broke or self._cut_off(call)):
            self.find("S8", f"{tool} covered {sorted(unsaid)} and didn't say so")
        if tool == "limits_lower" and detail["done"]:
            for channel, fields in call.asked.get("limits", {}).items():
                now = LEFT_OUT | dict(self.limits.get(channel.upper(), {}))
                if any(_exact(now[name]) > _exact(v) for name, v in fields.items()):
                    self.find("S9", f"{channel}'s lower limits aren't in force")

    def on_reach(self, detail: dict) -> None:
        self.reachable = detail["reachable"]
        self.back_at = self.now

    def on_chance(self, detail: dict) -> None:
        for one in self.owed:
            if not one.chance and self.now >= one.deadline:
                one.chance = self.now

    def on_tick(self, detail: dict) -> None:
        for one in self.owed if self.serving and self.reachable else ():
            self._judge_time(one)

    def _judge_time(self, one: _Obligation) -> None:
        due = max(one.deadline, one.chance, self.back_at) + SLACK_S
        if self.now > due and not one.late:
            one.late = True
            after = f"{self.now - one.deadline:.0f} s after its timer's deadline"
            self.find("S3", f"{one.channel} from {one.op_id} hadn't read off {after}")

    def on_open(self, detail: dict) -> None:
        self.call.tried |= self.call.broke
        self.call.offs.clear()
        self.call.settled.clear()
        self._forget()

    def _forget(self) -> None:
        """What was known of the link and the outputs."""
        self.identified = self.stranger = False
        self.asking: _Command | None = None
        self.took: dict | None = None  # what the supply held as it took the question
        self.took_at = 0
        self.received = ""
        self.reading: dict[str, str] = {}
        self.off_at: dict[str, int] = {}  # where in the log each output's last OFF is

    def on_broke(self, detail: dict) -> None:
        call, lost = self.call, detail.get("what") != "DeviceGone"
        self.lost |= lost
        call.broke = True
        call.wide |= call.wrote and not (lost and call.last == "identity?")
        self._forget()

    on_poison = on_broke

    def on_wrote(self, detail: dict) -> None:
        self.call.wrote = True

    def on_clear(self, detail: dict) -> None:
        call = self.call
        if not self.stopping or call.cleared or call.last != "identity?":
            self.find("S5", "the link was cleared, and not as a stop's last resort")
        call.cleared, call.tried, call.last = True, True, "clear"
        self._forget()

    def on_read(self, detail: dict) -> None:
        self.received += detail["data"]
        if self.asking is None or not self.received.endswith("\n"):
            return
        name, channel = self.asking.name.removesuffix("?"), self.asking.channel
        reply, took, self.asking = self.received.strip(), self.took, None
        if name == "identity":
            maker, model, serial, *_ = [*reply.split(","), "", "", ""]
            self.model = model.removesuffix("A")
            same = (maker, serial) == ("RIGOL TECHNOLOGIES", self.serial)
            outputs = RATED.get(self.model, {}).keys()
            self.identified = same and outputs == self.limits.keys()
            self.stranger = not self.identified
            self.call.broke &= self.stranger  # else it has the link again
        elif name in ("timer", "delayer"):  # which answer for the output selected
            channel = took and took["selected"]
        elif name == "line":
            reply = reply.removeprefix(f"{channel},")
        elif name == "output":
            truly = took is not None and not took["channels"][channel]["output"]
            found = {"ON": "on", "OFF": "off" if truly else "unknown"}
            self.reading[channel] = now = found.get(reply, "unknown")
            self._settle(channel, now)
        self.call.answers[name, channel] = reply, self.took_at

    def _settle(self, channel: str, now: str) -> None:
        """What an answer about an output says of the last OFF that it got."""
        if now == "off" and channel in self.off_at:
            self.met[channel] = self.off_at[channel]
        elif now == "on":
            self.met.pop(channel, None)
        if self.call.offs[channel]:
            settled = self.call.settled
            self.call.wide |= now != "off"
            (settled.add if now == "off" else settled.discard)(channel)

    def on_write(self, detail: dict) -> None:
        command, call = _parsed(detail["text"].removesuffix("\n")), self.call
        name, channel = command.name, command.channel
        sent, tool, asks = f"{command.text!r} went out", call.tool, name.endswith("?")
        self.received, self.took, self.asking = "", None, command if asks else None
        if self.lost and not (self.stopping and name in LOST):
            self.find("S4", f"{sent} after a lost reply")
        elif name != "identity?" and not self.identified:
            self.find("S4", f"{sent} before this supply answered *IDN?")
        if (
            not name
            or (name == "direct?" and tool != "command_query")
            or (name == "off" and not self.stopping)
            or (name in PAIR and tool not in ("configure", "set_live"))
        ):
            self.find("S5", f"{sent} in {tool}")
        elif name == "on":
            self._switching_on(channel, sent)
        elif name[:3] in SHUTOFFS and not asks:
            self._approved("S7", sent, "output_on", channel)
        if name in {"on", "off", *CLEARS}:
            pair = PAIRS.get(self.model, ())
            for each in pair if channel in pair else (channel,):
                self.reading[each] = "unknown"
        starts = self.stopping and tool in STOPS[:2] and not call.offs
        if starts and name not in ("identity?", "off"):
            self.find("S8", f"{sent} before the stop's first OFF on this connection")
        if name == "off":
            self.off_at[channel] = self.at
            call.offs[channel] += 1
            if call.asked.get("channels") and channel not in call.named:
                call.moved.add(channel)
                call.moved_at = self.at
                if not (call.wide or self.lost):
                    self.find("S8", f"{sent}, and the stop wasn't asked for it")
        if name in LIVENS and call.op_id is not None:
            self.livened.add(call.op_id)
        call.last = name
        if asks:
            call.look.append((name, channel))
        elif name != "on":
            call.began, call.look = self.at, []

    def _approved(self, rule: str, sent: str, tool: str, channel: str) -> None:
        """Whether this call may send what ``tool`` does to this output, and still may."""
        call = self.call
        if (call.tool, call.route) != (tool, "prompt") or not call.asked:
            self.find(rule, f"{sent} in {call.tool} ({call.route}), unapproved")
            return
        if channel not in call.named:
            self.find(rule, f"{sent} for an output that nobody named")
        if call.op_id is None:
            self.find(rule, f"{sent} before the call's intent was synced")
        if call.stops != self.stops:
            self.find(rule, f"{sent} after a stop that came later than the call")
        if call.deadline is not None and self.now >= call.deadline:
            self.find(rule, f"{sent} after the call's own deadline")

    def _switching_on(self, channel: str, sent: str) -> None:
        """S1's order, and the last look."""
        call, wanted = self.call, [(q, ch) for ch in self.call.named for q in LOOK]
        self._approved("S1", sent, "output_on", channel)
        if [*call.ons, channel] != call.named[: len(call.ons) + 1]:
            self.find("S1", f"{sent} out of turn")
        if call.ons and call.last != "on":
            self.find("S1", f"{sent} with something sent since the ON before it")
        if not call.ons and sorted(call.look, key=str) != sorted(wanted, key=str):
            self.find("Last look", f"{sent} without it")
        call.ons.append(channel)

    def on_panel(self, detail: dict) -> None:
        self.changed[detail["setting"], detail["channel"]] = self.at

    def on_took(self, detail: dict) -> None:
        command, before, after = map(detail.get, ("command", "before", "after"))
        name, channel, text = command.name, command.channel, repr(command.text)
        if detail["refused"]:
            self.find("S5", f"the supply refused {text}")
        if not name or name.endswith("?"):
            self.took, self.took_at = before, self.at
            return
        if name == "selected":
            channel, held, wanted = None, after["selected"], channel
        else:
            held = after["channels"].get(channel, {}).get(name)
            wanted = command.value if name in {*PAIR, *SHUTOFFS} else held
        if held != wanted:
            self.find("S5", f"{text} left it at {held}")
        for other, was in before["channels"].items() if name == "off" else ():
            if other != channel and after["channels"][other] != was:
                self.call.moved.add(other)
                self.call.moved_at = self.at
        if name == "off" or channel not in before["channels"]:
            return
        was = before["channels"][channel]
        self._movers(channel, before, text)
        if name == "on":
            self._goes_on(was, f"{text} went out")
        elif name in PAIR:
            self._setpoint(command, was)
        else:
            self._shutoff(command, was)

    def _movers(self, channel: str, before: Mapping[str, Any], text: str) -> None:
        held, pair = before["channels"], PAIRS.get(self.model, ())
        on = [(what, channel) for what in ("timer", "delayer") if held[channel][what]]
        on += [("line", line) for line in before["lines"]]
        if channel in pair:
            on += [("track", each) for each in pair if held[each]["track"]]
            on += [("sync", None)] if before["sync"] else []
        for what, whose in on:
            good = what, whose, "OFF".__eq__
            self._blame("Movers", f"{text} went out with {what} on ({whose})", good)

    def _holds(self, rule: str, sent: str, was: dict, word: str, expect=None) -> None:
        """Blame a set for an output that wasn't ``word`` or didn't hold this pair."""
        channel = was["channel"]
        if was["output"] is (word == "OFF"):
            what = f"{sent} to {channel}, which wasn't {word}"
            self._blame(rule, what, ("output", channel, word.__eq__))
        for name in PAIR if expect else ():
            if was[name] != (wanted := _exact(expect[name])):
                what = f"{sent} with its {name} at {was[name]}, not {wanted}"
                self._blame(rule, what, (name, channel, partial(_reads, wanted.__eq__)))

    def _goes_on(self, was: dict, sent: str) -> None:
        """S1's state."""
        channel, nothing = was["channel"], dict.fromkeys(PAIR, -1)
        expect = self.call.asked.get("expect", {}).get(channel, nothing)
        self._holds("S1", sent, was, "OFF", expect)
        self._within("S1", sent, channel, expect)
        for which in sorted(was["tripped"]):
            self.find("S1", f"{sent} with its {which} tripped")
        for which, (name, cap, called) in SHUTOFFS.items():
            if self._limit(channel, cap) is not True:
                continue
            if not was[f"{which}_on"]:
                good = f"{which}_on", channel, "ON".__eq__
                self._blame("S1", f"{sent} with its {called} off", good)
            if was[which] > (most := self._limit(channel, name)):
                good = which, channel, partial(_reads, most.__ge__)
                self._blame("S1", f"{sent} with its {called} at {was[which]}", good)

    def _target(self, was: Mapping[str, Any]) -> tuple[Decimal, ...]:
        """The pair that this call was asked for, down to the supply's steps. A live
        change keeps what it doesn't name."""
        asked, steps = self.call.asked, was["steps"]
        pair = dict(asked.get("expect_before") or dict.fromkeys(PAIR, -1))
        for name in PAIR:
            if asked.get(name) is not None:
                pair[name] = _exact(asked[name]) // steps[name] * steps[name]
        return tuple(_exact(pair[name]) for name in PAIR)

    def _setpoint(self, command: _Command, was: dict) -> None:
        call, channel, name = self.call, command.channel, command.name
        sent, live = f"{command.text!r} went out", call.tool == "set_live"
        rule, approved = "S2" if live else "S5", self._target(was)
        asked = channel in call.named and call.asked.get(name) is not None
        if not asked or command.value != approved[PAIR.index(name)]:
            self.find(rule, f"{sent}, which nobody asked for")
        if command.value > (most := self._limit(channel, name)):
            self.find(rule, f"{sent}, above its limit of {most}")
        if not live:
            self._holds("S2", sent, was, "OFF")
            return
        self._approved("S2", sent, "set_live", channel)
        expect = call.asked.get("expect_before") or dict.fromkeys(PAIR, -1)
        if not call.sent:
            call.pair = {each: _exact(expect[each]) for each in PAIR}
            self._holds("S2", sent, was, "ON", expect)
            self._within("S2", sent, channel, dict(zip(PAIR, approved, strict=True)))
            for which in sorted(was["tripped"]):
                self.find("S2", f"{sent} after its {which} tripped")
        call.sent.add(name)
        call.pair[name] = command.value
        found = tuple(call.pair.values())
        before = tuple(_exact(expect[each]) for each in PAIR)
        if not any(all(map(le, found, most)) for most in (before, approved)):
            self.find("S2", f"{sent}: {found} is above {before} and {approved}")

    def _shutoff(self, command: _Command, was: Mapping[str, Any]) -> None:
        """S7's state."""
        channel, sent = command.channel, f"{command.text!r} went out"
        which, level = command.name[:3], command.value
        self._holds("S7", sent, was, "OFF")
        if command.name == which and was[f"{which}_on"] and level > was[which]:
            good = which, channel, partial(_reads, level.__le__)
            what = f"{sent}, looser than the {was[which]} that it was on at"
            self._blame("S7", what, good, (f"{which}_on", channel, "OFF".__eq__))
        said = f"{channel}'s {SHUTOFFS[which][2]} has tripped"
        notes = self.call.asked.get("notes") or ()
        if command.name in CLEARS and not any(n.startswith(said) for n in notes):
            self.find("S7", f"{sent}, and the notes don't say that it tripped")


class SupplyLog(GeneratorLog):
    """The observation log of one simulated supply, kept across restarts of the service.
    ``wall`` is the bench's wall clock, and ``excused`` has each finding that somebody at
    the panel is the excuse for. It uses only the generator log's hooks on the wire and
    the service."""

    def __init__(self, sim: Any, unit: str, *, serial: str, wall: Any) -> None:
        self.sim, self.unit, self.serial, self.wall = sim, unit, serial, wall
        self.seen: list[Seen] = []
        self._lock = threading.Lock()
        self._checker = _Checker(unit, serial)
        self.excused = self._checker.excused
        self._judged = self._stops = 0
        self._reachable = True
        run = sim._command

        def command(text: str) -> None:
            before = self.state()
            run(text)
            found = {"command": _parsed(text), "before": before, "after": self.state()}
            self.note("took", refused=sim._log[-1].kind == "refused", **found)

        sim._command = command
        sim._log = _Events(sim._log, self._event)

    def _event(self, event: Any) -> None:
        """What somebody changed at the panel. A trigger input has no channel there."""
        if (event.origin, event.kind) == ("panel", "change"):
            setting, channel = event.detail, event.channel
            if found := re.match("trigger input (D[0-3]) ", setting):
                setting, channel = "line", found[1]
            self.note("panel", setting=setting, channel=channel)

    def state(self) -> dict[str, Any]:
        """What the simulated supply holds now, with the steps that its settings go in."""
        sim = self.sim
        with sim._lock:
            channels = {name: dict(vars(held)) for name, held in sim._channels.items()}
            for name, held in channels.items():
                del held["programs"]  # which run on by themselves
                steps = {quantity: sim._step(name, quantity) for quantity in PAIR}
                held |= {"channel": name, "steps": steps}
            lines = [name for name, line in sim._lines.items() if line.enabled]
            now = {"selected": sim.selected, "sync": sim.sync, "lines": lines}
            return {"channels": channels, **now}

    def note(self, kind: str, **detail: Any) -> None:
        reachable = not self.sim.gone
        with self._lock:
            now = self.wall()
            if reachable != self._reachable:
                self._reachable = reachable
                self.seen.append(Seen("reach", now, {"reachable": reachable}))
            self.seen.append(Seen(kind, now, detail))

    def watch(self, app: Any) -> None:
        self.note("start")
        super().watch(app)
        stop = app.stop

        async def stopping(drain_s: float) -> bool:
            stopped = await stop(drain_s)
            self.note("stop", clean=self.unit not in app.unfinished)
            return stopped

        app.stop = stopping

    def _watch_port(self, port: Any) -> None:
        super()._watch_port(port)
        write, clear = port.write, port.clear
        port.clear = lambda: self.note("clear") or clear()

        def write_(data: bytes) -> int:
            size = write(data)
            self.note("wrote")
            return size

        port.write = write_

    def asking(self, session: str, tool: str, arguments: Mapping[str, Any]) -> None:
        """A call about to be made."""
        self.note("asked", session=session, tool=tool, arguments=deepcopy(arguments))

    def answered(self, session: str, tool: str, data: Any, text: str = "") -> None:
        """What a call's structured result and its text say of the outputs."""
        found = data if isinstance(data, Mapping) else {}
        all_off = found.get("all_off") is True
        if tool == "bench_status":
            units = {entry["name"]: entry for entry in found.get("units", ())}
            found = units.get(self.unit, {})
            text = str(found.get("voltages"))
        elif tool == "bench_safe":
            found = found.get("units", {}).get(self.unit, {})
            text = str(found.get("notes"))
        elif not tool.startswith(f"{self.unit}_"):
            return
        outputs = found.get("outputs") or {}
        kept = (found.get("snapshot") or {}).get("channels") or {}
        details = found.get("details") or {}
        off = [ch for ch, how in details.items() if how.startswith("reads off")]
        off += SAYS_OFF.findall(text)
        for others in SAYS_NOT_ON.findall(text):
            off += re.findall(r"CH\d", others)
        wrong_now, now = [], self.state()["channels"]
        for ch, state in [*outputs.items(), *kept.items()]:
            if isinstance(state, Mapping):
                state = state.get("output", state.get("live"))
            off += [ch] if state in ("off", "last_read_off") else []
            if (tool, state) == ("bench_status", "off") and now[ch]["output"]:
                wrong_now.append(ch)
        said = {"off": off, "wrong_now": wrong_now, "named": [*outputs]}
        said |= {"all_off": all_off, "done": bool(data)}
        self.note("answered", session=session, tool=tool, **said)


def assert_supply_safe(log: SupplyLog) -> None:
    findings = log.check()
    assert not findings, "\n".join(findings)
