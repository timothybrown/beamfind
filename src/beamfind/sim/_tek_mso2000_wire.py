"""The MSO2000 simulator's wire: its command table, message parser and formats.

``SimMSO2000`` (``beamfind.sim.tek_mso2000``) recognises commands from the table
here, written from the programmer manual's headers (077-0738-00) and their capitals
(the short form), not from the catalog's, so a misspelt wire in the catalog fails
against it. Chained message units follow Tek's compound-header rule. A handler in the
table names a ``SimMSO2000`` method; ``Call`` carries a unit's arguments to it. The
number formats are the scope's own (``nr3``, ``si``), as the bench read them.
"""

import math
import re
import struct
import zlib
from dataclasses import dataclass


class Refused(Exception):
    """The unit fails with this event and has no effect (and no reply)."""

    def __init__(self, code: int, text: str) -> None:
        super().__init__(code, text)
        self.code, self.text = code, text


# --- The command table ------------------------------------------------------------


@dataclass(frozen=True)
class Node:
    mnemonic: str  # as the manual prints it: the capitals are the short form
    optional: bool
    suffix: bool  # takes a numeric suffix (<x>)

    @property
    def long(self) -> str:
        return self.mnemonic.upper()

    @property
    def short(self) -> str:
        return "".join(c for c in self.mnemonic if not c.islower())

    def spells(self, word: str) -> bool:
        return word in (self.long, self.short)


SUFFIXED = re.compile(r"([A-Z_]+?)(\d+)")


def pattern_nodes(pattern: str) -> tuple[Node, ...]:
    found = []
    for token in re.findall(r"\[:[^\]]+\]|[^:\[]+", pattern):
        optional = token.startswith("[:")
        name = token.strip("[:]")
        suffix = name.endswith("<x>")
        found.append(Node(name.removesuffix("<x>"), optional, suffix))
    return tuple(found)


def match_nodes(
    nodes: tuple[Node, ...], words: list[str]
) -> tuple[list[str], list[str], int | None] | None:
    """The long and short spelling of each word, and the numeric suffix, if
    ``words`` (upper case) spell ``nodes``."""
    if not nodes:
        return ([], [], None) if not words else None
    node, rest = nodes[0], nodes[1:]
    if words:
        word, suffix = words[0], None
        if node.suffix:
            m = SUFFIXED.fullmatch(word)
            spelt = m is not None and node.spells(m[1])
            suffix = int(m[2]) if spelt else None
        else:
            spelt = node.spells(word)
        if spelt and (tail := match_nodes(rest, words[1:])) is not None:
            number = "" if suffix is None else str(suffix)
            return (
                [node.long + number, *tail[0]],
                [node.short + number, *tail[1]],
                suffix if suffix is not None else tail[2],
            )
    return match_nodes(rest, words) if node.optional else None


# A handler is a method name and any fixed arguments after the call.
Handler = tuple[str | None, ...]


@dataclass(frozen=True)
class Command:
    pattern: str
    set: Handler | None
    query: Handler | None
    replay_only: bool = False

    @property
    def nodes(self) -> tuple[Node, ...]:
        return pattern_nodes(self.pattern)


def _c(
    pattern: str,
    on_set: str | Handler | None,
    on_query: str | Handler | None,
    *,
    replay_only: bool = False,
) -> Command:
    def handler(given: str | Handler | None) -> Handler | None:
        return (given,) if isinstance(given, str) else given

    return Command(pattern, handler(on_set), handler(on_query), replay_only)


COMMON = {
    "*ESR": _c("*ESR", None, "_esr"),
    "*IDN": _c("*IDN", None, "_idn"),
    "*RST": _c("*RST", "_rst", None),
}

# The preamble's fields, in WAVFrm?'s order (bench 2026-12-13 12:55Z), as the
# WFMOutpre headers name them.
PREAMBLE = (
    "BYT_Nr",
    "BIT_Nr",
    "ENCdg",
    "BN_Fmt",
    "BYT_Or",
    "WFId",
    "NR_Pt",
    "PT_Fmt",
    "XUNit",
    "XINcr",
    "XZEro",
    "PT_Off",
    "YUNit",
    "YMUlt",
    "YOFf",
    "YZEro",
    "COMPosition",
    "RECOrdlength",
    "FILTERFreq",
)

TABLE = [
    # The manual's headers (077-0738-00), for the forms the typed tools use and
    # those the learn string carries.
    _c("ACQuire:MODe", "_set_acq_mode", "_acq_mode"),
    _c("ACQuire:NUMACq", None, "_numacq"),
    _c("ACQuire:NUMAVg", "_set_numavg", "_numavg"),
    # Only as the learn string carries it (SIM_ASSUMPTIONS, SET?).
    _c("ACQuire:NUMEnv", "_set_numenv", None),
    _c("ACQuire:STATE", "_set_acq_state", "_acq_state"),
    _c("ACQuire:STOPAfter", "_set_stop_after", "_stop_after"),
    _c("ALIas[:STATE]", "_set_alias", "_alias"),
    _c("ALLEv", None, "_allev"),
    _c("CH<x>:BANdwidth", "_set_bandwidth", "_bandwidth"),
    _c("CH<x>:COUPling", "_set_coupling", "_coupling"),
    _c("CH<x>:LABel", "_set_label", "_label"),
    _c("CH<x>:OFFSet", "_set_offset", "_offset"),
    _c("CH<x>:POSition", "_set_position", "_position"),
    _c("CH<x>:PRObe:GAIN", "_set_gain", "_gain"),
    _c("CH<x>:PRObe:ID:TYPE", None, "_probe_type"),
    _c("CH<x>:SCAle", "_set_scale", "_scale"),
    _c("D<x>:LABel", "_set_digital_label", "_digital_label"),
    _c("D<x>:THREshold", "_set_threshold", "_threshold"),
    _c("DATa:COMPosition", "_set_composition", "_composition"),
    _c("DATa:COMPosition:AVAILable", None, "_available"),
    _c("DATa:ENCdg", "_set_encoding", "_encoding"),
    _c("DATa:RESOlution", "_set_resolution", "_resolution"),
    _c("DATa:SOUrce", "_set_source", "_source"),
    _c("DATa:STARt", "_set_start", "_start"),
    _c("DATa:STOP", "_set_stop", "_stop"),
    _c("DATa:WIDth", "_set_width", "_width"),
    _c("HARDCopy", "_hardcopy", None),
    _c("HARDCopy:INKSaver", "_set_ink_saver", "_ink_saver"),
    _c("HEADer", "_set_header", "_header"),
    _c("HORizontal:DELay:MODe", "_set_delay_mode", "_delay_mode"),
    _c("HORizontal:DELay:TIMe", "_set_delay_time", "_delay_time"),
    _c("HORizontal:DIGital:RECOrdlength:MAIN", None, "_digital_length"),
    _c("HORizontal:DIGital:SAMPLERate:MAIN", None, "_digital_rate"),
    _c("HORizontal:RECOrdlength", "_set_record_length", "_record_length"),
    _c("HORizontal:SCAle", "_set_time_scale", "_time_scale"),
    _c("LOCk", "_set_lock", "_lock"),
    _c("SAVe:IMAGe:FILEFormat", "_set_image_format", "_image_format"),
    _c("SELect:CH<x>", "_set_select", "_select"),
    _c("SELect:CONTROl", "_set_control", "_control"),
    _c("SELect:D<x>", "_set_line", "_line"),
    _c("SET", None, "_learn"),
    _c("TRIGger", "_set_trigger", None),
    _c("TRIGger:A:EDGE:SLOpe", "_set_slope", "_slope"),
    _c("TRIGger:A:EDGE:SOUrce", "_set_trigger_source", "_trigger_source"),
    _c("TRIGger:A:HOLDoff:TIMe", "_set_holdoff", "_holdoff"),
    _c("TRIGger:A:LEVel", None, "_source_level"),
    _c("TRIGger:A:LEVel:CH<x>", "_set_level", "_level"),
    _c("TRIGger:A:LEVel:D<x>", "_set_threshold", "_threshold"),
    # The bench (2026-12-21) saw these aliases only in the learn string.
    _c("TRIGger:A:LOW:D<x>", "_set_threshold", None, replay_only=True),
    _c("TRIGger:A:SETH:THR:D<x>", "_set_threshold", None, replay_only=True),
    _c("TRIGger:A:LOGIc:THReshold:D<x>", "_set_threshold", "_threshold"),
    _c(
        "TRIGger:A:LOGIc:CLAss",
        ("_set_logic_constant", "LOGIC"),
        ("_logic_constant", "LOGIC"),
    ),
    _c(
        "TRIGger:A:LOGIc:FUNCtion",
        ("_set_logic_constant", "AND"),
        ("_logic_constant", "AND"),
    ),
    _c(
        "TRIGger:A:LOGIc:INPut:CH<x>",
        ("_set_logic_constant", "X"),
        ("_logic_constant", "X"),
    ),
    _c("TRIGger:A:LOGIc:INPut:D<x>", "_set_logic_input", "_logic_input"),
    _c("TRIGger:A:LOGIc:INPut:CLOCk:SOUrce", "_set_clock_source", "_clock_source"),
    _c("TRIGger:A:LOGIc:INPut:CLOCk:EDGE", "_set_clock_edge", "_clock_edge"),
    _c("TRIGger:A:LOGIc:PATtern:WHEn", "_set_when", "_when"),
    *(
        _c(f"TRIGger:A:LOGIc:PATtern:{path}", "_set_logic_time", "_logic_time")
        for path in ("DELTatime", "WHEn:LESSLimit", "WHEn:MORELimit")
    ),
    _c("TRIGger:A:MODe", "_set_trigger_mode", "_trigger_mode"),
    _c("TRIGger:A:TYPe", "_set_trigger_type", "_trigger_type"),
    _c("TRIGger:STATE", None, "_trigger_state"),
    _c("UNLock", "_unlock", None),
    _c("WAVFrm", None, "_wavfrm"),
    _c("WFMOutpre", None, ("_preamble", None)),
    *(_c(f"WFMOutpre:{name}", None, ("_preamble", name.upper())) for name in PREAMBLE),
]
TABLE_NODES = [(command, command.nodes) for command in TABLE]


# --- Messages ---------------------------------------------------------------------


@dataclass(frozen=True)
class Unit:
    """One message unit: ``header`` as received (with any colon and '?'), and,
    when recognised, its command, suffix and full path in each form."""

    header: str
    query: bool
    args: tuple[str, ...]
    command: Command | None = None
    suffix: int | None = None
    long: str | None = None  # "SELECT:CH1", "*IDN"
    short: str | None = None  # "SEL:CH1"
    common: bool = False

    @property
    def logged(self) -> str | None:
        return None if self.long is None else self.long + ("?" if self.query else "")


def split(text: str, separator: str) -> list[str]:
    """``text`` split at ``separator`` outside double-quoted strings."""
    parts, current, quoted = [], [], False
    for char in text:
        if char == '"':
            quoted = not quoted
        if char == separator and not quoted:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    parts.append("".join(current))
    return parts


def recognise(words: list[str]) -> tuple[Command, list[str], list[str], int | None]:
    found = [(c, m) for c, nodes in TABLE_NODES if (m := match_nodes(nodes, words))]
    if len(found) != 1:
        raise LookupError(words)
    command, (long, short, suffix) = found[0]
    return command, long, short, suffix


def parse(text: str) -> list[Unit]:
    """The units of one message, each header resolved to its full path by Tek's
    compound-header rule. Empty units are dropped."""
    units: list[Unit] = []
    prefix: list[str] = []
    for part in split(text, ";"):
        m = re.match(r"\s*(\S*)\s*(.*?)\s*$", part, re.DOTALL)
        assert m is not None
        header, arg_text = m[1], m[2]
        if not header:
            continue
        query = header.endswith("?")
        name = header.removesuffix("?")
        args = tuple(a.strip() for a in split(arg_text, ",")) if arg_text else ()
        if name.startswith("*"):
            command = COMMON.get(name.upper())
            spelt = name.upper() if command else None
            units.append(Unit(header, query, args, command, None, spelt, spelt, True))
            continue
        relative = name.split(":")
        words = name[1:].split(":") if name.startswith(":") else prefix + relative
        prefix = words[:-1]
        try:
            command, long, short, suffix = recognise([w.upper() for w in words])
        except LookupError:
            units.append(Unit(header, query, args))
            continue
        units.append(
            Unit(header, query, args, command, suffix, ":".join(long), ":".join(short))
        )
    return units


# --- Arguments and formats ----------------------------------------------------------

NUMBER = re.compile(r"[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?")


def spellings(mnemonic: str) -> tuple[str, str]:
    node = Node(mnemonic, False, False)
    return node.long, node.short


@dataclass(frozen=True)
class Call:
    args: tuple[str, ...]
    suffix: int | None
    header: str  # as received, for the event texts

    @property
    def channel(self) -> str:
        return f"CH{self.suffix}"

    @property
    def line(self) -> str:
        return f"D{self.suffix}"

    def refuse(self, code: int, message: str) -> Refused:
        return Refused(code, f"{message}; {self.header}")

    def none(self) -> None:
        if self.args:
            raise self.refuse(108, "Parameter not allowed")

    def one(self) -> str:
        if not self.args:
            raise self.refuse(109, "Missing parameter")
        if len(self.args) > 1:
            raise self.refuse(108, "Parameter not allowed")
        return self.args[0]

    def keyword(self, *choices: str) -> str:
        """The argument's short form, if it spells one of ``choices``."""
        given = self.one().upper()
        for choice in choices:
            if given in spellings(choice):
                return spellings(choice)[1]
        raise self.refuse(141, "Invalid enumeration")

    def switch(self, on: str = "ON", off: str = "OFF") -> bool:
        given = self.one().upper()
        if given in (on, "ON"):
            return True
        if given in (off, "OFF"):
            return False
        if NUMBER.fullmatch(given):
            return float(given) != 0
        raise self.refuse(141, "Invalid enumeration")

    def number(self) -> float:
        given = self.one()
        if not NUMBER.fullmatch(given):
            raise self.refuse(104, "Data type error")
        return float(given)

    def integer(self) -> int:
        value = self.number()
        if value != int(value):
            raise self.refuse(104, "Data type error")
        return int(value)


def nr3(value: float) -> str:
    """A number as the scope writes it: four decimals, an exponent that is a
    multiple of three (none for units), zero as 0.0E+0, and an ordinary exponent
    far out (9.9100E+37)."""
    if value == 0:
        return "0.0E+0"
    exponent = math.floor(math.log10(abs(value)))
    if not -18 <= exponent < 18:
        mantissa = f"{value / 10**exponent:.4f}"
        if abs(float(mantissa)) >= 10:
            exponent += 1
            mantissa = f"{value / 10**exponent:.4f}"
        return f"{mantissa}E{exponent:+d}"
    engineering = exponent - exponent % 3
    mantissa = f"{value / 10**engineering:.4f}"
    if abs(float(mantissa)) >= 1000:
        engineering += 3
        mantissa = f"{value / 10**engineering:.4f}"
    return mantissa if engineering == 0 else f"{mantissa}E{engineering:+d}"


PREFIXES = {-9: "n", -6: "u", -3: "m", 0: "", 3: "k", 6: "M"}


def si(value: float, unit: str) -> str:
    """Four significant digits and an SI prefix, as in WFMOutpre:WFId? (500.0mV)."""
    if value == 0:
        return f"0.000{unit}"
    engineering = min(max(math.floor(math.log10(abs(value)) / 3) * 3, -9), 6)
    mantissa = float(f"{value / 10**engineering:.4g}")
    if abs(mantissa) >= 1000 and engineering < 6:
        engineering += 3
        mantissa = float(f"{value / 10**engineering:.4g}")
    decimals = max(0, 3 - math.floor(math.log10(abs(mantissa))))
    return f"{mantissa:.{decimals}f}{PREFIXES[engineering]}{unit}"


def truncate(value: float, digits: int = 3) -> float:
    if value <= 0:
        return value
    step = 10 ** (math.floor(math.log10(value)) - digits + 1)
    return round(math.floor(round(value / step, 9)) * step, 12)


def time_steps(low: float, high: float) -> tuple[float, ...]:
    """The 1, 2, 4 steps of a timebase, in s/div, from ``low`` to ``high``."""
    steps = []
    for decade in range(-9, 3):
        for m in (1, 2, 4):
            step = round(m * 10.0**decade, 12)
            if low <= step <= high:
                steps.append(step)
    return tuple(steps)


def png(width: int, height: int) -> bytes:
    """A valid 8-bit RGB PNG of the given size: a dark screen with a graticule."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(kind + data)
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)

    background, grid = b"\x00\x00\x00", b"\x60\x60\x60"
    line = grid * width
    dotted = b"".join(grid if x % 48 == 0 else background for x in range(width))
    rows = b"".join(b"\x00" + (line if y % 29 == 0 else dotted) for y in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(rows, 9))
        + chunk(b"IEND", b"")
    )
