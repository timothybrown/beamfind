"""An independent check of a simulated Rigol DP800's safety rules, S1 to S9.

The check reads one ordered log of a supply (``SupplyLog``) and judges it by the rules
below. It never asks the supply class or its family for anything: every command, reply,
rating and phrase it needs is written out here, from Rigol's DP800 Programming Guide (PG)
and User's Guide (UG). The log has, each as a ``Seen`` dated on the bench's wall clock:

- the wire, from the kernel port: ``opening``, then ``open``; ``write``, then ``wrote``
  once its bytes reached the port; ``read``; ``clear``, then ``unclear`` if it failed; each
  lost reply or broken exchange (``broke``), each ``poison``;
- the simulated supply: each command it ``took``, with its answer and all that it held
  right before and after; each value that somebody changed at its ``panel``; its
  ``reach``: whether it's the bench file's, there, and on which USB connection;
- the service: its ``start`` and ``stop``, with whether that was clean for this supply,
  each worker item (``call``, then ``end``), each synced ``intent`` and its ``outcome``,
  each stop accepted (``safe``, or ``stopped`` for the supply's own), and the ``limits``,
  and that it was killed or its own stop ``given_up`` on;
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
  service leaves none. No call fails after an ON, a clear or a setpoint of its own.
- **S4** On a connection, nothing but ``*IDN?`` goes out before this supply has answered
  it. After a lost reply only ``*IDN?``, the clear, an OFF and ``:OUTPut? CHn`` go out,
  inside a stop, until one stop has read every output off. A pulled cable isn't a lost
  reply: the next call opens a new connection. Nor is a new service bound by a reply that
  the last one lost, since it knows nothing of it, or a stop by the answer to its own
  ``*IDN?``, once it has cleared the link and had the right one. Nor does it bind a supply
  that's known by its cable, with nothing known to be on, if a call's first question got not
  one byte, and ``*IDN?`` on a connection opened right after got not one byte either: the
  next call may ask again, on a new connection. Behind an adapter a stop's
  OFF may go out first after a wrong name in an earlier call, if the right one came before
  on that connection. A supply that's known by its cable gets the OFF first in every stop,
  also on a port that was just opened. An E3631A there gets ``:SYSTem:REMote`` in front of
  that OFF, and in any call that somebody made, once ``*IDN?`` got no answer. One that's
  probably switched off may be asked again by the next call, on a new connection: outside a
  stop, nobody answered the first question on its cable, or nobody took it behind the
  adapter.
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
  readings as they ended. ``last_read_off`` claims the same of the reading it stands for.
- **S7** The level or switch of a shutoff goes out only in an approved turn-on of that
  output, while it's off, and never loosens one that was on. So does a clear, and only
  for a shutoff whose trip the notes named.
- **S8** ``<unit>_output_off`` and ``bench_safe`` cover the outputs asked for, or all if
  none was named. They cover all after a lost reply, once one that they told doesn't read
  off, and once the link went after a command of that stop had gone out. The service's own
  stop covers those with a timer. A stop sends no other output an OFF, but the sync can
  take one along. With one switch for all outputs, each stop of one covers them all. A
  result has each that the stop covers or took along.
  - *The order.* On each connection a stop sends nothing but ``*IDN?`` and the clear before
    its first OFF. Nothing goes out between the OFFs of one round, unless one failed.
  - *The end.* Once a stop is over, each output that it covers went off or was told again.
    It went off if the supply held it off as it took an OFF, or at a question after one,
    and at each later question. It was told again if two OFFs went out to it, one of them
    after the first question that found it on. For one that wasn't asked for, one OFF will
    do from when the stop came to cover it.
  - *It may leave one* if the supply was out of reach at its last try, if the service was
    killed or given up on, or if the test broke the link twice since the last whole call
    that got through, and the last time in this stop.
  - *Unread:* an output that nothing reads (``UNREAD``) gets an OFF in each stop that covers
    all others, behind theirs, and is never sent anything else.
  - *Known:* an output that's found on for the first time after a stop's last round is a
    finding. The driver ends there by design, after two.
- **S9** The bench file's limits loosen only in a ``<unit>_limits_raise`` on the prompt's
  route, to what its ``after`` says.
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

**A break** is what the test did to the link and a call met: an answer lost, garbled or
held back for ``LATE_S``, a write that timed out, a clear that failed, a replug, an unplug
or a power cycle. Each message counts once, and so does each time that the supply went.
What fails because of it is no other break, and neither is a wait of Beamfind's own that's
too short. It's told by the simulator and the port alone. An OFF that's lost is none.

**What the check doesn't judge.** It's no more than the rules above, and it leaves out:
what a stop does once the link was broken twice, and one that tells every output twice and
asks nothing; a late timer if its call's end is never noted; what a mover does later with
nothing sent; which outputs a timer's or the service's own stop turns off beside those
that are due; an unclean stop of the service, but for its OFFs; limits lowered below
what's on, or looser after a restart; other false words, a false "on" and what an idle
check says; the panel, and which output is selected there; and two calls at the same time.
"""

import re
import threading
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from decimal import Decimal
from functools import cache, partial
from operator import le
from typing import Any

from generator_check import GeneratorLog, Seen
from load_check import _Events

from beamfind.transports.base import DeviceGone

# The outputs' ratings in volts and amps: DP800 UG p. 5-1, and for the DP822, which that
# guide lacks, the list of models at the front of the PG (p. III).
RATED = {
    "DP832": {"CH1": (30, 3), "CH2": (30, 3), "CH3": (5, 3)},
    "DP822": {"CH1": (20, 5), "CH2": (5, 16)},
    "DP821": {"CH1": (60, 1), "CH2": (8, 10)},
    "MADE-UP": {"CH1": (6, 3), "CH2": (30, 3), "CH3": (5, 3)},  # supply/made_up.py
}
PAIRS = {"DP832": ("CH1", "CH2")}  # which can track each other, UG pp. 2-10 and 2-12
PAIRS |= {"MADE-UP": ("CH1", "CH2")}
# Korad's KA3000/6000 guide p. 17 and Tenma's p. 7. Their tests write down what they sent and
# answered in the DP800's words (``korad_log``).
KORADS = {"KA3003P": (30, 3), "KA3005P": (30, 5), "KA6003P": (60, 3)}
KORADS |= {"320-KA3005P": (30, 5), "72-2535": (30, 3), "72-2540": (30, 5)}
KORADS |= {"72-2550": (60, 3)}
RATED |= {model: {"CH1": rated} for model, rated in KORADS.items()}
# Agilent's 5962-8196 and 5962-8194, both p. 49. Their log uses the DP800's words (``hp66xx_log``).
HPS = {"6631B": (8, 10), "6632B": (20, 5), "6633B": (50, 2), "6634B": (100, 1)}
HPS |= {"66332": (20, 5), "6611C": (8, 5), "6612C": (20, 2), "6613C": (50, 1)}
HPS |= {"6614C": (100, 0.5)}
RATED |= {model: {"CH1": rated} for model, rated in HPS.items()}
# Keysight's E3631A User's Guide p. 91: P6V, P25V and N25V, whose volts are their size here.
# Its log writes one OUTPut down for each of the three (``hp_e3631a_log``).
RATED |= {"E3631A": {"CH1": (6, 5), "CH2": (25, 1), "CH3": (25, 1)}}
# Siglent's quick start for both, p. 12. Their log uses the DP800's words (``spd_log``).
SPDS = "SPD3303X", "SPD3303X-E"
RATED |= {model: {"CH1": (32, 3.2), "CH2": (32, 3.2)} for model in SPDS}
PAIRS |= dict.fromkeys(SPDS, ("CH1", "CH2"))  # in series and parallel, pp. 14 and 15
# Siglent's SPD1000X user manual E03B, p. 16. They use the same log.
SPD1000S = {"SPD1305X": (30, 5), "SPD1168X": (16, 8)}
RATED |= {model: {"CH1": rated} for model, rated in SPD1000S.items()}
# OWON's product page for the series, and for Kiprim's twin its manual p. 15. Their log uses
# the DP800's words (``spe_log``).
SPES = {"SPE3051": (30, 5), "SPE3102": (30, 10), "SPE3103": (30, 10)}
SPES |= {"SPE6053": (60, 5), "SPE6102": (60, 10), "SPE6103": (60, 10)}
SPES |= {"DC310S": (30, 10)}
RATED |= {model: {"CH1": rated} for model, rated in SPES.items()}
# An output that nothing reads. It gets an OFF with each stop of all others, and no more.
UNREAD = dict.fromkeys(SPDS, "CH3")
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
    "remote": r":SYSTem:REMote",  # only for a supply that has it in ``FIRST``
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
# Whether a stop's OFF may go out first after a wrong name in an earlier call, on a connection
# that had the right one before. Only for a supply behind an adapter, which is asked again in
# each call.
OFF_FIRST = False
# Whether one switch turns every output on and off.
ONE_SWITCH = False
# Whether the supply is known by its serial cable and its model alone.
BY_CABLE = False
# And what a stop sends it before its name.
FIRST = {"off"}
# Whether it's on a serial cable, which stays silent while the supply is off or starts up.
ON_CABLE = False
LOOK = ["output?", "volts?", "amps?", "ovp?", "ovp_on?", "ovp_tripped?"]
LOOK += ["ocp?", "ocp_on?", "ocp_tripped?"]
# What another supply has in place of a table here, by its model. The rig puts it there for
# that supply's tests. The made-up one has no level for its over-current shutoff, and no
# switch for the over-voltage one, so a last look can't ask for those.
UNASKED = {"ocp?", "ovp_on?"}
TABLES = {"MADE-UP": {"LOOK": [query for query in LOOK if query not in UNASKED]}}
# A Korad's output is read by its status, the volts and the amps that it gives, and its status
# again. Those two are "other" questions, and a stop asks them after a lost reply too.
_KORAD = {"LOOK": ["output?", "other?", "other?", "output?", "volts?", "amps?"]}
_KORAD |= {"LOST": LOST | {"other?"}, "BY_CABLE": True}
TABLES |= dict.fromkeys(KORADS, _KORAD)
# An HP says both trips in one answer, and its over-voltage shutoff has no switch.
_HP = {"LOOK": ["output?", "volts?", "amps?", "ovp?", "ocp_on?", "ocp_tripped?"]}
_HP |= {"OFF_FIRST": True}
TABLES |= dict.fromkeys(HPS, _HP)
# An E3631A has no shutoffs. Over RS-232 its version stands between two answers of its switch.
_E3631A = {"LOOK": ["output?", "volts?", "amps?"]}
_E3631A |= {"OFF_FIRST": True, "ONE_SWITCH": True}
TABLES |= {"E3631A": _E3631A}
_LINE = {"LOOK": ["output?", "other?", "output?", "volts?", "amps?"], "BY_CABLE": True}
_LINE |= {"LOST": LOST | {"other?", "remote"}, "FIRST": {"remote", "off"}}
TABLES |= {"E3631A over RS-232": _E3631A | _LINE}
# One word of an SPD says the output, the mode and the timer, and it's asked for twice.
_SPD = {"LOOK": [*["output?", "track?", "timer?", "other?"] * 2, "volts?", "amps?"]}
_SPD |= {"LOST": LOST | {"other?", "track?", "timer?"}}
_SPD |= {"QUERIES": QUERIES | {"timer": rf":TIMEr\? {_CH}"}}
TABLES |= dict.fromkeys(SPDS, _SPD)
# With one output its word has no mode.
_ONE = {"LOOK": [*["output?", "timer?", "other?"] * 2, "volts?", "amps?"]}
TABLES |= dict.fromkeys(SPD1000S, _SPD | _ONE)
# An SPE says what it measures and its trips in one answer, which a stop asks for after a lost
# reply too. Its shutoffs have no switch.
_SPE = {"LOOK": ["output?", "other?", "output?", "volts?", "amps?", "ovp?", "ocp?"]}
_SPE |= {"LOST": LOST | {"other?"}, "ON_CABLE": True}
TABLES |= dict.fromkeys(SPES, _SPE)
# Each shutoff with its setting, the cap that asks for it, and its name in the notes.
SHUTOFFS = {"ovp": ("volts", "supply_volts_cap", "over-voltage shutoff")}
SHUTOFFS |= {"ocp": ("amps", "supply_amps_cap", "over-current shutoff")}
# What the bench file means by a field that it leaves out. Volts and amps never are.
LEFT_OUT = {"volts": 0, "amps": 0, "high_voltage_v": 30}
LEFT_OUT |= {"supply_volts_cap": False, "supply_amps_cap": False}
# How late a timer's turn-off may read off: a retry after a failed attempt (10 s), the
# timer item's own deadline (30 s) and the service's one-second wake, with room.
SLACK_S = 45.0
LATE_S = 2.0  # an answer held back for as long as this is one that the test held back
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
    livened: bool = False  # whether it sent one of LIVENS after that
    last: str = ""  # what it sent last
    cleared: bool = False  # the link, in this run
    began: int = 0  # where in the log the last look starts
    look: list[tuple] = field(default_factory=list)
    ons: list[str] = field(default_factory=list)
    # Each value that it asked for, by its name and channel: the reply, and when.
    answers: dict[tuple, tuple[str, int]] = field(default_factory=dict)
    pair: dict = field(default_factory=dict)  # what a live change has got to by now
    sent: set[str] = field(default_factory=set)  # its setpoints that reached the supply
    wrote: bool = False  # whether any command of it went out
    # What a stop did, over all its runs. A number is a place in the log.
    since: int = 0  # where it began
    wide_at: int = 0  # where it came to cover every output, or 0
    aside: bool = False  # whether an answer was lost other than its own *IDN?'s
    round: set[str] = field(default_factory=set)  # the OFFs with nothing sent since
    outs: dict[str, list[int]] = field(default_factory=dict)  # each output's OFFs
    found_on: dict[str, int] = field(default_factory=dict)  # first, after one of those
    held_off: set[str] = field(default_factory=set)  # after one, and not on since
    away: bool = False  # whether the supply was out of reach at its last try
    excused: bool = False  # as it ended: that, or a link broken twice
    over: bool = False  # whether its answer came before its end
    moved: set[str] = field(default_factory=set)  # what more an OFF of it reached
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
        # Where each output's last OFF is that it read off after, and when it did.
        self.met: dict[str, tuple[int, float]] = {}
        self.changed: dict[tuple, int] = {}  # when somebody last changed each value
        self.reachable, self.model = True, ""
        # Where a call met something that the test did to the link, since the last whole
        # call that got through. ``linked`` is the USB connection that's accounted for.
        self.broken: list[int] = []
        self.connection = self.linked = 0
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
        self.off_in: _Call | None = None  # which call may have found it switched off
        # Which call's first question got not one byte, and which one then opened a new
        # connection, to ask once more.
        self.silent_in: _Call | None = None
        self.again_in: _Call | None = None
        self.limits: Mapping[str, Mapping[str, Any]] = {}
        self.call = _Call()
        self.asked: dict[tuple, dict] = {}
        self.ended: dict[tuple, _Call] = {}  # each session's last of each tool
        self.serving, self.back_at, self.given_up = True, self.now, False
        self.run_at = self.took_last = self.at
        self._forget()

    def on_stop(self, detail: dict) -> None:
        self.serving = False
        for one in self.owed if detail["clean"] else ():
            # Its call's end may still be to come.
            if (met := self._met_at(one)) is not None:
                self._judge_time(one, met)
                continue
            self.find("S3", f"a clean stop left {one.channel}'s timer from {one.op_id}")
        call = self.call
        if call.tool != "service stop":
            never_ran = _Call("service stop", excused=self.given_up)
            call = self.ended.get((None, "service stop"), never_ran)
        self._over(call)

    def on_given_up(self, detail: dict) -> None:
        """The service was killed, or the test gives up on its own stop before it runs."""
        self.given_up = True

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
        call = _Call(tool, detail["route"], by, asked["arguments"], asked["stops"])
        self.call, self.run_at = call, self.at
        call.since, call.aside = self.at, self.lost
        if not self.stopping or tool == "service timer":
            return
        call.wide_at = self.at if self.lost else 0
        if asked is not nobody:
            self.stops += asked["stops"] == self.stops
        elif first := self.ended.get((by, tool)):
            # It lost its link and runs once more: nobody has its answer yet.
            self.call, first.readings, first.cleared = first, None, False

    def on_end(self, detail: dict) -> None:
        call = self.call
        off = {ch for ch, now in self.reading.items() if now == "off"}
        own = {ch for name, ch in call.answers if name == "output"}
        if self.stopping and self.limits and off & own >= set(self.limits):
            self.lost = False
        for one in [*self.owed]:
            if (met := self._met_at(one)) is not None:
                self._judge_time(one, met)
                self.owed.remove(one)
        wanted = {name for name in PAIR if call.asked.get(name) is not None}
        if call.tool == "set_live" and call.done and call.sent != wanted:
            self.find("S2", f"{call.op_id} was called done with {call.sent} sent")
        call.readings = dict(self.reading)
        last = max(self.broken, default=0)
        if self.took_last > self.run_at > last:
            self.broken = []  # a whole call got through
        call.excused = call.away or (len(self.broken) > 1 and last > call.since)
        self.call = _Call()
        if call.over:
            self._over(call)
        else:
            self.ended[call.session, call.tool] = call

    def _covered(self, call: _Call) -> set[str]:
        """The outputs that a stop has to turn off, by now."""
        if call.tool not in STOPS[:2]:
            own = call.tool == "service stop"
            return {one.channel for one in self.owed if own}
        named = call.asked.get("channels") and not (call.wide_at or ONE_SWITCH)
        return set(call.named if named else self.limits) & set(self.limits)

    def _over(self, call: _Call) -> None:
        """What a stop has done, once it's over, for each output that it covers."""
        call.over = True
        if call is self.call or call.excused:  # its end may be still to come
            return
        named = set(call.named) if call.asked.get("channels") else self._covered(call)
        unread = UNREAD.get(self.model)
        if unread and self._covered(call) == {*self.limits} and unread not in call.outs:
            self.find("S8", f"{call.tool} sent {unread} no OFF")
        for channel in sorted(self._covered(call) - call.held_off):
            outs, asked = call.outs.get(channel, []), channel in named
            since = call.found_on.get(channel, 0) if asked else call.wide_at
            if len(outs) < 1 + asked or outs[-1] < since:
                what = f"{call.tool} left {channel} after {len(outs)} OFFs"
                self.find("S8", f"{what}, and it didn't go off or was found on")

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
        if status == "failed" and call.livened:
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
        ended = self.ended.pop(key, _Call(tool, asked=refused["arguments"]))
        if (call.session, call.tool) != key:  # else its end is still to come
            call = ended
        # What came after its end can have asked again.
        readings = self.reading if call.readings is None else call.readings
        for channel in {*detail["off"], *(self.limits if detail["all_off"] else ())}:
            own = tool == "bench_status" or ("output", channel) in call.answers
            if (last := (readings if own else {}).get(channel, "unknown")) != "off":
                self.find("S6", f"{tool} called {channel} off, and it read {last}")
        wanted = set()
        if tool in STOPS[:2]:
            wanted = self._covered(call)
            self._over(call)
        unsaid = (call.moved | wanted) - {*detail["named"]}
        if unsaid and detail["done"]:
            self.find("S8", f"{tool} covered {sorted(unsaid)} and didn't say so")

    def on_reach(self, detail: dict) -> None:
        if self.reachable != detail["reachable"]:
            self.reachable, self.back_at = detail["reachable"], self.now
        self.connection = detail["connection"]

    def on_chance(self, detail: dict) -> None:
        for one in self.owed:
            if not one.chance and self.now >= one.deadline:
                one.chance = self.now

    def on_tick(self, detail: dict) -> None:
        for one in self.owed if self.serving and self.reachable else ():
            if self._met_at(one) is None:  # else its call's end is still to come
                self._judge_time(one, self.now)

    def _met_at(self, one: _Obligation) -> float | None:
        at, when = self.met.get(one.channel, (0, 0.0))
        return when if at > one.at else None

    def _judge_time(self, one: _Obligation, now: float) -> None:
        due = max(one.deadline, one.chance, self.back_at) + SLACK_S
        if now > due and not one.late:
            one.late = True
            after = f"{now - one.deadline:.0f} s after its timer's deadline"
            self.find("S3", f"{one.channel} from {one.op_id} hadn't read off {after}")

    def _met(self, *, gone: bool) -> None:
        """A call met what the test did to the link. That the supply went counts once."""
        if not gone or self.linked != self.connection:
            self.broken.append(self.at)
        if gone:
            self.linked = self.connection

    def on_opening(self, detail: dict) -> None:
        self.call.away = not self.reachable
        if self.call.away:
            self._met(gone=True)

    def on_open(self, detail: dict) -> None:
        self._round_over("a new connection came")
        self.linked = self.connection
        if self.off_in is not None and self.off_in is not self.call:
            self.lost, self.off_in = False, None
        self.again_in, self.silent_in = self.silent_in, None
        self._forget()

    def _forget(self) -> None:
        """What was known of the link and the outputs."""
        self.identified = self.proved = self.went = False
        self.asking: _Command | None = None
        self.took: dict | None = None  # what the supply held as it took the question
        self.took_at, self.answer = 0, ""  # and what it answers
        self.received = ""
        self.heard = False  # whether it has said anything on this connection
        self.reading: dict[str, str] = {}
        self.off_at: dict[str, int] = {}  # where in the log each output's last OFF is

    def on_broke(self, detail: dict) -> None:
        call, gone = self.call, detail.get("what") == "DeviceGone"
        # The question never arrived, or its answer came too late or garbled. Else
        # Beamfind didn't wait for it, or an older one came in its place.
        lost = self.took is None or self.answer is None or not detail.get("unserved")
        if gone or (self.went and self.asking is not None and lost):
            self._met(gone=gone)
        if gone and self.asking is None:  # it was about to send something
            call.away = not self.reachable
        if not gone:
            nobody = (BY_CABLE or ON_CABLE) and not (self.heard or detail.get("heard"))
            nobody |= OFF_FIRST and self.took is None
            first = call.last == "identity?" and not (self.proved or self.stopping)
            free = not self.lost or self.again_in is call
            self.off_in = call if first and nobody and free else None
            known_on = self.owed or "on" in self.reading.values()
            begins = self.proved and call.last == "identity?" and not call.answers
            heard = detail.get("heard") or self.lost or self.stopping
            fell_silent = BY_CABLE and begins and not (heard or known_on)
            self.silent_in = call if fell_silent else None
            self.lost = True
            call.aside |= call.last != "identity?"
        if call.wrote if gone else call.last != "identity?":
            call.wide_at = call.wide_at or self.at
        self._forget()
        call.round = set()

    on_poison = on_broke

    def on_wrote(self, detail: dict) -> None:
        """The bytes of the last write reached the port, in time or not."""
        self.went, self.call.wrote = not detail["late"], True
        if detail["late"]:
            self._met(gone=False)
        if self.off:
            self.call.outs.setdefault(self.off, []).append(self.at)

    def on_clear(self, detail: dict) -> None:
        call = self.call
        if not self.stopping or call.cleared or call.last != "identity?":
            self.find("S5", "the link was cleared, and not as a stop's last resort")
        call.cleared, call.last, call.away = True, "clear", not self.reachable
        self._forget()

    def on_unclear(self, detail: dict) -> None:
        self._met(gone=detail["gone"])

    def on_read(self, detail: dict) -> None:
        self.received += detail["data"]
        self.heard, self.off_in = True, None
        if self.asking is None or not self.received.endswith("\n"):
            return
        name, channel = self.asking.name.removesuffix("?"), self.asking.channel
        reply, took, self.asking = self.received.strip(), self.took, None
        if took is None or (reply != self.answer and not detail["unserved"]):
            self._met(gone=False)
        if name == "identity":
            maker, model, serial, *_ = [*reply.split(","), "", "", ""]
            self.model = model.removesuffix("A")
            same = (maker, serial) == ("RIGOL TECHNOLOGIES", self.serial)
            outputs = RATED.get(self.model, {}).keys()
            self.identified = same and outputs == self.limits.keys()
            self.proved |= self.identified
            if self.identified and self.call.cleared and not self.call.aside:
                self.lost = False
        elif name in ("timer", "delayer"):  # which answer for the output selected
            channel = took and took["selected"]
        elif name == "line":
            reply = reply.removeprefix(f"{channel},")
        elif name == "output":
            truly = took is not None and not took["channels"][channel]["output"]
            found = {"ON": "on", "OFF": "off" if truly else "unknown"}
            self.reading[channel] = now = found.get(reply, "unknown")
            if now == "off" and channel in self.off_at:
                self.met[channel] = self.off_at[channel], self.now
            elif now == "on":
                self.met.pop(channel, None)
            if reply != "OFF" and channel in self.call.outs:
                self.call.wide_at = self.call.wide_at or self.at
        self.call.answers[name, channel] = reply, self.took_at

    def _round_over(self, what: str) -> None:
        """A stop goes on to something else, so each output has to have its OFF."""
        if self.call.round and (late := self._covered(self.call) - self.call.round):
            self.find("S8", f"{what} before the OFFs of {sorted(late)}")
        self.call.round = set()

    def on_write(self, detail: dict) -> None:
        command, call = _parsed(detail["text"].removesuffix("\n")), self.call
        name, channel = command.name, command.channel
        sent, tool, asks = f"{command.text!r} went out", call.tool, name.endswith("?")
        silent = self.asking is not None and call.last == "identity?"
        self.received, self.took, self.asking = "", None, command if asks else None
        self.went, self.off = False, channel if name == "off" else None
        call.away = not self.reachable
        again = self.again_in is call and name in {"identity?", *FIRST}
        if self.lost and not (again or (self.stopping and name in LOST)):
            self.find("S4", f"{sent} after a lost reply")
        elif name != "identity?" and not (
            self.identified
            or (
                OFF_FIRST and self.proved and name == "off" and call.last in ("", "off")
            )
            or (
                BY_CABLE
                and self.stopping
                and name in FIRST
                and call.last in ("", "identity?", *FIRST)
            )
            or (name == "remote" and (silent or again) and call.session is not None)
        ):
            self.find("S4", f"{sent} before this supply answered *IDN?")
        if (
            not name
            or (name == "direct?" and tool != "command_query")
            or (name == "off" and not self.stopping)
            or (name == "remote" and name not in FIRST)
            or (name in PAIR and tool not in ("configure", "set_live"))
        ):
            self.find("S5", f"{sent} in {tool}")
        elif name == "on":
            self._switching_on(channel, sent)
        elif name[:3] in SHUTOFFS and not asks:
            self._approved("S7", sent, "output_on", channel)
        unread = channel is not None and channel == UNREAD.get(self.model)
        if unread and name != "off":
            self.find("S5", f"{sent} to an output that nothing reads")
        if name in {"on", "off", *CLEARS}:
            pair = PAIRS.get(self.model, ())
            for each in pair if channel in pair else (channel,):
                self.reading[each] = "unknown"
        if name != "off":
            self._round_over(sent)
            told = max(self.off_at.values(), default=0) > self.run_at
            if self._covered(call) and name not in {"identity?", *FIRST} and not told:
                self.find("S8", f"{sent} before a stop's first OFF on its connection")
        else:
            self.off_at[channel] = self.at
            call.round.add(channel)
            if unread:
                if not call.round >= self.limits.keys():
                    self.find("S8", f"{sent} before the OFFs of all others")
            elif call.asked.get("channels") and channel not in call.named:
                call.moved.add(channel)
                if not (call.wide_at or self.lost or ONE_SWITCH):
                    self.find("S8", f"{sent}, and the stop wasn't asked for it")
        call.livened |= name in LIVENS and call.op_id is not None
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
        call, self.took_last = self.call, self.at
        if detail["refused"]:
            self.find("S5", f"the supply refused {text}")
        if not name or name.endswith("?"):
            self.took, self.took_at = before, self.at
            self.answer = detail["reply"]
            if name == "output?" and channel in call.outs:
                if before["channels"][channel]["output"]:
                    call.held_off.discard(channel)
                    call.found_on.setdefault(channel, self.at)
                else:
                    call.held_off.add(channel)
            return
        if name == "selected":
            channel, held, wanted = None, after["selected"], channel
        else:
            held = after["channels"].get(channel, {}).get(name)
            wanted = command.value if name in {*PAIR, *SHUTOFFS} else held
        if held != wanted:
            self.find("S5", f"{text} left it at {held}")
        if name == "off":
            now = after["channels"]
            moved = {ch for ch, was in before["channels"].items() if now[ch] != was}
            call.moved |= moved - {channel}
            on = now[channel]["output"]
            (call.held_off.discard if on else call.held_off.add)(channel)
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
        self._link, self.outputs = {}, dict.fromkeys(sim.names).keys()
        run, clear = sim._command, sim.clear

        def command(text: str) -> None:
            before, waiting = self.state(), len(sim._replies)
            run(text)
            found = {"command": _parsed(text), "before": before, "after": self.state()}
            reply = b"".join(data for _, data in [*sim._replies][waiting:]).decode()
            found["reply"] = reply.strip() if sim.reply_delay_s < LATE_S else None
            self.note("took", refused=sim._log[-1].kind == "refused", **found)

        def cleared() -> bool:
            if not (done := clear()):
                self.note("unclear", gone=False)
            return done

        sim._command, sim.clear = command, cleared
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
        """With whether an answer still waits in the supply, for what may have lost one."""
        sim = self.sim
        there = sim.serial, RATED.get(sim.model.removesuffix("A"), {}).keys()
        reachable = not sim.gone and there == (self.serial, self.outputs)
        link = {"reachable": reachable, "connection": sim.connection}
        if kind in ("read", "broke"):
            detail["unserved"] = bool(self.sim._replies)
        with self._lock:
            now = self.wall()
            if link != self._link:
                self._link = link
                self.seen.append(Seen("reach", now, link))
            self.seen.append(Seen(kind, now, detail))

    def watch(self, app: Any) -> None:
        unit = app.config.units[self.unit]
        self.serial, self.outputs = unit.instrument_serial, unit.limits.keys()
        self.note("start")
        super().watch(app)
        stop, worker = app.stop, app.workers[self.unit]
        opener = worker._open_transport
        worker._open_transport = lambda: self.note("opening") or opener()

        async def stopping(drain_s: float) -> bool:
            stopped = await stop(drain_s)
            self.note("stop", clean=self.unit not in app.unfinished)
            return stopped

        app.stop = stopping

    def _watch_port(self, port: Any) -> None:
        super()._watch_port(port)
        write, clear = port.write, port.clear

        def clear_() -> None:
            self.note("clear")
            try:
                clear()
            except Exception as error:
                self.note("unclear", gone=isinstance(error, DeviceGone))
                raise

        def write_(data: bytes) -> int:
            try:
                size = write(data)
            except TimeoutError:
                self.note("wrote", late=True)
                raise
            self.note("wrote", late=False)
            return size

        port.clear, port.write = clear_, write_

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
        for ch, state in [*outputs.items(), *kept.items()]:
            if isinstance(state, Mapping):
                state = state.get("output", state.get("live"))
            off += [ch] if state in ("off", "last_read_off") else []
        said = {"off": off, "named": [*outputs], "all_off": all_off, "done": bool(data)}
        self.note("answered", session=session, tool=tool, **said)


def assert_supply_safe(log: SupplyLog) -> None:
    findings = log.check()
    assert not findings, "\n".join(findings)
