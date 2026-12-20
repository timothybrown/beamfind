"""The Fluke 45 dialect family: the Tektronix DMM4020, the Fluke 8808A and the Fluke 45,
on a USB-serial cable. The bench file names the driver ``fluke45``, after the dialect
it drives.

Each model speaks one of two profiles, which its row names:

- ``dmm4020``: the DMM4020's own command set (its manual's chapter 4), which the
  8808A shares apart from its identity;
- ``fluke45``: the Fluke 45's, from its manual's chapter 5. Anything that answers
  ``FLUKE, 45`` is taken as one: a real Fluke 45, or a DMM4020 or 8808A in its
  panel's Fluke 45 mode. Range names on this profile come from the Fluke 45's
  table, and an emulating meter may number its ranges its own way, so its notice
  says so.

The link: every line setting comes from the bench file (the bench's meter runs at
9600 8N1); a line ends in CR LF, holds at most 50 bytes and gets a prompt (``=>``
done, ``?>`` not understood, ``!>`` understood but not done). Ctrl-C clears it.
``PRINT`` makes a DMM4020 send readings unasked, and they mix into replies, so
``stream_line`` tells them apart and the transport sets them aside;
``check_identity`` does too, and drops the echo of ``*IDN?`` a meter with echo on
sends first.

Until the server can judge the current path, the catalog's state-dependent forms
refuse whenever a current function is on either display, or the displays can't be
read (``live_predicates``).

The session: the connect sequence (``on_connect``: ``*ESR?``, ``PRINT 0``, LOCS),
the start of every sequence (``_start``: ``*ESR?``'s power-on bit, read in one
place, then the comparison with what Beamfind last set or read, and REMS for a
change), the hand-back's LOCS, and the one recovery attempt (``recover``: Ctrl-C,
then ``*IDN?``; otherwise the meter is absent, never quarantined).
"""

import contextlib
import math
import re
import time
from collections.abc import Callable
from typing import Literal

from beamfind.catalog.model import Form
from beamfind.catalog.scpi import ParsedCommand
from beamfind.config import UnitConfig
from beamfind.instruments.base import (
    IDENTITY_NEXT_STEP,
    IDN_ENTRY,
    Identity,
    ToolError,
    untested_notice,
)
from beamfind.meter.driver import MeterDriver, MeterModelRow
from beamfind.meter.readings import ConfigurationChanged
from beamfind.meter.types import (
    Display,
    DisplayState,
    MeterConfiguration,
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
)
from beamfind.transports.serial import LineFraming, SerialTransport, open_serial_port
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

# The catalog's predicates (``live_predicates``).
CURRENT_OR_UNKNOWN = "current_or_unknown"
ON_FLUKE45 = "on_fluke45_profile"
ON_DMM4020 = "on_dmm4020_profile"
HOLD_BEYOND_PROFILE = "hold_threshold_beyond_profile"
FLUKE45_HOLD_MAX = 3  # a Fluke 45's highest Touch Hold threshold
# The functions FUNC1? and FUNC2? name, and those that pass current through the
# meter's current jacks.
FUNCTIONS = frozenset(
    {"VDC", "VAC", "VACDC", "ADC", "AAC", "AACDC", "OHMS", "FREQ", "CONT", "DIODE"}
)
CURRENT_FUNCTIONS = frozenset({"ADC", "AAC", "AACDC"})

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
TRIGGER_WIRE = "*TRG"
# A stream printing every reading (PRINT 1) at the slowest rate, 2.5 a second,
# shows within this; one printing less often, or waiting for triggers, may not.
LISTEN_S = 1.0
STREAM_STEPS = (
    "turn the meter's print-only mode off at its panel (its RS-232 setup; PRINT 0"
    " in its own mode), then try again"
)
MENU_STEPS = (
    "the panel may be in a menu, which drops command lines: close it and try again"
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
    " Fluke 45 may number its ranges its own way."
)

# A reading as a meter streams it: a signed number with an exponent (``+1.0123E-3``,
# the overload ``+1E+9``, a Fluke 45's underload ``+1 E-9``), with its unit in
# format 2, and a second display's after a comma.
_NUMBER = r"[+-](?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+) ?E[+-][0-9]+"
_READING = rf"{_NUMBER}(?: [A-Z]+)?"
_VALUE = re.compile(rf"({_NUMBER})(?: ([A-Z]+))?")
_STREAMED = re.compile(rf"{_READING}(?:, ?{_READING})?")
_ECHO = "*IDN?"


def stream_line(line: str) -> bool:
    """Whether ``line`` reads as a reading the meter sent on its own (``PRINT``),
    which is never a reply to anything but a reading query."""
    return _STREAMED.fullmatch(line.strip()) is not None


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
    models = ROWS
    vid = None
    catalog_file = "fluke45.json"
    family_label = "Fluke 45 dialect"
    checked_text = "a DMM4020 on firmware 2.5 D2.0"
    untested_sentence = (
        "Readings should work; watch the first resistance, continuity, diode and"
        " current measurements, which act on the circuit, and say if a command is"
        " refused."
    )
    # In remote, the DMM4020 ignores every key but SHIFT and the S keys, and S1
    # then SHIFT gives the panel back (the bench); a real Fluke 45's is SHIFT
    # (F45 p. 5-29).
    local_key = "S1, then SHIFT (on a real Fluke 45, SHIFT alone)"
    predicates = frozenset(
        {CURRENT_OR_UNKNOWN, ON_FLUKE45, ON_DMM4020, HOLD_BEYOND_PROFILE}
    )
    transport_kind = "serial"
    line_framing = LineFraming(stream_line=stream_line)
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
        self._stream_stopped = False  # PRINT 0 answered: readings can be told apart
        self._setup_due = True  # the stream is still to be stopped on this link
        self._power_on_pending = False  # bit 7 seen, its meaning still to come
        self._expected_bits = 0  # *ESR? bits expected refusals set since the read
        self._last_esr: int | None = None
        self._pending_notes: list[str] = []  # for the next sequence's result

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
        settings = cls.line_settings_for(unit)
        return SerialTransport(
            lambda: open_serial_port(node, settings),
            settings,
            clock=time.monotonic,
            sleep=time.sleep,
            node=str(node.path),
            usb_path=node.usb_path,
            stream_line=settings.framing.stream_line,
        )

    # Identity

    def check_identity(self, reply: str) -> Identity:
        """The base's check, on the one line of ``reply`` that is the identity: the
        echo of ``*IDN?`` and any streamed reading set aside first. More than one
        line left, or none, is refused."""
        lines = [line.strip() for line in reply.split("\n")]
        kept = [
            line for line in lines if line and line != _ECHO and not stream_line(line)
        ]
        if len(kept) != 1:
            unit = self.unit.name
            raise ToolError(
                f"{unit}'s *IDN? read {reply!r}, not one line naming maker, model,"
                " serial and firmware",
                unit=unit,
                command="*IDN?",
                next_step=IDENTITY_NEXT_STEP,
            )
        return super().check_identity(kept[0])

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
        it, whether a Touch Hold threshold is beyond the profile's, and whether a
        current function is on either display, read now with FUNC1? and FUNC2? (a
        display whose function can't be read counts as current)."""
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
        if CURRENT_OR_UNKNOWN in parsed.form.refuse_when:
            primary = self._function(ctx, 1)
            secondary = self._function(ctx, 2)
            found[CURRENT_OR_UNKNOWN] = not (
                primary in FUNCTIONS - CURRENT_FUNCTIONS
                and secondary in (FUNCTIONS - CURRENT_FUNCTIONS) | {"off"}
            )
        return found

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
        while the link was down is still a takeover); ``*ESR?``
        read and cleared (bit 7 here means a power-up before this connection, so
        the meter is identified once more, a meter held in remote before this
        call counts it as a takeover, and an approved call is refused); the stream
        stopped (``_set_up_link``); then LOCS, unless the meter is recorded held in
        remote, so the panel is free and its remote state known."""
        if ctx.unit.remote != "held":
            self.forget()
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
                " wasn't sent: the panel couldn't be locked for it",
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
                " panel change or its power switch), so nothing was written"
            )
        else:
            what = f"{TREATED_AS_TAKEN_BACK} ({why}), so nothing was written"
        return ToolError(
            what,
            unit=unit,
            next_step=(
                "changes are refused until the user approves bench_reclaim; readings"
                f" still work ({unit}_status, {unit}_read)"
            ),
        )

    # Status and readings

    def jack_status(self, ctx: SequenceContext) -> dict:
        """Only the declaration is available until the probe record is loaded."""
        return {
            "declared": self.unit.current_jack,
            "last_probe": "no probe yet",
            "mismatch": "not loaded",
        }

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
        pp. 5-23 to 5-26).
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
        if state.trigger in (4, 5):
            key = "Choose trigger type 2 or 3 at the panel (DMM4020 p. 4-10)."
        elif state.trigger not in TRIGGER_TYPES:
            key = None
        elif ctx.unit.profile == FLUKE45_PROFILE:
            key = "SHIFT (on a meter emulating a Fluke 45, S1 then SHIFT)"
        else:
            key = "S1, then SHIFT"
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
                    resolution=_resolution(ctx.unit.profile, state, side),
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
        through the worker's identity check. The command that met it is never sent
        again, and what was remembered is kept. While a session held the meter in
        remote before this call, it counts as a takeover; when recovery fails,
        also while one holds it now. Both answered: OK, the result says the
        panel may be in a menu, and the next sequence stops the stream again.
        Anything else raises DeviceGone, naming the panel menu, the
        power switch and the RS-232 settings: the meter is then absent, and the
        next call opens it again. It raises nothing else and never quarantines or
        wedges the meter, which bench_safe never visits and which mustn't block
        bench_restart."""
        unit = self.unit.name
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
        except Exception as e:  # every failure is DeviceGone
            if step == "Ctrl-C":
                what = f"{unit} didn't answer Ctrl-C"
            else:
                what = f"{unit} answered Ctrl-C but not *IDN?"
            gone = DeviceGone(
                f"{what} after {error.command or 'a command'} lost its answer"
                f" ({type(e).__name__}: {e}): {GONE_STEPS}"
            )
            # A meter held in remote that drops lines (a menu the user opened
            # after taking the panel back) counts as a takeover here too.
            with contextlib.suppress(Exception):
                self._held_line_dropped(ctx, now=True)
            raise gone from e
        ctx.note(
            f"{unit} lost the answer to {error.command or 'a command'}, which wasn't"
            f" sent again; Ctrl-C and *IDN? then answered: {MENU_STEPS}"
        )
        self._held_line_dropped(ctx)
        # The panel may have turned the stream on meanwhile: stop it again first.
        transport = ctx.transport
        restart = getattr(transport, "start_stream_filter", None)
        if callable(restart):
            restart()
        self._stream_stopped = False
        self._setup_due = True
        return Health.OK

    def _held_line_dropped(self, ctx: SequenceContext, *, now: bool = False) -> None:
        """A takeover (remote unknown) when a session held the meter in remote
        before this call (or, with ``now``, holds it now, as this call's own
        change may have left it) and it isn't taken back already."""
        held = ctx.remote_at_start == "held" or (now and ctx.unit.remote == "held")
        if held and ctx.remote_hold() != "taken_back":
            ctx.report_takeover(
                f"{self.unit.name} dropped a line while a session held it in"
                " remote, as an open panel menu does",
                remote="unknown",
            )

    def observe_reply(self, ctx: SequenceContext, entry_id: str, reply: str) -> None:
        """An ``*IDN?`` reply that begins with the command itself shows the meter
        echoes each line: the transport then drops the echo from every reply."""
        if entry_id == IDN_ENTRY and reply.split("\n", 1)[0].strip() == _ECHO:
            transport = ctx.transport
            if transport is not None and hasattr(transport, "echo"):
                transport.echo = True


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
# Fluke 45 pp. 3-6, 3-7 and 5-25. Range codes change meaning with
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


def _resolution(
    profile: str | None, state: MeterConfiguration, side: DisplayState
) -> float | None:
    rate, code, function = state.rate, side.range_code, side.function
    if rate is None or code is None or function is None or state.modifiers != 0:
        return None
    if profile == DMM4020_PROFILE:
        if function in ("CONT", "DIODE") and code == 1 and rate == "F":
            return 0.01 if function == "CONT" else 0.0001
        table, shift = _DMM_S, 0 if rate == "S" else 1
    elif profile == FLUKE45_PROFILE:
        table, shift = (_F45_S if rate == "S" else _F45_M), 1 if rate == "F" else 0
    else:
        return None
    # No reliable count size for frequency or for a range we cannot map.
    counts = table.get(function, ())
    if not 1 <= code <= len(counts):
        return None
    return 10.0 ** (counts[code - 1] + shift)
