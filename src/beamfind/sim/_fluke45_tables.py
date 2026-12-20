"""The simulated DMM4020's tables: identities, register bits, ranges and the digits
their readings show, the secondary pairs, the current jacks, timings, setups and the
values each setting takes, for the DMM4020 and 8808A and for the Fluke 45.

Page numbers are the DMM4020 Users Manual's (077-0364-02), whose chapter 4 and
appendix A match the Fluke 8808A Users Manual's page for page; "F45" pages are the
Fluke 45 Users Manual's. Timings are the DMM4020 bench runs' of 2026-12-13.
``SimDMM4020`` (``beamfind.sim.fluke45``) reads them; ``SIM_ASSUMPTIONS`` there says
which the bench has settled.
"""

from typing import Any, Literal, NamedTuple

from beamfind.transports.serial import LineFraming, LineSettings

Model = Literal["DMM4020", "8808A", "45"]
Jack = Literal["10A", "mA", "none"]
InputKind = Literal["volts_dc", "volts_ac", "amps_dc", "amps_ac", "ohms", "hz"]
JACKS: tuple[Jack, ...] = ("10A", "mA", "none")
INPUT_KINDS: tuple[InputKind, ...] = (
    "volts_dc",
    "volts_ac",
    "amps_dc",
    "amps_ac",
    "ohms",
    "hz",
)

# *IDN?'s third field for a sim given no serial: a placeholder.
SERIAL = "1234567"
# Maker, model and firmware, per model: the DMM4020's from the bench (run 1); the
# 8808A's form from its manual (p. 4-6) with the DMM4020's firmware; the Fluke 45's
# from its manual's example (F45 p. C-3).
IDENTITIES: dict[str, tuple[str, str, str]] = {
    "DMM4020": ("TEKTRONIX", "DMM4020", "2.5 D2.0"),
    "8808A": ("FLUKE", "8808A", "2.5 D2.0"),
    "45": ("FLUKE", "45", "1.0 D1.0"),
}
# The maker and model the DMM4020 answers with in its Fluke 45 emulation mode, with
# its own serial and firmware (run 2).
EMULATED = ("FLUKE", "45")
# The bench meter's RS-232 settings, read from its menu (2026-12-13).
BENCH_LINE_SETTINGS = LineSettings(
    baud=9600,
    data_bits=8,
    parity="none",
    stop_bits=1,
    flow_control="none",
    framing=LineFraming(),
)

# *ESR? bits (p. 4-14) and *STB? bits (pp. 4-14, 4-15).
OPC, QYE, DDE, EXE, CME, PON = 0x01, 0x04, 0x08, 0x10, 0x20, 0x80
MAV, ESB, MSS = 0x10, 0x20, 0x40
# MOD? bits (p. 4-21).
MIN, MAX, HOLD, DB, DBPOWER, REL, COMP = 0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40
MINMAX = MIN | MAX
FIXES_RANGE = REL | MINMAX  # modifiers that turn autoranging off


class Span(NamedTuple):
    """One range: its full scale, the power of ten its readings are written in, and
    the digits they show after the point."""

    full_scale: float
    exponent: int
    decimals: int


def _one_digit_fewer(table: dict[str, tuple[Span, ...]]) -> dict[str, tuple[Span, ...]]:
    return {
        function: tuple(
            span._replace(decimals=max(span.decimals - 1, 0)) for span in spans
        )
        for function, spans in table.items()
    }


# The DMM4020's ranges, from code 1, per function: the full scales of the range table
# (p. 4-22) and the digits at rate S of the resolution tables (pp. 1-16 to 1-19). M and
# F show one digit fewer. AC+DC takes its quantity's AC ranges (a guess), and the
# frequency ranges' digits are the sim's guess; the manual gives none.
_VOLTS_DC = (
    Span(0.2, -3, 3),
    Span(2.0, 0, 5),
    Span(20.0, 0, 4),
    Span(200.0, 0, 3),
    Span(1000.0, 0, 2),
)
_VOLTS_AC = (*_VOLTS_DC[:4], Span(750.0, 0, 2))
_AMPS_AC = (Span(0.02, -3, 4), Span(0.2, -3, 3), Span(2.0, 0, 5), Span(10.0, 0, 4))
_DMM_SLOW: dict[str, tuple[Span, ...]] = {
    "VDC": _VOLTS_DC,
    "VAC": _VOLTS_AC,
    "VACDC": _VOLTS_AC,
    "ADC": (Span(200e-6, -6, 3), Span(2e-3, -6, 2), *_AMPS_AC),
    "AAC": _AMPS_AC,
    "AACDC": _AMPS_AC,
    "OHMS": (
        Span(200.0, 0, 3),
        Span(2e3, 3, 5),
        Span(2e4, 3, 4),
        Span(2e5, 3, 3),
        Span(2e6, 6, 5),
        Span(2e7, 6, 4),
        Span(1e8, 6, 3),
    ),
    "FREQ": (Span(2e3, 0, 2), Span(2e4, 3, 4), Span(2e5, 3, 3), Span(1e6, 3, 3)),
}
DMM_SPANS: dict[str, dict[str, tuple[Span, ...]]] = {
    "S": _DMM_SLOW,
    "M": _one_digit_fewer(_DMM_SLOW),
    "F": _one_digit_fewer(_DMM_SLOW),
}
# The Fluke 45's ranges per rate (F45 pp. 3-6, 3-7, 5-25): some codes differ
# at S. F shows one digit fewer than M for voltage (F45 p. 3-6).
_F45_VOLTS_SLOW = (
    Span(0.1, -3, 3),
    Span(1.0, -3, 2),
    Span(10.0, 0, 4),
    Span(100.0, 0, 3),
    Span(1000.0, 0, 2),
)
_F45_VOLTS_MEDIUM = (
    Span(0.3, -3, 2),
    Span(3.0, 0, 4),
    Span(30.0, 0, 3),
    Span(300.0, 0, 2),
    Span(1000.0, 0, 1),
)
_F45_AMPS_SLOW = (Span(0.01, -3, 4), Span(0.1, -3, 3), Span(10.0, 0, 4))
_F45_AMPS_MEDIUM = (Span(0.03, -3, 3), Span(0.1, -3, 2), Span(10.0, 0, 3))
_F45_FREQ = (
    Span(1e3, 0, 2),
    Span(1e4, 3, 4),
    Span(1e5, 3, 3),
    Span(1e6, 3, 2),
    Span(1e7, 6, 4),
)
_F45_SLOW: dict[str, tuple[Span, ...]] = {
    "VDC": _F45_VOLTS_SLOW,
    "VAC": (*_F45_VOLTS_SLOW[:4], Span(750.0, 0, 2)),
    "VACDC": (*_F45_VOLTS_SLOW[:4], Span(750.0, 0, 2)),
    "ADC": _F45_AMPS_SLOW,
    "AAC": _F45_AMPS_SLOW,
    "AACDC": _F45_AMPS_SLOW,
    "OHMS": (
        Span(100.0, 0, 3),
        Span(1e3, 0, 2),
        Span(1e4, 3, 4),
        Span(1e5, 3, 3),
        Span(1e6, 3, 2),
        Span(1e7, 6, 4),
        Span(1e8, 6, 1),
    ),
    "FREQ": _F45_FREQ,
}
_F45_MEDIUM: dict[str, tuple[Span, ...]] = {
    "VDC": _F45_VOLTS_MEDIUM,
    "VAC": (*_F45_VOLTS_MEDIUM[:4], Span(750.0, 0, 1)),
    "VACDC": (*_F45_VOLTS_MEDIUM[:4], Span(750.0, 0, 1)),
    "ADC": _F45_AMPS_MEDIUM,
    "AAC": _F45_AMPS_MEDIUM,
    "AACDC": _F45_AMPS_MEDIUM,
    "OHMS": (
        Span(300.0, 0, 2),
        Span(3e3, 3, 4),
        Span(3e4, 3, 3),
        Span(3e5, 3, 2),
        Span(3e6, 6, 4),
        Span(3e7, 6, 3),
        Span(3e8, 6, 1),
    ),
    "FREQ": _F45_FREQ,
}
FLUKE45_SPANS: dict[str, dict[str, tuple[Span, ...]]] = {
    "S": _F45_SLOW,
    "M": _F45_MEDIUM,
    "F": _one_digit_fewer(_F45_MEDIUM),
}
# Continuity and diode run at one range, at rate F: their readings' digits (p. 1-20).
FIXED_SPANS = {"CONT": Span(200.0, 0, 2), "DIODE": Span(2.0, 0, 4)}
FIXED_RANGE = frozenset(FIXED_SPANS)
# The largest range of each function reads 10 % past its full scale, except in
# continuity and diode (p. 1-15). The Fluke 45's don't (a guess).
OVERRANGE = 1.1
# What a reading past its range reads: overload (run 3), its negative (a guess), and
# a Fluke 45's underload on its top ohms range (F45 pp. 3-7, A-7).
OVERLOAD, NEGATIVE_OVERLOAD, UNDERLOAD = "+1E+9", "-1E+9", "+1 E-9"
# Below these, the Fluke 45's top ohms range reads underload: 3.2 MΩ at S (A-7, where
# p. 3-7 gives 3.125 MΩ) and 20 MΩ at M and F.
FLUKE45_UNDERLOAD_OHMS = {"S": 3.2e6, "M": 20e6, "F": 20e6}

PRIMARIES = (*_DMM_SLOW, *sorted(FIXED_RANGE))
VOLTS = frozenset({"VDC", "VAC", "VACDC"})
CURRENTS = frozenset({"ADC", "AAC", "AACDC"})
# Each secondary, and the primaries it can join (p. A-2). AC+DC takes none (p. 4-18),
# and continuity and diode aren't in the table.
PAIRS: dict[str, frozenset[str]] = {
    "VDC": frozenset({"VDC", "VAC", "ADC", "AAC"}),
    "VAC": frozenset({"VDC", "VAC", "ADC", "AAC", "FREQ"}),
    "ADC": frozenset({"VDC", "VAC", "ADC", "AAC"}),
    "AAC": frozenset({"VDC", "VAC", "ADC", "AAC"}),
    "FREQ": frozenset({"VAC", "FREQ"}),
    "OHMS": frozenset({"OHMS"}),
}
# The inputs each function reads; AC+DC reads the root of the sum of the squares of
# its quantity's two.
INPUTS: dict[str, tuple[InputKind, ...]] = {
    "VDC": ("volts_dc",),
    "VAC": ("volts_ac",),
    "VACDC": ("volts_dc", "volts_ac"),
    "ADC": ("amps_dc",),
    "AAC": ("amps_ac",),
    "AACDC": ("amps_dc", "amps_ac"),
    "OHMS": ("ohms",),
    "FREQ": ("hz",),
    "CONT": ("ohms",),
    "DIODE": ("volts_dc",),
}
# Format 2's units: the bench's for the DMM4020 (run 1, run 3), with AAC+DC's the
# sim's guess; the Fluke 45 gives continuity VDC too (F45 p. 5-28).
UNITS = {
    "VDC": "VDC",
    "VAC": "VAC",
    "VACDC": "VACDC",
    "ADC": "ADC",
    "AAC": "AAC",
    "AACDC": "AACDC",
    "OHMS": "OHMS",
    "FREQ": "HZ",
    "CONT": "OHMS",
    "DIODE": "VDC",
}
FLUKE45_UNITS = {**UNITS, "CONT": "VDC"}

# The current jacks. Which part of the current path each DMM4020 current range uses
# (pp. 1-18, 1-19): "uA" for the 200 µA and 2 mA ranges' zero-burden amplifier, "mA"
# for the 20 mA and 200 mA ranges' 1 Ω shunt, behind a relay from the "uA" side, and
# "A" for the 10 A jack's 0.01 Ω shunt. With the lead in the 10 A jack, only the "A"
# ranges are accepted; otherwise only the others (p. 3-14; run 3).
SHUNTS: dict[str, tuple[str, ...]] = {
    "ADC": ("uA", "uA", "mA", "mA", "A", "A"),
    "AAC": ("mA", "mA", "A", "A"),
    "AACDC": ("mA", "mA", "A", "A"),
}
# The Fluke 45's input for each current range code: its 100 mA input for codes 1 and
# 2, its 10 A input for code 3 (F45 pp. 3-4, 5-25).
FLUKE45_INPUTS = ("mA", "mA", "A")

RATES = ("S", "M", "F")  # p. 4-22
TRIGGERS = range(1, 6)  # p. 4-24
SETTLING_TRIGGERS = frozenset({3, 5})  # the types with a settling delay (p. 4-9)
# What triggers a reading in each external type: the front panel's trigger key in
# types 2 and 3, a rising edge on the RS-232 connector's pin 9 in 4 and 5 (p. 3-16).
PANEL_TRIGGERS = frozenset({2, 3})
REAR_TRIGGERS = frozenset({4, 5})
FORMATS = range(1, 3)  # p. 4-25
PRINT_RATES = frozenset(  # p. 4-5
    {0, 1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000, 50000}
)
HOLD_THRESHOLDS = range(1, 5)  # p. 4-19
FLUKE45_HOLD_THRESHOLDS = range(1, 4)  # F45 p. 5-23
DB_REFS = range(1, 22)  # p. 4-19
AUDIO_DB_REFS = range(1, 5)  # 2, 4, 8 and 16 ohms: dB power needs one (p. 4-19, F45 p. 5-23)
REGISTER = range(256)  # *ESE and *SRE (pp. 4-16, 4-17)
SLOTS = range(1, 7)  # SAVE and CALL (p. 4-26)
# The commands a Fluke 45 doesn't have: 2-wire ohms only, print-only mode set at the
# panel, no setup slots and no MNMX (F45 pp. 5-3, 5-22 to 5-29).
FLUKE45_ABSENT = frozenset(
    {"PRINT", "SAVE", "CALL", "MNMX", "MNMXSET", "WIRE2", "WIRE4"}
)

# Timings, in seconds, from the bench (the slowest it showed where it varied) and the
# manual.
# After a function change: about 1.5 to 5.4 s, the slowest a DMM4020 in its Fluke 45
# mode with a new AC secondary, at least 5.45 s after the VDC (run 2).
FIRST_READING_S = 5.5
# After a rate change on its own: 0.2 to 0.4 s (runs 1, 3 and 4), and at least
# 1.05 s after RATE M in the Fluke 45 mode (run 2).
RATE_CHANGE_S = 1.1
MEAS_S = {"S": 0.46, "M": 0.1, "F": 0.06}  # a MEAS? at each rate (run 1)
MEAS_DUAL_S = 1.6  # a MEAS? with a secondary on (run 1)
FIRST_TRIGGER_S = 2.7  # the first *TRG after a trigger-type change (run 1)
SETTLED_TRIGGER_S = 0.46  # a *TRG with the settling delay on (run 1, type 3 at M)
RESET_S = 2.9  # a *RST to its prompt: 2.7 to 2.9 s (runs 1 and 2)
# The time between readings: at each rate (p. 4-10; F45 p. 5-26), in frequency
# (p. 4-4) and in continuity and diode, which run at F (p. 4-4).
READING_PERIOD_S = {"S": 0.4, "M": 0.05, "F": 0.01}
FLUKE45_READING_PERIOD_S = {"S": 0.4, "M": 0.2, "F": 0.05}
FREQ_PERIOD_S = 0.25
FIXED_RANGE_PERIOD_S = 0.01

# Setups. A *RST, and a power-up, put back the factory power-up configuration (pp.
# 3-26, 4-16; runs 1 and 2); format, PRINT, echo, the line settings and the dB
# reference stay.
RESET: dict[str, Any] = {
    "function": "VDC",
    "secondary": None,
    "autorange": True,
    "rate": "S",
    "trigger": 1,
    "modifiers": 0,
    "hold_threshold": 1,
    "compare_hi": 0.0,
    "compare_lo": 0.0,
    "minimum": 0.0,
    "maximum": 0.0,
    "rel_base": 0.0,
}
# What a slot holds: what the manual lists (p. 3-25), the line settings, echo, PRINT
# and format included, and the wire mode, which it doesn't list.
SLOT_FIELDS = (
    "function",
    "secondary",
    "range_code",
    "autorange",
    "rate",
    "modifiers",
    "hold_threshold",
    "minimum",
    "maximum",
    "rel_base",
    "compare_hi",
    "compare_lo",
    "trigger",
    "echo",
    "db_ref",
    "line_settings",
    "print_rate",
    "format",
    "wires",
)
# A Fluke 45's power-up setup as it leaves the factory (F45 p. 3-20): rate M, Touch
# Hold level 2 and a 600 Ω dB reference (code 16, F45 p. 5-23). Storing a setup at
# the panel keeps these fields of the present one (F45 p. 3-19).
FLUKE45_POWER_UP: dict[str, Any] = {
    **RESET,
    "range_code": 1,
    "rate": "M",
    "hold_threshold": 2,
    "db_ref": 16,
}
