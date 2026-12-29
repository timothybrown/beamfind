"""What Tektronix's scopes have in common since the TDS 500: their words, how they print
numbers, the event queue, the panel's lock and the acquisition counter.

``TekScope`` is the ``CountingScope`` of the families here. Every command goes by its ID in
the family's own catalog, so where two generations spell one differently, such as
``TRIGger:A:MODe`` and ``TRIGger:MAIn:MODe``, the code is the same. The pages in the comments
(Prog) are the MSO2000B's programmer manual's, 077-0738-00."""

import dataclasses
import math
import re
from abc import abstractmethod
from collections.abc import Mapping
from decimal import Decimal
from fractions import Fraction
from typing import Any, ClassVar

from beamfind.catalog.model import WIRE_INFIX
from beamfind.catalog.scpi import ParsedCommand, render
from beamfind.config import ConfigError, UnitConfig
from beamfind.instruments.base import ToolError
from beamfind.numbers import Sentinel, parse_nr3
from beamfind.scope.base import unchanged
from beamfind.scope.captures import SIGN_UNKNOWN
from beamfind.scope.configure import check_averages, check_models, check_offset
from beamfind.scope.counting import CountingScope
from beamfind.scope.driver import (
    PanelLock,
    ScopeModelRow,
    StopAfter,
    Unsupported,
)
from beamfind.scope.types import (
    AcquisitionChange,
    AcquisitionMode,
    AcquisitionSettings,
    Bounds,
    ChannelChange,
    ChannelSettings,
    LogicChange,
    OffsetBasis,
    TriggerChange,
    TriggerSettings,
    TriggerState,
)
from beamfind.transports.base import ContractViolation, ReplyKind
from beamfind.workers import SequenceContext, UnitState

SENTINELS: Mapping[float, str] = {9.9e37: "infinite", 9.91e37: "not a number"}
# The scope's words, short and long (headers off), and the class's word for each.
_ACQ_MODES: dict[str, AcquisitionMode] = {
    "SAM": "sample",
    "SAMPLE": "sample",
    "AVE": "average",
    "AVERAGE": "average",
}
_STOP_AFTER: dict[str, StopAfter] = {
    "RUNST": "runstop",
    "RUNSTOP": "runstop",
    "SEQ": "sequence",
    "SEQUENCE": "sequence",
}
_TRIGGER_MODES = {"AUTO": "auto", "NORM": "normal", "NORMAL": "normal"}
_SLOPES = {"RIS": "rising", "RISE": "rising", "FALL": "falling"}
_COUPLINGS = {"AC": "ac", "DC": "dc", "GND": "gnd"}
# TRIGger:STATE? reads ARMED, AUTO, READY, SAVE or TRIGGER (Prog 2-347).
_TRIGGER_STATES: dict[str, TriggerState] = {
    "ARMED": "armed",
    "READY": "ready",
    "TRIG": "triggered",
    "TRIGGER": "triggered",
    # It has the main trigger, and waits for the delayed one (TDS PM p. 2-342).
    "PART": "triggered",
    "PARTIAL": "triggered",
    "AUTO": "auto",
    "SAV": "saved",
    "SAVE": "saved",
    "INS": "instavu",
    "INSTAVU": "instavu",
    "FAST": "fastframe",
    "FASTFRAME": "fastframe",
}
# The headers TRIGger:STATE? may carry if headers are on, short and long.
_STATE_HEADERS = ("TRIGGER:STATE ", ":TRIGGER:STATE ", "TRIG:STATE ", ":TRIG:STATE ")
_LOCKS: dict[str, PanelLock] = {"NON": "unlocked", "NONE": "unlocked", "ALL": "locked"}
# LOCk?'s header, which comes first while headers are on (the sim's ``:LOC``).
_LOCK_HEADER = re.compile(r":?LOC(?:K)?[ \t\r\n]+", re.IGNORECASE)
# The class's words to the catalog's values.
_SET_COUPLING = {"ac": "AC", "dc": "DC", "gnd": "GND"}
_SET_TRIGGER_MODE = {"auto": "AUTO", "normal": "NORMal"}
_SET_SLOPE = {"rising": "RISe", "falling": "FALL"}
_SET_ACQ_MODE = {"sample": "SAMple", "average": "AVErage"}
_NR1 = re.compile(r"\+?[0-9]+")
# The notices on_connect leaves about the front panel's lock (Prog 2-172, 2-348).
# {found} is one of PANEL_FOUND's.
PANEL_FOUND = {
    "locked": "was locked when Beamfind connected (LOCk? read ALL)",
    "unknown": (
        "couldn't be read as locked or unlocked when Beamfind connected (LOCk? read"
        " none of its known replies)"
    ),
}
PANEL_RELEASED = (
    "{unit}'s front panel {found}, so Beamfind released it (UNLock ALL): it now"
    " reads unlocked, and its controls work"
)
PANEL_STILL_LOCKED = (
    "{unit}'s front panel {found}; Beamfind sent UNLock ALL, but LOCk? then read"
    " {after}, so its controls may still be locked. Beamfind tries again at the"
    " next call"
)
# The worker decodes bytes as Latin-1. Python's bare strip also removes
# corrupt bytes such as 0x85, which could make a bad switch reply read as off.
_REPLY_SPACE = " \t\r\n"


def _clean_text(reply: str) -> bool:
    """Allow printable text and the spacing the instrument uses."""
    return all(c.isprintable() or c in _REPLY_SPACE for c in reply)


def _upper(reply: str) -> str:
    return reply.strip(_REPLY_SPACE).upper()


def _word[T](reply: str, table: Mapping[str, T]) -> T | None:
    return table.get(_upper(reply))


def _switch(reply: str) -> bool | None:
    return {"0": False, "1": True}.get(reply.strip(_REPLY_SPACE))


def _count(reply: str) -> int | None:
    text = reply.strip(_REPLY_SPACE)
    if not _NR1.fullmatch(text) or float(text) in SENTINELS:
        return None
    try:
        return int(text)
    except ValueError:  # a preamble count beyond the integer conversion limit
        return None


def _number(reply: str) -> float | None:
    """The reply's number, or None for a sentinel or a reply that isn't one."""
    try:
        value = parse_nr3(reply, SENTINELS)
    except ValueError:
        return None
    if isinstance(value, Sentinel):
        return None
    # A nonzero significand that underflowed isn't a reading of zero.
    if value == 0 and re.search("[1-9]", reply.upper().partition("E")[0]):
        return None
    return value


def _setting_number(reply: str) -> float | None:
    """Only report a setting if its decimal value survives float conversion.
    Lost digits can falsely confirm a request or move a reading into range."""
    value = _number(reply)
    if value and Decimal(reply) != Decimal(str(value)):
        return None
    return value


def _positive(value: float | None) -> float | None:
    return value if value is not None and value > 0 else None


def _reading_bounds(reply: str) -> tuple[Fraction, Fraction]:
    """Possible magnitudes behind an individual setting reading. The bench
    reports four places after the decimal in engineering notation (2026-12-13,
    12:52Z). Allow half a last place, less if the reply gives more digits.
    At a power of 1000 the step from below is 1000 times smaller."""
    value = Decimal(reply).copy_abs()
    exponent = value.adjusted() // 3 * 3
    unit = Fraction(10) ** exponent
    center = Fraction(value)
    half = min(unit / 10_000, Fraction(10) ** value.as_tuple().exponent) / 2
    below = min(half, unit / 20_000_000) if center == unit else half
    return center - below, center + half


def _read_setting(reply: str) -> tuple[float | None, Bounds | None]:
    # Zero has no engineering decade. Only a saved zero matches it.
    value = _setting_number(reply)
    return value, _reading_bounds(reply) if value else None


def _unquoted(reply: str, *, label: bool = False) -> str | None:
    """Labels may be empty and use either delimiter (Prog 2-7–8).
    Keep the narrower double-quoted form for probe identification."""
    text = reply.strip(_REPLY_SPACE)
    if re.fullmatch(r'"(?:[^"]|"")*"', text):
        text = text[1:-1].replace('""', '"')
    elif label and re.fullmatch(r"'(?:[^']|'')*'", text):
        text = text[1:-1].replace("''", "'")
    else:
        return None
    return text if text.isprintable() and (label or text.strip(_REPLY_SPACE)) else None


# ALLEv?'s reply: <code>,<quoted string> pairs, with a header first while headers
# are on (the sim's ``:ALLE``). A quoted string opens and closes with the same
# quote, " or ', and holds that quote doubled (Prog p. 2-7, quoted strings, rules
# 1 to 3), so a comma, a number or the other quote inside it is text. The pairs
# are delimited by commas (Prog 2-67); the manual's own example has none between
# two events, which is just as clear, so it is taken too.
_ALLEV_HEADER = re.compile(r":?ALLE(?:V)?[ \t\r\n]+", re.IGNORECASE)
_EVENT_CODE = re.compile(r"[ \t\r\n]*(-?[0-9]+)[ \t\r\n]*,[ \t\r\n]*")


def parse_events(reply: str) -> list[tuple[int, str]] | None:
    """ALLEv?'s reply as (code, text) pairs, or None for a reply without that
    structure."""
    if not _clean_text(reply):
        return None
    text = reply.strip(_REPLY_SPACE)
    header = _ALLEV_HEADER.match(text)
    if header is not None:
        text = text[header.end() :]
    events: list[tuple[int, str]] = []
    i = 0
    while True:
        code = _EVENT_CODE.match(text, i)
        if code is None or code.end() >= len(text) or text[code.end()] not in "\"'":
            return None
        quote = text[code.end()]
        i = code.end() + 1
        parts = []
        while True:
            end = text.find(quote, i)
            if end < 0:
                return None  # the string never closes
            parts.append(text[i:end])
            if text.startswith(quote, end + 1):  # a doubled quote is one quote
                parts.append(quote)
                i = end + 2
                continue
            i = end + 1
            break
        try:
            number = int(code[1])
        except ValueError:  # beyond Python's integer conversion limit
            return None
        events.append((number, "".join(parts)))
        rest = text[i:].lstrip(_REPLY_SPACE)
        if not rest:
            return events
        i = len(text) - len(rest)
        if rest.startswith(","):
            i += 1
        elif not re.match(r"-?[0-9]", rest):
            return None


_PREAMBLE_NUMBERS = ("XINCR", "XZERO", "YMULT", "YOFF", "YZERO")


def calibration(preamble: Mapping[str, str]) -> dict[str, float]:
    """Read the same Tek calibration from a live transfer or a stored record."""
    numbers = {}
    for field in _PREAMBLE_NUMBERS:
        value = _number(preamble.get(field, ""))
        if value is None:
            raise ValueError(f"{field} isn't a reading: {preamble.get(field)!r}")
        numbers[field] = value
    if numbers["XINCR"] <= 0:
        raise ValueError(f"XINCR isn't above 0: {preamble['XINCR']!r}")
    return numbers


def read_block(block: bytes) -> bytes:
    """A definite-length block's data. ValueError, saying why, for anything else."""
    if (
        len(block) < 2
        or block[:1] != b"#"
        or not block[1:2].isdigit()
        or block[1:2] == b"0"
    ):
        raise ValueError("no definite-length block follows the preamble")
    digits = int(block[1:2])
    count_text = block[2 : 2 + digits]
    if len(count_text) != digits or not count_text.isdigit():
        raise ValueError("the block's byte count is cut short")
    declared = int(count_text)
    data = block[2 + digits :]
    if len(data) != declared:
        raise ValueError(f"the block declares {declared} bytes but carries {len(data)}")
    return data


def _offset_basis(
    scale_bounds: Bounds, gain_bounds: Bounds, scales: tuple[Fraction, Fraction]
) -> OffsetBasis | None:
    """Project the possible input scales onto each reading's interval."""
    lowest, highest = scales
    sl, sh = scale_bounds
    gl, gh = gain_bounds
    if sh * gh < lowest or sl * gl > highest:
        return None
    return OffsetBasis(
        (max(gl, lowest / sh), min(gh, highest / sl)),
        (max(sl, lowest / gh), min(sh, highest / gl)),
    )


INVERTED = "{ch} is inverted at the scope: this recording's values have the signal's opposite sign."
# Beside the warning that the count reads 0. The bench, 2026-12-29.
MAYBE_TURNED = (
    "Invert may have been changed since this recording. Its values keep the sign that they"
    " were recorded with."
)


class TekScope(CountingScope):
    """What the families share. Each still has its capabilities, its settings that read or
    write another way, its transfer, its setups and its screenshot."""

    _state: UnitState | None = None
    # Latin-1 bytes such as 0x85 beside a model or serial are not Tek padding.
    idn_padding = _REPLY_SPACE
    # What a single reading of the trigger's state doesn't say, as a standing notice.
    trigger_state_notice: ClassVar[str]
    # Volts per division at the input: the least and the most.
    input_scales: ClassVar[tuple[Fraction, Fraction]]
    # The catalog's ID of a probe's gain, and what a channel is read as.
    gain_entry: ClassVar[str] = "channel.gain"
    channel_settings: ClassVar[type[ChannelSettings]] = ChannelSettings
    # The class's words for a bandwidth limit, to the catalog's values.
    set_bandwidth: ClassVar[Mapping[str, str]]
    # The scope's words for the kinds of trigger, and the catalog's value for edge.
    trigger_types: ClassVar[Mapping[str, str]]
    set_edge: ClassVar[str] = "EDGE"
    # And for the power line as its source.
    set_line: ClassVar[str] = "LINE"
    # And for its acquisition modes, those that Beamfind only reads included.
    acquisition_modes: ClassVar[Mapping[str, str]] = _ACQ_MODES

    @classmethod
    def parse_firmware(cls, field: str) -> str | None:
        """The ``FV:`` token's version (``CF:91.1CT FV:v1.56`` gives ``v1.56``), or
        None for a field without exactly one, or with an empty one."""
        if not _clean_text(field):
            return None
        tokens = [token for token in field.split() if token.startswith("FV:")]
        if len(tokens) != 1:
            return None
        version = tokens[0].removeprefix("FV:")
        return version or None

    def _row(self, ctx: SequenceContext) -> ScopeModelRow:
        identity = ctx.unit.identity
        if identity is None:  # the worker identifies before any hook runs
            raise ToolError(
                f"{self.unit.name} hasn't been identified", unit=self.unit.name
            )
        row = identity.row
        assert isinstance(row, ScopeModelRow)
        return row

    def _channel(self, ctx: SequenceContext, ch: str) -> int:
        """``ch``'s number, if this model has it; ToolError, nothing sent, if not."""
        row = self._row(ctx)
        count = row.analog_channels
        match = re.fullmatch(r"CH([1-9])", ch) if isinstance(ch, str) else None
        if match is None or int(match[1]) > count:
            names = [f"CH{n}" for n in range(1, count + 1)]
            listed = (
                names[0] if count == 1 else f"{', '.join(names[:-1])} and {names[-1]}"
            )
            raise ToolError(
                f"{self.unit.name} ({row.idn_model}) has {listed}; there's no {ch!r}",
                unit=self.unit.name,
            )
        return int(match[1])

    def _q(self, ctx: SequenceContext, entry: str, n: int | None = None) -> str:
        return ctx.query(entry, None if n is None else {"x": n})

    def validate_unit(self, unit: UnitConfig) -> None:
        """A scope has no outputs: refuse ``limits``, which would have nothing to
        bound. The bench file has no combine key (Plan 1.2 removed it), so the
        file's own model refuses one for any unit."""
        if unit.limits:
            raise ConfigError(
                f"scope {unit.name}: a scope has no outputs, so it takes no limits;"
                f" remove its limits for {', '.join(sorted(unit.limits))}"
            )

    def on_connect(self, ctx: SequenceContext) -> None:
        """A connection's set-up: response headers off first, so every read-back
        is the bare value (inside ``ctx.framing()``: connection set-up, never the
        caller's write); then the panel lock. A panel not read as unlocked (locked,
        or a reply in no known form) is released (``panel_release``, connection
        set-up, which keeps no setup first: it isn't a change to the user's
        setup) and read again. A notice says what was found and done, and stands until the next
        set-up replaces it. If the lock still doesn't read as unlocked, set-up
        isn't complete: it raises, so the worker runs it again at the next call
        (once a call) and refuses calls that write until it completes."""
        # check_wire has no context. Keep the worker's live state, never a
        # cached identity that could survive a change of scope.
        self._state = ctx.unit
        ctx.edit_notices(
            lambda notices: (
                notices
                if self.trigger_state_notice in notices
                else [self.trigger_state_notice, *notices]
            )
        )
        with ctx.framing():
            ctx.send("header", {"state": "OFF"})
        unit = self.unit.name
        lock = self.panel_lock_state(ctx)
        if lock == "unlocked":
            self._panel_notice(ctx, None)
            return
        found = PANEL_FOUND[lock]
        self.panel_release(ctx)
        after = self.panel_lock_state(ctx)
        if after == "unlocked":
            self._panel_notice(ctx, PANEL_RELEASED.format(unit=unit, found=found))
            return
        read = "ALL" if after == "locked" else "none of its known replies"
        self._panel_notice(
            ctx, PANEL_STILL_LOCKED.format(unit=unit, found=found, after=read)
        )
        raise ToolError(
            f"{unit}'s front panel didn't read as unlocked after UNLock ALL (LOCk?"
            f" read {read}); set-up runs again at the next call",
            unit=unit,
            command="LOCk?",
        )

    def _panel_notice(self, ctx: SequenceContext, notice: str | None) -> None:
        """Make ``notice`` the unit's one standing panel notice, or with None,
        withdraw the last one. The list is replaced, never changed."""
        old = getattr(self, "_panel_text", None)
        self._panel_text = notice

        def edit(notices: list[str]) -> list[str]:
            kept = [n for n in notices if n != old]
            if notice is not None and notice not in kept:
                kept.append(notice)
            return kept

        if old is not None or notice is not None:
            ctx.edit_notices(edit)

    def collect_errors(self, ctx: SequenceContext) -> list[str]:
        """The worker's read of the errors at the end of every sequence:
        ``read_errors``, ``*ESR?`` then ``ALLEv?``."""
        return self.read_errors(ctx)

    def read_errors(self, ctx: SequenceContext) -> list[str]:
        """``*ESR?`` (which moves the events it summarizes to the queue), then
        ``ALLEv?``, which reads and empties the queue as ``code,"text"`` pairs
        (Prog 2-67, 2-147), each given as ``"<code> <text>"``. Code 0 is no event;
        code 1 says events came after ``*ESR?`` read the register, which ALLEv?
        can't give until the next ``*ESR?`` (Prog p. 3-5), so a note says so and
        the next call's read reports them. A reply in neither form is never taken for no errors: it is a reply
        the driver can't parse, so ``ctx.poison`` (Global Constraints): nothing
        more is sent on the connection, ALLEv? after a bad ``*ESR?`` included."""

        def error_reply(entry: str) -> str:
            try:
                return ctx.query(entry)
            except ContractViolation as error:
                # A fully consumed reply leaves USBTMC in sync, but Tek
                # recovery also requires a parseable error reply.
                ctx.poison(str(error))

        esr = error_reply("common.esr").strip(_REPLY_SPACE)
        register = _count(esr)
        if register is None or register > 255:
            ctx.poison(f"*ESR? read {esr!r}, not the event register's number")
        reply = error_reply("events.all")
        events = parse_events(reply)
        if events is None:
            ctx.poison(
                f"ALLEv? read {reply.strip(_REPLY_SPACE)!r}, not the event queue's"
                ' code,"text" pairs'
            )
        found = []
        for code, text in events:
            if code == 1:
                found.append(
                    f"an event came after *ESR? read the scope's event register, so"
                    f" ALLEv? couldn't give it yet ({code} {text}); the next call's"
                    " error read reports it"
                )
            elif code != 0:
                found.append(f"{code} {text}")
        return found

    def panel_lock_state(self, ctx: SequenceContext) -> PanelLock:
        """``LOCk?`` (Prog 2-172): bare, or after its header while headers are on
        (a HEADer OFF that didn't take), so a locked panel never reads as unknown
        for that alone."""
        reply = ctx.query("lock").strip(_REPLY_SPACE)
        header = _LOCK_HEADER.match(reply)
        if header is not None:
            reply = reply[header.end() :]
        return _word(reply, _LOCKS) or "unknown"

    def panel_release(self, ctx: SequenceContext) -> None:
        """``UNLock ALL`` (Prog 2-348). Connection set-up, not a change to the
        user's setup, so it saves nothing first."""
        ctx.send("unlock", {"value": "ALL"})

    def trigger_state(self, ctx: SequenceContext) -> TriggerState:
        """One ``TRIGger:STATE?``; a reply in none of its forms is ``"unknown"``."""
        text = _upper(ctx.query("trigger.state"))
        for header in _STATE_HEADERS:
            if text.startswith(header):
                text = text.removeprefix(header).strip(_REPLY_SPACE)
                break
        return _TRIGGER_STATES.get(text, "unknown")

    def force_trigger(self, ctx: SequenceContext) -> None:
        ctx.send("trigger.force", {"value": "FORCe"})

    @classmethod
    def _channel_inputs(
        cls, gain_reply: str, scale_reply: str
    ) -> tuple[
        float | None, float | None, Bounds | None, Bounds | None, OffsetBasis | None
    ]:
        gain = _positive(_setting_number(gain_reply))
        scale = _positive(_setting_number(scale_reply))
        scale_bounds = _reading_bounds(scale_reply) if scale else None
        if gain is not None and not math.isfinite(1 / gain):
            gain = None
        gain_bounds = _reading_bounds(gain_reply) if gain is not None else None
        basis = None
        if scale_bounds is not None and gain_bounds is not None:
            basis = _offset_basis(scale_bounds, gain_bounds, cls.input_scales)
            if basis is None:
                scale = None
        return gain, scale, gain_bounds, scale_bounds, basis

    def _check_live_offset(self, ctx: SequenceContext, ch: str, volts: float) -> None:
        n = self._channel(ctx, ch)
        gain, scale, *_ = self._channel_inputs(
            self._q(ctx, self.gain_entry, n), self._q(ctx, "channel.scale", n)
        )
        current = ChannelSettings(probe_gain=gain, volts_per_div=scale)
        check_offset(self, ch, ChannelChange(offset_v=volts), current)

    @abstractmethod
    def _channel_rest(self, ctx: SequenceContext, n: int) -> dict[str, Any]:
        """The fields of ``channel_settings`` that each family reads in its own way."""

    def _say_sign(self, ctx: SequenceContext, ch: str, inverted: bool | None) -> str:
        """Say what a reader of a recording has to know, for whoever reads it from the
        screen too: ``inverted`` is as it's set now, which needn't be the record's. A change
        sets the count to 0, but for a restore's. Gives the word that the record's preamble
        keeps."""
        if getattr(ctx, "reads_screen", False):
            if self.zeroes_count:  # so its count says nothing
                inverted = None
            elif not ctx.unchanged or ch in self._turned:
                ctx.note(MAYBE_TURNED, once=True)
                return "?"
        if inverted is None:
            ctx.note(f"{ch}'s recording {SIGN_UNKNOWN}")
        elif inverted:
            ctx.note(INVERTED.format(ch=ch), once=True)
        return {True: "1", False: "0", None: "?"}[inverted]

    def channel_get(self, ctx: SequenceContext, ch: str) -> ChannelSettings:
        n = self._channel(ctx, ch)
        gain_reply = self._q(ctx, self.gain_entry, n)
        enabled = _switch(self._q(ctx, "select", n))
        gain, scale, gain_bounds, scale_bounds, basis = self._channel_inputs(
            gain_reply, self._q(ctx, "channel.scale", n)
        )
        offset, offset_bounds = _read_setting(self._q(ctx, "channel.offset", n))
        if gain_bounds is not None and offset is not None:
            smallest = offset_bounds[0] if offset_bounds else Fraction(0)
            if basis is not None:
                if not basis.possible(self.capabilities.offset_ranges, smallest):
                    offset = None
            else:
                # No scale. Only the largest limit can rule out a reading.
                limit = self.capabilities.offset_limit(None)
                if limit is None or smallest * gain_bounds[0] > limit:
                    offset = None
        return self.channel_settings(
            enabled=enabled,
            volts_per_div=scale,
            offset_v=offset,
            position_div=_setting_number(self._q(ctx, "channel.position", n)),
            coupling=_word(self._q(ctx, "channel.coupling", n), _COUPLINGS),
            probe_gain=gain,
            gain_bounds=gain_bounds,
            scale_bounds=scale_bounds,
            offset_bounds=offset_bounds,
            **self._channel_rest(ctx, n),
        )

    def _probe_set(self, ctx: SequenceContext, n: int, ratio: float) -> None:
        ctx.send("channel.gain", {"x": n, "gain": 1.0 / ratio})

    def channel_set(
        self, ctx: SequenceContext, ch: str, change: ChannelChange
    ) -> ChannelSettings:
        n = self._channel(ctx, ch)
        if change.probe_type is not None:
            raise ToolError(
                f"{ch}'s probe type is what the probe reports; it can't be set",
                unit=self.unit.name,
            )
        if change.coupling is not None and change.coupling not in _SET_COUPLING:
            raise ToolError(
                f"{ch}'s coupling is ac, dc or gnd, not {change.coupling!r}",
                unit=self.unit.name,
            )
        limit = change.bandwidth_limit
        if limit is not None and limit not in self.set_bandwidth:
            raise ToolError(
                f"{ch}'s bandwidth limit is {' or '.join(self.set_bandwidth)}, not"
                f" {limit!r}",
                unit=self.unit.name,
            )
        if change.probe_ratio is not None:
            self.require_probe_ratio(ctx, ch)
        # The unit first: the numbers after it count in it.
        if change.unit is not None:
            ctx.send("channel.unit", {"x": n, "unit": change.unit})
            if (unit := self.channel_unit(ctx, ch)) != change.unit:
                raise ToolError(
                    f"{ch}'s unit reads {unit or 'not read'}, not {change.unit}, so its other"
                    " settings weren't sent",
                    unit=self.unit.name,
                )
        if change.inverted is not None:
            state = "ON" if change.inverted else "OFF"
            ctx.send("channel.invert", {"x": n, "state": state})
        # At 50 ohms the largest scale is a smaller one.
        if change.impedance is not None:
            ohms = "FIFty" if change.impedance == "50ohm" else "MEG"
            ctx.send("channel.impedance", {"x": n, "ohms": ohms})
        # The probe first: the scale and offset are at the probe tip.
        if change.probe_ratio is not None:
            self._probe_set(ctx, n, change.probe_ratio)
        if change.volts_per_div is not None:
            ctx.send("channel.scale", {"x": n, "volts_per_div": change.volts_per_div})
        if change.offset_v is not None:
            self._check_live_offset(ctx, ch, change.offset_v)
            ctx.send("channel.offset", {"x": n, "volts": change.offset_v})
        if change.position_div is not None:
            ctx.send("channel.position", {"x": n, "divisions": change.position_div})
        if change.coupling is not None:
            ctx.send(
                "channel.coupling", {"x": n, "coupling": _SET_COUPLING[change.coupling]}
            )
        if limit is not None:
            ctx.send("channel.bandwidth", {"x": n, "limit": self.set_bandwidth[limit]})
        if change.enabled is not None:
            ctx.send("select", {"x": n, "state": "ON" if change.enabled else "OFF"})
        return self.channel_get(ctx, ch)

    @abstractmethod
    def _source(self, ctx: SequenceContext, reply: str) -> str | None:
        """The edge trigger's source as the class names it, or None if it isn't one that
        this model is known to have."""

    @abstractmethod
    def _level(self, ctx: SequenceContext, source: str) -> tuple[str, int | None]:
        """The catalog's ID of the level of the input ``source``, and the input's number
        if that needs one. ToolError for an input that this model lacks."""

    def level_channel(self, ctx: SequenceContext) -> str:
        # Even under a panel trigger such as video, the stored edge source
        # decides which level to set when switching back to edge.
        source = self._source(ctx, ctx.query("trigger.source"))
        if source in (None, "line", "aux", "ext", "ext5"):
            raise ToolError(
                f"the trigger level needs a channel source. The source is"
                f" {source or 'not read'}",
                unit=self.unit.name,
            )
        return source

    def _logic_set(self, ctx: SequenceContext, change: LogicChange) -> TriggerSettings:
        raise Unsupported("This scope has no digital lines")

    def _holdoff_set(self, ctx: SequenceContext, seconds: float) -> None:
        ctx.send("trigger.holdoff", {"seconds": seconds})

    def trigger_set(
        self, ctx: SequenceContext, change: TriggerChange | LogicChange
    ) -> TriggerSettings:
        if isinstance(change, LogicChange):
            return self._logic_set(ctx, change)
        unit = self.unit.name
        if change.type is not None and change.type != "edge":
            raise ToolError(
                f"expected an edge change, got {change.type!r}",
                unit=unit,
            )
        if change.mode is not None and change.mode not in _SET_TRIGGER_MODE:
            raise ToolError(
                f"the trigger mode is auto or normal, not {change.mode!r}", unit=unit
            )
        if change.slope is not None and change.slope not in _SET_SLOPE:
            raise ToolError(
                f"the trigger slope is rising or falling, not {change.slope!r}",
                unit=unit,
            )
        source = change.source
        if source is not None and source != "line":
            self._level(ctx, source)
        edge_fields = [
            name
            for name, value in (
                ("source", source),
                ("slope", change.slope),
                ("level", change.level_v),
            )
            if value is not None
        ]
        if edge_fields and change.type is None:
            # The edge settings set nothing active under another type.
            kind = _word(ctx.query("trigger.type"), self.trigger_types)
            if kind != "edge":
                raise ToolError(
                    f"the trigger type is {kind or 'not read'}; the {', '.join(edge_fields)}"
                    " set here are the edge trigger's, so they would change nothing"
                    f" active; {unchanged(ctx)}",
                    unit=unit,
                    next_step="Set the type to edge with them.",
                )
        level_channel = None
        if change.level_v is not None:
            if source == "line":
                raise ToolError(
                    "a trigger level needs a channel source. The source is line",
                    unit=unit,
                )
            level_channel = source or self.level_channel(ctx)
            if (
                change.expected_source is not None
                and level_channel != change.expected_source
            ):
                raise ToolError(
                    "the edge source changed before setting the level", unit=unit
                )
            entry, n = self._level(ctx, level_channel)
            if entry == "trigger.digital_level" and not -20 <= change.level_v <= 20:
                raise ToolError("the digital threshold must be within ±20 V", unit=unit)
        if change.type is not None:
            ctx.send("trigger.type", {"type": self.set_edge})
        if change.mode is not None:
            ctx.send("trigger.mode", {"mode": _SET_TRIGGER_MODE[change.mode]})
        if source is not None:
            word = self.set_line if source == "line" else source.upper()
            ctx.send("trigger.source", {"source": word})
        if change.slope is not None:
            ctx.send("trigger.slope", {"slope": _SET_SLOPE[change.slope]})
        if level_channel is not None:
            ctx.send(entry, ({} if n is None else {"x": n}) | {"volts": change.level_v})
        if change.holdoff_s is not None:
            self._holdoff_set(ctx, change.holdoff_s)
        result = self.trigger_get(ctx)
        if level_channel is not None and result.source != level_channel:
            # The source write may have been ignored, or the panel changed it.
            # The active channel's level says nothing about the one we set.
            names = {"level_v", "level"} & {f.name for f in dataclasses.fields(result)}
            return dataclasses.replace(result, **dict.fromkeys(names))
        return result

    def acquisition_get(self, ctx: SequenceContext) -> AcquisitionSettings:
        averages = _count(ctx.query("acquire.numavg"))
        return AcquisitionSettings(
            mode=_word(ctx.query("acquire.mode"), self.acquisition_modes),
            averages=averages if averages in self.capabilities.average_counts else None,
            numacq=_count(ctx.query("acquire.numacq")),
            running=_switch(ctx.query("acquire.state")),
        )

    def acquisition_set(
        self, ctx: SequenceContext, change: AcquisitionChange
    ) -> AcquisitionSettings:
        self.acquisition_write(ctx, change)
        return self.acquisition_get(ctx)

    def acquisition_write(
        self, ctx: SequenceContext, change: AcquisitionChange
    ) -> None:
        unit = self.unit.name
        if change.mode is not None and change.mode not in _SET_ACQ_MODE:
            raise ToolError(
                f"the acquisition mode is sample or average, not {change.mode!r}",
                unit=unit,
            )
        check_averages(self, change.averages)
        if change.mode is not None:
            ctx.send("acquire.mode", {"mode": _SET_ACQ_MODE[change.mode]})
        if change.averages is not None:
            ctx.send("acquire.numavg", {"count": change.averages})

    def run(self, ctx: SequenceContext) -> None:
        ctx.send("acquire.stopafter", {"mode": "RUNSTop"})
        ctx.send("acquire.state", {"state": "RUN"})

    def stop(self, ctx: SequenceContext) -> None:
        ctx.send("acquire.state", {"state": "STOP"})

    def arm_single(self, ctx: SequenceContext) -> None:
        ctx.send("acquire.stopafter", {"mode": "SEQuence"})
        ctx.send("acquire.state", {"state": "RUN"})

    def running(self, ctx: SequenceContext) -> bool | None:
        """One ``ACQuire:STATE?``: ``1`` running, ``0`` stopped, else None."""
        return _switch(ctx.query("acquire.state"))

    def stop_after(self, ctx: SequenceContext) -> StopAfter | None:
        return _word(ctx.query("acquire.stopafter"), _STOP_AFTER)

    def acquisition_counter(self, ctx: SequenceContext) -> int | None:
        """One ``ACQuire:NUMACq?``: a whole number, else None."""
        return _count(ctx.query("acquire.numacq"))

    def channel_on(self, ctx: SequenceContext, ch: str) -> bool:
        return self._selected(ctx, ch, self._channel(ctx, ch))

    def _selected(
        self, ctx: SequenceContext, ch: str, n: int, before: str | None = None
    ) -> bool:
        """Whether ``ch`` reads as on (``SELect:CH<x>?``). A reply in neither form
        refuses: unknown is never reported as off."""
        on = _switch(self._q(ctx, "select", n))
        if on is None:
            raise ToolError(
                f"couldn't read whether {ch} is on"
                if before is None
                else f"couldn't read whether {ch} is on before {before}; nothing"
                " more was asked about its record",
                unit=self.unit.name,
                command=f"SELect:CH{n}?",
            )
        return on

    def _still_on(self, ctx: SequenceContext, ch: str, n: int, before: str) -> None:
        if not self._selected(ctx, ch, n, before):
            raise ToolError(
                f"{ch} was turned off before {before}; nothing more was asked about"
                " its record",
                unit=self.unit.name,
                command=f"SELect:CH{n}?",
                next_step=f"Turn {ch} on, then read it again.",
            )

    # Direct commands

    def check_parsed(self, parsed: ParsedCommand) -> None:
        """Reject impossible direct settings before a reconnect or a snapshot."""
        if parsed.kind != "set":
            return
        match parsed.entry.id:
            case "horizontal.scale" | "horizontal.record":
                self._check_timebase(parsed, None)
            case "acquire.numavg":
                check_averages(self, parsed.args["count"])
            case "channel.gain" | "channel.scale":
                name = "gain" if parsed.entry.id == "channel.gain" else "volts_per_div"
                if parsed.args[name] <= 0:
                    raise ToolError(f"{name} must be positive", unit=self.unit.name)

    def _check_timebase(self, parsed: ParsedCommand, row: ScopeModelRow | None) -> None:
        if parsed.entry.id == "horizontal.scale":
            check_models(self, row, seconds_per_div=parsed.args["seconds_per_div"])
        else:
            check_models(self, row, record_length=int(parsed.args["points"]))

    def check_limits(self, ctx: SequenceContext, parsed: ParsedCommand) -> None:
        """Direct gain and offset writes need the same live checks as the setters."""
        super().check_limits(ctx, parsed)
        if parsed.entry.id == "channel.gain":
            self.require_probe_ratio(ctx, f"CH{parsed.args['x']}")
        elif parsed.entry.id == "channel.offset":
            self._check_live_offset(ctx, f"CH{parsed.args['x']}", parsed.args["volts"])

    def direct_snapshot(self, ctx: SequenceContext, parsed: ParsedCommand) -> dict:
        """The one setting a direct set names, through its own query, if that may be sent:
        ``{query: reply}``, or ``{}``."""
        if parsed.kind == "set" and parsed.entry.id in (
            "horizontal.scale",
            "horizontal.record",
        ):
            self._check_timebase(parsed, self._row(ctx))
        query = parsed.entry.query
        if (
            query is None
            or query.reply is not ReplyKind.LINE
            or (query.verified_on_bench is None and not query.manual_by_profile)
        ):
            return {}
        infixes = {
            name: parsed.args[name]
            for name in WIRE_INFIX.findall(query.wire)
            if name in parsed.args
        }
        text = render(query, infixes)
        return {text: ctx.query(parsed.entry.id, infixes or None).strip(_REPLY_SPACE)}
