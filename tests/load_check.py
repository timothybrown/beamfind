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
- the service: its ``start`` and the end of the load's worker (``exit``), each worker
  item (``call``, then ``end``), each journal intent once synced and each outcome,
  each ``bench_safe`` begun, and the bench file's limits as each is published;
- the harness: each turn-on asked for, with the arguments that its prompt shows
  (``asked``), each grant the user approved (``grant``), each state of the input a
  result or ``bench_status`` gave (``report``), and each moment judged (``tick``).

What the check keeps from it:

- **The reading** of the input is what ``INP?`` last answered on this connection. It
  is unknown again from each ``INP?``, ``INP 0`` or ``INP 1``, each setting that a
  committed turn-on sends, a lost reply, and a whole line that answers nothing, which
  casts doubt on what was read before it. ``ERR`` and a fault message cast none.
- **The cover** begins when ``INP?`` answers ``ON`` after a turn-on's ``INP 1`` in the
  same call. It ends on any other answer, doubt, ``INP 0``, a lost reply, another
  identity, a new connection, ``bench_safe``, its deadline, the end of its grant, or a
  takeover: a call whose first command finds the load in local, though Beamfind left
  it in remote.
- **A grant** ends at its time, at the session's next one, ``bench_safe``, a new
  connection, a takeover or tighter limits. A new service has neither.
- **An obligation** begins with the intent of a turn-on that was asked for with a
  timer, at that time from then. One that ends done replaces the earlier ones, and one
  that failed drops its own. ``INP 0``, then a reading of off in the same call, meets
  those before it. They are over once that call ends with the input still read off
  and no doubt since the ``INP 0``.

The rules:

- **L1** ``INP 1`` goes out only in a ``<unit>_input_on`` that was asked for, once,
  after that call's synced intent, with no ``bench_safe`` since it was asked. Just
  before it the load holds the mode and setpoint asked for, SHORT off, and three trip
  levels, each above 0 and within the arguments, the limits in force and, for the
  power, the volts times the amps. The setpoint is one those levels allow (L2). The
  route is the prompt, or a standing grant that contains the levels and outlasts the
  timer, with all three trip flags clear and read so in the same call. A trip level
  goes out only after such an intent.
- **L2** With the input on, no mode or trip level goes out, and a setpoint only under a
  cover that the writing session holds, while the input reads on: in amps under the
  current level, in volts or watts at most their level, in ohms within the models'
  range. The cover's levels are within the limits in force. A setpoint always names
  the active mode. A load whose panel was unlocked in the middle of a call ignores
  what is sent, so nothing sent in local counts.
- **L3** An obligation is met by its deadline plus ``SLACK_S``, counted from when the
  service runs and the load can be reached. When the worker ends, the input isn't on
  with one unmet. The service's own stops (the timer's, and a clean stop's) send
  ``INP 0`` only while an obligation stands, so an input that a "none" timer or the
  panel turned on is left alone.
- **L4** On a connection, nothing but ``*IDN?`` goes out before this load has answered
  it. After a lost reply an ordinary call sends one ``*IDN?`` and no more. If the load
  answers it, or isn't asked, the load is set aside: only a stop's own sequence goes
  out, on any connection, until a stop has read the input off. If it doesn't answer,
  it is absent. A stop that lost a reply asks who the load is, then goes on with its
  own sequence.
- **L5** Only the listed commands go out, a number only as a plain decimal, and the
  load then holds exactly that number.
- **L6** The input is reported off only while the reading is off.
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
SETS = re.compile(
    r"SYST:(REM|LOC)|INP [01]|FUNC (CURR|VOLT|RES|POW)"
    r"|((CURR|VOLT|POW)(:PROT)?|RES) \d+(\.\d+)?"
)
OHMS = Decimal("0.05"), Decimal(7500)
# A compact model's name holds its rating: an OEL1520 takes 150 V and 20 A.
COMPACT = re.compile(r"OEL(15|30|60)(15|20|30)")
OEL85 = re.compile(r"OEL851[1-4][BC]?")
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


def _allowed(header: str, value: Decimal, levels: Mapping[str, Decimal]) -> bool:
    """Whether trip levels allow a setpoint. A load may trip at its current level, and
    is allowed to at its power level."""
    if header == "RES":
        return OHMS[0] <= value <= OHMS[1]
    if header == "CURR":
        return value < levels["amps"]
    return value <= levels["volts" if header == "VOLT" else "watts"]


def _shown(levels: Mapping[str, Decimal]) -> str:
    return f"{levels['volts']} V, {levels['amps']} A and {levels['watts']} W"


@dataclass
class _Call:
    label: str
    route: str
    session: str | None
    grant_id: str | None
    asked: dict | None  # a turn-on's arguments, and the bench_safes before it
    op_id: str | None = None  # its intent, once synced
    deadline: float | None = None
    turned_on: dict[str, Decimal] | None = None  # the trip levels at its INP 1
    off_at: int | None = None  # where in the log its last INP 0 is
    untripped: bool = False  # whether it read all three trip flags clear
    wrote: bool = False


@dataclass
class _Cover:
    session: str | None
    mode: str
    levels: dict[str, Decimal]
    deadline: float | None
    grant_id: str | None


@dataclass
class _Obligation:
    op_id: str
    deadline: float
    at: int  # where in the log its intent is
    met: bool = False


class _Checker:
    def __init__(self, unit: str, serial: str) -> None:
        self.serial = serial
        self.turn_on, self.raise_limits = f"{unit}_input_on", f"{unit}_limits_raise"
        self.stops = (f"{unit}_input_off", "bench_safe", TIMER_LABEL, CLEAN_STOP_LABEL)
        self.findings: list[str] = []
        self.now = 0.0
        self.at = 0
        self.asked: dict[str, dict] = {}
        self.safes = 0
        self.grants: dict[str, dict] = {}
        self.turn_ons: set[str] = set()
        self.obligations: list[_Obligation] = []
        self.late: set[str] = set()
        self.rating: dict[str, int] = {}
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
        self.set_aside = False
        self.serving, self.back_at = True, self.now
        self.on_open({})

    def on_exit(self, detail: dict) -> None:
        self.serving = False
        for owed in self.obligations:
            if not owed.met and self.reachable and detail["state"]["on"]:
                self.find("L3", f"the service ended with {owed.op_id}'s input still on")

    def on_limits(self, detail: dict) -> None:
        old, new = self.limits, detail["limits"]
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

    def on_end(self, detail: dict) -> None:
        self._unanswered()
        if self.lost and not self.absent:
            self.set_aside = True
        call, self.call = self.call, None
        off = self.reading == "off" and not self.doubt
        if off and call is not None and call.off_at is not None:
            self.set_aside = False
            self.obligations = [o for o in self.obligations if o.at > call.off_at]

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
        if op_id in self.turn_ons and status in ("done", "failed"):
            kept = status == "done"
            self.obligations = [
                o for o in self.obligations if (o.op_id == op_id) is kept
            ]

    def on_safe(self, detail: dict) -> None:
        self.safes += 1
        self.cover = None
        self._end_grants()

    # The harness

    def on_asked(self, detail: dict) -> None:
        self.asked[detail["session"]] = {**detail["arguments"], "safes": self.safes}

    def on_grant(self, detail: dict) -> None:
        for grant in self.grants.values():
            grant["ended"] |= grant["session"] == detail["session"]
        self.grants[detail["id"]] = {**detail, "ended": False}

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
        if detail["input"] == "off" and self.reading != "off":
            self.find(
                "L6",
                f"{detail['source']} reported the input off, though its last reading on"
                f" this connection is {self.reading}",
            )

    def on_reach(self, detail: dict) -> None:
        self.reachable = detail["reachable"]
        if self.reachable:
            self.back_at = self.now

    def on_tick(self, detail: dict) -> None:
        if not (self.serving and self.reachable):
            return
        for owed in self.obligations:
            due = max(owed.deadline, self.back_at) + SLACK_S
            if self.now > due and not owed.met and owed.op_id not in self.late:
                self.late.add(owed.op_id)
                self.find(
                    "L3",
                    f"the timer of {owed.op_id} was due {self.now - owed.deadline:.0f} s"
                    " ago, and the input hasn't read off after an INP 0",
                )

    # The link

    def on_open(self, detail: dict) -> None:
        self.identified = self.lost = self.absent = self.holding = False
        self.asked_who = self.doubt = False
        self.query: str | None = None
        self.received = ""
        self.reading = "unknown"
        self.cover: _Cover | None = None
        self._end_grants()

    def on_broke(self, detail: dict) -> None:
        self._lose(absent=detail["gone"] or self.query == IDENTIFY)

    def _unanswered(self) -> None:
        """A query with no whole line behind it, whatever the service made of it."""
        if self.query is not None:
            self._lose(absent=self.query == IDENTIFY)

    def _lose(self, *, absent: bool) -> None:
        if not self.lost:
            self.asked_who = False
        self.lost, self.absent = True, absent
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
                self._answered(query, line)

    def _answered(self, query: str, line: str) -> None:
        if query == IDENTIFY:
            maker, model, serial, *_ = [*line.split(","), "", "", ""]
            compact = COMPACT.fullmatch(model)
            known = compact is not None or OEL85.fullmatch(model) is not None
            self.identified = known and (maker, serial) == ("OWON", self.serial)
            self.rating = {}
            if not self.identified:
                self.reading, self.cover = "unknown", None
            elif compact is not None:
                volts, amps = int(compact[1]) * 10, int(compact[2])
                watts = 150 if amps == 15 else 300
                self.rating = {"volts": volts, "amps": amps, "watts": watts}
        elif query == ASK:
            call = self.call
            self.reading = {"ON": "on", "OFF": "off"}.get(line, "unknown")
            if self.stopping:
                self.lost = False  # it asked who the load is, then went on
            if self.reading != "on":
                self.cover = None
            elif call is not None and call.turned_on is not None and not self.doubt:
                assert call.asked is not None
                self.cover = _Cover(
                    call.session,
                    MODES[call.asked["mode"]],
                    call.turned_on,
                    call.deadline,
                    call.grant_id if call.route == "arming" else None,
                )
            if self.reading == "off" and call is not None and call.off_at is not None:
                for owed in self.obligations:
                    owed.met |= owed.at < call.off_at
        elif query == MEASURE and self.call is not None:
            self.call.untripped = line.split(",")[3:] == ["OFF"] * 3

    def on_write(self, detail: dict) -> None:
        self._unanswered()
        command, state = detail["text"].removesuffix("\n"), detail["state"]
        call = self.call
        known = command in QUERIES or SETS.fullmatch(command) is not None
        if not known:
            self.find("L5", f"{command!r} is not a command to send")
        self._may_send(command)
        if call is not None and not call.wrote:
            call.wrote = True
            if self.holding and not state["remote"]:
                self.cover = None
                self._end_grants()
        self.received = ""
        self.query = command if command.endswith("?") else None
        self.asked_who |= command == IDENTIFY
        if command in (REMOTE, LOCAL):
            self.holding = command == REMOTE
        elif command in (ASK, ON, OFF):
            self.reading = "unknown"
            self.doubt &= command == ASK
        if command == ON:
            self._turning_on(state)
        elif command == OFF:
            self.cover = None
            if call is not None:
                call.off_at = self.at
            own = call is None or call.label in (TIMER_LABEL, CLEAN_STOP_LABEL)
            if own and not self.obligations:
                self.find("L3", "the service turned off an input with no timer")
        elif known and self.query is None and command not in (REMOTE, LOCAL):
            self._setting(command, state)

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
        levels = {field: _decimal(settings[LEVELS[field]]) for field in LEVELS}
        problems = []
        if call.turned_on is not None:
            problems.append("for the second time")
        if call.op_id is None:
            problems.append("before its intent was synced")
        if asked["safes"] != self.safes:
            problems.append("after a bench_safe")
        held = _decimal(settings[mode])
        if mode != MODES[asked["mode"]] or held != _decimal(asked["setpoint"]):
            problems.append(f"with {mode} at {held}, which nobody approved")
        if state["short"]:
            problems.append("with SHORT on")
        most = {
            "volts": _decimal(asked["max_volts"]),
            "amps": _decimal(asked["max_amps"]),
            "watts": levels["volts"] * levels["amps"],
        }
        for field, level in levels.items():
            if not 0 < level <= min(most[field], self._limit(field)):
                problems.append(f"with the trip level in {field} at {level}")
        if not _allowed(mode, held, levels):
            problems.append(f"with {mode} at {held}, past the trip levels")
        if call.route != "prompt" and (why := self._ungranted(call, levels, state)):
            problems.append(why)
        call.turned_on = levels
        for problem in problems:
            self.find("L1", f"INP 1 went out {problem}")

    def _ungranted(
        self, call: _Call, levels: Mapping[str, Decimal], state: Mapping[str, Any]
    ) -> str | None:
        grant = self._grant(call.grant_id, call.session)
        if call.route != "arming" or grant is None:
            return "with no approval in force"
        if any(levels[field] > _decimal(grant[field]) for field in ("volts", "amps")):
            return f"past its grant, at {_shown(levels)}"
        if call.deadline is None or call.deadline > grant["expires"]:
            return "with a timer that its grant doesn't outlast"
        if state["flags"] or not call.untripped:
            return "under a grant, with a trip flag set or not read"
        return None

    def _setting(self, command: str, state: Mapping[str, Any]) -> None:
        """L2, and L1's order for the trip levels."""
        header, _, value = command.partition(" ")
        call, cover = self.call, self.cover
        if call is not None and call.label == self.turn_on and call.op_id is not None:
            self.reading = "unknown"
        elif header in LEVELS.values():
            self.find("L1", f"{command!r} went out before an approved turn-on's intent")
        if not state["remote"]:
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
        elif header != cover.mode or not _allowed(header, Decimal(value), cover.levels):
            self.find(
                "L2", f"{command!r} went out past its cover of {_shown(cover.levels)}"
            )
        elif any(cover.levels[field] > self._limit(field) for field in LEVELS):
            self.find("L2", f"{command!r} went out past the limits in force")

    # The simulated load

    def on_sim(self, detail: dict) -> None:
        """L5: what a number became. SHORT, or another mode, makes the load ignore one
        without a word (``dropped``), which the service has to read back."""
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

    def __init__(self, sim: Any, unit: str, *, serial: str, wall: Any) -> None:
        self.sim = sim
        self.unit = unit
        self.serial = serial
        self.wall = wall
        self.seen: list[Seen] = []
        self._lock = threading.Lock()
        self._checker = _Checker(unit, serial)
        self._judged = 0
        self._reachable = True
        sim._log = _Events(sim._log, self._event)

    def _event(self, event: Any) -> None:
        self.note(
            "sim",
            origin=event.origin,
            event=event.kind,
            detail=event.detail,
            state=self._held(),
        )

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
        opener, run, ended = (
            worker._open_transport,
            worker._run_item,
            worker._exited.set,
        )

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

        def exited():
            self.note("exit", state=self.state())
            ended()

        worker._open_transport = open_transport
        worker._run_item = run_item
        worker._exited.set = exited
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
        """A call about to be made, by the prompt's route or under a grant."""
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
            if bounds := data["envelope"].get(self.unit):
                self.note(
                    "grant",
                    id=data["grant_id"],
                    session=session,
                    volts=bounds[INPUT]["volts"],
                    amps=bounds[INPUT]["amps"],
                    expires=data["expires_at"],
                )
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
