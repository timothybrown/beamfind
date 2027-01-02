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

**Current is an ordinary setting,** by ``configure`` and by direct commands. The meter's
current input is in series with a circuit, which a change can open: for about 4 ms as the
range crosses the relay between 2 mA and 20 mA (bench 2026-12-13), or for good when it
leaves current. Each such change says so (``noting_current``).

**Which jack has the lead** shows in the range that comes with a reading in current. In
autorange a DMM4020 takes one of the ranges of the jack in use (p. 3-14), so ``JACK_CODES``
tells the 10 A jack from the others. It can't tell the mA jack from no lead. Nothing is sent
for that. Right after a change of function it has the top range of the jack, and never one
that the old function left (bench 2026-12-29). A Fluke 45 looks at both of its inputs by itself, and there it isn't checked.

What the tools take and give is in ``_fluke45_types.py``.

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
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar, Literal

from beamfind.catalog.model import Catalog, Form, for_unit, load_catalog
from beamfind.catalog.scpi import ParsedCommand, render
from beamfind.config import UnitConfig
from beamfind.effects import Effect
from beamfind.instruments._fluke45_types import (
    WORDS,
    ConfigureArgs,
    ConfigureResult,
    DisplayState,
    JackStatus,
    Lead,
    MeasureArgs,
    MeasureResult,
    MeterConfiguration,
    MeterReadResult,
    MeterStatus,
)
from beamfind.instruments.base import (
    IDENTITY_NEXT_STEP,
    IDN_ENTRY,
    CallContext,
    Identity,
    IdentitySequence,
    ToolError,
    tool,
    untested_notice,
)
from beamfind.meter.driver import Multimeter
from beamfind.meter.readings import ConfigurationChanged, take_readings
from beamfind.meter.types import (
    Display,
    FunctionWord,
    MeterModelRow,
    ReadArgs,
    Reading,
    StatusArgs,
    UnitWord,
    Validity,
    WireMode,
    new_readings,
    none_read,
    shown,
)
from beamfind.sim.fluke45 import SimDMM4020
from beamfind.transports.base import (
    AmbiguousIO,
    ContractViolation,
    DeviceGone,
    InstrumentRefused,
    TransportError,
)
from beamfind.transports.open import Serial
from beamfind.transports.serial import (
    LineFraming,
)
from beamfind.workers import (
    TAKEN_BACK,
    TREATED_AS_TAKEN_BACK,
    Health,
    SequenceContext,
)

if TYPE_CHECKING:
    from beamfind.app import App

DMM4020_PROFILE = "dmm4020"
FLUKE45_PROFILE = "fluke45"
PROFILES = frozenset({DMM4020_PROFILE, FLUKE45_PROFILE})
EMULATING = "2.5 D2.0"  # a DMM4020's firmware, under a Fluke 45's name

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

# The functions, by their mnemonics, and the secondary display's state without one.
FUNCTIONS = frozenset(WORDS)
CURRENT = frozenset({"ADC", "AAC", "AACDC"})
OFF = "off"
# The set commands that leave the functions, the range and the rate alone. Every other one
# depends on what the displays show, and in current it can open the circuit.
LEAVES_INPUT = frozenset(
    {"*ESE", "*OPC", "*SRE", "*TRG", "TRIGGER", "HOLD", "HOLDCLR", "HOLDTHRESH"}
    | {"DBREF", "COMP", "COMPCLR", "COMPHI", "COMPLO"}
)
# The range codes of the 10 A jack in current (DMM4020 p. 4-22). Lower ones are the mA jack's,
# and those the meter shows without a lead (bench 2026-12-13, run 3, and for AC+DC
# 2026-12-29).
JACK_CODES = {"ADC": (5, 6), "AAC": (3, 4), "AACDC": (3, 4)}

# The catalog's predicates (``live_predicates``): the profile, and a Touch Hold
# threshold beyond it.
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

CHECK_JACK = (
    "Check the leads. If they're right, correct current_jack with bench_file_edit."
)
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


class Fluke45Family(Multimeter):
    """The Fluke 45 dialect family. See the module docstring."""

    model = "fluke45"
    aliases_by_model: ClassVar = {"DMM4020": "dmm4020", "8808A": "fluke8808a"}
    aliases = tuple(aliases_by_model.values())
    models = ROWS
    vid = None
    catalog_file = "fluke45.json"
    family_label = "Fluke 45 dialect"
    bench_sheet = "meter"
    instructions_paragraph = (
        "Meter: bench_safe skips the meter. It has no output-off tool. Check the"
        " leads with the user. Never connect both current jacks. Never recall a setup"
        " during a call. No meter tool asks for approval. Resistance, continuity and"
        " diode tests pass current through the circuit. A change into, within or out of"
        " current can open it. A lead in a current jack shorts what it touches. Use"
        " _status before _configure. Stop if a result says that the lead isn't in the"
        " jack that the bench file names. After a power cycle, check the settings again."
    )
    checked_text = "a DMM4020 on firmware 2.5 D2.0"
    absent_next_step = (
        "if a panel menu is open on the meter, close it. Else check that it's switched"
        " on and its USB-serial cable is in. The next call opens it again"
    )
    if_it_is_on = "If it's on, check its RS-232 settings against the bench file."
    untested_sentence = (
        "Check the first readings carefully. Resistance, continuity and diode tests"
        " pass current through the circuit. Current measurement can open or close it."
        " Report any refused command."
    )
    # In remote, the DMM4020 ignores every key but SHIFT and the S keys, and S1
    # then SHIFT gives the panel back (the bench); a real Fluke 45's is SHIFT
    # (F45 p. 5-29).
    local_key = "SHIFT (on the DMM4020, S1 first may recall setup 1)"
    predicates = frozenset({ON_FLUKE45, ON_DMM4020, HOLD_BEYOND_PROFILE})
    reached_by = (Serial(),)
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
        # The settings Beamfind last read (after its own changes, read back), which
        # the start of every sequence compares with a fresh read. Each is unknown (None)
        # before the first read, and after a power cycle or a reconnect while no session
        # held the meter in remote. It's kept across Beamfind's own writes until they are
        # read back. Only the worker's thread changes it.
        self.remembered = MeterConfiguration()
        self._sampled = MeterConfiguration()  # what a series' next sample goes by
        # Only a wire selection that the meter took sets this: no query tells two-wire
        # from four-wire resistance.
        self.wire_mode_as_sent: WireMode | None = None
        # Where the last reading in current that could show it had the lead, and what
        # this call's readings showed (None: none in current).
        self._jack_seen: tuple[Lead, float] | None = None
        self._jack_now: Lead | None = None
        # The session's state, on the worker's thread (see ``_start``).
        self._frame: tuple[SequenceContext, SequenceKind] | None = None
        self._entered: SequenceContext | None = None  # sent REMS in this framing
        # A setter of the caller's went (or was about to) in it.
        self._changed: SequenceContext | None = None
        # The trigger type the comparison read, in that sequence: the mark that it
        # has run there (``settle``).
        self._trigger: tuple[SequenceContext, int | None] | None = None
        # The sequence that last read ``remembered``. None from a write of
        # Beamfind's until a full reading after it: until then a change at the panel
        # can't be ruled out (``_compare`` fails closed).
        self._read_in: SequenceContext | None = None
        self._last_read: MeterConfiguration | None = None  # that read, as it came
        self._lost_one = False  # an answer was lost since the last REMS
        self._stream_stopped = False  # PRINT 0 answered: readings can be told apart
        self._setup_due = True  # the stream is still to be stopped on this link
        self._power_on_pending = False  # bit 7 seen, its meaning still to come
        self._expected_bits = 0  # *ESR? bits expected refusals set since the read
        self._last_esr: int | None = None
        self._pending_notes: list[str] = []  # for the next sequence's result
        self._serial_notice_due: int | None = None  # generation without a notice

    def forget(self) -> None:
        """Make every remembered setting unknown, until the next read."""
        super().forget()
        self.remembered = MeterConfiguration()
        self.wire_mode_as_sent = None
        self._jack_seen = None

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
        """The profile, from the identity, and for a form that depends on it whether a
        Touch Hold threshold is beyond the profile's, after the change's comparison and
        its remote (``settle``). With no profile identified they're left out, which
        refuses."""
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
        return found

    def around_direct(
        self, ctx: SequenceContext, parsed: ParsedCommand
    ) -> AbstractContextManager[None]:
        """A display that couldn't be read counts as current here: it may be."""
        name, read = parsed.form.wire.split("{")[0], self._last_read
        shown = _displays(read or MeterConfiguration())
        involved = name in CURRENT or shown.current or not shown.known
        return self.noting_current(ctx, name not in LEAVES_INPUT and bool(involved))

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
        self._entered = self._trigger = None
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
        if not ctx.unit.identity:
            # The body's error read found bit 7: the meter powered up local, and
            # nothing goes before *IDN? again (the next sequence reads it all).
            return
        if self._changed is ctx and self._last_read is None:
            self.snapshot(ctx)  # read back what this sequence wrote, once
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
        hand-back to finish it. The wire mode is unknown from here on: no query tells it,
        and the panel can change it."""
        self.wire_mode_as_sent = None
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
        if kind in ("read", "hand_back"):  # a change's, at its first hook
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
        """Run a change's comparison, unless it has run in this sequence: REMS after
        the trigger type (``remote``, unless the meter is held already or the trigger
        type is 4, 5 or unknown), then the rest. Every hook a change's body reaches
        first calls it (``direct_snapshot``, ``snapshot``, ``live_predicates``,
        ``before_write``); a typed tool's body starts with it
        (``MeterDriver.changing``), before anything it reads."""
        frame = self._frame
        if frame is not None and frame[0] is ctx and self._trigger is None:
            self._compare(ctx, frame[1], remote=remote)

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
        # Never "no change" from a baseline that wasn't read back after a write.
        owed = self._changed is not None and self._read_in is None
        self._remember(ctx, fresh)
        if self._read_in is not ctx:
            # Still owed, and judged below. What did read is what a reading that
            # follows compares with, or it would find a change that isn't one.
            self.remembered = _merged(self.remembered, fresh)
        unit = self.unit.name
        if changed:
            self.wire_mode_as_sent = None  # the panel may have changed it, unseen
            own = " or by Beamfind's last change, not read back," if owed else ""
            detail = (
                f"{unit}'s settings changed at its panel{own} since Beamfind last read"
                f" them: {'; '.join(changed)}"
            )
        elif owed:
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
        # untested: fluke45-two-queries
        if (
            not sampling
            and self._stream_stopped
            and ctx.unit.profile == DMM4020_PROFILE
        ):
            rel_base = _real(self._reply(ctx, "modifier.relset"))
        rate = self._reply(ctx, "rate")
        rate = rate if rate in RATES else None
        code = self._number(ctx, "range.query", {"n": 1})
        return MeterConfiguration(
            primary=DisplayState(
                on=True,
                function=primary,
                range=_range(ctx.unit.identity, rate, primary, code),
                range_code=code,
                autorange=None if auto not in (0, 1) else auto == 1,
            ),
            secondary=(
                DisplayState(on=False)
                if secondary == "off"
                else DisplayState(
                    on=None if secondary is None else True, function=secondary
                )
            ),
            rate=rate,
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
        # untested: fluke45-two-queries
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

        def ranged(side: DisplayState, code: int | None) -> DisplayState:
            top = _range(ctx.unit.identity, state.rate, side.function, code)
            return side.model_copy(
                update={"range_code": known(code, 1, 7), "range": top}
            )

        primary = ranged(state.primary, state.primary.range_code)
        code = self._secondary_range(ctx, state.secondary)
        secondary = ranged(state.secondary, code)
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

    def _status_details(
        self, ctx: SequenceContext
    ) -> tuple[MeterConfiguration, int | None, str | None]:
        """The settings, the event status register and the panel's local key."""
        # What this call read, unknowns and all: the remembered configuration
        # keeps a field's last known value, which status mustn't show as known.
        read = self._last_read
        assert read is not None  # by this call's comparison
        state = self._observed(ctx, read)
        self._finish_read(ctx)
        if self._power_on_pending:
            # The comparison belongs to the old identity.
            return self.remembered, self._last_esr, None
        if (
            read.secondary.on is False
            and self._last_esr is not None
            and self._last_esr & EXECUTION_ERROR
        ):
            ctx.note(
                "With the secondary display off, the meter's expected refusal of"
                " Beamfind's FUNC2? sets ESR bit 4 (16)."
            )
        why = _modified(state.modifiers, state.rel_base, None)[1]
        if why:
            ctx.note(f"The primary display now: {why}")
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

    def _status(self, ctx: SequenceContext) -> MeterStatus:
        configuration, esr, local_key = self._status_details(ctx)
        identity = ctx.unit.identity
        remote = ctx.unit.remote
        reason = None
        if ctx.remote_hold() == "taken_back":
            remote = "taken_back"
            reason = (
                ctx.takeover_why
                or "Panel control was taken back. Writes wait for bench_reclaim."
            )
            self.wire_mode_as_sent = None
        elif remote == "unknown":
            reason = "The meter cannot report whether it is still in remote."
        jack = JackStatus(declared=self.unit.current_jack)
        if self._jack_seen is not None:
            seen, seen_at = self._jack_seen
            jack = jack.model_copy(update={"seen": seen, "seen_at": seen_at})
        return MeterStatus(
            model=identity.row.idn_model if identity else None,
            firmware=identity.firmware if identity else None,
            serial=identity.serial if identity else None,
            profile=ctx.unit.profile,
            row=identity.row if identity else None,
            notice=self.untested(identity) if identity else None,
            health=ctx.unit.health,
            health_reason=ctx.unit.health_reason,
            remote=remote,
            remote_reason=reason,
            configuration=configuration,
            wire_mode_as_sent=self.wire_mode_as_sent,
            jack=jack,
            esr=esr,
            local_key=local_key,
            last_reading=self.last_sample[0] if self.last_sample else None,
            last_secondary=self.last_sample[1] if len(self.last_sample) == 2 else None,
        )

    def watch_read(self, app: App) -> Callable[[SequenceContext], MeterReadResult]:
        """What its display shows. It starts no measurement."""
        latest = ReadArgs(mode="latest")
        return self._that_reads(lambda ctx: self._read(ctx, latest, app.wall))

    def _read(
        self, ctx: SequenceContext, args: ReadArgs, wall: Callable[[], float]
    ) -> MeterReadResult:
        self._jack_now = None
        taken = take_readings(self, ctx, args, wall)
        return MeterReadResult(**dict(taken), jack=self._jack_now)

    def _see_jack(
        self,
        ctx: SequenceContext,
        state: MeterConfiguration,
        side: DisplayState,
        at: float,
        old: bool,
    ) -> None:
        """Which jack has the lead, by the range that came with a new reading in current:
        after a change of function, the range may be the old one's until then. A fixed
        range tells nothing, since the lead may have moved after it was set. The
        secondary has a range of its own only in another function than the primary's,
        and that's an automatic one (DMM4020 p. 3-9). An unread primary may show the
        same one."""
        own = state.primary.function not in (None, side.function)
        auto = state.primary.autorange or own
        codes = JACK_CODES.get(side.function or "")
        code = side.range_code
        native = ctx.unit.profile == DMM4020_PROFILE and not old
        if not (native and auto and codes and code and code <= max(codes)):
            self._jack_now = self._jack_now or "not checked"
            return
        self._jack_now = seen = "10A" if code in codes else "mA or no lead"
        self._jack_seen = seen, at
        declared = self.unit.current_jack
        what = None
        if seen == "10A" and declared != "10A":
            what = (
                "The current lead is in the 10 A jack, and the bench file says otherwise"
                f" (current_jack = {declared})."
            )
        elif seen != "10A" and declared == "10A":
            what = (
                "The current lead isn't in the 10 A jack, where the bench file has it: it's"
                " in the mA jack or in neither."
            )
        elif seen != "10A" and declared == "none":
            what = (
                "The bench file has no lead in a current jack, so this may measure"
                " nothing."
            )
        if what:
            ctx.note(f"{what} {CHECK_JACK}", once=True)

    def _changed_during_read(self, ctx: SequenceContext, changed: list[str]) -> None:
        if not changed:
            return
        detail = f"{self.unit.name}'s configuration changed during the read ({', '.join(changed)})"
        if ctx.remote_at_start == "held" and ctx.remote_hold() != "taken_back":
            self.wire_mode_as_sent = None
            ctx.report_takeover(detail, remote="unknown")
            ctx.note(f"{TAKEN_BACK}. Writes wait for bench_reclaim.")
        raise ConfigurationChanged(detail)

    def _check_trigger(self, trigger: int | None) -> None:
        """Refuse a fresh reading in a trigger type that gives none."""
        if trigger in TRIGGER_TYPES:
            return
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
            self._check_trigger(trigger)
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
        latest: bool,
        index: int,
        wall: Callable[[], float],
    ) -> list[Reading]:
        """Read the trigger type immediately before choosing the command.
        Check both functions and the ranges with each reply. Discard a sample
        straddling a configuration change rather than guess what it measured.
        """
        before = self.remembered if index == 1 else self._sampled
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
            if side.function in CURRENT and validity != "no_data":
                self._see_jack(ctx, state, side, read_at, may_be_old)
            why = None
            if display == "primary" and validity == "ok":
                unit, why = _modified(state.modifiers, None, unit)
            # Autorange can also have moved for this one reading and back again.
            beyond = why is None and _beyond(ctx.unit.identity, state.rate, side, value)
            moved = side.range_code != prior_range or beyond
            if may_be_old or validity == "no_data" or moved:
                side = side.model_copy(update={"range_code": None, "range": None})
            known = display == "secondary" or state.modifiers is not None
            if unit is None and known and state.format == 1 and validity != "no_data":
                unit = _implied_unit(ctx.unit.profile, side.function)
            readings.append(
                Reading(
                    display=display,
                    function=self._word(ctx, side.function),
                    unit=_UNITS.get(unit or "", unit),
                    range=None if unit in ("dBm", "W") else side.range,  # it's in volts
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
                    not_the_input=why,
                    resolution=_resolution(ctx.unit.identity, state, side),
                )
            )
        self._sampled = _sampling_reference(before, state)
        return readings

    def _word(self, ctx: SequenceContext, name: str | None) -> FunctionWord | None:
        """The shared word for a function. How many wires ohms has can't be read. A Fluke 45
        has two. Else it's what Beamfind sent last, if the panel was locked since."""
        if name != "OHMS":
            return WORDS.get(name or "")
        held = ctx.remote_at_start == "held" and ctx.remote_hold() != "taken_back"
        wires = self.wire_mode_as_sent if held else None
        identity = ctx.unit.identity
        if ctx.unit.profile == FLUKE45_PROFILE and identity is not None:
            wires = None if identity.firmware == EMULATING else 2
        return {2: "ohms_2w", 4: "ohms_4w", None: "ohms"}[wires]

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
        self._read_in = self._last_read = None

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
        """The comparison set as read now (``_read_back``)."""
        return self._read_back(ctx).model_dump(mode="json")

    def _remember(self, ctx: SequenceContext, fresh: MeterConfiguration) -> None:
        """A read becomes the remembered configuration, except that a field read as
        unknown keeps its last known value (``_merged``): a change made on it
        while it couldn't be read is still a difference once it reads again. Not
        after a write of Beamfind's, which may have changed that field itself. The
        read as it came is kept for this sequence's snapshot, unknowns and all.
        A read-back still owed stays owed while any of what every state answers
        came back unknown."""
        self._last_read = fresh
        if self._changed is not None and self._read_in is None:
            if _incomplete(fresh):
                return
            self.remembered = fresh
        else:
            self.remembered = _merged(self.remembered, fresh)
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
        # The baseline stays, and so does a read-back still owed: the next comparison
        # judges by both, and a panel change since is still a difference.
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
            # With a panel menu open, it answers Ctrl-C (bench 2026-12-13).
            gone.answered = step != "Ctrl-C"
            gone.nobody = not gone.answered and getattr(e, "silent", False)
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
        if self._read_in is None:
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

    # Settings

    def before_direct(self, ctx: SequenceContext, parsed: ParsedCommand) -> None:
        """A direct set may change any setting: forget the wire mode as last sent, never
        the last readings, which are no setting. What the comparison knows waits for
        ``before_write``. ``*TRG`` changes no setting: it forgets nothing."""
        if parsed.form.wire != TRIGGER_WIRE:
            self.wire_mode_as_sent = None

    def _set_and_read(
        self, ctx: SequenceContext, args: MeasureArgs, wall: Callable[[], float]
    ) -> MeasureResult:
        """``_set``'s steps, and then new readings in them, all in one sequence."""
        asked = args.model_dump(exclude_none=True, exclude={"count"})
        with ctx.report_writes_on_error(), self.changing(ctx) as found:
            before = after = self._last_read
            assert before is not None  # by the comparison
            if args.count:
                self._check_trigger(before.trigger)
                same = args.mnemonic in (None, before.primary.function)
                if same and (before.modifiers or 0) & (MINMAX | HOLD):
                    raise ToolError(
                        "Beamfind changed nothing and started no measurement: MIN MAX or"
                        " Touch Hold is on, so the display can keep an old value.",
                        unit=self.unit.name,
                        next_step=(
                            f"{self.unit.name}_configure with minmax off or hold false"
                            f" ends that, and {self.unit.name}_read reads the display"
                        ),
                    )
            sent, stopped = [], None
            if asked:
                before, after, sent, stopped = self._set(ctx, ConfigureArgs(**asked))
            taken = none_read(stopped)
            if args.count and stopped is None:
                read = new_readings(args.count, ctx.remaining_s())
                taken = dict(self._read(ctx, read, wall))
        taken["notes"] = [*self._found(found), *taken.get("notes", [])]
        return MeasureResult(
            **taken, before=before, after=after, sent=sent, stopped=stopped
        )

    def _found(self, found: list[str]) -> list[str]:
        return [
            f"found in {self.unit.name}'s *ESR? before this call: {e}" for e in found
        ]

    def _configure(self, ctx: SequenceContext, args: ConfigureArgs) -> ConfigureResult:
        with ctx.report_writes_on_error(), self.changing(ctx) as found:
            before, after, sent, stopped = self._set(ctx, args)
        notes = self._found(found)
        if stopped is not None:
            notes.append(
                f"{self.unit.name}_configure stopped: {stopped}"
                f" (requested settings accepted: {sent or 'none'})"
            )
        return ConfigureResult(
            before=before, after=after, sent=sent, stopped=stopped, notes=notes
        )

    def _set(
        self, ctx: SequenceContext, args: ConfigureArgs
    ) -> tuple[MeterConfiguration, MeterConfiguration, list[str], str | None]:
        """The settings before and after, those accepted, and why it stopped, if it did.
        Every step is built before anything is sent, for the displays as read in this
        sequence. Then each is sent in order and read back before the next
        (``_run_step``), the last by the one reading at the end, which every step is
        judged by again."""
        unit = self.unit.name
        before = self._last_read
        assert before is not None  # by the comparison
        displays = _displays(before)
        # A primary function change clears the modifiers before they apply.
        modifiers = (
            0
            if args.function is not None
            and args.display == "primary"
            and args.mnemonic != displays.primary
            else before.modifiers
        )
        steps = self._configure_steps(
            ctx, args, displays, before.rate, modifiers, before.db_ref
        )
        depends = [step.text for step in steps if step.moves_input]
        if depends and not displays.known:
            raise ToolError(
                "No requested settings were sent. A display's function couldn't be"
                f" read (primary {displays.primary or 'unknown'}, secondary"
                f" {displays.secondary or 'unknown'}), and {depends[0]} depends on"
                " both.",
                unit=unit,
                next_step=f"check {unit}_status and retry once both are known",
            )
        sent: list[str] = []
        stopped = None
        state = displays
        for step in steps:
            last = step is steps[-1]
            stopped = self._run_step(ctx, step, sent, state, check=not last)
            if stopped is not None:
                break
            state = step.after(state)
        after_read = self._read_back(ctx)
        if stopped is None and sent:
            stopped = _not_in_effect(
                steps, state, _answers(after_read), _displays(after_read)
            )
            top, now = args.range, after_read.primary.range
            if stopped is None and top not in (None, "auto", now):
                # Its code is another range if the function brought another rate.
                stopped = (
                    f"the range reads {shown(now)}, not {shown(top)}, at rate"
                    f" {after_read.rate or 'unknown'}: give the rate too"
                )
        return before, after_read, sent, stopped

    def _run_step(
        self,
        ctx: SequenceContext,
        step: _Step,
        sent: list[str],
        state: Displays,
        *,
        check: bool,
    ) -> str | None:
        """Send one step from ``state`` and, with ``check``, read it back: its own
        setting, and both displays, which the next step was built for (an S key may
        recall a setup even in remote). None if it did what it was expected to, else why
        the call stops. The last step needs no check of its own: the call's one reading
        at the end comes right after it."""
        expected = step.after(state)
        current = step.moves_input and bool(state.current or expected.current)
        try:
            with self.noting_current(ctx, current):
                ctx.send(step.entry, step.args)
        except InstrumentRefused as refused:
            if refused.prompt == "!>" and not refused.lines:
                self._expected_bits |= EXECUTION_ERROR
            return f"{self.unit.name} refused {step.text} ({refused.prompt})"
        sent.append(step.text)
        if step.entry == "function.wires":
            self.wire_mode_as_sent = step.args["n"]
        if not check:
            return None
        answers = {query: self._answer(ctx, query) for query in step.reads}
        read = Displays(self._function(ctx, 1), self._function(ctx, 2))
        return _not_in_effect([step], expected, answers, read)

    def _answer(self, ctx: SequenceContext, query: str) -> int | str | None:
        """What a question of ``_ASKED_BY`` answers now."""
        n = {"n": 1} if query == "RANGE1?" else None
        reply = self._reply(ctx, _ASKED_BY[query], n)
        return int(reply) if reply is not None and reply.isdigit() else reply

    def _read_back(self, ctx: SequenceContext) -> MeterConfiguration:
        """The settings as this sequence read them, read again once anything was
        written, as they came: what couldn't be read is unknown, never a value
        remembered from before, and leaves the read-back owed (``_read_in``)."""
        self.settle(ctx)
        if self._read_in is not ctx:
            trigger = self._number(ctx, "trigger")
            self._remember(ctx, self._configuration(ctx, trigger))
        assert self._last_read is not None
        return self._last_read

    def _catalog(self) -> Catalog:
        return _family_catalog(type(self).catalog_path())

    def _step(
        self,
        entry: str,
        args: dict | None,
        reads: _Reads | None,
        profile: str | None,
        shows: tuple[Display, str] | None = None,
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
        text = render(form, args or {})
        moves = form.wire.split("{")[0] not in LEAVES_INPUT
        return _Step(entry, args, text, reads or {}, moves, shows)

    def _function_step(
        self, display: Display, function: str, profile: str | None
    ) -> _Step:
        """A function on a display, or ``OFF`` on the secondary."""
        if display == "primary":
            entry, args = f"function.{function.lower()}", None
        else:
            name = "clear" if function == OFF else function.lower()
            entry, args = f"secondary.{name}", {"d": 2}
            if entry not in {e.id for e in self._catalog().entries}:
                raise ToolError(
                    f"{self.unit.name}'s secondary display can't show {function};"
                    " no requested setting was sent",
                    unit=self.unit.name,
                )
        # The displays' own read-back covers it.
        return self._step(entry, args, None, profile, shows=(display, function))

    def _configure_steps(
        self,
        ctx: SequenceContext,
        args: ConfigureArgs,
        displays: Displays,
        rate: str | None,
        modifiers: int | None,
        db_ref: int | None,
    ) -> list[_Step]:
        """The call's steps, in the fixed order: the function change (left out,
        with a note, when the display already has it), the wire mode, any DBCLR,
        rate, range, the modifiers, the trigger. ``rate``, ``modifiers`` and
        ``db_ref`` are as read at the start (the modifiers 0 when a primary
        function change will clear them)."""
        unit, profile = self.unit.name, ctx.unit.profile
        steps: list[_Step] = []
        wanted: tuple[Display, str] | None = None
        if args.mnemonic is not None:
            wanted = (args.display, args.mnemonic)
        elif args.clear_secondary:
            wanted = ("secondary", OFF)
        if wanted is not None:
            display, function = wanted
            if getattr(displays, display) == function:
                ctx.note(
                    f"{unit}'s {display} display is already"
                    f" {WORDS.get(function, function)}, so no function change was sent"
                )
            else:
                steps.append(self._function_step(display, function, profile))
        step = functools.partial(self._step, profile=profile)
        wires = {"ohms_2w": 2, "ohms_4w": 4}.get(args.function or "")
        identity = ctx.unit.identity
        if (
            wires
            and profile == FLUKE45_PROFILE
            and identity is not None
            and identity.firmware == EMULATING
        ):
            raise ToolError(
                f"{unit} is in its Fluke 45 mode, where Beamfind can't choose between"
                " 2-wire and 4-wire resistance or tell which is on. No requested setting"
                " was sent.",
                unit=unit,
                next_step=(
                    "have the user choose the wires at the meter's panel and use function"
                    " ohms, or switch the meter back to its own mode (DMM4020 p. 2-10)"
                ),
            )
        if wires and (wires, profile) != (2, FLUKE45_PROFILE):  # which has no others
            steps.append(step("function.wires", {"n": wires}, None))
        # DBCLR also clears REL and MIN MAX (p. 4-19), which can restore autorange:
        # it goes before the range step, so nothing it resets is set earlier.
        clear, enter = self._db_switch(args, modifiers, db_ref)
        if clear:
            steps.append(
                step(
                    "modifier.dbclr",
                    None,
                    {"MOD?": (DB | DBPOWER | FIXES_RANGE, 0)},
                )
            )
        if args.rate is not None:
            steps.append(
                step(
                    "rate",
                    {"speed": args.rate},
                    {"RATE?": args.rate},
                )
            )
        if args.range == "auto":
            steps.append(step("range.auto", None, {"AUTO?": 1}))
        elif args.range is not None:
            on = args.mnemonic if args.display == "primary" else None
            code = self._range_code(
                ctx, on or displays.primary, args.rate or rate, args.range
            )
            steps.append(
                step("range.set", {"code": code}, {"AUTO?": 0, "RANGE1?": code})
            )
        # Compare before Touch Hold: COMP turns Touch Hold on, and COMPCLR
        # clears it (p. 4-24), so a hold asked for goes after them.
        if args.compare_high is not None:
            steps.append(
                step(
                    "compare.high",
                    {"value": args.compare_high},
                    None,
                )
            )
        if args.compare_low is not None:
            steps.append(step("compare.low", {"value": args.compare_low}, None))
        if args.compare is not None:
            entry = "compare" if args.compare else "compare.clear"
            steps.append(
                step(
                    entry,
                    None,
                    {"MOD?": (COMP, COMP if args.compare else 0)},
                )
            )
        if args.hold_threshold is not None:
            steps.append(
                step(
                    "modifier.holdthresh",
                    {"threshold": args.hold_threshold},
                    {"HOLDTHRESH?": args.hold_threshold},
                )
            )
        if args.hold is not None:
            entry = "modifier.hold" if args.hold else "modifier.holdclr"
            steps.append(
                step(
                    entry,
                    None,
                    {"MOD?": (HOLD, HOLD if args.hold else 0)},
                )
            )
        if args.db_ref is not None:
            steps.append(
                step(
                    "modifier.dbref",
                    {"code": args.db_ref},
                    {"DBREF?": args.db_ref},
                )
            )
        if enter is not None:
            _, entry, bit = enter
            steps.append(step(entry, None, {"MOD?": (DB | DBPOWER, bit)}))
        if args.rel_base is not None:
            steps.append(
                step(
                    "modifier.relset",
                    {"base": args.rel_base},
                    {"MOD?": (REL, REL)},
                )
            )
        elif args.rel is not None:
            entry = "modifier.rel" if args.rel else "modifier.relclr"
            steps.append(step(entry, None, {"MOD?": (REL, REL if args.rel else 0)}))
        if args.minmax is not None:
            entry, bits = {
                "min": ("modifier.min", MIN),
                "max": ("modifier.max", MAX),
                "both": ("modifier.mnmx", MINMAX),
                "off": ("modifier.mmclr", 0),
            }[args.minmax]
            steps.append(step(entry, None, {"MOD?": (MINMAX, bits)}))
        if args.trigger is not None:
            wants = {"TRIGGER?": args.trigger}
            steps.append(step("trigger", {"type": args.trigger}, wants))
        return steps

    def _range_code(
        self, ctx: SequenceContext, function: str | None, rate: str | None, top: float
    ) -> int:
        """The code of a range of the primary display's function, or a refusal with
        nothing sent."""
        tops, word = (
            _ranges(ctx.unit.identity, rate, function),
            WORDS.get(function or ""),
        )
        if top in tops:
            return tops.index(top) + 1
        if tops:
            what = f"{shown(top)} isn't a range of {word} at rate {rate}"
            step = f"use {', '.join(map(shown, tops))}, or auto"
        elif word is None:
            what = "The primary display's function couldn't be read, so neither can its ranges"
            step = f"check {self.unit.name}_status, then try again"
        elif function in ("FREQ", "CONT", "DIODE"):
            what = f"No range can be set for {word}"
            step = "use auto" if function == "FREQ" else "leave range out"
        else:
            what = (
                f"Beamfind doesn't know this meter's ranges for {word} at rate"
                f" {rate or 'unknown'}"
            )
            step = "use auto"
        raise ToolError(
            f"{what}. No requested setting was sent.",
            unit=self.unit.name,
            next_step=step,
        )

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

    # The tools

    @tool(name="status", title="Meter status", effect=Effect.PASSIVE)
    async def status(self, call: CallContext, args: StatusArgs) -> MeterStatus:
        """Read the meter's settings and show the last reading if Beamfind has one.
        This takes no new measurement and does not put the meter in remote.
        read_at records when Beamfind received the reply. For no_data, it
        marks when the read attempt ended or Beamfind skipped the sample.
        Check the declared jack against the wiring. jack.seen is where a past
        reading in current had the lead, which can have moved since.
        Wire mode is the last setting Beamfind sent.
        Null means unknown or unavailable."""
        return await self._passive(call, "status", self._status)

    @tool(name="read", title="Take a meter reading", effect=Effect.PASSIVE)
    async def read(self, call: CallContext, args: ReadArgs) -> MeterReadResult:
        """Request one or more readings from the meter, current included.
        "fresh" requests a new measurement. "latest" returns the displayed value,
        which can be arbitrarily old in trigger types 2 to 5. Touch Hold and
        MIN MAX can return old values even with "fresh". Check may_be_arbitrarily_old.
        read_at records when Beamfind received the reply. For no_data, it
        marks when the read attempt ended or Beamfind skipped the sample.
        "settled" looks for three primary readings within three counts on one
        range. In "burst" mode, count sets the number of fresh samples.
        Statistics are reported by display.
        Both modes use timeout_s within a 60-second call.
        In current, a note says if the lead isn't in the jack that the bench file
        names. The number may then be 0 for want of a lead. jack says what the range
        showed: "not checked" in a fixed range and on a Fluke 45.
        Check partial and reason before using the results.
        Reading takes no remote control and changes no measurement settings."""
        return await self._passive(
            call, "read", lambda ctx: self._read(ctx, args, call.app.wall)
        )

    @tool(name="measure", title="Set the meter and read it", effect=Effect.CONFIGURE)
    async def measure(self, call: CallContext, args: MeasureArgs) -> MeasureResult:
        """Set what you give of function, rate and range on the primary display, read each
        back, and then take count new readings. The settings stay. With count 0 it only
        sets. If a setting didn't take, the call stops, says why and gives no reading.
        The configure tool has the rest: the second display, dB, REL, MIN MAX, Touch
        Hold, compare and the trigger. A new function clears the second display and the
        modifiers.
        Check the wiring first. Resistance, continuity and diode tests pass current
        through the circuit. A change into, within or out of current can open the
        circuit in the current jack, for a moment or for good, and the result says so. A
        lead in a current jack shorts what it touches, so have the user take it out
        before the leads go across a voltage. On a DMM4020 the mA jack takes 200 mA and
        the 10 A jack 10 A, on a Fluke 45 100 mA and 10 A.
        Check stopped, validity, not_the_input, partial, reason and notes before using a
        value."""
        return await self._submit(
            call, "measure", lambda ctx: self._set_and_read(ctx, args, call.app.wall)
        )

    @tool(name="configure", title="Change meter settings", effect=Effect.CONFIGURE)
    async def configure(
        self, call: CallContext, args: ConfigureArgs
    ) -> ConfigureResult:
        """Ask the meter to change its settings, which can start or stop current measurement.
        Check the wiring first. Resistance, continuity and diode tests pass
        current through the circuit. Choose at most one function on one display or
        clear_secondary. A primary function change clears the secondary.
        Next comes DBCLR if you set db to off or switch between dB and dB power.
        DBCLR also clears REL and MIN MAX and can restore autorange. Then come rate,
        range, the remaining modifiers and trigger (type 1, 2 or 3).
        A change into, within or out of current can open the circuit in the current
        jack, for a moment or for good, and the result says so. A lead in a current jack shorts what it touches, so have the user
        take it out before the leads go across a voltage. On a DMM4020 the mA jack
        takes 200 mA and the 10 A jack 10 A, and only the ranges of the jack with
        the lead can be set. On a Fluke 45 the mA jack takes 100 mA, and a fixed
        range picks the jack: only 10 is the 10 A one. A DMM4020 in its Fluke 45
        mode takes 0.02 and 0.2 A on the mA jack and 2 and 10 A on the 10 A jack, in DC
        at rate S, and otherwise only "auto".
        Check sent, stopped and the settings read back before continuing."""
        return await self._submit(
            call, "configure", lambda ctx: self._configure(ctx, args)
        )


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
            for name in ("function", "range", "range_code", "autorange")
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
    paired = [
        s for s in (old, new) if s.autorange is False and s.range_code is not None
    ]
    fixed = paired[0] if paired else DisplayState(on=True)
    return MeterConfiguration(
        primary=DisplayState(
            on=True,
            function=old.function or new.function,
            autorange=auto,
            range=fixed.range,
            range_code=fixed.range_code,
        ),
        secondary=observed.secondary
        if before.secondary.on is None
        else before.secondary,
        rate=before.rate or observed.rate,
        trigger=before.trigger or observed.trigger,
        modifiers=observed.modifiers if before.modifiers is None else before.modifiers,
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

    def word(function: str | None) -> str | None:
        return WORDS.get(function or "", function)

    def top(side: DisplayState) -> str | None:
        return shown(side.range) if side.range else f"code {side.range_code}"

    differ("function", word(old.primary.function), word(new.primary.function))
    if old.secondary.on is not None and new.secondary.on is not None:
        before = word(old.secondary.function) if old.secondary.on else "off"
        after = word(new.secondary.function) if new.secondary.on else "off"
        differ("secondary", before, after)
    differ("autorange", old.primary.autorange, new.primary.autorange)
    if old.primary.autorange is False and new.primary.autorange is False:
        codes = old.primary.range_code, new.primary.range_code
        if None not in codes and codes[0] != codes[1]:
            differ("range", top(old.primary), top(new.primary))
    differ("rate", old.rate, new.rate)
    differ("trigger", old.trigger, new.trigger)
    differ("modifiers", old.modifiers, new.modifiers)
    if sampling:
        return found
    for name in (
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


def _modified(
    modifiers: int | None, base: float | None, unit: str | None
) -> tuple[str | None, str | None]:
    """The primary display's unit under these modifiers, and what makes its number
    something else than the input, if anything (DMM4020 pp. 3-18 to 3-21 and 4-19 to
    4-21, Fluke 45 pp. 5-23 to 5-25). They leave the secondary display alone."""
    if modifiers is None:
        return None, (
            "Whether REL, dB, MIN MAX or Touch Hold is on couldn't be read, so this may"
            " not be the input's own value."
        )
    why = []
    if modifiers & (DB | DBPOWER):
        sent, (word, unit) = (
            unit,
            ("dB", "dBm") if modifiers & DB else ("dB power", "W"),
        )
        why.append(f"{word} is on: the number is in {unit}, not in volts.")
        if sent not in (None, unit.upper()):
            why.append(f"The unit isn't sure: the meter's reply said {sent}.")
    if modifiers & REL:
        off = "a stored value" if base is None else f"{base:g}"
        why.append(
            f"REL is on: the meter takes {off} off each reading, so 0 doesn't mean that"
            " the input is dead."
        )
    if modifiers & MINMAX:
        which = {MIN: "lowest", MAX: "highest"}.get(
            modifiers & MINMAX, "lowest or highest"
        )
        why.append(
            f"MIN MAX is on: it's the {which} reading so far, not the input now."
        )
    if modifiers & HOLD:
        why.append("Touch Hold is on: it's the last held reading, not the input now.")
    return unit, " ".join(why) or None


# What format 2 calls the units, and what a reading does.
_UNITS: dict[str, UnitWord] = {
    **dict.fromkeys(("VDC", "VAC", "VACDC"), "V"),
    **dict.fromkeys(("ADC", "AAC", "AACDC"), "A"),
    "OHMS": "ohm",
    "HZ": "Hz",
}

# The ranges, from code 1 (DMM4020 p. 4-22, Fluke 45 p. 5-25). AC+DC has AC's.
_DMM_RANGES = {
    "VDC": (0.2, 2.0, 20.0, 200.0, 1000.0),
    "VAC": (0.2, 2.0, 20.0, 200.0, 750.0),
    "ADC": (2e-4, 2e-3, 0.02, 0.2, 2.0, 10.0),
    "AAC": (0.02, 0.2, 2.0, 10.0),
    "OHMS": (200.0, 2e3, 2e4, 2e5, 2e6, 2e7, 1e8),
}
_F45_RANGES_S = {
    "VDC": (0.1, 1.0, 10.0, 100.0, 1000.0),
    "VAC": (0.1, 1.0, 10.0, 100.0, 750.0),
    "ADC": (0.01, 0.1, 10.0),
    "AAC": (0.01, 0.1, 10.0),
    "OHMS": (100.0, 1e3, 1e4, 1e5, 1e6, 1e7, 1e8),
}
_F45_RANGES_M = {
    "VDC": (0.3, 3.0, 30.0, 300.0, 1000.0),
    "VAC": (0.3, 3.0, 30.0, 300.0, 750.0),
    "ADC": (0.03, 0.1, 10.0),
    "AAC": (0.03, 0.1, 10.0),
    "OHMS": (300.0, 3e3, 3e4, 3e5, 3e6, 3e7, 3e8),
}
# DMM4020 in Fluke 45 mode, in DC at S (bench, 2026-12-20).
_EMULATED_RANGES = (0.02, 0.2, 2.0, 10.0)


def _ranges(
    identity: Identity | None, rate: str | None, function: str | None
) -> tuple[float, ...]:
    """A function's ranges by their codes, or none where they aren't known."""
    if identity is None or not isinstance(identity.row, MeterModelRow):
        return ()
    name = {"VACDC": "VAC", "AACDC": "AAC"}.get(function or "", function or "")
    if identity.row.profile == DMM4020_PROFILE:
        return _DMM_RANGES.get(name, ())
    if rate is None or identity.row.profile != FLUKE45_PROFILE:
        return ()
    if identity.firmware == EMULATING:
        return _EMULATED_RANGES if (function, rate) == ("ADC", "S") else ()
    return (_F45_RANGES_S if rate == "S" else _F45_RANGES_M).get(name, ())


def _range(
    identity: Identity | None, rate: str | None, function: str | None, code: int | None
) -> float | None:
    tops = _ranges(identity, rate, function)
    return tops[code - 1] if code and 1 <= code <= len(tops) else None


def _beyond(
    identity: Identity | None, rate: str | None, side: DisplayState, value: float | None
) -> bool:
    """Whether a reading is larger than this range can show, so it's from a higher one.
    Only the highest shows more than its name says (DMM4020 p. 1-15, Fluke 45 p. 3-7)."""
    if value is None or side.range is None:
        return False
    highest = _ranges(identity, rate, side.function)[-1]
    return side.range != highest and abs(value) > side.range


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
        if identity.firmware == EMULATING and function in CURRENT:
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


# --- The steps of a settings call and its displays ---------------------------------

# What questions answer once a step is in effect: a value, or MOD?'s mask and bits.
type _Reads = dict[str, int | str | tuple[int, int]]

# The questions a step can be read back with, and the catalog entry of each.
_ASKED_BY = {
    "AUTO?": "range.auto",
    "RANGE1?": "range.query",
    "RATE?": "rate",
    "MOD?": "modifier.query",
    "HOLDTHRESH?": "modifier.holdthresh",
    "DBREF?": "modifier.dbref",
    "TRIGGER?": "trigger",
}


@dataclass(frozen=True)
class Displays:
    """Each display's function as read in this sequence: a mnemonic, ``OFF`` for a
    secondary read as off, or None when it wasn't read (unknown)."""

    primary: str | None
    secondary: str | None

    @property
    def known(self) -> bool:
        return self.primary in FUNCTIONS and self.secondary in FUNCTIONS | {OFF}

    @property
    def current(self) -> bool:
        """Whether either is in a current function."""
        return self.primary in CURRENT or self.secondary in CURRENT


@dataclass(frozen=True)
class _Step:
    """One step of a settings call: the catalog entry and arguments that send it, its
    text as sent, what reads back once it is in effect (nothing where the meter can't
    read the setting back), whether it is one that ``LEAVES_INPUT`` doesn't have, and
    the function it puts on a display."""

    entry: str
    args: dict | None
    text: str
    reads: _Reads
    moves_input: bool
    shows: tuple[Display, str] | None = None

    def after(self, before: Displays) -> Displays:
        """The displays as it is expected to leave them. A function on the primary
        turns the secondary off."""
        if self.shows is None:
            return before
        display, function = self.shows
        if display == "primary":
            return Displays(function, OFF)
        return Displays(before.primary, function)


@functools.cache
def _family_catalog(path) -> Catalog:
    return load_catalog(path)


def _answers(read: MeterConfiguration) -> dict[str, int | str | None]:
    """What the questions of ``_ASKED_BY`` answered in one reading."""
    auto = read.primary.autorange
    return {
        "AUTO?": None if auto is None else int(auto),
        "RANGE1?": read.primary.range_code,
        "RATE?": read.rate,
        "MOD?": read.modifiers,
        "HOLDTHRESH?": read.hold_threshold,
        "DBREF?": read.db_ref,
        "TRIGGER?": read.trigger,
    }


def _not_in_effect(
    steps: list[_Step],
    expected: Displays,
    answers: Mapping[str, int | str | None],
    read: Displays,
) -> str | None:
    """None if the displays read as expected after ``steps`` and every setting reads
    back as its step sent it, else each that doesn't, by its step. An unknown answer
    doesn't. A step answers for a modifier bit only until a later one sets it (DBCLR,
    then REL), but for its own setting even if a later one undid it (AUTO, then REL,
    which fixes the range)."""
    found = []
    later = 0  # the modifier bits a later step set
    for step in reversed(steps):
        off = []
        unread = [query for query in step.reads if answers[query] is None]
        for query, want in step.reads.items():
            answer = answers[query]
            shown = f"{query} read {'unknown' if answer is None else answer}"
            if isinstance(want, tuple):
                mask, bits = want[0] & ~later, want[1]
                later |= mask
                if mask and (not isinstance(answer, int) or (answer ^ bits) & mask):
                    off.append(shown)
            elif answer != want:
                off.append(f"{shown}, not {want}")
        if off:
            what = (
                "couldn't be verified" if len(unread) == len(off) else "isn't in effect"
            )
            found.append(f"{step.text} {what}: {' and '.join(off)}")
    if read != expected:
        found.append(
            f"after {steps[-1].text}, the displays read primary"
            f" {read.primary or 'unknown'}, secondary {read.secondary or 'unknown'},"
            f" not primary {expected.primary}, secondary {expected.secondary}"
        )
    return "; ".join(reversed(found)) or None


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
