"""What Tektronix's scopes have in common since the TDS 500: their words, how they print
numbers, the event queue, the panel's lock and the acquisition counter.

``TekScope`` is the ``CountingScope`` of the families here. Every command goes by its ID in
the family's own catalog, so where two generations spell one differently, such as
``TRIGger:A:MODe`` and ``TRIGger:MAIn:MODe``, the code is the same. The pages in the comments
(Prog) are the MSO2000B's programmer manual's, 077-0738-00."""

import re
from collections.abc import Mapping
from decimal import Decimal
from fractions import Fraction
from typing import ClassVar

from beamfind.config import ConfigError, UnitConfig
from beamfind.instruments.base import ToolError
from beamfind.numbers import Sentinel, parse_nr3
from beamfind.scope.configure import check_averages
from beamfind.scope.counting import CountingScope
from beamfind.scope.driver import PanelLock, ScopeModelRow, StopAfter
from beamfind.scope.types import (
    AcquisitionChange,
    AcquisitionMode,
    AcquisitionSettings,
    Bounds,
    TriggerState,
)
from beamfind.transports.base import ContractViolation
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
    "AUTO": "auto",
    "SAV": "saved",
    "SAVE": "saved",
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


class TekScope(CountingScope):
    """What the families share. Each still has its capabilities, its settings that read or
    write another way, its transfer, its setups and its screenshot."""

    _state: UnitState | None = None
    # Latin-1 bytes such as 0x85 beside a model or serial are not Tek padding.
    idn_padding = _REPLY_SPACE
    # What a single reading of the trigger's state doesn't say, as a standing notice.
    trigger_state_notice: ClassVar[str]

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

    def acquisition_get(self, ctx: SequenceContext) -> AcquisitionSettings:
        averages = _count(ctx.query("acquire.numavg"))
        return AcquisitionSettings(
            mode=_word(ctx.query("acquire.mode"), _ACQ_MODES),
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
