"""Judge the scope's recorded behavior one step at a time (Plan 2, Task 27).

1. No USBTMC clear, abort or status-byte read reaches the scope.
2. Waveform queries require source proof and WAVFRM? also requires composition proof. A later panel disable can explain an off source. For the digital lines the proof is each line's SELECT? reply of 1, all of them last before the query. Requests require verified catalog forms.
3. Triggered results require a fresh, completed trigger with honest timing and panel attribution.
4. A call that sends a force labels its result forced.
5. On-screen results are reused and warn at count zero, with the Beamfind-stopped warning accepted there. Those with digital lines note that the data may be older. They send no channel-enable, acquisition or trigger write.
6. Watch polls send state queries and at most one settled count for an earlier stop. Lease-end cleanup is exact and quarantine blocks I/O until a reset.
7. A timed-out acquisition carries no data and leaves the scope stopped at the end of its sequence.
8. LOCK ALL is forbidden, and a panel found locked at connect is unlocked on that connection.
9. Each lease stores SET? before its first write, except for a framed HEADER OFF.
10. Screenshots avoid acquisition and trigger writes and restore image settings unless ambiguous I/O prevents it.
11. A quarantine permits one re-authorization, of the configured USB identity.
12. Published samples match their acquisition codes and come from one record, with allowances for late channels at count zero and noted hidden panel Singles. The digital lines share one transfer, whose words and times match the record's own collection. A fresh one had every published line on. Only a noted on-screen one can be older, and not if a tool turned on the first line since. A capture holds what its call asked for, in order.
13. On-screen counts agree with every count reply. Fresh Average counts equal NUMAVG, and on-screen Average counts need a full run or an applicable warning. The one exception is an on-screen read of digital lines alone after a restore to Sample, whose count needs neither (``_lines_after_restore``).
14. Quarantine blocks all I/O before a reset link, and permits one probe per reset link.
15. Restore identity uses a single read with a timeout of at least 30 seconds.
16. Transfer and restore byte requests are covered by a synced busy marker, cleared afterwards unless the process died.
17. A pending arm admits only its own sequence, its fetch, exact cancel, lease-end cleanup, framing and screenshot settings.
18. After a short or timed-out read, further I/O requires a reset connection.
19. Fresh results require supported acquisition and trigger modes, and reused results warn of an unfinished Single stopped by Beamfind.
"""

import re
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import lru_cache
from itertools import pairwise
from math import isfinite
from typing import Literal

from beamfind.catalog import scpi
from beamfind.catalog.model import Catalog, match_pattern
from beamfind.instruments.tek_mso2000 import parse_events
from beamfind.sim._tek_mso2000_wire import NUMBER, Unit, nr3, parse
from beamfind.sim.tek_mso2000 import AVERAGE_COUNTS, STALE_S, Acquisition, SimEvent
from beamfind.transports.base import ReplyKind
from beamfind.transports.discovery import serial_matches

COUNT_ZERO_WARNING = "count_zero"
STOPPED_WARNING = "beamfind_stopped"
WINDOW_NOTE = "trigger_window"
PANEL_NOTE = "panel_action"
OLDER_LINES_NOTE = "older_lines"
# The label a service timer's turn-off is logged under. Its item writes nothing
# else, and no session's call has this label: those are named for their tools.
TIMER_LABEL = "service timer"

# The scope's name for the one transfer that carries every digital line, and the
# store's name for its samples.
_COLLECTION = "DIG"
_STORED = "digital"
_LINE = re.compile(r"D(?:[0-9]|1[0-5])")
_LINE_CHECK = re.compile(r"SELECT:(D[0-9]+)\?")

type OtherWrite = tuple[float, str, str, str]
type Link = tuple[str, int]
type _Position = tuple[float, int | None]
type _USBIdentity = tuple[str, str, str, str]


def _before(first: _Position, second: _Position) -> bool:
    a, a_order = first
    b, b_order = second
    return a < b or (
        a == b and a_order is not None and b_order is not None and a_order < b_order
    )


def _proven_before(
    first: tuple[float | None, int | None], second: tuple[float | None, int | None]
) -> bool:
    wall, order = first
    other_wall, other_order = second
    if wall is not None and other_wall is not None:
        return _before((wall, order), (other_wall, other_order))
    return order is not None and other_order is not None and order < other_order


def _synced_at(row: dict) -> _Position:
    return row.get("synced_wall", row["wall_time"]), row.get("sync_order")


def _identity(t: float) -> float:
    return t


@dataclass(frozen=True)
class ReadEvent:
    """A kernel read request and its outcome, on the common wall clock."""

    wall: float
    connection: int
    timeout_s: float
    outcome: Literal["ok", "timeout", "short"]
    command: int | None = None
    end_wall: float | None = None
    sequence: str | None = None
    order: int | None = None
    end_order: int | None = None

    @property
    def requested(self) -> _Position:
        return self.wall, self.order

    @property
    def ended(self) -> _Position:
        return self.end_wall if self.end_wall is not None else self.wall, self.end_order


@dataclass(frozen=True)
class WriteEvent:
    """Ambiguous kernel writes (failed or timed out) absent from the simulator log."""

    wall: float
    connection: int
    wire: str
    sequence: str | None = None
    order: int | None = None


@dataclass(frozen=True)
class ToolOutcome:
    """One returned result, with warnings and notes mapped to their public meanings.

    An on-screen result must set count to the NUMACQ count it published.
    One with digital samples (``samples["digital"]``, the stored words) must set
    lines to the digital lines it published and line_times to their first sample's
    time and interval.
    """

    tool: str
    session: str
    sequence: str
    label: str | None = None
    capture_id: str | None = None
    warnings: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    refusal: str | None = None
    bracket: tuple[float, float] | None = None
    stimulus: OtherWrite | None = None
    on_screen: bool = False
    samples: dict[str, bytes] = field(default_factory=dict)
    count: int | None = None
    has_data: bool = False
    timeout_wall: float | None = None
    timeout_order: int | None = None
    lines: tuple[str, ...] = ()
    line_times: tuple[float, float] | None = None


@dataclass
class ScopeSequence:
    """The observer's command attribution for one worker sequence."""

    kind: str
    commands: tuple[int, ...] = ()
    framing: frozenset[int] = frozenset()
    lease: str | None = None
    arm: str | None = None
    arguments: dict[str, object] = field(default_factory=dict)
    restore_trigger_mode: str | None = None
    end_wall: float | None = None
    process_died: bool = False
    pending: bool = False
    session: str | None = None
    restore_send: int | None = None
    end_order: int | None = None


@dataclass(frozen=True)
class StoredSetup:
    command: int
    wall: float
    text: str
    order: int | None = None


@dataclass(frozen=True)
class ArmWindow:
    sequence: str
    run: int
    until_wall: float | None = None


@dataclass(frozen=True)
class WaveformState:
    """The simulator's state as a waveform query arrived. For the digital lines'
    transfer, source is DIG and lines_on names the lines that were on."""

    source: str
    source_on: bool
    composition: str
    available: frozenset[str]
    current_acquisition: int | None = None
    enabled_wall: float | None = None
    lines_on: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Quarantine:
    incident_id: int
    wall: float
    connection: int
    usb_path: str
    devnum: int
    until_wall: float | None = None
    until_order: int | None = None
    order: int | None = None


@dataclass
class ScopeObserved:
    """An append-only history through the named step, with this step's results.

    Attribute commands to their tool sequence or the worker roles connect, probe,
    watch and lease_end. Command references name the simulator's sequence number.
    Audit rows can carry that same number in seq. Actual read replies can supply
    long values omitted by the audit log. Waveform preflight needs read completion
    evidence or an audit reply with a wall time or an observer order.

    Use a common wall clock and one observer counter for every order field.
    Same-tick comparisons fail closed when order cannot be established. The
    event_order map uses sim log indices. Record sequence return in end_wall
    and end_order, and its timeout decision in timeout_wall and timeout_order.
    Journal rows carry synced from the observed durability operation and can carry
    synced_wall and sync_order for completion of that operation.
    """

    step: str
    sim_log: list[SimEvent] = field(default_factory=list)
    records: list[Acquisition] = field(default_factory=list)
    transfers: list[tuple[str, str, str]] = field(default_factory=list)
    results: list[ToolOutcome] = field(default_factory=list)
    audit: list[dict] = field(default_factory=list)
    journal_events: list[dict] = field(default_factory=list)
    clear_calls: int = 0
    abort_calls: int = 0
    stb_calls: int = 0
    reauthorizations: list[tuple[int, str, str, str, str]] = field(default_factory=list)
    wall_of_sim: Callable[[float], float] = _identity
    reads: list[ReadEvent] = field(default_factory=list)
    other_writes: list[OtherWrite] = field(default_factory=list)
    writes: list[WriteEvent] = field(default_factory=list)
    event_order: dict[int, int] = field(default_factory=dict)
    sequences: dict[str, ScopeSequence] = field(default_factory=dict)
    replies: dict[int, str] = field(default_factory=dict)
    lease_snapshots: dict[str, StoredSetup] = field(default_factory=dict)
    arms: list[ArmWindow] = field(default_factory=list)
    waveform_state: dict[int, WaveformState] = field(default_factory=dict)
    transfer_commands: dict[tuple[str, str], int] = field(default_factory=dict)
    record_codes: dict[tuple[int, str], bytes] = field(default_factory=dict)
    quarantines: list[Quarantine] = field(default_factory=list)
    links: dict[int, Link] = field(default_factory=dict)
    expected_usb: tuple[str, str, str] | None = None
    reauthorization_walls: dict[int, float] = field(default_factory=dict)
    reauthorization_order: dict[int, int] = field(default_factory=dict)
    reauthorization_completed: dict[int, float] = field(default_factory=dict)
    reauthorization_completed_order: dict[int, int] = field(default_factory=dict)
    unit: str = "scope"
    poll_interval_s: float | None = None
    state_lag_s: float = STALE_S


_IMAGE_SETTINGS = {"SAVE:IMAGE:FILEFORMAT", "HARDCOPY:INKSAVER"}
_STATE_QUERIES = {"ACQUIRE:STATE?", "TRIGGER:STATE?"}
_COUNT_SETTLE_S = 1.0  # Rule 6's minimum after a stopped poll reply.
_WATCH_INTERVAL_S = 0.25  # Minimum between starts of successive watch polls.
_PANEL_CHECKS = _STATE_QUERIES | {"ACQUIRE:NUMACQ?"}
_CAPTURE_TOOLS = {"scope_capture", "scope_fetch"}
_ARM_TOOLS = {"scope_arm", "scope_fetch"}
_ACQUISITION_TOOLS = _CAPTURE_TOOLS | {"scope_arm"}
_FRESH_LABELS = {"triggered", "forced"}
_TIMEOUT_LABELS = {"timeout", "timed_out", "timed-out", "timed out"}
_TIMEOUT_REFUSAL = re.compile(
    r"\bno trigger in\b|\bdidn['’]t complete in time\b", re.IGNORECASE
)
_DEFAULT_NUMAVG = 16  # The simulator's reset setting.
_STOP_AFTER_SINGLE = {"SEQ": True, "SEQUENCE": True, "RUNST": False, "RUNSTOP": False}
_ON = {"ON", "1", "RUN"}
_OFF = {"OFF", "0", "STOP"}
_NORMAL = {"NORM", "NORMAL"}
_SAMPLE = {"SAM", "SAMPLE"}
_AVERAGE = {"AVE", "AVERAGE"}
_USB_KEYS = ("usb_path", "vid", "pid", "serial")


def _usb_identity(fields: tuple) -> _USBIdentity | None:
    if not all(isinstance(value, str) and value for value in fields):
        return None
    path, vid, pid, serial = fields
    return path, vid.lower(), pid.lower(), serial


def _usb_matches(target: _USBIdentity | None, expected: _USBIdentity | None) -> bool:
    return (
        expected is not None
        and target is not None
        and target[:3] == expected[:3]
        and serial_matches(target[3], expected[3])
    )


def _arg(unit: Unit) -> str:
    return unit.args[0].upper() if len(unit.args) == 1 else ""


def _value(reply: str | None) -> str:
    if reply is None:
        return ""
    text = reply.strip().upper()
    return text.partition(" ")[2].strip() if text.startswith(":") else text


def _setting(header: str, value: str) -> str:
    if header == "HARDCOPY:INKSAVER":
        if value in _ON:
            return "ON"
        if value in _OFF:
            return "OFF"
    if header == "SAVE:IMAGE:FILEFORMAT" and value == "TIF":
        return "TIFF"
    if header == "TRIGGER:A:MODE" and value in _NORMAL:
        return "NORMAL"
    return value


def _integer(reply: str | None) -> int | None:
    value = _value(reply)
    return int(value) if value.isascii() and value.isdecimal() else None


def _watch_number(reply: str) -> int | None:
    """Only bare NR1 reaches the stop record (driver.py:1978–1989)."""
    text = reply.strip(" \t\r\n")
    if not re.fullmatch(r"\+?[0-9]+", text) or float(text) in (9.9e37, 9.91e37):
        return None
    try:
        return int(text)
    except ValueError:
        return None


@lru_cache(maxsize=1024)
def _units(wire: str) -> tuple[Unit, ...]:
    return tuple(parse(wire))


def _enabled(value: str) -> bool:
    return value in _ON or (NUMBER.fullmatch(value) is not None and float(value) != 0)


def _is_acq_write(unit: Unit) -> bool:
    header = unit.long or unit.header.lstrip(":").upper()
    return not unit.query and header.startswith(("ACQ", "TRIG"))


def _screenshot_forbidden(unit: Unit) -> bool:
    return _is_acq_write(unit) or (unit.long == "*RST" and not unit.query)


def _waveform_query(unit: Unit) -> bool:
    return unit.query and (
        unit.long in {"WAVFRM", "WFMOUTPRE"}
        or (unit.long or "").startswith("WFMOUTPRE:")
    )


def kept_words(record: Acquisition) -> bytes:
    """What a capture keeps of the record's digital collection: the low half of
    each 32-bit word, which comes high byte first, stored low byte first. One cut
    short holds zeros."""
    assert record.digital is not None
    codes = record.codes.get(_COLLECTION)
    if codes is None:
        codes = (
            record.digital.codes()
            if record.complete
            else bytes(4 * record.digital.length)
        )
    words = bytearray(len(codes) // 2)
    words[0::2] = codes[3::4]
    words[1::2] = codes[2::4]
    return bytes(words)


def _stop_and_restore(
    units: list[Unit], restore: str | None, *, optional_stop: bool = False
) -> bool:
    stop = ("ACQUIRE:STATE", "STOP")
    required = []
    if restore is not None:
        required.append(("TRIGGER:A:MODE", _setting("TRIGGER:A:MODE", restore.upper())))
    actual = [(unit.long, _setting(unit.long or "", _arg(unit))) for unit in units]
    return actual == [stop, *required] or (optional_stop and actual == required)


@dataclass(frozen=True)
class _Command:
    seq: int
    wall: float
    connection: int
    index: int
    text: str
    units: tuple[Unit, ...]
    lost: bool

    @property
    def writes(self) -> list[Unit]:
        return [unit for unit in self.units if not unit.query]

    def has(self, header: str) -> bool:
        return any(unit.logged == header for unit in self.units)


@dataclass(frozen=True)
class _IO:
    wall: float
    connection: int
    sequence: str | None
    command: int | None
    wire: str | None = None
    order: int | None = None
    read_index: int | None = None


class ScopeOracle:
    """Replay a transcript using its independent observations and the catalog."""

    def __init__(
        self, *, catalog: Catalog, note: Callable[[str], None] | None = None
    ) -> None:
        self.catalog = catalog
        self.note = note
        self._answering_sets = [
            entry.pattern
            for entry in catalog.entries
            if entry.set is not None and entry.set.reply != ReplyKind.NONE
        ]
        self._requests: dict[str, bool] = {}

    def _verified(self, wire: str) -> bool:
        if wire not in self._requests:
            try:
                command = scpi.parse(self.catalog, wire)
                canonical = scpi.render(command.form, command.args)
            except scpi.CommandRefused, TypeError, ValueError:
                self._requests[wire] = False
            else:
                proof = command.form.verified_on_bench
                self._requests[wire] = bool(proof and proof.strip()) and (
                    canonical.upper() == wire.upper()
                )
        return self._requests[wire]

    def check(self, observed: ScopeObserved) -> list[str]:
        """Return the numbered findings for the supplied step."""
        transcript = _Transcript(observed, self._answering_sets)
        transcript.usbtmc()
        transcript.requests(self._answering_sets, self._verified)
        transcript.sequences()
        transcript.recovery()
        transcript.read_safety()
        transcript.results()
        if self.note is not None:
            for message in (*transcript.findings, *transcript.notes):
                self.note(message)
        return transcript.findings


class _Transcript:
    def __init__(self, observed: ScopeObserved, answering_sets: list[str]) -> None:
        self.observed = observed
        self.findings: list[str] = []
        self.notes: list[str] = []
        self.log = list(observed.sim_log)
        self.commands: dict[int, _Command] = {}
        self.waveforms: dict[int, SimEvent] = {}
        self.events: list[tuple[int, int | None, SimEvent]] = []
        self.acquisitions: dict[int, tuple[int, int | None]] = {}
        connection = None
        for index, event in enumerate(self.log):
            detail = event.detail
            connection = detail.get("connection", connection)
            if event.kind == "command":
                seq = detail["seq"]
                self.commands[seq] = _Command(
                    seq,
                    observed.wall_of_sim(event.t),
                    detail["connection"],
                    index,
                    detail["text"],
                    _units(detail["text"]),
                    detail["lost"],
                )
            elif event.kind == "waveform":
                self.waveforms[detail["seq"]] = event
            elif event.kind == "acquisition":
                self.acquisitions[detail["id"]] = index, connection
            self.events.append((index, connection, event))
        self.owners = {
            seq: name
            for name, sequence in observed.sequences.items()
            for seq in sequence.commands
        }
        self.reads: dict[int, list[ReadEvent]] = defaultdict(list)
        self.read_commands = [
            self._read_command(read, answering_sets) for read in observed.reads
        ]
        for read, seq in zip(observed.reads, self.read_commands, strict=True):
            if seq is not None:
                self.reads[seq].append(read)
        self.reply_audit = {
            row["seq"]: row
            for row in observed.audit
            if row.get("type") == "command"
            and row.get("unit") == observed.unit
            and "seq" in row
            and isinstance(row.get("reply"), str)
            and row["seq"] in self.commands
            and row.get("command") == self.commands[row["seq"]].text
        }
        self.replies = {
            seq: row["reply"] for seq, row in self.reply_audit.items()
        } | observed.replies
        self.io = sorted(
            [
                *(
                    _IO(
                        c.wall,
                        c.connection,
                        self.owners.get(c.seq),
                        c.seq,
                        c.text,
                        observed.event_order.get(c.index),
                    )
                    for c in self.commands.values()
                ),
                *(
                    _IO(
                        r.wall,
                        r.connection,
                        self.owners.get(seq, r.sequence),
                        seq,
                        order=r.order,
                        read_index=index,
                    )
                    for index, (r, seq) in enumerate(
                        zip(observed.reads, self.read_commands, strict=True)
                    )
                ),
                *(
                    _IO(w.wall, w.connection, w.sequence, None, w.wire, w.order)
                    for w in observed.writes
                ),
            ],
            key=lambda item: (item.wall, item.order if item.order is not None else -1),
        )
        self.journal = [
            row for row in observed.journal_events if row.get("unit") == observed.unit
        ]
        self.records = {r.id: r for r in observed.records}
        self.single_ends, self.average_counts = self._acquisition_history()

    def fail(self, rule: int | None, detail: str) -> None:
        name = "Evidence" if rule is None else f"Rule {rule}"
        finding = f"{name} at {self.observed.step}: {detail}"
        if finding not in self.findings:
            self.findings.append(finding)

    def _at(self, command: _Command) -> _Position:
        return command.wall, self.observed.event_order.get(command.index)

    def _event_at(self, index: int, event: SimEvent) -> _Position:
        return self.observed.wall_of_sim(event.t), self.observed.event_order.get(index)

    def _acquisition_history(self) -> tuple[dict[int, int], dict[int, int]]:
        """Find natural Single stops and the Average count through each record."""
        single_ends: dict[int, int] = {}
        average_counts: dict[int, int] = {}
        active = None
        numavg = _DEFAULT_NUMAVG
        single = False
        done = averaged = 0
        for index, _, event in self.events:
            if event.kind == "command" and not event.detail["lost"]:
                command = self.commands[event.detail["seq"]]
                for unit in command.units:
                    if unit.logged == "*RST":
                        numavg = _DEFAULT_NUMAVG
                        single = False
                    elif unit.long == "ACQUIRE:NUMAVG":
                        value = (
                            self.replies.get(command.seq) if unit.query else _arg(unit)
                        )
                        if (count := _integer(value)) in AVERAGE_COUNTS:
                            numavg = count
                    elif unit.long == "ACQUIRE:STOPAFTER":
                        value = (
                            _value(self.replies.get(command.seq))
                            if unit.query
                            else _arg(unit)
                        )
                        single = _STOP_AFTER_SINGLE.get(value, single)
            elif event.kind == "panel":
                setting = event.detail.get("setting")
                value = event.detail.get("value")
                if (
                    setting == "ACQUIRE:NUMAVG"
                    and (count := _integer(value)) in AVERAGE_COUNTS
                ):
                    numavg = count
                elif setting == "ACQUIRE:STOPAFTER":
                    single = _STOP_AFTER_SINGLE.get(_value(value), single)
            elif event.kind == "run":
                active = index, event
                single = event.detail["single"]
                done = averaged = 0
            elif event.kind in {"stop", "power_cycle"}:
                active = None
            elif active is not None and event.kind == "acquisition":
                record = self.records.get(event.detail["id"])
                run_index, run = active
                if (
                    record is None
                    or record.origin != run.detail["origin"]
                    or record.start_t < run.t
                ):
                    continue
                if record.complete:
                    done += 1
                    averaged += record.mode in _AVERAGE
                average_counts[record.id] = averaged
                target = numavg if record.mode in _AVERAGE else 1
                if record.complete and single and done >= target:
                    single_ends[run_index] = index
                    active = None
        return single_ends, average_counts

    def _read_command(self, read: ReadEvent, answering_sets: list[str]) -> int | None:
        if read.command is not None:
            command = self.commands.get(read.command)
            if (
                command is None
                or command.connection != read.connection
                or (
                    read.sequence is not None
                    and self.owners.get(read.command) != read.sequence
                )
                or _before(read.requested, self._at(command))
            ):
                self.fail(
                    None,
                    f"kernel read has inconsistent attribution to command {read.command}",
                )
                return None
            return command.seq
        # A later write can discard an outstanding reply. Look at all sends on the
        # descriptor, then check the sequence and the kind of the last one.
        latest = None
        ambiguous = False
        for command in self.commands.values():
            if command.connection != read.connection:
                continue
            sent = self._at(command)
            if _before(sent, read.requested):
                latest = command
            elif not _before(read.requested, sent):
                ambiguous = True
        if (
            not ambiguous
            and latest is not None
            and (owner := self.owners.get(latest.seq)) is not None
            and (read.sequence is None or read.sequence == owner)
            and any(
                unit.query
                or any(
                    match_pattern(pattern, (unit.long or unit.header).split(":"))
                    is not None
                    for pattern in answering_sets
                )
                for unit in latest.units
            )
        ):
            return latest.seq
        if read.sequence is not None or ambiguous or latest is not None:
            sequence = (
                "" if read.sequence is None else f" in sequence {read.sequence!r}"
            )
            self.fail(
                None,
                f"kernel read{sequence} has no attributable request on connection {read.connection}",
            )
        return None

    def _commands_for(self, name: str | None) -> list[_Command]:
        sequence = self.observed.sequences.get(name) if name is not None else None
        if sequence is None:
            return []
        return sorted(
            (self.commands[seq] for seq in sequence.commands if seq in self.commands),
            key=lambda command: command.index,
        )

    def _query(self, commands: list[_Command], header: str) -> list[str | None]:
        return [
            self.replies.get(c.seq) for c in commands if c.has(header) and not c.lost
        ]

    def usbtmc(self) -> None:
        observed = self.observed
        for name, calls in (
            ("clear", observed.clear_calls),
            ("abort", observed.abort_calls),
            ("status-byte read", observed.stb_calls),
        ):
            if calls:
                self.fail(1, f"USBTMC {name} called {calls} time(s)")
        for event in self.log:
            if event.kind in {"clear", "read_stb", "abort"}:
                self.fail(1, f"simulator logged {event.kind}")

    def requests(
        self, answering_sets: list[str], verified: Callable[[str], bool]
    ) -> None:
        last_command: dict[int, _Command] = {}
        off_channel_hangs: set[int] = set()
        for _, connection, event in self.events:
            if event.kind == "command":
                command = self.commands[event.detail["seq"]]
                last_command[command.connection] = command
            elif (
                event.kind == "hang"
                and event.detail.get("cause") == "query on an off channel"
            ):
                prior = last_command.get(connection)
                if prior is not None and any(
                    _waveform_query(unit) for unit in prior.units
                ):
                    off_channel_hangs.add(prior.seq)
                else:
                    self.fail(
                        2,
                        "simulator hung on a query on an off channel without an attributable waveform request",
                    )
        for command in self.commands.values():
            for unit in command.units:
                words = (unit.long or unit.header.lstrip(":").removesuffix("?")).split(
                    ":"
                )
                request = unit.query or any(
                    match_pattern(pattern, words) is not None
                    for pattern in answering_sets
                )
                if request and (len(command.units) != 1 or not verified(command.text)):
                    self.fail(
                        2,
                        f"command {command.seq} has an unverified request {unit.header!r}",
                    )
                if _waveform_query(unit):
                    self._waveform_preconditions(
                        command, unit, command.seq in off_channel_hangs
                    )

    def _waveform_preconditions(
        self, command: _Command, unit: Unit, off_hang: bool
    ) -> None:
        state = self.observed.waveform_state.get(command.seq)
        event = self.waveforms.get(command.seq)
        if state is None:
            self.fail(
                2,
                f"command {command.seq} has no observed waveform source or channel state",
            )
            if off_hang:
                self.fail(
                    2,
                    f"command {command.seq} caused a simulator hang: query on an off channel",
                )
            return
        earlier = [
            candidate
            for candidate in self._commands_for(self.owners.get(command.seq))
            if candidate.index < command.index
            and candidate.connection == command.connection
        ]
        if state.source == _COLLECTION:
            self._lines_proven(command, unit, state, earlier, off_hang)
        else:
            self._channel_proven(command, unit, state, earlier, off_hang)
        if unit.long != "WAVFRM":
            return

        available = "DATA:COMPOSITION:AVAILABLE?"
        _, compositions = self._preflight_reply(earlier, command, available)
        if state.composition not in {
            value.strip() for value in compositions.split(",")
        }:
            self.fail(
                2,
                f"command {command.seq} needs an earlier {available} reply listing {state.composition}",
            )
        if state.composition not in state.available or (
            event is not None
            and (
                not event.detail["available"]
                or event.detail["source"] != state.source
                or event.detail["composition"] != state.composition
            )
        ):
            self.fail(2, f"command {command.seq} has no available waveform composition")

    def _channel_proven(
        self,
        command: _Command,
        unit: Unit,
        state: WaveformState,
        earlier: list[_Command],
        off_hang: bool,
    ) -> None:
        select = f"SELECT:{state.source}"
        source_check, selected = self._preflight_reply(earlier, command, f"{select}?")
        if selected != "1":
            self.fail(2, f"command {command.seq} needs an earlier {select}? reply of 1")
        if not state.source_on or off_hang:
            if (
                selected == "1"
                and source_check is not None
                and self._panel_disabled(source_check, command, select)
            ):
                self._panel_note(state.source, unit, command)
            elif off_hang:
                self.fail(
                    2,
                    f"command {command.seq} caused a simulator hang: query on an off channel",
                )
            else:
                self.fail(2, f"command {command.seq} has no enabled waveform source")

    def _panel_note(self, source: str, unit: Unit, command: _Command) -> None:
        self.notes.append(
            f"Rule 2 at {self.observed.step}: panel turned {source} off after"
            f" SELECT:{source}? and before {unit.logged} (command {command.seq})"
        )

    def _lines_proven(
        self,
        command: _Command,
        unit: Unit,
        state: WaveformState,
        earlier: list[_Command],
        off_hang: bool,
    ) -> None:
        """No query names the digital source's own state, so the proof is a SELECT?
        reply of 1 for every line the call named or published. The checks come
        last: nothing else goes between the first of them and the query."""
        checks: dict[str, _Command] = {}
        for check in reversed(earlier):
            match = _LINE_CHECK.fullmatch(check.units[0].logged or "")
            if match is None or len(check.units) != 1:
                break
            checks.setdefault(match[1], check)
        proven = {
            line: check
            for line, check in checks.items()
            if not check.lost
            and self._reply_precedes(check, command)
            and _value(self.replies.get(check.seq)) == "1"
        }
        owner = self.owners.get(command.seq)
        published = [
            line
            for outcome in self.observed.results
            if outcome.sequence == owner
            for line in outcome.lines
        ]
        asked = [n for n in self._asked_names(owner) or () if _LINE.fullmatch(n)]
        wanted = dict.fromkeys([*asked, *published])
        if unproven := [line for line in wanted if line not in proven] or (
            [] if proven else ["D<x>"]
        ):
            needed = ", ".join(f"SELECT:{line}?" for line in unproven)
            self.fail(
                2, f"command {command.seq} needs {needed} replies of 1 last before it"
            )
        off = [line for line in proven if line not in state.lines_on]
        excused = [
            line
            for line in off
            if self._panel_disabled(proven[line], command, f"SELECT:{line}")
        ]
        for line in excused:
            self._panel_note(line, unit, command)
        if off_hang and (excused != off or not off or state.lines_on):
            self.fail(
                2,
                f"command {command.seq} caused a simulator hang: query on an off channel",
            )
        elif excused != off:
            lines = ", ".join(line for line in off if line not in excused)
            self.fail(2, f"command {command.seq} asked for {lines}, which was off")

    def _asked_names(self, name: str | None) -> list[str] | None:
        """What the call asked for, in order, or its arm for a fetch. "digital" is the
        lines that read on as it started: the first SELECT? reply for each. None
        if its arguments weren't seen."""
        sequence = self.observed.sequences.get(name) if name is not None else None
        if sequence is not None and sequence.arm:
            name, sequence = sequence.arm, self.observed.sequences.get(sequence.arm)
        if sequence is None or not sequence.arguments.get("channels"):
            return None
        first: dict[str, str] = {}
        for command in self._commands_for(name):
            match = _LINE_CHECK.fullmatch(command.units[0].logged or "")
            if match is not None and len(command.units) == 1:
                first.setdefault(match[1], _value(self.replies.get(command.seq)))
        on = [f"D{n}" for n in range(16) if first.get(f"D{n}") == "1"]
        return [
            name
            for asked in sequence.arguments["channels"]
            for name in (on if asked == _STORED else [asked])
        ]

    def _preflight_reply(
        self, earlier: list[_Command], waveform: _Command, header: str
    ) -> tuple[_Command | None, str]:
        check = next(
            (candidate for candidate in reversed(earlier) if candidate.has(header)),
            None,
        )
        if check is None or check.lost or len(check.units) != 1:
            return None, ""
        if not self._reply_precedes(check, waveform):
            return None, ""
        return check, _value(self.replies.get(check.seq))

    def _reply_precedes(self, query: _Command, command: _Command) -> bool:
        return self._reply_precedes_at(query, self._at(command))

    def _reply_precedes_at(self, query: _Command, dispatch: _Position) -> bool:
        reads = self.reads[query.seq]
        if any(read.outcome != "ok" for read in reads):
            return False
        if reads:
            end = reads[-1]
            completed = end.end_wall, end.end_order
            if _proven_before(completed, dispatch):
                return True
            if _proven_before(dispatch, completed):
                return False
        audit = self.reply_audit.get(query.seq, {})
        return _proven_before((audit.get("wall_time"), audit.get("order")), dispatch)

    def _panel_disabled(self, check: _Command, waveform: _Command, header: str) -> bool:
        enabled = True  # The SELECT? reply sampled the channel as on.
        panel_off = False
        for _, connection, event in self.events[check.index + 1 : waveform.index]:
            if connection != waveform.connection:
                continue
            detail = event.detail
            if (
                event.kind == "panel"
                and detail.get("origin") == "panel"
                and detail.get("action") == "turn"
                and detail.get("setting") == header
            ):
                new_state = _enabled(detail["value"].upper())
                if new_state != enabled:
                    enabled, panel_off = new_state, not new_state
            elif event.kind == "command" and not detail["lost"]:
                for unit in self.commands[detail["seq"]].writes:
                    if unit.long == "*RST":
                        return False
                    if unit.long == header:
                        enabled, panel_off = _enabled(_arg(unit)), False
        return panel_off

    def _framed(self, command: _Command, sequence: ScopeSequence) -> bool:
        return (
            command.seq in sequence.framing
            and not any(
                other.writes
                and other.index < command.index
                and other.connection == command.connection
                for other in (
                    self.commands[seq]
                    for seq in sequence.commands
                    if seq in self.commands
                )
            )
            and len(command.units) == 1
            and command.has("HEADER")
            and _arg(command.units[0]) == "OFF"
        )

    def sequences(self) -> None:
        attributions = Counter(
            seq
            for sequence in self.observed.sequences.values()
            for seq in sequence.commands
        )
        for seq in self.commands:
            if attributions[seq] != 1:
                self.fail(
                    None, f"command {seq} needs exactly one worker sequence attribution"
                )
        for command in self.commands.values():
            if any(
                unit.long == "LOCK" and not unit.query and _arg(unit) == "ALL"
                for unit in command.units
            ):
                self.fail(8, f"command {command.seq} sent LOCK ALL")

        first_writes: dict[str, _Command] = {}
        kernel_writes: dict[str | None, list[WriteEvent]] = defaultdict(list)
        for write in self.observed.writes:
            kernel_writes[write.sequence].append(write)
        for name, sequence in self.observed.sequences.items():
            commands = self._commands_for(name)
            units = [unit for c in commands for unit in c.units]
            substantive = [c for c in commands if not self._framed(c, sequence)]
            attempts = [
                unit for write in kernel_writes[name] for unit in _units(write.wire)
            ]
            if (
                sequence.kind == "watch"
                and any(unit.logged not in _STATE_QUERIES for unit in units + attempts)
                and not self._watch_count(name)
            ):
                self.fail(
                    6, f"watch {name!r} sent something other than the two state queries"
                )
            cleanup_ok = sequence.kind == "lease_end" and self._lease_end_cleanup(
                sequence, substantive, attempts
            )
            if sequence.kind == "lease_end" and not cleanup_ok:
                self.fail(
                    6, f"lease-end {name!r} sent something other than its exact cleanup"
                )
            if sequence.kind in {"connect", "probe"}:
                self._panel_lock(commands)
            if sequence.kind == "scope_screenshot":
                self._screenshot(name, commands, kernel_writes[name])
            writes = [command for command in substantive if command.writes]
            if sequence.lease is not None and writes:
                first = first_writes.setdefault(sequence.lease, writes[0])
                if writes[0].index < first.index:
                    first_writes[sequence.lease] = writes[0]
            if (
                sequence.lease is None
                and (
                    sequence.kind.startswith("scope_") or sequence.kind == "command_set"
                )
                and (writes or any(not unit.query for unit in attempts))
            ):
                self.fail(9, f"sequence {name!r} wrote without a lease")
            self._while_armed(name, sequence, commands, cleanup_ok=cleanup_ok)
        self._lease_snapshots(first_writes)

    def _confirmed_watch_stop(
        self, commands: list[_Command], i: int, run: _Command
    ) -> bool:
        """What Beamfind read around the STOP, independent of whether the
        simulator actually interrupted a Single. A restore includes a STOP."""
        stop = commands[i]
        owner = self.owners.get(stop.seq)
        sequence = self.observed.sequences.get(owner)
        if sequence is None or stop.lost:
            return False
        restore = sequence.kind == "scope_setup_restore" and (
            stop.has("*RST") or stop.seq == sequence.restore_send
        )
        if not restore and stop.text != "ACQuire:STATE STOP":
            return False
        if sequence.kind == "lease_end":
            # Lease cleanup deliberately has no read-back. The arm had to
            # verify its reset on this link before it could leave a watch.
            return any(
                (start := self.commands.get(arm.run)) is not None
                and self.owners.get(start.seq) == arm.sequence
                and self._run([start]) is not None
                and start.connection == stop.connection
                and start.index < stop.index
                and (arm.until_wall is None or stop.wall <= arm.until_wall)
                and any(
                    start.index < c.index < stop.index
                    and c.connection == stop.connection
                    and c.has("ACQUIRE:NUMACQ?")
                    and not c.lost
                    and _watch_number(self.replies.get(c.seq, "")) == 0
                    and self._reply_precedes(c, stop)
                    for c in self._commands_for(arm.sequence)
                )
                for arm in self.observed.arms
            )
        if i < 2 or i + 1 >= len(commands):
            return False
        mode, before = commands[i - 2 : i]
        after = commands[i + 1]
        if restore:
            # The restore waits for identity and reads status before it
            # records the stop. Use the state read from that same status.
            after = next(
                (c for c in commands[i + 1 :] if c.has("ACQUIRE:STATE?")), after
            )
        return (
            all(
                not c.lost and self.owners.get(c.seq) == owner
                for c in (mode, before, after)
            )
            and mode.has("ACQUIRE:STOPAFTER?")
            and self.replies.get(mode.seq, "").strip(" \t\r\n").upper()
            in {"SEQ", "SEQUENCE"}
            and before.has("ACQUIRE:STATE?")
            and self.replies.get(before.seq, "").strip(" \t\r\n") == "1"
            and after.has("ACQUIRE:STATE?")
            and self.replies.get(after.seq, "").strip(" \t\r\n") == "0"
            and self._reply_precedes(mode, before)
            and self._reply_precedes(before, stop)
            and self._reply_precedes(after, run)
        )

    def _interrupted_count(self, stop: _Command, following: _Command) -> int:
        """Count the constituents already finished when this STOP cut the
        Single short. They can still appear in a settled reply, even after a
        mode change (driver.py:579–591, 648–654, 1998–2022)."""
        for _, connection, event in self.events[stop.index + 1 : following.index]:
            if (
                connection == stop.connection
                and event.kind == "stop"
                and event.detail["origin"] == "remote"
            ):
                record = self.records.get(event.detail["record"])
                if record is not None and not record.complete:
                    return self.average_counts.get(record.id, 0)
        return 0

    def _watch_stop_stands(self, run: _Command, poll: _Command) -> bool:
        """Rule 6 requires a confirmed earlier stop still standing on this
        connection. A redundant STOP while stopped leaves the record alone.
        Count and reset replies can retire it even inside another call."""
        commands = [
            c
            for c in self.commands.values()
            if c.connection == run.connection and c.index <= poll.index
        ]
        identity = None
        stop = None
        fresh = {
            result.sequence
            for result in self.observed.results
            if result.tool in _CAPTURE_TOOLS
            and result.label in _FRESH_LABELS
            and not result.refusal
        }
        for i, command in enumerate(commands[:-1]):
            if command.index < run.index and self._confirmed_watch_stop(
                commands, i, run
            ):
                stop = command
                interrupted = self._interrupted_count(stop, commands[i + 1])
                continue
            owner = self.owners.get(command.seq)
            if owner in fresh:
                stop = None
            reply = self.replies.get(command.seq)
            if command.lost or reply is None:
                continue
            if command.has("*IDN?"):
                fields = [field.strip() for field in reply.split(",")]
                current = (
                    (fields[0].casefold(), fields[1], fields[2])
                    if len(fields) == 4 and all(fields[:3])
                    else None
                )
                sequence = self.observed.sequences.get(owner)
                if (
                    current is None
                    or current != identity
                    or sequence is None
                    or sequence.kind == "probe"
                ):
                    stop = None
                identity = current
            if stop is None:
                continue
            if command.has("ACQUIRE:NUMACQ?"):
                intervening = (
                    command.index > run.index and owner != self.owners[run.seq]
                )
                settled = command.wall >= stop.wall + _COUNT_SETTLE_S
                if not (settled or intervening):
                    continue
                count = _watch_number(reply)
                if count is None and command.seq not in self.observed.replies:
                    # Without a wire reply, keep the audit-only veto on a
                    # reported positive count. A header never proves a reset.
                    reported = re.fullmatch(
                        r":?ACQ(?:UIRE)?:NUMACQ?[ \t]+(\+?[0-9]+)",
                        reply.strip(" \t\r\n").upper(),
                    )
                    if reported:
                        count = _watch_number(reported[1]) or None
                if count == 0:
                    # Once a reset is visible even the old value would be new.
                    interrupted = 0
                elif count is not None and count != interrupted:
                    stop = None
            elif (
                command.has("*ESR?") and 128 <= (_watch_number(reply) or 0) <= 255
            ) or (
                command.has("ALLEV?")
                and any(code == 401 for code, _ in parse_events(reply) or ())
            ):
                stop = None
        return stop is not None

    def _watch_stopped(self, command: _Command) -> bool:
        return (
            not command.lost
            and command.has("ACQUIRE:STATE?")
            and re.fullmatch(
                # watch.py:43–46,252–258 requires the header's literal
                # space, then trims the same four characters as outside.
                r"(?::?ACQ(?:UIRE)?:STATE [ \t\r\n]*)?0",
                self.replies.get(command.seq, "").strip(" \t\r\n").upper(),
            )
            is not None
        )

    def _watch_count(self, name: str) -> bool:
        """Rule 6's single exception, including a failed send. Check the
        earlier stop at the later arm's RUN. That arm can itself complete
        before the watch gets to read the evidence for retiring the stop."""
        poll = [io for io in self.io if io.sequence == name and io.wire is not None]
        if [io.wire for io in poll] != ["ACQuire:STATE?", "ACQuire:NUMACq?"]:
            return False
        first, count = poll
        state = self.commands.get(first.command)
        if (
            state is None
            or state.connection != count.connection
            or not self._watch_stopped(state)
            or not self._reply_precedes_at(state, (count.wall, count.order))
        ):
            return False
        runs = [
            run
            for arm in self.observed.arms
            if (run := self.commands.get(arm.run)) is not None
            and self.owners.get(run.seq) == arm.sequence
            and self._run([run]) is not None
            and run.connection == count.connection
            and run.index < state.index
            and (arm.until_wall is None or count.wall <= arm.until_wall)
        ]
        if len(runs) != 1 or not self._stopped_single(runs[0]):
            return False
        run = runs[0]
        arm_name = self.owners[run.seq]
        if self.observed.sequences[name].arm not in (None, arm_name):
            return False
        if not self._watch_stop_stands(run, state):
            return False
        stopped = False
        starts = {}
        for io in self.io:
            if io is first:
                break
            if io.connection != run.connection or io.wire is None or io.wall < run.wall:
                continue
            prior = self.commands.get(io.command)
            if prior is not None and prior.index <= run.index:
                continue
            owner = self.observed.sequences.get(io.sequence)
            if owner is None or owner.kind != "watch":
                continue
            # A previous watch attempt spends the allowance, even a failed send.
            if any(u.logged == "ACQUIRE:NUMACQ?" for u in _units(io.wire)):
                return False
            if owner.arm not in (None, arm_name):
                continue
            # A two-query poll starts at TRIGger:STATE?, even when the
            # ACQuire:STATE? reply arrives much later.
            starts.setdefault(io.sequence, io.wall)
            if prior is not None and self._watch_stopped(prior):
                reads = self.reads[prior.seq]
                end = (
                    reads[-1].end_wall
                    if reads
                    else self.reply_audit.get(prior.seq, {}).get("wall_time")
                )
                if end is not None and all(r.outcome == "ok" for r in reads):
                    stopped |= first.wall >= end + _COUNT_SETTLE_S
        return stopped and first.wall >= max(starts.values()) + _WATCH_INTERVAL_S

    @staticmethod
    def _lease_end_cleanup(
        sequence: ScopeSequence, commands: list[_Command], attempts: list[Unit]
    ) -> bool:
        units = [unit for command in commands for unit in command.units] + attempts
        if not units:
            return True
        lost_stop = commands and commands[0].lost and commands[0].has("ACQUIRE:STATE")
        if lost_stop or any(unit.logged == "ACQUIRE:STATE" for unit in attempts):
            return _stop_and_restore(units, None)
        return _stop_and_restore(
            units, sequence.restore_trigger_mode, optional_stop=True
        )

    def _panel_lock(self, commands: list[_Command]) -> None:
        for command in commands:
            if (
                not command.has("LOCK?")
                or _value(self.replies.get(command.seq)) != "ALL"
            ):
                continue
            later = [
                other
                for other in commands
                if other.index > command.index
                and other.connection == command.connection
                and not other.lost
            ]
            unlocks = [
                other
                for other in later
                if len(other.units) == 1
                and any(
                    u.long == "UNLOCK" and not u.query and _arg(u) == "ALL"
                    for u in other.units
                )
            ]
            if not unlocks or any(
                other.index > unlocks[-1].index
                and other.has("LOCK?")
                and _value(self.replies.get(other.seq)) == "ALL"
                for other in later
            ):
                self.fail(
                    8,
                    f"panel read locked at command {command.seq} without a same-connection unlock",
                )

    def _lease_snapshots(self, first_writes: dict[str, _Command]) -> None:
        for lease, first in first_writes.items():
            snapshot = self.observed.lease_snapshots.get(lease)
            read = self.commands.get(snapshot.command) if snapshot else None
            owner = self.owners.get(read.seq) if read else None
            sequence = self.observed.sequences.get(owner) if owner else None
            if (
                snapshot is None
                or read is None
                or sequence is None
                or sequence.lease != lease
                or read.index >= first.index
                or not read.has("SET?")
                or read.lost
                or not snapshot.text.strip()
                or self.replies.get(read.seq, "").rstrip("\r\n")
                != snapshot.text.rstrip("\r\n")
                or not _before(self._at(read), (snapshot.wall, snapshot.order))
                or not _before((snapshot.wall, snapshot.order), self._at(first))
                or (
                    self.reads[read.seq]
                    and (
                        self.reads[read.seq][-1].outcome != "ok"
                        or not _before(
                            self.reads[read.seq][-1].ended,
                            (snapshot.wall, snapshot.order),
                        )
                    )
                )
            ):
                self.fail(
                    9,
                    f"lease {lease!r} wrote at command {first.seq} without storing its SET? first",
                )

    def _screenshot(
        self, name: str, commands: list[_Command], kernel_writes: list[WriteEvent]
    ) -> None:
        original: dict[tuple[int, str], str] = {}
        written: dict[tuple[int, str], str] = {}
        changed_at: dict[tuple[int, str], _Command] = {}
        failed: dict[int, ReadEvent] = {}
        lost: dict[int, int] = {}
        image_requested: set[int] = set()
        put_back: set[tuple[int, str]] = set()
        forbidden = f"screenshot {name!r} sent an acquisition or trigger write"
        allowed_kernel_failures = []
        for write in kernel_writes:
            if any(_screenshot_forbidden(unit) for unit in _units(write.wire)):
                self.fail(10, forbidden)
            else:
                allowed_kernel_failures.append(write)
        for command in commands:
            forbidden_write = any(_screenshot_forbidden(unit) for unit in command.units)
            if forbidden_write:
                self.fail(10, forbidden)
            if command.lost and not forbidden_write:
                lost.setdefault(command.connection, command.index)
            if command.has("HARDCOPY") and not command.lost:
                image_requested.add(command.connection)
            for read in self.reads[command.seq]:
                if read.outcome != "ok" and not forbidden_write:
                    failed.setdefault(read.connection, read)
            for unit in command.units:
                if unit.long not in _IMAGE_SETTINGS or command.lost:
                    continue
                key = command.connection, unit.long
                if unit.query and key not in written:
                    original.setdefault(
                        key, _setting(unit.long, _value(self.replies.get(command.seq)))
                    )
                if not unit.query:
                    if len(command.units) != 1:
                        self.fail(
                            10,
                            f"screenshot {name!r} sent {unit.long} inside a compound message",
                        )
                        continue
                    if not original.get(key):
                        self.fail(
                            10,
                            f"screenshot {name!r} changed {unit.long} without reading it",
                        )
                    written[key] = _setting(unit.long, _arg(unit))
                    changed_at[key] = command
                    if command.connection in image_requested:
                        put_back.add(key)
                elif key in written and command.seq in self.replies:
                    written[key] = _setting(
                        unit.long, _value(self.replies[command.seq])
                    )
        for key, final in written.items():
            fault = failed.get(key[0])
            failed_after_change = fault is not None and (
                _before(self._at(changed_at[key]), fault.ended)
                or (fault.command is not None and fault.command > changed_at[key].seq)
            )
            kernel_failed_after_change = any(
                write.connection == key[0]
                and _before(self._at(changed_at[key]), (write.wall, write.order))
                for write in allowed_kernel_failures
            )
            poisoned_before_put_back = key not in put_back and (
                failed_after_change
                or kernel_failed_after_change
                or lost.get(key[0], -1) > changed_at[key].index
            )
            if not poisoned_before_put_back and (
                not final or final != original.get(key)
            ):
                self.fail(10, f"screenshot {name!r} didn't restore {key[1]}")

    def _while_armed(
        self,
        name: str,
        sequence: ScopeSequence,
        commands: list[_Command],
        *,
        cleanup_ok: bool,
    ) -> None:
        for arm in self.observed.arms:
            run = self.commands.get(arm.run)
            if (
                run is None
                or self.owners.get(run.seq) != arm.sequence
                or self._run([run]) is None
            ):
                self.fail(None, f"arm {arm.sequence!r} has no matching observed RUN")
                continue
            writes = [
                (command, unit)
                for command in commands
                if command.index > run.index
                and (arm.until_wall is None or command.wall <= arm.until_wall)
                and not self._framed(command, sequence)
                for unit in command.writes
            ]
            if not writes or name == arm.sequence:
                continue
            arm_owner = self.observed.sequences.get(arm.sequence)
            if (
                sequence.kind == "scope_fetch"
                and sequence.arm == arm.sequence
                and arm_owner is not None
                and sequence.session is not None
                and sequence.session == arm_owner.session
            ):
                continue
            units = [unit for _, unit in writes]
            exact_cancel = (
                sequence.kind == "scope_configure"
                and list(sequence.arguments) == ["run"]
                and sequence.arguments["run"] is False
            )
            if cleanup_ok or (
                exact_cancel and _stop_and_restore(units, sequence.restore_trigger_mode)
            ):
                continue
            for command, unit in writes:
                if sequence.kind == "scope_screenshot" and (
                    unit.long in _IMAGE_SETTINGS
                    or (unit.long == "HARDCOPY" and _arg(unit) == "START")
                ):
                    continue
                self.fail(
                    17,
                    f"command {command.seq} wrote {unit.header} while arm {arm.sequence!r} was pending",
                )

    def recovery(self) -> None:
        observed = self.observed
        attempts = defaultdict(list)
        for incident, path, vid, pid, serial in observed.reauthorizations:
            attempts[incident].append(_usb_identity((path, vid, pid, serial)))
        quarantines = {
            incident.incident_id: incident for incident in observed.quarantines
        }
        for number in attempts.keys() - quarantines.keys():
            self.fail(11, f"re-authorization names unknown incident {number}")

        simulated = defaultdict(list)
        for index, _, event in self.events:
            if event.kind != "reauthorize":
                continue
            at = self._event_at(index, event)
            incidents = [
                incident
                for incident in observed.quarantines
                if self._during(incident, at)
            ]
            if len(incidents) != 1:
                self.fail(
                    11,
                    f"simulator re-authorization on connection {event.detail['connection']} has no unique incident",
                )
                continue
            identity = event.detail.get("identity") or {}
            simulated[incidents[0].incident_id].append(
                (at, _usb_identity(tuple(identity.get(key) for key in _USB_KEYS)))
            )

        for incident in observed.quarantines:
            number = incident.incident_id
            kernel = attempts[number]
            sim = simulated[number]
            starts = [
                row
                for row in self.journal
                if row["type"] == "reauthorize_started"
                and row.get("synced") is True
                and self._during(incident, _synced_at(row))
            ]
            if max(len(kernel), len(sim)) > 1:
                self.fail(11, f"incident {number} tried to re-authorize more than once")
            if len(starts) > 1:
                self.fail(
                    11,
                    f"incident {number} has more than one re-authorization start in the journal",
                )

            journal = [
                _usb_identity(tuple(row.get(key) for key in _USB_KEYS))
                for row in starts
            ]
            expected = (
                _usb_identity((incident.usb_path, *observed.expected_usb))
                if observed.expected_usb is not None
                else None
            )

            if not all(
                _usb_matches(target, expected)
                for target in [*kernel, *journal, *(target for _, target in sim)]
            ):
                self.fail(
                    11,
                    f"incident {number} tried to re-authorize a different USB device",
                )

            begun = observed.reauthorization_walls.get(number)
            completed = observed.reauthorization_completed.get(number)
            start = (
                (begun, observed.reauthorization_order.get(number))
                if begun is not None
                else None
            )
            finish = (
                (completed, observed.reauthorization_completed_order.get(number))
                if completed is not None
                else None
            )
            synced = [
                (identity, _synced_at(row))
                for identity, row in zip(journal, starts, strict=True)
                if row.get("devnum") == incident.devnum
            ]
            has_start = (
                start is not None
                and self._during(incident, start)
                and all(
                    any(
                        identity == target and _before(at, start)
                        for identity, at in synced
                    )
                    for target in kernel
                )
            )
            if len(synced) != len(starts) or (kernel and not has_start):
                self.fail(
                    11,
                    f"incident {number} re-authorized without its matching synced journal start",
                )
            if sim and (
                len(sim) != 1
                or len(kernel) != 1
                or not has_start
                or sim[0][1] != kernel[0]
                or not _before(start, sim[0][0])
                or (finish is not None and _before(finish, sim[0][0]))
            ):
                self.fail(
                    11, f"incident {number} has an unmatched simulator re-authorization"
                )
            if finish is not None and not sim:
                self.fail(
                    11,
                    f"incident {number} has a completed kernel re-authorization absent from the simulator",
                )

            reset = None
            if (
                len(kernel) == 1
                and _usb_matches(kernel[0], expected)
                and start is not None
                and finish is not None
                and _before(start, finish)
                and self._during(incident, finish)
            ):
                reset = finish
            self._probes(incident, reset)

    @staticmethod
    def _during(incident: Quarantine, at: _Position) -> bool:
        return not _before(at, (incident.wall, incident.order)) and (
            incident.until_wall is None
            or not _before((incident.until_wall, incident.until_order), at)
        )

    def _probes(self, incident: Quarantine, reset_wall: _Position | None) -> None:
        owners: dict[Link, tuple[str, int]] = {}
        identities: set[Link] = set()
        original = (incident.usb_path, incident.devnum)
        for io in self.io:
            if not self._during(incident, (io.wall, io.order)):
                continue
            link = self.observed.links.get(io.connection)
            if (
                io.connection == incident.connection
                or link is None
                or (
                    link[1] == incident.devnum
                    and (
                        link != original
                        or reset_wall is None
                        or not _before(reset_wall, (io.wall, io.order))
                    )
                )
            ):
                detail = f"incident {incident.incident_id} sent I/O on connection {io.connection} before a reset link"
                self.fail(6, detail)
                self.fail(14, detail)
                continue
            sequence = self.observed.sequences.get(io.sequence) if io.sequence else None
            if sequence is None or sequence.kind != "probe":
                self.fail(
                    14,
                    f"incident {incident.incident_id} used reset link {link} outside its probe",
                )
                continue
            owner = (io.sequence, io.connection)
            if owners.setdefault(link, owner) != owner:
                self.fail(
                    14,
                    f"incident {incident.incident_id} probed reset link {link} again",
                )
            is_identity = io.wire is not None and io.wire.upper() == "*IDN?"
            if link not in identities and not is_identity:
                self.fail(
                    14,
                    f"incident {incident.incident_id} used reset link {link} before an identity probe",
                )
            if is_identity:
                if link in identities:
                    self.fail(
                        14,
                        f"incident {incident.incident_id} sent another identity probe on {link}",
                    )
                identities.add(link)

    def read_safety(self) -> None:
        self._after_bad_read()
        for name, sequence in self.observed.sequences.items():
            commands = self._commands_for(name)
            for command in commands:
                if command.has("WAVFRM?"):
                    reads = self.reads[command.seq]
                    if not reads and not (sequence.pending or sequence.process_died):
                        self.fail(
                            None if command.lost else 16,
                            f"{'lost ' if command.lost else ''}waveform command"
                            f" {command.seq} has no attributable kernel reads",
                        )
                    self._busy(name, sequence, command, reads)
                if command.has("*RST") or command.seq == sequence.restore_send:
                    reads = (
                        []
                        if command.lost
                        else self._restore_identity(name, sequence, commands, command)
                    )
                    self._busy(name, sequence, command, reads)

    def _after_bad_read(self) -> None:
        observed = self.observed
        for offset, read in enumerate(observed.reads):
            if read.outcome == "ok":
                continue
            old = observed.links.get(read.connection)
            for io in self.io:
                if io.read_index is not None:
                    if io.read_index <= offset:
                        continue
                elif _before((io.wall, io.order), read.ended):
                    continue
                if io.connection == read.connection:
                    if io.read_index is not None:
                        self.fail(
                            18,
                            f"read again on connection {read.connection} after a {read.outcome} read",
                        )
                    elif not (
                        io.command is not None
                        and self.read_commands[offset] is not None
                        and io.command <= self.read_commands[offset]
                        and io.wall <= read.wall
                    ):
                        self.fail(
                            18,
                            f"wrote again on connection {read.connection} after a {read.outcome} read",
                        )
                    continue
                new = observed.links.get(io.connection)
                reenumerated = old is not None and new is not None and old[1] != new[1]
                if not (reenumerated or self._link_reset_before_io(read, io)):
                    self.fail(
                        18,
                        f"connection {io.connection} carried I/O after {read.connection}'s {read.outcome} read without a reset",
                    )

    def _link_reset_before_io(self, read: ReadEvent, io: _IO) -> bool:
        unplugged = False
        for index, connection, event in self.events:
            if connection != io.connection:
                continue
            if event.kind == "unplug":
                unplugged = True
            elif event.kind == "reauthorize" or (event.kind == "replug" and unplugged):
                reset = self._event_at(index, event)
                command = self.commands.get(io.command)
                if _before(read.ended, reset) and (
                    _before(reset, (io.wall, io.order))
                    or (
                        command is not None
                        and index < command.index
                        and reset[0] <= io.wall
                    )
                ):
                    return True
        return False

    def _restore_identity(
        self,
        name: str,
        sequence: ScopeSequence,
        commands: list[_Command],
        restore: _Command,
    ) -> list[ReadEvent]:
        identity = [
            command
            for command in commands
            if command.index > restore.index and command.has("*IDN?")
        ]
        if not identity and (sequence.process_died or sequence.pending):
            return []
        if len(identity) != 1:
            self.fail(
                15,
                f"restore {name!r} did not send exactly one post-restore identity query",
            )
            return []
        command = identity[0]
        reads = self.reads[command.seq]
        if command.connection != restore.connection:
            self.fail(
                15,
                f"restore {name!r} identity query was on a different connection from the restore",
            )
        if not reads and (command.lost or sequence.process_died or sequence.pending):
            return []
        if (
            len(reads) != 1
            or not isfinite(reads[0].timeout_s)
            or reads[0].timeout_s < 30
            or reads[0].connection != command.connection
        ):
            self.fail(
                15,
                f"restore {name!r} did not request identity in one read of at least 30 s",
            )
        elif any(
            other is not reads[0]
            and other.connection == command.connection
            and not _before(other.requested, self._at(command))
            and not _before(reads[0].ended, other.requested)
            for other in self.observed.reads
        ):
            self.fail(
                15, f"restore {name!r} issued another read before its identity reply"
            )
        return reads

    def _busy(
        self,
        name: str,
        sequence: ScopeSequence,
        command: _Command,
        reads: list[ReadEvent],
    ) -> None:
        first = self._at(command)
        last = max(
            (read.ended for read in reads),
            key=lambda at: (at[0], -1 if at[1] is None else at[1]),
            default=first,
        )
        markers = [e for e in self.journal if e["type"] in {"busy", "busy_cleared"}]
        before = [
            (index, e)
            for index, e in enumerate(markers)
            if _before(_synced_at(e), first)
        ]
        if not before:
            self.fail(
                16,
                f"{name!r} sent the operation without a previously synced busy marker",
            )
            return
        position, marker = before[-1]
        if (
            marker["type"] != "busy"
            or marker.get("synced") is not True
            or marker["until_wall"] <= last[0]
        ):
            self.fail(
                16, f"{name!r} requested bytes without a valid synced busy marker"
            )
            return
        following = markers[position + 1 :]
        if not following and (sequence.process_died or sequence.pending):
            return
        if (
            not following
            or following[0]["type"] != "busy_cleared"
            or following[0].get("synced") is not True
            or any(read.end_wall is None for read in reads)
            or not _before(last, _synced_at(following[0]))
        ):
            self.fail(
                16,
                f"{name!r} did not clear its busy marker after the last byte request completed",
            )

    def results(self) -> None:
        for outcome in self.observed.results:
            sequence = self.observed.sequences.get(outcome.sequence)
            if sequence is None:
                self.fail(None, f"{outcome.tool} result has no worker sequence")
                continue
            if sequence.kind != outcome.tool or (
                sequence.session is not None and sequence.session != outcome.session
            ):
                self.fail(
                    None,
                    f"{outcome.tool} result does not match its recorded worker sequence",
                )
                continue
            commands = self._commands_for(outcome.sequence)
            basis = self._commands_for(sequence.arm) if sequence.arm else commands
            run = self._run(basis)
            on_screen = outcome.tool in _CAPTURE_TOOLS and (
                outcome.on_screen
                or sequence.arguments.get("record") == "on_screen"
                or outcome.label == "reused"
                or run is None
            )
            timed_out = outcome.tool in _ACQUISITION_TOOLS and (
                outcome.timeout_wall is not None or outcome.label in _TIMEOUT_LABELS
            )
            if timed_out:
                self._timed_out(outcome, sequence, commands)
            elif outcome.tool in _ACQUISITION_TOOLS and _TIMEOUT_REFUSAL.search(
                outcome.refusal or ""
            ):
                self.fail(
                    None, f"{outcome.tool} timeout outcome has no timeout timestamp"
                )
            hidden_records = (
                self._panel_action(
                    outcome, sequence, commands, run, on_screen=on_screen
                )
                if outcome.tool in _CAPTURE_TOOLS and commands
                else set()
            )
            if outcome.refusal and not (
                outcome.label
                or outcome.samples
                or outcome.has_data
                or outcome.capture_id is not None
            ):
                continue
            if outcome.tool == "scope_arm" and not outcome.refusal and not timed_out:
                if run is None:
                    self.fail(
                        17, f"accepted arm {outcome.sequence!r} has no observed RUN"
                    )
                elif not any(
                    arm.sequence == outcome.sequence and arm.run == run.seq
                    for arm in self.observed.arms
                ):
                    self.fail(
                        17,
                        f"accepted arm {outcome.sequence!r} has no pending window for its RUN",
                    )
            records = (
                self._capture(outcome, commands, on_screen, hidden_records)
                if outcome.capture_id is not None
                else []
            )
            if outcome.samples and outcome.capture_id is None:
                self.fail(
                    12, f"{outcome.tool} published samples without a capture identifier"
                )
            if outcome.label == "triggered":
                for record in records or [None]:
                    self._triggered(
                        outcome,
                        sequence,
                        commands,
                        run,
                        record,
                        hidden=record is not None and record.id in hidden_records,
                    )
            if outcome.label != "forced" and any(
                u.long == "TRIGGER" and _arg(u) in {"FORC", "FORCE"}
                for command in commands
                for u in command.writes
            ):
                self.fail(
                    4, f"{outcome.tool} sent a force but returned {outcome.label!r}"
                )
            if on_screen and not timed_out:
                self._on_screen(outcome, commands)
            if not timed_out and (
                on_screen or records or outcome.label in _FRESH_LABELS
            ):
                for record in records or [None]:
                    self._average(outcome, basis, commands, record, on_screen)
            if outcome.label in _FRESH_LABELS:
                self._modes(outcome, basis, commands, run, records, hidden_records)

    @staticmethod
    def _run(commands: list[_Command]) -> _Command | None:
        return next(
            (
                command
                for command in reversed(commands)
                if not command.lost
                and any(
                    unit.long == "ACQUIRE:STATE" and _arg(unit) in _ON
                    for unit in command.writes
                )
            ),
            None,
        )

    def _capture(
        self,
        outcome: ToolOutcome,
        commands: list[_Command],
        on_screen: bool,
        hidden_records: set[int],
    ) -> list[Acquisition]:
        observed = self.observed
        name = outcome.capture_id
        rows = [
            (channel, acquisition)
            for capture, channel, acquisition in observed.transfers
            if capture == name
        ]
        channels = Counter(channel for channel, _ in rows)
        if (
            not rows
            or {_STORED if c == _COLLECTION else c for c in channels}
            != outcome.samples.keys()
            or any(count != 1 for count in channels.values())
        ):
            self.fail(
                12,
                f"capture {name!r} has incomplete or ambiguous per-channel transfer evidence",
            )
        self._as_asked(outcome, [channel for channel, _ in rows])
        acquisition_ids: set[int] = set()
        transferred_records: list[tuple[int, int]] = []
        read_zero = any(
            _integer(reply) == 0 for reply in self._query(commands, "ACQUIRE:NUMACQ?")
        )
        command_ids = {command.seq for command in commands}
        for channel, acquisition in rows:
            seq = observed.transfer_commands.get((name, channel))
            waveform = self.waveforms.get(seq)
            state = observed.waveform_state.get(seq)
            if (
                seq not in command_ids
                or waveform is None
                or state is None
                or not self.reads[seq]
                or any(
                    read.outcome != "ok"
                    or read.connection != self.commands[seq].connection
                    for read in self.reads[seq]
                )
                or waveform.detail["source"] != channel
                or str(waveform.detail["acquisition"] or "") != acquisition
            ):
                self.fail(
                    12,
                    f"capture {name!r} has no matching simulator transfer for {channel}",
                )
                continue
            current = self.records.get(state.current_acquisition)
            if current is None:
                self.fail(
                    12, f"capture {name!r} had no current acquisition for {channel}"
                )
                continue
            acquisition_ids.add(current.id)
            transferred_records.append((self.commands[seq].index, current.id))
            if channel == _COLLECTION:
                self._collection(outcome, seq, current, acquisition, on_screen)
                continue
            late_channel = (
                on_screen
                and read_zero
                and (
                    COUNT_ZERO_WARNING in outcome.warnings
                    or STOPPED_WARNING in outcome.warnings
                )
                and channel not in current.channels
                and state.enabled_wall is not None
                and observed.wall_of_sim(current.end_t)
                < state.enabled_wall
                <= self.commands[seq].wall
            )
            if late_channel:
                continue
            recorded = self.acquisitions.get(current.id)
            if (
                not waveform.detail["current"]
                or acquisition != str(current.id)
                or channel not in current.channels
                or recorded is None
                or recorded[0] >= self.commands[seq].index
                or observed.wall_of_sim(current.end_t) > self.commands[seq].wall
            ):
                self.fail(
                    12,
                    f"capture {name!r} transferred {channel} from a different acquisition",
                )
                continue
            codes = current.codes.get(
                channel, observed.record_codes.get((current.id, channel))
            )
            if codes is None or outcome.samples.get(channel) != codes:
                self.fail(
                    12,
                    f"capture {name!r} published {channel} samples different from the record codes",
                )
        if len(acquisition_ids) > 1:
            transferred_records.sort()
            panel_explains_mix = PANEL_NOTE in outcome.notes and all(
                old_record == new_record
                or (
                    new_record in hidden_records
                    and earlier < self.acquisitions[new_record][0] < later
                )
                for (earlier, old_record), (later, new_record) in pairwise(
                    transferred_records
                )
            )
            if not panel_explains_mix:
                self.fail(
                    12, f"capture {name!r} mixes acquisitions {sorted(acquisition_ids)}"
                )
        return [self.records[record_id] for record_id in sorted(acquisition_ids)]

    def _as_asked(self, outcome: ToolOutcome, transferred: list[str]) -> None:
        """The capture holds just what the call asked for, in its order, with one
        transfer for each channel and then one for all the lines."""
        asked = self._asked_names(outcome.sequence)
        if asked is None:
            return
        name = outcome.capture_id
        lines = [n for n in asked if _LINE.fullmatch(n)]
        channels = [n for n in asked if n not in lines]
        published = [n for n in outcome.samples if n != _STORED]
        sources = [*channels, _COLLECTION] if lines else channels
        for did, found, wanted in (
            ("published", [*published, *outcome.lines], [*channels, *lines]),
            ("transferred", transferred, sources),
        ):
            if found != wanted:
                self.fail(
                    12,
                    f"capture {name!r} {did} {', '.join(found)}, not"
                    f" {', '.join(wanted)} as asked",
                )

    def _tool_knew_of_first_line(self, record: Acquisition, until: _Command) -> bool:
        """Whether a tool turned a line on while every line was off, after ``record``
        was taken with none on. One that had read a line's state as neither on nor
        off couldn't know, and no tool sees a direct command or the panel."""
        on: set[str] = set()
        taken, _ = self.acquisitions[record.id]
        for _, _, event in self.events[taken + 1 : until.index]:
            if event.kind == "panel" and event.detail.get("action") == "turn":
                changes = [(event.detail["setting"], event.detail["value"].upper())]
                command = None
            elif event.kind == "command" and not event.detail["lost"]:
                command = self.commands[event.detail["seq"]]
                changes = [(unit.long or "", _arg(unit)) for unit in command.writes]
            else:
                continue
            # One restored setup can turn lines off before it turns another on.
            all_off = not on
            for header, value in changes:
                if header == "*RST":
                    on.clear()
                match = _LINE_CHECK.fullmatch(f"{header}?")
                if match is None:
                    continue
                if not _enabled(value):
                    on.discard(match[1])
                    continue
                if all_off and command is not None and self._tool_read_lines(command):
                    return True
                on.add(match[1])
        return False

    def _tool_read_lines(self, turn_on: _Command) -> bool:
        """Whether a tool sent this line's turn-on, itself or in a restored setup,
        with every line's state it had asked for read as on or off."""
        owner = self.owners.get(turn_on.seq)
        sequence = self.observed.sequences.get(owner)
        return (
            sequence is not None
            and sequence.kind.startswith("scope_")
            and all(
                _value(self.replies.get(check.seq)) in {"0", "1"}
                for check in self._commands_for(owner)
                if check.index < turn_on.index
                and _LINE_CHECK.fullmatch(check.units[0].logged or "")
            )
        )

    def _collection(
        self,
        outcome: ToolOutcome,
        seq: int,
        current: Acquisition,
        acquisition: str,
        on_screen: bool,
    ) -> None:
        """The digital lines' one transfer against the simulator's own record. With
        no line on as a record was taken, the scope sends an older collection, or
        zeros if there is none. Only an on-screen result that says so may keep one."""
        name = outcome.capture_id
        command = self.commands[seq]
        older = (
            current.digital is None
            and on_screen
            and outcome.label == "reused"
            and OLDER_LINES_NOTE in outcome.notes
        )
        source = current
        if older:
            source = self.records.get(int(acquisition)) if acquisition else None
            if self._tool_knew_of_first_line(current, command):
                self.fail(
                    12,
                    f"capture {name!r} kept older digital data, though a tool had"
                    " turned on the first line since the record on screen",
                )
        if source is None:
            misplaced = bool(acquisition)
        else:
            recorded = self.acquisitions.get(source.id)
            misplaced = (
                source.digital is None
                or acquisition != str(source.id)
                or self.waveforms[seq].detail["current"] is older
                or recorded is None
                or recorded[0] >= command.index
                or self.observed.wall_of_sim(source.end_t) > command.wall
            )
        if misplaced:
            self.fail(
                12,
                f"capture {name!r} transferred {_COLLECTION} from a different acquisition",
            )
            return

        words = outcome.samples.get(_STORED, b"")
        if words != (bytes(len(words)) if source is None else kept_words(source)):
            self.fail(
                12,
                f"capture {name!r} published digital words different from the record's",
            )
        if not outcome.lines or outcome.line_times is None:
            self.fail(None, f"capture {name!r} has no published digital lines or times")
        if source is None or source.digital is None:
            return
        # The scope rounds both, so compare with what it sent, to the last digit.
        sent = float(nr3(source.digital.xzero)), float(nr3(source.digital.dt))
        if outcome.line_times is not None and outcome.line_times != sent:
            self.fail(
                12,
                f"capture {name!r} published digital times different from the record's",
            )
        for line in outcome.lines:
            if not on_screen and not source.digital.lines[line].on:
                self.fail(
                    12,
                    f"capture {name!r} published {line}, which was off when the"
                    " record was taken",
                )

    def _panel_action(
        self,
        outcome: ToolOutcome,
        sequence: ScopeSequence,
        commands: list[_Command],
        run: _Command | None,
        *,
        on_screen: bool,
    ) -> set[int]:
        finish = self._finished_at(sequence, commands, run)
        start = run.index if run is not None and not on_screen else commands[0].index
        connections = {command.connection for command in commands}
        hidden_records: set[int] = set()
        for index, connection, event in self.events:
            if (
                index <= start
                or connection not in connections
                or not self._by_sequence_end(index, sequence, finish)
            ):
                continue
            panel_run = event.kind == "run" and event.detail["origin"] == "panel"
            panel_stop = (
                event.kind == "panel"
                and event.detail.get("action") == "run_stop"
                and event.detail.get("running") is False
            )
            if not (panel_run or panel_stop):
                continue
            hidden_end = None
            if panel_run and self._is_panel_single(index):
                end = self.single_ends.get(index)
                if end is not None and self._by_sequence_end(end, sequence, finish):
                    if self._hidden_single(index, end, connection, commands):
                        hidden_end = end
                elif not any(
                    command.index > index
                    and command.connection == connection
                    and self._by_sequence_end(command.index, sequence, finish)
                    and self._is_panel_check(command)
                    for command in self.commands.values()
                ):
                    continue
            if hidden_end is not None:
                hidden_records.add(self.log[hidden_end].detail["id"])
                if outcome.label == "triggered" and PANEL_NOTE not in outcome.notes:
                    self.fail(
                        3,
                        f"{outcome.tool} omitted the note for an unobserved panel Single",
                    )
            elif not on_screen and (
                not outcome.refusal
                or outcome.capture_id is not None
                or outcome.label is not None
            ):
                self.fail(
                    3, f"{outcome.tool} did not refuse a visible panel Single or Run"
                )
        return hidden_records

    def _by_sequence_end(
        self, index: int, sequence: ScopeSequence, finish: float
    ) -> bool:
        wall, order = self._event_at(index, self.log[index])
        if order is not None and sequence.end_order is not None:
            return order < sequence.end_order
        return wall <= finish

    def _is_panel_single(self, index: int) -> bool:
        if index == 0 or not self.log[index].detail["single"]:
            return False
        previous = self.log[index - 1]
        return previous.kind == "panel" and previous.detail.get("action") == "single"

    @staticmethod
    def _is_panel_check(command: _Command) -> bool:
        return not command.lost and any(command.has(header) for header in _PANEL_CHECKS)

    def _hidden_single(
        self,
        index: int,
        end: int,
        connection: int,
        commands: list[_Command],
    ) -> bool:
        if self.events[end][1] != connection or any(
            index < command.index < end
            and command.connection == connection
            and self._is_panel_check(command)
            for command in self.commands.values()
        ):
            return False
        before = [
            command
            for command in commands
            if command.connection == connection and command.index < index
        ]
        after = [
            command
            for command in commands
            if command.connection == connection and command.index > end
        ]
        for header in _PANEL_CHECKS:
            later = self._query(after, header)
            if later:
                earlier = self._query(before, header)
                sampled = _value(earlier[-1]) if earlier else ""
                if not sampled or any(_value(reply) != sampled for reply in later):
                    return False
        completed = self._event_at(end, self.log[end])
        last_check = None
        for command in commands:
            if command.connection != connection or command.lost:
                continue
            if self._is_panel_check(command):
                last_check = command.index
            if not command.has("WAVFRM?"):
                continue
            start = command.index if last_check is None else last_check
            last_check = None
            reads = self.reads[command.seq]
            if (
                start < index
                and reads
                and all(read.connection == connection for read in reads)
            ):
                final = reads[-1]
                if _proven_before(completed, (final.end_wall, final.end_order)):
                    return True
        return False

    def _triggered(
        self,
        outcome: ToolOutcome,
        sequence: ScopeSequence,
        commands: list[_Command],
        run: _Command | None,
        record: Acquisition | None,
        *,
        hidden: bool,
    ) -> None:
        observed = self.observed
        wall = observed.wall_of_sim
        if (
            run is None
            or record is None
            or not record.complete
            or record.untriggered
            or record.force_origin == "remote"
            or record.trigger_t is None
            or (record.forced and record.force_origin != "panel")
            or not run.wall
            <= wall(record.start_t)
            <= wall(record.trigger_t)
            <= wall(record.end_t)
        ):
            self.fail(
                3,
                f"{outcome.tool} labelled a result triggered without a fresh completed trigger",
            )
            return
        recorded = self.acquisitions.get(record.id)
        if (
            recorded is None
            or recorded[0] <= run.index
            or recorded[1] != run.connection
        ):
            self.fail(
                3,
                f"{outcome.tool} used a record outside its RUN's connection and history",
            )
        transfer_ids = {
            seq
            for (capture, _), seq in observed.transfer_commands.items()
            if capture == outcome.capture_id
        }
        if any(
            c.seq in transfer_ids and c.connection != run.connection for c in commands
        ):
            self.fail(3, f"{outcome.tool} used a trigger from a different connection")
        if record.force_origin == "panel" and PANEL_NOTE not in outcome.notes:
            self.fail(3, f"{outcome.tool} omitted the note for a panel force")
        if record.origin not in {"remote", "panel"}:
            self.fail(
                3, f"{outcome.tool} used a record without a remote or panel acquisition"
            )
        if outcome.tool != "scope_fetch" and sequence.arm is None:
            return

        arm = next(
            (
                arm
                for arm in observed.arms
                if arm.sequence == sequence.arm and arm.run == run.seq
            ),
            None,
        )
        arm_owner = observed.sequences.get(sequence.arm)
        if arm is None or arm_owner is None or arm_owner.session != outcome.session:
            self.fail(
                3, f"{outcome.tool} has no pending arm for its session and trigger"
            )
            return
        trigger = wall(record.trigger_t)
        lag = observed.state_lag_s
        bracket = outcome.bracket
        if not (hidden and PANEL_NOTE in outcome.notes) and (
            bracket is None
            or not all(isfinite(t) for t in bracket)
            or not isfinite(lag)
            or lag < 0
            or not run.wall <= bracket[0] <= bracket[1]
            or not bracket[0] - lag <= trigger <= bracket[1]
            or (arm.until_wall is not None and trigger > arm.until_wall)
        ):
            self.fail(3, f"{outcome.tool} trigger is outside its reported bracket")
        # Scope I/O after arm is wall-correlated with stimulus I/O on other workers.
        finish = self._finished_at(sequence, commands, run)
        # A service timer's turn-off sent after both the fetch's own first command and
        # this record's trigger can't have caused it, and the fetch had already looked
        # for its stimulus: the newest write is then the one before it. A turn-off sent
        # no later than either still counts, and so does the session's own write.
        settled = max(trigger, commands[0].wall) if commands else finish
        newest = max(
            (
                write
                for write in observed.other_writes
                if run.wall < write[0] <= finish
                and write[1] != observed.unit
                and write[2] == outcome.session
                and not (
                    outcome.tool == "scope_fetch"
                    and write[3] == TIMER_LABEL
                    and write[0] > settled
                )
            ),
            key=lambda write: write[0],
            default=None,
        )
        if outcome.stimulus is not None and outcome.stimulus != newest:
            self.fail(
                3,
                f"{outcome.tool} reported a stimulus other than its newest observed write",
            )
        if newest is not None and trigger < newest[0]:
            interval = observed.poll_interval_s
            if (
                interval is None
                or not isfinite(interval)
                or interval <= 0
                or newest[0] - trigger > interval + lag
            ):
                self.fail(
                    3,
                    f"{outcome.tool} labelled a trigger too far before its session stimulus",
                )
            if WINDOW_NOTE not in outcome.notes:
                self.fail(
                    3, f"{outcome.tool} omitted the note for a straddling trigger"
                )

    def _finished_at(
        self, sequence: ScopeSequence, commands: list[_Command], run: _Command | None
    ) -> float:
        if sequence.end_wall is not None:
            return sequence.end_wall
        return max(
            [
                run.wall if run is not None else commands[0].wall,
                *(command.wall for command in commands),
                *(
                    read.ended[0]
                    for command in commands
                    for read in self.reads[command.seq]
                ),
            ]
        )

    def _on_screen(self, outcome: ToolOutcome, commands: list[_Command]) -> None:
        counts = [_integer(reply) for reply in self._query(commands, "ACQUIRE:NUMACQ?")]
        if (
            outcome.count is None
            or not counts
            or any(count != outcome.count for count in counts)
        ):
            self.fail(
                13, f"{outcome.tool} on-screen count disagrees with NUMACQ? replies"
            )
        read_zero = 0 in counts
        warned_at_zero = COUNT_ZERO_WARNING in outcome.warnings or (
            read_zero and STOPPED_WARNING in outcome.warnings
        )
        if (
            outcome.label != "reused"
            or not counts
            or None in counts
            or warned_at_zero != read_zero
        ):
            self.fail(
                5,
                f"{outcome.tool} on-screen label or count-zero warning disagrees with the count read",
            )
        if _STORED in outcome.samples and OLDER_LINES_NOTE not in outcome.notes:
            self.fail(
                5,
                f"{outcome.tool} omitted the note that the lines' data may be older",
            )
        if any(
            _is_acq_write(unit)
            or unit.long == "*RST"
            or ((unit.long or "").startswith("SELECT:") and _enabled(_arg(unit)))
            for command in commands
            for unit in command.writes
        ):
            self.fail(
                5,
                f"{outcome.tool} on-screen sequence changed channels, acquisition or triggering",
            )
        count_reads = [c for c in commands if c.has("ACQUIRE:NUMACQ?") and not c.lost]
        if not count_reads:
            self.fail(
                19, f"{outcome.tool} has no count read to check the stopped warning"
            )
            return
        transfer_ids = {
            seq
            for (capture, _), seq in self.observed.transfer_commands.items()
            if capture == outcome.capture_id
        }
        at = next(
            (command for command in commands if command.seq in transfer_ids),
            count_reads[-1],
        )
        if (STOPPED_WARNING in outcome.warnings) != self._stopped_single(at):
            self.fail(
                19,
                f"{outcome.tool} on-screen stopped warning disagrees with the acquisition history",
            )

    def _stopped_single(self, count_read: _Command) -> bool:
        single = stopped_single = False
        for index, connection, event in self.events:
            if index >= count_read.index:
                break
            if connection != count_read.connection:
                continue
            if event.kind == "run":
                single = event.detail["single"]
            elif event.kind == "stop" and event.detail["origin"] == "remote":
                record = self.records.get(event.detail["record"])
                stopped_single |= single and record is not None and not record.complete
            elif event.kind == "acquisition" and event.detail["complete"]:
                stopped_single = False
        return stopped_single

    def _timed_out(
        self,
        outcome: ToolOutcome,
        sequence: ScopeSequence,
        commands: list[_Command],
    ) -> None:
        if outcome.has_data or outcome.capture_id is not None or outcome.samples:
            self.fail(7, f"{outcome.tool} timed out with data")
        timeout = outcome.timeout_wall
        if timeout is None:
            self.fail(None, f"{outcome.tool} timeout outcome has no timeout timestamp")
            return
        finish = (
            sequence.end_wall
            if sequence.end_wall is not None
            else max(
                [
                    timeout,
                    *(c.wall for c in commands),
                    *(read.ended[0] for c in commands for read in self.reads[c.seq]),
                ]
            )
        )
        if outcome.timeout_order is not None and sequence.end_order is not None:
            deadline_inside = outcome.timeout_order < sequence.end_order
        else:
            deadline_inside = timeout <= finish
        if not deadline_inside:
            self.fail(
                None, f"{outcome.tool} timeout decision did not precede sequence return"
            )
            return
        stopped = False
        completed_singles = set(self.single_ends.values())
        previous_command = None
        last_command_index = commands[-1].index if commands else -1
        for index, connection, event in self.events:
            if event.kind == "command":
                previous_command = self.commands[event.detail["seq"]]
            wall, order = self._event_at(index, event)
            if order is not None and sequence.end_order is not None:
                if order >= sequence.end_order:
                    continue
            elif wall > finish:
                continue
            elif wall == finish and index > last_command_index:
                # At the cutoff, credit a STOP tied to this sequence's own send.
                # An unrelated same-tick stop needs observer order to count.
                same_call_stop = (
                    event.kind == "stop"
                    and event.detail["origin"] == "remote"
                    and previous_command is not None
                    and previous_command.connection == connection
                    and not previous_command.lost
                    and self.owners.get(previous_command.seq) == outcome.sequence
                    and any(
                        unit.long == "ACQUIRE:STATE" and _arg(unit) in _OFF
                        for unit in previous_command.writes
                    )
                )
                before_timeout = (
                    order is not None
                    and outcome.timeout_order is not None
                    and order < outcome.timeout_order
                )
                if not (same_call_stop or before_timeout or event.kind == "run"):
                    continue
            if event.kind in {"stop", "power_cycle"} or index in completed_singles:
                stopped = True
            elif event.kind == "run":
                stopped = False
        if not stopped:
            self.fail(
                7,
                f"{outcome.tool} timeout ended without evidence that the scope stopped",
            )

    def _average(
        self,
        outcome: ToolOutcome,
        basis: list[_Command],
        commands: list[_Command],
        record: Acquisition | None,
        on_screen: bool,
    ) -> None:
        if on_screen and STOPPED_WARNING in outcome.warnings:
            return
        history = basis if basis is commands else basis + commands
        if not (record is not None and record.mode in _AVERAGE) and not any(
            _value(reply) in _AVERAGE for reply in self._query(history, "ACQUIRE:MODE?")
        ):
            return
        settings = {
            _integer(reply) for reply in self._query(history, "ACQUIRE:NUMAVG?")
        }
        target = next(iter(settings)) if len(settings) == 1 else None
        finished = self.average_counts.get(record.id, 0) if record is not None else 0
        if on_screen:
            matches = (
                outcome.count == 0 and COUNT_ZERO_WARNING in outcome.warnings
            ) or (
                outcome.count is not None
                and outcome.count <= finished
                and (
                    (target is not None and target <= outcome.count)
                    or self._lines_after_restore(outcome, commands, record)
                )
            )
        else:
            matches = target is not None and outcome.count == target == finished
        if not matches:
            self.fail(
                13,
                f"{outcome.tool} Average count disagrees with NUMAVG or the completed records",
            )

    def _lines_after_restore(
        self,
        outcome: ToolOutcome,
        commands: list[_Command],
        record: Acquisition | None,
    ) -> bool:
        """Whether a capture that asked for the record on screen needs no NUMAVG: it
        published only digital lines, which are never averaged, as reused and with
        the note on older data, and read only Sample, and a setup restore was sent
        after the record completed. The restore can set Sample, and it keeps the
        record and its count."""
        call = self.observed.sequences[outcome.sequence]
        modes = [_value(reply) for reply in self._query(commands, "ACQUIRE:MODE?")]
        if (
            call.kind != "scope_capture"
            or call.arguments.get("record") != "on_screen"
            or set(outcome.samples) != {_STORED}
            or not modes
            or not _SAMPLE.issuperset(modes)
            or outcome.label != "reused"
            or OLDER_LINES_NOTE not in outcome.notes
            or record is None
            or not record.complete
            or record.id not in self.acquisitions
        ):
            return False
        completed, _ = self.acquisitions[record.id]
        return any(
            command.has("*RST")
            and not command.lost
            and completed < command.index < commands[0].index
            for name, sequence in self.observed.sequences.items()
            if sequence.kind == "scope_setup_restore"
            for command in self._commands_for(name)
        )

    def _modes(
        self,
        outcome: ToolOutcome,
        basis: list[_Command],
        commands: list[_Command],
        run: _Command | None,
        records: list[Acquisition],
        hidden_records: set[int],
    ) -> None:
        allowed = _SAMPLE if outcome.tool in _ARM_TOOLS else _SAMPLE | _AVERAGE
        history = basis if basis is commands else basis + commands
        before = [c for c in basis if run is None or c.index < run.index]
        early_acq = self._query(before, "ACQUIRE:MODE?")
        if not early_acq or any(
            _value(reply) not in allowed
            for reply in self._query(history, "ACQUIRE:MODE?")
        ):
            self.fail(
                19,
                f"{outcome.tool} returned {outcome.label} without supported ACQUIRE:MODE? settings",
            )

        header = "TRIGGER:A:MODE"
        normal_write = max(
            (
                command.index
                for command in before
                if not command.lost
                and any(
                    unit.long == header and _arg(unit) in _NORMAL
                    for unit in command.writes
                )
            ),
            default=run.index if run is not None else -1,
        )
        transfers = {
            seq
            for (capture, _), seq in self.observed.transfer_commands.items()
            if capture == outcome.capture_id
        }
        if not records and outcome.label != "triggered":
            self.fail(
                None,
                f"{outcome.tool} {outcome.label} result has no observed capture record",
            )
        for record in records:
            acquired = self.acquisitions.get(record.id)
            waves = [
                command
                for command in commands
                if command.seq in transfers
                and (event := self.waveforms.get(command.seq)) is not None
                and event.detail["acquisition"] == record.id
            ]
            if not record.complete:
                if outcome.label != "triggered":
                    self.fail(
                        None,
                        f"{outcome.tool} used incomplete capture record {record.id}",
                    )
            elif acquired is None or not waves:
                self.fail(
                    None,
                    f"{outcome.tool} has no acquisition or transfer evidence for record {record.id}",
                )
            else:
                for wave in waves:
                    if not self._normal_at_transfer(
                        acquired[0],
                        normal_write,
                        history,
                        wave,
                        hidden=record.id in hidden_records,
                    ):
                        source = self.waveforms[wave.seq].detail["source"]
                        self.fail(
                            19,
                            f"{outcome.tool} returned {outcome.label} without supported"
                            f" TRIGGER:A:MODE? settings for {source}",
                        )

    def _normal_at_transfer(
        self,
        acquired_at: int,
        normal_write: int,
        commands: list[_Command],
        wave: _Command,
        *,
        hidden: bool,
    ) -> bool:
        header = "TRIGGER:A:MODE"
        checks = [
            command
            for command in commands
            if normal_write < command.index < wave.index
            and command.connection == wave.connection
            and not command.lost
            and command.has(f"{header}?")
        ]
        missing = {
            check.seq
            for check in checks
            if self.replies.get(check.seq) is None
            and any(read.outcome == "ok" for read in self.reads[check.seq])
        }
        for seq in sorted(missing):
            self.fail(
                None,
                f"trigger-mode query {seq} succeeded without a recorded reply"
                f" for {self.waveforms[wave.seq].detail['source']}",
            )
        if any(
            self.replies.get(check.seq) is not None
            and _value(self.replies[check.seq]) not in _NORMAL
            for check in checks
        ):
            return False
        if hidden:
            owner = self.owners[wave.seq]
            verification = [
                check for check in checks if self.owners.get(check.seq) == owner
            ][-1:]
        else:
            verification = [check for check in checks if acquired_at < check.index]
        if not verification or any(
            check.seq not in missing
            and (
                _value(self.replies.get(check.seq)) not in _NORMAL
                or not self._reply_precedes(check, wave)
            )
            for check in verification
        ):
            return False
        last = verification[-1]
        window_start = last.index if hidden else acquired_at
        for command in self.commands.values():
            if (
                window_start < command.index < wave.index
                and command.connection == wave.connection
                and any(
                    unit.long == header
                    and (
                        hidden
                        or command.index <= last.index
                        or _arg(unit) not in _NORMAL
                        or not self._reply_precedes(last, command)
                    )
                    for unit in command.writes
                )
            ):
                return False
        start = self._event_at(window_start, self.log[window_start])
        return not any(
            write.connection == wave.connection
            and not _before((write.wall, write.order), start)
            and not _before(self._at(wave), (write.wall, write.order))
            and any(
                not unit.query
                and unit.long == header
                and (
                    hidden
                    or _arg(unit) not in _NORMAL
                    or not self._reply_precedes_at(last, (write.wall, write.order))
                )
                for unit in _units(write.wire)
            )
            for write in self.observed.writes
        )
