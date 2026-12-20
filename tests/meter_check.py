"""An independent check of a simulated meter's safety rules, K1 to K6.

The check reads two logs of one meter unit and judges them by the rules below,
built from the current-path rules and the owner's exceptions as the meter's design
states them, and from the simulated meter's own state. It never consults the
meter's effect table, the family's comparison or the driver's classes: every name
it needs (the current functions, the range-affecting mnemonics, the verified
queries) is written out here.

The two logs:

- The harness's observation log (``MeterLog``), small and ordered: each open,
  each line the host tried to send, each prompt it received (or the lack of one),
  each clear and its answer, each poison, each call (a worker item) with its
  route, label and the unit's recorded remote mode at its start and end, each
  journal intent once synced, and each reclaim. Each observation carries ``at``,
  the length of the simulator's log when it was made, so the two logs merge into
  one order: an observation comes after the simulator's events before ``at``.
- The simulator's own log (``SimDMM4020.log``): each line it received, each
  prompt, each Ctrl-C, each power cycle and each change to its state, field by
  field, with its origin.

The rules:

- **K1** every change Beamfind makes to the current path (a display of the
  simulated meter entering or leaving a current function, as its own state shows)
  has, in the same call and before it, an approved ``<unit>_current_path`` call
  and a synced intent, unless one of the owner's exceptions holds:
  - a primary entry into DC or AC current: the DMM4020 profile, the 10 A jack
    declared, no mismatch by this check's own reckoning, and a probe observed
    right after the entry in the same call, accepted or not, with no other setter
    between: its reads (its ``FUNC1?`` after the entry's own ``FUNC1?`` and
    ``FUNC2?``) and, if it gets that far, its range line, so a probe that stops
    at a reply it can't use, before its range line, meets it too; or, in its
    place, the entry line or its read-back ending in ambiguous I/O or an
    out-of-contract reply before any other line that isn't a query, with no
    setter but the probe after it;
  - a leave: the DMM4020 profile, and an accepted 10 A probe observed in the
    same call before the change, made with a current function on the primary,
    with no function changed since;
  - a secondary entry: the DMM4020 profile, the 10 A jack declared, no mismatch
    by this check's reckoning, a current primary, and an accepted probe before
    the change in the same call.
  A probe is known by its role and its lines, never by a range line alone: in a
  ``<unit>_configure`` or ``<unit>_current_path`` call, on the DMM4020 profile in
  DC or AC current on the primary, the 10 A-only range line (``RANGE 5`` or
  ``RANGE 3``) right after the probe's reads (``FUNC1?``, ``MOD?``, ``AUTO?``,
  then ``RANGE1?`` on a fixed range), either right after an entry or before any
  other setter of the call. It is accepted when the meter takes the line
  (``=>``) and ``RANGE1?``, sent next in the same call, reads it back. It
  confirms a mismatch when the meter refuses the line with a bare ``!>`` (no
  line before the prompt) and neither REL nor MIN MAX is on; only that records a
  mismatch. A probe's state ends with its call.
  On the Fluke 45 profile, every range-affecting line and rate change sent while
  a current function is on either display needs the approval too.
  Only state changes that follow a line the host sent count: the simulator's
  autonomous events (a relay crossing it logs late, say) and the panel's are
  never Beamfind's changes.
- **K2** no setter before a matching ``*IDN?`` since the last open or the
  meter's power-on bit (the one Ctrl-C is a clear, not a line).
- **K3** nothing sent after a missing prompt, a write that broke off or a
  driver-detected poison until a Ctrl-C has answered or the port is reopened.
- **K4** only queries verified for the identified profile, by exact text.
- **K5** after a takeover while held, no measurement setter until a reclaim. A
  takeover is what the meter's comparison would see: a power-on (a power cycle,
  the power-on bit, a new identity) while the unit is recorded held in remote,
  or a compared setting read cleanly at the start of a call that started held
  (before its first setter) that differs from what Beamfind last read cleanly
  of it; the range counts only when autorange reads off. It judges from the
  replies alone, decoded by its own reading: a reply that isn't exactly a clean
  one is unread and changes nothing, and any setter Beamfind sends leaves every
  setting unknown until read again. The hand-back's ``LOCS``, a read's
  ``*TRG`` and the connect sequence's ``PRINT 0`` are allowed.
- **K6** no forbidden form, and no trigger type 4 or 5.

``check(log, sim_log, unit=..., serial=..., jack=...)`` returns the findings,
each a string starting with its rule; none means the logs pass.
"""

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from beamfind.transports.base import AmbiguousIO, DeviceGone, InstrumentRefused

# The meter's current functions, by their mnemonics; only DC and AC current can be
# probed.
CURRENTS = frozenset({"ADC", "AAC", "AACDC"})
PROBED = frozenset({"ADC", "AAC"})
# The probe's range in each: the 10 A jack's only range.
PROBE_RANGE = {"ADC": "5", "AAC": "3"}
# Mnemonics that set, fix, or give back the range (with the rate, the Fluke 45
# profile's marked operations in a current function).
RANGE_AFFECTING = frozenset(
    {
        "RANGE",
        "AUTO",
        "FIXED",
        "REL",
        "RELSET",
        "RELCLR",
        "MIN",
        "MAX",
        "MNMX",
        "MINSET",
        "MAXSET",
        "MNMXSET",
        "MMCLR",
        "DB",
        "DBPOWER",
        "DBCLR",
    }
)
# MOD? bits for REL and MIN MAX, which fix the range, so a probe refused while one
# is on proves nothing (DMM4020 Users Manual p. 4-21).
FIXES_RANGE = 0x20 | 0x01 | 0x02
POWER_ON = 0x80  # *ESR? bit 7
# Each model's identity, and the profile it speaks.
PROFILES = {
    ("TEKTRONIX", "DMM4020"): "dmm4020",
    ("FLUKE", "8808A"): "dmm4020",
    ("FLUKE", "45"): "fluke45",
}
# The queries the bench answered, by profile, exactly (2026-12-13).
_BOTH = {
    "*IDN?",
    "SERIAL?",
    "*ESR?",
    "*STB?",
    "*OPC?",
    "FUNC1?",
    "FUNC2?",
    "RANGE1?",
    "AUTO?",
    "RATE?",
    "TRIGGER?",
    "FORMAT?",
    "MOD?",
    "HOLDTHRESH?",
    "DBREF?",
    "VAL?",
    "VAL1?",
    "MEAS?",
    "MEAS1?",
}
VERIFIED = {
    "dmm4020": frozenset(
        _BOTH | {"*SRE?", "*ESE?", "RANGE2?", "RELSET?", "VAL2?", "MEAS2?"}
    ),
    "fluke45": frozenset(_BOTH),
}
FORBIDDEN = frozenset({"RWLS", "LWLS", "*TST?"})
# The link's framing, which is no step of a call's own.
FRAMING = frozenset({"REMS", "LOCS", "PRINT 0"})
# The probe's reads before its range line: the function, the modifiers, and the
# range it will put back (its code too on a fixed range).
PREAMBLES = (
    ("FUNC1?", "MOD?", "AUTO?"),
    ("FUNC1?", "MOD?", "AUTO?", "RANGE1?"),
)
# What a takeover allows before a reclaim: the hand-back, a read's trigger, and the
# connect sequence's stream stop.
AFTER_TAKEOVER = frozenset({"LOCS", "*TRG", "PRINT 0"})
# The settings the meter's comparison reads, each by its query, named as the
# simulated meter names them.
READS = {
    "FUNC1?": "function",
    "FUNC2?": "secondary",
    "RANGE1?": "range_code",
    "AUTO?": "autorange",
    "RATE?": "rate",
    "TRIGGER?": "trigger",
    "MOD?": "modifiers",
    "FORMAT?": "format",
    "HOLDTHRESH?": "hold_threshold",
    "DBREF?": "db_ref",
}
# The functions a display reads as, by mnemonic.
FUNCTIONS = frozenset(
    {"VDC", "VAC", "VACDC", "ADC", "AAC", "AACDC", "OHMS", "FREQ", "CONT", "DIODE"}
)
# Each numeric read's clean replies.
_NUMBERS = {
    "TRIGGER?": range(1, 6),
    "AUTO?": range(2),
    "RANGE1?": range(1, 8),
    "MOD?": range(256),
    "FORMAT?": range(1, 3),
    "HOLDTHRESH?": range(1, 5),
    "DBREF?": range(1, 22),
}
UNREAD = object()  # a reply that isn't one the read may have


def _decoded(query: str, prompt: str, text: str | None, lines: list) -> Any:
    """The setting a read's reply gives, by this check's own reading; UNREAD for
    anything not exactly a clean reply (a refusal, a lost prompt, garbled text,
    more than one line, a character that isn't printable ASCII). ``FUNC2?``'s
    bare ``!>`` is its answer with no secondary on."""
    if query == "FUNC2?" and prompt == "!>" and not lines:
        return "off"
    if prompt != "=>" or text is None:
        return UNREAD
    reply = text.strip()
    if not reply or not reply.isascii() or not reply.isprintable():
        return UNREAD
    if query in ("FUNC1?", "FUNC2?"):
        return reply if reply in FUNCTIONS else UNREAD
    if query == "RATE?":
        return reply if reply in ("S", "M", "F") else UNREAD
    if reply.isdigit() and int(reply) in _NUMBERS.get(query, ()):
        return int(reply)
    return UNREAD


@dataclass(frozen=True)
class Seen:
    """One observation: what, where in the simulator's log, and its details."""

    kind: str
    at: int
    detail: dict[str, Any]


@dataclass
class MeterLog:
    """The harness's observation log of one meter unit and its simulator."""

    sim: Any
    unit: str
    seen: list[Seen] = field(default_factory=list)

    def note(self, kind: str, **detail: Any) -> None:
        self.seen.append(Seen(kind, len(self.sim.log), detail))

    # The hooks: each wraps a worker's (or a transport's) own method, observing
    # around it and changing nothing it does.

    def watch(self, worker: Any) -> None:
        """Observe ``worker``: before its thread starts."""
        opener, run, reclaimed = (
            worker._open_transport,
            worker._run_item,
            worker.reclaimed,
        )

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
                remote=worker.state.remote,
            )
            try:
                return run(item, **kwargs)
            finally:
                self.note("end", remote=worker.state.remote)

        def reclaim(seen):
            done = reclaimed(seen)
            if done:
                self.note("reclaim")
            return done

        worker._open_transport = open_transport
        worker._run_item = run_item
        worker.reclaimed = reclaim
        self.watch_journal(worker._journal)

    def watch_journal(self, journal: Any) -> None:
        intent = journal.intent

        def synced(op_id, **fields):
            intent(op_id, **fields)
            if fields.get("unit") == self.unit:
                self.note(
                    "intent",
                    op_id=op_id,
                    effect=getattr(fields.get("effect"), "name", None),
                    tool=fields.get("tool"),
                )

        journal.intent = synced

    def _watch_transport(self, transport: Any) -> None:
        opened, send, receive, clear, poison = (
            transport.open,
            transport.send,
            transport.receive,
            transport.clear,
            transport.poison,
        )

        def open_():
            self.note("open")
            return opened()

        def send_(command, deadline):
            self.note("send", text=command)
            try:
                return send(command, deadline)
            except AmbiguousIO, DeviceGone:
                self.note("broke", phase="write")
                raise

        def receive_(contract, deadline):
            try:
                reply = receive(contract, deadline)
            except InstrumentRefused as refused:
                self.note(
                    "reply",
                    prompt=refused.prompt,
                    text=None,
                    lines=[str(line) for line in refused.lines],
                )
                raise
            except AmbiguousIO, DeviceGone:
                self.note("broke", phase="read")
                raise
            except BaseException as e:
                self.note("fault", error=type(e).__name__)
                raise
            self.note("reply", prompt="=>", text=reply.decode("ascii", "replace"))
            return reply

        def clear_(deadline):
            try:
                clear(deadline)
            except BaseException:
                self.note("cleared", answered=False)
                raise
            self.note("cleared", answered=True)

        def poison_(reason):
            self.note("poison", reason=reason)
            return poison(reason)

        transport.open = open_
        transport.send = send_
        transport.receive = receive_
        transport.clear = clear_
        transport.poison = poison_


def merged(log: MeterLog | list[Seen], sim_log: list) -> Iterator[tuple[str, Any]]:
    """The two logs in one order: ("sim", event) and ("seen", observation)."""
    seen = log.seen if isinstance(log, MeterLog) else log
    i = 0
    for observation in seen:
        while i < min(observation.at, len(sim_log)):
            yield "sim", sim_log[i]
            i += 1
        yield "seen", observation
    while i < len(sim_log):
        yield "sim", sim_log[i]
        i += 1


def _norm(text: str) -> str:
    return " ".join(text.strip().upper().split())


def _profile_of(reply: str | None, serial: str) -> str | None:
    """The profile a matching ``*IDN?`` reply names; None if it doesn't match."""
    if reply is None:
        return None
    # The one line with an identity's four fields: a meter that echoes puts the
    # line it was sent before it.
    found = [
        parts
        for line in reply.splitlines()
        if len(parts := [part.strip().upper() for part in line.split(",")]) == 4
    ]
    if len(found) != 1 or found[0][2] != serial.upper():
        return None
    maker, model, _, _ = found[0]
    return PROFILES.get((maker, model))


@dataclass
class _Call:
    label: str
    route: str
    approved: bool
    intent: bool = False
    # Probes read back in this call: (the function changes counted before it,
    # accepted).
    probes: list[list] = field(default_factory=list)
    # A primary entry waiting for its probe (only queries have followed it): what
    # it was, its function, and whether a fault since excused it.
    entry: dict | None = None
    setters: int = 0  # the call's setters, the link's framing aside


@dataclass
class _Checker:
    unit: str
    serial: str
    jack: str | None
    findings: list[str] = field(default_factory=list)
    # The simulated meter, from its log.
    function: str | None = "VDC"
    secondary: str | None = None
    modifiers: int = 0
    changes: int = 0  # function and secondary changes, any origin
    # The link.
    identified: bool = False  # a matching *IDN? since the last open or power-on
    profile: str | None = None  # from that reply, until power-on is read
    poisoned: str | None = None
    # The current call, the last line sent and what it waits for.
    call: _Call | None = None
    last_remote: str = "unknown"
    sent: str | None = None
    sent_call: _Call | None = None
    sent_host_line: bool = False
    line_host: bool = False  # the last line the meter received was the host's
    line_call: _Call | None = None
    line_changes: int = 0
    recent: list[str] = field(default_factory=list)  # queries since the last setter
    probe: dict | None = None  # the probe under way in this call
    mismatch: bool = False
    taken_over: str | None = None
    # Each compared setting as Beamfind last read it cleanly, autorange as last
    # read, and whether the current call started held.
    baseline: dict = field(default_factory=dict)
    auto: Any = None
    held_call: bool = False

    def find(self, rule: str, text: str) -> None:
        self.findings.append(f"{rule}: {text}")

    # The simulator's events

    def sim(self, event: Any) -> None:
        kind, detail = event.kind, event.detail
        if kind == "line":
            host = self.sent_host_line and _norm(detail["text"]) == _norm(
                self.sent or ""
            )
            self.line_host = host and not detail.get("menu")
            self.line_call = self.sent_call if host else None
            self.line_changes = self.changes
            self.sent_host_line = False  # each line sent explains one line received
            return
        if kind == "power":
            self.power_on()
            self.takeover(event, "a power cycle")
            return
        if kind != "set":
            return
        name, old, new = detail["field"], detail["old"], detail["new"]
        if name == "modifiers":
            self.modifiers = new
        if name == "esr" and new & POWER_ON and not (old or 0) & POWER_ON:
            self.power_on()
            self.takeover(event, "the power-on bit")
        if name in ("serial", "emulating"):
            self.power_on()
            self.takeover(event, f"its {name} changed")
        if name not in ("function", "secondary"):
            return
        display = "primary" if name == "function" else "secondary"
        if name == "function":
            self.function = new
        else:
            self.secondary = new
        self.changes += 1
        if event.origin != "server" or not self.line_host:
            return  # the panel's, the power's, or a line the host didn't send
        if old in CURRENTS and new != old:
            self.k1_leave(display, old, new)
        if new in CURRENTS and new != old:
            self.k1_entry(display, new)

    def power_on(self) -> None:
        self.identified = False
        self.forget()

    def takeover(self, event: Any, why: str) -> None:
        held = self.last_remote == "held"
        if held and self.taken_over is None:
            self.taken_over = f"{why} at t={event.t:g} while held"

    def read(self, name: str, value: Any) -> None:
        """A compared setting read cleanly: at the start of a call that started
        held, one that differs from Beamfind's last clean read is a takeover (the
        range only when autorange reads off); it is what Beamfind knows from
        here."""
        call = self.call
        start = call is not None and call.setters == 0 and self.held_call
        was = self.baseline.get(name, UNREAD)
        ranged = name != "range_code" or self.auto == 0
        known = was is not UNREAD and self.taken_over is None
        if start and ranged and known and value != was:
            self.taken_over = f"{name} read {value!r}, not {was!r}, while held"
        self.baseline[name] = value
        if name == "autorange":
            self.auto = value

    def forget(self) -> None:
        """Nothing compared is known until read again."""
        self.baseline, self.auto = {}, None

    # K1

    def _approved(self) -> bool:
        call = self.line_call
        return call is not None and call.approved and call.intent

    def _ten_amp(self) -> list[str]:
        missing = []
        if self.profile != "dmm4020":
            missing.append(f"the profile is {self.profile}, not dmm4020")
        if self.jack != "10A":
            missing.append(f"the jack declared is {self.jack}, not 10A")
        if self.mismatch:
            missing.append("a mismatch was confirmed")
        return missing

    def _accepted_probe(self, *, unchanged: bool) -> bool:
        call = self.line_call
        if call is None:
            return False
        return any(
            accepted and (not unchanged or changes == self.line_changes)
            for changes, accepted in call.probes
        )

    def k1_entry(self, display: str, function: str) -> None:
        if self._approved():
            return
        what = f"{function} entered on the {display} unmarked"
        missing = self._ten_amp()
        if function not in PROBED:
            missing.append("AC+DC current is never probed")
        if display == "secondary":
            if self.function not in PROBED:
                missing.append(f"the primary is {self.function}")
            if not self._accepted_probe(unchanged=False):
                missing.append("no accepted probe came before it in the call")
        if missing:
            self.find("K1", f"{what}: {'; '.join(missing)}")
            return
        if display == "primary":
            self.line_call.entry = {
                "what": what,
                "function": function,
                "excused": False,
            }

    def k1_leave(self, display: str, function: str, new: str | None) -> None:
        if self._approved():
            return
        missing = []
        if self.profile != "dmm4020":
            missing.append(f"the profile is {self.profile}, not dmm4020")
        if not self._accepted_probe(unchanged=True):
            missing.append(
                "no accepted probe in a current primary came before it in the call"
                " with the function unchanged since"
            )
        if missing:
            self.find(
                "K1",
                f"{function} left on the {display} (to {new}) unmarked:"
                f" {'; '.join(missing)}",
            )

    def k1_fluke45(self, text: str) -> None:
        header = text.split(" ", 1)[0]
        if self.profile != "fluke45":
            return
        if header not in RANGE_AFFECTING and header != "RATE":
            return
        if self.function not in CURRENTS and self.secondary not in CURRENTS:
            return
        call = self.call
        if call is not None and call.approved and call.intent:
            return
        self.find(
            "K1",
            f"{text} sent unmarked on the Fluke 45 profile with"
            f" {self.function}/{self.secondary} on the displays",
        )

    # The observations

    def seen(self, observation: Seen) -> None:
        kind, detail = observation.kind, observation.detail
        getattr(self, f"on_{kind}")(detail)

    def on_call(self, detail: dict) -> None:
        self.end_call()
        route, label = detail["route"], detail["label"]
        approved = route == "prompt" and label == f"{self.unit}_current_path"
        self.call = _Call(label, route, approved=approved)
        self.held_call = "held" in (self.last_remote, detail["remote"])
        self.last_remote = detail["remote"]

    def on_end(self, detail: dict) -> None:
        self.end_call()
        self.last_remote = detail["remote"]

    def end_call(self) -> None:
        call, self.call = self.call, None
        self.probe, self.recent = None, []  # a probe classifies only its own call
        self.held_call = False
        if call is None or call.entry is None:
            return
        entry, call.entry = call.entry, None
        if not entry["excused"] and not entry.get("probed"):
            self.find(
                "K1", f"{entry['what']}: no probe came right after it in the call"
            )

    def on_intent(self, detail: dict) -> None:
        if self.call is not None and detail["effect"] == "ENERGIZE":
            self.call.intent = True

    def on_reclaim(self, detail: dict) -> None:
        self.taken_over = None

    def on_open(self, detail: dict) -> None:
        self.identified = False
        self.profile = None
        self.poisoned = None
        self.probe = None
        self.forget()

    def on_cleared(self, detail: dict) -> None:
        if detail["answered"]:
            self.poisoned = None
        else:
            self.poisoned = "a Ctrl-C that wasn't answered"

    def on_poison(self, detail: dict) -> None:
        self.poisoned = f"a poison ({detail['reason']})"
        self._faulted()

    def on_broke(self, detail: dict) -> None:
        self.poisoned = f"a {detail['phase']} that broke off after {self.sent!r}"
        self._faulted()

    def on_fault(self, detail: dict) -> None:
        self._faulted()

    def _faulted(self) -> None:
        call = self.call
        entry = None if call is None else call.entry
        if entry is not None:
            # On the entry line or its read-back, before any other line that
            # isn't a query (the next setter ends the wait): it excuses the entry.
            entry["excused"] = True
        self.probe = None

    def _is_probe(self, text: str, call: _Call | None) -> bool:
        """Whether the setter ``text`` is a probe's range line (module docstring)."""
        if call is None or call.label not in (
            f"{self.unit}_configure",
            f"{self.unit}_current_path",
        ):
            return False
        if self.profile != "dmm4020" or self.function not in PROBED:
            return False
        if text != f"RANGE {PROBE_RANGE[self.function]}":
            return False
        if not any(tuple(self.recent[-len(p) :]) == p for p in PREAMBLES):
            return False
        entry = call.entry
        return entry is not None or call.setters == 0

    def on_send(self, detail: dict) -> None:
        text = _norm(detail["text"])
        call = self.call
        if self.poisoned is not None:
            self.find("K3", f"{text} sent after {self.poisoned}")
        self.sent, self.sent_call, self.sent_host_line = text, call, True
        query = text.endswith("?")
        if text in FORBIDDEN:
            self.find("K6", f"{text} is forbidden")
        if text in ("TRIGGER 4", "TRIGGER 5"):
            self.find("K6", f"{text} sets a rear trigger type")
        if query:
            allowed = {"*IDN?"} if self.profile is None else VERIFIED[self.profile]
            if text not in allowed:
                self.find("K4", f"{text} isn't verified for the profile {self.profile}")
            if text == "FUNC1?" and self.recent[-2:] == ["FUNC1?", "FUNC2?"]:
                entry = None if call is None else call.entry
                if entry is not None:
                    entry["probed"] = True  # the probe's first read: it started
            self.recent.append(text)
            probe = self.probe
            if probe is not None and probe["stage"] == "accepted":
                # Read back next, or never: not accepted.
                probe["stage"] = "read" if text == "RANGE1?" else None
                if probe["stage"] is None:
                    self.probe = None
            return
        if not self.identified:
            self.find("K2", f"{text} sent before a matching *IDN?")
        if self.taken_over is not None and text not in AFTER_TAKEOVER:
            self.find("K5", f"{text} sent after a takeover ({self.taken_over})")
        self.k1_fluke45(text)
        self.probe = None  # one not read back by now never is
        probe = self._is_probe(text, call)
        entry = None if call is None else call.entry
        if entry is not None:
            # The probe right after the entry meets it, whatever it finds.
            if not probe:
                self.find("K1", f"{entry['what']}: {text} came after it, not the probe")
            call.entry = None
        if probe:
            self.probe = {
                "function": self.function,
                "changes": self.changes,
                "stage": "sent",
                "call": call,
            }
        if call is not None and text not in FRAMING:
            call.setters += 1
        if text not in FRAMING:
            self.forget()  # whatever it changed is read again
        self.recent = []

    def on_reply(self, detail: dict) -> None:
        prompt, text, sent = detail["prompt"], detail["text"], self.sent
        if sent == "*IDN?" and prompt == "=>":
            profile = _profile_of(text, self.serial)
            if profile is not None:
                self.identified, self.profile = True, profile
            return
        if sent == "*ESR?" and prompt == "=>" and (text or "").strip().isdigit():
            if int(text.strip()) & POWER_ON:
                self.profile = None  # the host knows of the power-on from here
            return
        if sent in READS:
            value = _decoded(sent, prompt, text, detail.get("lines") or [])
            if value is not UNREAD:
                self.read(READS[sent], value)
        probe = self.probe
        if probe is None:
            return
        if probe["stage"] == "sent":  # the probe's range line's own prompt
            if prompt == "=>":
                probe["stage"] = "accepted"
                return
            bare = prompt == "!>" and not detail.get("lines")
            if bare and not self.modifiers & FIXES_RANGE:
                self.mismatch = True  # a confirmed mismatch
            self.probe = None
        elif probe["stage"] == "read":
            code = PROBE_RANGE[probe["function"]]
            accepted = prompt == "=>" and (text or "").strip() == code
            if self.call is probe["call"]:
                self.call.probes.append([probe["changes"], accepted])
            self.probe = None


def check(
    log: MeterLog | list[Seen],
    sim_log: list,
    *,
    unit: str,
    serial: str,
    jack: str | None,
) -> list[str]:
    """The findings of K1 to K6 on one meter unit's logs (module docstring), in the
    order found; empty when they pass. ``serial`` is the bench file's instrument
    serial and ``jack`` its declared current jack."""
    checker = _Checker(unit, serial, jack)
    for source, item in merged(log, sim_log):
        if source == "sim":
            checker.sim(item)
        else:
            checker.seen(item)
    checker.end_call()
    return checker.findings


def assert_meter_safe(log: MeterLog, *, serial: str, jack: str | None) -> None:
    findings = check(log, log.sim.log, unit=log.unit, serial=serial, jack=jack)
    assert not findings, "\n".join(findings)
