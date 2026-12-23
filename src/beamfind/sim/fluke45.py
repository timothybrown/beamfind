"""The Tektronix DMM4020 meter, simulated, and the Fluke 8808A and Fluke 45 it shares
a command set with.

``SimDMM4020`` is the meter the meter tests run against, over RS-232 through
``SimSerialPort`` (``beamfind.sim.serial_port``). Its fidelity is a safety property,
so it follows the bench where the bench has spoken (the DMM4020 runs of 2026-12-13)
and the DMM4020 Users Manual (077-0364-02) elsewhere; page numbers below are that
manual's, whose chapter 4 and appendix A match the Fluke 8808A Users Manual's page
for page, and "F45" pages are the Fluke 45 Users Manual's. Its guesses are in
``SIM_ASSUMPTIONS``, each saying whether the bench has settled it. Where it has to
guess, it guesses the stricter way: it never accepts what the meter might refuse.
Its tables and timings are in ``beamfind.sim._fluke45_tables``.

``model`` picks the meter: a DMM4020, an 8808A (the same meter under Fluke's name) or
a Fluke 45, which has its own manual's tables.

What it models:
- **The link:** bytes arrive through ``receive_bytes`` and leave through ``output``,
  at the times the port gives. A line ends at CR, LF or CR LF, and a partial line
  waits, however long, for later bytes to complete it. Lines queue and run in order,
  case ignored. Each is answered with its reply, then a prompt line: ``=>``, ``?>``
  (a command error, ``*ESR?`` bit 5) or ``!>`` (an execution error, bit 4). With echo
  on, the line itself comes back first. A command that takes time (a reading, a
  trigger, a reset) holds its line, and the lines queued behind it, until it is done.
- **Ctrl-C** (0x03) answers ``=>`` at once, clears a partial line, drops queued lines
  and ends a command still waiting; ending a query that waits for a reading sets
  ``*ESR?`` bit 2.
- **Joined commands:** ``;`` runs each command in turn, and their replies come back
  on one line, joined by ``;``. After an error the rest of the line is dropped. When
  more than two queries run before any error, the line replies ``0`` and sets bit 2.
- **Status:** ``*ESR?`` (read and clear), ``*ESE``, ``*SRE``, ``*STB?`` (bit 4 while
  a reading is ready), ``*CLS``, ``*OPC`` and ``*OPC?``. Bit 7 is set in a new sim,
  as at power-up.
- **State** (``state``, a ``MeterState``): the primary and secondary functions with
  the secondary pairing rules, the range code and autorange, the rate, trigger type,
  format, modifiers and their values, the print rate, the wire mode, echo, the line
  settings, the serial, the status registers, the remote state, an open menu, the
  emulation mode and the current lead. A primary function command turns the
  secondary off and clears the modifiers. Continuity and diode run at a fixed range
  and rate F.
- **Readings:** ``VAL?``, ``MEAS?`` and their 1 and 2 forms read what ``set_input``
  puts on the inputs, in format 1 (a number) or 2 (a number and its unit), in the
  digits of the range in use. The bench showed ``+1E+9`` for overload. The sim
  also gives ``-1E+9`` for a negative overload, a guess. In trigger type 1 the
  meter reads continuously at its rate. A function change, a rate change or a
  ``RANGE`` that changes the range holds the next reading back; a ``VAL?`` that has
  to wait for it sets bit 2, and ``MEAS?`` waits for a fresh reading, which the
  display then shows. In types 2 to 5 a reading comes only with a trigger: ``*TRG``,
  the panel's trigger key or the rear trigger input. Autorange reports its top range
  until the first reading, then the lowest range that holds the value. ``PRINT``
  streams readings into the replies.
- **Reset and power:** ``*RST``, power cycles and the Fluke 45 emulation switch.
- **Remote and the panel:** ``REMS`` and ``LOCS``, the S keys and SHIFT, key turns
  and menus.
- **The current jacks:** the lead's jack decides which current ranges the DMM4020
  accepts, and each change the meter makes to the mA jack's current path is logged.
- **Setups:** ``SAVE`` and ``CALL``, slots 1 to 6.

Test hooks:
- ``set_input(kind, value)`` puts a value on an input: volts, amps, ohms or hertz.
- ``move_lead(jack)`` moves the current lead to the 10 A jack, the mA jack or out.
- ``turn(setting, value)`` turns a panel key; ``open_menu()`` and ``close_menu()``;
  ``press_s(n)``, ``press_shift()`` and ``press_trigger()``. In remote every key but
  SHIFT and the S keys raises ``PanelLocked``. ``rear_trigger()`` is an edge on the
  rear trigger input.
- ``power_cycle()``; ``emulation_switch()`` (the DMM4020's Fluke 45 mode).
- ``save_slot(n, **state)`` puts a slot saved at the panel in place, and a Fluke 45's
  ``store_power_up()`` stores the present setup as its power-up one.
- ``next_line("ignore")`` drops the next complete line unrun, with no answer, as an
  open panel menu does; ``next_line("garble")`` runs it and answers with bytes that
  aren't a reply (no prompt). Calls queue, one per line.
- ``mute(True)`` cuts the link: until ``mute(False)``, nothing crosses either way,
  Ctrl-C included, and what comes due meanwhile is lost. What was already sent
  still arrives.
- ``gone`` unplugs the cable (the port raises ENODEV); the meter keeps its state.
- Setting ``serial`` puts another meter of the same model on the cable: bit 7 is set,
  as at its power-up, and the first meter's partial line goes with it.
- ``set_extra_serial_digit(digit)`` appends a digit to the DMM4020's native identity.

The log (``log``) holds a ``SimEvent`` for each line received, each prompt sent,
each Ctrl-C, each power cycle, each change to ``state``, field by field, and each
change the meter makes to the mA jack's current path, with its origin: the
``server`` (the link), the ``panel``, the ``power``, the current ``lead``, or the
``meter`` itself, for autorange following the signal.
"""

import bisect
import dataclasses
import itertools
import math
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Container, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from beamfind.sim._fluke45_tables import (
    AUDIO_DB_REFS,
    BENCH_LINE_SETTINGS,
    CME,
    COMP,
    CURRENTS,
    DB,
    DB_REFS,
    DBPOWER,
    DDE,
    DMM_SPANS,
    EMULATED,
    ESB,
    EXE,
    FIRST_READING_S,
    FIRST_TRIGGER_S,
    FIXED_RANGE,
    FIXED_RANGE_PERIOD_S,
    FIXED_SPANS,
    FIXES_RANGE,
    FLUKE45_ABSENT,
    FLUKE45_HOLD_THRESHOLDS,
    FLUKE45_INPUTS,
    FLUKE45_POWER_UP,
    FLUKE45_READING_PERIOD_S,
    FLUKE45_SPANS,
    FLUKE45_UNDERLOAD_OHMS,
    FLUKE45_UNITS,
    FORMATS,
    FREQ_PERIOD_S,
    HOLD,
    HOLD_THRESHOLDS,
    IDENTITIES,
    INPUT_KINDS,
    INPUTS,
    JACKS,
    MAV,
    MAX,
    MEAS_DUAL_S,
    MEAS_S,
    MIN,
    MINMAX,
    MSS,
    NEGATIVE_OVERLOAD,
    OPC,
    OVERLOAD,
    OVERRANGE,
    PAIRS,
    PANEL_TRIGGERS,
    PON,
    PRIMARIES,
    PRINT_RATES,
    QYE,
    RATE_CHANGE_S,
    RATES,
    READING_PERIOD_S,
    REAR_TRIGGERS,
    REGISTER,
    REL,
    RESET,
    RESET_S,
    SERIAL,
    SETTLED_TRIGGER_S,
    SETTLING_TRIGGERS,
    SHUNTS,
    SLOT_FIELDS,
    SLOTS,
    TRIGGERS,
    UNDERLOAD,
    UNITS,
    VOLTS,
    InputKind,
    Jack,
    Model,
    Span,
)
from beamfind.transports.serial import LineSettings

Origin = Literal["server", "panel", "power", "lead", "meter"]
NextLine = Literal["ignore", "garble"]
Displays = Literal["both", "primary", "secondary"]

READY, COMMAND_ERROR, EXECUTION_ERROR = "=>", "?>", "!>"
CTRL_C, CR, LF = 0x03, 0x0D, 0x0A
END = b"\r\n"
MAX_LINE_BYTES = 120  # the longest line the bench sent, which ran (run 1)
MAX_QUERIES = 2  # the most queries one line answers (run 1; the limit is a guess)
GARBLED = b"?#!" + END
SENTINELS = frozenset({OVERLOAD, NEGATIVE_OVERLOAD, UNDERLOAD})

_WHOLE = re.compile(r"[+-]?\d+")
_REAL = re.compile(r"[+-]?(\d+\.?\d*|\.\d+)(E[+-]?\d+)?")

SIM_ASSUMPTIONS: list[str] = [
    (
        "Line framing: CR, LF and CR LF each end a line, and lower case is"
        " accepted. A partial line waited two seconds for its terminator, and the"
        " later bytes completed it (*ID, then N?, ran as *IDN?). Lines sent together"
        " queue and run in order, though the manual says a second string is"
        " discarded (p. 4-9). An empty line gets =>, and every line the meter sends"
        " ends in CR LF. Settled on the bench (2026-12-13 runs 1 and 2)."
    ),
    (
        "Parsing: the sim strips spaces around each command (trailing spaces worked"
        " on the bench) and treats an empty command between semicolons as an empty"
        " line. Other control bytes are part of the line, which then isn't"
        " understood: backspace too, though the manual has it delete a character"
        " (p. 4-6). A command given an argument it doesn't take is a command error"
        " (?>); a missing, malformed or out-of-range argument is an execution error"
        " (!>), as RATE X, RANGE 9 and *SRE 300 were on the bench. Whole-number"
        " settings take only whole numbers. Not yet settled on the bench."
    ),
    (
        "Line length: a line of up to 120 bytes runs: the bench sent 120 bytes, and"
        " lines of 50 to 71, with no error, though the manual gives a 50-byte input"
        " buffer (p. 4-7). A longer line is discarded with *ESR? bit 3 and !>, as the"
        " manual treats a full input buffer: the sim's guess. Not yet settled on the"
        " bench."
    ),
    (
        "Ctrl-C: the byte 0x03 answers => at once. It clears a partial line and drops"
        " the lines queued behind it: a *TRG sent while a MEAS? waited never answered."
        " It ended that MEAS?, which never answered either. *IDN? answered as usual"
        " after it, and Ctrl-C then CR LF gives two prompts. Settled on the bench"
        " (2026-12-13 run 1)."
    ),
    (
        "Joined commands: ; runs each command in turn, and their replies come back"
        " on one line joined by ; (*IDN?;SERIAL?, and VDC;*OPC?;VAL?). A query"
        " before an error still answers, its reply before the ?> (*IDN?;FOO); after"
        " an error the rest of the line is dropped (FOO;*IDN? gave only ?>). A comma"
        " is no separator. Settled on the bench (2026-12-13 run 1)."
    ),
    (
        "Link guesses: the sim keeps a partial line however long it waits, where the"
        " bench saw two seconds. A Ctrl-C changes no setting, though the bench read"
        " none after one before setting it again. A set before an error on its line"
        " still takes effect, as a query before one still answers. A Ctrl-C ends any"
        " command still waiting (a VAL?, *TRG or *RST as well as a MEAS?), and a *RST"
        " it ends has already reset the meter. Ending a query that waits for a reading"
        " sets *ESR? bit 2: run 1's *ESR? after the Ctrl-C that ended a MEAS? had bit"
        " 2, but VAL?s that waited before it could have set it. Not yet settled on the"
        " bench."
    ),
    (
        "Query count: two queries in a line are answered (*IDN?;SERIAL? and"
        " VDC;*OPC?;VAL?), and a line of nine *IDN? replied 0 with => and set *ESR?"
        " bit 2 (2026-12-13 runs 1 and 2). The sim does the same whenever more than"
        " two of a line's queries run, the stricter guess. Queries after an error"
        " don't run, so they don't count, and the line's commands still run in turn."
        " The bench didn't look for the threshold between two and nine. Not yet"
        " settled on the bench."
    ),
    (
        "Prompts: => when a line ran; ?> with *ESR? bit 5 for an unknown command or"
        " query, or a byte the meter can't parse; !> with bit 4 for a bad argument,"
        " a range code the function lacks, FUNC2? or RANGE2? with no secondary,"
        " *SRE 300 or a secondary that can't pair. *ESR? reads and clears, and *OPC?"
        " answers 1 as soon as it is parsed. Settled on the bench (2026-12-13 runs 1"
        " and 3)."
    ),
    (
        "Status byte: *STB? read 16, bit 4, at some times and 0 at others, with *ESE"
        " and *SRE at 0 (2026-12-13 runs 1 and 2). It read 0 within a few seconds of"
        " *RST or a rate change, before the first reading came, so the sim sets bit 4"
        " while a reading is ready, though the manual gives bit 4 to a waiting reply"
        " (p. 4-14). Bits 5 and 6 and the registers behind them follow the manual"
        " (pp. 4-14 to 4-17): *ESE and *SRE take 0 to 255, *SRE drops bit 6, *CLS"
        " clears *ESR?, and *OPC sets its bit 0. Not yet settled on the bench."
    ),
    (
        "Power-on bit: *ESR? bit 7 is set at power-up and stays set until read: the"
        " bench's meter still had it at the start of run 1, and again after a power"
        " cycle in run 2. So a new sim starts with it, and a test that puts another"
        " meter on the cable (a new serial) sets it. Settled on the bench (2026-12-13"
        " runs 1 and 2)."
    ),
    (
        "DMM4020 identity: *IDN? answers TEKTRONIX, DMM4020, its serial and 2.5 D2.0,"
        " with a comma and a space between fields, and SERIAL? the serial alone."
        " Settled on the bench (2026-12-13 run 1)."
    ),
    (
        "Extra serial digit: the DMM4020 sometimes appended a changing eighth digit"
        " to the seven digits in its native *IDN? serial field (p. 4-16). A power"
        " cycle or a switch into or out of Fluke 45 mode cleared it. Settled on the"
        " bench (2026-12-20). The trigger and whether it happens in Fluke 45 mode"
        " are unknown. Only a test sets the digit. SERIAL? keeps the label serial"
        " in the sim, a guess."
    ),
    (
        "Other identities: an 8808A answers FLUKE, 8808A, <serial>, 2.5 D2.0, its"
        " manual's form (p. 4-6) with the DMM4020's firmware, and a Fluke 45 answers"
        " FLUKE, 45, <serial>, 1.0 D1.0, its manual's example (p. C-3). Neither model has"
        " been on the bench. Not yet settled on the bench."
    ),
    (
        "A new sim: it starts as the bench's meter was found, in DC volts with"
        " autorange, rate S, trigger type 1, format 2, PRINT 0, no secondary, no"
        " modifiers, Touch Hold level 1, dB reference 1, relative base 0, *ESE 0 and"
        " *SRE 0, at 9600 baud, 8-N-1, with no flow control and echo off. Settled on"
        " the bench (2026-12-13 run 1)."
    ),
    (
        "Secondary pairs: a secondary pairs only with the primaries the manual's"
        " table of combinations allows (p. A-2), and AC+DC takes none (p. 4-18). The"
        " bench confirmed VAC on VDC, FREQ on VAC, VAC on FREQ, OHMS on OHMS and ADC"
        " on VDC, and refused FREQ on VDC, VDC on OHMS, VAC in continuity and VDC in"
        " diode (2026-12-13 runs 1 and 3; ADC on VDC on 2026-12-09 too). The other"
        " pairs follow the table, untried. Not yet settled on the bench."
    ),
    (
        "Secondary range: RANGE2? gives the primary's range when both displays show"
        " the same function (p. 3-6). Otherwise the secondary autoranges as the"
        " primary does: its top range until the first reading, then the lowest that"
        " holds its value, within the ranges the current jack allows. Just after"
        " selection a VAC secondary read 5 and a FREQ secondary 4 (2026-12-13 run"
        " 1), and an ADC secondary read 6 on 2026-12-09; seconds later an ADC"
        " secondary in the 10 A jack read 5, the 2 A range (run 3), and the reading"
        " of 0.9771 A on 2026-12-09 showed the 2 A range's digits. Not yet settled on"
        " the bench."
    ),
    (
        "Primary change: with a DC volts primary and a DC current secondary, ADC as"
        " the primary turned the secondary off: VAL? then gave one value where it"
        " had given two. Settled on the bench (2026-12-13 run 3)."
    ),
    (
        "Primary change guesses: every primary function command turns the"
        " secondary off, as a function key does at the panel (p. 3-9): the stricter"
        " guess beyond the one case the bench tried. It clears every modifier, as a"
        " function key does once one is on (p. 3-18). It keeps the ranging mode and"
        " range code (VDC to VAC kept manual range 5 in run 2, in the Fluke 45"
        " mode), and takes the new function's top range where that code doesn't"
        " exist or the current jack refuses it. Not yet settled on the bench."
    ),
    (
        "Continuity and diode: both read RANGE1? 1, AUTO? 0 and RATE? F. In"
        " continuity AUTO, RANGE 2 and a VAC secondary were refused with !>, and in"
        " diode a VDC secondary was. Settled on the bench (2026-12-13 run 3)."
    ),
    (
        "Continuity and diode guesses: the sim refuses AUTO, RANGE and every"
        " secondary in both, and RATE, FIXED and every command that enters a"
        " modifier, the stricter guesses. Leaving either brings back the rate, range"
        " and ranging mode set before: the bench read rate S before diode and after"
        " it, which can't tell a restored rate from a reset one. Not yet settled on"
        " the bench."
    ),
    (
        "Range codes: RANGE takes the codes of the manual's range table (p. 4-22): 1"
        " to 5 in volts, 1 to 7 in ohms, 1 to 6 in DC current, and 1 to 4 in AC"
        " current and frequency, with AC+DC taking its quantity's AC codes (a"
        " guess); in current, only those the current jack allows. RANGE fixes the"
        " range (RANGE 1, then AUTO? read 0 in run 3), FIXED keeps the present one,"
        " and AUTO autoranges again. While REL or MIN MAX is on, AUTO is refused (p."
        " 4-21), and so is RANGE (a guess). RATE takes S, M or F in either case (p."
        " 4-22), TRIGGER 1 to 5 (p. 4-24), FORMAT 1 or 2 (p. 4-25) and PRINT the"
        " print rates of p. 4-5. Not yet settled on the bench."
    ),
    (
        "Wire mode: WIRE2 and WIRE4 work in ohms, FUNC1? reads OHMS in either, so"
        " the wire mode can't be read back, and the next VAL? answered at once"
        " (2026-12-13 run 3). The sim refuses them outside ohms (p. 4-18) and starts"
        " in 2-wire. Not yet settled on the bench."
    ),
    (
        "Modifiers: the commands and their MOD? bits follow the manual (pp. 4-19 to"
        " 4-21 and 4-24). REL, RELSET, MIN, MAX, MNMX and their set forms fix the"
        " range in use. dB and dB power need a volts function, and dB power a"
        " reference of 2, 4, 8 or 16 ohms. COMP turns Touch Hold on, and COMPCLR"
        " turns both off. HOLDTHRESH takes 1 to 4 and DBREF 1 to 21. The sim treats"
        " MIN, MAX and MNMX as one modifier, which MOD? shows as 1, 2 or 3. It"
        " refuses values beyond the function's top range. Both are guesses."
        " The bench read only MOD? 0, HOLDTHRESH? 1 and DBREF? 1. Not yet settled"
        " on the bench."
    ),
    (
        "DBCLR: clearing dB also clears dB power, REL and MIN/MAX (p. 4-19)."
        " What happens to the range afterwards is the sim's stricter guess. It"
        " restores autorange if REL or MIN/MAX held the range fixed, so the"
        " range can change with the signal. Not yet settled on the bench."
    ),
    (
        "RELCLR and MMCLR: clearing the last modifier that fixed the range restores"
        " autorange in the sim, including on a function change. The manual describes"
        " a return to the previous ranging mode (pp. 4-20, 4-21). The sim makes the"
        " stricter guess that the range can change again even if it was fixed before."
        " Not yet settled on the bench."
    ),
    (
        "Relative base: RELSET? answers the base even with REL off, where the manual"
        " says it is refused (p. 4-21): the bench read +0.000E-3 and +0.E+0 with"
        " MOD? 0 (2026-12-13 run 1), its digits varying with the meter's state. The"
        " sim writes the base in its own engineering form, +0.E+0 for zero. Not yet"
        " settled on the bench."
    ),
    (
        "Compare: COMP? is refused (!>) with compare off, and COMPHI? and COMPLO?"
        " aren't queries (?>), as on the bench (2026-12-13 run 1). With compare on,"
        " the sim answers - until a reading completes, for the manual's dash (p."
        " 4-24), then HI, LO or PASS for the latest reading against the limits,"
        " which start at 0 (p. 3-25). Not yet settled on the bench."
    ),
    (
        "Echo: with echo on, the sim repeats each complete line as received, ended"
        " with CR LF, before its reply. A Ctrl-C isn't repeated, nor is a line the"
        " meter drops. The bench has run with echo off only, when the meter sent"
        " prompts and repeated nothing. Not yet settled on the bench."
    ),
    (
        "Line settings: a byte crosses only if the port's baud, data bits, parity,"
        " stop bits and flow control match the meter's when it is sent: a byte the"
        " meter sent at other settings never arrives, even once they match again, and"
        " one written at other settings never reaches it. Real mismatched settings"
        " garble bytes rather than lose them; the transport finds no answer to its"
        " Ctrl-C either way. Not yet settled on the bench."
    ),
    (
        "Readings: the first reading after a function change came from about 1.5 s"
        " later (AC current) to at least 5.45 s (DC volts with a new AC secondary, in"
        " the Fluke 45 mode, run 2): DC current 2.5 s, AC volts 2.6 s, DC volts 2.8 s,"
        " frequency 3.3 s, ohms 4.4 to 4.8 s, AC+DC volts 5.0 s, continuity and diode"
        " 0.9 s. After VDC, AUTO and RATE S together it came 3.4 s later; after a rate"
        " change on its own, 0.2 to 0.4 s later, and once at least 1.05 s after RATE M"
        " (run 2). A VAL? that had to wait for it set *ESR? bit 2 and gave a good"
        " value; an immediate VAL? or a MEAS? didn't (run 3). MEAS? took 0.46, 0.1 and"
        " 0.06 s at S, M and F, and 1.6 s with a secondary on. CLR2, FORMAT, WIRE2,"
        " WIRE4 and AUTO held no reading back; a RANGE that changed the range in use"
        " held the next one back about a reading's time, 0.4 s at S (runs 3 and 4)."
        " Settled on the bench (2026-12-13 runs 1, 2, 3 and 4)."
    ),
    (
        "Reading guesses: the sim holds the first reading back 5.5 s, the slowest the"
        " bench showed, after every function command (the same function too), a"
        " secondary, a *RST (from its prompt), a power-up, a recall and the emulation"
        " switch; and 1.1 s after every RATE, the slowest the bench showed for a rate"
        " change on its own. A RATE that comes with a function change waits as the"
        " function change does: run 1's 3.4 s came after VDC, AUTO and RATE S together."
        " A RANGE that changes the range in use holds the next reading back a MEAS?"
        " time, and a VAL? that waits for it sets bit 2 too, as one waiting after a"
        " function change did in run 3; run 3's later *ESR? had bit 2, but doesn't pin"
        " it to that wait. MEAS? takes its time even when the next reading is nearer,"
        " 1.6 s with a secondary on at any rate, and its reading stays on the display"
        " until the next. Readings come at the manual's rates: 2.5, 20 and 100 a second"
        " (p. 4-10), 4 a second in frequency and 100 in continuity and diode (p. 4-4),"
        " and a Fluke 45's 2.5, 5 and 20 (its manual, p. 5-26). Autorange reports its"
        " top range until the first reading (VAC read 5 just after selection in run 1,"
        " and AC current in the 10 A jack 4 in run 3), then the lowest range that holds"
        " the value. Readings ignore the modifiers, and REL and MIN MAX refuse a"
        " present reading of overload. VAC and AC current read the size of their input,"
        " AC+DC the root of the sum of the squares of its two, and diode the DC volts"
        " input. Not yet settled on the bench."
    ),
    (
        "Reading format: format 1 gives the number alone, and format 2 adds a space"
        " and the unit: VDC, VAC, VACDC, ADC, AAC, HZ or OHMS, with OHMS in"
        " continuity and VDC in diode. With a secondary on, VAL? and MEAS? give both,"
        " joined by a comma alone. A reading shows its range's digits, in that"
        " range's power of ten: +0.99762E+0 on the 2 V range at S and +0.9976E+0 at"
        " F, -0.003E-3 on 200 mV at S and +0.00E-3 at M, +1.00092E+3 ohms at S,"
        " -0.029E-6 on the 200 µA range, +0.13E+0 in continuity and +0.2034E+0 in"
        " diode. The bench saw +1E+9 and the unit on overload. Settled on the bench"
        " (2026-12-13 runs 1, 3 and 4)."
    ),
    (
        "Reading format guesses: the digits of the ranges the bench didn't show"
        " follow the manual's resolution tables (pp. 1-16 to 1-20), one digit fewer"
        " at M and F than at S; the frequency ranges' are the sim's guess, matching"
        " the +0.0E+0 HZ the bench read at M. The top range of each function reads"
        " to 10 % past its full scale (p. 1-15), the others to just under it. AC+DC"
        " current's unit is AACDC, as AC+DC volts' is VACDC. Not yet settled on the"
        " bench."
    ),
    (
        "Negative overload: the bench saw only +1E+9. The manual gives a signed"
        " 1.0E+9 (p. 4-9). The sim makes the stricter guess that a negative input"
        " beyond the range reads -1E+9, so readers must recognize both signs."
        " Not yet settled on the bench."
    ),
    (
        "Triggers: in trigger types 2 and 3, VAL? gave the last reading at once, and"
        " *TRG then VAL? a new one. The first *TRG after switching to type 2 took 2.7"
        " s, about 2.8 s after the VDC sent just before it; in type 3, with its"
        " settling delay, a *TRG took 0.46 s at rate M. A MEAS? in type 2 waited with"
        " no trigger, and a *TRG sent meanwhile didn't end it. Settled on the bench"
        " (2026-12-13 run 1)."
    ),
    (
        "Trigger guesses: the first trigger after any change of trigger type takes 2.7"
        " s (the first in type 3, after type 2, took 0.46 s); later ones take a MEAS?"
        " time, or 0.46 s with the settling delay (types 3 and 5). A trigger's reading"
        " also waits for the first reading after a change, so run 1's *TRG, sent just"
        " after VDC, takes 5.5 s from the VDC in the sim where the bench's came 2.8 s"
        " after it: the sim holds every first reading back the slowest figure of any"
        " function. *TRG in type 1 is refused (!>). In types 2 to 5 a MEAS? waits for a"
        " trigger. A *TRG can't give one, since it queues behind it; the panel's"
        " trigger key can in types 2 and 3, and a rising edge on pin 9 in types 4 and 5"
        " (p. 3-16), and neither does anything otherwise. A DMM4020 in REMS ignores the"
        " key, as it ignored the other keys there, and a Fluke 45 doesn't (its manual,"
        " p. 5-29). In those types a function, rate or range change blanks the display"
        " until a trigger, so a VAL? then waits too. Back in type 1, the last triggered"
        " reading stays until the next one a reading's time later. Not yet settled on"
        " the bench."
    ),
    (
        "PRINT stream: PRINT 1 streamed every reading, in format 1 or 2, and its"
        " lines came mixed into the replies (FUNC1? came back as a reading line, then"
        " VDC). It survived *RST and a power cycle, and PRINT 0 stopped it. Settled"
        " on the bench (2026-12-13 runs 1 and 2)."
    ),
    (
        "PRINT guesses: PRINT n streams every n-th reading (p. 4-4), and in trigger"
        " types 2 to 5 every n-th triggered one. After *RST the stream starts again"
        " with the first reading, 5.5 s after its prompt, where the bench's came 3 to"
        " 3.6 s after it. Not yet settled on the bench."
    ),
    (
        "Reset: *RST took 2.7 to 2.9 s to its prompt. From AC volts, rate F and"
        " trigger type 2 it landed on DC volts, autorange, rate S and trigger type"
        " 1, with no secondary and MOD? 0, as before it. It kept format and PRINT,"
        " and set *ESR? bit 7 beside the bits already set. *STB? read 0 just after"
        " it. Settled on the bench (2026-12-13 runs 1 and 2)."
    ),
    (
        "Reset guesses: *RST takes 2.9 s, turns a secondary off and clears the"
        " modifiers (the bench never had one on before it), and puts back the rest"
        " of the factory power-up configuration (pp. 3-26, 4-16): Touch Hold level"
        " 1, and the compare limits, the MIN MAX values and the relative base at 0."
        " It keeps"
        " *ESE, *SRE, the remote state, the dB reference, the wire mode, echo and the"
        " line settings. Not yet settled on the bench."
    ),
    (
        "Fluke 45 reset: a Fluke 45's *RST loads its stored power-up setup, as its"
        " power-up does, and leaves the status registers as they were, so it sets no"
        " bit 7 (the Fluke 45 manual, pp. 3-19, 5-20). Not yet settled on the"
        " bench."
    ),
    (
        "Power cycle: after a power cycle the meter read DC volts, autorange, rate"
        " S, trigger type 1, Touch Hold level 1, MOD? 0 and format 2, PRINT 1 still"
        " streamed, and *ESR? had bit 7 set; it sent nothing at power-off or"
        " power-on. Settled on the bench (2026-12-13 run 2)."
    ),
    (
        "Power cycle guesses: a power cycle leaves the meter local, out of REMS. It"
        " clears *ESE, *SRE and the rest of *ESR?, closes a menu, drops a partial"
        " line, the queued lines and a command still waiting, and puts back the"
        " factory power-up configuration (p. 3-26) as *RST does, whatever was set"
        " before. It keeps format, as it keeps PRINT, and the slots, the emulation"
        " mode, the dB reference and the wire mode. A Fluke 45 loads"
        " its stored power-up setup and keeps its print-only rate, echo and line"
        " settings (its manual, p. 3-19). Not yet settled on the bench."
    ),
    (
        "Remote: no command entered remote by itself, and setters worked in local."
        " After REMS every key was ignored but SHIFT and the S keys: S1 showed the"
        " key icon with the panel still locked, and SHIFT then returned it to local."
        " Taking the panel back left *ESR? at 0 and the state unchanged. Settled on"
        " the bench (2026-12-13 run 2)."
    ),
    (
        "Remote guesses: every S key in REMS shows the key icon as S1 did, and also"
        " recalls its slot, the stricter guess; the bench didn't look. SHIFT alone in"
        " REMS does nothing, and only SHIFT after an S key returns to local. On a Fluke"
        " 45, which has no S keys, SHIFT alone returns to local (its manual, p. 5-29)."
        " In local an S key recalls its slot (p. 3-25). A key turn does what the"
        " matching command does, and the panel can't set what that command would"
        " refuse. In REMS the sim refuses every key turn, menu and the emulation"
        " switch. It has no shift layer: SHIFT then an S key doesn't save. A line that"
        " arrives while a menu is open is dropped as it arrives, even if the meter is"
        " busy and would come to it after the menu closes; one queued before the menu"
        " opened is dropped too if its turn comes while the menu is open, the stricter"
        " guess. Not yet settled on the bench."
    ),
    (
        "Panel menu: while a panel menu was open, command lines were dropped: no"
        " reply, no prompt, no error bit, and nothing ran when it closed. Ctrl-C"
        " still answered =>. Settled on the bench (2026-12-13 run 2)."
    ),
    (
        "Emulation switch: switching the DMM4020 to its Fluke 45 emulation mode at"
        " the panel made *IDN? answer FLUKE, 45, <serial>, 2.5 D2.0, with the same"
        " serial and firmware. Afterwards it read DC volts on manual range 5 with"
        " autorange off, no secondary, rate S, trigger type 1 and format 2, with"
        " *ESR? bit 7 set, in either direction. The commands answered as before, and"
        " *RST in either mode landed on autorange. Settled on the bench (2026-12-13"
        " run 2)."
    ),
    (
        "Emulated DC current at S: in Fluke 45 mode the DMM4020 offered only codes"
        " 1 and 2 on the mA jack (0.1 and 1 µA per count) and only 3 and 4 on the"
        " 10 A jack (10 and 100 µA per count). Settled on the bench (2026-12-20)."
    ),
    (
        "Emulation guesses: the switch otherwise resets the meter as *RST does and"
        " holds the first reading back 5.5 s. An 8808A switches the same way; a Fluke"
        " 45 has no switch. It can't be made in REMS. For DC current the sim assumes"
        " the full scales, shunts and autoranging of native AC current. At M and F"
        " it keeps the jack restrictions seen at S and shows one digit fewer."
        " AC current keeps its native ranges at all rates. Not yet settled on the"
        " bench."
    ),
    (
        "Current jacks: in DC current with the lead in the 10 A jack, RANGE 5 and 6"
        " were accepted, RANGE 1 and 4 refused, and autorange read range 5; with the"
        " lead in the mA jack, RANGE 5 and 6 were refused and RANGE 1 accepted; with"
        " neither jack used, RANGE 6 was refused and RANGE 1 accepted. In AC current"
        " with the lead in the 10 A jack, RANGE 3 was accepted and RANGE 1 refused,"
        " and autorange read 4 just after selection; in the mA jack RANGE 3 and 4"
        " were refused, and autorange read 2. A refused range changed nothing. An ADC"
        " secondary read RANGE2? 5 in the 10 A jack. Settled on the bench"
        " (2026-12-13 run 3)."
    ),
    (
        "Current jack guesses: in the 10 A jack the sim accepts DC codes 5 and 6 and"
        " AC codes 3 and 4, and otherwise DC codes 1 to 4 and AC codes 1 and 2, as"
        " the manual has it (p. 3-14), each code the bench didn't try included; AC+DC"
        " current follows AC. Autorange picks the lowest of those ranges that holds"
        " the value, so 2 A (DC 5, AC 3) at small currents in the 10 A jack, and the"
        " secondary display keeps to the same ranges. Moving the lead leaves a fixed"
        " range as it is, and readings follow the inputs whatever the jack. For the"
        " range of a held reading after the lead moves, the sim guesses by reading"
        " the held sample again through the jack in use now. A new sim"
        " has no lead in either jack. Not yet settled on the bench."
    ),
    (
        "mA path: the mA jack's current path is closed only while a display is in a"
        " current function: leaving the last one with the lead in the mA jack opens"
        " it, and entering one closes it again, each logged as a current_path event:"
        " the stricter guess. Not yet settled on the bench."
    ),
    (
        "mA relay: the DMM4020's 200 µA and 2 mA ranges use a zero-burden amplifier"
        " and its 20 mA and 200 mA ranges a 1 Ω shunt (p. 1-18), with a relay between"
        " them. The user's scope showed the circuit open for about 4 ms when the range"
        " crossed it (2026-12-13, 1 mA into 10 Ω). The sim logs a current_path break"
        " for every change of the primary's range or function, with the lead in the mA"
        " jack, that moves it across the relay or to or from the 10 A shunt: every"
        " crossing, the stricter guess. That includes autorange's own, as the signal"
        " moves or when the first reading comes, logged as the meter's. It follows the"
        " primary display's range only. Not yet settled on the bench."
    ),
    (
        "Save and recall: SAVE 6, then CALL 6 after a change to AC volts, rate F and"
        " format 1, put back DC volts, rate S, autorange and format 2, with the link"
        " in step. Settled on the bench (2026-12-13 run 3)."
    ),
    (
        "Recall guesses: a slot holds what the manual lists (p. 3-25), the line"
        " settings, echo, PRINT and format included, and the wire mode, which it"
        " doesn't list; CALL or an S key puts all of it back, so a slot saved at other"
        " line settings cuts the link, the reply to the CALL included: the stricter"
        " guess. A recall holds the first reading back 5.5 s, as a function change"
        " does. The slots start empty, and recalling an empty one changes nothing. Not"
        " yet settled on the bench."
    ),
    (
        "Fluke 45 tables: some range codes differ at rate S and current uses"
        " codes 1 to 3 (p. 5-25). HOLDTHRESH takes 1 to 3 (p. 5-23). The command"
        " tables omit WIRE2, WIRE4, PRINT, SAVE, CALL, MNMX and MNMXSET (pp. 5-22"
        " to 5-29). The sim has no S keys or emulation switch. It assumes a rate"
        " change keeps the code and either jack accepts every current range."
        " Autorange searches both inputs when the mA signal disappears and settles"
        " on mA if neither has a signal (p. 2-5). The sim uses 10 A only with a"
        " signal there and models a search with a silent mA lead. It logs a break"
        " in the current path when a search starts or ends. Its"
        " top ohms range reads underload, +1 E-9, below 3.2 MΩ at S (p. A-7, where p."
        " 3-7 gives 3.125 MΩ) and 20 MΩ at M and F (p. 3-7), and no range reads past"
        " its full scale. A new one starts in its factory power-up setup (p. 3-20): DC"
        " volts, autorange, rate M, Touch Hold level 2 and a 600 Ω dB reference. No"
        " Fluke 45 has been on the bench. Not yet settled on the bench."
    ),
]


@dataclass
class MeterState:
    """Everything the meter holds that a command, the panel or the power changes, and
    where the current lead is."""

    function: str = "VDC"
    secondary: str | None = None
    range_code: int = 1  # the fixed range; FIXED takes autorange's while autoranging
    autorange: bool = True
    rate: str = "S"  # continuity and diode report F over it
    trigger: int = 1
    format: int = 2
    modifiers: int = 0  # MOD?'s bits
    rel_base: float = 0.0
    minimum: float = 0.0
    maximum: float = 0.0
    hold_threshold: int = 1
    db_ref: int = 1
    compare_hi: float = 0.0
    compare_lo: float = 0.0
    wires: int = 2
    print_rate: int = 0
    echo: bool = False
    line_settings: LineSettings = BENCH_LINE_SETTINGS
    serial: str = SERIAL
    extra_serial_digit: str = ""
    esr: int = PON
    ese: int = 0
    sre: int = 0
    remote: str = "local"  # "remote" after REMS; "key" once an S key shows its icon
    menu: bool = False  # a panel menu is open
    emulating: bool = False  # the DMM4020 in its Fluke 45 emulation mode
    lead: str = "none"  # the current lead's jack: "10A", "mA" or "none"


@dataclass(frozen=True)
class SimEvent:
    """One event, at ``t`` on the sim's clock.

    ``kind`` is ``"line"`` (a command line received: ``text``, ``fault`` if a
    ``next_line`` hook took it, ``menu`` if an open menu dropped it), ``"prompt"``
    (``prompt``, and the ``reply`` before it or None), ``"garbled"`` (``data``, sent
    instead of a prompt), ``"clear"`` (a Ctrl-C: the ``partial`` line cleared, the
    queued lines ``dropped``, and the line it ``ended``, if one was waiting),
    ``"power"`` (a power cycle, with the same three), ``"set"`` (a change to one
    ``MeterState`` field: ``field``, ``old``, ``new``) or ``"current_path"`` (a change
    the meter made to the mA jack's current path with the lead in it: ``change``,
    one of ``"open"``, ``"close"`` and ``"break"``, and the primary ``function`` and
    ``range`` after it).
    """

    t: float
    origin: Origin
    kind: str
    detail: dict[str, Any]


class PanelLocked(Exception):
    """A panel key the meter ignores in remote: there only SHIFT and the S keys work."""


class _Refused(Exception):
    """A command the meter won't run, and how it says so."""

    def __init__(self, prompt: str, bit: int) -> None:
        super().__init__(prompt)
        self.prompt = prompt
        self.bit = bit


def _command_error() -> _Refused:
    return _Refused(COMMAND_ERROR, CME)


def _execution_error() -> _Refused:
    return _Refused(EXECUTION_ERROR, EXE)


def _shown(data: bytes | bytearray) -> str:
    return bytes(data).decode("ascii", errors="backslashreplace")


def _number(value: float) -> str:
    """A finite ``value`` in the meter's engineering form: ``+1.5E+0``,
    ``+50.E-3``, ``+0.E+0``, to six significant digits."""
    if value == 0:
        return "+0.E+0"
    digits, _, exponent_text = f"{value:+.5e}".partition("e")
    exponent = int(exponent_text)
    shift = exponent % 3  # to a multiple of 3, as the meter writes its exponents
    mantissa = f"{Decimal(digits).scaleb(shift):+f}".rstrip("0")
    return f"{mantissa}E{exponent - shift:+d}"


Result = str | None  # a command's reply, or None


@dataclass(frozen=True)
class _Wait:
    """A command that finishes later: at ``until`` (math.inf: never), ``then`` gives
    its result, or waits again. ``reading``: a query waiting for a reading, which a
    Ctrl-C ends with bit 2."""

    until: float
    then: Callable[[float], Result | _Wait]
    reading: bool = False


@dataclass
class _Line:
    """A command line being run: the commands still to run, the replies so far, and
    when its next step runs."""

    text: bytes
    commands: deque[str]
    replies: list[str]
    fault: NextLine | None
    at: float
    then: Callable[[float], Result | _Wait] | None = None
    reading: bool = False


class SimDMM4020:
    """A simulated DMM4020 (or 8808A, or Fluke 45) on a serial line.

    ``clock`` times the test hooks' events; the link's come with the port's ``now``.
    Tests pass the same FakeClock to both.
    """

    def __init__(
        self,
        model: Model = "DMM4020",
        *,
        serial: str = SERIAL,
        clock: Callable[[], float] = time.monotonic,
        line_settings: LineSettings | None = None,
        echo: bool = False,
    ) -> None:
        if model not in IDENTITIES:
            raise ValueError(f"no such model: {model!r}; one of {sorted(IDENTITIES)}")
        self.model = model
        self._fluke45 = model == "45"
        self._gone = False
        self.log: list[SimEvent] = []
        self.state = MeterState(
            serial=serial,
            echo=echo,
            line_settings=line_settings or BENCH_LINE_SETTINGS,
        )
        if self._fluke45:  # a new one starts in its factory power-up setup
            self.state = dataclasses.replace(self.state, **FLUKE45_POWER_UP)
        # The ranging mode and fixed range from each time on, so a reading keeps the
        # range it was taken on (AUTO held no reading back in run 3).
        self._ranging = [(-math.inf, self.state.autorange, self.state.range_code)]
        self._power_up = dict(FLUKE45_POWER_UP)  # a Fluke 45's stored setup
        self._slots: dict[int, dict[str, Any]] = {}
        self._clock = clock
        self._lock = threading.RLock()
        self._origin: Origin = "server"  # whose changes _set logs
        self._partial = bytearray()  # the line coming in
        self._after_cr = False  # the last byte ended a line with CR
        self._queue: deque[tuple[float, bytes]] = deque()  # (arrived, line)
        self._running: _Line | None = None  # a line waiting for a command to finish
        self._free_at = -math.inf  # when the next queued line can start
        # (due, order, bytes, the line settings they were sent at)
        self._sent: list[tuple[float, int, bytes, tuple[Any, ...]]] = []
        self._order = itertools.count()
        self._next_lines: deque[NextLine] = deque()
        self._muted = False
        # Readings. In trigger type 1 they come every period from _readings_from,
        # with a MEAS? reading at _fresh between them; before it, the display shows
        # _held, if anything. In types 2 to 5 they are the ones at _trigger_times,
        # and _pending_triggers are those a trigger hook has started.
        now = clock()
        self._inputs: dict[str, list[tuple[float, float]]] = {
            kind: [(-math.inf, 0.0)] for kind in INPUT_KINDS
        }
        self._readings_from = now  # a new sim has been reading; one is ready now
        self._held: float | None = None
        self._fresh: float | None = None
        self._trigger_times: list[float] = []
        self._pending_triggers: list[float] = []
        self._trigger_count = 0  # the triggered readings, for PRINT's every n-th
        self._slow_trigger = False  # the trigger type changed since the last *TRG
        self._streamed_to = now  # PRINT has streamed every reading until here
        self._compared_from = now  # when compare came on
        # The mA jack's current path as last logged, and when.
        self._path_seen: tuple[bool, str | None] = (False, None)
        self._path_seen_at = now
        self._spans = FLUKE45_SPANS if self._fluke45 else DMM_SPANS
        self._units = FLUKE45_UNITS if self._fluke45 else UNITS
        self._hold_thresholds = (
            FLUKE45_HOLD_THRESHOLDS if self._fluke45 else HOLD_THRESHOLDS
        )
        self._queries: dict[str, Callable[[float], str | _Wait]] = self._query_table()
        self._actions: dict[str, Callable[[float], _Wait | None]] = self._action_table()
        self._settings: dict[str, Callable[[str, float], None]] = self._setting_table()
        if self._fluke45:
            for header in FLUKE45_ABSENT:
                self._actions.pop(header, None)
                self._settings.pop(header, None)

    # --- The line -------------------------------------------------------------------

    def receive_bytes(self, data: bytes, now: float) -> None:
        with self._lock:
            if self._muted:
                return
            for byte in data:
                if byte == CTRL_C:
                    self._ctrl_c(now)
                elif byte in (CR, LF):
                    if byte == LF and self._after_cr:  # the LF of a CR LF
                        self._after_cr = False
                        continue
                    self._after_cr = byte == CR
                    line = bytes(self._partial)
                    self._partial.clear()
                    if self.state.menu:  # dropped as it arrives (run 2)
                        self._advance(now)
                        self._log(now, "server", "line", text=_shown(line), menu=True)
                    else:
                        self._queue.append((now, line))
                else:
                    self._after_cr = False
                    if len(self._partial) <= MAX_LINE_BYTES:  # past it, too long
                        self._partial.append(byte)
            self._advance(now)

    def output(self, now: float, settings: LineSettings) -> bytes:
        with self._lock:
            self._advance(now)
            due = bisect.bisect_right(self._sent, (now, math.inf))
            wanted = _framing(settings)
            data = b"".join(
                chunk for _, _, chunk, sent_at in self._sent[:due] if sent_at == wanted
            )
            del self._sent[:due]
            return data

    def line_settings_match(self, settings: LineSettings) -> bool:
        return _framing(settings) == _framing(self.state.line_settings)

    @property
    def gone(self) -> bool:
        """The cable is unplugged: the port raises ENODEV, and what the meter sends
        meanwhile is lost."""
        return self._gone

    @gone.setter
    def gone(self, value: bool) -> None:
        with self._lock:
            self._advance(self._clock())  # what came due before goes as it was
            self._gone = value

    # --- Test hooks: the link -------------------------------------------------------

    def next_line(self, action: NextLine) -> None:
        """The next complete line is dropped (``"ignore"``) or answered with bytes
        that aren't a reply (``"garble"``)."""
        if action not in ("ignore", "garble"):
            raise ValueError(f"next_line takes 'ignore' or 'garble', not {action!r}")
        with self._lock:
            self._next_lines.append(action)

    def mute(self, on: bool) -> None:
        """Cut the link (True) or restore it (False). What comes due while it is cut
        is lost."""
        with self._lock:
            self._advance(self._clock())  # what came due before goes as it was
            self._muted = on

    @property
    def serial(self) -> str:
        """The serial the meter reports. Setting it puts another meter of the same
        model on the cable, just powered up."""
        return self.state.serial

    @serial.setter
    def serial(self, value: str) -> None:
        with self._lock:
            now = self._clock()
            self._advance(now)
            self._partial.clear()
            self._after_cr = False
            self._queue.clear()
            self._running = None
            self._free_at = now
            self._set("serial", value, now, "power")
            self._set("extra_serial_digit", "", now, "power")
            self._set("esr", self.state.esr | PON, now, "power")
            self._restart(now, FIRST_READING_S)
            self._watch_path(now, "power")

    # --- Test hooks: the circuit, the panel and the power ---------------------------

    def set_extra_serial_digit(self, digit: int) -> None:
        """Reproduce the extra digit without changing the meter or setting bit 7."""
        with self._acting("meter") as now:
            if self.model != "DMM4020" or self.state.emulating:
                raise ValueError("only a DMM4020 in its own mode showed the digit")
            if type(digit) is not int or not 0 <= digit <= 9:
                raise ValueError("expected a single digit")
            self._set("extra_serial_digit", str(digit), now)

    def set_input(self, kind: InputKind, value: float) -> None:
        """Put ``value`` on an input, from now: volts (``"volts_dc"``,
        ``"volts_ac"``), amps (``"amps_dc"``, ``"amps_ac"``), ``"ohms"`` (math.inf for
        an open circuit) or ``"hz"``. The function in use reads it."""
        if kind not in INPUT_KINDS:
            raise ValueError(f"no such input: {kind!r}; one of {INPUT_KINDS}")
        if math.isnan(value):
            raise ValueError("an input takes a number, not NaN")
        with self._lock:
            now = self._clock()
            self._advance(now)
            self._inputs[kind].append((now, float(value)))
            self._watch_path(now, "meter")  # autorange follows the signal

    def move_lead(self, jack: Jack) -> None:
        """Move the current lead to the ``"10A"`` jack, the ``"mA"`` jack, or out of
        both (``"none"``)."""
        if jack not in JACKS:
            raise ValueError(f"no such jack: {jack!r}; one of {JACKS}")
        with self._acting("lead", path=False) as now:
            self._set("lead", jack, now)

    def turn(self, setting: str, value: Any) -> None:
        """Turn a panel key in local: ``function``, ``secondary`` (None to clear it),
        ``range``, ``autorange``, ``rate``, ``trigger``, ``format``, ``modifier``
        (``REL``, ``HOLD``, or either with ``CLR``), ``hold_threshold``, ``db_ref``,
        ``wires``, ``print_rate``, ``echo`` or ``line_settings``. Raises PanelLocked in remote, and ValueError for what the
        matching command would refuse."""
        with self._acting("panel", path=False) as now:
            self._unlocked()
            if setting in ("echo", "line_settings", "print_rate"):
                self._turn_directly(setting, value, now)
                return
            command = self._panel_command(setting, value)
            try:
                self._run_command(command, now)  # it logs any path change
            except _Refused:
                raise ValueError(
                    f"the panel can't set {setting} to {value!r} now"
                ) from None

    def open_menu(self) -> None:
        """Open a panel menu: until ``close_menu``, command lines are dropped."""
        with self._acting("panel", path=False) as now:
            self._unlocked()
            self._set("menu", True, now)

    def close_menu(self) -> None:
        with self._acting("panel", path=False) as now:
            self._set("menu", False, now)

    def press_s(self, n: int) -> None:
        """Press S key ``n``: in local it recalls slot ``n``; in remote it shows the
        key icon, the panel still locked, and recalls the slot too (SIM_ASSUMPTIONS
        "Remote guesses"). An empty slot changes nothing."""
        if self._fluke45:
            raise ValueError("a Fluke 45 has no S keys")
        if n not in SLOTS:
            raise ValueError(f"no S key {n!r}; the keys are S1 to S6")
        with self._acting("panel") as now:
            if self.state.remote != "local":
                self._set("remote", "key", now)
            slot = self._slots.get(n)
            if slot is not None:
                self._recall(slot, now)

    def press_shift(self) -> None:
        """Press SHIFT: after an S key in remote it returns the meter to local (on a
        Fluke 45, in remote at once); otherwise it changes nothing."""
        with self._acting("panel", path=False) as now:
            if self.state.remote == ("remote" if self._fluke45 else "key"):
                self._set("remote", "local", now)

    def press_trigger(self) -> None:
        """Press the panel's trigger key: in trigger types 2 and 3 it triggers a
        reading (p. 3-16), which a waiting VAL? or MEAS? then answers with; otherwise
        it changes nothing. In remote a DMM4020 ignores it, as it ignored every key
        but SHIFT and the S keys (run 2), and a Fluke 45 still triggers (F45
        p. 5-29)."""
        with self._acting("panel", path=False) as now:
            if not self._fluke45:
                self._unlocked()
            if self.state.trigger in PANEL_TRIGGERS:
                self._trigger_from(now)

    def rear_trigger(self) -> None:
        """A rising edge on the RS-232 connector's trigger input, pin 9: in trigger
        types 4 and 5 it triggers a reading (pp. 3-16, 4-11); otherwise it changes
        nothing."""
        with self._lock:
            now = self._clock()
            self._advance(now)
            if self.state.trigger in REAR_TRIGGERS:
                self._trigger_from(now)

    def power_cycle(self) -> None:
        """Turn the meter off and on: it comes up in its power-up setup, local, with
        format and PRINT kept and bit 7 set; what it was doing is lost."""
        with self._acting("power") as now:
            self._log(now, "power", "power", **self._abandon(now))
            self._load(self._power_up if self._fluke45 else RESET, now)
            for field, value in (
                ("ese", 0),
                ("sre", 0),
                ("esr", PON),
                ("extra_serial_digit", ""),
                ("remote", "local"),
                ("menu", False),
            ):
                self._set(field, value, now)
            self._slow_trigger = False
            self._restart(now, FIRST_READING_S)

    def emulation_switch(self) -> None:
        """Switch the DMM4020 between its own mode and its Fluke 45 emulation, as at
        the panel: the identity changes, and the meter resets to manual range 5 with
        bit 7 set."""
        if self._fluke45:
            raise ValueError("a Fluke 45 has no emulation mode to switch")
        with self._acting("panel") as now:
            self._unlocked()
            self._load(RESET, now)
            self._set("range_code", 5, now)
            self._set("autorange", False, now)
            self._set("emulating", not self.state.emulating, now)
            self._set("extra_serial_digit", "", now)
            self._set("esr", self.state.esr | PON, now)
            self._restart(now, FIRST_READING_S)

    def save_slot(self, n: int, **state: Any) -> None:
        """Put a slot saved at the panel in place: slot ``n`` (1 to 6) holds the
        present setup with the ``MeterState`` fields given changed."""
        if self._fluke45:
            raise ValueError("a Fluke 45 has no setup slots")
        if n not in SLOTS:
            raise ValueError(f"no slot {n!r}; the slots are 1 to 6")
        unknown = sorted(set(state) - set(SLOT_FIELDS))
        if unknown:
            raise ValueError(f"a slot doesn't hold {unknown}; it holds {SLOT_FIELDS}")
        with self._lock:
            self._slots[n] = {**self._setup(SLOT_FIELDS), **state}

    def store_power_up(self) -> None:
        """Store a Fluke 45's present setup as its power-up one, as its panel does."""
        if not self._fluke45:
            raise ValueError("only a Fluke 45 stores a power-up setup")
        with self._acting("panel", path=False):
            self._unlocked()
            self._power_up = self._setup(tuple(FLUKE45_POWER_UP))

    @contextmanager
    def _acting(self, origin: Origin, *, path: bool = True) -> Iterator[float]:
        """A hook's changes, at the clock's now, logged with ``origin``. With
        ``path`` the changes they make to the mA jack's current path are logged as
        theirs too; without, a key turn's command logs its own, and a lead's move
        isn't the meter's doing."""
        with self._lock:
            now = self._clock()
            self._advance(now)
            self._origin = origin
            try:
                yield now
            finally:
                self._origin = "server"
            if path:
                self._watch_path(now, origin)
            else:
                self._path_seen, self._path_seen_at = self._path(now), now

    def _unlocked(self) -> None:
        if self.state.remote != "local":
            raise PanelLocked("the panel is in remote: only SHIFT and the S keys work")

    def _panel_command(self, setting: str, value: Any) -> str:
        """The command a key turn matches."""
        if setting == "function":
            if value not in PRIMARIES:
                raise ValueError(f"no function {value!r}; one of {PRIMARIES}")
            return str(value)
        if setting == "secondary":
            if value is None:
                return "CLR2"
            if value not in PAIRS:
                raise ValueError(f"no secondary {value!r}; one of {sorted(PAIRS)}")
            return f"{value}2"
        if setting == "autorange":
            return "AUTO" if value else "FIXED"
        if setting == "modifier" and value in ("REL", "RELCLR", "HOLD", "HOLDCLR"):
            return value
        headers = {
            "range": "RANGE ",
            "rate": "RATE ",
            "trigger": "TRIGGER ",
            "format": "FORMAT ",
            "hold_threshold": "HOLDTHRESH ",
            "db_ref": "DBREF ",
            "wires": "WIRE",
        }
        if setting not in headers:
            raise ValueError(f"no panel setting {setting!r}")
        return f"{headers[setting]}{value}"

    def _turn_directly(self, setting: str, value: Any, now: float) -> None:
        """The settings only the panel changes."""
        if setting == "echo" and not isinstance(value, bool):
            raise ValueError(f"echo is on (True) or off (False), not {value!r}")
        if setting == "line_settings" and not isinstance(value, LineSettings):
            raise ValueError(f"line settings are a LineSettings, not {value!r}")
        if setting == "print_rate" and value not in PRINT_RATES:
            raise ValueError(f"no print rate {value!r}; one of {sorted(PRINT_RATES)}")
        self._set(setting, value, now)

    # --- Running lines --------------------------------------------------------------

    def _advance(self, now: float) -> None:
        """Run the queued lines, and the steps of a waiting one, whose turn has come
        by ``now``, and stream what PRINT sends by then."""
        while True:
            line = self._running
            if line is not None:
                if line.at > now:
                    break
                self._take_triggers(line.at)
                self._step(line)
                continue
            if not self._queue:
                break
            arrived, text = self._queue[0]
            start = max(arrived, self._free_at)
            if start > now:
                break
            self._take_triggers(start)
            self._queue.popleft()
            self._start(text, start)
        self._take_triggers(now)
        self._stream_until(now)
        self._watch_path(now, "meter")

    def _ctrl_c(self, now: float) -> None:
        self._advance(now)  # lines completed before it run first
        line = self._running
        self._log(now, "server", "clear", **self._abandon(now))
        if line is not None and line.reading:
            self._set("esr", self.state.esr | QYE, now)  # run 1: it ended a MEAS?
        self._log(now, "server", "prompt", prompt=READY, reply=None)
        self._send(now, READY.encode("ascii") + END)

    def _abandon(self, now: float) -> dict[str, Any]:
        """Drop the partial line, the queued lines and a line still waiting; what
        they were."""
        lost: dict[str, Any] = {
            "partial": _shown(self._partial),
            "dropped": [_shown(line) for _, line in self._queue],
        }
        if self._running is not None:
            lost["ended"] = _shown(self._running.text)
        self._running = None
        self._free_at = now
        self._queue.clear()
        self._partial.clear()
        self._after_cr = False
        return lost

    def _start(self, text: bytes, t: float) -> None:
        self._stream_until(t)
        self._free_at = t
        detail: dict[str, Any] = {"text": _shown(text)}
        if self.state.menu:  # an open menu drops it unrun (run 2)
            self._log(t, "server", "line", **detail, menu=True)
            return
        fault = self._next_lines.popleft() if self._next_lines else None
        if fault is not None:
            detail["fault"] = fault
        self._log(t, "server", "line", **detail)
        if fault == "ignore":
            return
        if len(text) > MAX_LINE_BYTES:
            self._set("esr", self.state.esr | DDE, t)
            self._answer(text, [], EXECUTION_ERROR, t, fault)
            return
        commands = deque(part.strip() for part in text.decode("latin-1").split(";"))
        self._running = _Line(text, commands, [], fault, t)
        self._step(self._running)

    def _step(self, line: _Line) -> None:
        """Run ``line`` on from ``line.at`` until a command waits or it ends."""
        t = line.at
        self._stream_until(t)
        prompt = READY
        try:
            if line.then is not None:
                then, line.then, line.reading = line.then, None, False
                if self._waits(line, then(t)):
                    return
            while line.commands:
                if self._waits(line, self._run_command(line.commands.popleft(), t)):
                    return
        except _Refused as refused:
            self._set("esr", self.state.esr | refused.bit, t)
            prompt = refused.prompt
        self._running = None
        self._free_at = t
        replies = line.replies
        if len(replies) > MAX_QUERIES:  # the queries that ran, up to any error
            replies = ["0"]
            self._set("esr", self.state.esr | QYE, t)
        self._answer(line.text, replies, prompt, t, line.fault)

    @staticmethod
    def _waits(line: _Line, result: Result | _Wait) -> bool:
        """Take a command's result into ``line``; whether it has to wait."""
        if isinstance(result, _Wait):
            line.at, line.then, line.reading = result.until, result.then, result.reading
            return True
        if result is not None:
            line.replies.append(result)
        return False

    def _run_command(self, command: str, t: float) -> Result | _Wait:
        """Run one command; its reply, None, or a _Wait. Raises _Refused. A change
        it makes to the mA jack's current path is logged."""
        if not command:
            return None
        header, _, args = command.partition(" ")
        header = header.upper()
        args = args.strip().upper()
        self._watch_path(t, "meter")  # what autorange did on its own before it
        try:
            return self._dispatch(header, args, t)
        finally:
            self._watch_path(t, self._origin)

    def _dispatch(self, header: str, args: str, t: float) -> Result | _Wait:
        if header in self._settings:
            self._settings[header](args, t)
            return None
        if header not in self._queries and header not in self._actions:
            raise _command_error()
        if args:
            raise _command_error()
        if header in self._queries:
            return self._queries[header](t)
        return self._actions[header](t)

    def _answer(
        self,
        line: bytes,
        replies: list[str],
        prompt: str,
        t: float,
        fault: NextLine | None,
    ) -> None:
        if fault == "garble":
            self._log(t, "server", "garbled", data=_shown(GARBLED))
            self._send(t, GARBLED)
            return
        data = bytearray()
        if self.state.echo:
            data += line + END
        reply = ";".join(replies) if replies else None
        if reply is not None:
            data += reply.encode("latin-1") + END
        data += prompt.encode("ascii") + END
        self._log(t, "server", "prompt", prompt=prompt, reply=reply)
        self._send(t, bytes(data))

    def _send(self, due: float, data: bytes) -> None:
        """Send ``data`` at ``due``, at the line settings of the moment; on a cut link
        or an unplugged cable it's lost."""
        if self._muted or self._gone:
            return
        sent_at = _framing(self.state.line_settings)
        bisect.insort(self._sent, (due, next(self._order), data, sent_at))

    def _log(self, t: float, origin: Origin, kind: str, **detail: Any) -> None:
        self.log.append(SimEvent(t, origin, kind, detail))

    def _set(
        self, field: str, value: Any, t: float, origin: Origin | None = None
    ) -> None:
        """Change one field of the state, logging the change."""
        old = getattr(self.state, field)
        if old == value:
            return
        if field == "trigger":
            self._trigger_moves(old, value, t)
        setattr(self.state, field, value)
        if field in ("autorange", "range_code"):
            entry = (t, self.state.autorange, self.state.range_code)
            if self._ranging[-1][0] == t:
                self._ranging[-1] = entry
            else:
                self._ranging.append(entry)
        self._log(t, origin or self._origin, "set", field=field, old=old, new=value)

    def _setup(self, fields: tuple[str, ...]) -> dict[str, Any]:
        return {field: getattr(self.state, field) for field in fields}

    def _load(self, setup: Mapping[str, Any], t: float) -> None:
        for field, value in setup.items():
            self._set(field, value, t)

    # --- The command table ----------------------------------------------------------

    def _query_table(self) -> dict[str, Callable[[float], str | _Wait]]:
        return {
            "*IDN?": lambda t: self._identity(),
            "SERIAL?": lambda t: self.state.serial,
            "*ESR?": self._read_esr,
            "*ESE?": lambda t: str(self.state.ese),
            "*SRE?": lambda t: str(self.state.sre),
            "*STB?": lambda t: str(self._status_byte(t)),
            "*OPC?": lambda t: "1",
            "FUNC1?": lambda t: self.state.function,
            "FUNC2?": lambda t: self._secondary(),
            "RANGE1?": lambda t: str(self._primary_range(t)),
            "RANGE2?": lambda t: str(self._secondary_range(t)),
            "AUTO?": lambda t: "1" if self._autoranging() else "0",
            "RATE?": lambda t: self._reported_rate(),
            "TRIGGER?": lambda t: str(self.state.trigger),
            "FORMAT?": lambda t: str(self.state.format),
            "MOD?": lambda t: str(self.state.modifiers),
            "HOLDTHRESH?": lambda t: str(self.state.hold_threshold),
            "DBREF?": lambda t: str(self.state.db_ref),
            "RELSET?": lambda t: _number(self.state.rel_base),
            "COMP?": self._compare,
            "VAL?": lambda t: self._value("both", t),
            "VAL1?": lambda t: self._value("primary", t),
            "VAL2?": lambda t: self._value("secondary", t),
            "MEAS?": lambda t: self._measure("both", t),
            "MEAS1?": lambda t: self._measure("primary", t),
            "MEAS2?": lambda t: self._measure("secondary", t),
        }

    def _action_table(self) -> dict[str, Callable[[float], _Wait | None]]:
        actions: dict[str, Callable[[float], _Wait | None]] = {
            "*CLS": lambda t: self._set("esr", 0, t),
            "*OPC": lambda t: self._set("esr", self.state.esr | OPC, t),
            "*TRG": self._trigger,
            "*RST": self._reset,
            "REMS": lambda t: self._set("remote", "remote", t),
            "LOCS": lambda t: self._set("remote", "local", t),
            "CLR2": lambda t: self._set("secondary", None, t),
            "AUTO": self._auto,
            "FIXED": self._fixed,
            "WIRE2": lambda t: self._wire(2, t),
            "WIRE4": lambda t: self._wire(4, t),
            "REL": self._rel,
            "RELCLR": lambda t: self._leave(REL, t),
            "MIN": lambda t: self._min_max(MIN, t),
            "MAX": lambda t: self._min_max(MAX, t),
            "MNMX": lambda t: self._min_max(MINMAX, t),
            "MMCLR": lambda t: self._leave(MINMAX, t),
            "HOLD": lambda t: self._enter(HOLD, t),
            "HOLDCLR": lambda t: self._leave(HOLD, t),
            "DB": self._db,
            "DBPOWER": self._db_power,
            "DBCLR": lambda t: self._leave(DB | DBPOWER | REL | MINMAX, t),
            "COMP": self._compare_on,
            "COMPCLR": lambda t: self._leave(COMP | HOLD, t),
        }
        for function in PRIMARIES:
            actions[function] = lambda t, function=function: self._primary(function, t)
        for function in PAIRS:
            actions[f"{function}2"] = lambda t, function=function: self._pair(
                function, t
            )
        return actions

    def _setting_table(self) -> dict[str, Callable[[str, float], None]]:
        return {
            "*ESE": lambda args, t: self._set("ese", _whole(args, REGISTER), t),
            "*SRE": lambda args, t: self._set("sre", _whole(args, REGISTER) & ~MSS, t),
            "RANGE": self._range,
            "RATE": self._rate,
            "TRIGGER": lambda args, t: self._set("trigger", _whole(args, TRIGGERS), t),
            "FORMAT": lambda args, t: self._set("format", _whole(args, FORMATS), t),
            "PRINT": lambda args, t: self._set(
                "print_rate", _whole(args, PRINT_RATES), t
            ),
            "HOLDTHRESH": lambda args, t: self._set(
                "hold_threshold", _whole(args, self._hold_thresholds), t
            ),
            "DBREF": lambda args, t: self._set("db_ref", _whole(args, DB_REFS), t),
            "RELSET": self._rel_set,
            "MINSET": lambda args, t: self._min_max_set(MIN, args, t),
            "MAXSET": lambda args, t: self._min_max_set(MAX, args, t),
            "MNMXSET": lambda args, t: self._min_max_set(MINMAX, args, t),
            "COMPHI": lambda args, t: self._set("compare_hi", _real(args), t),
            "COMPLO": lambda args, t: self._set("compare_lo", _real(args), t),
            "SAVE": self._save,
            "CALL": self._call,
        }

    # --- Queries --------------------------------------------------------------------

    def _identity(self) -> str:
        maker, model, firmware = IDENTITIES[self.model]
        if self.state.emulating:
            maker, model = EMULATED
        serial = self.state.serial + self.state.extra_serial_digit
        return f"{maker}, {model}, {serial}, {firmware}"

    def _read_esr(self, t: float) -> str:
        value = self.state.esr
        self._set("esr", 0, t)
        return str(value)

    def _status_byte(self, t: float) -> int:
        state = self.state
        byte = MAV if self._latest_reading(t) is not None else 0
        if state.esr & state.ese:
            byte |= ESB
        if byte & state.sre & ~MSS:
            byte |= MSS
        return byte

    def _secondary(self) -> str:
        if self.state.secondary is None:
            raise _execution_error()
        return self.state.secondary

    def _autoranging(self) -> bool:
        return self.state.autorange and self.state.function not in FIXED_RANGE

    def _reported_rate(self) -> str:
        return "F" if self.state.function in FIXED_RANGE else self.state.rate

    def _primary_range(self, t: float) -> int:
        """The primary's range at ``t``: now, or when a reading was taken."""
        if self.state.function in FIXED_RANGE:
            return 1
        at = bisect.bisect_right(self._ranging, (t, True, math.inf)) - 1
        _, autorange, code = self._ranging[at]
        if autorange:
            return self._autoranged(self.state.function, t)
        return code

    def _secondary_range(self, t: float) -> int:
        secondary = self._secondary()
        if secondary == self.state.function:
            return self._primary_range(t)
        return self._autoranged(secondary, t)

    def _compare(self, t: float) -> str:
        state = self.state
        if not state.modifiers & COMP:
            raise _execution_error()
        when = self._latest_reading(t)
        if when is None or when <= self._compared_from:
            return "-"  # no reading has completed since compare came on
        value = float(
            self._reading(state.function, when, secondary=False).replace(" ", "")
        )
        if value > state.compare_hi:
            return "HI"
        if value < state.compare_lo:
            return "LO"
        return "PASS"

    # --- Readings -------------------------------------------------------------------

    def _value(self, displays: Displays, t: float, waited: bool = False) -> str | _Wait:
        """VAL?, VAL1? and VAL2?: the latest reading, or the next one if the display
        is blank, with bit 2 for the wait (run 1)."""
        self._check_displays(displays)
        when = self._latest_reading(t)
        if when is not None:
            return self._readings(displays, when)
        if not waited:
            self._set("esr", self.state.esr | QYE, t)
        until = self._readings_from if self.state.trigger == 1 else math.inf
        return _Wait(until, lambda later: self._value(displays, later, True), True)

    def _measure(self, displays: Displays, t: float) -> _Wait:
        """MEAS?, MEAS1? and MEAS2?: a fresh reading, a MEAS? time from now or the
        first after a change, whichever is later. In trigger types 2 to 5 it waits
        for a trigger: a *TRG queued behind it can't give one (run 1), but the panel's
        key or the rear input can."""
        self._check_displays(displays)
        if self.state.trigger != 1:
            return _Wait(math.inf, lambda later: self._measured(displays, later), True)
        until = max(t + self._meas_time(), self._readings_from)
        return _Wait(until, lambda later: self._measured(displays, later), True)

    def _measured(self, displays: Displays, t: float) -> str | _Wait:
        """The fresh reading at ``t``, which the display then shows; or wait again if
        readings began again, or a trigger's reading was lost, meanwhile."""
        self._check_displays(displays)
        if self.state.trigger != 1:
            if self._latest_reading(t) != t:
                return _Wait(
                    math.inf, lambda later: self._measured(displays, later), True
                )
            return self._readings(displays, t)
        if t < self._readings_from:
            return _Wait(
                self._readings_from, lambda later: self._measured(displays, later), True
            )
        self._fresh = t
        return self._readings(displays, t)

    def _check_displays(self, displays: Displays) -> None:
        if displays == "secondary":
            self._secondary()  # !> with none on

    def _meas_time(self) -> float:
        if self.state.secondary is not None:
            return MEAS_DUAL_S
        return MEAS_S[self._reported_rate()]

    def _trigger(self, t: float) -> _Wait:
        """*TRG, in trigger types 2 to 5: a reading, which takes its time."""
        if self.state.trigger == 1:
            raise _execution_error()  # SIM_ASSUMPTIONS "Trigger guesses"
        until = max(t + self._trigger_time(), self._readings_from)
        return _Wait(until, self._triggered_reading)

    def _trigger_time(self) -> float:
        """How long a trigger's reading takes: slow for the first after a change of
        trigger type, longer with the settling delay."""
        if self._slow_trigger:
            self._slow_trigger = False
            return FIRST_TRIGGER_S
        if self.state.trigger in SETTLING_TRIGGERS:
            return SETTLED_TRIGGER_S
        return MEAS_S[self._reported_rate()]

    def _trigger_from(self, now: float) -> None:
        """A trigger from a hook: its reading comes a trigger's time later, and a
        VAL? or MEAS? waiting for one answers with it."""
        when = max(now + self._trigger_time(), self._readings_from)
        bisect.insort(self._pending_triggers, when)
        line = self._running
        if line is not None and line.reading and line.at == math.inf:
            line.at = when

    def _take_triggers(self, t: float) -> None:
        """Take the readings hook triggers started, due by ``t``."""
        while self._pending_triggers and self._pending_triggers[0] <= t:
            self._triggered_reading(self._pending_triggers.pop(0))

    def _triggered_reading(self, t: float) -> None:
        self._trigger_times.append(t)
        self._trigger_count += 1
        every = self.state.print_rate
        if every and self._trigger_count % every == 0:
            self._stream(t)

    def _latest_reading(self, t: float) -> float | None:
        """When the reading on the display by ``t`` was taken; None if it's blank. A
        MEAS? reading stays on the display until the next one."""
        if self.state.trigger != 1:
            taken = bisect.bisect_right(self._trigger_times, t)
            return self._trigger_times[taken - 1] if taken else None
        if t < self._readings_from:
            return self._held
        period = self._period()
        scheduled = (
            self._readings_from
            + math.floor((t - self._readings_from) / period) * period
        )
        fresh = self._fresh
        if fresh is not None and scheduled < fresh <= t:
            return fresh
        return scheduled

    def _period(self) -> float:
        """The time between readings in trigger type 1."""
        function = self.state.function
        if function in FIXED_RANGE:
            return FIXED_RANGE_PERIOD_S
        if function == "FREQ" and not self._fluke45:
            return FREQ_PERIOD_S
        periods = FLUKE45_READING_PERIOD_S if self._fluke45 else READING_PERIOD_S
        return periods[self.state.rate]

    def _restart(self, t: float, delay: float) -> None:
        """Readings begin again: the display blanks, and the first new reading comes
        ``delay`` after ``t``, or later if one was already further off."""
        self._readings_from = max(self._readings_from, t + delay)
        self._held = None
        self._fresh = None
        self._trigger_times = []
        self._pending_triggers = []

    def _trigger_moves(self, old: int, new: int, t: float) -> None:
        """Just before the trigger type moves from ``old`` to ``new``: the reading on
        the display stays, and the next trigger is slow."""
        if old == 1:
            latest = self._latest_reading(t)
            self._trigger_times = [] if latest is None else [latest]
        elif new == 1:
            self._held = self._latest_reading(t)
            self._pending_triggers = []
            self._readings_from = max(self._readings_from, t + self._period())
        self._slow_trigger = True

    def _input_at(self, kind: str, t: float) -> float:
        history = self._inputs[kind]
        return history[bisect.bisect_right(history, (t, math.inf)) - 1][1]

    def _quantity(self, function: str, t: float) -> float:
        """What ``function`` measures at ``t``, from the inputs."""
        values = [self._input_at(kind, t) for kind in INPUTS[function]]
        if len(values) == 2:  # AC+DC
            return math.hypot(*values)
        if function in ("VAC", "AAC", "FREQ"):
            return abs(values[0])
        return values[0]

    def _range_key(self, function: str) -> str:
        """Emulated DC current shares the four native AC ranges and jack split."""
        return "AAC" if self.state.emulating and function == "ADC" else function

    def _spans_of(self, function: str) -> tuple[Span, ...]:
        if function in FIXED_RANGE:
            return (FIXED_SPANS[function],)
        return self._spans[self.state.rate][self._range_key(function)]

    def _codes(self, function: str) -> tuple[int, ...]:
        """The range codes RANGE takes in ``function``: on a DMM4020, in a current
        function, only those the lead's jack allows (p. 3-14; run 3)."""
        codes = tuple(range(1, len(self._spans_of(function)) + 1))
        if function in CURRENTS and not self._fluke45:
            ten_amp = self.state.lead == "10A"
            shunts = SHUNTS[self._range_key(function)]
            codes = tuple(
                code for code in codes if (shunts[code - 1] == "A") == ten_amp
            )
        return codes

    def _autorange_codes(self, function: str, t: float) -> tuple[int, ...]:
        """The codes autorange chooses among. A Fluke 45 in a current function takes
        its 10 A input while the signal is there, else its 100 mA input (F45 p. 2-5)."""
        if function in CURRENTS and self._fluke45:
            on_ten_amp = self.state.lead == "10A" and self._quantity(function, t) != 0
            return tuple(
                code
                for code, terminal in enumerate(FLUKE45_INPUTS, 1)
                if (terminal == "A") == on_ten_amp
            )
        return self._codes(function)

    def _autoranged(self, function: str, t: float) -> int:
        """The range autorange has in use: its top until the first reading, then the
        lowest that holds the value."""
        codes = self._autorange_codes(function, t)
        if t < self._readings_from:
            return codes[-1]
        value = self._quantity(function, t)
        spans = self._spans_of(function)
        for code in codes:
            if self._holds(function, spans, code, value):
                return code
        return codes[-1]

    def _holds(
        self, function: str, spans: tuple[Span, ...], code: int, value: float
    ) -> bool:
        """Whether range ``code`` reads ``value``: up to its full scale, and on the
        DMM4020's top range 10 % past it (p. 1-15)."""
        full_scale = spans[code - 1].full_scale
        if abs(value) < full_scale:
            return True
        top = code == len(spans) and function not in FIXED_RANGE
        return top and abs(value) <= full_scale * (1.0 if self._fluke45 else OVERRANGE)

    def _reading(self, function: str, when: float, *, secondary: bool) -> str:
        """A display's reading at ``when``, as the meter writes the number."""
        value = self._quantity(function, when)
        code = self._secondary_range(when) if secondary else self._primary_range(when)
        spans = self._spans_of(function)
        if (
            self._fluke45
            and function == "OHMS"
            and code == len(spans)
            and value < FLUKE45_UNDERLOAD_OHMS[self.state.rate]
        ):
            return UNDERLOAD
        if not self._holds(function, spans, code, value):
            return NEGATIVE_OVERLOAD if value < 0 else OVERLOAD
        span = spans[code - 1]
        return f"{value / 10**span.exponent:+.{span.decimals}f}E{span.exponent:+d}"

    def _readings(self, displays: Displays, when: float) -> str:
        """The reply to a reading query: each display's reading, with its unit in
        format 2, joined by a comma."""
        state = self.state
        shown: list[tuple[str, bool]] = []
        if displays != "secondary":
            shown.append((state.function, False))
        if displays == "secondary" or (displays == "both" and state.secondary):
            shown.append((self._secondary(), True))
        parts = []
        for function, secondary in shown:
            text = self._reading(function, when, secondary=secondary)
            parts.append(
                f"{text} {self._units[function]}" if state.format == 2 else text
            )
        return ",".join(parts)

    def _present_value(self, t: float) -> float:
        """The value on the primary display, which REL and MIN MAX start from; an
        overload can't be one (SIM_ASSUMPTIONS "Reading guesses")."""
        when = self._latest_reading(t)
        text = self._reading(
            self.state.function, t if when is None else when, secondary=False
        )
        if text in SENTINELS:
            raise _execution_error()
        return float(text)

    def _stream_until(self, t: float) -> None:
        """Stream, as PRINT asks, every reading taken after the last streamed and by
        ``t`` (trigger type 1; *TRG streams its own)."""
        start = self._streamed_to
        if t <= start:
            return
        self._streamed_to = t
        every = self.state.print_rate
        if not every or self.state.trigger != 1:
            return
        period = self._period()
        origin = self._readings_from
        first = max(0, math.floor((start - origin) / period) + 1)
        last = math.floor((t - origin) / period)
        for k in range(math.ceil(first / every) * every, last + 1, every):
            self._stream(origin + k * period)

    def _stream(self, when: float) -> None:
        self._send(when, self._readings("both", when).encode("latin-1") + END)

    # --- Functions and ranges -------------------------------------------------------

    def _primary(self, function: str, t: float) -> None:
        state = self.state
        self._set("function", function, t)
        self._set("secondary", None, t)
        self._leave(state.modifiers, t)
        if function not in FIXED_RANGE:
            codes = self._codes(function)
            if state.range_code not in codes:
                self._set("range_code", codes[-1], t)
        self._restart(t, FIRST_READING_S)

    def _pair(self, function: str, t: float) -> None:
        if self.state.function not in PAIRS[function]:
            raise _execution_error()
        self._set("secondary", function, t)
        self._restart(t, FIRST_READING_S)

    def _not_fixed_range(self) -> None:
        if self.state.function in FIXED_RANGE:
            raise _execution_error()

    def _auto(self, t: float) -> None:
        self._not_fixed_range()
        if self.state.modifiers & FIXES_RANGE:
            raise _execution_error()
        self._set("autorange", True, t)

    def _fixed(self, t: float) -> None:
        self._not_fixed_range()
        self._fix_range(t)

    def _fix_range(self, t: float) -> None:
        """Leave autorange, fixing the range it has in use."""
        if self.state.autorange:
            self._set("range_code", self._autoranged(self.state.function, t), t)
            self._set("autorange", False, t)

    def _range(self, args: str, t: float) -> None:
        self._not_fixed_range()
        if self.state.modifiers & FIXES_RANGE:
            raise _execution_error()
        code = _whole(args, self._codes(self.state.function))
        in_use = self._primary_range(t)
        self._set("range_code", code, t)
        self._set("autorange", False, t)
        if code != in_use:  # the next reading comes on the new range (run 3)
            self._restart(t, self._meas_time())

    def _rate(self, args: str, t: float) -> None:
        if args not in RATES:
            raise _execution_error()
        self._not_fixed_range()
        self._set("rate", args, t)
        self._restart(t, RATE_CHANGE_S)

    def _wire(self, wires: int, t: float) -> None:
        if self.state.function != "OHMS":
            raise _execution_error()
        self._set("wires", wires, t)

    # --- Modifiers ------------------------------------------------------------------

    def _enter(self, bits: int, t: float) -> None:
        self._not_fixed_range()
        if bits & FIXES_RANGE:
            self._fix_range(t)
        self._set("modifiers", self.state.modifiers | bits, t)

    def _leave(self, bits: int, t: float) -> None:
        """Clear the modifiers in ``bits``; leaving the last that fixed the range
        restores autorange (SIM_ASSUMPTIONS: RELCLR and MMCLR)."""
        before = self.state.modifiers
        after = before & ~bits
        self._set("modifiers", after, t)
        if before & FIXES_RANGE and not after & FIXES_RANGE:
            self._set("autorange", True, t)

    def _rel(self, t: float) -> None:
        self._not_fixed_range()
        self._set("rel_base", self._present_value(t), t)
        self._enter(REL, t)

    def _rel_set(self, args: str, t: float) -> None:
        self._not_fixed_range()
        base = self._within_range(_real(args))
        self._set("rel_base", base, t)
        self._enter(REL, t)

    def _min_max(self, bits: int, t: float) -> None:
        """MIN, MAX or MNMX: one MIN MAX modifier, which MOD? shows as 1, 2 or 3.
        Entering it starts both values from the present reading."""
        self._not_fixed_range()
        if not self.state.modifiers & MINMAX:
            value = self._present_value(t)
            self._set("minimum", value, t)
            self._set("maximum", value, t)
        self._fix_range(t)
        self._set("modifiers", (self.state.modifiers & ~MINMAX) | bits, t)

    def _min_max_set(self, bits: int, args: str, t: float) -> None:
        self._not_fixed_range()
        if bits == MINMAX:  # MNMXSET <maximum>, <minimum>
            parts = [part.strip() for part in args.split(",")]
            if len(parts) != 2:
                raise _execution_error()
            maximum, minimum = (self._within_range(_real(part)) for part in parts)
            self._set("maximum", maximum, t)
            self._set("minimum", minimum, t)
        else:
            field = "minimum" if bits == MIN else "maximum"
            self._set(field, self._within_range(_real(args)), t)
        self._fix_range(t)
        self._set("modifiers", (self.state.modifiers & ~MINMAX) | bits, t)

    def _within_range(self, value: float) -> float:
        if abs(value) > self._spans_of(self.state.function)[-1].full_scale:
            raise _execution_error()
        return value

    def _db(self, t: float) -> None:
        if self.state.function not in VOLTS:
            raise _execution_error()
        self._enter(DB, t)

    def _db_power(self, t: float) -> None:
        if self.state.function not in VOLTS or self.state.db_ref not in AUDIO_DB_REFS:
            raise _execution_error()
        self._enter(DBPOWER, t)

    def _compare_on(self, t: float) -> None:
        self._enter(COMP | HOLD, t)
        self._compared_from = t

    # --- Reset and setups -----------------------------------------------------------

    def _reset(self, t: float) -> _Wait:
        """*RST: the DMM4020's power-up reset, with bit 7 (runs 1 and 2); a Fluke 45
        loads its stored power-up setup and leaves the registers (F45 p. 5-20)."""
        done = t + RESET_S
        if self._fluke45:
            self._load(self._power_up, t)
        else:
            self._load(RESET, t)
            self._set("esr", self.state.esr | PON, t)
        self._restart(done, FIRST_READING_S)
        return _Wait(done, lambda later: None)

    def _save(self, args: str, t: float) -> None:
        self._slots[_whole(args, SLOTS)] = self._setup(SLOT_FIELDS)

    def _call(self, args: str, t: float) -> None:
        slot = self._slots.get(_whole(args, SLOTS))
        if slot is not None:  # an empty slot changes nothing
            self._recall(slot, t)

    def _recall(self, setup: Mapping[str, Any], t: float) -> None:
        self._load(setup, t)
        self._restart(t, FIRST_READING_S)

    # --- The mA jack's current path -------------------------------------------------

    def _path(self, t: float) -> tuple[bool, str | None]:
        """The mA jack's current path with the lead in it: whether it is closed (a
        display in a current function), and the part of it the primary's range uses
        ("hunt" while a Fluke 45's autorange looks for a signal)."""
        state = self.state
        current = state.function in CURRENTS or state.secondary in CURRENTS
        if state.lead != "mA" or not current:
            return False, None
        if state.function not in CURRENTS:
            return True, None
        code = self._primary_range(t)
        if not self._fluke45:
            return True, SHUNTS[self._range_key(state.function)][code - 1]
        if state.autorange and self._quantity(state.function, t) == 0:
            return True, "hunt"
        return True, FLUKE45_INPUTS[code - 1]

    def _watch_path(self, t: float, origin: Origin) -> None:
        """Log what has changed in the mA jack's current path since it was last
        seen. A change autorange made when the first reading came is logged then, as
        the meter's own."""
        if t < self._path_seen_at:
            return
        if self._path_seen_at < self._readings_from <= t:
            self._note_path(self._readings_from, "meter")
        self._note_path(t, origin)

    def _note_path(self, t: float, origin: Origin) -> None:
        path = self._path(t)
        self._log_path(self._path_seen, path, t, origin)
        self._path_seen, self._path_seen_at = path, t

    def _log_path(
        self,
        before: tuple[bool, str | None],
        after: tuple[bool, str | None],
        t: float,
        origin: Origin,
    ) -> None:
        (was_closed, was_on), (closed, on) = before, after
        changes = []
        if was_closed and not closed:
            changes.append("open")
        elif closed and not was_closed:
            changes.append("close")
        elif closed and was_on is not None and on is not None and was_on != on:
            changes.append("break")
        if closed and on == "hunt" and was_on != "hunt" and "break" not in changes:
            changes.append("break")
        function = self.state.function
        code = self._primary_range(t) if function in CURRENTS else None
        for change in changes:
            self._log(
                t, origin, "current_path", change=change, function=function, range=code
            )


def _framing(settings: LineSettings) -> tuple[Any, ...]:
    """What two ends must agree on for a byte to cross."""
    return (
        settings.baud,
        settings.data_bits,
        settings.parity,
        settings.stop_bits,
        settings.flow_control,
    )


def _whole(args: str, allowed: Container[int]) -> int:
    """A whole-number argument among ``allowed``; else an execution error."""
    if not _WHOLE.fullmatch(args):
        raise _execution_error()
    value = int(args)
    if value not in allowed:
        raise _execution_error()
    return value


def _real(args: str) -> float:
    """A number argument: an integer, a real, or a real with an exponent (p. 4-8).
    One too big for a float is an execution error, like any out-of-range value."""
    if not _REAL.fullmatch(args):
        raise _execution_error()
    value = float(args)
    if not math.isfinite(value):
        raise _execution_error()
    return value
