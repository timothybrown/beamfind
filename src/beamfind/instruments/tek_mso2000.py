"""The Tek MSO/DPO2000 and 2000B family: its model table, read-backs and hooks.

One driver serves the 18 models of the programmer manual's Table 1-2 (Prog p. 1-4:
the MSO/DPO2000B and the MSO/DPO2000), which share one command set. The bench has
an MSO2024B on firmware v1.56; every other row is from the manual.

Where each behaviour comes from ("Prog" is the MSO2000B and DPO2000B Series
Programmer Manual, 077-0738-00; "User" its user manual; "bench" is
``docs/Instruments.md``, 2026-12-12 and 2026-12-13):

- **Identity.** ``*IDN?`` reads ``TEKTRONIX,<model>,<serial>,CF:91.1CT FV:<fw> ``
  (bench, a space before the LF every time). The firmware is the ``FV:`` token of
  the fourth field; a field without exactly one is malformed and refused, nothing
  written (``parse_firmware``).
- **Read-backs.** With headers off (``on_connect``), the scope answers
  the short form of each keyword where the manual gives one (bench: ``SAM``,
  ``RUNST``, ``EDG``, ``RIS``, ``NON``), switches as ``0`` or ``1`` and numbers in
  NR3. A read-back in none of the forms this module lists is "not read" (None, or
  ``"unknown"``), never a guess; a sentinel (9.9E37, 9.91E37) is not a reading.
  A transfer (``WAVFrm?``) or an error read (``*ESR?``, ``ALLEv?``) in the wrong
  form is instead a reply the driver can't parse: ``ctx.poison``, so nothing more
  is sent on that connection and the unit is quarantined (Global Constraints).
- **Record length.** ``HORizontal:RECOrdlength?`` reads the record the scope takes,
  which can be longer than the setting (bench: 125,000 for 100k and 1,250,000 for
  1M at 1 to 40 ms/div, but 100,000 at 10 us/div). ``Timebase`` carries both: the
  setting and the actual count. Only the four known counts below establish
  a setting. Any other count leaves both fields unread.
- **Probe.** ``CH<x>:PRObe:GAIN`` is the probe's gain, output over input, so a 10x
  probe reads 0.1 (Prog 2-105): the ratio is its inverse. Only "No Probe Detected"
  has been seen on the bench; any other probe is taken to set its own ratio.
- **The transfer.** ``waveform_read`` is the one path (also Task 24's). The bench
  saw ``WFMOutpre:XZEro?`` go unanswered, and hang the scope, with ``DATa:SOUrce``
  on an off channel. That the other WFMOutpre queries and ``WAVFrm?`` hang the same
  way is assumed, the stricter assumption, so ``SELect:CH<x>?`` is read just before
  each of them that is sent, the last one inside the busy marker and right before
  ``WAVFrm?``. The panel stays live, so this narrows the race rather than closing
  it; a hang that still happens is recovered by re-authorizing the device (Task
  6).
- **The digital record.** ``digital_read`` is its one path. ``DATa:SOUrce DIGital``
  sends every line in one transfer of four bytes a point, whether each is on or not
  (bench 2026-12-21). It was never tried with every line off, which is taken to hang
  the scope as an off channel does. So ``SELect:D<x>?`` is read for each line asked
  for just before every query about the record, as for a channel.
- **Codes.** On 2026-12-19 a 2.08 Vpp sine at 0.2 V/div clipped at both
  -127 and 127 in Sample (COMPOSITE_YT). Troughs stayed at -127 for about
  21 points between -126 readings. None reached -128. At width 2 the 8-bit
  code occupies the high byte (Prog 2-59). Average 16 (SINGULAR_YT, 16 bits,
  Prog 2-126) clipped near -32517 and from 32486 to 32512. No average
  exceeded 0x7F00 or reached -32768. Exclude everything beyond ±126 levels
  in Average to catch these plateaus, including those short of 0x7F00.
- **The session.** ``on_connect`` turns response headers off first (framing: it
  isn't the caller's write), then reads the panel lock and, unless it reads
  unlocked, releases it (``UNLock ALL``, Prog 2-348), reads it again and leaves a
  notice that says so. A lock still not read as unlocked is never taken for
  unlocked: set-up isn't complete, so the worker runs it again at the next call. ``collect_errors``, which the worker runs at the end of every
  sequence, reads ``*ESR?`` and then the event queue (``read_errors``).
- **Recovery.** A scope that stops answering is quarantined at once, with nothing
  sent: no clear, no abort and no status-byte read, since a clear sent while the
  MSO2024B was busy hung its USB link until a power cycle (bench 2026-12-09). The
  worker's report of the fault carries the kernel's lines about the device, and its
  quarantine incident re-authorizes the USB device once, which brought every hung
  scope back on the bench (2026-12-13 13:10Z and 13:36Z), then probes the reset
  link; if that fails, the user is asked for a power cycle
  (``quarantine_next_step``).
- **The bench file.** A scope has no outputs, so a unit on this driver takes no
  ``limits`` and no combine mode (``validate_unit``).
"""

import dataclasses
import functools
import json
import math
import re
from collections.abc import Mapping, Sequence
from decimal import ROUND_DOWN, Decimal
from fractions import Fraction
from pathlib import Path
from typing import ClassVar, Literal, NoReturn

import numpy as np

from beamfind.catalog.model import WIRE_INFIX, Form
from beamfind.catalog.scpi import ParsedCommand, render
from beamfind.config import ConfigError, UnitConfig
from beamfind.instruments.base import IdentitySequence, ToolError
from beamfind.numbers import Sentinel, parse_nr3
from beamfind.scope.configure import check_averages, check_models, check_offset
from beamfind.scope.counting import CountingScope
from beamfind.scope.driver import (
    PanelLock,
    ScopeCapabilities,
    ScopeModelRow,
    ScopeStatus,
    StopAfter,
    TimedScreenImage,
    unchanged,
)
from beamfind.scope.types import (
    PNG_SIGNATURE,
    AcquisitionChange,
    AcquisitionMode,
    AcquisitionSettings,
    Bounds,
    ChannelChange,
    ChannelSettings,
    DigitalSamples,
    DigitalSettings,
    LearnCheck,
    Line,
    LineSettings,
    LogicChange,
    LogicSettings,
    OffsetBasis,
    RawDigital,
    RawWaveform,
    SampleMeaning,
    Timebase,
    TimebaseChange,
    TriggerChange,
    TriggerSettings,
    TriggerState,
)
from beamfind.scope.waveform import Waveform, signed_rails, validity
from beamfind.sim.tek_mso2000 import simulator as _simulator
from beamfind.transports.base import (
    AmbiguousIO,
    ContractViolation,
    ReplyKind,
    TransportError,
)
from beamfind.transports.usbtmc import StbMode
from beamfind.workers import Health, SequenceContext, UnitState

MAKER = "TEKTRONIX"
BENCH_FIRMWARE = frozenset({"v1.56"})
_NOMINAL_BY_ACTUAL = {
    100_000: 100_000,
    125_000: 100_000,
    1_000_000: 1_000_000,
    1_250_000: 1_000_000,
}
NOMINAL_LENGTHS = tuple(sorted(set(_NOMINAL_BY_ACTUAL.values())))
# Bandwidth by the model number's third digit: 70, 100 or 200 MHz (Prog p. 1-4).
_BANDWIDTH = {"0": 70e6, "1": 100e6, "2": 200e6}
# At the input, across the family (Prog 2-102, bench 2026-12-09 and
# 2026-12-13, 12:52Z). Multiply the probe-tip scale by gain (Prog 2-105).
_MIN_INPUT_SCALE = Fraction(2, 1000)
_MAX_INPUT_SCALE = Fraction(5)


def _row(model: str, pid: str) -> ScopeModelRow:
    digits = model[3:7]
    seen = model == "MSO2024B"
    return ScopeModelRow(
        MAKER,
        model,
        pid,
        seen,
        BENCH_FIRMWARE if seen else frozenset(),
        analog_channels=int(digits[3]),
        bandwidth_hz=_BANDWIDTH[digits[2]],
        record_lengths=NOMINAL_LENGTHS,
        digital_channels=16 if model.startswith("MSO") else 0,
        # The manual's range, "depending on the model" (Prog 2-171): the scope's
        # read-back decides the rest.
        seconds_per_div=(2e-9, 100.0),
    )


# Prog Table 1-2, p. 1-4.
TEK_ROWS: tuple[ScopeModelRow, ...] = tuple(
    _row(model, pid)
    for model, pid in (
        ("DPO2002B", "0399"),
        ("MSO2002B", "039A"),
        ("DPO2004B", "039B"),
        ("MSO2004B", "039C"),
        ("DPO2012B", "039D"),
        ("MSO2012B", "039E"),
        ("DPO2014B", "039F"),
        ("MSO2014B", "03A0"),
        ("DPO2022B", "03A1"),
        ("MSO2022B", "03A2"),
        ("DPO2024B", "03A3"),
        ("MSO2024B", "03A4"),
        ("DPO2012", "0372"),
        ("DPO2014", "0373"),
        ("DPO2024", "0374"),
        ("MSO2012", "0376"),
        ("MSO2014", "0377"),
        ("MSO2024", "0378"),
    )
)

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
# TRIGger:A:TYPe takes EDGe, LOGic, PULSe, BUS or VIDeo (Prog 2-341).
_TRIGGER_TYPES = {
    "EDG": "edge",
    "EDGE": "edge",
    "LOG": "logic",
    "LOGIC": "logic",
    "PULS": "pulse",
    "PULSE": "pulse",
    "BUS": "bus",
    "VID": "video",
    "VIDEO": "video",
}
_TRIGGER_MODES = {"AUTO": "auto", "NORM": "normal", "NORMAL": "normal"}
_SLOPES = {"RIS": "rising", "RISE": "rising", "FALL": "falling"}
# Prog 2-321. Either edge can be read from the panel.
_CLOCK_EDGES = {**_SLOPES, "EIT": "either", "EITHER": "either"}
_LINE_SELECTION = {"0": False, "1": True, "OFF": False, "ON": True}  # Prog 2-287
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
# The bench timelines in Design 5.3. A single status read has no history
# of the acquisition counter or of a Run pressed at the panel.
TRIGGER_STATE_NOTICE = (
    "trigger_state reports the TRIGger:STATE? reply. It is meaningless while"
    " stopped and can show the previous acquisition's state for about 1.4 s"
    " after RUN. READY alone cannot confirm that the scope is ready for a trigger."
)
_LOCKS: dict[str, PanelLock] = {"NON": "unlocked", "NONE": "unlocked", "ALL": "locked"}
# LOCk?'s header, which comes first while headers are on (the sim's ``:LOC``).
_LOCK_HEADER = re.compile(r":?LOC(?:K)?[ \t\r\n]+", re.IGNORECASE)

# The class's words to the catalog's values.
_SET_COUPLING = {"ac": "AC", "dc": "DC", "gnd": "GND"}
_SET_BANDWIDTH = {"20mhz": "TWEnty", "full": "FULl"}
# Prog 2-318–325. The scope abbreviates NONE to NON (bench 2026-12-21).
_CONDITIONS = {
    "TRU": "true",
    "TRUE": "true",
    "MORET": "longer_than",
    "MORETHAN": "longer_than",
    "LESST": "shorter_than",
    "LESSTHAN": "shorter_than",
}
_SET_CONDITION = {"true": "TRUe", "longer_than": "MOREThan", "shorter_than": "LESSThan"}
# Bench, 2026-12-22: a holdoff of 25 ns read back as 24, and a limit of 2.5 ns as 3.
_HOLDOFF_STEP = Fraction(4, 10**9)
_LIMIT_STEP = Fraction(1, 10**9)
_SET_TRIGGER_TYPE = {"edge": "EDGe"}
_SET_TRIGGER_MODE = {"auto": "AUTO", "normal": "NORMal"}
_SET_SLOPE = {"rising": "RISe", "falling": "FALL"}
_SET_ACQ_MODE = {"sample": "SAMple", "average": "AVErage"}
# The waveform composition each acquisition mode needs (Prog 2-126, B-2).
_COMPOSITION = {"sample": "COMPOSITE_YT", "average": "SINGULAR_YT"}
# Each composition's native width in bits: Sample's COMPOSITE_YT is 8-bit, and
# Average's SINGULAR_YT 16-bit (Prog 2-126).
_NATIVE_BITS = {"COMPOSITE_YT": 8, "SINGULAR_YT": 16}

# Inclusive clipping thresholds from the 2026-12-19 traces above. Average
# retains ±126 * 256. At width 1 we conservatively exclude ±126 too, pending
# a bench check of how the scope reduces averaged points to one byte.
_CLIP_RAILS = {
    ("COMPOSITE_YT", 1): (-127, 127),
    ("COMPOSITE_YT", 2): (-32512, 32512),
    ("SINGULAR_YT", 2): (-32257, 32257),
    ("SINGULAR_YT", 1): (-126, 126),
}

TWENTY_MHZ = 20e6
# The scope's one output (User p. 38).
PROBE_COMP = (
    "PROBE COMP: a 1 kHz square wave between 0 V and 5 V, always on; no command"
    " changes it (User p. 38)"
)
NO_PROBE = "No Probe Detected"  # CH<x>:PRObe:ID:TYPE? with nothing attached (bench)
# The WFMOutpre fields in WAVFrm?'s order (Prog 2-352, bench 2026-12-13), upper-case.
PREAMBLE_FIELDS = (
    "BYT_NR",
    "BIT_NR",
    "ENCDG",
    "BN_FMT",
    "BYT_OR",
    "WFID",
    "NR_PT",
    "PT_FMT",
    "XUNIT",
    "XINCR",
    "XZERO",
    "PT_OFF",
    "YUNIT",
    "YMULT",
    "YOFF",
    "YZERO",
    "COMPOSITION",
    "RECORDLENGTH",
    "FILTERFREQ",
)
# A transfer's time, estimated low on rate: the bench took 0.79 s for 125,000
# points and 4.95 s for 2.5 MB (about 0.6 s to the first byte, then 454 to 505
# kB/s overall).
TRANSFER_START_S = 1.0
TRANSFER_BPS = 400e3
BUSY_FACTOR = 3
# The digital record: four bytes a point (Prog 2-130, B-2), and no more points than
# the longest analog record. With both pods on it can have half as many: 500,000
# came beside a channel's 1,000,000 (bench 2026-12-22). So the length isn't checked
# against the known counts above.
DIGITAL_BYTES = 4
DIGITAL_MAX_POINTS = max(_NOMINAL_BY_ACTUAL)
# With no recording, WAVFrm? sends a placeholder, whose times are the same whatever
# the settings (bench 2026-12-22). The lines' samples are 0.4 ns apart, and the
# scope takes none closer than 1 ns: 1 GS/s is its most (Prog p. 2-59), and what it
# read for the lines at 10 ns to 100 us/div (bench 2026-12-21).
NO_RECORDING_BELOW_S = 0.9e-9
# A channel's placeholder has this many points, interval and first time, and every
# sample off the scale. A real record can have all of these (its times are those of
# a centred one at 10 us/div or faster), so they aren't proof.
_PLACEHOLDER_POINTS = 100_000
_PLACEHOLDER_TIMES = (1e-9, -50e-6)
_NR1 = re.compile(r"\+?[0-9]+")

# What the user can do about a quarantine: the worker's incident has already tried
# re-authorizing the USB device by then.
QUARANTINE_NEXT_STEP = (
    "the scope stopped answering, and Beamfind tried re-authorizing its USB device to"
    " bring it back; power-cycle the scope (switch it off, then on), which loses the"
    " record on screen but keeps the settings, and the next call checks it once and, if"
    " it answers, puts it back in service"
)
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

# The family's paragraph of the server's instructions: at most 600 characters
# (server.INSTRUCTIONS_PARAGRAPH_LIMIT). What holds for each tool is in its
# description.
INSTRUCTIONS_PARAGRAPH = """\
Tek MSO/DPO2000 scopes:
- Use <instrument>_configure, then <instrument>_capture for a new record. \
Read it with capture_info and capture_window.
- For a transient Beamfind causes, use <instrument>_arm, then the stimulus, \
then <instrument>_fetch.
- For a panel record, use <instrument>_capture with record="on_screen".
- <instrument>_screenshot shows the screen even while armed.
- Beamfind never clears a scope (a clear hung one until a power-cycle). One that \
stops answering is quarantined; if re-authorizing its USB device doesn't bring it \
back, ask the user to power-cycle it.
"""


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


def _record_lengths(row: ScopeModelRow, reply: str) -> tuple[int | None, int | None]:
    """Nominal and actual points for a supported full record (Prog 2-129,
    B-1). The on-screen record can differ from the live timebase."""
    actual = _count(reply)
    nominal = _NOMINAL_BY_ACTUAL.get(actual)
    if nominal not in row.record_lengths:
        return None, None
    return nominal, actual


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


def _reads_as(saved: float, read: float | None, bounds: Bounds | None) -> bool:
    """Whether a reading can be the setup's ``saved`` value. SET? can retain digits
    that the individual query rounds away. The bounds are magnitudes, with unequal
    steps at powers of 1000."""
    if read is None or saved == read:
        return saved == read
    return (
        bounds is not None
        and (saved < 0) == (read < 0)
        and bounds[0] <= abs(Fraction(str(saved))) <= bounds[1]
    )


def _offset_basis(scale_bounds: Bounds, gain_bounds: Bounds) -> OffsetBasis | None:
    """Project the possible input scales onto each reading's interval."""
    sl, sh = scale_bounds
    gl, gh = gain_bounds
    if sh * gh < _MIN_INPUT_SCALE or sl * gl > _MAX_INPUT_SCALE:
        return None
    return OffsetBasis(
        (max(gl, _MIN_INPUT_SCALE / sh), min(gh, _MAX_INPUT_SCALE / sl)),
        (max(sl, _MIN_INPUT_SCALE / gh), min(sh, _MAX_INPUT_SCALE / gl)),
    )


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


# The form of each preamble field the transfer or conversion needs, whatever
# its value: a word, a quoted string, a whole number or an NR3 number (a
# sentinel included).
_PREAMBLE_WORDS = ("ENCDG", "BN_FMT", "BYT_OR", "PT_FMT", "COMPOSITION")
_PREAMBLE_QUOTED = ("WFID", "XUNIT", "YUNIT")
_PREAMBLE_WHOLE = ("BYT_NR", "NR_PT", "PT_OFF", "RECORDLENGTH")
_PREAMBLE_NUMBERS = ("XINCR", "XZERO", "YMULT", "YOFF", "YZERO")
_PREAMBLE_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
_QUOTED = re.compile(r'"(?:[^"]|"")*"')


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


def malformed_fields(preamble: Mapping[str, str]) -> list[str]:
    """The required preamble fields that aren't in their form: a
    reply the driver can't parse, as against a field in its form whose value the
    conversion then refuses."""
    bad = []
    for name in _PREAMBLE_WORDS:
        if not _PREAMBLE_WORD.fullmatch(preamble.get(name, "").strip(_REPLY_SPACE)):
            bad.append(name)
    for name in _PREAMBLE_QUOTED:
        if not _QUOTED.fullmatch(preamble.get(name, "").strip(_REPLY_SPACE)):
            bad.append(name)
    for name in _PREAMBLE_WHOLE:
        if _count(preamble.get(name, "")) is None:
            bad.append(name)
    for name in _PREAMBLE_NUMBERS:
        try:
            parse_nr3(preamble.get(name, ""), SENTINELS)
        except ValueError:
            bad.append(name)
    return bad


# The ASCII encodings' names in ENCDG (Prog 2-127; the manual's WAVFrm? example
# spells it ASCII), and an ASCII curve: whole numbers between commas, perhaps
# after its header (Prog 2-50, 2-127).
_ASCII = frozenset({"ASC", "ASCII"})
_ASCII_CURVE = re.compile(
    r"(?::?CURV(?:E)?[ \t\r\n]+)?(-?[0-9]+(?:[ \t\r\n]*,[ \t\r\n]*-?[0-9]+)*)",
    re.IGNORECASE,
)


def ascii_points(rest: bytes) -> int | None:
    """How many points an ASCII curve carries, or None if ``rest`` isn't one."""
    curve = _ASCII_CURVE.fullmatch(rest.decode("latin-1").strip(_REPLY_SPACE))
    return None if curve is None else curve[1].count(",") + 1


def split_preamble(reply: bytes) -> tuple[dict[str, str], bytes]:
    """``WAVFrm?``'s reply split into its 19 preamble fields (at ``;`` outside
    double quotes) and what follows them. ValueError if it ends first."""
    fields: list[str] = []
    start = 0
    quoted = False
    i = 0
    while len(fields) < len(PREAMBLE_FIELDS):
        if i >= len(reply):
            raise ValueError("the reply ends inside its preamble")
        byte = reply[i]
        if byte == 0x22:  # "
            quoted = not quoted
        elif byte == 0x3B and not quoted:  # ;
            field = reply[start:i].decode("latin-1")
            if not _clean_text(field):
                raise ValueError(f"invalid character in {PREAMBLE_FIELDS[len(fields)]}")
            fields.append(field)
            start = i + 1
        i += 1
    return dict(zip(PREAMBLE_FIELDS, fields, strict=True)), reply[start:]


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


class TekMSO2000Family(CountingScope):
    """The Tek MSO/DPO2000 and 2000B scopes. See the module docstring."""

    _state: UnitState | None = None
    model = "tek_mso2000"
    models = TEK_ROWS
    # Latin-1 bytes such as 0x85 beside a model or serial are not Tek padding.
    idn_padding = _REPLY_SPACE
    vid = "0699"
    catalog_file = "tek_mso2000.json"
    stb_mode = StbMode.NONE
    identity_sequence = IdentitySequence()
    simulator = _simulator
    family_label = "Tek MSO/DPO2000"
    bench_sheet = "scope"
    instructions_paragraph = INSTRUCTIONS_PARAGRAPH
    quarantine_exit = "reenumeration"
    reauthorize_on_quarantine = True
    quarantine_next_step = QUARANTINE_NEXT_STEP
    checked_text = "an MSO2024B on firmware v1.56"
    untested_sentence = (
        "The family shares one command set, so it should work; if the scope doesn't"
        " answer a query, Beamfind quarantines it and tries to recover it."
    )
    capabilities: ClassVar[ScopeCapabilities] = ScopeCapabilities(
        header_mode="off_command",
        probe_convention="gain",
        sentinels=SENTINELS,
        # Prog 2-102: +/-1 V from 2 to 200 mV/div, +/-25 V above, to 5 V/div.
        offset_ranges=((0.2, 1.0), (math.inf, 25.0)),
        # Prog 2-61.
        average_counts=(2, 4, 8, 16, 32, 64, 128, 256, 512),
        bw_limits=("20mhz", "full"),
        record_divisions=10,
    )

    # Identity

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

    # Helpers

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

    # The bench file

    def validate_unit(self, unit: UnitConfig) -> None:
        """A scope has no outputs: refuse ``limits``, which would have nothing to
        bound. The bench file has no combine key (Plan 1.2 removed it), so the
        file's own model refuses one for any unit."""
        if unit.limits:
            raise ConfigError(
                f"scope {unit.name}: a scope has no outputs, so it takes no limits;"
                f" remove its limits for {', '.join(sorted(unit.limits))}"
            )

    # Session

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
                if TRIGGER_STATE_NOTICE in notices
                else [TRIGGER_STATE_NOTICE, *notices]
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

    def recover(self, ctx: SequenceContext, error: AmbiguousIO) -> Health:
        """Quarantine, sending nothing: never a clear, an abort or a status-byte
        read (a clear hung a busy MSO2024B's USB link until a power cycle, bench
        2026-12-09). The worker records the fault with the kernel's lines about the
        device and its hub (``kernlog.kernel_lines``), then its quarantine incident
        re-authorizes the USB device once and probes the reset link
        (``reauthorize_on_quarantine``)."""
        return Health.QUARANTINED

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

    # Channels

    def scale_for_offset(self, rendered: str) -> Fraction:
        # CH<x>:SCAle truncates to three significant digits (Prog 2-108).
        scale = Decimal(rendered)
        step = Decimal(1).scaleb(scale.adjusted() - 2)
        return Fraction(scale.quantize(step, rounding=ROUND_DOWN))

    @staticmethod
    def _channel_inputs(
        gain_reply: str, scale_reply: str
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
            basis = _offset_basis(scale_bounds, gain_bounds)
            if basis is None:
                scale = None
        return gain, scale, gain_bounds, scale_bounds, basis

    def _check_live_offset(self, ctx: SequenceContext, ch: str, volts: float) -> None:
        n = self._channel(ctx, ch)
        gain, scale, *_ = self._channel_inputs(
            self._q(ctx, "channel.gain", n), self._q(ctx, "channel.scale", n)
        )
        current = ChannelSettings(probe_gain=gain, volts_per_div=scale)
        check_offset(self, ch, ChannelChange(offset_v=volts), current)

    def channel_get(self, ctx: SequenceContext, ch: str) -> ChannelSettings:
        n = self._channel(ctx, ch)
        gain_reply = self._q(ctx, "channel.gain", n)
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
        return ChannelSettings(
            enabled=enabled,
            volts_per_div=scale,
            offset_v=offset,
            position_div=_setting_number(self._q(ctx, "channel.position", n)),
            coupling=_word(self._q(ctx, "channel.coupling", n), _COUPLINGS),
            probe_gain=gain,
            gain_bounds=gain_bounds,
            scale_bounds=scale_bounds,
            offset_bounds=offset_bounds,
            probe_type=_unquoted(self._q(ctx, "channel.probe_type", n)),
            bandwidth_limit=self._bandwidth(ctx, self._q(ctx, "channel.bandwidth", n)),
        )

    def _frequency(self, ctx: SequenceContext, reply: str) -> float | None:
        # Channel bandwidth and FilterVu are separate settings. Both top
        # out at the model's full bandwidth (Prog 2-99, 2-143, 2-160).
        value = _setting_number(reply)
        if value is not None and 0 < value <= self._row(ctx).bandwidth_hz:
            return value
        return None

    def _bandwidth(self, ctx: SequenceContext, reply: str) -> str | float | None:
        """``CH<x>:BANdwidth?`` reads a frequency (bench: ``20.0000E+6``). It reads
        as a preset's label only when the number is exactly the preset's (20 MHz,
        or the model's full bandwidth), with no tolerance. Other in-range
        readings are possible with probes (Prog 2-99)."""
        value = self._frequency(ctx, reply)
        if value is None:
            return None
        if value == TWENTY_MHZ:
            return "20mhz"
        if value == self._row(ctx).bandwidth_hz:
            return "full"
        return value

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
        if limit is not None and limit not in _SET_BANDWIDTH:
            raise ToolError(
                f"{ch}'s bandwidth limit is 20mhz or full, not {limit!r}",
                unit=self.unit.name,
            )
        if change.probe_ratio is not None:
            self.require_probe_ratio(ctx, ch)
        # The probe first: the scale and offset are at the probe tip.
        if change.probe_ratio is not None:
            ctx.send("channel.gain", {"x": n, "gain": 1.0 / change.probe_ratio})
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
            ctx.send("channel.bandwidth", {"x": n, "limit": _SET_BANDWIDTH[limit]})
        if change.enabled is not None:
            ctx.send("select", {"x": n, "state": "ON" if change.enabled else "OFF"})
        return self.channel_get(ctx, ch)

    def require_probe_ratio(self, ctx: SequenceContext, ch: str) -> None:
        unread = f"couldn't read {ch}'s probe type, so its probe ratio wasn't set"
        try:
            probe = self._probe_type(ctx, ch)
        except TransportError as error:
            error.add_note(unread)
            raise
        if probe is None:
            raise ToolError(
                f"{unread}. {unchanged(ctx)}",
                unit=self.unit.name,
                command=f"{ch}:PRObe:ID:TYPE?",
            )
        if probe != NO_PROBE:
            raise ToolError(
                f"{ch} reports {probe!r}. Beamfind assumes this probe sets its own"
                f" ratio. {unchanged(ctx)}",
                unit=self.unit.name,
            )

    def probe_ratio_settable(self, ctx: SequenceContext, ch: str) -> bool:
        return self._probe_type(ctx, ch) == NO_PROBE

    def _probe_type(self, ctx: SequenceContext, ch: str) -> str | None:
        """``ch``'s probe type as read (``CH<x>:PRObe:ID:TYPE?``), or None."""
        return _unquoted(self._q(ctx, "channel.probe_type", self._channel(ctx, ch)))

    # Timebase

    def timebase_get(self, ctx: SequenceContext) -> Timebase:
        row = self._row(ctx)
        nominal, actual = _record_lengths(row, ctx.query("horizontal.record"))
        scale, bounds = _read_setting(ctx.query("horizontal.scale"))
        low, high = row.seconds_per_div
        return Timebase(
            seconds_per_div=scale
            if scale is not None and low <= scale <= high
            else None,
            scale_bounds=bounds,
            delay_s=_setting_number(ctx.query("horizontal.delay")),
            delay_on=_switch(ctx.query("horizontal.delay_mode")),
            record_length_nominal=nominal,
            record_length_actual=actual,
        )

    def timebase_set(self, ctx: SequenceContext, change: TimebaseChange) -> Timebase:
        nominal = change.record_length_nominal
        check_models(
            self,
            self._row(ctx),
            seconds_per_div=change.seconds_per_div,
            record_length=nominal,
        )
        if change.seconds_per_div is not None:
            ctx.send("horizontal.scale", {"seconds_per_div": change.seconds_per_div})
        if nominal is not None:
            ctx.send("horizontal.record", {"points": str(nominal)})
        if change.delay_on is not None:
            ctx.send(
                "horizontal.delay_mode", {"state": "ON" if change.delay_on else "OFF"}
            )
        if change.delay_s is not None:
            ctx.send("horizontal.delay", {"seconds": change.delay_s})
        return self.timebase_get(ctx)

    # Digital inputs

    def _line_get(self, ctx: SequenceContext, n: int) -> LineSettings:
        return LineSettings(
            enabled=_word(self._q(ctx, "digital.select", n), _LINE_SELECTION),
            label=_unquoted(self._q(ctx, "digital.label", n), label=True),
            threshold_v=_setting_number(self._q(ctx, "digital.threshold", n)),
        )

    def digital_get(
        self, ctx: SequenceContext, *, timebase: bool = True
    ) -> DigitalSettings:
        row = self._row(ctx)
        if not row.digital_channels:
            raise ToolError(
                f"{row.idn_model} has no digital lines", unit=self.unit.name
            )
        lines = {f"D{n}": self._line_get(ctx, n) for n in range(row.digital_channels)}
        if not timebase:
            # Neither derived value is a setting in a restore's change list.
            return DigitalSettings(lines, None, None)
        # Both replies use engineering notation (bench 2026-12-21, Prog 2-168).
        length = _positive(_number(ctx.query("horizontal.digital_record")))
        return DigitalSettings(
            lines=lines,
            record_length=int(length)
            if length is not None and length.is_integer()
            else None,
            sample_rate_hz=_positive(_number(ctx.query("horizontal.digital_rate"))),
        )

    def _line(self, ctx: SequenceContext, line: str) -> int:
        """``line``'s number, if this model has it; ToolError, nothing sent, if not."""
        row = self._row(ctx)
        n = row.source_number(line)
        if n is None or not line.startswith("D"):
            raise ToolError(
                f"{row.idn_model} has no digital line {line}", unit=self.unit.name
            )
        return n

    def line_on(self, ctx: SequenceContext, line: Line) -> bool | None:
        """One ``SELect:D<x>?``: on, off, or None for a reply in neither form."""
        return _word(
            self._q(ctx, "digital.select", self._line(ctx, line)), _LINE_SELECTION
        )

    def line_set(
        self,
        ctx: SequenceContext,
        line: Line,
        *,
        enabled: bool | None = None,
        label: str | None = None,
        threshold_v: float | None = None,
    ) -> LineSettings:
        n = self._line(ctx, line)
        if threshold_v is not None:
            ctx.send("digital.threshold", {"x": n, "volts": threshold_v})
        if label is not None:
            ctx.send("digital.label", {"x": n, "label": label})
        if enabled is not None:
            ctx.send("digital.select", {"x": n, "state": "ON" if enabled else "OFF"})
        return self._line_get(ctx, n)

    # Trigger

    def _level(self, ctx: SequenceContext, source: str) -> tuple[str, int]:
        row = self._row(ctx)
        n = row.source_number(source)
        if n is None:
            raise ToolError(
                f"{row.idn_model} has no input {source}", unit=self.unit.name
            )
        return (
            "trigger.digital_level" if source.startswith("D") else "trigger.level",
            n,
        )

    def _source(self, ctx: SequenceContext, reply: str) -> str | None:
        """Only confirm inputs established for this row. EXT and AUX both
        refer to auxiliary hardware (Prog 2-314–315), which no Plan 2 row
        establishes (Design 5.2, 6)."""
        text = _upper(reply)
        if text == "LINE":
            return "line"
        return text if self._row(ctx).source_number(text) is not None else None

    def level_channel(self, ctx: SequenceContext) -> str:
        # Even under a panel trigger such as video, the stored edge source
        # decides which level to set when switching back to edge.
        source = self._source(ctx, ctx.query("trigger.source"))
        if source is None or source == "line":
            raise ToolError(
                f"the trigger level needs a channel source. The source is"
                f" {source or 'not read'}",
                unit=self.unit.name,
            )
        return source

    def trigger_get(self, ctx: SequenceContext) -> TriggerSettings:
        """Read the active settings. Keep the general type "logic" when the
        panel uses conditions Beamfind cannot describe (Prog 2-314, 2-318–325)."""
        return self._read_trigger(ctx)

    def _verify_logic(
        self, name: str, actual: str | None, expected: str, *, reply: str | None = None
    ) -> None:
        if actual != expected:
            shown = reply if reply is not None else actual
            raise ToolError(
                f"couldn't confirm the logic trigger's {name} setting: the scope"
                f" reported {shown or 'nothing readable'}, not {expected}",
                unit=self.unit.name,
                next_step=f"check the trigger with {self.unit.name}_status before arming",
            )

    def _verify_logic_time(
        self,
        name: str,
        reply: str,
        actual: float | None,
        expected: float,
        step: Fraction,
    ) -> None:
        if actual is not None:
            # Allow half a last place of the reply plus 0.1% of the request, or any
            # difference smaller than the scope's own step for this setting.
            low, high = _reading_bounds(reply)
            requested = Fraction(str(expected))
            margin = requested / 1000
            if (
                low - margin <= requested <= high + margin
                or abs(Fraction(str(actual)) - requested) < step
            ):
                return
        shown = actual if actual is not None else reply.strip() or "nothing readable"
        raise ToolError(
            f"couldn't confirm the logic trigger's {name} setting: the scope"
            f" reported {shown}, not {expected} s",
            unit=self.unit.name,
            next_step=f"check the trigger with {self.unit.name}_status before arming",
        )

    def _read_trigger(
        self, ctx: SequenceContext, *, verify: LogicChange | None = None
    ) -> TriggerSettings:
        type_reply = _upper(ctx.query("trigger.type"))
        kind = _TRIGGER_TYPES.get(type_reply)
        if verify is not None:
            self._verify_logic("type", kind, "logic", reply=type_reply)
        source = slope = level = bounds = None
        if kind == "edge":
            source = self._source(ctx, ctx.query("trigger.source"))
            slope = _word(ctx.query("trigger.slope"), _SLOPES)
            if source is not None and source != "line":
                level, bounds = _read_setting(self._q(ctx, *self._level(ctx, source)))
        holdoff_reply = ctx.query("trigger.holdoff")
        holdoff = _setting_number(holdoff_reply)
        trigger = TriggerSettings(
            type=kind,
            mode=_word(ctx.query("trigger.mode"), _TRIGGER_MODES),
            source=source,
            slope=slope,
            level_v=level,
            level_bounds=bounds,
            # Prog 2-315.
            holdoff_s=holdoff
            if holdoff is not None and 20e-9 <= holdoff <= 8
            else None,
        )

        if verify is not None:
            if verify.mode is not None:
                self._verify_logic("mode", trigger.mode, verify.mode)
            if verify.holdoff_s is not None:
                self._verify_logic_time(
                    "holdoff_s",
                    holdoff_reply,
                    trigger.holdoff_s,
                    verify.holdoff_s,
                    _HOLDOFF_STEP,
                )
        if kind == "logic" and self._row(ctx).digital_channels:
            return self._logic_get(ctx, trigger, verify=verify)
        return trigger

    def _logic_get(
        self,
        ctx: SequenceContext,
        trigger: TriggerSettings,
        *,
        verify: LogicChange | None,
    ) -> TriggerSettings:
        row = self._row(ctx)
        kind = _upper(ctx.query("logic.class"))
        function = _upper(ctx.query("logic.function"))
        inputs = {
            f"D{n}": _upper(self._q(ctx, "logic.digital", n))
            for n in range(row.digital_channels)
        }
        analog = {
            f"CH{n}": _upper(self._q(ctx, "logic.channel", n))
            for n in range(1, row.analog_channels + 1)
        }
        when = _upper(ctx.query("logic.when"))
        condition = _CONDITIONS.get(when)
        source = _upper(ctx.query("logic.clock_source"))
        edge_reply = _upper(ctx.query("logic.clock_edge"))
        edge = _CLOCK_EDGES.get(edge_reply)
        if verify is not None:
            self._verify_logic("class", kind, "LOGIC")
            self._verify_logic("function", function, "AND")
            for ch, value in analog.items():
                self._verify_logic(ch, value, "X")
            for line, value in inputs.items():
                self._verify_logic(line, value, verify.pattern.get(line, "X").upper())
            self._verify_logic("condition", condition, verify.condition, reply=when)
            self._verify_logic(
                "clock source",
                _clock_source(source),
                verify.clock[0] if verify.clock else "NONE",
                reply=source,
            )
            if verify.clock:
                self._verify_logic(
                    "clock edge", edge, verify.clock[1], reply=edge_reply
                )
        if (
            kind != "LOGIC"
            or function != "AND"
            or any(value != "X" for value in analog.values())
            or not set(inputs.values()) <= {"HIGH", "LOW", "X"}
            or condition is None
        ):
            return trigger

        seconds = clock = None
        if source in ("NON", "NONE"):
            if condition != "true":
                reply = ctx.query("logic.deltatime")
                seconds = _setting_number(reply)
                if seconds is not None and not 2e-9 <= seconds <= 4:
                    seconds = None
                if verify is not None:
                    assert verify.seconds is not None
                    self._verify_logic_time(
                        "time limit", reply, seconds, verify.seconds, _LIMIT_STEP
                    )
                if seconds is None:
                    return trigger
        elif source in inputs and edge is not None:
            # A stored input on the clock line and the old pattern qualifier
            # aren't active. A write must still have cleared both (User p. 68).
            inputs.pop(source)
            clock = (source, edge)
        else:
            return trigger
        pattern = {
            line: value.lower() for line, value in inputs.items() if value != "X"
        }
        if not pattern:
            return trigger
        return LogicSettings.from_inputs(
            pattern, condition, seconds, clock, trigger.mode, trigger.holdoff_s
        )

    def _logic_set(self, ctx: SequenceContext, change: LogicChange) -> TriggerSettings:
        row = self._row(ctx)
        unit = self.unit.name
        lines = set(change.pattern)
        if change.clock:
            lines.add(change.clock[0])
        if not row.digital_channels or any(
            row.source_number(line) is None for line in lines
        ):
            raise ToolError(
                f"{row.idn_model} lacks the requested digital lines", unit=unit
            )
        ctx.send("trigger.type", {"type": "LOGic"})
        if change.mode is not None:
            ctx.send("trigger.mode", {"mode": _SET_TRIGGER_MODE[change.mode]})
        if change.holdoff_s is not None:
            ctx.send("trigger.holdoff", {"seconds": change.holdoff_s})
        ctx.send("logic.class", {"class": "LOGIC"})
        ctx.send("logic.function", {"function": "AND"})
        # An input written to the clock's own line doesn't last: it read X once the
        # clock was cleared (bench, 2026-12-22). So clear any clock before the
        # condition and the inputs.
        ctx.send("logic.clock_source", {"source": "NONe"})
        if change.clock:
            ctx.send("logic.when", {"when": "TRUe"})
        for n in range(row.digital_channels):
            value = change.pattern.get(f"D{n}", "X")
            ctx.send("logic.digital", {"x": n, "state": value.upper()})
        for n in range(1, row.analog_channels + 1):
            ctx.send("logic.channel", {"x": n, "state": "X"})
        if change.clock:
            source, edge = change.clock
            ctx.send("logic.clock_edge", {"edge": _SET_SLOPE[edge]})
        else:
            source = "NONe"
            ctx.send("logic.when", {"when": _SET_CONDITION[change.condition]})
            if change.seconds is not None:
                ctx.send("logic.deltatime", {"seconds": change.seconds})
        # The clock goes last, after its own line's input. A restore that writes X
        # there later keeps the clock (bench, 2026-12-22). At the panel, setting it
        # clears the clock (User p. 68).
        ctx.send("logic.clock_source", {"source": source})
        read = self._read_trigger(ctx, verify=change)
        self._verify_logic("type", read.type, "state" if change.clock else "pattern")
        return read

    def trigger_set(
        self, ctx: SequenceContext, change: TriggerChange | LogicChange
    ) -> TriggerSettings:
        if isinstance(change, LogicChange):
            return self._logic_set(ctx, change)
        unit = self.unit.name
        if change.type is not None and change.type not in _SET_TRIGGER_TYPE:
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
            kind = _word(ctx.query("trigger.type"), _TRIGGER_TYPES)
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
            ctx.send("trigger.type", {"type": _SET_TRIGGER_TYPE[change.type]})
        if change.mode is not None:
            ctx.send("trigger.mode", {"mode": _SET_TRIGGER_MODE[change.mode]})
        if source is not None:
            ctx.send("trigger.source", {"source": source.upper()})
        if change.slope is not None:
            ctx.send("trigger.slope", {"slope": _SET_SLOPE[change.slope]})
        if level_channel is not None:
            ctx.send(entry, {"x": n, "volts": change.level_v})
        if change.holdoff_s is not None:
            ctx.send("trigger.holdoff", {"seconds": change.holdoff_s})
        result = self.trigger_get(ctx)
        if level_channel is not None and result.source != level_channel:
            # The source write may have been ignored, or the panel changed it.
            # The active channel's level says nothing about the one we set.
            return dataclasses.replace(result, level_v=None)
        return result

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

    # Acquisition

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

    # Waveform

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

    def waveform_read(
        self, ctx: SequenceContext, ch: str, *, width: Literal[1, 2]
    ) -> RawWaveform:
        unit = self.unit.name
        n = self._channel(ctx, ch)
        if width not in (1, 2) or isinstance(width, bool):
            raise ToolError(
                f"a waveform is read at 1 or 2 bytes a point, not {width!r}", unit=unit
            )
        # 1. Only a channel that is on: a query about an off channel's record goes
        # unanswered, and the scope hangs (bench).
        if not self._selected(ctx, ch, n, "the transfer was set up"):
            raise ToolError(
                f"{ch} is off, so it has no record to read; nothing was transferred",
                unit=unit,
                command=f"SELect:CH{n}?",
                next_step=f"Turn {ch} on and acquire, then read it.",
            )
        # 2. The source, read back.
        ctx.send("data.source", {"source": ch})
        source = _upper(ctx.query("data.source"))
        if source != ch:
            raise ToolError(
                f"DATa:SOUrce read {source!r} after it was set to {ch}; nothing was"
                " transferred",
                unit=unit,
                command="DATa:SOUrce?",
            )
        # 3. The composition the mode needs, only if the scope lists it.
        mode = _word(ctx.query("acquire.mode"), _ACQ_MODES)
        if mode is None:
            raise ToolError(
                "the acquisition mode didn't read as sample or average; nothing was"
                " transferred",
                unit=unit,
                command="ACQuire:MODe?",
            )
        composition = _COMPOSITION[mode]
        reply = ctx.query("data.available")
        available = [_upper(word) for word in reply.split(",")]
        if not _clean_text(reply) or composition not in available:
            raise ToolError(
                f"Couldn't confirm that {ch}'s record is available as {composition},"
                f" which {mode} mode needs (the scope replied {reply!r})."
                " Nothing was transferred.",
                unit=unit,
                command="DATa:COMPosition:AVAILable?",
                next_step="Acquire a complete record, then read it.",
            )
        ctx.send("data.composition", {"composition": composition})
        # Read back: a write that didn't take leaves the old composition, which the
        # scope may not offer now (bench-verified query, 2026-12-13).
        taken = _upper(ctx.query("data.composition"))
        if taken != composition:
            raise ToolError(
                f"DATa:COMPosition read {taken!r} after it was set to {composition};"
                " nothing was transferred",
                unit=unit,
                command="DATa:COMPosition?",
            )
        ctx.send("data.resolution", {"resolution": "FULL"})
        ctx.send("data.encoding", {"encoding": "RIBinary"})
        ctx.send("data.width", {"bytes": str(width)})
        ctx.send("data.start", {"point": 1})
        # 4. SELect just before each query that can go unanswered.
        self._still_on(ctx, ch, n, "its record length was read")
        reply = ctx.query("wfm.record")
        row = self._row(ctx)
        _, record = _record_lengths(row, reply)
        if record is None:
            raise ToolError(
                f"the record length {reply.strip(_REPLY_SPACE)!r} isn't a supported"
                f" full record on {row.idn_model}. Nothing was transferred.",
                unit=unit,
                command="WFMOutpre:RECOrdlength?",
            )
        self._still_on(ctx, ch, n, "its filter frequency was read")
        filter_hz = self._frequency(ctx, ctx.query("wfm.filter"))
        # 5. The whole record, inside the busy marker, SELect the last thing first.
        ctx.send("data.stop", {"point": record})
        estimate = TRANSFER_START_S + record * width / TRANSFER_BPS
        with ctx.busy(BUSY_FACTOR * estimate, f"{ch} waveform transfer"):
            self._still_on(ctx, ch, n, "the transfer")
            reply = ctx.query_bytes("waveform")
        # 6. Split and check.
        preamble, codes = self._whole_transfer(
            ctx,
            ch,
            reply,
            source=ch,
            width=width,
            record=record,
            composition=composition,
            encoding="RIBinary",
        )
        # A full record spans ten divisions. Check the model's range, since
        # the panel scale may have changed since this record was acquired.
        # A sentinel has no numeric value. As for the other calibration
        # fields, to_waveform refuses it when converting the raw record.
        shortest, longest = row.seconds_per_div
        low, high = signed_rails(width)
        increment = _number(preamble["XINCR"])
        offset = _number(preamble["YOFF"])
        for field, impossible in (
            ("YMULT", _number(preamble["YMULT"]) == 0),
            (
                "XINCR",
                increment is not None
                and not 10 * shortest / record <= increment <= 10 * longest / record,
            ),
            ("YOFF", offset is not None and not low <= offset <= high),
        ):
            if impossible:
                raise ToolError(
                    f"{ch}'s transfer has impossible {field} {preamble[field]!r}",
                    unit=unit,
                    command="WAVFrm?",
                )
        # Filter frequency is optional metadata, independent of the codes.
        if _setting_number(preamble["FILTERFREQ"]) != filter_hz:
            filter_hz = None
        return RawWaveform(ch, preamble, codes, width, filter_hz, mode=mode)

    def _whole_transfer(
        self,
        ctx: SequenceContext,
        what: str,
        reply: bytes,
        *,
        source: str,
        width: int,
        record: int,
        composition: str,
        encoding: str,
    ) -> tuple[dict[str, str], bytes]:
        """``WAVFrm?``'s reply as its preamble and its block's data, checked to be
        ``source``'s whole record as asked for. Messages call it ``what``.

        A reply in the wrong form (no block, a block of another length than it
        declares, a preamble that isn't numbers or disagrees with its own block)
        is one the driver can't parse: ambiguous I/O (Global Constraints), so
        nothing more is sent, the error read included. A well-formed one that
        isn't what was asked for is refused."""
        unit = self.unit.name
        try:
            preamble, rest = split_preamble(reply)
        except ValueError as e:
            ctx.poison(f"{what}'s transfer wasn't in WAVFrm?'s form: {e}")
        if _upper(preamble["ENCDG"]) in _ASCII:
            self._refuse_ascii(ctx, what, preamble, rest, encoding)
        try:
            data = read_block(rest)
        except ValueError as e:
            ctx.poison(f"{what}'s transfer wasn't in WAVFrm?'s form: {e}")
        bad = malformed_fields(preamble)
        if bad:
            ctx.poison(
                f"{what}'s transfer has a preamble field in no form it takes: "
                + ", ".join(f"{name} {preamble[name]!r}" for name in bad)
            )
        byt_nr = _count(preamble["BYT_NR"])
        nr_pt = _count(preamble["NR_PT"])
        assert byt_nr is not None and nr_pt is not None  # malformed_fields
        if nr_pt * byt_nr != len(data):
            ctx.poison(
                f"{what}'s transfer says {nr_pt} points of {byt_nr} bytes but carries"
                f" {len(data)} bytes"
            )
        if byt_nr != width:
            raise ToolError(
                f"{what}'s transfer has {byt_nr} bytes a point, not the {width} bytes a"
                " point asked for",
                unit=unit,
                command="WAVFrm?",
            )
        # DATa:STARt 1 to DATa:STOP <record>: the whole record, or a write that
        # didn't take left an older range standing.
        if nr_pt != record:
            raise ToolError(
                f"{what}'s transfer carries {nr_pt} of the record's {record} points,"
                " not the whole record; nothing was kept",
                unit=unit,
                command="WAVFrm?",
            )
        # NR_PT also follows DATa:STOP. A short record-length reply can
        # truncate both together. Check the record described by WAVFrm?
        # itself (Prog 2-352, bench 2026-12-13).
        if _count(preamble["RECORDLENGTH"]) != record:
            raise ToolError(
                f"{what}'s transfer has RECORDLENGTH {preamble['RECORDLENGTH']!r}"
                f" after the record length read {record}. Can't confirm a whole record.",
                unit=unit,
                command="WAVFrm?",
            )
        if _upper(preamble["COMPOSITION"]) != composition:
            raise ToolError(
                f"{what}'s transfer has COMPOSITION {preamble['COMPOSITION']!r}"
                f" after the scope confirmed {composition}. Nothing was kept.",
                unit=unit,
                command="WAVFrm?",
            )
        # The first field of the description names the source (bench
        # 2026-12-13). A complete block can still be another channel's.
        wfid = _unquoted(preamble["WFID"])
        if not wfid or _upper(wfid.partition(",")[0]) != source:
            raise ToolError(
                f"{what}'s transfer has WFID {preamble['WFID']!r}. Can't confirm the source.",
                unit=unit,
                command="WAVFrm?",
            )
        return preamble, data

    def _refuse_ascii(
        self,
        ctx: SequenceContext,
        what: str,
        preamble: Mapping[str, str],
        rest: bytes,
        asked: str,
    ) -> NoReturn:
        """A transfer in ASCII: the DATa:ENCdg write of ``asked`` didn't take. A
        channel's read shows it only here, without querying DATa:ENCdg?. A
        complete one, NR_PT whole numbers, is well formed, so it is refused with
        the scope in service; one that isn't is a reply the driver can't parse."""
        encoding = preamble["ENCDG"].strip(_REPLY_SPACE)
        points = _count(preamble["NR_PT"])
        if points is None or ascii_points(rest) != points:
            ctx.poison(
                f"{what}'s transfer says ENCDG {encoding} and NR_PT"
                f" {preamble['NR_PT'].strip(_REPLY_SPACE)}, but what follows isn't that many"
                " ASCII numbers"
            )
        raise ToolError(
            f"{what}'s transfer came in ASCII (ENCDG {encoding}): the DATa:ENCdg"
            f" {asked} write didn't take, so no binary data was given; nothing was"
            " kept",
            unit=self.unit.name,
            command="WAVFrm?",
            next_step="Read it again: the encoding is set before every transfer.",
        )

    def to_waveform(self, raw: RawWaveform) -> Waveform:
        p = raw.preamble
        width = raw.width

        def refuse(field: str, why: str) -> ToolError:
            return ToolError(
                f"{raw.channel}'s preamble {field} {why}: {p.get(field)!r}",
                unit=self.unit.name,
            )

        expected = {
            "ENCDG": "BIN",
            "BN_FMT": "RI",
            "PT_FMT": "Y",
            "XUNIT": '"s"',
            "YUNIT": '"V"',
            "PT_OFF": "0",
        }
        if width == 2:
            expected["BYT_OR"] = "MSB"
        for field, value in expected.items():
            if _upper(p.get(field, "")) != value.upper():
                raise refuse(field, f"isn't {value}")
        if _count(p.get("BYT_NR", "")) != width:
            raise refuse("BYT_NR", f"isn't {width}")
        points = _count(p.get("NR_PT", ""))
        if points is None or points * width != len(raw.codes):
            raise refuse("NR_PT", f"doesn't match the {len(raw.codes)} bytes sent")
        try:
            numbers = calibration(p)
        except ValueError as error:
            raise ToolError(
                f"{raw.channel}'s preamble {error}", unit=self.unit.name
            ) from error
        composition = _upper(p.get("COMPOSITION", ""))
        if composition not in _NATIVE_BITS:
            raise refuse("COMPOSITION", "isn't COMPOSITE_YT or SINGULAR_YT")
        codes = np.frombuffer(raw.codes, dtype=">i1" if width == 1 else ">i2")
        rails = self.sample_meaning(raw).clipped
        valid = validity(codes, rails=rails)
        bits = min(8 * width, _NATIVE_BITS[composition])
        return Waveform(
            channel=raw.channel,
            codes=codes,
            t0=numbers["XZERO"],
            dt=numbers["XINCR"],
            y_mult=numbers["YMULT"],
            y_off=numbers["YOFF"],
            y_zero=numbers["YZERO"],
            valid=valid,
            provenance={
                "rails": list(rails),
                "width": width,
                "bits": bits,
                "filter_hz": raw.filter_hz,
                "wfid": _unquoted(p.get("WFID", "")),
                "composition": composition,
                "record_length": _count(p.get("RECORDLENGTH", "")),
                "preamble": dict(p),
            },
        )

    def sample_meaning(self, raw: RawWaveform) -> SampleMeaning:
        """``to_waveform`` takes volts alone. Whether the channel is inverted isn't
        read."""
        composition = _upper(raw.preamble["COMPOSITION"])
        return SampleMeaning(_CLIP_RAILS[composition, raw.width], "V", None)

    def may_be_placeholder(self, waveform: Waveform) -> bool:
        return (
            waveform.codes.size == _PLACEHOLDER_POINTS
            and (waveform.dt, waveform.t0) == _PLACEHOLDER_TIMES
            and not waveform.valid.any()
        )

    # Digital record

    def _lines_still_on(
        self, ctx: SequenceContext, lines: Sequence[Line], before: str
    ) -> None:
        """Refuse unless each of ``lines`` reads as on (``SELect:D<x>?``), sending
        nothing more at the first that doesn't. This goes last before each query
        about the record, which could hang the scope if the lines were off. A
        reply that is neither on nor off refuses too: unknown is never reported as
        off."""
        for line in lines:
            n = self._line(ctx, line)
            on = _word(self._q(ctx, "digital.select", n), _LINE_SELECTION)
            if on is None:
                raise ToolError(
                    f"couldn't read whether {line} is on before {before}; nothing"
                    " more was asked about the digital record",
                    unit=self.unit.name,
                    command=f"SELect:D{n}?",
                )
            if not on:
                raise ToolError(
                    f"{line} read as off before {before}; nothing more was asked"
                    " about the digital record",
                    unit=self.unit.name,
                    command=f"SELect:D{n}?",
                    next_step=f"Turn {line} on and acquire, then read it again.",
                )

    def digital_read(self, ctx: SequenceContext, lines: Sequence[Line]) -> RawDigital:
        """The digital collection: one transfer with every line's samples, on or
        not (bench 2026-12-21). The steps are ``waveform_read``'s, but each setting
        is read back, and the width is only read, since DIGital sets it."""
        unit = self.unit.name
        lines = tuple(lines)
        for line in lines:
            self._line(ctx, line)
        if not lines:  # nothing would show that any line is on
            raise ToolError("name at least one digital line to read", unit=unit)

        def confirm(entry: str, header: str, *spellings: str) -> None:
            reply = _upper(ctx.query(entry))
            if reply not in spellings:
                raise ToolError(
                    f"{header} read {reply!r}, not {spellings[0]}, which the digital"
                    " record needs; nothing was transferred",
                    unit=unit,
                    command=f"{header}?",
                )

        self._lines_still_on(ctx, lines, "the transfer was set up")
        ctx.send("data.source", {"source": "DIGital"})
        confirm("data.source", "DATa:SOUrce", "DIG", "DIGITAL")
        # The digital record is SINGULAR_YT at full resolution in either
        # acquisition mode (Prog B-2, bench 2026-12-21).
        composition = "SINGULAR_YT"
        self._lines_still_on(ctx, lines, "the record's composition was checked")
        reply = ctx.query("data.available")
        available = [_upper(word) for word in reply.split(",")]
        if not _clean_text(reply) or composition not in available:
            raise ToolError(
                f"couldn't confirm that the digital record is available as"
                f" {composition} (the scope replied {reply!r}); nothing was"
                " transferred",
                unit=unit,
                command="DATa:COMPosition:AVAILable?",
                next_step="Acquire a complete record, then read it.",
            )
        ctx.send("data.composition", {"composition": composition})
        confirm("data.composition", "DATa:COMPosition", composition)
        ctx.send("data.resolution", {"resolution": "FULL"})
        confirm("data.resolution", "DATa:RESOlution", "FULL")
        ctx.send("data.encoding", {"encoding": "RPBinary"})
        confirm("data.encoding", "DATa:ENCdg", "RPB", "RPBINARY")
        confirm("data.width", "DATa:WIDth", str(DIGITAL_BYTES))
        ctx.send("data.start", {"point": 1})
        self._lines_still_on(ctx, lines, "the record's length was read")
        reply = ctx.query("wfm.record")
        record = _count(reply)
        if record is None or not 1 <= record <= DIGITAL_MAX_POINTS:
            raise ToolError(
                f"the digital record's length read {reply.strip(_REPLY_SPACE)!r}, not"
                f" 1 to {DIGITAL_MAX_POINTS} points; nothing was transferred",
                unit=unit,
                command="WFMOutpre:RECOrdlength?",
            )
        ctx.send("data.stop", {"point": record})
        estimate = TRANSFER_START_S + record * DIGITAL_BYTES / TRANSFER_BPS
        allowed = BUSY_FACTOR * estimate
        with ctx.busy(allowed, "digital waveform transfer"):
            self._lines_still_on(ctx, lines, "the transfer")
            # The catalog's own deadline is too short for the longest record.
            reply = ctx.query_bytes("waveform", deadline_s=allowed)
        preamble, data = self._whole_transfer(
            ctx,
            "the digital record",
            reply,
            source="DIGITAL",
            width=DIGITAL_BYTES,
            record=record,
            composition=composition,
            encoding="RPBinary",
        )
        return RawDigital(lines, preamble, data, record)

    def to_digital(self, raw: RawDigital) -> DigitalSamples:
        p = raw.preamble

        def refuse(field: str, why: str) -> ToolError:
            return ToolError(
                f"the digital record's preamble {field} {why}: {p.get(field)!r}",
                unit=self.unit.name,
            )

        expected = {
            "BYT_NR": str(DIGITAL_BYTES),
            "BIT_NR": str(8 * DIGITAL_BYTES),
            "ENCDG": "BIN",
            "BN_FMT": "RP",
            "BYT_OR": "MSB",
            "PT_FMT": "Y",
            "XUNIT": '"s"',
            "PT_OFF": "0",
        }
        for field, value in expected.items():
            if _upper(p.get(field, "")) != value.upper():
                raise refuse(field, f"isn't {value}")
        for field in ("NR_PT", "RECORDLENGTH"):
            if _count(p.get(field, "")) != raw.record_length:
                raise refuse(field, f"isn't the record's {raw.record_length} points")
        if len(raw.data) != raw.record_length * DIGITAL_BYTES:
            raise ToolError(
                f"the digital record has {len(raw.data)} bytes for"
                f" {raw.record_length} points of {DIGITAL_BYTES} bytes",
                unit=self.unit.name,
            )
        interval = _positive(_number(p.get("XINCR", "")))
        if interval is None:
            raise refuse("XINCR", "isn't a time above 0")
        if interval < NO_RECORDING_BELOW_S:
            raise ToolError(
                "the scope has no recording: it was stopped before an acquisition was"
                " complete",
                unit=self.unit.name,
                next_step="take a new capture, with a longer timeout or a trigger that"
                " comes",
            )
        start = _number(p.get("XZERO", ""))
        if start is None:
            raise refuse("XZERO", "isn't a time")
        # Bit n is line Dn. The high half, with the analog channels' logic states
        # (Prog 2-131), isn't kept.
        words = np.frombuffer(raw.data, dtype=">u4") & 0xFFFF
        return DigitalSamples(
            data=words.astype("<u2").tobytes(),
            t0_s=start,
            dt_s=interval,
            points=raw.record_length,
            record_length=raw.record_length,
            raw=dict(p),
        )

    # Setups

    def setup_text(self, ctx: SequenceContext) -> str:
        """``SET?`` (Prog 2-288): the learn string as the scope sent it, without
        its line ending (bench, v1.56: about 9.1 kB, starting ``*RST``, short-form
        headers, no ``:SET`` prefix; about 3.2 s). Every scope sequence turns
        headers off first, as the reply would otherwise carry them."""
        try:
            text = ctx.query("setup.read").removesuffix("\n")
        except ContractViolation as error:
            ctx.poison(str(error))
        if not _clean_text(text):
            where = _unclean_header(text)
            problem = f"SET? included a character that isn't printable text, in {where}"
        elif not text.strip():
            problem = "the reply to SET? was empty"
        elif not _setup_syntax(text):
            problem = "SET? didn't return a learn string"
        else:
            return text

        # Stop cleanup and error reads too, while keeping the setup refusal's
        # account of any earlier writes in this call.
        try:
            ctx.poison(problem)
        except AmbiguousIO as error:
            raise ToolError(
                f"{problem}, so the setup couldn't be kept and {unchanged(ctx)}",
                unit=self.unit.name,
                command="SET?",
                next_step=(
                    "call again after recovery. If SET? still fails, check the"
                    " settings on the scope"
                ),
            ) from error

    def learn_check(self, text: str) -> LearnCheck:
        """Check a kept learn string before it is sent back (design 8), with no
        I/O but the header list's one read (``learn_headers``).

        It splits ``text`` at semicolons outside quotes, either kind; resolves each
        header's full path by Tek's rule (a header without a leading colon
        continues the previous one's path; ``*RST``, only first, has none); and
        refuses the whole restore, naming the header, for any path a v1.56 ``SET?``
        doesn't hold, a ``?`` outside a double-quoted string (one inside is a
        label's, as the scope writes it: ``:CH1:LAB "Vout?"``), a value that isn't
        a list of numbers, words and quoted strings, a single-quoted string
        holding a ``?`` or ``"`` (the scope never writes one), or text that isn't
        printable ASCII. A leading ``:SET`` is
        removed (the scope refuses it whole, bench). The pinned values are set in
        place, whichever spelling holds them: the run state stopped
        (``:ACQ:STATE 0``: a scope already stopped kept its record, bench), the
        panel unlocked (``:LOC NONE``) and aliases off (``:ALI 0``); a
        ``:USBDEVICE:CONFIGURE`` must read ``USBTMC``. Each pinned setting may
        come once, and the run state must come, or there's nothing to force."""
        return _learn_check(text, learn_headers(self.catalog_path()))

    def _resend_offsets(
        self, ctx: SequenceContext, check: LearnCheck, after: ScopeStatus
    ) -> list[str]:
        # The saved text sends OFFS before SCA, so the scope clips it to the reset
        # scale's limit (1.5 V became 1 V on 2026-12-22).
        targets = dict(check.targets)
        sent = []
        for ch, channel in after.channels.items():
            saved, read = targets.get(f":{ch}:OFFS"), channel.offset_v
            if saved is None or read is None:
                continue
            if _reads_as(saved, read, channel.reported_offset):
                continue
            try:
                self._check_live_offset(ctx, ch, saved)
                ctx.send(
                    "channel.offset", {"x": self._channel(ctx, ch), "volts": saved}
                )
            except ToolError:
                continue  # Refused before it went. The warning still says what differs.
            sent.append(ch)
        return sent

    def _restore_warnings(
        self, ctx: SequenceContext, check: LearnCheck, after: ScopeStatus
    ) -> list[str]:
        # Compare with SET?, even when before and after agree. Each channel
        # keeps its own trigger level.
        targets = dict(check.targets)
        warnings = []

        def compare(
            path: str,
            name: str,
            read: float | None,
            bounds: Bounds | None,
            unit: str = "",
        ) -> None:
            saved = targets.get(path)
            if saved is None or _reads_as(saved, read, bounds):
                return

            def display(value: float) -> str:
                return str(value).removesuffix(".0") + unit

            actual = (
                "could not be read back"
                if read is None
                else f"read back as {display(read)}"
            )
            warnings.append(
                f"Restore warning for {name}, saved as {display(saved)} and {actual}."
            )

        compare(
            ":HOR:SCA",
            "horizontal scale",
            after.timebase.seconds_per_div,
            after.timebase.reported_scale,
            " s/div",
        )
        for ch, channel in after.channels.items():
            ratio = channel.exact_probe_ratio
            gain = None if ratio is None else float(1 / ratio)
            compare(
                f":{ch}:OFFS",
                f"{ch} offset",
                channel.offset_v,
                channel.reported_offset,
                " V",
            )
            compare(
                f":{ch}:SCA",
                f"{ch} scale",
                channel.volts_per_div,
                channel.reported_scale,
                " V/div",
            )
            compare(f":{ch}:PRO:GAIN", f"{ch} gain", gain, channel.reported_gain)
            path = f":TRIG:A:LEV:{ch}"
            if path in targets:
                if after.trigger.source == ch:
                    level, bounds = after.trigger.level_v, after.trigger.reported_level
                else:
                    level, bounds = _read_setting(
                        self._q(ctx, "trigger.level", self._channel(ctx, ch))
                    )
                compare(path, f"{ch} trigger level", level, bounds, " V")
        # A restore keeps a state trigger's clock (bench, 2026-12-22), though the
        # setup sets the clock line's input after it. Warn only if the clock reads
        # back different: the panel can clear it (User p. 68).
        saved = check.clock_source
        if saved is not None and after.digital is not None:
            trigger = after.trigger
            if trigger.type == "state":
                actual = trigger.clock.split()[0]
            elif trigger.type == "pattern":
                actual = "NONE"
            elif trigger.type == "logic" or saved != "NONE":
                actual = _clock_source(ctx.query("logic.clock_source"))
            else:
                return warnings
            if saved != actual:
                warning = (
                    f"The saved trigger clock source was {saved}. After the restore it"
                    f" reads {actual or 'not read'}."
                )
                if trigger.type is None:
                    warning += " The active trigger type wasn't read."
                elif trigger.type not in ("logic", "pattern", "state"):
                    warning += f" The logic trigger is inactive. The active trigger is {trigger.type}."
                elif trigger.type == "pattern":
                    warning += " The scope now uses a pattern trigger instead of a state trigger."
                warning += (
                    f" Check the trigger with {self.unit.name}_status before arming."
                )
                warnings.append(warning)
        return warnings

    def setup_send(self, ctx: SequenceContext, body: str) -> None:
        """Send a learn string ``learn_check`` passed, in one write, and wait out
        the scope's silence after it (bench: 10.5 s with the ``*RST``, 8.7 s
        without, once 10.7 s) on one ``*IDN?`` read with a 30 s deadline, inside
        the busy marker: one read, never a second after a timeout, which hangs the
        link (bench). Then ``HEADer OFF`` (framing), since the string carries its
        own ``:HEAD``. Refused, nothing sent, with less than the read's 30 s left
        of the sequence."""
        left = ctx.remaining_s()
        if left < RESTORE_IDENTITY_S:
            # Whole seconds rounded down: 29.999 s left never reads as the 30 s
            # it needed.
            raise ToolError(
                f"{self.unit.name}'s restore needs {RESTORE_IDENTITY_S:g} s to wait"
                f" out the scope's silence after it, and the call had"
                f" {max(math.floor(left), 0)} s left; {unchanged(ctx)}",
                unit=self.unit.name,
                next_step="call again",
            )
        with ctx.busy(RESTORE_BUSY_S, "the setup restore"):
            ctx.send("setup.restore", {"text": body})
            ctx.query("common.idn", deadline_s=RESTORE_IDENTITY_S)
        with ctx.framing():
            ctx.send("header", {"state": "OFF"})

    def screen_image(self, ctx: SequenceContext) -> TimedScreenImage:
        """Select PNG with the screen's dark background (Prog 2-236, 2-165).
        HARDCopy START (Prog 2-164) answered a bare PNG plus LF in 1–1.7 s
        on the bench. The catalog allows 10 s and request removes the LF."""

        def settings() -> tuple[str, str]:
            try:
                fmt = _upper(ctx.query("image.format"))
                if fmt not in ("PNG", "BMP", "TIF", "TIFF"):
                    ctx.poison(f"couldn't read the image format ({fmt!r})")
                ink = ctx.query("image.inksaver").strip(_REPLY_SPACE)
                if ink not in ("0", "1"):
                    ctx.poison(f"couldn't read the ink saver ({ink!r})")
                return ("TIF" if fmt == "TIFF" else fmt), ink
            except ContractViolation as error:
                ctx.poison(str(error))

        fmt, ink = settings()
        changed = {}
        try:
            if fmt != "PNG":
                ctx.send("image.format", {"format": "PNG"})
                changed["format"] = (fmt, "PNG")
            if ink != "0":
                ctx.send("image.inksaver", {"state": "OFF"})
                changed["inksaver"] = (ink, "0")
            if changed and settings() != ("PNG", "0"):
                raise ToolError(
                    "couldn't confirm PNG with the ink saver off", unit=self.unit.name
                )
            # A Single can finish during the first write's automatic SET? save.
            running = self.poll_running(ctx)
            trigger = self.poll_trigger_state(ctx)
            taken = self.services.wall()
            try:
                png = ctx.request("image.capture", {"value": "START"})
            except ContractViolation as error:
                ctx.poison(str(error))
            if not png.startswith(PNG_SIGNATURE):
                ctx.poison("the screen reply has no PNG signature")
        finally:
            with ctx.cleanup():
                if "format" in changed:
                    ctx.send("image.format", {"format": fmt})
                if "inksaver" in changed:
                    ctx.send("image.inksaver", {"state": "ON"})
                put_back_ok = settings() == (fmt, ink)
        return TimedScreenImage(png, changed, put_back_ok, running, trigger, taken)

    # Direct commands

    def check_wire(self, form: Form, args: Mapping[str, object]) -> None:
        """Guard digital traffic at the send point, including direct commands.

        Even a logic query naming an available analog channel can hang a DPO.
        """
        super().check_wire(form, args)
        if (
            ":LOGIc:" in form.wire
            or "D{x}" in form.wire
            or ":DIGital:" in form.wire
            or str(args.get("type")).upper() in ("LOG", "LOGIC")
            or re.fullmatch(r"D[0-9]+|DIG(?:ITAL)?", str(args.get("source")).upper())
        ):
            identity = self._state.identity if self._state is not None else None
            if identity is None or not identity.row.digital_channels:
                model = identity.row.idn_model if identity else "unidentified scope"
                raise ToolError(
                    f"{model} has no verified digital inputs", unit=self.unit.name
                )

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

    def before_query(self, ctx: SequenceContext, parsed: ParsedCommand) -> None:
        """Refuse a direct query naming a channel this model lacks, before it is
        sent."""
        self._direct_channels(ctx, parsed)

    def _direct_channels(self, ctx: SequenceContext, parsed: ParsedCommand) -> None:
        """Check the model's inputs before a direct query or a set's snapshot."""
        for name in WIRE_INFIX.findall(parsed.form.wire):
            if f"CH{{{name}}}" in parsed.form.wire and name in parsed.args:
                self._channel(ctx, f"CH{parsed.args[name]}")
            elif f"D{{{name}}}" in parsed.form.wire:
                self._direct_line(ctx, f"D{parsed.args[name]}")
        for arg in parsed.form.args:
            # Only enumerated arguments name inputs. A label can say "CH4".
            if not arg.values or arg.name not in parsed.args:
                continue
            value = parsed.args[arg.name].upper()
            if re.fullmatch(r"CH\d", value):
                self._channel(ctx, value)
            elif re.fullmatch(r"D\d+", value):
                self._direct_line(ctx, value)
        if (
            parsed.entry.id in {"horizontal.digital_record", "horizontal.digital_rate"}
            or parsed.args.get("type") == "LOGIC"
            or parsed.args.get("source") == "DIGITAL"
        ):
            row = self._row(ctx)
            if not row.digital_channels:
                raise ToolError(
                    f"{self.unit.name} ({row.idn_model}) has no digital lines",
                    unit=self.unit.name,
                )

    def _direct_line(self, ctx: SequenceContext, line: str) -> None:
        row = self._row(ctx)
        if row.source_number(line) is None:
            raise ToolError(
                f"{self.unit.name} ({row.idn_model}) has no digital line {line}",
                unit=self.unit.name,
            )

    def direct_snapshot(self, ctx: SequenceContext, parsed: ParsedCommand) -> dict:
        """The one setting a direct set names, through its own query, if the bench
        has verified it: ``{query: reply}``. ``{}`` (nothing sent) for an entry
        with no line query, or one not verified. A set naming a channel this model
        lacks is refused first, nothing sent, so the set isn't sent either."""
        self._direct_channels(ctx, parsed)
        if parsed.kind == "set" and parsed.entry.id in (
            "horizontal.scale",
            "horizontal.record",
        ):
            self._check_timebase(parsed, self._row(ctx))
        # A DPO has no readable logic settings, even on a valid CH input.
        # Leave the snapshot empty. check_wire refuses the command itself.
        if parsed.entry.id.startswith("logic.") and not self._row(ctx).digital_channels:
            return {}
        query = parsed.entry.query
        if (
            query is None
            or query.reply is not ReplyKind.LINE
            or query.verified_on_bench is None
        ):
            return {}
        infixes = {
            name: parsed.args[name]
            for name in WIRE_INFIX.findall(query.wire)
            if name in parsed.args
        }
        text = render(query, infixes)
        return {text: ctx.query(parsed.entry.id, infixes or None).strip(_REPLY_SPACE)}

    # Outputs

    def outputs_inventory(self) -> list[str]:
        return [PROBE_COMP]


# --- The learn string (SET?, Prog 2-288) -------------------------------------------

LEARN_HEADERS_FILE = "tek_mso2000.learn-headers.json"
# The busy marker stands through the restore's write and its identity read.
RESTORE_BUSY_S = 40.0
# The identity read's deadline after a restore: the bench's silence was 10.5 s,
# once 10.7 s; a read that times out is never followed by a second (it hangs).
RESTORE_IDENTITY_S = 30.0
# setup.restore's own limit on its text (the catalog's max_len).
LEARN_MAX = 65536
# The spellings of each pinned setting, as the path rule resolves them in upper
# case, and its path in the header list. ALIas's STATE is optional (Prog 2-58).
_PINNED_PATHS = {
    ":ACQ:STATE": ":ACQ:STATE",
    ":ACQUIRE:STATE": ":ACQ:STATE",
    ":LOC": ":LOC",
    ":LOCK": ":LOC",
    ":ALI": ":ALI",
    ":ALIAS": ":ALI",
    ":ALI:STATE": ":ALI",
    ":ALIAS:STATE": ":ALI",
    ":USBD:CONF": ":USBD:CONF",
    ":USBD:CONFIGURE": ":USBD:CONF",
    ":USBDEVICE:CONF": ":USBD:CONF",
    ":USBDEVICE:CONFIGURE": ":USBD:CONF",
}
# The value each is sent with, whatever the string held.
_FORCED = {":ACQ:STATE": "0", ":LOC": "NONE", ":ALI": "0"}
# The one value each may hold, or the restore is refused.
_REQUIRED = {":USBD:CONF": "USBTMC"}
# The header file's own pins, by long path, as these name them.
_FILE_PINS = {
    ":LOCK": ":LOC",
    ":ALIAS:STATE": ":ALI",
    ":USBDEVICE:CONFIGURE": ":USBD:CONF",
}
_HEADER = re.compile(r":?[A-Za-z][A-Za-z0-9]*(?::[A-Za-z][A-Za-z0-9]*)*")
_COMMON = re.compile(r"\*[A-Za-z]+")
_UNIT = re.compile(r"( *)([^ ]+)(?:( +)(.*?))?( *)", re.DOTALL)
# A value: numbers, words and quoted strings (a doubled quote is one quote),
# separated by commas.
_ITEM = re.compile(r"\"(?:[^\"]|\"\")*\"|'(?:[^']|'')*'|[A-Za-z0-9_.+\-]+")
_VALUE = re.compile(rf"(?:{_ITEM.pattern})(?: *, *(?:{_ITEM.pattern}))*")
# A quoted string of either kind, the single-quoted one captured.
_QUOTED = re.compile(r"\"(?:[^\"]|\"\")*\"|('(?:[^']|'')*')")
_LEADING_SET = re.compile(r"\A:?SET +", re.IGNORECASE)


@functools.cache
def learn_headers(catalog: Path) -> frozenset[str]:
    """The header paths a v1.56 ``SET?`` holds, from the list beside the catalog
    (``tek_mso2000.learn-headers.json``, bench 2026-12-13), read once. Its pins
    must be the ones ``learn_check`` sets, or it is refused (ValueError)."""
    data = json.loads(catalog.with_name(LEARN_HEADERS_FILE).read_text())
    headers = frozenset(data["headers"])
    pins = {_FILE_PINS.get(path, path): value for path, value in data["pinned"].items()}
    expected = {
        path: value for path, value in (_FORCED | _REQUIRED).items() if path in pins
    }
    if pins != expected or not {":ACQ:STATE", ":LOC", ":ALI"} <= headers:
        raise ValueError(
            f"{LEARN_HEADERS_FILE}'s pins {data['pinned']} aren't the values the"
            " restore sets"
        )
    return headers


def _learn_units(text: str) -> list[str] | None:
    """``text`` split at semicolons outside quotes, of either kind (a doubled
    quote inside a string is one quote); None if a quote is left open."""
    units, start, quote = [], 0, None
    for i, char in enumerate(text):
        if quote is not None:
            if char == quote:
                quote = None
        elif char in "\"'":
            quote = char
        elif char == ";":
            units.append(text[start:i])
            start = i + 1
    if quote is not None:
        return None
    units.append(text[start:])
    return units


def _setup_syntax(text: str) -> bool:
    """Check SET? syntax without imposing the restore's firmware allowlist."""
    units = _learn_units(_LEADING_SET.sub("", text, count=1))
    if units is None:
        return False
    units = [unit.strip(" ") for unit in units if unit.strip(" ")]
    if units and units[0].upper() == "*RST":
        units.pop(0)
    if not units or not units[0].startswith(":"):
        return False
    for unit in units:
        header, _, value = unit.partition(" ")
        if not _HEADER.fullmatch(header) or not _VALUE.fullmatch(value.lstrip(" ")):
            return False
    return True


def _outside_double_quotes(value: str) -> str:
    """``value`` without its double-quoted strings, the only kind the scope
    writes (a label: ``:CH1:LAB "Vout?"``); a single-quoted one stays, as no
    ``SET?`` reply holds it."""
    return _QUOTED.sub(lambda m: m[1] or "", value)


def _shown(header: str) -> str:
    return ascii(header)[1:-1]


def _path(header: str, group: str | None) -> str | None:
    """The full path of ``header`` (upper case), or None for a relative header
    with no path before it to continue."""
    header = header.upper()
    if header.startswith(":"):
        return header
    return None if group is None else f"{group}:{header}"


def _clock_source(text: str) -> str | None:
    source = _upper(text)
    if source in ("NON", "NONE"):
        return "NONE"
    return source if re.fullmatch(r"CH[1-4]|D(?:[0-9]|1[0-5])", source) else None


def _learn_check(text: str, headers: frozenset[str]) -> LearnCheck:
    def refuse(problem: str) -> LearnCheck:
        return LearnCheck(ok=False, problem=problem, body=None, model_hint=None)

    if not isinstance(text, str) or not text.strip():
        return refuse("the setup is empty")
    lead = _LEADING_SET.match(text)
    if lead is not None:  # the scope refuses a leading :SET whole (bench)
        text = text[lead.end() :]
    units = _learn_units(text)
    if units is None:
        return refuse("the setup leaves a quote open")
    allowed = headers | {":USBD:CONF"}  # design 8: if present, it must be USBTMC
    group: str | None = None
    seen: set[str] = set()
    first = True
    targets = {}
    clock_source = None
    out = []
    for unit in units:
        if not unit.strip(" "):  # an empty message unit: nothing to send
            continue
        match = _UNIT.fullmatch(unit)
        assert match is not None
        before, header, gap, value, after = match.groups()
        name = _shown(header)
        if not all(" " <= char <= "~" for char in unit):
            return refuse(f"{name}'s setting holds a character that isn't printable")
        if "?" in header or "?" in _outside_double_quotes(value or ""):
            return refuse(
                f"{name} holds a ? outside double quotes, which would ask the scope"
                " a question"
            )
        if _COMMON.fullmatch(header):
            if header.upper() != "*RST" or not first or value is not None:
                return refuse(
                    f"{name} isn't a header a SET? reply holds there: only *RST,"
                    " alone and first"
                )
            first = False
            out.append(unit)
            continue
        first = False
        if not _HEADER.fullmatch(header):
            return refuse(f"{name} isn't a header a SET? reply holds")
        path = _path(header, group)
        if path is None:
            return refuse(
                f"{name} has no colon and no header before it whose path it"
                " continues, so it isn't a header a SET? reply holds"
            )
        group = path.rsplit(":", 1)[0]
        listed = _PINNED_PATHS.get(path, path)
        if listed not in allowed:
            shown = name if path == header.upper() else f"{name} ({path})"
            return refuse(f"{shown} isn't a header a v1.56 SET? reply holds")
        if value is None or not _VALUE.fullmatch(value):
            return refuse(
                f"{name}'s value isn't a list of numbers, words and quoted strings"
            )
        if any(item.startswith("'") and '"' in item for item in _ITEM.findall(value)):
            return refuse(
                f"{name}'s value has a double quote inside single quotes, which"
                " the restore command would take for an open string"
            )
        if listed in _FORCED or listed in _REQUIRED:
            if listed in seen:
                return refuse(f"{name} sets {listed} more than once")
            seen.add(listed)
        if listed in _REQUIRED and value.upper() != _REQUIRED[listed]:
            return refuse(f"{name} must read {_REQUIRED[listed]}, not {value}")
        if listed in _FORCED:
            value = _FORCED[listed]
        if re.fullmatch(
            r":(?:CH[1-4]:(?:OFFS|SCA|PRO:GAIN)|TRIG:A:LEV:CH[1-4]|HOR:SCA)", listed
        ):
            targets[listed] = _setting_number(value)
        if listed == ":TRIG:A:LOGI:INP:CLOC:SOU":
            clock_source = _clock_source(value)
        out.append(f"{before}{header}{gap}{value}{after}")
    if ":ACQ:STATE" not in seen:
        return refuse(
            "the setup holds no run state (:ACQ:STATE), so it can't be sent back"
            " stopped"
        )
    body = ";".join(out)
    if len(body) > LEARN_MAX:
        return refuse(
            f"the setup is {len(body)} characters, more than the {LEARN_MAX} a"
            " restore sends"
        )
    return LearnCheck(
        ok=True,
        problem=None,
        body=body,
        model_hint=None,
        targets=tuple((path, v) for path, v in targets.items() if v is not None),
        clock_source=clock_source,
    )


def _unclean_header(text: str) -> str:
    """Which header of a learn string holds a character that isn't printable, as
    the path rule resolves it, for setup_text's refusal; "its text" if none can
    be named."""
    group: str | None = None
    for unit in _learn_units(text) or text.split(";"):
        header = unit.strip(_REPLY_SPACE).partition(" ")[0]
        path = _path(header, group) if _HEADER.fullmatch(header) else None
        if not _clean_text(unit):
            return path or _shown(header) or "its text"
        if path is not None:
            group = path.rsplit(":", 1)[0]
    return "its text"
