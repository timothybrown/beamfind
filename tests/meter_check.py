"""An independent check of a simulated meter's safety rules, K2 to K6.

The check reads two logs of one meter unit and judges them by the rules below, and from
the simulated meter's own state. It never consults the family's comparison or the
driver's classes: every name it needs (the verified queries, the compared settings) is
written out here.

The two logs:

- The harness's observation log (``MeterLog``), small and ordered: each open,
  each line the host tried to send, each prompt it received (or the lack of one),
  each clear and its answer, each poison, each call (a worker item) with its
  route, label and the unit's recorded remote mode at its start and end, and
  each reclaim. Each observation carries ``at``,
  the length of the simulator's log when it was made, so the two logs merge into
  one order: an observation comes after the simulator's events before ``at``.
- The simulator's own log (``SimDMM4020.log``): each line it received, each
  prompt, each Ctrl-C, each power cycle and each change to its state, field by
  field, with its origin.

The rules (K1 was on approvals for current, which is an ordinary setting now):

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

``check(log, sim_log, unit=..., serial=...)`` returns the findings,
each a string starting with its rule; none means the logs pass.
"""

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from beamfind.transports.base import AmbiguousIO, DeviceGone, InstrumentRefused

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
    setters: int = 0  # the call's setters, the link's framing aside


@dataclass
class _Checker:
    unit: str
    serial: str
    findings: list[str] = field(default_factory=list)
    # The link.
    identified: bool = False  # a matching *IDN? since the last open or power-on
    profile: str | None = None  # from that reply, until power-on is read
    poisoned: str | None = None
    # The current call and the last line sent.
    call: _Call | None = None
    last_remote: str = "unknown"
    sent: str | None = None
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
        if kind == "power":
            self.power_on()
            self.takeover(event, "a power cycle")
            return
        if kind != "set":
            return
        name, old, new = detail["field"], detail["old"], detail["new"]
        if name == "esr" and new & POWER_ON and not (old or 0) & POWER_ON:
            self.power_on()
            self.takeover(event, "the power-on bit")
        if name in ("serial", "emulating"):
            self.power_on()
            self.takeover(event, f"its {name} changed")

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

    # The observations

    def seen(self, observation: Seen) -> None:
        kind, detail = observation.kind, observation.detail
        getattr(self, f"on_{kind}")(detail)

    def on_call(self, detail: dict) -> None:
        self.end_call()
        self.call = _Call(detail["label"], detail["route"])
        self.held_call = "held" in (self.last_remote, detail["remote"])
        self.last_remote = detail["remote"]

    def on_end(self, detail: dict) -> None:
        self.end_call()
        self.last_remote = detail["remote"]

    def end_call(self) -> None:
        self.call, self.held_call = None, False

    def on_reclaim(self, detail: dict) -> None:
        self.taken_over = None

    def on_open(self, detail: dict) -> None:
        self.identified = False
        self.profile = None
        self.poisoned = None
        self.forget()

    def on_cleared(self, detail: dict) -> None:
        if detail["answered"]:
            self.poisoned = None
        else:
            self.poisoned = "a Ctrl-C that wasn't answered"

    def on_poison(self, detail: dict) -> None:
        self.poisoned = f"a poison ({detail['reason']})"

    def on_broke(self, detail: dict) -> None:
        self.poisoned = f"a {detail['phase']} that broke off after {self.sent!r}"

    def on_send(self, detail: dict) -> None:
        text = _norm(detail["text"])
        call = self.call
        if self.poisoned is not None:
            self.find("K3", f"{text} sent after {self.poisoned}")
        self.sent = text
        query = text.endswith("?")
        if text in FORBIDDEN:
            self.find("K6", f"{text} is forbidden")
        if text in ("TRIGGER 4", "TRIGGER 5"):
            self.find("K6", f"{text} sets a rear trigger type")
        if query:
            allowed = {"*IDN?"} if self.profile is None else VERIFIED[self.profile]
            if text not in allowed:
                self.find("K4", f"{text} isn't verified for the profile {self.profile}")
            return
        if not self.identified:
            self.find("K2", f"{text} sent before a matching *IDN?")
        if self.taken_over is not None and text not in AFTER_TAKEOVER:
            self.find("K5", f"{text} sent after a takeover ({self.taken_over})")
        if call is not None and text not in FRAMING:
            call.setters += 1
        if text not in FRAMING:
            self.forget()  # whatever it changed is read again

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


def check(
    log: MeterLog | list[Seen],
    sim_log: list,
    *,
    unit: str,
    serial: str,
) -> list[str]:
    """The findings of K2 to K6 on one meter unit's logs (module docstring), in the
    order found; empty when they pass. ``serial`` is the bench file's instrument
    serial."""
    checker = _Checker(unit, serial)
    for source, item in merged(log, sim_log):
        if source == "sim":
            checker.sim(item)
        else:
            checker.seen(item)
    checker.end_call()
    return checker.findings


def assert_meter_safe(log: MeterLog, *, serial: str) -> None:
    findings = check(log, log.sim.log, unit=log.unit, serial=serial)
    assert not findings, "\n".join(findings)
