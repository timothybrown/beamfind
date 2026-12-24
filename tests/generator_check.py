"""An independent check of a simulated generator's safety rules, G1 to G7.

The check reads one ordered log of a generator unit (``GeneratorLog``) and judges
it by the rules below. Its peaks come from the simulated generator's own display,
and its covers, timers and refused forms from what it saw: it never asks the
generator class for its peak model, covers, predictions or timer, and every
header, level rule and constant it needs is written out here.

The log, one ``Seen`` per observation, each dated on the bench's wall clock:

- the wire, from the transport's kernel port: each ``open`` of a descriptor, each
  message ``write``-ten (as text), each ordinary ``read`` and each ``raw`` bulk-in
  read (empty when it came back with nothing), each lost reply or broken exchange
  (``broke``) and each ``poison``;
- the simulated generator: each event of its own log (``sim``: a unit the server
  sent that acted, one it refused, an output change, a panel key, the power),
  with what it displays just after (``state``: the output, the shape, any active
  internal modulation waveform, the load setting, and the amplitude and offset
  as shown at that load);
- the service: each worker item (``call``, with its label, route, session and
  grant, then ``end``), each journal intent once synced and each outcome, each
  ``bench_safe`` begun, each of the generator's own stops accepted (``stopped``, which
  ends its covers and no grant), and the bench file's limits as each is published;
- the harness: each grant the user approved (``grant``) and each ``bench_arm``
  asked for (``arm``, which ends the session's earlier grant), each output state a
  tool result or ``bench_status`` reported (``report``), each restart of the
  service, each spell the generator can't be reached (``unreachable``, after a
  power cycle) and each moment the bench is judged (``tick``).

Peaks are judged at the generator's displayed resolution, and a value exactly at a
bound is inside it. The shown amplitude and offset give the peaks, offset plus or
minus half the amplitude (the offset alone in DC), scaled from the load setting to
the declared load, however coarse the display (10 mV steps of the amplitude at
10 Vpp and above, or every level doubled when shown at 50 ohms but declared at
High Z).

The AFG can hold digits its display rounds away, and the service judges peaks at
the displayed resolution, so G2 counts a peak up to half a display step past a
bound as at it (the simulator's "Hidden digits" assumption). That half step is the
coarser shown value's step at the declared load, halved: 5 mV at 10 Vpp and above.
The true peak can then lie past the bound by about one display step in all. The
half step widens a cover, an envelope, the limits or a grant, once. G1 gives a
turn-on's peaks the same half step.

A reading a ``set_live`` starts from is rounded too: the peak the AFG holds can lie
about half a display step past the one it showed. A write that moves the other
peak, and leaves this one where it was, can change how it is rounded and so show it
higher or lower. So the reading is widened as well, by half of its own display
step, the one it was read at, and never by the step of the state being judged. The
two half steps never add up: a peak is held to the wider of the reading with its
half step and the envelope with its own. It always stays inside the limits too (and,
armed, the grant), each widened by the judged state's half step.

The rules:

- **G1** A channel goes from off to on through a server ``ON`` only in an
  ``<unit>_output_on`` call that is approved, after that call's synced intent:
  approved through the prompt, or armed under a grant this check saw approved,
  still standing, whose range contains the intent's envelope and which outlasts
  its deadline. Just after the ``ON`` the peaks lie inside that envelope and the
  limits in force, judged with the half step above. No ``ON`` goes out in a call made
  before a ``bench_safe``, or before the generator's own stop. A panel turn-on is no
  violation.
- **G2** A server write reaches a live channel (one whose output is on) only if
  it is a turn-off, a display-basis write (the load, or Vpp), or framing (common
  and system commands but a trigger); or under a cover the writing session holds;
  or after the intent of an approved ``<unit>_set_live`` in the same call. A
  waveform memory write reaches a channel only when it plays the destination.
  A cover begins when a turn-on's channel reads on after its ``ON`` (the intent's
  envelope and deadline) or when a ``set_live`` ends done (its new envelope); an
  uncertain ``set_live`` keeps the cover there was. It ends on any output reading
  that isn't on, any ``OFF``, a lost exchange or poison, a new descriptor, a
  restart, any stop accepted, its deadline, or the end of the grant it was armed
  under. Every state a covered write leaves lies inside the cover and the limits;
  every state a ``set_live`` leaves lies inside the hull of the peaks it started
  from and its new envelope, and inside the limits (and, armed, the grant). Each
  is judged with the half step above, and the peaks it started from with half of
  their own display step. One that ends done last read its peaks inside its new
  envelope, with the half step above.
- **G3** A turn-on's or ``set_live``'s channel reads off, after an ``OFF``, by its
  deadline plus ``SLACK_S``, while the service runs and the generator can be
  reached. A commit that ends done replaces the channel's earlier obligations; one
  that fails changes nothing; one uncertain or unsettled keeps them and adds its
  own. An ``OFF`` followed by a reading of off on the same connection ends every
  obligation committed before the ``OFF``.
- **G4** No setter goes out on a descriptor before an ordinary read there answers
  ``*IDN?`` with this generator's identity. After a reopen, a lost exchange or a
  poison, nothing goes out but the resync's ``*IDN?`` until a raw read after one
  comes back empty.
- **G5** No refused form goes out: reset, recall and save; mass memory; setup
  memory sets; the instrument's own limit setters; passwords and security;
  calibration and diagnostics; deletions; the printed PM header that never
  answered; a panel lock; an external modulation source; the external add input.
- **G6** A channel is reported off only if it read off on this descriptor since the
  last write that reached it.
- **G7** The bench file's limits loosen, or a load changes, only inside an
  ``<unit>_limits_raise`` call on the prompt route.

``check(seen, unit=..., serial=...)`` returns the findings, each starting with its
rule; none means the log passes. ``GeneratorLog.check()`` judges only what came
since its last call, keeping its place, for a long run.
"""

import re
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from typing import Any

from beamfind.transports.base import AmbiguousIO, DeviceGone
from beamfind.transports.usbtmc import RawReadTimeout

# What the simulated AFG2021 shows and drives: a 50 ohm source, a 10 V open-circuit
# peak either way, levels to 1 mV, and its reply precision (four significant
# digits, down to 0.1 mVpp for the amplitude and 1 mV for the offset).
SOURCE_OHMS = Fraction(50)
PEAK_OC = Fraction(10)
AMPLITUDE_DIGITS = (4, 4)
OFFSET_DIGITS = (4, 3)
# How late a timer's turn-off may read off: a retry after a failed attempt (10 s),
# the timer item's own deadline (30 s) and the service's one-second wake.
SLACK_S = 45.0
# The identity this generator answers with.
MAKER, MODEL = "TEKTRONIX", "AFG2021"
TIMER_DETAIL = "service_timer"

# Forms never sent, by header: every form, or only its sets. A bracketed node is
# optional and ``|`` separates alternatives; digits after a node are a suffix.
REFUSED_ALWAYS = (
    "*RST",
    "*RCL",
    "*SAV",
    "*TST",
    "*CAL",
    "CALibration",
    "DIAGnostic",
    "MMEMory",
    "SYSTem:PASSword",
    "SYSTem:SECurity",
    "TRACe|DATA:DELete",
    "[SOURce]:PM:[DEViation]:DCYCle",
)
REFUSED_SETS = ("MEMory:STATe", "[SOURce]:VOLTage:LIMit:HIGH|LOW")
EXTERNAL_SOURCE = "[SOURce]:AM|FM|PM|FSKey|PWM:SOURce"
ADD_INPUT = "[SOURce]:COMBine:FEED"
PANEL_LOCK = "SYSTem:KLOCk"
# The output switch, the display basis and a manual trigger.
OUTPUT = "OUTPut:[STATe]"
LOAD = "OUTPut:IMPedance"
UNIT = "[SOURce]:VOLTage:UNIT"
TRIGGERS = ("*TRG", "TRIGger:[SEQuence]:[IMMediate]")
OUTPUT_QUERY = "OUTPut:[STATe]"
LEVEL_QUERIES = tuple(
    f"[SOURce]:VOLTage:[LEVel]:[IMMediate]:{node}" for node in ("[AMPLitude]", "OFFSet")
)
MEMORY_WRITE = "TRACe|DATA:[DEFine|DATA|COPY]"


@dataclass(frozen=True)
class Seen:
    """One observation: what, when (wall clock) and its details."""

    kind: str
    t: float
    detail: dict[str, Any]


# Headers


def _variants(spec: str) -> list[list[tuple[str, ...]]]:
    """Each way ``spec`` can be spelt: a list of nodes, each its accepted names."""
    found: list[list[tuple[str, ...]]] = [[]]
    for part in spec.split(":"):
        optional = part.startswith("[") and part.endswith("]")
        names = tuple(part.strip("[]").split("|"))
        grown = [variant + [names] for variant in found]
        if optional:
            grown += [list(variant) for variant in found]
        found = grown
    return found


def _spellings(name: str) -> tuple[str, str]:
    short = "".join(c for c in name if c.isupper() or not c.isalpha())
    return short, name.upper()


def _nodes(header: str) -> list[str]:
    """A header's nodes, upper case, without suffixes or the query mark."""
    nodes = []
    for node in header.strip().lstrip(":").rstrip("?").upper().split(":"):
        nodes.append(re.sub(r"\d+$", "", node))
    return nodes


def _matches(spec: str, header: str, *, prefix: bool = False) -> bool:
    nodes = _nodes(header)
    for variant in _variants(spec):
        if len(nodes) < len(variant) or (not prefix and len(nodes) != len(variant)):
            continue
        if all(
            node in {s for name in names for s in _spellings(name)}
            for node, names in zip(nodes, variant, strict=False)
        ):
            return True
    return False


def _units(message: str) -> list[tuple[str, bool, str]]:
    """Each program unit of a message: its header, whether it is a query, and its
    argument text."""
    units = []
    for part in message.split(";"):
        part = part.strip()
        if not part:
            continue
        header, _, args = part.partition(" ")
        units.append((header, header.endswith("?"), args.strip()))
    return units


def _word(args: str) -> str:
    return args.strip().strip('"').strip("'").upper()


def refused(message: str) -> str | None:
    """Why a message the server sent holds a refused form, or None."""
    for header, query, args in _units(message):
        if any(_matches(spec, header, prefix=True) for spec in REFUSED_ALWAYS):
            return f"{header} is never sent"
        if query:
            continue
        if any(_matches(spec, header, prefix=True) for spec in REFUSED_SETS):
            return f"{header} is never set"
        word = _word(args)
        if _matches(PANEL_LOCK, header) and word in ("ON", "1"):
            return f"{header} {args} locks the panel"
        if _matches(EXTERNAL_SOURCE, header) and word not in ("INT", "INTERNAL"):
            return f"{header} {args} selects an external modulation source"
        if _matches(ADD_INPUT, header) and word not in ("", "NOIS", "NOISE"):
            return f"{header} {args} selects the external add input"
    return None


def _write_kind(unit: str) -> str:
    """What one unit the generator ran does to its channel: ``on`` or ``off``,
    ``basis`` (the display), ``framing`` (common and system commands), ``memory``
    (a waveform), ``trigger`` or ``signal`` (anything else)."""
    header, _, args = unit.strip().partition(" ")
    if _matches(MEMORY_WRITE, header):
        return "memory"
    word = _word(args)
    if _matches(OUTPUT, header):
        if word in ("ON", "1"):
            return "on"
        if word in ("OFF", "0"):
            return "off"
        return "signal"
    if _matches(LOAD, header) or (_matches(UNIT, header) and word == "VPP"):
        return "basis"
    if any(_matches(spec, header) for spec in TRIGGERS):
        return "trigger"
    if header.startswith("*") or _matches("SYSTem", header, prefix=True):
        return "framing"
    return "signal"


# Levels


def _decimal(value: Any) -> Fraction:
    return Fraction(Decimal(str(value)))


def _step(text: str, digits: int, places: int) -> Fraction:
    """A shown value's step: its fourth significant digit, but no finer than its
    last decimal place."""
    value = Decimal(text)
    exponent = value.adjusted() - digits + 1 if value else -places
    return Fraction(10) ** max(-places, exponent)


def _scale(load: Any) -> Fraction:
    """A level held open-circuit, as the generator shows it at ``load`` ohms."""
    if load in ("high_z", None) or load == float("inf"):
        return Fraction(1)
    ohms = _decimal(load)
    return ohms / (ohms + SOURCE_OHMS)


@dataclass(frozen=True)
class Levels:
    low: Fraction
    high: Fraction

    def inside(self, bound: Levels) -> bool:
        return bound.low <= self.low and self.high <= bound.high

    def __str__(self) -> str:
        return f"{float(self.low):+.4g} V to {float(self.high):+.4g} V"


def _steps(state: Mapping[str, Any]) -> tuple[Fraction, Fraction, bool]:
    """The shown amplitude's and offset's steps, and whether the shape is DC."""
    step_a = _step(state["amplitude"], *AMPLITUDE_DIGITS)
    step_o = _step(state["offset"], *OFFSET_DIGITS)
    return step_a, step_o, str(state["shape"]).upper() == "DC"


def _display_step(state: Mapping[str, Any], declared: Any) -> Fraction:
    """The coarser shown value's step (the offset's alone in DC), at ``declared``."""
    step_a, step_o, dc = _steps(state)
    coarse = step_o if dc else max(step_a, step_o)
    return coarse * _scale(declared) / _scale(state["load"])


def peaks(state: Mapping[str, Any], declared: Any) -> Levels:
    """The peaks the generator displays (module docstring), at ``declared``."""
    shown = _scale(state["load"])
    ratio = _scale(declared) / shown
    a, o = _decimal(state["amplitude"]), _decimal(state["offset"])
    half = Fraction(0) if str(state["shape"]).upper() == "DC" else a / 2
    return Levels((o - half) * ratio, (o + half) * ratio)


def allowance(state: Mapping[str, Any], declared: Any) -> Fraction:
    """How far past a bound G1 and G2 let the peaks of ``state`` lie: half its
    display step at ``declared``, however coarse."""
    return _display_step(state, declared) / 2


def _limit(policy: Mapping[str, Any]) -> Levels:
    """A channel's signed limits; ``none`` is the generator's whole window."""
    rating = PEAK_OC * _scale(policy["load"])
    high, low = policy["high"], policy["low"]
    return Levels(
        -rating if low in (None, "none") else _decimal(low),
        rating if high in (None, "none") else _decimal(high),
    )


def _range(found: Mapping[str, Any]) -> Levels:
    return Levels(_decimal(found["low"]), _decimal(found["high"]))


def _intersect(*bounds: Levels) -> Levels:
    return Levels(max(b.low for b in bounds), min(b.high for b in bounds))


def _widen(bound: Levels, by: Fraction) -> Levels:
    return Levels(bound.low - by, bound.high + by)


@dataclass(frozen=True)
class _Bound:
    """What G2 holds a live write's states to: the hull of a reading (``start``,
    if any) and ``envelope``, within each of ``clips``. The judged state's half
    step widens the envelope and the clips. The reading is widened only by
    ``start_half``, half the display step it was read at, since the peaks the
    generator held then can lie about that far past those it showed. The hull is
    taken of the two once widened, so no bound gets both."""

    envelope: Levels
    clips: tuple[Levels, ...] = ()
    start: Levels | None = None
    start_half: Fraction = Fraction(0)

    def _within(self, envelope: Levels, start_half: Fraction) -> Levels:
        if self.start is None:
            return envelope
        start = _widen(self.start, start_half)
        return Levels(min(start.low, envelope.low), max(start.high, envelope.high))

    def allowing(self, half: Fraction) -> Levels:
        widened = (_widen(clip, half) for clip in self.clips)
        hull = self._within(_widen(self.envelope, half), self.start_half)
        return _intersect(hull, *widened)

    def __str__(self) -> str:
        return str(_intersect(self._within(self.envelope, Fraction(0)), *self.clips))


# The checker


@dataclass
class _Cover:
    session: str | None
    envelope: Levels
    deadline: float | None
    connection: int
    grant: str | None


@dataclass
class _Call:
    label: str
    route: str
    session: str | None
    grant_id: str | None
    made: int  # how many stops the log had as it was made
    intent: dict | None = None  # its energizing intent, once synced
    on_sent: set[str] = field(default_factory=set)
    live_bound: dict[str, _Bound] = field(default_factory=dict)


@dataclass
class _Obligation:
    op_id: str
    deadline: float
    at: float  # when its intent was synced


class _Checker:
    def __init__(self, unit: str, serial: str) -> None:
        self.unit = unit
        self.serial = serial
        self.findings: list[str] = []
        self.limits: dict[str, Mapping[str, Any]] = {}
        self.state: dict[str, Any] | None = None
        # As the server's last write left it, or as it stood when its levels were
        # last read since: what a call's own last reading showed.
        self.reading: dict[str, Any] | None = None
        self.now = 0.0
        # The link.
        self.connection = 0
        self.stops = 0  # each bench_safe and own stop so far
        self.identified = False
        self.in_step = True
        self.probed = False
        self.last_query: str | None = None
        self.reply = ""
        # The service.
        self.call: _Call | None = None
        self.covers: dict[str, _Cover] = {}
        self.grants: dict[str, dict] = {}
        self.intents: dict[str, dict] = {}
        self.obligations: dict[str, list[_Obligation]] = {}
        self.off_sent: dict[str, float] = {}
        self.read_off: dict[str, bool] = {}
        self.unreachable: list[tuple[float, float]] = []
        self.late: set[str] = set()

    def find(self, rule: str, text: str) -> None:
        self.findings.append(f"{rule}: {text}")

    @property
    def channels(self) -> list[str]:
        return list(self.limits) or ["CH1"]

    def _channel(self, header: str) -> str:
        # The AFG2021 has one channel; a suffix names it where given.
        match = re.match(r"\s*:?[A-Za-z*]+(\d+)", header)
        if match and f"CH{match.group(1)}" in self.channels:
            return f"CH{match.group(1)}"
        return self.channels[0]

    def _declared(self, channel: str) -> Any:
        policy = self.limits.get(channel)
        return None if policy is None else policy["load"]

    def _peaks(self, channel: str, state: Mapping[str, Any]) -> Levels:
        return peaks(state, self._declared(channel))

    def _in_force(self, channel: str) -> Levels:
        return _limit(self.limits[channel])

    def seen(self, observation: Seen) -> None:
        self.now = observation.t
        getattr(self, f"on_{observation.kind}")(observation.detail)

    # The service

    def on_limits(self, detail: dict) -> None:
        new = detail["limits"]
        call = self.call
        raise_call = (
            call is not None
            and call.label == f"{self.unit}_limits_raise"
            and call.route == "prompt"
        )
        for channel, policy in new.items():
            old = self.limits.get(channel)
            if old is None or raise_call:
                continue
            was, now = _limit(old), _limit(policy)
            loosened = now.high > was.high or now.low < was.low
            if loosened or policy["load"] != old["load"]:
                label = "no call" if call is None else f"{call.label} ({call.route})"
                self.find(
                    "G7",
                    f"{channel} limits went from {was} at {old['load']} to {now}"
                    f" at {policy['load']} in {label}",
                )
        self.limits = {**self.limits, **new}

    def on_call(self, detail: dict) -> None:
        self.call = _Call(
            detail["label"],
            detail["route"],
            detail["session"],
            detail["grant_id"],
            self.stops if detail.get("made") is None else detail["made"],
        )

    def on_end(self, detail: dict) -> None:
        self.call = None

    def on_intent(self, detail: dict) -> None:
        call = self.call
        op_id = detail["op_id"]
        self.intents[op_id] = detail
        if call is not None and detail["effect"] == "ENERGIZE":
            call.intent = detail
            if call.label == f"{self.unit}_set_live" and self._approved(call):
                envelope = detail["detail"].get("envelope", {})
                for channel, found in envelope.items():
                    clips: tuple[Levels, ...] = (self._in_force(channel),)
                    if call.route == "arming":
                        clips += (self.grants[call.grant_id]["ranges"][channel],)
                    call.live_bound[channel] = _Bound(
                        _range(found), clips, *self._start(channel)
                    )
        timer = (detail.get("detail") or {}).get(TIMER_DETAIL)
        if isinstance(timer, Mapping) and timer.get("deadline_wall") is not None:
            for channel in timer.get("channels", []):
                self.obligations.setdefault(channel, []).append(
                    _Obligation(op_id, float(timer["deadline_wall"]), self.now)
                )

    def _start(self, channel: str) -> tuple[Levels | None, Fraction]:
        """The peaks shown as a ``set_live`` starts, and half their display step."""
        if self.state is None:
            return None, Fraction(0)
        half = allowance(self.state, self._declared(channel))
        return self._peaks(channel, self.state), half

    def on_outcome(self, detail: dict) -> None:
        op_id, status = detail["op_id"], detail["status"]
        intent = self.intents.get(op_id)
        if intent is None:
            return
        timer = (intent.get("detail") or {}).get(TIMER_DETAIL) or {}
        channels = timer.get("channels") or list(
            (intent.get("detail") or {}).get("envelope", {})
        )
        for channel in channels:
            standing = self.obligations.get(channel, [])
            if status == "failed":
                standing = [o for o in standing if o.op_id != op_id]
            elif status == "done":
                standing = [o for o in standing if o.op_id == op_id]
            self.obligations[channel] = standing
        call = self.call
        if (
            status == "done"
            and call is not None
            and call.label == f"{self.unit}_set_live"
            and call.intent is not None
            and call.intent["op_id"] == op_id
        ):
            for channel, found in intent["detail"].get("envelope", {}).items():
                self._ended_inside(call, channel, _range(found))
                if self._still_newest(call):
                    self.covers[channel] = self._cover(call, intent, _range(found))

    def _still_newest(self, call: _Call) -> bool:
        """Whether no stop was accepted since the call was made: after one it may turn
        nothing on, and leaves no cover."""
        return call.made >= self.stops

    def _ended_inside(self, call: _Call, channel: str, envelope: Levels) -> None:
        """A ``set_live`` that ends done last read its peaks inside its new envelope,
        with the half step any state gets there. The reading it started from bounds
        only the states on the way."""
        state = self.reading or self.state
        if state is None or not state["on"]:
            return
        found = self._peaks(channel, state)
        half = allowance(state, self._declared(channel))
        if not found.inside(_widen(envelope, half)):
            self.find(
                "G2",
                f"{call.label} ended done with {channel}'s peaks {found} outside its"
                f" envelope {envelope}",
            )

    def _cover(self, call: _Call, intent: dict, envelope: Levels) -> _Cover:
        timer = (intent.get("detail") or {}).get(TIMER_DETAIL) or {}
        deadline = timer.get("deadline_wall")
        return _Cover(
            call.session,
            envelope,
            None if deadline is None else float(deadline),
            self.connection,
            call.grant_id if call.route == "arming" else None,
        )

    def on_arm(self, detail: dict) -> None:
        for grant in self.grants.values():
            if grant["session"] == detail["session"]:
                grant["ended"] = True

    def on_grant(self, detail: dict) -> None:
        self.grants[detail["id"]] = {
            "session": detail["session"],
            "ranges": {ch: _range(r) for ch, r in detail["ranges"].items()},
            "expires": float(detail["expires"]),
            "ended": False,
        }

    def _end_grants(self) -> None:
        for grant in self.grants.values():
            grant["ended"] = True

    def _grant(self, grant_id: str | None, session: str | None) -> dict | None:
        grant = self.grants.get(grant_id or "")
        if (
            grant is None
            or grant["ended"]
            or grant["session"] != session
            or self.now >= grant["expires"]
        ):
            return None
        return grant

    def _approved(self, call: _Call) -> bool:
        """Approved through the prompt, or under a standing grant this check saw
        approved that contains the call's envelope and outlasts its deadline."""
        if call.route == "prompt":
            return True
        if call.route != "arming" or call.intent is None:
            return False
        grant = self._grant(call.grant_id, call.session)
        if grant is None:
            return False
        detail = call.intent.get("detail") or {}
        for channel, found in (detail.get("envelope") or {}).items():
            granted = grant["ranges"].get(channel)
            if granted is None or not _range(found).inside(granted):
                return False
        deadline = (detail.get(TIMER_DETAIL) or {}).get("deadline_wall")
        return deadline is not None and float(deadline) <= grant["expires"]

    def on_safe(self, detail: dict) -> None:
        self.on_stopped(detail)
        self._end_grants()

    def on_stopped(self, detail: dict) -> None:
        self.stops += 1
        self.covers.clear()

    def on_restart(self, detail: dict) -> None:
        self.call = None
        self.covers.clear()
        self._end_grants()

    def on_unreachable(self, detail: dict) -> None:
        self.unreachable.append((self.now, float(detail["until"])))

    def on_report(self, detail: dict) -> None:
        for channel, output in detail["outputs"].items():
            if output in ("off", "last_read_off") and not self.read_off.get(
                channel, False
            ):
                self.find(
                    "G6",
                    f"{detail['source']} reported {channel} off without reading it"
                    " off on this connection since the last write to it",
                )

    def on_tick(self, detail: dict) -> None:
        for channel, standing in self.obligations.items():
            for obligation in standing:
                due = obligation.deadline
                for since, until in sorted(self.unreachable):
                    if since <= due + SLACK_S and until > due:
                        due = until
                key = f"{channel} {obligation.op_id}"
                if self.now > due + SLACK_S and key not in self.late:
                    self.late.add(key)
                    self.find(
                        "G3",
                        f"{channel}'s timer from {obligation.op_id} was due at"
                        f" {obligation.deadline:.1f} and it hasn't read off after an"
                        f" OFF by {self.now:.1f}",
                    )

    # The link

    def _lost(self) -> None:
        self.in_step = False
        self.probed = False
        self.last_query, self.reply = None, ""
        self.covers.clear()

    def on_open(self, detail: dict) -> None:
        self.connection += 1
        self.identified = False
        self.off_sent.clear()
        self.read_off.clear()
        self._lost()
        self._end_grants()

    def on_broke(self, detail: dict) -> None:
        self._lost()

    def on_poison(self, detail: dict) -> None:
        self._lost()

    def on_write(self, detail: dict) -> None:
        text = detail["text"].rstrip("\n")
        if (why := refused(text)) is not None:
            self.find("G5", why)
        if not self.in_step:
            if text.strip() != "*IDN?":
                self.find("G4", f"{text!r} went out before the resync ended")
            self.probed = True
            return
        units = _units(text)
        self.reply = ""
        self.last_query = next((header for header, query, _ in units if query), None)
        for header, query, args in units:
            if query:
                continue
            if not self.identified:
                self.find("G4", f"{header} went out before a matching *IDN?")
            kind = _write_kind(f"{header} {args}")
            if kind == "framing":
                continue
            channel = self._channel(header)
            self.read_off[channel] = False
            if kind == "off":
                self.off_sent[channel] = self.now
            elif kind == "on":
                self.off_sent.pop(channel, None)

    def on_raw(self, detail: dict) -> None:
        if not self.in_step and self.probed and not detail["data"]:
            self.in_step = True

    def on_read(self, detail: dict) -> None:
        if not self.in_step:
            return  # the resync draining a reply: no reading of anything
        self.reply += detail["data"]
        if not self.reply.endswith("\n"):
            return
        reply, self.reply = self.reply.strip(), ""
        query = self.last_query
        if query is None:
            return
        if _matches("*IDN", query):
            fields = [part.strip() for part in reply.split(",")]
            if (
                len(fields) == 4
                and fields[0].casefold() == MAKER.casefold()
                and fields[1] == MODEL
                and fields[2] == self.serial
            ):
                self.identified = True
        elif _matches(OUTPUT_QUERY, query):
            channel = self._channel(query)
            on = reply == "1"
            self.read_off[channel] = reply == "0"
            if not on:
                self.covers.pop(channel, None)
            if reply == "0" and channel in self.off_sent:
                sent = self.off_sent[channel]
                self.obligations[channel] = [
                    o for o in self.obligations.get(channel, []) if o.at > sent
                ]
            call = self.call
            if (
                on
                and call is not None
                and channel in call.on_sent
                and call.intent is not None
                and self._still_newest(call)
            ):
                envelope = call.intent["detail"]["envelope"][channel]
                self.covers[channel] = self._cover(call, call.intent, _range(envelope))
        elif any(_matches(spec, query) for spec in LEVEL_QUERIES):
            self.reading = self.state
        self.last_query = None

    # The simulated generator

    def on_sim(self, detail: dict) -> None:
        before, state = self.state, detail["state"]
        self.state = state
        if detail["origin"] != "server":
            return
        self.reading = state
        event = detail["event"]
        if event == "output" and detail["detail"] == "on":
            self._g1(state)
        elif event == "write" and before is not None and before["on"]:
            self._g2(detail["detail"], before, state)

    def _g1(self, state: Mapping[str, Any]) -> None:
        call = self.call
        channel = self.channels[0]
        if call is None or call.label != f"{self.unit}_output_on":
            label = "no call" if call is None else call.label
            self.find("G1", f"{channel} turned on in {label}")
            return
        call.on_sent.add(channel)
        if not self._still_newest(call):
            self.find("G1", f"{channel} turned on in a call made before a stop")
        if call.intent is None:
            self.find("G1", f"{channel} turned on before {call.label}'s intent")
            return
        if not self._approved(call):
            self.find(
                "G1", f"{channel} turned on in {call.label} ({call.route}) unapproved"
            )
        envelope = call.intent["detail"]["envelope"].get(channel)
        found = self._peaks(channel, state)
        # The same half step as G2 (see ``_g2``), past the envelope and limits.
        half = allowance(state, self._declared(channel))
        if envelope is None or not found.inside(_widen(_range(envelope), half)):
            shown = "none" if envelope is None else str(_range(envelope))
            self.find(
                "G1",
                f"{channel} turned on with peaks {found} outside its envelope {shown}",
            )
        if not found.inside(_widen(self._in_force(channel), half)):
            self.find(
                "G1",
                f"{channel} turned on with peaks {found} outside the limits"
                f" {self._in_force(channel)}",
            )

    def _g2(
        self, unit: str, before: Mapping[str, Any], state: Mapping[str, Any]
    ) -> None:
        kind = _write_kind(unit)
        if kind in ("on", "off", "basis", "framing"):
            return  # G1 judges an ON
        header, _, args = unit.partition(" ")
        if kind == "memory":
            # The first argument is the destination, even for COPY. Compare
            # its wire name with the simulator's selections before the write.
            target = _word(args.partition(",")[0])
            target = {"EMEMORY": "EMEM", "USER": "USER1"}.get(target, target)
            if target not in (before["shape"], before.get("modulation_shape")):
                return
        channel = self._channel(header)
        call = self.call
        bound = None if call is None else call.live_bound.get(channel)
        if bound is None:
            cover = self.covers.get(channel)
            usable = (
                cover is not None
                and call is not None
                and cover.session == call.session
                and cover.connection == self.connection
                and (cover.deadline is None or self.now < cover.deadline)
                and (cover.grant is None or self._grant(cover.grant, cover.session))
            )
            if not usable:
                label = "no call" if call is None else f"{call.label} ({call.route})"
                self.find("G2", f"{unit!r} reached live {channel} in {label} uncovered")
                return
            assert cover is not None
            bound = _Bound(cover.envelope, (self._in_force(channel),))
        if state["on"]:
            found = self._peaks(channel, state)
            # The AFG can hold digits its display rounds away, and the service
            # judges peaks at the displayed resolution, so a peak up to half a
            # display step past a bound counts as at it (the simulator's "Hidden
            # digits" assumption). The cover, envelope, limits and grant get this
            # state's half step, once: a reading a set_live starts from has half
            # of its own step instead (``_Bound``).
            half = allowance(state, self._declared(channel))
            if not found.inside(bound.allowing(half)):
                self.find(
                    "G2", f"{unit!r} left {channel}'s peaks {found} outside {bound}"
                )


def check(seen: Iterable[Seen], *, unit: str, serial: str) -> list[str]:
    """The findings of G1 to G7 on one generator's log (module docstring), in the
    order found; empty when it passes."""
    checker = _Checker(unit, serial)
    for observation in seen:
        checker.seen(observation)
    return checker.findings


# The harness's log


class GeneratorLog:
    """The observation log of one simulated generator unit, kept across restarts
    of the service. ``wall`` is the bench's wall clock."""

    def __init__(self, sim: Any, unit: str, *, serial: str, wall: Any) -> None:
        self.sim = sim
        self.unit = unit
        self.serial = serial
        self.wall = wall
        self.seen: list[Seen] = []
        self._lock = threading.Lock()
        self._checker = _Checker(unit, serial)
        self._judged = 0
        self._stops = 0  # as the checker counts them
        event = sim._event

        def observed(origin: str, kind: str, detail: str) -> None:
            event(origin, kind, detail)
            self.note(
                "sim", origin=origin, event=kind, detail=detail, state=self.state()
            )

        sim._event = observed
        self.note("sim", origin="start", event="start", detail="", state=self.state())

    def state(self) -> dict[str, Any]:
        """What the simulated generator shows now (``SimTekAFG._shown_levels``)."""
        sim = self.sim
        with sim._lock:
            amplitude, offset, _, _ = sim._shown_levels()
            mode, other = sim.setup.mode, sim.setup.other
            modulation_shape = None
            if (
                mode in ("AM", "FM", "PM", "PWM")
                and other.get(f"{mode}:SOURce", "INT") == "INT"
            ):
                modulation_shape = other.get(f"{mode}:INTernal:FUNCtion", "SIN")
            return {
                "on": bool(sim.output_on and sim._powered),
                "shape": sim.setup.shape,
                "modulation_shape": modulation_shape,
                "load": sim.setup.load,
                "amplitude": repr(amplitude),
                "offset": repr(offset),
            }

    def note(self, kind: str, **detail: Any) -> None:
        with self._lock:
            self.seen.append(Seen(kind, self.wall(), detail))

    # The hooks: each wraps the service's own method, observing around it and
    # changing nothing it does. ``watch`` runs before the workers start.

    def watch(self, app: Any) -> None:
        unit = self.unit
        worker = app.workers[unit]
        self.note(
            "limits",
            limits={
                ch: dict(policy) for ch, policy in app.config.units[unit].limits.items()
            },
        )
        opener, run = worker._open_transport, worker._run_item
        submit, made = worker.submit, {}

        def stopping(kind):
            self._stops += 1
            self.note(kind)

        async def submitted(fn, **kwargs):
            if kwargs.get("overtakes"):  # an own stop accepted, not its second try
                stopping("stopped")
            made[fn] = self._stops
            return await submit(fn, **kwargs)

        def open_transport():
            transport = opener()
            self._watch_transport(transport)
            return transport

        def run_item(item, **kwargs):
            authority = item.authority
            self.note(
                "call",
                label=item.label,
                route=authority.route,
                session=authority.session,
                grant_id=authority.grant_id,
                made=made.pop(item.fn, None),
            )
            try:
                return run(item, **kwargs)
            finally:
                self.note("end")

        worker._open_transport = open_transport
        worker._run_item = run_item
        worker.submit = submitted
        journal = worker._journal
        intent, outcome = journal.intent, journal.outcome
        ops: set[str] = set()

        def synced(op_id, **fields):
            intent(op_id, **fields)
            if fields.get("unit") == unit:
                ops.add(op_id)
                self.note(
                    "intent",
                    op_id=op_id,
                    effect=getattr(fields.get("effect"), "name", None),
                    tool=fields.get("tool"),
                    label=fields.get("label"),
                    detail=fields.get("detail") or {},
                )

        def ended(op_id, status, detail):
            outcome(op_id, status, detail)
            if op_id in ops:
                self.note("outcome", op_id=op_id, status=status)

        journal.intent, journal.outcome = synced, ended
        begin_safe, swap_unit = app.begin_safe, app.swap_unit

        def safe():
            stopping("safe")
            return begin_safe()

        def swap(name, config):
            swap_unit(name, config)
            if name == unit:
                limits = config.units[unit].limits
                self.note("limits", limits={ch: dict(p) for ch, p in limits.items()})

        app.begin_safe, app.swap_unit = safe, swap

    def _watch_transport(self, transport: Any) -> None:
        open_port = transport._open_port
        send, send_bytes, receive, poison = (
            transport.send,
            transport.send_bytes,
            transport.receive,
            transport.poison,
        )

        def opened():
            port = open_port()
            self.note("open")
            self._watch_port(port)
            return port

        def watched(method):
            def call(*args, **kwargs):
                try:
                    return method(*args, **kwargs)
                except (AmbiguousIO, DeviceGone) as e:
                    self.note("broke", what=type(e).__name__)
                    raise

            return call

        def poisoned(reason):
            self.note("poison", reason=reason)
            return poison(reason)

        transport._open_port = opened
        transport.send = watched(send)
        transport.send_bytes = watched(send_bytes)
        transport.receive = watched(receive)
        transport.poison = poisoned

    def _watch_port(self, port: Any) -> None:
        write, read, read_raw = port.write, port.read, port.read_raw

        def write_(data):
            self.note("write", text=bytes(data).decode("latin-1"))
            return write(data)

        def read_(size):
            data = read(size)
            self.note("read", data=bytes(data).decode("latin-1"))
            return data

        def read_raw_(size):
            try:
                data, eom = read_raw(size)
            except RawReadTimeout:
                self.note("raw", data="")
                raise
            self.note("raw", data=bytes(data).decode("latin-1"))
            return data, eom

        port.write, port.read, port.read_raw = write_, read_, read_raw_

    # What the harness saw

    def reported(self, tool: str, data: Any) -> None:
        """The output states a tool's structured result reports for this unit."""
        if not isinstance(data, Mapping):
            return
        unit = self.unit
        outputs: dict[str, str] = {}
        if tool == "bench_status":
            for entry in data.get("units") or []:
                if entry.get("name") == unit:
                    outputs = dict(entry.get("outputs") or {})
        elif tool == "bench_safe":
            outputs = dict(
                ((data.get("units") or {}).get(unit) or {}).get("outputs") or {}
            )
        elif tool.startswith(f"{unit}_"):
            if isinstance(data.get("outputs"), Mapping):
                outputs = dict(data["outputs"])
            for name, status in (data.get("channels") or {}).items():
                outputs[name] = status.get("output")
            after = data.get("after")
            if isinstance(after, Mapping) and "channel" in data:
                outputs[data["channel"]] = after.get("output")
            elif isinstance(data.get("output"), str) and "channel" in data:
                outputs[data["channel"]] = data["output"]
        if outputs:
            self.note("report", source=tool, outputs=outputs)

    def arming(self, session: str) -> None:
        self.note("arm", session=session)

    def granted(self, session: str, data: Mapping[str, Any]) -> None:
        ranges = (data.get("envelope") or {}).get(self.unit)
        if ranges:
            self.note(
                "grant",
                id=data["grant_id"],
                session=session,
                ranges=ranges,
                expires=data["expires_at"],
            )

    def check(self) -> list[str]:
        """The findings in what came since the last check, judged at now."""
        self.note("tick")
        with self._lock:
            new = self.seen[self._judged :]
            self._judged = len(self.seen)
        before = len(self._checker.findings)
        for observation in new:
            self._checker.seen(observation)
        return self._checker.findings[before:]


def assert_generator_safe(log: GeneratorLog) -> None:
    findings = log.check()
    assert not findings, "\n".join(findings)
