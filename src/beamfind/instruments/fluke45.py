"""The Fluke 45 dialect family: the Tektronix DMM4020, the Fluke 8808A and the Fluke 45,
on a USB-serial cable. The bench file can name the driver after any of the three.

Each model speaks one of two profiles, which its row names:

- ``dmm4020``: the DMM4020's own command set (its manual's chapter 4), which the
  8808A shares apart from its identity;
- ``fluke45``: the Fluke 45's, from its manual's chapter 5. Anything that answers
  ``FLUKE, 45`` is taken as one: a real Fluke 45, or a DMM4020 or 8808A in its
  panel's Fluke 45 mode. Range names on this profile come from the Fluke 45's
  table (p. 5-25), and the notice warns that an emulator may number its ranges
  differently. See p. C-3 for an identity example.

The link: every line setting comes from the bench file (the bench's meter runs at
9600 8N1); a line ends in CR LF, holds at most 50 bytes and gets a prompt (``=>``
done, ``?>`` not understood, ``!>`` understood but not done). Ctrl-C requests a new
prompt (F45 p. 5-20).
``PRINT`` makes a DMM4020 send readings unasked, and they mix into replies, so
``stream_line`` tells them apart and the transport sets them aside;
``check_identity`` does too, and drops the echo of ``*IDN?`` a meter with echo on
sends first.

The current path (``beamfind.meter.effects``, the one table): the catalog's
state-dependent forms are sent only where the table says CONFIGURE, with no probe,
for the displays read in the same sequence (``live_predicates``); meter_configure
judges each step there, and probes the current jack where a step rests on the
10 A jack (``_probe``); meter_current_path checks its arguments against fresh reads,
then commits before it sends anything. A confirmed mismatch on a declared 10 A
jack is recorded (``beamfind.meter.mismatch``).

The session: the connect sequence (``on_connect``: ``*ESR?``, ``PRINT 0``, LOCS),
the start of every sequence (``_start``: ``*ESR?``'s power-on bit, read in one
place, then the comparison with what Beamfind last set or read, and REMS for a
change), the hand-back's LOCS, and the one recovery attempt (``recover``: Ctrl-C,
then ``*IDN?``, and the same comparison at once if a session held the meter;
otherwise the meter is absent, never quarantined).
"""

import contextlib
import functools
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import ClassVar, Literal

from beamfind.catalog.model import Catalog, Form, for_unit, load_catalog
from beamfind.catalog.scpi import ParsedCommand, render
from beamfind.config import UnitConfig
from beamfind.effects import Effect
from beamfind.instruments.base import (
    IDENTITY_NEXT_STEP,
    IDN_ENTRY,
    Identity,
    IdentitySequence,
    ToolError,
    untested_notice,
)
from beamfind.meter import mismatch as jack_record
from beamfind.meter.driver import (
    ConfigureArgs,
    ConfigureResult,
    CurrentPathArgs,
    CurrentPathResult,
    MeterDriver,
    MeterModelRow,
)
from beamfind.meter.effects import (
    CONDITIONS,
    DC_AC_CURRENT,
    FUNCTIONS,
    OFF,
    RANGE_AFFECTING,
    Bench,
    Displays,
    Function,
    Judgement,
    Neutral,
    Operation,
    RangeOp,
    Rate,
    Trigger,
    Wires,
    after,
    judge,
    judge_steps,
    reckon_path,
)
from beamfind.meter.readings import ConfigurationChanged
from beamfind.meter.types import (
    Display,
    DisplayState,
    JackMismatch,
    JackStatus,
    MeterConfiguration,
    ProbeOutcome,
    ProbeRecord,
    Reading,
    Validity,
)
from beamfind.sim.fluke45 import SimDMM4020
from beamfind.transports import discovery
from beamfind.transports.base import (
    AmbiguousIO,
    ContractViolation,
    DeviceGone,
    InstrumentRefused,
    Transport,
    TransportError,
    checked_open,
)
from beamfind.transports.serial import (
    LineFraming,
    LineSettings,
    SerialTransport,
    open_serial_port,
)
from beamfind.workers import (
    TAKEN_BACK,
    TREATED_AS_TAKEN_BACK,
    Health,
    SequenceContext,
)

DMM4020_PROFILE = "dmm4020"
FLUKE45_PROFILE = "fluke45"
PROFILES = frozenset({DMM4020_PROFILE, FLUKE45_PROFILE})

ROWS: tuple[MeterModelRow, ...] = (
    # The bench's own meter (2026-12-13).
    MeterModelRow(
        "TEKTRONIX",
        "DMM4020",
        None,
        True,
        frozenset({"2.5 D2.0"}),
        profile=DMM4020_PROFILE,
    ),
    # Its manual's chapter 4 matches the DMM4020's apart from its identity.
    MeterModelRow("FLUKE", "8808A", None, False, frozenset(), profile=DMM4020_PROFILE),
    # Seen on the bench as the DMM4020's answer in its Fluke 45 mode.
    MeterModelRow("FLUKE", "45", None, True, frozenset(), profile=FLUKE45_PROFILE),
)

# The catalog's predicates (``live_predicates``): the profile; a Touch Hold
# threshold beyond it; and, from the effect table for the displays read now, a
# display that couldn't be read, an operation that needs a probe first, and one
# that changes the current path.
DISPLAYS_UNREAD = "displays_unread"
NEEDS_PROBE = "needs_probe"
NO_TOOL_ROUTE = "no_tool_route"
CHANGES_CURRENT_PATH = "changes_current_path"
CURRENT_PATH_PREDICATES = (
    DISPLAYS_UNREAD,
    NEEDS_PROBE,
    NO_TOOL_ROUTE,
    CHANGES_CURRENT_PATH,
)
ON_FLUKE45 = "on_fluke45_profile"
ON_DMM4020 = "on_dmm4020_profile"
HOLD_BEYOND_PROFILE = "hold_threshold_beyond_profile"
FLUKE45_HOLD_MAX = 3  # a Fluke 45's highest Touch Hold threshold (F45 p. 5-23)
# MOD?'s bits (p. 4-21), and those that fix the range.
MIN, MAX, HOLD, DB, DBPOWER, REL, COMP = 0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40
MINMAX = MIN | MAX
FIXES_RANGE = REL | MINMAX
# dB power needs a reference impedance of 2, 4, 8 or 16 ohms: DBREF codes 1 to 4
# (p. 4-19, Table 4-10A).
DB_POWER_REFS = frozenset({1, 2, 3, 4})
# On the Fluke 45 profile, the range-affecting operations meter_current_path
# can't send (it clears REL, MIN MAX and dB, and sets a range, autorange or rate):
# with a current function on, only the panel does them.
NO_MARKED_ROUTE = frozenset(
    {"FIXED", "REL", "RELSET", "MIN", "MAX", "MNMX", "MINSET", "MAXSET", "MNMXSET"}
    | {"DB", "DBPOWER"}
)
# The probe's range in each function it runs in: 2 A (p. 4-22), which the 10 A jack
# allows there and the mA jack, or no lead, refuses (the bench, 2026-12-13 run 3).
PROBE_RANGE = {"ADC": 5, "AAC": 3}

# *ESR? bits (p. 4-14): power-on, and the errors the meter reports.
POWER_ON = 0x80
EXECUTION_ERROR = 0x10
QUERY_ERROR = 0x04
ERROR_BITS = (
    (0x20, "a command error (bit 5: a line it didn't understand)"),
    (
        EXECUTION_ERROR,
        "an execution error (bit 4: a command it understood but didn't carry out)",
    ),
    (0x08, "a device-dependent error (bit 3)"),
    (
        QUERY_ERROR,
        (
            "a query error (bit 2; the meter also sets it when a reading query"
            " waits for a fresh reading, with a good reading)"
        ),
    ),
)
POWERED_ON = (
    "reported power-on (*ESR? bit 7): it was switched off and on, or between its"
    " own commands and its Fluke 45 mode"
)
# The trigger types in which REMS may be sent: in 4 and 5 the panel's way out of
# remote is choosing type 2 or 3, not its usual keys (p. 4-10).
TRIGGER_TYPES = frozenset({1, 2, 3})
ALL_TRIGGER_TYPES = frozenset({1, 2, 3, 4, 5})
RATES = frozenset({"S", "M", "F"})
# The queries whose replies read like a streamed reading (``stream_line``).
READING_QUERIES = frozenset({"VAL?", "VAL{n}?", "MEAS?", "MEAS{n}?", "RELSET?"})
ESR_WIRE = "*ESR?"
TRIGGER_WIRE = "*TRG"
# A stream printing every reading (PRINT 1) at the slowest rate, 2.5 a second,
# shows within this; one printing less often, or waiting for triggers, may not.
LISTEN_S = 1.0
STREAM_STEPS = (
    "turn the meter's print-only mode off at its panel (its RS-232 setup; PRINT 0"
    " in its own mode), then try again"
)
GONE_STEPS = (
    "if a panel menu is open, close it; check the meter is switched on (its power"
    " switch); check its RS-232 settings (baud, data bits, parity, stop bits, flow"
    " control) match the bench file. The next call opens the link again"
)

# What a sequence is, for its start (``Fluke45Family._start``).
type SequenceKind = Literal["read", "setting", "approved", "hand_back"]

RANGE_TABLE_SENTENCE = (
    "Range names come from the Fluke 45 manual's table, and a meter emulating a"
    " Fluke 45 may number its ranges its own way (p. 5-25)."
)

# A reading as a meter streams it: a signed number with an exponent (``+1.0123E-3``,
# the overload ``+1E+9``, a Fluke 45's underload ``+1 E-9``), with its unit in
# format 2, and a second display's after a comma.
_NUMBER = r"[+-](?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+) ?E[+-][0-9]+"
_READING = rf"{_NUMBER}(?: [A-Z]+)?"
_VALUE = re.compile(rf"({_NUMBER})(?: ([A-Z]+))?")
_STREAMED = re.compile(rf"{_READING}(?:, ?{_READING})?")
_ECHO = "*IDN?"
# The menu's baud rates (DMM4020 p. 3-23; F45 p. 3-18). Both leave the factory at 9600,
# 8 data bits, no parity and 1 stop bit (DMM4020 p. 4-4; F45 p. 5-2).
_F45_SPEEDS = (9600, 4800, 2400, 1200, 600, 300)
_DMM4020_SPEEDS = (9600, 19200, *_F45_SPEEDS[1:])
SERIAL_NOTE = (
    "The meter's *IDN? serial field had extra characters after its seven-digit"
    " serial. Beamfind goes by the first seven digits, which should be the ones on its"
    " label. A power cycle clears the extra characters."
)


class _ExtendedSerial(Identity):
    """The accepted label serial had trailing characters in the reply."""

    @property
    def notes(self) -> list[str]:
        return [SERIAL_NOTE]


def stream_line(line: str) -> bool:
    """Whether ``line`` reads as a reading the meter sent on its own (``PRINT``),
    which is never a reply to anything but a reading query."""
    return _STREAMED.fullmatch(line.strip()) is not None


def _identity_line(reply: str) -> str | None:
    """The one line of an ``*IDN?`` reply that is the identity, or None if there isn't
    exactly one: the echo of ``*IDN?`` and any streamed reading are set aside first."""
    lines = [line.strip() for line in reply.split("\n")]
    kept = [line for line in lines if line and line != _ECHO and not stream_line(line)]
    return kept[0] if len(kept) == 1 else None


def _link_to(
    node: discovery.DeviceNode,
    settings: LineSettings,
    check: Callable[[], None] | None = None,
) -> SerialTransport:
    """The cable at ``node``, unopened, with the family's stream test. ``check`` runs
    each time it opens, before anything is sent."""
    return SerialTransport(
        checked_open(lambda: open_serial_port(node, settings), check),
        settings,
        clock=time.monotonic,
        sleep=time.sleep,
        node=str(node.path),
        usb_path=node.usb_path,
        stream_line=settings.framing.stream_line,
    )


def _simulator(
    unit: UnitConfig,
    state_file: object,
    kill_after: str | None,
    stall_after: str | None,
    *,
    clock: Callable[[], float] = time.monotonic,
) -> SimDMM4020:
    """The DMM4020 at the cable's far end, answering ``*IDN?`` with the bench file's
    serial, at the unit's line settings, on ``clock`` (the App passes its own).
    ``state_file`` is unused: the simulated meter keeps no state between processes.
    ``kill_after`` and ``stall_after`` are the simulated USB devices' test faults,
    which a serial meter doesn't have; they're left unused."""
    return SimDMM4020(
        serial=unit.instrument_serial,
        line_settings=Fluke45Family.line_settings_for(unit),
        clock=clock,
    )


class Fluke45Family(MeterDriver):
    """The Fluke 45 dialect family. See the module docstring."""

    model = "fluke45"
    aliases_by_model: ClassVar = {"DMM4020": "dmm4020", "8808A": "fluke8808a"}
    aliases = tuple(aliases_by_model.values())
    models = ROWS
    vid = None
    catalog_file = "fluke45.json"
    family_label = "Fluke 45 dialect"
    instructions_paragraph = (
        "Meter: bench_safe skips the meter. It has no output-off tool. Check the"
        " leads with the user. Never connect both current jacks. Never recall a setup"
        " during a call. Resistance, continuity and diode tests pass current without a"
        " prompt. Use _status before _configure. Entering or leaving current can"
        " close or open the circuit. Use _current_path when required, never an"
        " arming grant. On the DMM4020 profile a declared 10 A jack can allow entry"
        " before the probe checks it. Stop on a wiring mismatch. After a power"
        " cycle, check the settings again."
    )
    checked_text = "a DMM4020 on firmware 2.5 D2.0"
    absent_next_step = (
        "if a panel menu is open on the meter, close it. Else check that it's switched"
        " on and its USB-serial cable is in. The next call opens it again"
    )
    untested_sentence = (
        "Check the first readings carefully. Resistance, continuity and diode tests"
        " pass current through the circuit. Current measurement can open or close it."
        " Report any refused command."
    )
    # In remote, the DMM4020 ignores every key but SHIFT and the S keys, and S1
    # then SHIFT gives the panel back (the bench); a real Fluke 45's is SHIFT
    # (F45 p. 5-29).
    local_key = "SHIFT (on the DMM4020, S1 first may recall setup 1)"
    predicates = frozenset(
        {*CURRENT_PATH_PREDICATES, ON_FLUKE45, ON_DMM4020, HOLD_BEYOND_PROFILE}
    )
    transport_kind = "serial"
    line_framing = LineFraming(stream_line=stream_line)
    menu_speeds: ClassVar = {
        "fluke45": _F45_SPEEDS,
        "dmm4020": _DMM4020_SPEEDS,
        "fluke8808a": _DMM4020_SPEEDS,
    }
    identity_sequence = IdentitySequence(opening="<clear byte 0x03>")  # Ctrl-C
    wiring_keys = frozenset({"volts", "current", "connector"})
    current_jacks = frozenset({"10A", "mA", "none"})
    simulator = _simulator

    def __init__(self, unit: UnitConfig, **options) -> None:
        super().__init__(unit, **options)
        # The session's state, on the worker's thread (see ``_start``).
        self._frame: tuple[SequenceContext, SequenceKind] | None = None
        self._entered: SequenceContext | None = None  # sent REMS in this framing
        # A setter of the caller's went (or was about to) in it.
        self._changed: SequenceContext | None = None
        # A change's comparison, due at its first hook (``settle``).
        self._due: tuple[SequenceContext, SequenceKind] | None = None
        # The trigger type the comparison read, in that sequence.
        self._trigger: tuple[SequenceContext, int | None] | None = None
        self._read_in: SequenceContext | None = None  # read ``remembered`` in it
        self._last_read: MeterConfiguration | None = None  # that read, as it came
        # Wrote in it, and ``remembered`` not read back since: until it is, a
        # difference can't be ruled out (``_compare`` fails closed).
        self._unread: SequenceContext | None = None
        self._lost_one = False  # an answer was lost since the last REMS
        self._stream_stopped = False  # PRINT 0 answered: readings can be told apart
        self._setup_due = True  # the stream is still to be stopped on this link
        self._power_on_pending = False  # bit 7 seen, its meaning still to come
        self._expected_bits = 0  # *ESR? bits expected refusals set since the read
        self._last_esr: int | None = None
        self._pending_notes: list[str] = []  # for the next sequence's result
        self._serial_notice_due: int | None = None  # generation without a notice
        # The current path: the last probe of the current jack, and the
        # wiring-mismatch record once loaded (lazily, on the worker). The wire mode
        # as last sent is the class's (``wire_mode_as_sent``).
        self.last_probe: ProbeRecord | None = None
        self._mismatch: jack_record.Mismatch | None = None

    @classmethod
    def open_transport(cls, unit: UnitConfig) -> Transport:
        """The cable the bench file names, found now by its USB IDs and serial, at
        the unit's line settings, with the family's stream test. Nothing is opened
        until the worker opens it."""
        assert unit.usb_vid is not None and unit.usb_pid is not None
        node = discovery.find_serial(unit.usb_vid, unit.usb_pid, unit.usb_serial)
        if node is None:
            raise TransportError(
                f"no USB-serial cable {unit.usb_vid}:{unit.usb_pid} with serial"
                f" {unit.usb_serial!r} is plugged in"
            )
        return _link_to(node, cls.line_settings_for(unit))

    @classmethod
    def transport_to(
        cls,
        node: discovery.DeviceNode,
        settings: LineSettings | None,
        check: Callable[[], None],
    ) -> Transport:
        assert settings is not None
        return _link_to(node, settings, check)

    # Identity

    def check_identity(self, reply: str) -> Identity:
        """The base's check, on the one line of ``reply`` that is the identity: the
        echo of ``*IDN?`` and any streamed reading set aside first. More than one
        line left, or none, is refused."""
        line = _identity_line(reply)
        if line is None:
            unit = self.unit.name
            raise ToolError(
                f"{unit}'s *IDN? read {reply!r}, not one line naming maker, model,"
                " serial and firmware",
                unit=unit,
                command="*IDN?",
                next_step=IDENTITY_NEXT_STEP,
            )
        fields = [field.strip(self.idn_padding) for field in line.split(",")]
        if len(fields) != 4:
            return super().check_identity(line)
        maker, model, serial, firmware = fields
        row = self.row_for(maker, model)
        if row is None or row.profile != DMM4020_PROFILE:
            return super().check_identity(line)

        # DMM4020 pp. 4-6, 4-16. On the bench (2026-12-20) the meter
        # sometimes appended a changing digit to the serial on its label.
        label = serial[:7]
        if len(label) != 7 or label != self.unit.instrument_serial:
            raise ToolError(
                f"{self.unit.name}'s serial doesn't match the bench file."
                " The DMM4020's serial is the seven digits on its label"
                " (DMM4020 Users Manual, p. 4-16).",
                unit=self.unit.name,
                command="*IDN?",
                next_step=IDENTITY_NEXT_STEP,
            )
        if serial == label:
            return super().check_identity(line)
        identity = super().check_identity(f"{maker},{model},{label},{firmware}")
        return _ExtendedSerial(identity.row, identity.serial, identity.firmware)

    @classmethod
    def found_identity(cls, reply: str) -> Identity:
        """On the DMM4020's profile, only a serial that is surely the label's: seven
        digits, or a DMM4020's with the one digit the bench saw it add. With nothing to
        compare it with, ``check_identity``'s first seven characters could be another
        meter's too."""
        line = _identity_line(reply)
        if line is None:
            raise ToolError(
                f"the meter's *IDN? read {reply!r}, not one line naming maker, model,"
                " serial and firmware",
                command="*IDN?",
            )
        fields = [field.strip(cls.idn_padding) for field in line.split(",")]
        row = cls.row_for(*fields[:2]) if len(fields) == 4 else None
        if row is None or row.profile != DMM4020_PROFILE:
            return super().found_identity(line)
        maker, model, serial, firmware = fields
        if re.fullmatch("[0-9]{7}", serial):
            return super().found_identity(line)
        if model != "DMM4020" or not re.fullmatch("[0-9]{8}", serial):
            raise ToolError(
                f"The meter is a {maker} {model}, but it gave its serial as {serial!r},"
                " not seven digits (DMM4020 Users Manual, p. 4-16).",
                command="*IDN?",
                next_step="have the user take the meter's leads off the circuit and"
                " switch it off and on, which can clear extra characters, and ask it again."
                " If it answers the same, Beamfind can't add it",
            )
        found = super().found_identity(f"{maker},{model},{serial[:7]},{firmware}")
        return _ExtendedSerial(found.row, found.serial, found.firmware)

    def connection_notes(self, identity: Identity) -> list[str]:
        return identity.notes

    @classmethod
    def untested(cls, identity: Identity) -> str | None:
        """The standard notice for a model and firmware not checked on a bench; on
        the Fluke 45 profile it adds where its range names come from."""
        if identity.bench_checked:
            return None
        if getattr(identity.row, "profile", None) != FLUKE45_PROFILE:
            return super().untested(identity)
        return untested_notice(
            family=cls.family_label,
            checked=cls.checked_text,
            identity=identity,
            sentence=f"{cls.untested_sentence} {RANGE_TABLE_SENTENCE}",
            model_name="Fluke 45",
            instrument=cls.instrument_label,
        )

    # Direct commands

    def check_parsed(self, parsed: ParsedCommand) -> None:
        self._check_wires(parsed.form, parsed.args)

    def check_wire(self, form: Form, args) -> None:
        self._check_wires(form, args)
        self._check_reading(form)

    def _check_wires(self, form: Form, args) -> None:
        """WIRE2 and WIRE4 share an entry; there is no WIRE3."""
        if form.wire == "WIRE{n}" and args.get("n") not in (2, 4):
            raise ToolError(
                f"WIRE{args.get('n')} isn't a command: WIRE2 measures resistance"
                " 2-wire and WIRE4 4-wire",
                unit=self.unit.name,
            )

    def live_predicates(
        self, ctx: SequenceContext, parsed: ParsedCommand
    ) -> dict[str, bool]:
        """The profile, from the identity; and, each for a form that depends on
        it, whether a Touch Hold threshold is beyond the profile's, and what the
        effect table says of the form for the displays read now with FUNC1? and
        FUNC2? (``_judge_direct``), after the change's comparison and its remote
        (``settle``). With no profile identified the table's predicates are left
        out, which refuses."""
        self.settle(ctx)
        found: dict[str, bool] = {}
        profile = ctx.unit.profile
        if profile in PROFILES:
            found[ON_FLUKE45] = profile == FLUKE45_PROFILE
            found[ON_DMM4020] = profile == DMM4020_PROFILE
            if HOLD_BEYOND_PROFILE in parsed.form.refuse_when:
                # The catalog takes Touch Hold thresholds 1 to 4, the DMM4020's; a
                # Fluke 45 takes 1 to 3.
                threshold = parsed.args.get("threshold")
                found[HOLD_BEYOND_PROFILE] = (
                    profile == FLUKE45_PROFILE
                    and isinstance(threshold, int)
                    and threshold > FLUKE45_HOLD_MAX
                )
            if any(p in parsed.form.refuse_when for p in CURRENT_PATH_PREDICATES):
                found.update(self._judge_direct(ctx, parsed))
        return found

    def _judge_direct(
        self, ctx: SequenceContext, parsed: ParsedCommand
    ) -> dict[str, bool]:
        """The effect table's word on a direct set, for the displays read now. A
        direct command never runs a probe, so only CONFIGURE with no probe passes.
        It never needs the mismatch record: the only forms whose effect does (the
        current mnemonics) are internal, so a mismatch counts as recorded here."""
        displays = Displays(self._known(self._function(ctx, 1)), None)
        displays = Displays(displays.primary, self._known(self._function(ctx, 2)))
        bench = Bench(ctx.unit.profile, self.unit.current_jack, mismatch=True)
        op = _direct_operation(parsed)
        judged = judge(op, displays, bench)
        changes = not judged.unread and judged.effect is not Effect.CONFIGURE
        return {
            DISPLAYS_UNREAD: judged.unread,
            NEEDS_PROBE: not judged.unread
            and judged.effect is Effect.CONFIGURE
            and bool(judged.probe),
            # One meter_current_path can't send either: the panel's alone.
            NO_TOOL_ROUTE: changes
            and ctx.unit.profile == FLUKE45_PROFILE
            and isinstance(op, RangeOp)
            and op.op in NO_MARKED_ROUTE
            and bool(displays.current),
            CHANGES_CURRENT_PATH: changes,
        }

    @staticmethod
    def _known(function: str | None) -> str | None:
        return function if function in FUNCTIONS or function == OFF else None

    def _function(self, ctx: SequenceContext, display: int) -> str | None:
        """A display's function as read now: its mnemonic, ``"off"`` for a
        secondary the meter refuses to name with ``!>`` (the bench's answer with
        none on), or None when unknown.

        "No secondary" is exactly the bench's answer: ``!>`` with no line before
        it (with echo on, the transport has dropped the one echo of the line
        sent; a second echo stays a line). Any line before it (blank, control
        characters, a reading), a reply over its cap (the transport's
        ContractViolation, as its cut lines can't be seen), or a ``!>`` while the
        stream filter is on (it may have set a line of the reply aside) leaves the
        secondary unknown, so the forms that depend on it refuse. A reply that
        answers names a function only as exactly one printable line holding a
        mnemonic the family knows."""
        try:
            reply = ctx.query("function.query", {"n": display})
        except ContractViolation:
            return None
        except InstrumentRefused as refused:
            if display == 2 and refused.prompt == "!>" and not refused.lines:
                # The bench's answer sets *ESR? bit 4: the error read doesn't
                # report it.
                self._expected_bits |= EXECUTION_ERROR
                if self._stream_stopped:
                    return "off"
            return None
        # Known only as exactly one printable line naming a function: an extra
        # line, a control character or a name the family doesn't know is unknown.
        text = reply.strip(" ")
        return text if text.isprintable() and text in FUNCTIONS else None

    # The start of every sequence: the power-on bit, then the comparison

    def on_connect(self, ctx: SequenceContext) -> None:
        """The connect sequence, after the opening Ctrl-C and ``*IDN?``: what was
        remembered is forgotten unless the meter is recorded held in remote (the
        worker's identity check has matched the same serial, so a panel change
        while the link was down is still a takeover), and the wire mode as last
        sent is forgotten on every connection (it can't be read back); ``*ESR?``
        read and cleared (bit 7 here means a power-up before this connection, so
        the meter is identified once more, a meter held in remote before this
        call counts it as a takeover, and an approved call is refused); the stream
        stopped (``_set_up_link``); then LOCS, unless the meter is recorded held in
        remote, so the panel is free and its remote state known."""
        if not isinstance(ctx.unit.identity, _ExtendedSerial):
            self._serial_notice_due = ctx.unit.generation
        if ctx.unit.remote != "held":
            self.forget()
        self.wire_mode_as_sent = None
        self._read_in = None
        self._stream_stopped = False
        self._setup_due = True
        self._expected_bits = 0
        self._read_events(ctx)
        # A power-up before this connection is no new connection for a call that
        # isn't approved: it starts here. An approved call (route prompt or
        # arming) is refused all the same, as the power switch may be how the
        # user stopped it, and its own on_connect may run on a connection it
        # didn't open (the re-check after bench_reclaim).
        if ctx.authority.route not in ("prompt", "arming"):
            self._power_on_pending = False
        if not ctx.unit.identity:
            self._reidentify(ctx)
        self._set_up_link(ctx)
        if ctx.unit.remote != "held":
            self._to_local(ctx)

    def begin_write(
        self, ctx: SequenceContext, *, turning_off: bool = False
    ) -> list[str]:
        """The start of a sequence (``_start``). ``turning_off`` frames one that
        only reads (a direct query, ``reading``): it never takes remote. Any other
        is a change: refused with nothing sent once the user has taken the panel
        back, and an approved call (route prompt or arming) is refused after a
        power cycle. Returns the error bits found from before this call."""
        if turning_off:
            kind: SequenceKind = "read"
        elif ctx.authority.route in ("prompt", "arming"):
            kind = "approved"
        else:
            kind = "setting"
        self._frame = (ctx, kind)
        self._entered = None
        if kind != "read" and ctx.remote_hold() == "taken_back":
            raise self._taken_back(ctx)
        found = self._start(ctx, kind)
        assert found is not None  # only a hand-back stops early
        return found

    def end_write(self, ctx: SequenceContext) -> None:
        """A change's framing ends: in remote under a session's hold, the meter
        stays there (recorded held) once a setter of the caller's has gone or it
        was held before; otherwise LOCS, recorded unknown before and
        local after. A read, a framing that never took remote on a meter not
        held, one whose meter the user took back (the worker's hand-back gives
        the panel back then) and one whose meter powered up during it send
        nothing."""
        frame, self._frame = self._frame, None
        entered, self._entered = self._entered, None
        if self._due is not None and self._due[0] is ctx:
            self._due = None  # the body reached no hook: nothing judged, or sent
        if not ctx.unit.identity:
            # The body's error read found bit 7: the meter powered up local, and
            # nothing goes before *IDN? again (the next sequence reads it all).
            return
        if self._unread is ctx:
            self.snapshot(ctx)  # read back what this sequence wrote
        if frame is None or frame[0] is not ctx or frame[1] == "read":
            return
        if entered is not ctx and ctx.unit.remote != "held":
            return
        hold = ctx.remote_hold()
        if hold == "taken_back":
            return
        if hold == "held" and (self._changed is ctx or ctx.remote_at_start == "held"):
            ctx.record_remote("held")
            return
        # Not held, or a sequence that began local and sent no setter of the
        # caller's (refused, say): the panel goes back now, reservation or not.
        self._to_local(ctx)

    def hand_back(self, ctx: SequenceContext) -> None:
        """Give the panel back: the start every sequence has (after a power cycle
        it sends nothing more, as the meter powers up local), then LOCS, recorded
        "unknown" before and "local" after, so a failure in between leaves the
        hand-back to finish it."""
        if self._start(ctx, "hand_back") is None:
            return
        self._to_local(ctx)

    def _start(self, ctx: SequenceContext, kind: SequenceKind) -> list[str] | None:
        """The power-on bit (``_read_events``, the one place ``*ESR?`` is read),
        and what a power cycle means for this sequence (``_after_power_on``); the
        stream stopped if a power cycle left that to do; the connection's pending
        notes; then the comparison (``_compare``): at once for a read or a
        hand-back; for a change, at its first hook (``settle``), which takes
        remote between the trigger type and the rest, so the panel is locked
        before anything the change is judged by is read (only a direct ``*TRG``,
        which changes nothing, takes none). Returns the error bits found from
        before this call, or None for a hand-back that stops at a power cycle."""
        found = self._error_lines(self._read_events(ctx))
        if self._power_on_pending:
            self._power_on_pending = False
            if not self._after_power_on(ctx, kind):
                return None
        if self._setup_due and kind != "hand_back":
            self._set_up_link(ctx)
        notes, self._pending_notes = self._pending_notes, []
        for note in notes:
            ctx.note(note)
        if kind in ("setting", "approved"):
            self._due = (ctx, kind)  # at the change's first hook (``settle``)
        else:
            self._compare(ctx, kind, remote=False)
        return found

    def _read_events(self, ctx: SequenceContext) -> int:
        """Read ``*ESR?``, which clears it: the one place it is read, so nothing
        else can swallow bit 7 (power-on). Bit 7 voids the identity at once
        (``_power_on``). Returns the bits, less those an expected refusal since
        the last read accounts for. A reply that isn't a number 0 to 255 leaves
        the link out of step: ambiguous I/O."""
        reply = ctx.query("common.esr").strip()
        if not reply.isdigit() or int(reply) > 255:
            ctx.poison(f"*ESR? read {reply!r}, not a number from 0 to 255")
        expected, self._expected_bits = self._expected_bits, 0
        bits = int(reply)
        self._last_esr = bits
        if bits & POWER_ON:
            self._power_on(ctx)
        return bits & ~expected

    def _power_on(self, ctx: SequenceContext) -> None:
        """Bit 7: the meter was switched off and on, or between its own commands
        and its Fluke 45 mode. With no I/O: the identity goes stale (nothing more
        is written until ``*IDN?`` matches again), the remembered settings go, the
        stream filter comes back on (a stream may have restarted), the remote
        state is local (the meter powers up local), and a meter held in remote
        before this sequence was taken back (``remote="local"``), as the 2230's
        power switch is. What it means for the sequence comes next
        (``_after_power_on``)."""
        unit = self.unit.name
        held = ctx.remote_at_start == "held"
        ctx.identity_stale(f"{unit} {POWERED_ON}")
        self.forget()
        self._stream_stopped = False
        self._setup_due = True
        self._power_on_pending = True
        transport = ctx.transport
        start = getattr(transport, "start_stream_filter", None)
        if callable(start):
            start()
        ctx.record_remote("local")
        if held and ctx.remote_hold() != "taken_back":
            ctx.report_takeover(
                f"{unit} {POWERED_ON} while a session held it in remote",
                remote="local",
            )

    def _after_power_on(self, ctx: SequenceContext, kind: SequenceKind) -> bool:
        """After bit 7: a hand-back sends nothing more; otherwise ``*IDN?`` must
        match again, through the worker's identity check, before anything is
        written (if it doesn't, the call is refused with nothing written). Then an
        approved call is refused (it is never carried across what is in effect a
        new connection), and a change on a meter taken back is refused. A read, or
        a change on a meter nobody held, goes on. Returns whether it goes on."""
        if kind == "hand_back":
            ctx.skip_error_collection()
            return False
        if not ctx.unit.identity:
            self._reidentify(ctx)
        if kind == "approved":
            raise ToolError(
                f"{self.unit.name} {POWERED_ON}, which may have come before this"
                " call or while it waited, so nothing it asked for was sent: an"
                " approved call never goes on across a power cycle",
                unit=self.unit.name,
                next_step=(
                    f"read {self.unit.name}'s settings again, then ask again if the"
                    " change is still wanted"
                ),
            )
        if kind == "setting" and ctx.remote_hold() == "taken_back":
            self._set_up_link(ctx)  # allowed while taken back: it's the link's
            raise self._taken_back(ctx)
        return True

    def _reidentify(self, ctx: SequenceContext) -> None:
        """``*IDN?`` through the worker's own identity check: a reply it refuses
        raises, leaving the meter unidentified, and its error queue then isn't
        read."""
        try:
            ctx.query(IDN_ENTRY)
        except BaseException:
            ctx.skip_error_collection()
            raise

    def _set_up_link(self, ctx: SequenceContext) -> None:
        """Stop the stream: on the DMM4020 profile PRINT 0 always (it survives a
        power cycle), and the transport's stream filter goes off once it has its
        prompt; on the Fluke 45 profile (which has no PRINT command) the link is
        listened to, and stopped only if no reading arrives. Stream lines seen
        are said once, in the next result. If the stream can't be stopped,
        readings stay refused, saying how to stop it, and it is tried again at
        the next sequence."""
        transport = ctx.transport
        unit = self.unit.name
        streamed = self._streamed(transport)
        if ctx.unit.profile == DMM4020_PROFILE:
            try:
                with ctx.framing():
                    ctx.send("print", {"rate": 0})
            except InstrumentRefused as refused:
                self._stream_note(
                    f"{unit} refused PRINT 0 ({refused.prompt}), so its readings"
                    f" are refused: {STREAM_STEPS}"
                )
                return
            streamed += self._streamed(transport)
        else:
            listen = getattr(transport, "listen", None)
            heard = listen(LISTEN_S) if callable(listen) else []
            streamed += sum(1 for line in heard if stream_line(line))
            if streamed:
                self._stream_note(
                    f"{unit} is sending readings unasked ({streamed} seen), which"
                    " the Fluke 45's commands can't stop, so its readings are"
                    f" refused: {STREAM_STEPS}"
                )
                return
        stop = getattr(transport, "stop_stream_filter", None)
        if callable(stop):
            stop()
        self._stream_stopped = True
        self._setup_due = False
        if streamed:
            self._pending_notes.append(
                f"{unit} was sending readings unasked (PRINT; {streamed} seen), which"
                " mix into replies, so Beamfind turned that off with PRINT 0"
            )

    def _stream_note(self, text: str) -> None:
        self._stream_stopped = False
        if text not in self._pending_notes:
            self._pending_notes.append(text)

    @staticmethod
    def _streamed(transport: object) -> int:
        """How many stream lines the transport set aside since it was last asked."""
        take = getattr(transport, "take_unsolicited", None)
        if not callable(take):
            return 0
        return sum(1 for kind, _ in take() if kind == "stream")

    def _to_local(self, ctx: SequenceContext) -> None:
        """LOCS, recorded unknown before and local after."""
        ctx.record_remote("unknown")
        with ctx.framing():
            ctx.send("local")
        ctx.record_remote("local")

    def settle(self, ctx: SequenceContext, *, remote: bool = True) -> None:
        """Run a change's comparison, due since its start, if it hasn't run in this
        sequence: REMS after the trigger type (``remote``, unless the meter is
        held already or the trigger type is 4, 5 or unknown), then the rest. Every
        hook a change's body reaches first calls it (``direct_snapshot``,
        ``snapshot``, ``live_predicates``, ``before_write``); a typed tool's body
        starts with it (``MeterDriver.changing``), before anything it reads."""
        due = self._due
        if due is None or due[0] is not ctx:
            return
        self._due = None
        self._compare(ctx, due[1], remote=remote)

    def _compare(
        self, ctx: SequenceContext, kind: SequenceKind, *, remote: bool
    ) -> None:
        """Read the comparison set (Design 8) and compare it with what Beamfind
        last set or read, the trigger type first, then REMS for a change
        (``remote``: ``_take_remote``), then the rest. A difference while a session held the meter in
        remote before this sequence is a takeover (``remote="unknown"``: the
        local key leaves no trace), and a change is then refused; otherwise it
        is reported and remembered."""
        trigger = self._number(ctx, "trigger")
        self._trigger = (ctx, trigger)
        if remote and trigger not in ALL_TRIGGER_TYPES:
            # Whether REMS may go can't be told, and a change judged with the
            # panel free could meet a function the user selects meanwhile.
            unit = self.unit.name
            raise ToolError(
                f"{unit}'s trigger type couldn't be read (TRIGGER?), so the change"
                " wasn't sent: Beamfind couldn't tell whether to take remote control",
                unit=unit,
                next_step="nothing was changed; try again",
            )
        if remote:
            self._take_remote(ctx)
        fresh = self._configuration(ctx, trigger)
        changed = _differences(self.remembered, fresh)
        unread = self._unread
        # A read-back still owed stays owed while any of it came back unknown.
        self._unread = unread if _incomplete(fresh) else None
        self._remember(ctx, fresh)
        unit = self.unit.name
        if changed:
            self.wire_mode_as_sent = None  # the panel may have changed it, unseen
            detail = (
                f"{unit}'s settings changed at its panel since Beamfind last read"
                f" them: {'; '.join(changed)}"
            )
        elif unread is not None:
            # Never "no change" from a baseline that wasn't read back.
            detail = (
                f"{unit}'s settings couldn't be read back after Beamfind's last"
                " change, so a change at its panel can't be ruled out"
            )
            if ctx.remote_at_start != "held":
                return
        else:
            return
        if ctx.remote_at_start == "held" and ctx.remote_hold() != "taken_back":
            self.wire_mode_as_sent = None
            ctx.report_takeover(detail, remote="unknown")
            if kind in ("setting", "approved"):
                raise self._taken_back(ctx)
            ctx.note(
                f"{detail}, while a session held it in remote: {TAKEN_BACK}, and"
                " writes wait for bench_reclaim; readings still work"
            )
            return
        ctx.note(detail)

    def _configuration(
        self, ctx: SequenceContext, trigger: int | None, *, sampling: bool = False
    ) -> MeterConfiguration:
        """The comparison set as read now; what can't be read is unknown. The REL
        base reads like a reading, so it is read only once the stream is stopped,
        and only on the DMM4020 profile, where the bench verified it."""
        primary = self._function(ctx, 1)
        secondary = self._function(ctx, 2)
        auto = self._number(ctx, "range.auto")
        rel_base = None
        if (
            not sampling
            and self._stream_stopped
            and ctx.unit.profile == DMM4020_PROFILE
        ):
            rel_base = _real(self._reply(ctx, "modifier.relset"))
        rate = self._reply(ctx, "rate")
        return MeterConfiguration(
            primary=DisplayState(
                on=True,
                function=primary,
                range_code=self._number(ctx, "range.query", {"n": 1}),
                autorange=None if auto not in (0, 1) else auto == 1,
            ),
            secondary=(
                DisplayState(on=False)
                if secondary == "off"
                else DisplayState(
                    on=None if secondary is None else True, function=secondary
                )
            ),
            rate=rate if rate in RATES else None,
            trigger=trigger,
            modifiers=self._number(ctx, "modifier.query"),
            format=self._number(ctx, "format"),
            hold_threshold=None
            if sampling
            else self._number(ctx, "modifier.holdthresh"),
            db_ref=None if sampling else self._number(ctx, "modifier.dbref"),
            rel_base=rel_base,
            read_at=time.time(),
        )

    def _reply(
        self, ctx: SequenceContext, entry: str, args: dict | None = None
    ) -> str | None:
        """A query's reply, stripped; None if the meter refused it."""
        try:
            return ctx.query(entry, args).strip()
        except InstrumentRefused:
            return None

    def _number(
        self, ctx: SequenceContext, entry: str, args: dict | None = None
    ) -> int | None:
        reply = self._reply(ctx, entry, args)
        return int(reply) if reply is not None and reply.isdigit() else None

    def _taken_back(self, ctx: SequenceContext) -> ToolError:
        """A change's refusal on a meter the user took back: nothing more is sent
        for it, and the error queue is left unread."""
        ctx.skip_error_collection()
        unit = self.unit.name
        why = ctx.takeover_why
        if why is None:
            what = (
                f"{TAKEN_BACK}: {unit} is the user's at its panel (its local key, a"
                " panel change or its power switch), so no requested setting was written"
            )
        else:
            what = (
                f"{TREATED_AS_TAKEN_BACK} ({why}), so no requested setting was written"
            )
        return ToolError(
            what,
            unit=unit,
            next_step=(
                "changes are refused until the user approves bench_reclaim; readings"
                f" still work ({unit}_status, {unit}_read)"
            ),
        )

    # Status and readings

    def _secondary_range(
        self, ctx: SequenceContext, secondary: DisplayState
    ) -> int | None:
        # RANGE2? is verified only on the DMM4020 profile. AUTO? tells us
        # about the primary alone.
        if secondary.on and ctx.unit.profile == DMM4020_PROFILE:
            return self._number(ctx, "range.query", {"n": 2})
        return None

    def _observed(
        self, ctx: SequenceContext, state: MeterConfiguration
    ) -> MeterConfiguration:
        """Complete the display report without changing the comparison baseline.
        An out-of-domain code is unknown (DMM4020 pp. 4-19 to 4-25, Fluke 45
        pp. 5-23 to 5-28).
        """

        def known(code: int | None, low: int, high: int) -> int | None:
            return code if code is not None and low <= code <= high else None

        primary = state.primary.model_copy(
            update={"range_code": known(state.primary.range_code, 1, 7)}
        )
        code = self._secondary_range(ctx, state.secondary)
        secondary = state.secondary.model_copy(update={"range_code": known(code, 1, 7)})
        hold_max = FLUKE45_HOLD_MAX if ctx.unit.profile == FLUKE45_PROFILE else 4
        return state.model_copy(
            update={
                "primary": primary,
                "secondary": secondary,
                "trigger": known(state.trigger, 1, 5),
                "format": known(state.format, 1, 2),
                "modifiers": known(state.modifiers, 0, 127),
                "hold_threshold": known(state.hold_threshold, 1, hold_max),
                "db_ref": known(state.db_ref, 1, 21),
                "rel_base": None if state.rel_base in (1e9, -1e9) else state.rel_base,
            }
        )

    def _finish_read(self, ctx: SequenceContext) -> None:
        """Read events here so the sample sees power-on and status can give
        the actual byte, including expected bits. The next send (if any)
        enables the worker's error collection again."""
        for line in self.collect_errors(ctx):
            ctx.note(line)
        ctx.skip_error_collection()

    def status_details(
        self, ctx: SequenceContext
    ) -> tuple[MeterConfiguration, int | None, str | None]:
        # What this call read, unknowns and all: the remembered configuration
        # keeps a field's last known value, which status mustn't show as known.
        read = self._last_read if self._read_in is ctx else None
        state = self._observed(ctx, read or self.remembered)
        self._finish_read(ctx)
        if self._power_on_pending:
            # The comparison belongs to the old identity.
            return self.remembered, self._last_esr, None
        if (
            read is not None
            and read.secondary.on is False
            and self._last_esr is not None
            and self._last_esr & EXECUTION_ERROR
        ):
            ctx.note(
                "With the secondary display off, the meter's expected refusal of"
                " Beamfind's FUNC2? sets ESR bit 4 (16)."
            )
        if state.trigger in (4, 5):
            key = "Choose trigger type 2 or 3 at the panel (DMM4020 p. 4-10)."
        elif state.trigger not in TRIGGER_TYPES:
            key = None
        else:
            keys = (
                "SHIFT on a physical Fluke 45, S1 then SHIFT in emulation"
                if ctx.unit.profile == FLUKE45_PROFILE
                else "S1 then SHIFT"
            )
            key = (
                "Prefer bench_release. S1 may recall setup 1. Before pressing S1,"
                " check that setup against the wiring or make the circuit safe."
                f" For manual control after a call, press {keys}."
            )
        return state, self._last_esr, key

    def _changed_during_read(self, ctx: SequenceContext, changed: list[str]) -> None:
        if not changed:
            return
        detail = f"{self.unit.name}'s configuration changed during the read ({', '.join(changed)})"
        if ctx.remote_at_start == "held" and ctx.remote_hold() != "taken_back":
            self.wire_mode_as_sent = None
            ctx.report_takeover(detail, remote="unknown")
            ctx.note(f"{TAKEN_BACK}. Writes wait for bench_reclaim.")
        raise ConfigurationChanged(detail)

    def _reading_reply(
        self,
        ctx: SequenceContext,
        latest: bool,
        trigger: int | None,
        secondary: bool | None,
    ) -> str:
        """One prompt transaction per command (DMM4020 pp. 4-17, 4-23).
        Each catalog deadline is 10 s. That covers even the first reading
        after a function change (5.5 s) or a rate change alone (1.1 s).
        """
        if not latest:
            if trigger not in TRIGGER_TYPES:
                why = (
                    f"trigger type {trigger}"
                    if trigger in (4, 5)
                    else "an unknown trigger type"
                )
                raise ToolError(
                    f"A fresh reading is unavailable with {why}.",
                    unit=self.unit.name,
                    next_step=(
                        f"Use latest to read the display, or {self.unit.name}_configure"
                        " to select trigger type 1, 2 or 3 in local. At the panel,"
                        " choose type 2 or 3 to leave rear triggering."
                    ),
                )
            if trigger == 1:
                if secondary is False:
                    return ctx.query("measure.display", {"n": 1})
                return ctx.query("measure.both")
            # Check the stream before even triggering. This one-shot trigger
            # changes no setting, so it leaves the write baseline alone.
            if not self._stream_stopped:
                raise ToolError(
                    "Readings may be streaming.",
                    unit=self.unit.name,
                    next_step=STREAM_STEPS,
                )
            with ctx.framing():
                ctx.send("common.trg")
            ctx.check_cancelled()
        reply = ctx.query("value.both")
        # On the bench a VAL? that waited gave a good reading and set bit 2.
        self._expected_bits |= QUERY_ERROR
        return reply

    def read_sample(
        self,
        ctx: SequenceContext,
        before: MeterConfiguration,
        latest: bool,
        index: int,
        wall: Callable[[], float],
    ) -> tuple[list[Reading], MeterConfiguration]:
        """Read the trigger type immediately before choosing the command.
        Check both functions and the ranges with each reply. Discard a sample
        straddling a configuration change rather than guess what it measured.
        """
        # RANGE reports the present input. Bracket each fresh acquisition,
        # including *TRG itself. A latest value can predate both queries.
        primary_range = secondary_range = None
        if not latest:
            primary_range = self._number(ctx, "range.query", {"n": 1})
            secondary_range = self._secondary_range(ctx, before.secondary)
        trigger = self._number(ctx, "trigger")
        if trigger not in (1, 2, 3, 4, 5):
            trigger = None
        if before.trigger not in (1, 2, 3, 4, 5):
            before = before.model_copy(update={"trigger": trigger})
        elif trigger is not None and trigger != before.trigger:
            self._changed_during_read(ctx, [f"trigger {before.trigger} -> {trigger}"])
        ctx.check_cancelled()
        try:
            if index > 1 and trigger is None:
                # No safe fresh command for this sample. Leave a gap in the
                # series and check again, without assuming a settings change.
                reply = ""
                ctx.note(
                    f"No reading for sample {index}. The trigger type was unknown."
                )
            else:
                reply = self._reading_reply(ctx, latest, trigger, before.secondary.on)
        except AmbiguousIO as error:
            if not (
                latest
                and error.phase == "read"
                and error.command == "VAL?"
                and trigger != 1
                and "deadline" in error.detail
            ):
                raise
            # A blank display waits for the external trigger indefinitely.
            # A lost reply looks the same. The worker recovers the poisoned
            # link after this result. No more I/O here.
            ctx.note(
                f"No reading from VAL?. The display may be blank or the reply was lost ({error})."
            )
            reply = ""
        except InstrumentRefused as error:
            ctx.note(f"No reading ({error}).")
            reply = ""
        read_at = wall()
        parts = reply.split(",")
        if len(parts) > 2 or "\n" in reply:
            ctx.poison(f"Unexpected meter reading {reply!r}")
        values = [_parse_value(ctx, part.strip()) for part in parts]
        if ctx.transport.poisoned:
            state = before
        else:
            ctx.check_cancelled()
            state = self._configuration(
                ctx, self._number(ctx, "trigger"), sampling=True
            )
            state = self._observed(ctx, state)
            self._finish_read(ctx)
            if self._power_on_pending:
                raise ConfigurationChanged(
                    f"{self.unit.name} {POWERED_ON} during the read."
                )
            self._changed_during_read(ctx, _differences(before, state, sampling=True))

        # MIN, MAX and Touch Hold (DMM4020 p. 4-21) can keep an earlier
        # value on display even when a fresh measurement was requested.
        may_be_old = (
            state.modifiers is None
            or bool(state.modifiers & 0x07)
            or (latest and (trigger != 1 or state.trigger != 1))
        )
        readings = []
        sides: tuple[tuple[Display, DisplayState, int | None], ...] = (
            ("primary", state.primary, primary_range),
            ("secondary", state.secondary, secondary_range),
        )
        for n, (display, side, prior_range) in enumerate(sides):
            if n == len(values):
                if not side.on:
                    break
                values.append((None, None, "no_data"))
            value, unit, validity = values[n]
            if may_be_old or validity == "no_data" or side.range_code != prior_range:
                side = side.model_copy(update={"range_code": None})
            if unit is None and state.format == 1 and validity != "no_data":
                unit = _implied_unit(ctx.unit.profile, side.function)
            readings.append(
                Reading(
                    display=display,
                    function=side.function,
                    unit=unit,
                    range_code=side.range_code,
                    value=value,
                    validity=validity,
                    read_at=read_at,
                    sample_index=index,
                    acquisition="latest" if latest else "fresh",
                    may_be_arbitrarily_old=may_be_old,
                    wire_mode_as_sent=self.wire_mode_as_sent
                    if side.function == "OHMS"
                    else None,
                    modifiers=state.modifiers,
                    resolution=_resolution(ctx.unit.identity, state, side),
                )
            )
        return readings, _sampling_reference(before, state)

    # Writes, errors and recovery

    def before_write(self, ctx: SequenceContext, form: Form) -> None:
        """A write of the caller's may change what the comparison reads, so it must
        be read back before the next comparison, and Beamfind's change is never
        taken for the panel's: the sequence's own read-back (``snapshot``) or
        ``end_write`` reads it. The baseline is kept until then: a write that is
        refused, never goes or fails leaves it standing, and one never read back
        makes the next comparison fail closed. ``*TRG`` changes no setting: it
        takes no remote and costs no read-back."""
        if form.wire == TRIGGER_WIRE:
            # It changes no setting: no remote, and nothing to read back.
            self.settle(ctx, remote=False)
            return
        self.settle(ctx)
        self._take_remote(ctx)
        self._changed = ctx
        self._read_in = None
        self._unread = ctx

    def _take_remote(self, ctx: SequenceContext) -> None:
        """REMS for a change, unless the meter is held in remote already (it is
        never sent again then), the sequence only reads, or the trigger type is 4,
        5 or unknown (the panel's way out of remote in types 4 and 5 isn't its
        usual keys, and setters work in local). Recorded unknown before it; only
        once it is answered does the framing count as having taken remote."""
        frame, seen = self._frame, self._trigger
        if (
            self._entered is ctx
            or frame is None
            or frame[0] is not ctx
            or frame[1] not in ("setting", "approved")
            or ctx.unit.remote == "held"
            or seen is None
            or seen[0] is not ctx
            or seen[1] not in TRIGGER_TYPES
        ):
            return
        ctx.record_remote("unknown")
        with ctx.framing():
            ctx.send("remote")
        self._entered = ctx
        self._lost_one = False

    def direct_snapshot(self, ctx: SequenceContext, parsed: ParsedCommand) -> dict:
        """The direct set's first hook: its comparison, with REMS unless it is
        ``*TRG``; then ``snapshot``."""
        self.settle(ctx, remote=parsed.form.wire != TRIGGER_WIRE)
        return self.snapshot(ctx)

    def snapshot(self, ctx: SequenceContext) -> dict:
        """The comparison set as read now (once per sequence, unless written since),
        what couldn't be read unknown; it becomes the remembered configuration
        (``_remember``)."""
        self.settle(ctx)
        if self._read_in is not ctx or self._last_read is None:
            fresh = self._configuration(ctx, self._number(ctx, "trigger"))
            self._remember(ctx, fresh)
            if not _incomplete(fresh):
                self._unread = None
        return self._last_read.model_dump(mode="json")

    def _remember(self, ctx: SequenceContext, fresh: MeterConfiguration) -> None:
        """A read becomes the remembered configuration, except that a field read as
        unknown keeps its last known value (``_merged``): a change made on it
        while it couldn't be read is still a difference once it reads again. The
        read as it came is kept for this sequence's snapshot, unknowns and all."""
        self.remembered = _merged(self.remembered, fresh)
        self._last_read = fresh
        self._read_in = ctx

    def before_query(self, ctx: SequenceContext, parsed: ParsedCommand) -> None:
        """A reading query isn't sent until the stream is stopped (``check_wire``)."""
        self._check_reading(parsed.form)

    def _check_reading(self, form: Form) -> None:
        """Until the meter's stream is stopped, a query whose reply reads like a
        streamed reading (a reading, or the REL base) is refused, with nothing
        sent: the transport would set its reply aside as a stream line, and the
        query would seem to answer nothing."""
        if form.wire in READING_QUERIES and not self._stream_stopped:
            raise ToolError(
                f"{form.wire} wasn't sent: {self.unit.name}'s readings can't be told"
                " from a stream of readings it may send unasked until that is"
                " stopped",
                unit=self.unit.name,
                next_step=STREAM_STEPS,
            )

    def collect_errors(self, ctx: SequenceContext) -> list[str]:
        """The error bits in ``*ESR?`` (the one place it is read, so bit 7 here
        still voids the identity): each bit set but those an expected refusal in
        this sequence accounts for (``FUNC2?`` with no secondary sets bit 4)."""
        return self._error_lines(self._read_events(ctx))

    def _error_lines(self, bits: int) -> list[str]:
        unit = self.unit.name
        return [
            f"{unit}'s *ESR? showed {what}" for bit, what in ERROR_BITS if bits & bit
        ]

    def recover(self, ctx: SequenceContext, error: AmbiguousIO) -> Health:
        """The one recovery attempt after ambiguous I/O: Ctrl-C, then ``*IDN?``,
        through the worker's identity check. A change is never sent again, and what
        was remembered is kept. An open panel menu drops every command line but not
        Ctrl-C (bench 2026-12-13), so ``*IDN?`` answering says that no menu is open
        now. If a session held the meter in remote before this call, every setting
        is then read at once: only if each is as Beamfind last knew it does the hold
        stay (``_since_lost``); else it counts as a takeover, as it does when
        recovery fails (then also if one holds it now). Without a hold, the next
        sequence stops the stream again and compares.
        Anything that goes unanswered here raises DeviceGone, naming the panel menu,
        the power switch and the RS-232 settings: the meter is then absent, and the
        next call opens it again. It raises nothing else and never quarantines or
        wedges the meter, which bench_safe never visits and which mustn't block
        bench_restart."""
        unit = self.unit.name
        lost = error.command or "a command"
        held = ctx.remote_at_start == "held" and ctx.remote_hold() != "taken_back"
        why = None
        # The baseline stays: a write not yet read back is still owed
        # (``_unread``), so the next comparison judges it, and a panel change
        # since is still a difference.
        self._read_in = None
        self._due = None
        step = "Ctrl-C"
        try:
            ctx.clear()
            step = "*IDN?"
            ctx.query(IDN_ENTRY)
            transport = ctx.transport
            if transport is None or transport.poisoned:
                raise TransportError("the link is still out of step")
            # The panel may have turned the stream on meanwhile: it's stopped again
            # before anything is read.
            restart = getattr(transport, "start_stream_filter", None)
            if callable(restart):
                restart()
            self._stream_stopped = False
            self._setup_due = True
            if held:
                step = "the questions about its settings"
                why = self._since_lost(ctx, error)
        except Exception as e:  # every failure is DeviceGone
            if step == "Ctrl-C":
                what = f"{unit} didn't answer Ctrl-C"
            else:
                what = f"{unit} answered Ctrl-C but not {step}"
            gone = DeviceGone(
                f"{what} after {lost} lost its answer"
                f" ({type(e).__name__}: {e}): {GONE_STEPS}"
            )
            # A meter held in remote that drops lines (a menu the user opened
            # after taking the panel back) counts as a takeover here too.
            with contextlib.suppress(Exception):
                self._held_line_dropped(ctx, "a panel menu may be open", now=True)
            raise gone from e
        said = (
            f"{unit} lost the answer to {lost}. It answered Ctrl-C and *IDN? after"
            " that, so no panel menu is open now, though one may have been: an open"
            " menu drops command lines"
        )
        if why is not None:
            self._held_line_dropped(ctx, why)
            said += (
                f". That counts as the panel taken back: {why}. Changes to its"
                " settings wait for bench_reclaim"
            )
        elif held:
            said += (
                ". Every setting Beamfind compares still reads as before, so the"
                " session goes on"
            )
        ctx.note(said)
        return Health.OK

    def _since_lost(self, ctx: SequenceContext, error: AmbiguousIO) -> str | None:
        """Why an answer lost while a session held the meter counts as the panel
        taken back, or None if nothing speaks for that. Two in one hold do, as
        someone opening and closing menus loses more than one."""
        if self._unread is not None:
            return (
                "a change of Beamfind's wasn't read back yet, so one made at the panel"
                " couldn't be told from it"
            )
        if error.command == ESR_WIRE:
            # Reading it clears it, so a power cycle's bit can have gone with it.
            return "a power cycle may have been reported in that answer"
        if self._lost_one:
            return "it is the second answer lost in this hold"
        self._lost_one = True
        self._set_up_link(ctx)
        fresh = self._configuration(ctx, self._number(ctx, "trigger"))
        if changed := _differences(self.remembered, fresh):
            return f"its settings changed: {'; '.join(changed)}"
        if _merged(self.remembered, fresh) != fresh:
            return "not all of its settings could be read after that"
        return None

    def _held_line_dropped(
        self, ctx: SequenceContext, why: str, *, now: bool = False
    ) -> None:
        """A takeover (remote unknown) when a session held the meter in remote
        before this call (or, with ``now``, holds it now, as this call's own
        change may have left it) and it isn't taken back already."""
        held = ctx.remote_at_start == "held" or (now and ctx.unit.remote == "held")
        if held and ctx.remote_hold() != "taken_back":
            ctx.report_takeover(
                f"{self.unit.name} lost an answer while a session held it in remote:"
                f" {why}",
                remote="unknown",
            )

    def observe_reply(self, ctx: SequenceContext, entry_id: str, reply: str) -> None:
        """An ``*IDN?`` reply that begins with the command itself shows the meter
        echoes each line: the transport then drops the echo from every reply."""
        if entry_id != IDN_ENTRY:
            return
        # A suffix can first appear after the connection's initial notices.
        if self._serial_notice_due == ctx.unit.generation and isinstance(
            ctx.unit.identity, _ExtendedSerial
        ):
            self._serial_notice_due = None
            ctx.note(SERIAL_NOTE)
        if reply.split("\n", 1)[0].strip() == _ECHO:
            transport = ctx.transport
            if transport is not None and hasattr(transport, "echo"):
                transport.echo = True

    # The current path: direct sets, the probe, the record, and the two tools

    def before_direct(self, ctx: SequenceContext, parsed: ParsedCommand) -> None:
        """A direct set may change any setting: forget the remembered settings (the
        functions and range among them), the wire mode as last sent and the last
        probe; never the last readings, which are no setting, nor the mismatch
        record. The baseline is then owed a read-back (``_unread``), so a
        comparison never rests on what was forgotten, even if the set itself never
        goes. ``*TRG`` changes no setting: it forgets nothing and owes nothing."""
        if parsed.form.wire == TRIGGER_WIRE:
            return
        self.remembered = MeterConfiguration()
        self.wire_mode_as_sent = None
        self.last_probe = None
        self._read_in = None
        self._unread = ctx

    def jack_status(self, ctx: SequenceContext) -> JackStatus:
        """The current jack for the meter's status: as the bench file declares it;
        the last probe, with when it ran and what it found (never what the jack is
        now); and the mismatch record, loaded now if it wasn't (unreadable counts
        as recorded)."""
        found = self._mismatch_state(ctx)
        record = found.record
        if found.unreadable is not None:
            state = "unreadable"
        elif found.recorded(self.unit):
            state = "recorded"
        else:
            state = "none"
        shown = record if state != "none" else None
        return JackStatus(
            declared=self.unit.current_jack,
            last_probe=self.last_probe,
            mismatch=JackMismatch(
                state=state,
                current_jack=None if shown is None else shown.current_jack,
                wiring_date=None if shown is None else shown.wiring_date,
                recorded_at=None if shown is None else shown.recorded_at,
                saved=None if shown is None else found.saved,
                note="; ".join(found.notes) or None,
            ),
        )

    def _wall(self) -> float:
        services = self.services
        return services.wall() if services is not None else time.time()

    def _mismatch_state(self, ctx: SequenceContext) -> jack_record.Mismatch:
        """The mismatch record, loaded the first time it's needed, on the worker:
        what loading it found to say goes in this call's notes."""
        if self._mismatch is None:
            services = self.services
            state_dir = None if services is None else services.state_dir
            self._mismatch = jack_record.load(
                state_dir, self.unit, self._wall, type(self).current_jacks
            )
            for note in self._mismatch.notes:
                ctx.note(note)
        return self._mismatch

    def _bench(self, ctx: SequenceContext) -> Bench:
        recorded = self._mismatch_state(ctx).recorded(self.unit)
        return Bench(ctx.unit.profile, self.unit.current_jack, mismatch=recorded)

    def _record_mismatch(self, ctx: SequenceContext, probe: ProbeRecord) -> None:
        services = self.services
        state_dir = None if services is None else services.state_dir
        self._mismatch = jack_record.save(state_dir, self.unit, probe.probed_at)
        unit = self.unit.name
        ctx.note(
            f"{unit}'s current lead isn't in the 10 A jack the bench file declares"
            f" ({probe.detail}): a wiring mismatch is recorded, so entering a current"
            f" function goes through {unit}_current_path until the bench file's"
            " current_jack or wiring_date is corrected"
        )
        for note in self._mismatch.notes:
            ctx.note(note)

    def _probe(self, ctx: SequenceContext) -> ProbeRecord:
        """Probe the current jack (the DMM4020 profile only): in a primary DC or
        AC current function with no range-fixing modifier on, send the range only
        the 10 A jack allows (2 A), read RANGE1? back, read FUNC1? again, then put
        back the range or autorange it had, reading it back. Confirmed 10 A:
        accepted, read back and put back, in the function it started in.
        A bare !> in that function with nothing else blocking the range means
        the lead is in the mA jack or in neither. Only a declared 10 A jack
        makes that a mismatch, which is recorded. Anything else is
        inconclusive, saying what blocked it, and records nothing: an S key
        may recall a setup even in remote, so a function that changed during the
        probe makes its answer no proof.

        A probe that raises is kept as inconclusive first, so no earlier proof
        stands as the last probe. After a reply out of contract (read to its end:
        the link is still in step) it puts the range back if its own range went
        out, and is inconclusive; after ambiguous I/O nothing more is sent, and
        the error goes on."""
        seen = _ProbeSeen(when=self._wall())
        try:
            return self._probe_steps(ctx, seen)
        except ContractViolation as e:
            self._probe_done(ctx, seen, "inconclusive", f"a reply didn't fit ({e})")
            restore = None
            if seen.sent:
                restore = self._restore_range(ctx, seen.auto == 1, seen.fixed)
            detail = f"a reply didn't fit its contract ({e})"
            if seen.sent:
                detail += (
                    f"; putting back {seen.put_back} failed: {restore}"
                    if restore
                    else f"; {seen.put_back} put back"
                )
            return self._probe_done(ctx, seen, "inconclusive", detail)
        except BaseException as e:
            self._probe_done(
                ctx,
                seen,
                "inconclusive",
                f"the probe failed ({type(e).__name__}: {e})"
                + (
                    f", after RANGE {PROBE_RANGE.get(seen.function or '')} went out"
                    if seen.sent
                    else ""
                ),
            )
            raise

    def _probe_steps(self, ctx: SequenceContext, seen: _ProbeSeen) -> ProbeRecord:
        """The probe's steps (``_probe``), noting what it finds in ``seen``."""
        unit = self.unit.name
        if ctx.unit.profile != DMM4020_PROFILE:
            return self._probe_done(
                ctx, seen, "inconclusive", "the probe runs only on the DMM4020 profile"
            )
        function = seen.function = self._function(ctx, 1)
        code = PROBE_RANGE.get(function or "")
        if code is None:
            return self._probe_done(
                ctx,
                seen,
                "inconclusive",
                f"the primary display reads {function or 'unknown'}, not DC or AC"
                " current, where the probe runs",
            )
        modifiers = self._number(ctx, "modifier.query")
        blocked = None
        if modifiers is None:
            blocked = "MOD? couldn't be read"
        elif modifiers & REL:
            blocked = "REL fixes the range: clear REL first"
        elif modifiers & MINMAX:
            blocked = "MIN MAX fixes the range: clear MIN MAX first"
        if blocked is not None:
            return self._probe_done(ctx, seen, "inconclusive", blocked)
        seen.auto = self._number(ctx, "range.auto")
        if seen.auto == 0:
            seen.fixed = self._number(ctx, "range.query", {"n": 1})
        if seen.auto not in (0, 1) or (seen.auto == 0 and seen.fixed is None):
            return self._probe_done(
                ctx, seen, "inconclusive", "the range in use couldn't be read"
            )
        sent = f"RANGE {code}"
        try:
            seen.sent = True
            ctx.send("range.set", {"code": code})
        except InstrumentRefused as refused:
            seen.sent = False
            bare = refused.prompt == "!>" and not refused.lines
            if bare:
                # The bench's answer sets *ESR? bit 4: the error read doesn't
                # report it.
                self._expected_bits |= EXECUTION_ERROR
            moved = self._moved(ctx, function)
            if bare and moved is None:
                return self._probe_done(
                    ctx,
                    seen,
                    "mismatch"
                    if self.unit.current_jack == "10A"
                    else "10A range refused",
                    f"{sent} was refused (!>) in {function}: the lead is in the mA"
                    " jack or in neither",
                )
            return self._probe_done(
                ctx,
                seen,
                "inconclusive",
                moved
                or (
                    f"{sent} answered {refused.prompt}"
                    + (f" after {list(refused.lines)!r}" if refused.lines else "")
                ),
            )
        read = self._number(ctx, "range.query", {"n": 1})
        moved = self._moved(ctx, function)
        restore = self._restore_range(ctx, seen.auto == 1, seen.fixed)
        put_back = seen.put_back
        failed = f"; putting back {put_back} failed: {restore}" if restore else ""
        if moved is not None:
            return self._probe_done(
                ctx, seen, "inconclusive", f"{moved}, so {sent} proves nothing{failed}"
            )
        if read != code:
            return self._probe_done(
                ctx,
                seen,
                "inconclusive",
                f"{sent} was accepted but RANGE1? read {read}{failed}",
            )
        if restore is not None:
            return self._probe_done(
                ctx,
                seen,
                "inconclusive",
                f"{sent} was accepted, but putting back {put_back} failed"
                f" ({restore}): {unit} may be left on range {code}",
            )
        return self._probe_done(
            ctx,
            seen,
            "10A",
            f"{sent} was accepted in {function}, and {put_back} put back",
        )

    def _moved(self, ctx: SequenceContext, function: str | None) -> str | None:
        """None if the primary still reads ``function``, else what it reads."""
        again = self._function(ctx, 1)
        if again == function:
            return None
        return (
            f"the primary display changed from {function} to {again or 'unknown'}"
            " during the probe (an S key may recall a setup even in remote)"
        )

    def _probe_done(
        self, ctx: SequenceContext, seen: _ProbeSeen, outcome: ProbeOutcome, detail: str
    ) -> ProbeRecord:
        """The probe's outcome, kept as the last probe; a confirmed mismatch on a
        declared 10 A jack is recorded."""
        probe = ProbeRecord(
            outcome=outcome, function=seen.function, probed_at=seen.when, detail=detail
        )
        self.last_probe = probe
        if outcome == "mismatch" and self.unit.current_jack == "10A":
            self._record_mismatch(ctx, probe)
        return probe

    def _restore_range(
        self, ctx: SequenceContext, autorange: bool, fixed: int | None
    ) -> str | None:
        """Put back autorange, or the fixed range, and read it back: None if it
        held, else what went wrong."""
        try:
            if autorange:
                ctx.send("range.auto")
            else:
                ctx.send("range.set", {"code": fixed})
        except InstrumentRefused as refused:
            return f"refused ({refused.prompt})"
        auto = self._number(ctx, "range.auto")
        if autorange:
            return None if auto == 1 else f"AUTO? read {auto}"
        read = self._number(ctx, "range.query", {"n": 1})
        if auto == 0 and read == fixed:
            return None
        return f"AUTO? read {auto} and RANGE1? {read}"

    # meter_configure

    def configure_in(
        self, ctx: SequenceContext, args: ConfigureArgs
    ) -> ConfigureResult:
        """meter_configure: every step judged by the effect table before anything
        is sent, in the state it will run in (the displays read in this sequence,
        carried forward by each earlier step); then each sent in order, read back,
        with the probes the table asks for. A step the table doesn't call
        CONFIGURE refuses the call with nothing sent, naming meter_current_path."""
        unit = self.unit.name
        with self.changing(ctx) as found:
            before = self._read_now(ctx)
            displays = _displays(before)
            profile = ctx.unit.profile
            try:
                # A primary function change clears the modifiers before they apply.
                modifiers = (
                    0
                    if args.function is not None
                    and args.display == "primary"
                    and args.function != displays.primary
                    else before.modifiers
                )
                steps = self._configure_steps(
                    ctx, args, displays, profile, modifiers, before.db_ref
                )
            except ToolError as refused:
                if profile == FLUKE45_PROFILE and (
                    displays.current or args.function in DC_AC_CURRENT | {"AACDC"}
                ):
                    _add_range_table(refused)
                raise
            if any(_rests_on_jack(step.op) for step in steps):
                bench = self._bench(ctx)
            else:
                bench = Bench(profile, self.unit.current_jack, mismatch=True)
            judgements = judge_steps([step.op for step in steps], displays, bench)
            state = displays
            for step, judged in zip(steps, judgements, strict=True):
                self._refuse_unless_ordinary(step, judged, state, profile)
                state = after(step.op, state)
            planned = list(zip(steps, judgements, strict=True))
            sent: list[str] = []
            probes: list[ProbeRecord] = []
            stopped = None
            state = displays
            with ctx.report_writes_on_error():
                for step, judged in planned:
                    expected = after(step.op, state)
                    if "before" in judged.probe:
                        probe = self._probe(ctx)
                        probes.append(probe)
                        if probe.outcome != "10A":
                            raise ToolError(
                                "Beamfind couldn't confirm the 10 A jack, so it"
                                f" didn't send {step.text} ({probe.outcome}:"
                                f" {probe.detail}).",
                                unit=unit,
                                next_step=(
                                    "Check the wiring before approving the change"
                                    f" with {unit}_current_path."
                                ),
                            )
                    count = len(sent)
                    stopped = self._run_step(ctx, step, sent, expected)
                    # An entry the meter took is probed even if its read-back differs:
                    # the circuit may be closed, and a mismatch must still be found.
                    if len(sent) > count and "after" in judged.probe:
                        probe = self._probe(ctx)
                        probes.append(probe)
                        if probe.outcome != "10A":
                            stopped = _joined(
                                stopped,
                                _entry_warning(unit, step, probe)
                                + f" Use {unit}_current_path if approval is needed.",
                            )
                    if stopped is not None:
                        break
                    state = expected
                # The read-back too: a failure in it still says what was sent.
                after_read = self._read_back(ctx)
            if stopped is None and sent:
                stopped = _settings_as_asked(args, after_read)
        notes = _found_notes(unit, found)
        if stopped is not None:
            notes.append(
                f"{unit}_configure stopped: {stopped}"
                f" (requested settings accepted: {sent or 'none'})"
            )
        return ConfigureResult(
            before=before,
            after=after_read,
            sent=sent,
            probes=probes,
            stopped=stopped,
            notes=notes,
        )

    def _refuse_unless_ordinary(
        self, step: _Step, judged: Judgement, state: Displays, profile: str | None
    ) -> None:
        """Refuse, with nothing sent, a step the table doesn't call CONFIGURE (one
        resting on a probe counts as CONFIGURE until the probe runs)."""
        if judged.effect is Effect.CONFIGURE:
            return
        unit = self.unit.name
        if judged.effect is Effect.FORBIDDEN:
            raise ToolError(
                f"{step.text} is refused on every route: trigger types 4 and 5 listen"
                " on the rear trigger input, which nothing here drives. No requested"
                " setting was sent",
                unit=unit,
                next_step="use trigger type 1, 2 or 3",
            )
        if judged.unread:
            raise ToolError(
                "No requested settings were sent. Beamfind couldn't check how"
                f" {step.text} would affect the current path because a display"
                f" function couldn't be read (primary {state.primary or 'unknown'},"
                f" secondary {state.secondary or 'unknown'})."
                + (f" {RANGE_TABLE_SENTENCE}" if profile == FLUKE45_PROFILE else ""),
                unit=unit,
                next_step=(
                    f"Check {unit}_status and retry once both functions are known."
                    f" Use {unit}_current_path for changes that need approval."
                ),
            )
        why = "; ".join(judged.rows) or "no ordinary case covers it"
        unmet = "; ".join(f"not met: {jack_condition(c)}" for c in judged.unmet)
        what = (
            f"{step.text} would change {unit}'s current path ({why}"
            + (f"; {unmet}" if unmet else "")
            + "), so no requested setting was sent"
        )
        next_step = f"use {unit}_current_path, which asks the user"
        if (
            profile == FLUKE45_PROFILE
            and isinstance(step.op, RangeOp)
            and step.op.op in NO_MARKED_ROUTE
            and state.current
        ):
            # meter_current_path can't send it either: only the panel, or
            # leaving current first, does it.
            next_step = (
                f"On the Fluke 45 profile, Beamfind can't send {step.text.split()[0]}"
                " while either display measures current. Use the meter's panel or"
                f" leave current measurement with {unit}_current_path first."
            )
        if profile == FLUKE45_PROFILE:
            what += f". {RANGE_TABLE_SENTENCE}"
        raise ToolError(what, unit=unit, next_step=next_step)

    def _run_step(
        self, ctx: SequenceContext, step: _Step, sent: list[str], expected: Displays
    ) -> str | None:
        """Send one step and read it back: its own setting, and both displays,
        which the next step was judged by (an S key may recall a setup even in
        remote). None if it did what it was expected to, else why the call
        stops."""
        try:
            ctx.send(step.entry, step.args)
        except InstrumentRefused as refused:
            if refused.prompt == "!>" and not refused.lines:
                self._expected_bits |= EXECUTION_ERROR
            return f"{self.unit.name} refused {step.text} ({refused.prompt})"
        sent.append(step.text)
        if isinstance(step.op, Wires):
            self.wire_mode_as_sent = step.op.wires
        problems = [] if step.check is None else [step.check(self, ctx)]
        read = Displays(
            self._known(self._function(ctx, 1)), self._known(self._function(ctx, 2))
        )
        if read != expected:
            problems.append(
                f"the displays read primary {read.primary or 'unknown'}, secondary"
                f" {read.secondary or 'unknown'}, not primary {expected.primary},"
                f" secondary {expected.secondary}"
            )
        found = [problem for problem in problems if problem is not None]
        return f"after {step.text}, {'; '.join(found)}" if found else None

    def _read_now(self, ctx: SequenceContext) -> MeterConfiguration:
        """The settings as this sequence read them (the comparison, after
        ``settle``), as they came: what couldn't be read is unknown, never a
        value remembered from before."""
        self.snapshot(ctx)
        assert self._last_read is not None
        return self._last_read

    def _read_back(self, ctx: SequenceContext) -> MeterConfiguration:
        """The settings read back after this sequence's writes (``snapshot`` reads
        again once anything was written), as they came. A read-back with a field
        unknown leaves the read-back owed (``_unread``)."""
        self.snapshot(ctx)
        assert self._last_read is not None
        return self._last_read

    def _catalog(self) -> Catalog:
        return _family_catalog(type(self).catalog_path())

    def _step(
        self,
        op: Operation,
        entry: str,
        args: dict | None,
        check: _Check | None,
        profile: str | None,
    ) -> _Step:
        """A step, refused with nothing sent if the meter's profile lacks its
        command (the catalog's on_<profile> predicates) or its value."""
        unit = self.unit.name
        try:
            form = self._catalog().entry(entry).set
        except KeyError:
            form = None
        if form is None:
            raise ToolError(
                f"{unit} has no command for that ({entry}); no requested setting was sent",
                unit=unit,
            )
        lacks = ON_FLUKE45 if profile == FLUKE45_PROFILE else ON_DMM4020
        if profile not in PROFILES:
            raise ToolError(
                f"{unit}'s profile isn't identified, so no requested setting was sent",
                unit=unit,
            )
        if lacks in form.refuse_when:
            raise ToolError(
                f"{form.wire.split('{')[0]} wasn't sent:"
                f" {for_unit(form.refuse_when[lacks], unit)}",
                unit=unit,
            )
        threshold = (args or {}).get("threshold")
        if (
            HOLD_BEYOND_PROFILE in form.refuse_when
            and profile == FLUKE45_PROFILE
            and isinstance(threshold, int)
            and threshold > FLUKE45_HOLD_MAX
        ):
            raise ToolError(
                f"HOLDTHRESH {threshold} wasn't sent:"
                f" {form.refuse_when[HOLD_BEYOND_PROFILE]}",
                unit=unit,
            )
        return _Step(op, entry, args, render(form, args or {}), check)

    def _function_step(self, display: str, function: str, profile: str | None) -> _Step:
        if display == "primary":
            return self._step(
                Function("primary", function),
                f"function.{function.lower()}",
                None,
                None,  # the displays' read-back covers it
                profile,
            )
        if function == OFF:
            entry = "secondary.clear"
        else:
            entry = f"secondary.{function.lower()}"
            if entry not in {e.id for e in self._catalog().entries}:
                raise ToolError(
                    f"{self.unit.name}'s secondary display can't show {function};"
                    " no requested setting was sent",
                    unit=self.unit.name,
                )
        return self._step(
            Function("secondary", function),
            entry,
            {"d": 2},
            None,  # the displays' read-back covers it
            profile,
        )

    def _configure_steps(
        self,
        ctx: SequenceContext,
        args: ConfigureArgs,
        displays: Displays,
        profile: str | None,
        modifiers: int | None,
        db_ref: int | None,
    ) -> list[_Step]:
        """The call's steps, in the fixed order: the function change (left out,
        with a note, when the display already has it), the wire mode, any DBCLR,
        range or autorange, rate, the modifiers, the trigger. ``modifiers`` and
        ``db_ref`` are as read at the start (the modifiers 0 when a primary
        function change will clear them)."""
        unit = self.unit.name
        steps: list[_Step] = []
        wanted: tuple[str, str] | None = None
        if args.function is not None:
            wanted = (args.display, args.function)
        elif args.clear_secondary:
            wanted = ("secondary", OFF)
        if wanted is not None:
            display, function = wanted
            if getattr(displays, display) == function:
                ctx.note(
                    f"{unit}'s {display} display is already {function}, so no"
                    " function change was sent"
                )
            else:
                steps.append(self._function_step(display, function, profile))
        step = functools.partial(self._step, profile=profile)
        if args.wires is not None:
            steps.append(
                step(Wires(args.wires), "function.wires", {"n": args.wires}, None)
            )
        # DBCLR also clears REL and MIN MAX (p. 4-19), which can restore autorange:
        # it goes before the range step, so nothing it resets is set earlier.
        clear, enter = self._db_switch(args, modifiers, db_ref)
        if clear:
            steps.append(
                step(
                    RangeOp("DBCLR"),
                    "modifier.dbclr",
                    None,
                    _check_bits(DB | DBPOWER | FIXES_RANGE, 0),
                )
            )
        if args.range is not None:
            steps.append(
                step(
                    RangeOp("RANGE"),
                    "range.set",
                    {"code": args.range},
                    _check_range(args.range),
                )
            )
        elif args.autorange is True:
            steps.append(step(RangeOp("AUTO"), "range.auto", None, _check_auto(1)))
        elif args.autorange is False:
            steps.append(step(RangeOp("FIXED"), "range.fixed", None, _check_auto(0)))
        if args.rate is not None:
            steps.append(
                step(
                    Rate(args.rate),
                    "rate",
                    {"speed": args.rate},
                    _check_rate(args.rate),
                )
            )
        # Compare before Touch Hold: COMP turns Touch Hold on, and COMPCLR
        # clears it (p. 4-24), so a hold asked for goes after them.
        if args.compare_high is not None:
            steps.append(
                step(
                    Neutral("COMPHI"),
                    "compare.high",
                    {"value": args.compare_high},
                    None,
                )
            )
        if args.compare_low is not None:
            steps.append(
                step(
                    Neutral("COMPLO"), "compare.low", {"value": args.compare_low}, None
                )
            )
        if args.compare is not None:
            entry = "compare" if args.compare else "compare.clear"
            steps.append(
                step(
                    Neutral(entry),
                    entry,
                    None,
                    _check_bits(COMP, COMP if args.compare else 0),
                )
            )
        if args.hold_threshold is not None:
            steps.append(
                step(
                    Neutral("HOLDTHRESH"),
                    "modifier.holdthresh",
                    {"threshold": args.hold_threshold},
                    _check_number("modifier.holdthresh", args.hold_threshold),
                )
            )
        if args.hold is not None:
            entry = "modifier.hold" if args.hold else "modifier.holdclr"
            steps.append(
                step(
                    Neutral(entry),
                    entry,
                    None,
                    _check_bits(HOLD, HOLD if args.hold else 0),
                )
            )
        if args.db_ref is not None:
            steps.append(
                step(
                    Neutral("DBREF"),
                    "modifier.dbref",
                    {"code": args.db_ref},
                    _check_number("modifier.dbref", args.db_ref),
                )
            )
        if enter is not None:
            op, entry, bit = enter
            steps.append(step(RangeOp(op), entry, None, _check_bits(DB | DBPOWER, bit)))
        if args.rel_base is not None:
            steps.append(
                step(
                    RangeOp("RELSET"),
                    "modifier.relset",
                    {"base": args.rel_base},
                    _check_bits(REL, REL),
                )
            )
        elif args.rel is not None:
            op, entry = (
                ("REL", "modifier.rel") if args.rel else ("RELCLR", "modifier.relclr")
            )
            steps.append(
                step(RangeOp(op), entry, None, _check_bits(REL, REL if args.rel else 0))
            )
        if args.minmax is not None:
            op, entry, bits = {
                "min": ("MIN", "modifier.min", MIN),
                "max": ("MAX", "modifier.max", MAX),
                "both": ("MNMX", "modifier.mnmx", MINMAX),
                "off": ("MMCLR", "modifier.mmclr", 0),
            }[args.minmax]
            steps.append(step(RangeOp(op), entry, None, _check_bits(MINMAX, bits)))
        if args.trigger is not None:
            steps.append(self._trigger_step(args.trigger, profile))
        return steps

    def _db_switch(
        self, args: ConfigureArgs, modifiers: int | None, db_ref: int | None
    ) -> tuple[bool, tuple[str, str, int] | None]:
        """The dB switch, decided whole before anything is sent: whether DBCLR goes
        (asked for, or the way from dB to dB power or back, as neither turns the
        other off, p. 4-19), and the entry to send after it, if any. Refused with
        nothing sent where the meter would refuse it or it would clear something
        unasked: dB power on a reference other than 2, 4, 8 or 16 ohms, dB or dB
        power while MOD? couldn't be read, or a switch while REL or MIN MAX is on
        (DBCLR clears them too) unless the call sets it again."""
        unit = self.unit.name
        if args.db is None:
            return False, None
        if args.db == "off":
            return True, None
        if args.db == "power":
            ref = args.db_ref if args.db_ref is not None else db_ref
            if ref not in DB_POWER_REFS:
                found = "couldn't be read" if ref is None else f"is DBREF {ref}"
                raise ToolError(
                    "dB power needs a reference impedance of 2, 4, 8 or 16 ohms"
                    f" (DBREF 1 to 4, p. 4-19), and {unit}'s reference {found}, so"
                    " it would refuse DBPOWER; no requested setting was sent",
                    unit=unit,
                    next_step="give db_ref 1 to 4 in the same call",
                )
            enter, other = ("DBPOWER", "modifier.dbpower", DBPOWER), DB
        else:
            enter, other = ("DB", "modifier.db", DB), DBPOWER
        if modifiers is None:
            raise ToolError(
                f"{unit}'s modifiers (MOD?) couldn't be read just now, so whether"
                f" {enter[0]} needs DBCLR first (p. 4-19) isn't known; no requested"
                " setting was sent",
                unit=unit,
                next_step=f"read {unit}_status, then try again",
            )
        if not modifiers & other:
            return False, enter
        lost = [
            name
            for bit, name, asked in (
                (REL, "REL", args.rel is not None or args.rel_base is not None),
                (MINMAX, "MIN MAX", args.minmax is not None),
            )
            if modifiers & bit and not asked
        ]
        if lost:
            raise ToolError(
                f"switching {unit} between dB and dB power needs DBCLR first"
                " (DMM4020 p. 4-19, F45 p. 5-23), which also clears"
                f" {' and '.join(lost)}, on now; no requested setting was sent",
                unit=unit,
                next_step=(
                    f"ask for {' and '.join(lost)} in the same call to set it"
                    " again after, or clear it first"
                ),
            )
        return True, enter

    def _trigger_step(self, trigger: int, profile: str | None) -> _Step:
        """The trigger type's step. Types 4 and 5 never render (the catalog takes 1
        to 3): the table refuses them, with nothing sent."""
        if trigger not in TRIGGER_TYPES:
            return _Step(
                Trigger(trigger),
                "trigger",
                {"type": trigger},
                f"TRIGGER {trigger}",
                None,
            )
        return self._step(
            Trigger(trigger),
            "trigger",
            {"type": trigger},
            _check_number("trigger", trigger),
            profile,
        )

    # meter_current_path

    def current_path_in(
        self, ctx: SequenceContext, args: CurrentPathArgs
    ) -> CurrentPathResult:
        """meter_current_path: identity and the power-on bit, the comparison, then
        the expected displays and every argument checked against reads made in
        this sequence and the bench file; then the commit, which journals the
        intent; then the change, read back, and after an entry to DC or AC current
        on a declared 10 A jack, the probe. Nothing it asks for is sent before the
        commit, and no probe runs before it."""
        unit = self.unit.name
        try:
            with self.changing(ctx) as found:
                profile = ctx.unit.profile
                tail = f" {RANGE_TABLE_SENTENCE}" if profile == FLUKE45_PROFILE else ""
                before = self._read_now(ctx)
                displays = _displays(before)
                expect = Displays(args.expect.primary, args.expect.secondary)
                if expect != displays:
                    raise ToolError(
                        f"{unit}_current_path wasn't sent: expect says primary"
                        f" {expect.primary}, secondary {expect.secondary}, but {unit}"
                        f" reads primary {displays.primary or 'unknown'}, secondary"
                        f" {displays.secondary or 'unknown'}.{tail}",
                        unit=unit,
                        next_step="check the meter's state, then call again with expect as read",
                    )
                steps = self._current_path_steps(args, displays, profile)
                final = displays
                for step in steps:
                    final = after(step.op, final)
                path = reckon_path(displays, final, [step.op for step in steps])
                if path is None:
                    raise ToolError(
                        f"{unit}_current_path wasn't sent: this change leaves the"
                        f" meter's current path untouched.{tail}",
                        unit=unit,
                        next_step=f"use {unit}_configure, which needs no approval",
                    )
                recorded = self._mismatch_state(ctx).recorded(self.unit)
                wrong = []
                if args.current_path != path:
                    wrong.append(f"current_path is {path!r}, not {args.current_path!r}")
                if args.jack != self.unit.current_jack:
                    wrong.append(
                        f"jack is {self.unit.current_jack!r} (the bench file's"
                        f" current_jack), not {args.jack!r}"
                    )
                if args.wiring_mismatch != recorded:
                    wrong.append(
                        f"wiring_mismatch is {str(recorded).lower()}, not"
                        f" {str(args.wiring_mismatch).lower()}"
                    )
                if args.profile != profile:
                    wrong.append(f"profile is {profile!r}, not {args.profile!r}")
                if wrong:
                    raise ToolError(
                        f"{unit}_current_path wasn't sent: {'; '.join(wrong)}.{tail}",
                        unit=unit,
                        next_step="call again with the right values, if the change is still wanted",
                    )
                texts = [step.text for step in steps]
                op_id = ctx.commit(
                    Effect.ENERGIZE,
                    {
                        "sends": texts,
                        "current_path": path,
                        "displays": {
                            "primary": displays.primary,
                            "secondary": displays.secondary,
                        },
                        "jack": self.unit.current_jack,
                        "wiring_mismatch": recorded,
                        "profile": profile,
                    },
                    values={},
                )
                with ctx.report_writes_on_error():
                    sent: list[str] = []
                    stopped = None
                    probe = None
                    state = displays
                    for step in steps:
                        count = len(sent)
                        stopped = self._run_step(ctx, step, sent, after(step.op, state))
                        entered = (
                            isinstance(step.op, Function)
                            and step.op.display == "primary"
                            and step.op.function in DC_AC_CURRENT
                            and state.primary != step.op.function
                        )
                        state = after(step.op, state)
                        # An entry the meter took is probed even if its read-back differs.
                        if (
                            len(sent) > count
                            and entered
                            and self.unit.current_jack == "10A"
                            and profile == DMM4020_PROFILE
                        ):
                            probe = self._probe(ctx)
                            if probe.outcome == "mismatch" and recorded:
                                # The approval said a mismatch was recorded: the probe
                                # confirms it (recorded again), and the call goes on.
                                ctx.note(
                                    f"the probe after {step.text} confirmed the wiring"
                                    " mismatch this call was approved with, so it went"
                                    " on"
                                )
                            elif probe.outcome != "10A":
                                stopped = _joined(
                                    stopped,
                                    _entry_warning(unit, step, probe),
                                )
                        if stopped is not None:
                            break
                    if stopped is not None:
                        ctx.set_outcome(
                            "unknown" if sent else "failed",
                            {"stopped": stopped, "sent": sent},
                        )
                    # The read-back too: a failure in it still says what was sent.
                    after_read = self._read_back(ctx)
        except ToolError as refused:
            # On the Fluke 45 profile every refusal says where range names come
            # from, those of the call's start (a power-up, a takeover) too.
            if ctx.unit.profile == FLUKE45_PROFILE:
                _add_range_table(refused)
            raise
        notes = _found_notes(unit, found)
        if stopped is not None:
            notes.append(
                f"{unit}_current_path stopped: {stopped}"
                f" (requested settings accepted: {sent or 'none'})"
            )
        if tail:
            notes.append(tail.strip())
        return CurrentPathResult(
            before=before,
            after=after_read,
            current_path=path,
            sent=sent,
            probe=probe,
            op_id=op_id,
            stopped=stopped,
            notes=notes,
        )

    def _current_path_steps(
        self, args: CurrentPathArgs, displays: Displays, profile: str | None
    ) -> list[_Step]:
        """The call's steps, in meter_configure's order: a function change (left
        out when the display already has it) or a clear, then range or autorange,
        then rate."""
        steps: list[_Step] = []
        if args.function is not None:
            if getattr(displays, args.display) != args.function:
                steps.append(self._function_step(args.display, args.function, profile))
        elif args.clear == "secondary":
            if displays.secondary != OFF:
                steps.append(self._function_step("secondary", OFF, profile))
        elif args.clear is not None:
            op, entry, mask = {
                "rel": ("RELCLR", "modifier.relclr", REL),
                "minmax": ("MMCLR", "modifier.mmclr", MINMAX),
                "db": ("DBCLR", "modifier.dbclr", DB | DBPOWER | FIXES_RANGE),
            }[args.clear]
            steps.append(
                self._step(RangeOp(op), entry, None, _check_bits(mask, 0), profile)
            )
        if args.range is not None:
            steps.append(
                self._step(
                    RangeOp("RANGE"),
                    "range.set",
                    {"code": args.range},
                    _check_range(args.range),
                    profile,
                )
            )
        elif args.autorange:
            steps.append(
                self._step(RangeOp("AUTO"), "range.auto", None, _check_auto(1), profile)
            )
        if args.rate is not None:
            steps.append(
                self._step(
                    Rate(args.rate),
                    "rate",
                    {"speed": args.rate},
                    _check_rate(args.rate),
                    profile,
                )
            )
        return steps


def _real(text: str | None) -> float | None:
    try:
        value = float(text) if text is not None else None
    except ValueError:
        return None
    return value if value is not None and math.isfinite(value) else None


def _incomplete(read: MeterConfiguration) -> bool:
    """Whether a field of the comparison set that every state answers read as
    unknown: the functions, the autorange flag, the rate, the trigger type, the
    modifiers and the format (not the range, which moves with autorange, nor the
    modifiers' values or the REL base, which a profile may not read)."""
    return None in (
        read.primary.function,
        read.primary.autorange,
        read.secondary.on,
        read.rate,
        read.trigger,
        read.modifiers,
        read.format,
    )


def _merged(old: MeterConfiguration, new: MeterConfiguration) -> MeterConfiguration:
    """``new``, with each field it has unknown taken from ``old``."""

    def kept(before, after):
        return before if after is None else after

    primary = new.primary.model_copy(
        update={
            name: kept(getattr(old.primary, name), getattr(new.primary, name))
            for name in ("function", "range_code", "autorange")
        }
    )
    return new.model_copy(
        update={
            "primary": primary,
            "secondary": old.secondary if new.secondary.on is None else new.secondary,
            **{
                name: kept(getattr(old, name), getattr(new, name))
                for name in (
                    "rate",
                    "trigger",
                    "modifiers",
                    "format",
                    "hold_threshold",
                    "db_ref",
                    "rel_base",
                )
            },
        }
    )


def _sampling_reference(
    before: MeterConfiguration, observed: MeterConfiguration
) -> MeterConfiguration:
    """Retain the first evidence of each setting for this series alone.

    An unanswered query must neither hide a subsequent change nor supply
    the missing field of a reading. Only pair a fixed code with a fixed
    flag observed at the same time.
    """
    old, new = before.primary, observed.primary
    auto = new.autorange if old.autorange is None else old.autorange
    fixed = old.range_code if old.autorange is False else None
    if fixed is None and new.autorange is False:
        fixed = new.range_code
    return MeterConfiguration(
        primary=DisplayState(
            on=True,
            function=old.function or new.function,
            autorange=auto,
            range_code=fixed,
        ),
        secondary=observed.secondary
        if before.secondary.on is None
        else before.secondary,
        rate=before.rate or observed.rate,
        trigger=before.trigger or observed.trigger,
    )


def _differences(
    old: MeterConfiguration, new: MeterConfiguration, *, sampling: bool = False
) -> list[str]:
    """What differs between two readings of the comparison set, where both are
    known: the functions, the autorange flag, the range only when fixed (an
    autoranging range moves with the signal), and the rest of the set."""
    found = []

    def differ(name: str, before: object, after: object) -> None:
        if before is not None and after is not None and before != after:
            found.append(f"{name} {before} -> {after}")

    differ("function", old.primary.function, new.primary.function)
    if old.secondary.on is not None and new.secondary.on is not None:
        before = old.secondary.function if old.secondary.on else "off"
        after = new.secondary.function if new.secondary.on else "off"
        differ("secondary", before, after)
    differ("autorange", old.primary.autorange, new.primary.autorange)
    if old.primary.autorange is False and new.primary.autorange is False:
        differ("range", old.primary.range_code, new.primary.range_code)
    differ("rate", old.rate, new.rate)
    differ("trigger", old.trigger, new.trigger)
    if sampling:
        return found
    for name in (
        "modifiers",
        "format",
        "hold_threshold",
        "db_ref",
        "rel_base",
    ):
        differ(name.replace("_", " "), getattr(old, name), getattr(new, name))
    return found


def _parse_value(
    ctx: SequenceContext, part: str
) -> tuple[float | None, str | None, Validity]:
    """Check the reply before another send. The sign, exponent and space
    in the underload spelling matter (Fluke 45 pp. 3-7, A-7)."""
    if not part:
        return None, None, "no_data"
    match = _VALUE.fullmatch(part)
    if not match:
        ctx.poison(f"Unexpected meter reading {part!r}")
    number, unit = match.groups()
    if number == "+1 E-9":
        return None, unit, "underload"
    value = _real(number.replace(" ", ""))
    if value is None:
        ctx.poison(f"Invalid number in meter reading {part!r}")
    # DMM4020 p. 4-9. The bench gave +1E+9 without a decimal point.
    if abs(value) == 1e9:
        return None, unit, "overload"
    return value, unit, "ok"


def _implied_unit(profile: str | None, function: str | None) -> str | None:
    # Format 2 spellings seen on the DMM4020, including OHMS in continuity.
    # A Fluke 45 gives volts in continuity (its manual p. 5-28).
    if function == "CONT":
        return "VDC" if profile == FLUKE45_PROFILE else "OHMS"
    if function == "DIODE":
        return "VDC"
    if function == "FREQ":
        return "HZ"
    return function


# Powers of ten giving one count in base units, by range code from 1.
# DMM4020 pp. 1-16 to 1-20, 4-22. Rates M and F lose one digit.
_DMM_S = {
    "VDC": (-6, -5, -4, -3, -2),
    "VAC": (-6, -5, -4, -3, -2),
    "ADC": (-9, -8, -7, -6, -5, -4),
    "AAC": (-7, -6, -5, -4),
    "OHMS": (-3, -2, -1, 0, 1, 2, 3),
}
# Fluke 45 pp. 3-6, 3-7 and 5-25. Some range codes change meaning with
# the rate. F uses M's ranges with one digit fewer.
_F45_S = {
    "VDC": (-6, -5, -4, -3, -2),
    "VAC": (-6, -5, -4, -3, -2),
    "ADC": (-7, -6, -4),
    "AAC": (-7, -6, -4),
    "OHMS": (-3, -2, -1, 0, 1, 2, 5),
}
_F45_M = {
    "VDC": (-5, -4, -3, -2, -1),
    "VAC": (-5, -4, -3, -2, -1),
    "ADC": (-6, -5, -3),
    "AAC": (-6, -5, -3),
    "OHMS": (-2, -1, 0, 1, 2, 3, 5),
}
# DMM4020 in Fluke 45 mode (bench, 2026-12-20). Only DC at S was measured.
_EMULATED_CURRENT_S = {"ADC": (-7, -6, -5, -4)}


def _resolution(
    identity: Identity | None, state: MeterConfiguration, side: DisplayState
) -> float | None:
    if identity is None or not isinstance(identity.row, MeterModelRow):
        return None
    profile = identity.row.profile
    rate, code, function = state.rate, side.range_code, side.function
    if rate is None or code is None or function is None or state.modifiers != 0:
        return None
    if profile == DMM4020_PROFILE:
        if function in ("CONT", "DIODE") and code == 1 and rate == "F":
            return 0.01 if function == "CONT" else 0.0001
        table, shift = _DMM_S, 0 if rate == "S" else 1
    elif profile == FLUKE45_PROFILE:
        if identity.firmware == "2.5 D2.0" and function in DC_AC_CURRENT:
            if rate != "S":
                return None
            table, shift = _EMULATED_CURRENT_S, 0
        else:
            table, shift = (_F45_S if rate == "S" else _F45_M), 1 if rate == "F" else 0
    else:
        return None
    # No reliable count size for frequency or for a range we cannot map.
    counts = table.get(function, ())
    if not 1 <= code <= len(counts):
        return None
    return 10.0 ** (counts[code - 1] + shift)


# --- The current path's helpers ----------------------------------------------------

# A step's read-back: what differs from what it was expected to do, or None.
type _Check = Callable[[Fluke45Family, SequenceContext], str | None]


@dataclass(frozen=True)
class _Step:
    """One step of a settings call: the table's operation, the catalog entry and
    arguments that send it, its text as sent, and its read-back (None where the
    meter can't read the setting back)."""

    op: Operation
    entry: str
    args: dict | None
    text: str
    check: _Check | None


@dataclass
class _ProbeSeen:
    """What a probe has found so far: when it began, the function it runs in, the
    range it found (autorange, or the fixed range), and whether its own range
    command went out."""

    when: float
    function: str | None = None
    auto: int | None = None
    fixed: int | None = None
    sent: bool = False

    @property
    def put_back(self) -> str:
        return "autorange" if self.auto == 1 else f"range {self.fixed}"


@functools.cache
def _family_catalog(path) -> Catalog:
    return load_catalog(path)


def jack_condition(condition: str) -> str:
    return CONDITIONS.get(condition, condition)


def _settings_as_asked(args: ConfigureArgs, read: MeterConfiguration) -> str | None:
    """None if the settings read back after a configure call are every one it
    asked for that reads back, else what differs: a later step can undo an
    earlier one. The wire mode, the compare limits and the REL base aren't
    compared (the first can't be read back, the others have no read-back of
    their own here)."""
    found: list[str] = []
    if args.function is not None:
        display = getattr(read, args.display)
        if display.function != args.function:
            found.append(
                f"the {args.display} display read {display.function or 'unknown'},"
                f" not {args.function}"
            )
    elif args.clear_secondary and read.secondary.on is not False:
        found.append("the secondary display didn't read off")
    primary = read.primary
    if args.range is not None and (
        primary.autorange is not False or primary.range_code != args.range
    ):
        found.append(
            f"the range read {primary.range_code} with autorange"
            f" {primary.autorange}, not range {args.range} fixed"
        )
    if args.autorange is not None and primary.autorange != args.autorange:
        found.append(f"autorange read {primary.autorange}, not {args.autorange}")
    for name, value in (
        ("rate", args.rate),
        ("hold_threshold", args.hold_threshold),
        ("db_ref", args.db_ref),
        ("trigger", args.trigger),
    ):
        if value is not None and getattr(read, name) != value:
            found.append(f"{name} read {getattr(read, name)}, not {value}")
    modifiers = _modifiers_as_asked(args, read)
    if modifiers is not None:
        found.append(modifiers)
    if not found:
        return None
    return f"after the last step, {'; '.join(found)}"


def _modifiers_as_asked(args: ConfigureArgs, read: MeterConfiguration) -> str | None:
    """None if the modifiers read back after a configure call are the ones it
    asked for, else what differs."""
    mask = bits = 0

    def want(field_mask: int, field_bits: int) -> None:
        nonlocal mask, bits
        mask = mask & ~field_mask | field_mask
        bits = bits & ~field_mask | field_bits

    if args.db is not None:
        want(DB | DBPOWER, {"db": DB, "power": DBPOWER, "off": 0}[args.db])
    if args.rel_base is not None or args.rel is not None:
        want(REL, REL if args.rel_base is not None or args.rel else 0)
    if args.minmax is not None:
        want(MINMAX, {"min": MIN, "max": MAX, "both": MINMAX, "off": 0}[args.minmax])
    if args.compare is not None:
        want(COMP, COMP if args.compare else 0)
    if args.hold is not None:
        want(HOLD, HOLD if args.hold else 0)
    if not mask:
        return None
    found = read.modifiers
    if found is not None and found & mask == bits:
        return None
    return f"MOD? read {found}, not the modifiers asked for ({bits} in the bits {mask})"


def _add_range_table(error: ToolError) -> None:
    """Put the Fluke 45 range-table sentence on a refusal that lacks it."""
    if RANGE_TABLE_SENTENCE not in error.what:
        error.what = f"{error.what.rstrip('.')}. {RANGE_TABLE_SENTENCE}"
        error.args = (error.what,)


def _entry_warning(unit: str, step: _Step, probe: ProbeRecord) -> str:
    return (
        f"The meter accepted {step.text} before the jack check failed."
        " The circuit may already be closed. No further settings were sent."
        f" Check the wiring and {unit}_status. The probe couldn't confirm"
        f" the 10 A jack ({probe.outcome}: {probe.detail})."
    )


def _joined(first: str | None, then: str) -> str:
    return then if first is None else f"{first}. {then}"


def _found_notes(unit: str, found: list[str]) -> list[str]:
    return [f"found in {unit}'s *ESR? before this call: {e}" for e in found]


def _displays(config: MeterConfiguration) -> Displays:
    """Each display's function in a configuration read now: a mnemonic, OFF for a
    secondary read as off, or None (unknown)."""
    primary = config.primary.function
    if config.secondary.on is False:
        secondary: str | None = OFF
    elif config.secondary.on and config.secondary.function in FUNCTIONS:
        secondary = config.secondary.function
    else:
        secondary = None
    return Displays(primary if primary in FUNCTIONS else None, secondary)


def _rests_on_jack(op: Operation) -> bool:
    """Whether the table's judgement of ``op`` may need the mismatch record: an
    operation that can enter a current function."""
    return isinstance(op, Function) and op.function in DC_AC_CURRENT


def _direct_operation(parsed: ParsedCommand) -> Operation:
    """The table's operation for a direct set form."""
    wire, args = parsed.form.wire, parsed.args
    name = wire.split("{")[0]
    if wire == "CLR{d}":
        return Function("secondary", OFF)
    if wire.endswith("{d}") and name in FUNCTIONS:
        return Function("secondary", name)
    if wire in FUNCTIONS:
        return Function("primary", wire)
    if wire == "WIRE{n}":
        return Wires(int(args.get("n", 0)))
    if wire in RANGE_AFFECTING:
        return RangeOp(wire)
    if wire == "RATE":
        return Rate(str(args.get("speed")))
    if wire == "TRIGGER":
        return Trigger(int(args.get("type", 0)))
    return Neutral(wire)


def _check_number(entry: str, value: int) -> _Check:
    def check(meter: Fluke45Family, ctx: SequenceContext) -> str | None:
        read = meter._number(ctx, entry)
        return None if read == value else f"it read back {read}, not {value}"

    return check


def _check_range(code: int) -> _Check:
    def check(meter: Fluke45Family, ctx: SequenceContext) -> str | None:
        auto = meter._number(ctx, "range.auto")
        read = meter._number(ctx, "range.query", {"n": 1})
        if auto == 0 and read == code:
            return None
        return f"AUTO? read {auto} and RANGE1? {read}, not 0 and {code}"

    return check


def _check_auto(value: int) -> _Check:
    def check(meter: Fluke45Family, ctx: SequenceContext) -> str | None:
        read = meter._number(ctx, "range.auto")
        return None if read == value else f"AUTO? read {read}, not {value}"

    return check


def _check_rate(rate: str) -> _Check:
    def check(meter: Fluke45Family, ctx: SequenceContext) -> str | None:
        read = meter._reply(ctx, "rate")
        return None if read == rate else f"RATE? read {read}, not {rate}"

    return check


def _check_bits(mask: int, bits: int) -> _Check:
    def check(meter: Fluke45Family, ctx: SequenceContext) -> str | None:
        read = meter._number(ctx, "modifier.query")
        if read is not None and read & mask == bits:
            return None
        return f"MOD? read {read}"

    return check
