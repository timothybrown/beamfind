"""The simulated DMM4020's tables: identities, register bits, range codes, the
secondary pairs and the values each setting takes.

Page numbers are the DMM4020 Users Manual's (077-0364-02), whose chapter 4 and
appendix A match the Fluke 8808A Users Manual's page for page. ``SimDMM4020``
(``beamfind.sim.fluke45``) reads them; ``SIM_ASSUMPTIONS`` there says which the bench
has settled.
"""

from typing import Literal

from beamfind.transports.serial import LineFraming, LineSettings

Model = Literal["DMM4020", "8808A", "45"]

# *IDN?'s third field for a sim given no serial: a placeholder.
SERIAL = "1234567"
# Maker, model and firmware, per model: the DMM4020's from the bench (run 1); the
# 8808A's form from its manual (p. 4-6) with the DMM4020's firmware; the Fluke 45's
# from its manual's example.
IDENTITIES: dict[str, tuple[str, str, str]] = {
    "DMM4020": ("TEKTRONIX", "DMM4020", "2.5 D2.0"),
    "8808A": ("FLUKE", "8808A", "2.5 D2.0"),
    "45": ("FLUKE", "45", "1.0 D1.0"),
}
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

# The full scale of each range code, from 1, per function (p. 4-22). AC+DC takes its
# quantity's AC codes (a guess). Continuity and diode run at range 1, fixed.
_VOLTS_DC = (0.2, 2.0, 20.0, 200.0, 1000.0)
_VOLTS_AC = (0.2, 2.0, 20.0, 200.0, 750.0)
_AMPS_AC = (0.02, 0.2, 2.0, 10.0)
RANGES: dict[str, tuple[float, ...]] = {
    "VDC": _VOLTS_DC,
    "VAC": _VOLTS_AC,
    "VACDC": _VOLTS_AC,
    "ADC": (200e-6, 2e-3, 0.02, 0.2, 2.0, 10.0),
    "AAC": _AMPS_AC,
    "AACDC": _AMPS_AC,
    "OHMS": (200.0, 2e3, 20e3, 200e3, 2e6, 20e6, 100e6),
    "FREQ": (2e3, 20e3, 200e3, 1e6),
}
FIXED_RANGE = frozenset({"CONT", "DIODE"})
PRIMARIES = (*RANGES, *sorted(FIXED_RANGE))
VOLTS = frozenset({"VDC", "VAC", "VACDC"})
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
RATES = ("S", "M", "F")  # p. 4-22
TRIGGERS = range(1, 6)  # p. 4-24
FORMATS = range(1, 3)  # p. 4-25
PRINT_RATES = frozenset(  # p. 4-5
    {0, 1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000, 50000}
)
HOLD_THRESHOLDS = range(1, 5)  # p. 4-19
DB_REFS = range(1, 22)  # p. 4-19
AUDIO_DB_REFS = range(1, 5)  # 2, 4, 8 and 16 ohms: dB power needs one (p. 4-19)
REGISTER = range(256)  # *ESE and *SRE (pp. 4-16, 4-17)
