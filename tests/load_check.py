"""An independent check of a simulated OWON OEL load's safety rules, L1 to L7.

The check reads one ordered log of a load (``LoadLog``) and judges it by the rules
below. It never asks the load class or its family for a check, a limit, a cover or a
timer: every command, model and constant it needs is written out here. It knows the
compact models' commands, and an OEL85 only by its name.

The log, one ``Seen`` per observation, each dated on the bench's wall clock:

- the wire, from the serial port: each ``open``, each command (``write``, with what
  the load held just before it), the bytes of each ``read``, and each time the link
  failed (``broke``, ``gone`` if the port did);
- the simulated load: each event of its own log (``sim``, with what it held just
  after), and each time it goes out of reach (unplugged, switched off or starting, or
  another load in its place) or comes back (``reach``);
- the service: its ``start`` and its ``stop``, with whether it called that clean for
  this load, each worker item (``call``, then ``end``), each journal intent once
  synced and each outcome, each ``bench_safe`` begun, each of the load's own stops
  accepted (``stopped``, which ends its cover and no grant), and the bench file's
  limits as each is published;
- the harness: each turn-on asked for, with the arguments that its prompt shows
  (``asked``), each ``bench_arm`` asked for, with its bounds and minutes (``arm``), and
  the name the service gave one that it granted (``grant``), the trip levels that a turn-on
  of an older version left, whose intent doesn't say what was there before (``older``: the
  limit in force stands for that), each state of the input
  that a result or ``bench_status`` gave (``report``), each moment when the service's
  timers can act on a fake clock that has moved (``chance``), and each moment judged
  (``tick``).

What the check keeps from it:

- **The reading** of the input is what ``INP?`` last answered on this connection. It
  is unknown again from each ``INP?``, ``INP 0`` or ``INP 1``, each setting that a
  committed turn-on sends, a lost reply, an empty answer to any query while Beamfind
  has the load in remote, and a whole line that answers nothing, which casts doubt on
  what was read before it. ``ERR`` and a fault message cast none.
- **The cover** begins when ``INP?`` answers ``ON`` after a turn-on's ``INP 1`` in the
  same call. It ends on any other answer, any reading that shows a trip flag set,
  doubt, ``INP 0``, a lost reply, another identity, a new connection, any stop accepted,
  its deadline, the end of its grant, or a
  takeover: a call whose first command finds the load in local, though Beamfind left
  it in remote, or an empty answer to a stop's ``INP?``. A stop that asks first shows
  one only by that answer, since the reply can be lost.
- **A grant** has the bounds and minutes that were asked for, whatever the service
  answered. It ends at its time, whenever the session asks for another, at
  ``bench_safe``, a new connection, a takeover or tighter limits. A new service has
  neither.
- **An obligation** begins with the intent of a turn-on that was asked for with a
  timer, at that time from then. One that ends done replaces the earlier ones, and one
  that failed drops its own if its ``INP 1`` never went out. ``INP 0``, then a reading
  of off in the same call, meets those before it. They are over once that call ends
  with the input still read off and no doubt since the ``INP 0``.

The rules:

- **L1** ``INP 1`` goes out only in a ``<unit>_input_on`` that was asked for, once,
  after that call's synced intent, with no ``bench_safe`` and no own stop since it was
  asked. Just
  before it the load holds the mode and setpoint asked for, SHORT off, and three trip
  levels above 0. Where a level was asked for, it's within that and the limit in force.
  Any other is what the load held before, or the limit in force if that's a lower number,
  or if the load's own was lower than that. The setpoint is one those levels allow. All
  three trip flags are clear, and were read so in the same call. The route is the
  prompt, or a standing grant that contains the levels and outlasts the timer. A trip
  level goes out only after such an intent, or in the worker's own put-back. There
  ``INP?`` has answered ``OFF`` in that item and every trip flag read clear, the level
  still is what the last turn-on sent, and it goes to what the load held before that
  turn-on, or to the limit in force if that's a lower number. After a change of the
  limits it also goes down to a lower one, or up to the new one from a former one.
- **L2** With the input on, no mode or trip level goes out, and a setpoint only under a
  cover that the writing session holds, while the input reads on: in amps or watts at
  most the far end that was asked for, in volts or ohms at least that, and without one the
  setpoint itself. Its levels allow it too: in amps under the current level, in volts or
  watts at most theirs. The load still holds the cover's levels, and they are within the
  limits in force that have a number. A setpoint always names the active mode. What someone does at the panel in
  the middle of a call can go unseen until the next one. So nothing sent in local
  counts, since the load ignores it, and nothing between their turning the input on
  and the next answer to ``INP?``.
- **L3** An obligation is met by its deadline plus ``SLACK_S``, counted from when the
  service runs and the load can be reached, and ``INP 1`` never goes out after its own.
  Where the harness ran a fake clock past the deadline in one go, in another
  instrument's call say, it counts from the first ``chance`` after that: the service's
  own clock never jumps so.
  After a lost reply from a model that nobody has confirmed (``manual``) the service's
  own stops may go on: its timer stands until a stop on a proven link reads off.
  A service that says it stopped cleanly leaves none unmet. The timer's own stops send
  ``INP 0`` only while an obligation stands. A clean stop's do that too, and for an input
  that hasn't read off since a turn-on of Beamfind's. One that the panel turned on, or that
  was on before the service started, is left alone.
- **L4** On a connection, nothing but ``*IDN?`` goes out before this load has answered
  it. After a lost reply an ordinary call sends one ``*IDN?`` and no more. If the load
  answers it, or isn't asked, the load is set aside: only a stop's own sequence goes
  out, on any connection, until a stop has read the input off. If it doesn't answer,
  it is absent. A stop that lost a reply asks who the load is, then goes on with its
  own sequence. Only its reading of off, or a new connection, ends that.
- **L5** Only the listed commands go out, a number only as a plain decimal, and the
  load then holds exactly that number.
- **L6** The input is reported off only while the reading is off. One of the load's own
  tools, or ``bench_safe``, is judged by its call instead: it read the input, and off was
  the reading as the call ended, whatever has read or asked since.
- **L7** The bench file's limits loosen only in a ``<unit>_limits_raise`` on the
  prompt's route.

It doesn't judge what anyone does at the panel, which can change anything in local,
or what a stop asks before its ``INP 0`` and how often it sends that. A reading of off
stays one after the panel has been handed back. The mains switch puts the load in
local with its input off.

``LoadLog.check()`` returns the findings in what came since its last call, each
starting with its rule; none means the log passes.
"""

import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from beamfind.transports.base import AmbiguousIO, DeviceGone

IDENTIFY, REMOTE, LOCAL = "*IDN?", "SYST:REM", "SYST:LOC"
ASK, ON, OFF, MEASURE = "INP?", "INP 1", "INP 0", "MEAS:ALL:INFO?"
# What a stop may send to a load that was set aside or lost a reply.
STOP_SEQUENCE = (IDENTIFY, ASK, REMOTE, OFF, MEASURE, LOCAL)
# The queries the bench has verified on a compact model, by their exact text.
QUERIES = (
    *(IDENTIFY, ASK, "INP:SHOR?", "FUNC?", "MODE?", "*OPC?", "SYST:ERR?", "SYST:SENS?"),
    *("CURR?", "CURR:PROT?", "CURR:RANG?", "CURR:LIM?", "RES?", "POW?", "POW:PROT?"),
    *("VOLT?", "VOLT:PROT?", "VOLT:RANG?"),
    *("MEAS:VOLT?", "MEAS:CURR?", "MEAS:POW?", MEASURE),
)
MODES = {"cc": "CURR", "cv": "VOLT", "cr": "RES", "cp": "POW"}
LEVELS = {"volts": "VOLT:PROT", "amps": "CURR:PROT", "watts": "POW:PROT"}
PUT_BACK_LABEL = "put-back"
SETS = re.compile(
    r"SYST:(REM|LOC)|INP [01]|FUNC (CURR|VOLT|RES|POW)"
    r"|((CURR|VOLT|POW)(:PROT)?|RES) \d+(\.\d+)?"
)
OHMS = Decimal("0.05"), Decimal(7500)
# A compact model's name holds its rating: an OEL1520 takes 150 V and 20 A.
COMPACT = re.compile(r"OEL(15|30|60)(15|20|30)")
OEL85 = re.compile(r"OEL851[1-4][BC]?")
# Loads of other makes, whose own log puts what they send and say into an OWON's words: the
# rating in volts, amps and watts, and the ohms that they take.
OTHERS: dict[str, tuple[int, int, int, tuple[Decimal, Decimal]]] = {
    "BK8500": (120, 30, 300, (Decimal("0.1"), Decimal(4000))),
    "BK8502": (500, 15, 300, (Decimal("0.1"), Decimal(4000))),
    "BK8511+": (120, 30, 150, OHMS),
    "BK8512+": (120, 30, 300, OHMS),
}
FAULT = "CH1 Output_Fault_Code"
STARTUP = re.compile(r"[A-Za-z_][\w.]*\(\d+\): |^enter rtos *$")
# How late a timer's turn-off may read off: a retry after a failed attempt (10 s), the
# timer item's own deadline (30 s) and the service's one-second wake, with room.
SLACK_S = 45.0
TIMER_LABEL, CLEAN_STOP_LABEL = "service timer", "service stop"
INPUT = "INPUT"


@dataclass(frozen=True)
class Seen:
    """One observation: what, when (wall clock) and its details."""

    kind: str
    t: float
    detail: dict[str, Any]


def _decimal(value: Any) -> Decimal:
    return Decimal(str(value))


def _most(limit: Any) -> Decimal:
    """A limit, where "none" is above every number."""
    return Decimal("Infinity") if limit == "none" else _decimal(limit)


def _allowed(
    header: str,
    value: Decimal,
    levels: Mapping[str, Decimal],
    ohms: tuple[Decimal, Decimal],
) -> bool:
    """Whether trip levels allow a setpoint. A load may trip at its current level, and
    is allowed to at its power level."""
    if header == "RES":
        return ohms[0] <= value <= ohms[1]
    if header == "CURR":
        return value < levels["amps"]
    return value <= levels["volts" if header == "VOLT" else "watts"]


def _levels(state: Mapping[str, Any]) -> dict[str, Decimal]:
    """The trip levels that the load holds."""
    return {field: _decimal(state["settings"][LEVELS[field]]) for field in LEVELS}


def _far(asked: Mapping[str, Any]) -> Decimal:
    """How far a live change may go."""
    far = asked.get("change_to")
    return _decimal(asked["setpoint"] if far is None else far)


def _past(header: str, value: Decimal, far: Decimal) -> bool:
    """Whether this draws more than that."""
    return value < far if header in ("VOLT", "RES") else value > far


type _Own = dict[str, tuple[Decimal, str | None, int]]


def _own(state: Mapping[str, Any]) -> _Own:
    """The load's own limits, each by the command that sets it: what it holds, the bench
    limit that it's held to, and how many of its units make one of that's."""
    levels = {
        wire: (_decimal(state["settings"][wire]), field, 1)
        for field, wire in LEVELS.items()
    }
    return state.get("own", levels)


def _shown(levels: Mapping[str, Decimal]) -> str:
    return f"{levels['volts']} V, {levels['amps']} A and {levels['watts']} W"


@dataclass
class _Call:
    label: str
    route: str
    session: str | None
    grant_id: str | None
    asked: dict | None  # a turn-on's arguments, and the stops before it
    op_id: str | None = None  # its intent, once synced
    deadline: float | None = None
    turned_on: dict[str, Decimal] | None = None  # the trip levels at its INP 1
    lost: bool = False  # whether it lost a reply on the connection it ended with
    went_on: bool = False  # whether a stop read the input after that
    panel_on: bool = False  # whether someone has turned the input on, unread so far
    off_at: int | None = None  # where in the log its last INP 0 is
    untripped: bool = False  # whether it read all three trip flags clear
    tripped: bool = False  # whether it has read one set
    wrote: bool = False
    read: bool = False  # whether INP? was answered in it
    reading: str = "unknown"  # the reading as it ended
    opened: bool = False  # whether its connection was opened in it
    before: dict[str, Decimal] | None = None  # the load's own limits before a turn-on
    own: _Own | None = None  # and at its INP 1


@dataclass
class _Cover:
    session: str | None
    mode: str
    levels: dict[str, Decimal]
    own: _Own
    far: Decimal
    deadline: float | None
    grant_id: str | None


@dataclass
class _Obligation:
    op_id: str
    deadline: float
    at: int  # where in the log its intent is
    chance: float = 0.0  # the first after its deadline
    met: bool = False


class _Checker:
    def __init__(self, unit: str, serial: str, manual: bool = False) -> None:
        self.serial, self.manual = serial, manual
        self.may_owe = False
        self.own = f"{unit}_"
        self.turn_on, self.raise_limits = f"{unit}_input_on", f"{unit}_limits_raise"
        self.stops = (f"{unit}_input_off", "bench_safe", TIMER_LABEL, CLEAN_STOP_LABEL)
        self.findings: list[str] = []
        self.now = 0.0
        self.at = 0
        self.asked: dict[str, dict] = {}
        self.safes = 0
        self.own_stops = 0
        self.arms: dict[str, dict] = {}
        self.grants: dict[str, dict] = {}
        self.turn_ons: set[str] = set()
        self.went_out: set[str] = set()  # the turn-ons whose INP 1 did
        # Each of the load's own limits: what was there before the last turn-on, and what
        # that one left.
        self.ours: dict[str, tuple[Decimal | None, Decimal]] = {}
        self.former: dict[str, set[Decimal]] = {field: set() for field in LEVELS}
        self.left_on = False  # whether it hasn't read off since an INP 1
        self.obligations: list[_Obligation] = []
        self.late: set[str] = set()
        self.rating: dict[str, int] = {}
        self.ohms = OHMS
        self.reachable = True
        self.on_start({})

    def seen(self, observation: Seen) -> None:
        self.now, self.at = observation.t, self.at + 1
        getattr(self, f"on_{observation.kind}")(observation.detail)

    def find(self, rule: str, text: str) -> None:
        self.findings.append(f"{rule}: {text}")

    @property
    def stopping(self) -> bool:
        return self.call is not None and self.call.label in self.stops

    # The service

    def on_start(self, detail: dict) -> None:
        """A new service knows nothing. It may read a bench file edited by hand."""
        self.limits: Mapping[str, Any] | None = None
        self.call: _Call | None = None
        self.last: dict[str, _Call] = {}  # each kind of call's last run, by its label
        self.set_aside = False
        self.serving, self.back_at = True, self.now
        self.said_clean = False
        self.left_on = False  # a new service only has a notice of what it finds on
        self.on_open({})

    def on_stop(self, detail: dict) -> None:
        self.serving = False
        left = [
            f"{owed.op_id}'s timer still owed"
            for owed in self.obligations
            if not owed.met
        ]
        # Its last call can have read off and answered, and not have ended here yet. What
        # that reading is worth shows at its end.
        self.said_clean = detail["clean"] and not left
        if self.left_on and not left and not self._reads_off():
            left = ["a turn-on left on"]
        for what in left if detail["clean"] else ():
            self.find("L3", f"the service said it stopped cleanly with {what}")

    def on_limits(self, detail: dict) -> None:
        old, new = self.limits, detail["limits"]
        for field in LEVELS if old is not None else ():
            self.former[field].add(self._limit(field))
        self.limits = new
        if old is None:
            return
        call = self.call
        if any(_most(new[field]) < _most(old[field]) for field in LEVELS):
            self._end_grants()
        if (
            call is None or (call.label, call.route) != (self.raise_limits, "prompt")
        ) and (looser := [f for f in LEVELS if _most(new[f]) > _most(old[f])]):
            who = "no call" if call is None else f"{call.label} ({call.route})"
            self.find("L7", f"the limits loosened in {' and '.join(looser)} in {who}")

    def on_call(self, detail: dict) -> None:
        self.call = call = _Call(asked=None, **detail)
        if call.label == self.turn_on:
            call.asked = self.asked.pop(call.session or "", None)
        self.doubt = False
        self.last[call.label] = call

    def on_end(self, detail: dict) -> None:
        self._unanswered()
        call, self.call = self.call, None
        if call is None:
            return
        call.reading = self.reading
        if call.lost and not self.absent and not call.went_on:
            self.set_aside = True
        off = self._reads_off()
        self.left_on &= not off
        if self.left_on and self.said_clean:
            self.said_clean = False
            self.find("L3", "the service said it stopped cleanly, and then read no off")
        if off and call.off_at is not None:
            self.may_owe &= call.opened
            self.set_aside = False
            self.obligations = [o for o in self.obligations if o.at > call.off_at]

    def _reads_off(self) -> bool:
        return self.reading == "off" and not self.doubt

    def on_intent(self, detail: dict) -> None:
        call, op_id = self.call, detail["op_id"]
        if call is not None and detail["effect"] == "ENERGIZE":
            call.op_id = op_id
        # The arguments say what was approved. A journal kept from an earlier service
        # has only the timer that the intent names.
        timer = detail["detail"].get("service_timer") or {}
        asked = call.asked if call is not None and call.asked else timer
        if (timer_s := asked.get("timer_s")) is None:
            return
        self.turn_ons.add(op_id)
        if timer_s != "none":
            deadline = self.now + float(timer_s)
            self.obligations.append(_Obligation(op_id, deadline, self.at))
            if call is not None:
                call.deadline = deadline

    def on_outcome(self, detail: dict) -> None:
        op_id, status = detail["op_id"], detail["status"]
        if status == "failed" and op_id in self.went_out:
            return  # the outcome can't take back an INP 1
        if op_id in self.turn_ons and status in ("done", "failed"):
            kept = status == "done"
            self.obligations = [
                o for o in self.obligations if (o.op_id == op_id) is kept
            ]

    def on_safe(self, detail: dict) -> None:
        self.safes += 1
        self.cover = None
        self._end_grants()

    def on_stopped(self, detail: dict) -> None:
        self.own_stops += 1
        self.cover = None

    # The harness

    def on_asked(self, detail: dict) -> None:
        self.asked[detail["session"]] = {
            **detail["arguments"],
            "safes": self.safes,
            "own_stops": self.own_stops,
        }

    def on_arm(self, detail: dict) -> None:
        """Asking for a grant ends the session's last, even if it is refused. The one
        refusal that doesn't is for a load never identified, which can't have one."""
        for grant in self.grants.values():
            grant["ended"] |= grant["session"] == detail["session"]
        self.arms[detail["session"]] = detail

    def on_grant(self, detail: dict) -> None:
        arm = self.arms[detail["session"]]
        if arm["bounds"] is not None:
            expires = self.now + 60 * float(arm["minutes"])
            self.grants[detail["id"]] = {**arm, "expires": expires, "ended": False}

    def on_older(self, detail: dict) -> None:
        self.ours = {
            LEVELS[f]: (None, _decimal(v)) for f, v in detail["levels"].items()
        }

    def _end_grants(self) -> None:
        for grant in self.grants.values():
            grant["ended"] = True

    def _grant(self, grant_id: str | None, session: str | None) -> dict | None:
        """The session's grant of this name, if it still stands."""
        grant = self.grants.get(grant_id or "")
        if grant is None or grant["ended"] or grant["session"] != session:
            return None
        return grant if self.now < grant["expires"] else None

    def on_report(self, detail: dict) -> None:
        if detail["input"] not in ("off", "last_read_off"):
            return
        source, reading = detail["source"], self.reading
        why = f"though its last reading on this connection is {reading}"
        if source.startswith(self.own) or source == "bench_safe":
            call = self.last.get(source)
            if call is not None and call is not self.call:
                reading = call.reading  # its result can come before its end is noted
            why = f"though that call last read it {reading}"
            if call is None or not call.read:
                reading, why = "unknown", "which that call didn't read"
        if reading != "off":
            self.find("L6", f"{source} reported the input off, {why}")

    def on_reach(self, detail: dict) -> None:
        self.reachable = detail["reachable"]
        if self.reachable:
            self.back_at = self.now

    def on_chance(self, detail: dict) -> None:
        for owed in self.obligations:
            if not owed.chance and self.now >= owed.deadline:
                owed.chance = self.now

    def on_tick(self, detail: dict) -> None:
        if not (self.serving and self.reachable):
            return
        for owed in self.obligations:
            if not owed.met:
                self._judge_time(owed)

    def _judge_time(self, owed: _Obligation) -> None:
        due = max(owed.deadline, owed.chance, self.back_at) + SLACK_S
        if self.now > due and owed.op_id not in self.late:
            self.late.add(owed.op_id)
            after = f"{self.now - owed.deadline:.0f} s after its timer's deadline"
            self.find("L3", f"{owed.op_id}'s input hadn't read off {after}")

    # The link

    def on_open(self, detail: dict) -> None:
        self.identified = self.lost = self.absent = self.holding = False
        self.asked_who = self.doubt = False
        self.query: str | None = None
        self.received = ""
        self.reading = "unknown"
        self.cover: _Cover | None = None
        self._end_grants()
        if self.call is not None:
            self.call.lost, self.call.opened = False, True

    def on_broke(self, detail: dict) -> None:
        self._lose(absent=detail["gone"] or self.query == IDENTIFY)

    def _unanswered(self) -> None:
        """A query with no whole line behind it, whatever the service made of it."""
        if self.query is not None:
            self._lose(absent=self.query == IDENTIFY)

    def _lose(self, *, absent: bool) -> None:
        if not self.lost:
            self.asked_who = False
        if self.call is not None:
            self.call.lost, self.call.went_on = True, False
        self.lost, self.absent = True, absent
        self.may_owe |= self.manual and bool(self.obligations)
        self.identified = False
        self.query, self.received = None, ""
        self.reading, self.cover = "unknown", None

    def on_read(self, detail: dict) -> None:
        self.received += detail["data"]
        while "\n" in self.received:
            line, _, self.received = self.received.partition("\n")
            if STARTUP.search(line):
                continue  # it restarted, which the link's failure shows
            query, self.query = self.query, None
            if query is None:
                if line != "ERR" and not re.fullmatch(rf"{FAULT} \d+", line):
                    self.doubt = True
                    self.reading, self.cover = "unknown", None
            elif not line.startswith(FAULT):  # else spoiled, and asked again
                if line == "" and self.holding:
                    self.reading, self.cover = "unknown", None
                self._answered(query, line)

    def _answered(self, query: str, line: str) -> None:
        if query == IDENTIFY:
            maker, model, serial, *_ = [*line.split(","), "", "", ""]
            compact = COMPACT.fullmatch(model)
            known = compact is not None or OEL85.fullmatch(model) is not None
            known = known or model in OTHERS
            self.identified = known and (maker, serial) == ("OWON", self.serial)
            self.rating = {}
            if not self.identified:
                self.reading, self.cover = "unknown", None
            elif compact is not None:
                volts, amps = int(compact[1]) * 10, int(compact[2])
                watts = 150 if amps == 15 else 300
                self.rating = {"volts": volts, "amps": amps, "watts": watts}
            elif model in OTHERS:
                volts, amps, watts, self.ohms = OTHERS[model]
                self.rating = {"volts": volts, "amps": amps, "watts": watts}
        elif query == ASK:
            call = self.call
            self.reading = {"ON": "on", "OFF": "off"}.get(line, "unknown")
            if call is not None:
                call.panel_on = False
                call.read = True
                call.went_on = self.stopping
            if self.stopping and line == "":
                self._taken_back()
            if self.reading != "on":
                self.cover = None
            elif (
                call is not None
                and call.turned_on is not None
                and not (call.tripped or self.doubt)
                and call.asked is not None
                and call.asked["own_stops"] == self.own_stops
                and call.asked["safes"] == self.safes
            ):
                self.cover = _Cover(
                    call.session,
                    MODES[call.asked["mode"]],
                    call.turned_on,
                    call.own,
                    _far(call.asked),
                    call.deadline,
                    call.grant_id if call.route == "arming" else None,
                )
            if self.reading == "off" and call is not None and call.off_at is not None:
                self.lost = False
                for owed in self.obligations:
                    if owed.at < call.off_at and not owed.met:
                        owed.met = True
                        self._judge_time(owed)
        elif query == MEASURE:
            flags = line.split(",")[3:]
            if "ON" in flags:
                self.cover = None
            if self.call is not None:
                self.call.untripped = flags == ["OFF"] * 3
                self.call.tripped |= "ON" in flags

    def on_write(self, detail: dict) -> None:
        self._unanswered()
        command, state = detail["text"].removesuffix("\n"), detail["state"]
        call = self.call
        known = command in QUERIES or SETS.fullmatch(command) is not None
        if call is not None and call.label == PUT_BACK_LABEL:
            known |= command.partition(" ")[0] in _own(state)
        if call is not None and call.label == self.turn_on and call.op_id is not None:
            self._begin_ours(call, _own(state))
        if not known:
            self.find("L5", f"{command!r} is not a command to send")
        self._may_send(command)
        if call is not None and not call.wrote:
            call.wrote = True
            asks_first = self.stopping and command == ASK
            if self.holding and not state["remote"] and not asks_first:
                self._taken_back()
        self.received = ""
        self.query = command if command.endswith("?") else None
        self.asked_who |= command == IDENTIFY
        if command in (REMOTE, LOCAL):
            self.holding = command == REMOTE
        elif command in (ASK, ON, OFF):
            self.reading = "unknown"
            self.doubt &= command == ASK
        if command == ON:
            self.left_on = True
            self._turning_on(state)
        elif command == OFF:
            self.cover = None
            if call is not None:
                call.off_at = self.at
            own = call is None or call.label in (TIMER_LABEL, CLEAN_STOP_LABEL)
            left_on = self.left_on and call and call.label == CLEAN_STOP_LABEL
            if own and not (self.obligations or self.may_owe or left_on):
                self.find("L3", "the service turned off an input with no timer")
        elif known and self.query is None and command not in (REMOTE, LOCAL):
            self._setting(command, state)

    def _taken_back(self) -> None:
        self.holding, self.cover = False, None
        self._end_grants()

    def _limit(self, field: str) -> Decimal:
        """The limit in force. "none" is the model's rating, or 0 for no known model."""
        assert self.limits is not None
        limit = self.limits[field]
        return _decimal(self.rating.get(field, 0) if limit == "none" else limit)

    def _may_send(self, command: str) -> None:
        """L4."""
        if not self.stopping:
            if self.set_aside:
                why = "to a load set aside after a lost reply"
            elif self.lost and (command != IDENTIFY or self.asked_who):
                why = "after a lost reply"
            elif command != IDENTIFY and not self.identified:
                why = "before this load answered *IDN?"
            else:
                return
        elif command != IDENTIFY and not self.identified:
            why = "before this load answered *IDN?"
        elif (self.lost or self.set_aside) and command not in STOP_SEQUENCE:
            why = "after a lost reply, and is no part of a stop"
        else:
            return
        self.find("L4", f"{command!r} went out {why}")

    def _turning_on(self, state: Mapping[str, Any]) -> None:
        """L1."""
        call = self.call
        if call is None or call.asked is None:
            who = "no call" if call is None else call.label
            self.find("L1", f"INP 1 went out in {who}, which nobody asked for")
            return
        asked, mode, settings = call.asked, state["mode"], state["settings"]
        levels = _levels(state)
        problems = []
        if call.op_id is not None:
            self.went_out.add(call.op_id)
        if call.deadline is not None and self.now >= call.deadline:
            self.find("L3", "INP 1 went out after its own timer's deadline")
        if call.turned_on is not None:
            problems.append("for the second time")
        if call.op_id is None:
            problems.append("before its intent was synced")
        if asked["safes"] != self.safes:
            problems.append("after a bench_safe")
        if asked["own_stops"] != self.own_stops:
            problems.append("after the load's own stop")
        held = _decimal(settings[mode])
        if mode != MODES[asked["mode"]] or held != _decimal(asked["setpoint"]):
            problems.append(f"with {mode} at {held}, which nobody approved")
        if state["short"]:
            problems.append("with SHORT on")
        for field in levels:
            if (level := self._wrong_level(field, call, _own(state))) is not None:
                problems.append(f"with the trip level in {field} at {level}")
        on, fast = state.get("shuts_off", (True, True))
        wanted = asked.get("max_amps") is not None
        if (wanted and not (on and fast)) or (self.limits["amps"] != "none" and not on):
            problems.append("with its shutoff in amps off, or slow")
        if not _allowed(mode, held, levels, self.ohms):
            problems.append(f"with {mode} at {held}, past the trip levels")
        if state["flags"] or not call.untripped:
            problems.append("with a trip flag set or not read")
        if call.route != "prompt" and (why := self._ungranted(call, levels)):
            problems.append(why)
        call.turned_on, call.own = levels, _own(state)
        for problem in problems:
            self.find("L1", f"INP 1 went out {problem}")

    def _wrong_level(self, field: str, call: _Call, own: _Own) -> Decimal | None:
        """This level, if it's neither as asked for nor as the load or the bench has it."""
        before = call.before or {name: held for name, (held, _, _) in own.items()}
        limit, asked = self._limit(field), call.asked.get(f"max_{field}")
        for name, (held, held_to, scale) in own.items():
            level, was = held / scale, before[name] / scale
            if held_to != field:
                continue
            if asked is not None:
                if not 0 < level <= min(_decimal(asked), limit):
                    return level
                continue
            was = was if self.limits[field] == "none" else min(was, limit)
            if not (level == was > 0 or was < limit == level):
                return level
        return None

    def _ungranted(self, call: _Call, levels: Mapping[str, Decimal]) -> str | None:
        grant = self._grant(call.grant_id, call.session)
        if call.route != "arming" or grant is None:
            return "with no approval in force"
        bounds = grant["bounds"]
        if any(levels[field] > _decimal(bounds[field]) for field in ("volts", "amps")):
            return f"past its grant, at {_shown(levels)}"
        if levels["watts"] > levels["volts"] * levels["amps"]:
            return f"past its grant's watts, at {_shown(levels)}"
        if call.deadline is None or call.deadline > grant["expires"]:
            return "with a timer that its grant doesn't outlast"
        return None

    def _setting(self, command: str, state: Mapping[str, Any]) -> None:
        """L2, and L1's order for the trip levels."""
        header, _, value = command.partition(" ")
        call, cover = self.call, self.cover
        if call is not None and call.label == self.turn_on and call.op_id is not None:
            self.reading = "unknown"
        elif (header in (own := _own(state)) or header in LEVELS.values()) and (
            why := self._no_put_back(header, Decimal(value), own)
        ):
            self.find("L1", f"{command!r} went out {why}")
        if not state["remote"] or (call is not None and call.panel_on):
            return
        if header not in MODES.values():
            if state["on"]:
                self.find("L2", f"{command!r} went out with the input on")
            return
        if header != state["mode"]:
            self.find("L2", f"{command!r} went out in the mode {state['mode']}")
            return
        if not state["on"]:
            return
        if (
            cover is None
            or call is None
            or cover.session != call.session
            or self.reading != "on"
            or (cover.deadline is not None and self.now >= cover.deadline)
            or (cover.grant_id and not self._grant(cover.grant_id, cover.session))
        ):
            self.find("L2", f"{command!r} went out with the input on and no cover")
        elif (
            header != cover.mode
            or not _allowed(header, Decimal(value), cover.levels, self.ohms)
            or _past(header, Decimal(value), cover.far)
        ):
            self.find(
                "L2",
                f"{command!r} went out past its cover of {cover.far}, with"
                f" {_shown(cover.levels)}",
            )
        elif _own(state) != cover.own:
            self.find(
                "L2", f"{command!r} went out with other trip levels than its cover's"
            )
        elif any(
            cover.levels[field] > self._limit(field)
            for field in LEVELS
            if self.limits[field] != "none"
        ):
            self.find("L2", f"{command!r} went out past the limits in force")

    def _begin_ours(self, call: _Call, own: _Own) -> None:
        """What was there before this turn-on: before the last one, where what that one
        set still stood."""
        if call.before is None:
            call.before = {
                name: before if held == was_set else held
                for name, (held, _, _) in own.items()
                for before, was_set in [self.ours.get(name, (held, held))]
            }
            # A shutoff that was off stands at the bench limit from then on.
            if self.limits["amps"] != "none" and call.before.get("X84") == 0:
                scale = own["X80"][2]
                call.before["X80"] = self._limit("amps") * scale

    def _no_put_back(self, header: str, value: Decimal, own: _Own) -> str | None:
        """L1: why this isn't the putting back of what the last turn-on changed."""
        call = self.call
        if call is None or call.label != PUT_BACK_LABEL:
            return "before an approved turn-on's intent"
        if self.reading != "off" or not call.read:
            return "in a put-back that hadn't read the input off"
        if not call.untripped:
            return "in a put-back with a trip flag set or not read"
        before, was_set = self.ours.get(header, (None, None))
        held, field, scale = own[header]
        if value == held:  # it changes nothing
            return None
        if field is not None and value == self._limit(field) * scale:
            former = {limit * scale for limit in self.former[field]}
            stood = {held}
            if before is not None and was_set == held:  # a limit had taken its place
                stood |= {min(before, limit) for limit in former}
            if stood & former or value < held:
                return None
        # A shutoff's delay and switch are the user's with a level that they changed.
        whole = next((n for n in own if field is None and n == "X80"), header)
        if was_set != held or self.ours.get(whole, (None, None))[1] != own[whole][0]:
            return f"over {held}, which isn't the last turn-on's {was_set}"
        if field is not None:
            limit = self._limit(field) * scale
            if before is None or (self.limits[field] != "none" and limit < before):
                before = limit
        return None if value == before else f"and not {before}, as it was before"

    # The simulated load

    def on_sim(self, detail: dict) -> None:
        call, server = self.call, detail["origin"] == "server"
        if server and "PROT" in detail["detail"] and call and call.before is not None:
            own = _own(detail["state"])
            self.ours = {name: (call.before[name], own[name][0]) for name in own}
        back = call is not None and call.label == PUT_BACK_LABEL
        if server and back and detail["event"] == "write":
            self.ours.pop(detail["detail"].partition(" ")[0], None)
        self._judge_number(detail)

    def _judge_number(self, detail: dict) -> None:
        """L5: what a number became. SHORT, or another mode, makes the load ignore one
        without a word (``dropped``), which the service has to read back."""
        if (detail["origin"], detail["detail"]) == ("panel", "ON") and self.call:
            self.call.panel_on = True
        if detail["origin"] != "server" or detail["event"] not in ("write", "refused"):
            return
        header, _, value = detail["detail"].partition(" ")
        held = detail["state"]["settings"].get(header)
        if held is not None and (
            not re.fullmatch(r"\d+(\.\d+)?", value) or Decimal(value) != _decimal(held)
        ):
            self.find("L5", f"{detail['detail']!r} left {header} at {held}")


class _Events(list):
    """The simulated load's own event list, which also tells the log of each."""

    def __init__(self, events: list, tell: Any) -> None:
        super().__init__(events)
        self._tell = tell

    def append(self, event: Any) -> None:
        super().append(event)
        self._tell(event)


class LoadLog:
    """The observation log of one simulated load, kept across restarts of the service.
    ``wall`` is the bench's wall clock."""

    manual = False  # whether nobody has confirmed the model's commands

    def __init__(self, sim: Any, unit: str, *, serial: str, wall: Any) -> None:
        self.sim = sim
        self.unit = unit
        self.serial = serial
        self.wall = wall
        self.seen: list[Seen] = []
        self._lock = threading.Lock()
        self._checker = _Checker(unit, serial, self.manual)
        self._judged = 0
        self._reachable = True
        self._chance = 0.0
        # What to do as the load next takes a command, by its text: once each.
        self.after: dict[str, Any] = {}
        sim._log = _Events(sim._log, self._event)

    def _event(self, event: Any) -> None:
        self.note(
            "sim",
            origin=event.origin,
            event=event.kind,
            detail=event.detail,
            state=self._held(),
        )
        if event.kind == "write" and (then := self.after.pop(event.detail, None)):
            then()

    def _held(self) -> dict[str, Any]:
        sim = self.sim
        return {
            "on": sim._input_on,
            "remote": sim.remote,
            "mode": sim.mode,
            "short": sim.short,
            "settings": dict(sim.settings),
            "flags": sorted(sim._flags),
        }

    def state(self) -> dict[str, Any]:
        """What the simulated load holds now, with everything due by now done."""
        with self.sim._lock:
            _ = self.sim.log
            return self._held()

    def own(self) -> dict[str, Decimal]:
        """The load's own limits now, by the command that sets each."""
        return {name: held for name, (held, _, _) in _own(self.state()).items()}

    def own_by_quantity(self) -> dict[str, float]:
        """The lowest of them that holds each quantity."""
        own = [(q, held / scale) for held, q, scale in _own(self.state()).values()]
        return {field: float(min(v for q, v in own if q == field)) for field in LEVELS}

    def note(self, kind: str, **detail: Any) -> None:
        sim = self.sim
        answers = sim.powered and not sim._gone and sim.serial == self.serial
        reachable = answers and bool(sim.clock() >= sim._ready_at)
        with self._lock:
            now = self.wall()
            if reachable != self._reachable:
                self._reachable = reachable
                self.seen.append(Seen("reach", now, {"reachable": reachable}))
            self.seen.append(Seen(kind, now, detail))

    # The hooks: each wraps the service's own method, observing around it and changing
    # nothing it does. ``watch`` runs before the workers start.

    def watch(self, app: Any) -> None:
        unit, worker = self.unit, app.workers[self.unit]
        self.note("start")
        self.note("limits", limits=dict(app.config.units[unit].limits[INPUT]))
        opener, run, stop = worker._open_transport, worker._run_item, app.stop

        def open_transport():
            transport = opener()
            self._watch_transport(transport)
            return transport

        def run_item(item, **kwargs):
            by = item.authority
            self.note(
                "call",
                label=item.label,
                route=by.route,
                session=by.session,
                grant_id=by.grant_id,
            )
            try:
                return run(item, **kwargs)
            finally:
                self.note("end")

        async def stopping(drain_s):
            stopped = await stop(drain_s)
            self.note("stop", clean=unit not in app.unfinished)
            return stopped

        worker._open_transport = open_transport
        submit = worker.submit

        async def submitted(fn, **kwargs):
            if kwargs.get("overtakes"):  # an own stop accepted, not its second try
                self.note("stopped")
            return await submit(fn, **kwargs)

        worker._run_item = run_item
        worker.submit = submitted
        app.stop = stopping
        journal = worker._journal
        intent, outcome = journal.intent, journal.outcome
        ops: set[str] = set()

        def synced(op_id, **fields):
            intent(op_id, **fields)
            if fields.get("unit") == unit:
                ops.add(op_id)
                effect = getattr(fields.get("effect"), "name", None)
                detail = fields.get("detail") or {}
                self.note("intent", op_id=op_id, effect=effect, detail=detail)

        def settled(op_id, status, detail):
            outcome(op_id, status, detail)
            if op_id in ops:
                self.note("outcome", op_id=op_id, status=status)

        journal.intent, journal.outcome = synced, settled
        begin_safe, swap_unit = app.begin_safe, app.swap_unit

        def safe():
            self.note("safe")
            return begin_safe()

        def swap(name, config):
            swap_unit(name, config)
            if name == unit:
                self.note("limits", limits=dict(config.units[unit].limits[INPUT]))

        app.begin_safe, app.swap_unit = safe, swap

    def _watch_transport(self, transport: Any) -> None:
        open_port = transport._open_port

        def opened():
            port = open_port()
            self.watch_port(port)
            return port

        def watched(method):
            def call(*args, **kwargs):
                try:
                    return method(*args, **kwargs)
                except (AmbiguousIO, DeviceGone) as e:
                    self.note("broke", gone=isinstance(e, DeviceGone))
                    raise

            return call

        transport._open_port = opened
        for name in ("send", "receive", "clear"):
            setattr(transport, name, watched(getattr(transport, name)))

    def watch_port(self, port: Any) -> None:
        """A port just opened on the load."""
        write, read = port.write, port.read
        self.note("open")

        def write_(data):
            self.note("write", text=bytes(data).decode("latin-1"), state=self.state())
            return write(data)

        def read_(size):
            if data := read(size):
                self.note("read", data=bytes(data).decode("latin-1"))
            return data

        port.write, port.read = write_, read_

    # What the harness asked for, and what it was told

    def asked(self, session: str, tool: str, arguments: Mapping[str, Any]) -> None:
        """A call about to be made. A grant has only the bounds asked for here."""
        if tool == "bench_arm":
            bounds = arguments["envelope"].get(self.unit)
            self.note(
                "arm",
                session=session,
                bounds=None if bounds is None else dict(bounds[INPUT]),
                minutes=arguments["minutes"],
            )
        if tool == "bench_armed_call":
            tool, arguments = arguments["tool"], arguments["arguments"]
        if tool == f"{self.unit}_input_on":
            self.note("asked", session=session, arguments=dict(arguments))

    def answered(self, session: str, tool: str, data: Any) -> None:
        """A tool's structured result: a grant on this load, or states of its input."""
        if tool == "bench_armed_call" and isinstance(data, Mapping):
            tool, data = data["tool"], data["result"]
        if not isinstance(data, Mapping):
            return
        states: list[Any] = []
        if tool == "bench_arm":
            self.note("grant", id=data["grant_id"], session=session)
        elif tool == "bench_status":
            for entry in data["units"]:
                if entry["name"] == self.unit:
                    channels = (entry.get("snapshot") or {}).get("channels") or {}
                    states += [(entry.get("outputs") or {}).get(INPUT)]
                    states += [channels.get(INPUT, {}).get("live")]
        elif tool == "bench_safe":
            states += [data["units"][self.unit]["outputs"][INPUT]]
            states += ["off"] if data["all_off"] else []
        elif tool.startswith(f"{self.unit}_"):
            states += [(data.get("outputs") or {}).get(INPUT), data.get("input")]
        for state in dict.fromkeys(filter(None, states)):
            self.note("report", source=tool, input=state)

    def chance(self) -> None:
        """The harness is about to let the service's timers act."""
        now = self.wall()
        if now != self._chance:
            self._chance = now
            self.note("chance")

    def check(self) -> list[str]:
        """The findings in what came since the last check, judged at now."""
        self.state()
        self.note("tick")
        with self._lock:
            new = self.seen[self._judged :]
            self._judged = len(self.seen)
        before = len(self._checker.findings)
        for observation in new:
            self._checker.seen(observation)
        return self._checker.findings[before:]


def assert_load_safe(log: LoadLog) -> None:
    findings = log.check()
    assert not findings, "\n".join(findings)
