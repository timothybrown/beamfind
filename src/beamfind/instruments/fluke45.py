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
"""

import re
import time
from collections.abc import Callable

from beamfind.catalog.model import Form
from beamfind.catalog.scpi import ParsedCommand
from beamfind.config import UnitConfig
from beamfind.instruments.base import (
    IDENTITY_NEXT_STEP,
    Identity,
    ToolError,
    untested_notice,
)
from beamfind.meter.driver import MeterDriver, MeterModelRow
from beamfind.sim.fluke45 import SimDMM4020
from beamfind.transports import discovery
from beamfind.transports.base import InstrumentRefused, Transport, TransportError
from beamfind.transports.serial import LineFraming, SerialTransport, open_serial_port
from beamfind.workers import SequenceContext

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

RANGE_TABLE_SENTENCE = (
    "Range names come from the Fluke 45 manual's table, and a meter emulating a"
    " Fluke 45 may number its ranges its own way."
)

# A reading as a meter streams it: a signed number with an exponent (``+1.0123E-3``,
# the overload ``+1E+9``, a Fluke 45's underload ``+1 E-9``), with its unit in
# format 2, and a second display's after a comma.
_READING = r"[+-](?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+) ?E[+-][0-9]+(?: [A-Z]+)?"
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
        secondary the meter refuses to name with a bare ``!>`` (the bench's answer
        with none on), or None when unknown. A ``!>`` after any line but an echo of
        the query or a streamed reading isn't that answer, so it is unknown."""
        try:
            reply = ctx.query("function.query", {"n": display})
        except InstrumentRefused as refused:
            if display != 2 or refused.prompt != "!>":
                return None
            echo = f"FUNC{display}?"
            data = [
                line
                for line in (line.strip() for line in refused.lines)
                if line and line != echo and not stream_line(line)
            ]
            return None if data else "off"
        text = reply.strip()
        return text if text in FUNCTIONS else None

    # Remote

    def hand_back(self, ctx: SequenceContext) -> None:
        """Give the panel back with LOCS, recorded "unknown" before and "local"
        after, so a failure in between leaves the hand-back to finish it."""
        ctx.record_remote("unknown")
        with ctx.framing():
            ctx.send("local")
        ctx.record_remote("local")
