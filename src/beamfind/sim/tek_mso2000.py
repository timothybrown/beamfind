"""The Tektronix MSO/DPO2000 scope family, simulated.

``SimMSO2000`` is the scope every scope test runs against: the driver's, the tools'
and the safety property's. Its fidelity is a safety property, so it follows the
bench where the bench has spoken (``docs/Instruments.md``, the scope's 2026-12-13
entries, from an MSO2024B on firmware v1.56) and the programmer manual
(077-0738-00) only where it must. Its assumptions are in ``SIM_ASSUMPTIONS``, each
saying whether the bench has settled it. Where it has to guess, it guesses the
stricter way: it never answers what the scope might leave unanswered, and never
recovers where the scope might not.

What it models:
- **Recognition** from its own command table (in ``_tek_mso2000_wire``, with the
  parser and the scope's number formats), written from the manual's headers and
  their capitals (the short form), not from the catalog's: a misspelt wire in the
  catalog then fails against it. Chained message units follow Tek's compound-header
  rule, so the scope's own learn string can be sent back.
- **Replies in the bench's spellings:** short words (``SAM``, ``RUNST``, ``EDG``,
  ``RIS``), ``0``/``1`` for switches, the scope's NR3 numbers (``500.0000E-3``),
  bandwidth as a frequency, and the record length the scope actually takes
  (``125000`` for the 100k setting). ``HEADER`` turns a short-form header on each
  reply on and off; common commands never carry one.
- **Events:** ``*ESR?`` and ``ALLEV?`` with the codes and texts the bench saw.
- **Setups:** ``SET?`` as a short-form learn string; one sent back with a leading
  ``:SET`` is refused whole, and one sent as read is applied, with the scope's
  silence after it.
- **Screenshots:** ``HARDCOPY START`` answers a PNG and a newline.
- **Hangs:** the no-reply cases the bench found hang the device (``stalled``) until
  ``reauthorize()`` (when ``reauthorize_recovers``) or ``power_cycle()``. A hung
  scope takes one more write and drops it, then times out every write
  (``bulk_out_fault``). A USBTMC clear or status-byte read hangs it until a power
  cycle, with its writes failing at once.
- **Acquisition,** as the bench timed it: a Single (``STOPAFTER SEQUENCE`` and
  ``STATE RUN``) zeroes ``NUMACQ`` after a lag, shows the previous trigger state for
  a while, fills its pre-trigger part (``ARMED``), waits (``READY``), triggers on
  the source's signal crossing the level (``TRIG``) or on a force, fills the rest,
  stops, and in Sample counts the record a moment later. Average counts at completion.
  Auto at slow timebases rolls; running continuously repeats. Settings changed while
  stopped zero the count and keep the record; changed while running, they restart
  it. A stop can leave the last trace on screen. Tests set inputs (``signals``)
  and press the panel's buttons (``press_*``, ``turn``), which queue no events.
- **Records:** each acquisition is kept with its times, how it triggered and the
  settings it was made with, so the preamble describes the record as acquired; its
  codes are made from the signals, deterministically from ``seed``. ``WAVFRM?``
  comes back at the bench's pace.
- **A log** (``log``) of every command, hang, recovery, run, stop, force, panel
  press, acquisition and waveform served, for the safety oracle.

A test control or an attribute set by a test changes the scope at once. Everything
is measured on ``clock``: the acquisition moves on with it, worked out whenever
anything looks (every entry point, and every property that reads it); replies wait
on it; a hung device ignores it.
"""

import errno
import itertools
import math
import os
import random
import re
import signal
import threading
import time
import zlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from fractions import Fraction
from pathlib import Path
from typing import Any, Literal

import numpy as np

from beamfind.config import UnitConfig
from beamfind.sim._tek_mso2000_screen import draw
from beamfind.sim._tek_mso2000_wire import (
    PREAMBLE,
    Call,
    Refused,
    Unit,
    nr3,
    parse,
    si,
    spellings,
    time_steps,
    truncate,
)
from beamfind.sim.kernel import SimDevice

MAKER = "TEKTRONIX"
MODEL = "MSO2024B"
FIRMWARE = "v1.56"
# *IDN?'s third field for a sim given no serial: a placeholder; a simulated unit takes
# its bench file's instrument_serial.
SERIAL = "C000000"
CONFIG_TOKEN = "CF:91.1CT"  # the fourth field's first token (bench, 2026-12-09)

NO_EVENTS = '0,"No events to report - queue empty"'  # bench, 2026-12-13
PENDING_EVENTS = '1,"No events to report - new events pending *ESR?"'
POWER_ON = (401, "Power on")
INTERRUPTED = (410, "Query INTERRUPTED")
UNTERMINATED = (420, "Query UNTERMINATED")
NOT_ACTIVE = 2244  # "Source waveform is not active; <the query>"

# Standard Event Status Register bits (p. 3-2).
QYE, DDE, EXE, CME, PON = 0x04, 0x08, 0x10, 0x20, 0x80

# How long a reply takes to be ready, by the long form of its header (by its first
# node only for the WFMOUTPRE queries, BY_FIRST_NODE), just over the slowest the
# bench saw: SET? 3.22 s (2.9 to 3.21 s, bench 2026-12-13 12:52Z to 16:20Z),
# HARDCOPY START 1.7 s (bench 2026-12-09), a WFMOutpre query 0.29 s (0.13 to
# 0.28 s) and the compositions 0.28 s (0.03 to 0.28 s).
REPLY_DELAY_S = {
    "SET": 3.22,
    "HARDCOPY": 1.7,
    "WFMOUTPRE": 0.29,
    "DATA:COMPOSITION:AVAILABLE": 0.28,
    "WAVFRM": 0.57,  # the first byte; the rest at TRANSFER_BPS (Transfer pacing)
}
# WAVFrm?'s rate after its first byte, in bytes a second: with the 0.57 s before it,
# the bench's 0.79 s for 125,000 points, 2.76 s for 1.25M at width 1 and 4.95 s at
# width 2 (454 and 505 kB/s overall; bench 2026-12-13 13:06Z and 13:29Z).
TRANSFER_BPS = 570e3
BY_FIRST_NODE = frozenset({"WFMOUTPRE"})  # every query below it takes its delay
# The silence after a restore, the slowest the bench saw: 10.74 s with the learn
# string's *RST (10.44 to 10.74 s, the slowest restoring into running, 13:06Z) and
# 8.74 s without it (13:30Z).
RESTORE_SILENCE_S = 10.74
RESTORE_SILENCE_NO_RST_S = 8.74
STALL_S = 60  # stall_after's real-time sleep

# The acquisition's timings, the slowest the bench saw (SIM_ASSUMPTIONS, Acquisition
# timing), each the default of a constructor parameter.
RESET_LAG_S = 0.46  # NUMACq drops this long after a RUN or a panel press
ZERO_LAG_S = 1.0  # and this long after a setting change, stopped or running
STALE_S = 1.4  # TRIGger:STATE? shows the previous state this long after a RUN
FILL_S = 1.5  # the pre-trigger fill takes PRE_DIVS divisions and this
COUNT_LAG_S = 0.67  # Sample only, from completion to NUMACq
LATE_COUNT_S = 0.17  # or by this long after a RUN, before the RUN zeroes it
FORCE_LAG_S = 0.27  # a force in READY triggers this long after it
ROLL_S = 0.66  # a roll run's first screen takes ROLL_DIVS divisions and this
REARM_S = 0.06  # a run's next acquisition re-arms in this and PRE_DIVS divisions
LINGER_S = 0.3  # after any stop, TRIGger:STATE? shows the last state this long
AUTO_WAIT_S = 0.1  # running in Auto, READY waits this long before triggering itself
PRE_DIVS = POST_DIVS = 5  # half a record: the centre's place from either end
TRIGGER_POSITION = 50.0  # % of the record before the trigger, the delay off (p. 2-169)
ROLL_DIVS = 10  # a roll Single takes a screen
ROLL_FROM_S = 40e-3  # in Auto, from this time/div up the scope rolls (bench 12:55Z)
NO_DATA = 0x80  # each code of a record cut short: -128 (bench 2026-12-13 13:06Z)
# What WAVFrm? sends when there is no recording (SIM_ASSUMPTIONS, No recording): how
# many points, a channel's time/div, and the lines' interval and first time.
PLACEHOLDER_POINTS = 100_000
PLACEHOLDER_TIME_SCALE = 10e-6
PLACEHOLDER_LINES_DT = 0.4e-9
PLACEHOLDER_LINES_ZERO = -500e-6
NOISE = (-1, 0, 0, 1)  # the codes' noise, drawn from the seed
NOISE_POINTS = 4093  # how many noise draws a channel's record repeats
SINE_STEPS = 1024  # a sine's table
PROBE_RATIOS = tuple(
    step * 10.0**power for power in range(-1, 4) for step in (1, 2, 5)
) + (10000.0,)
LINE_HZ = 60.0  # the line trigger's mains (the bench's)

MAX_SAMPLE_RATE = 1e9  # caps the 1.25x record at fast timebases (Record length)
TIME_SCALE_RANGE = (2e-9, 100.0)  # s/div (p. 2-170)
VOLTS_RANGE = (2e-3, 5.0)  # V/div at 1x (5 V: bench 2026-12-09; 2 mV: 12:52Z)
HOLDOFF_RANGE = (20e-9, 8.0)  # p. 2-315
HOLDOFF_STEP_NS = 4  # 25 ns read 24, and 125 read 124 (bench 2026-12-22)
POSITION_RANGE = (-4.0, 4.0)  # divisions (p. 2-103)
# Digitizing levels a division, by the data width (8 bits: 25; 16 bits: 6400): the
# bench's YMUlt is the scale over these, and its YOFf the position times them.
LEVELS_PER_DIV = {1: 25, 2: 6400}
TWENTY_MHZ = 20e6
# Full bandwidth by the model number's third digit: x00x, x01x and x02x.
BANDWIDTH_BY_DIGIT = {"0": 70e6, "1": 100e6, "2": 200e6}
AVERAGE_COUNTS = tuple(2**n for n in range(1, 10))  # 2 to 512 (p. 2-61)
NO_PROBE = "No Probe Detected"  # bench 2026-12-13 12:52Z
_DOUBLE_QUOTED = re.compile(r'"(?:[^"]|"")*"')  # a doubled quote is one quote

SIM_ASSUMPTIONS: list[str] = [
    (
        "Identity: *IDN? reads TEKTRONIX,<model>,<serial>,CF:91.1CT FV:<firmware>,"
        " with a space before its LF, as the MSO2024B's reply had."
        " Settled on the bench (2026-12-13 12:52Z)."
    ),
    (
        "Other models: the sim plays any model of the family with the channel count"
        " it is given, and takes full bandwidth from the model number's third digit"
        " (0, 1 and 2 for 70, 100 and 200 MHz); a channel number above the count is"
        " an unknown header. Only the MSO2024B has been on the bench. Not yet"
        " settled on the bench."
    ),
    (
        "Reply spellings: with headers off a reply is the bare value, in short words"
        " (SAM, RUNST, EDG, RIS, AUTO, LINE, RIB, NON), 0 or 1 for a switch,"
        " numbers in the scope's form (500.0000E-3, 0.0E+0, 1.0000, 20.0000E-9),"
        " CH<x>:BANdwidth? as a frequency, PRObe:ID:TYPE? quoted, and"
        " WFMOutpre:FILTERFreq? and analog record lengths as integers. Settled on the"
        " bench (2026-12-13 12:52Z)."
    ),
    (
        "Headers on: the bench always turned headers off first, so a new sim starts"
        " with them on, as does one after a power cycle. A headed reply puts the"
        " short-form header first (:SEL:CH1 0), as the learn string writes it;"
        " common commands never carry one. SET?, WAVFrm? and WFMOutpre? with"
        " headers on aren't modelled: the sim raises SimNotModelled. The other"
        " words a reply can hold (AVE, SEQ, NORM, FALL) are the short forms by the"
        " same rule. Not yet settled on the bench."
    ),
    (
        "Recognition: a header in the manual's short form (its capitals) or long"
        " form, in any case, with or without a leading colon. Any other spelling,"
        " a header the sim doesn't model, or a set form of a query-only header (or"
        " the reverse) does nothing and queues 113, 'Undefined header', or 100,"
        " 'Command not allowed', with the header as received; a query so refused"
        " gets no reply. Not modelled at all: *CLS, *OPC, BUSY?, DESE, *ESE,"
        " VERBose, CURVe? and most headers outside the typed tools"
        " and the learn string. Not yet settled on the bench."
    ),
    (
        "Arguments: keywords in short or long form; ON, OFF or a number for a"
        " switch; plain numbers. Errors: an unknown keyword 141 (the bench saw 141"
        " for a bus type on 2026-12-09), a non-number 104, a value outside the"
        " manual's set 222 (ACQuire:NUMAVg not a power of two from 2 to 512,"
        " analog DATa:WIDth other than 1 or 2, a record length other than 100000, 125000,"
        " 1000000 or 1250000), too many arguments 108 and none 109. The values"
        " modelled for analog include CH1 to CH4 (and LINE for the trigger),"
        " RIBinary, SAMple and AVErage. Not yet settled on the bench."
    ),
    (
        "Rounding: CH<x>:SCAle keeps three significant digits, truncated (p. 2-108),"
        " within 2 mV to 5 V a division at the probe's gain of 1 (5 V: the bench,"
        " 2026-12-09); time/div snaps to the nearest 1, 2, 4 step from 2 ns to 100 s;"
        " holdoff is held to 20 ns to 8 s (p. 2-315), and a channel's position to"
        " 4 divisions either way (p. 2-103); a bandwidth number rounds"
        " geometrically to 20 MHz or full. Keep in-range offsets and delay."
        " On 2026-12-19 the trigger level rounded to V/div divided by 25 and"
        " stopped at ±123 steps (2.5 V became 0.492 at 0.1 V/div, 0.5 became"
        " 0.52 at 1 V/div, and 1.4 became 1.44 going from 5 to 2 V/div)."
        " On 2026-12-23 those limits moved with CH1's position at 1 V/div: 3 V"
        " became 0.92 V at 4 divisions and 1.92 V at 3, and came back to 3 V at"
        " -4, so the scope remembers the level it was sent. Assume that holds only"
        " for a move, not for a new scale, offset or gain."
        " Assume ties round away from zero and limits follow the displayed"
        " centre with offset and position (p. 2-102). Assume steps stay"
        " anchored at zero volts and each shifted limit rounds inward to"
        " a whole step. Not yet settled on the bench. Sweep both signs"
        " through half steps and screen edges with"
        " shifted traces, and read settings either side of rounding boundaries."
    ),
    (
        "Channel limits: on 2026-12-19 changing gain kept input V/div (CH1"
        " 0.5 to 5 at gain 0.1, CH3 1 to 0.1 at gain 1). Keep input offset too."
        " Ratio 2.8 became 2 without an event, and 1, 2 and 10 held. Assume the"
        " nearest 1-2-5 ratio in log space from 0.1x to 10000x. Scale clips at"
        " 2 mV to 5 V/div input. Offset clips at ±1 V through 200 mV/div and"
        " ±25 V above (pp. 2-102, 2-105). Assume 222 for explicit out-of-range"
        " offsets. Not yet settled on the bench. Sweep the ratio boundaries"
        " and endpoints with nonzero offset, then try writes beyond both bands."
    ),
    (
        "Saved channels: SET? gives PRO:GAIN before OFFS, then POS and SCA"
        " (2026-12-12 and 2026-12-13). Restores at 1 V/div brought 20 V back as"
        " 2 V on CH1 at gain 0.5 (2026-12-19) and 1.5 V as 1 V on CH2"
        " (2026-12-22). Apply OFFS at the saved gain and the reset scale's input"
        " limit of 1 V. An offset written again on the stopped scope after a"
        " restore kept the record and zeroed the count (2026-12-22, one try)."
        " Keep extra saved digits and avoid truncating scales twice. A later"
        " reset or failed unit cancels a pending RUN. Not yet settled on the"
        " bench. Restore fine settings with and without *RST, then interrupt"
        " replay at each channel item and read back settings and run state."
    ),
    (
        "Record length: the scope takes 1.25 times the nominal length (125000 for"
        " 100000, 1250000 for 1000000) unless that would sample faster than 1 GS/s,"
        " and then the nominal length. The bench saw 125000 at 40 ms and 1 ms a"
        " division, 1250000 at 1 ms, and 100000 points at 10 us; the rule between"
        " is the sim's. Not yet settled on the bench."
    ),
    (
        "Digital settings: D0 through D15. Each pod of eight shares THRE, TRIG:A:LEV"
        " and LOGI:THR. TTL reads 1.4000, ECL -1.3000, ±25 clamps silently to ±20,"
        " 2.48 holds, 2.51 becomes 2.52 and 0.013 becomes 20 mV. Labels of 30 and"
        " 31 characters, spaces and apostrophes survived (Prog p. 2-145 says 30)."
        " Stopped, D0 on moved control from CH1 to D0 without starting acquisition."
        " Off moved it back. Toggling a line kept the trace and NUMACq. "
        "Settled on the bench (2026-12-21)."
    ),
    (
        "Digital defaults: assume the 2026-12-21 MSO settings on every MSO and"
        " after reset (lines off, empty labels, TTL). DPO has no lines and rejects"
        " digital headers with 113. Assume nearest 20 mV with ties away from zero,"
        " and analog label rules with 151 for embedded quotes or over 31 characters."
        " Give control to the last enabled input and fall back to the first on"
        " (CH1 if none). Line selection restarts a run. Threshold writes follow"
        " analog level changes. Labels and control alone leave acquisition alone. "
        "Not yet settled on the bench."
    ),
    (
        "Digital timebase: on 2026-12-21 at 100k the bench read 100k at 1 GS/s"
        " for 10 ns and 1 us/div, at 1M also for 100 us/div, with D0-D7 on."
        " All sixteen halved both numbers there. Slower settings matched the"
        " longer analog lengths. Both digital queries gave NR3. Infer the same"
        " halving whenever both pods have any line on at the 1 GS/s ceiling,"
        " otherwise keep the full length. On 2026-12-22 a half record came: 500000"
        " samples beside a channel's 1000000. At 2 ns/div, D0 alone gave 50000"
        " samples 2 ns apart, also beside CH1's 100000 at 1 ns from -50 us. The sim"
        " halves nothing for one pod, so its lines are 1 ns apart there. "
        "Not yet settled on the bench."
    ),
    (
        "Digital transfer: DIGital reads DIG and selects width 4. Width 1 or 2"
        " gives 528 and ESR 16. Selecting DIG left COMPOSITE_YT in place."
        " Sample and Average offer SINGULAR_YT. RPBinary reads RPB. With"
        " SINGULAR_YT and FULL, WAVFrm? gave 32-bit words (MSB first for"
        " RIB and RPB, LSB first for SRI and SRP), State, multiplier 1,"
        " zero offsets and filter, and an integer length (125000 or 1250000)."
        " D0 and D8 appear at bits 0 and 8 even with their pod off. D8 alone"
        " enabled also worked. Edge Singles completed on D0 and D8. Every"
        " acquisition records all sixteen lines, on or off. With D0 turned on"
        " only after the record, the transfer gave that record's D0, and the signals"
        " of D7, D8 and D15, which were still off. Its interval is the record's, even"
        " after a change of time/div (80 ns from 1 ms/div, with 0.2 ms/div since)."
        " 1250000 samples took 7.5 s. An averaged channel read"
        " first, then D0, went well. "
        "Settled on the bench (2026-12-21 and 2026-12-22)."
    ),
    (
        "Digital safety: with no line on, assume the off-channel hang and events"
        " for AVAILable?, WFMOutpre queries and WAVFrm?. Untested with all lines off"
        " on 2026-12-21. Assume analog width returns on leaving DIG and source"
        " changes keep composition and encoding. Accept RPB on any source since"
        " SET? puts encoding first. The bench explicitly wrote RIB for analog."
        " Raise SimNotModelled for analog WFMOutpre or WAVFrm? with RPB."
        " Model only RIB and RPB for DIG. For digital WAVFrm? require SINGULAR_YT"
        " and FULL (Prog p. B-2). Raise SimNotModelled for any other combination"
        " since the bench never fetched one. Reject widths other than 4 with 528."
        " Single-line sources raise SimNotModelled. The unqualified LEVel?"
        " is modelled only for digital edge sources. "
        "Not yet settled on the bench."
    ),
    (
        "Digital samples: infer Dn at bit n for every line, enabled or not"
        " (Prog pp. 2-130 to 2-131, only D0 and D8 isolated on 2026-12-21)."
        " Leave bits 16 to 31 zero, including the unmodelled analog logic bits."
        " Use distinct 0 to 3.3 V square waves or scripted voltages. High means"
        " strictly above threshold. Assume either edge triggers at its sample,"
        " even if hidden, with no skew. On 2026-12-22 edges came 2 to 4 ns before"
        " the trigger, and D0 trailed the same signal on a channel by 8 ns."
        " Assume a digital edge Single in Auto"
        " still waits at slow timebases instead of rolling. Changing to or from"
        " a digital edge source follows the level restart and count rules."
        " Sample zero is READY for a script and point zero for acquire()."
        " For a force latched in ARMED, assume sample zero falls at fill"
        " completion when the force triggers. The bench on 2026-12-21 did"
        " not check digital alignment under force."
        " Centre the digital span using its own interval and the same delay or"
        " trigger position. Use the last displayed acquisition, also in Average,"
        " zeros if absent or interrupted, and the usual slicing and byte pacing."
        " An Average cut partway has real data in its lines (2026-12-22, cut at 4"
        " of 16 and read after a change to Sample). Assume it is the last whole"
        " acquisition's. "
        "Not yet settled on the bench."
    ),
    (
        "Messages: units chained with ';' follow the compound-header rule (a header"
        " without a leading colon continues the previous one's path) and run in"
        " order; the first that fails queues its event, and it and the units after"
        " it are dropped, with no reply. The bench saw a refusal only in a first"
        " unit. Not yet settled on the bench."
    ),
    (
        "Events: *ESR? reads the event register as a number and clears it; ALLEv?"
        ' returns code,"text" pairs and empties the queue, 0,"No events to report -'
        ' queue empty" when there are none. The codes and texts: 100 "Command error;'
        ' Command not allowed; :SET " (ESR 32), 2244 "Source waveform is not active;"'
        " with the query, and 420 Query UNTERMINATED (ESR 20 together), 410 Query"
        " INTERRUPTED (ESR 4), 401 Power on (ESR 128). Settled on the bench"
        " (2026-12-13 12:52Z, 13:06Z, 13:10Z and 13:13Z)."
    ),
    (
        "Event details: ALLEv? returns only the events the last *ESR? summarized;"
        ' later ones read 1,"No events to report - new events pending *ESR?" until'
        " the next *ESR?, which drops any it summarized before that weren't read"
        " (p. 3-5, in the firmware's spelling of the empty reply). The bench always"
        " read *ESR? first. Other texts are the sim's, '<message>; <header>'. The"
        " 2026-12-19 start-up reply exceeded 4096 bytes. Pending and readable"
        " events share 128 slots (p. 3-4). Further events replace slot 128 with"
        " 350 Queue Overflow. If slot 128 was already readable, a second *ESR?"
        " before ALLEv? discards that entire unread group, including 350"
        " (p. 3-5). If the slot was pending, the second read makes that group"
        " readable instead. The driver pairs each *ESR? with ALLEv?. Not yet"
        " settled on the bench. Queue 129 errors with the first *ESR? after"
        " 64 or 128 errors and compare draining before and after a second *ESR?."
    ),
    (
        "Interrupted replies: a message arriving while part of a reply is unread"
        " drops the rest and queues 410 Query INTERRUPTED (a WAVFrm? read in part,"
        " then *IDN? after a reopen; a SET? read in one transfer, 2026-12-09)."
        " Settled on the bench (2026-12-09 and 2026-12-13 13:13Z)."
    ),
    (
        "A reply still coming is dropped the same way by a new message, with 410."
        " Not yet settled on the bench."
    ),
    (
        "SET?: a short-form learn string of about 9 kB starting *RST;:ACQ:STOPA"
        " <stop-after>;STATE <0|1>;, with compound headers and no :SET, carrying"
        " :HEAD, :LOC and :ALI, with the same headers read stopped or running, in"
        " 2.9 to 3.21 s (the sim takes 3.22 s). The sim's string holds only the"
        " settings it models, in the bench's order and spellings. Settled on the"
        " bench (2026-12-13 13:06Z). Its :ACQ group carries NUME INFI between"
        " MOD and NUMAV, as every bench record does (settled, 2026-12-12 and"
        " 2026-12-13). The sim always sends INFI, accepts only that value back"
        " in a restore (anything else refuses with 141) and has no NUMEnv"
        " query: the stricter guess, as the bench hasn't shown other values."
    ),
    (
        "Digital setup: SET? groups THRE and LAB before horizontal settings,"
        " D selections before CONTRO, and logic clock source and edge before"
        " D inputs. Pod thresholds appear also under LEV, LOW, LOGI:THR and"
        " SETH:THR. "
        "Settled on the bench (2026-12-21)."
    ),
    (
        "Digital replay: assume the 2026-12-21 learn order on every MSO, with"
        " the existing analog restore rules and timing. Accept LOW and SETH:THR"
        " aliases only within the replayed setup. Assume event 113 outside it,"
        " even for writes appended to a restore. The bench never sent the aliases"
        " separately. For analog-only setups with default lines omit the"
        " redundant SETH group to keep :SET out of the text. The bench included"
        " it even then. On 2026-12-22 SET? with the data source on DIGital went as"
        " with a channel, with lines on and off. A setup that holds DIGital hasn't been"
        " replayed. Assume that goes as with a channel too. Check by"
        " replaying one. "
        "Not yet settled on the bench."
    ),
    (
        "Restore: a learn string sent back with a leading :SET is refused whole"
        " (event 100, ESR 32, nothing applied, an answer at once). Sent as read it"
        " applies, and nothing answers for 10.4 to 10.7 s with the *RST or 8.7 s"
        " without (the sim takes the slowest seen, 10.74 s and 8.74 s);"
        " one carrying STATE 0 leaves the scope stopped with the same record and"
        " count, with no events; one carrying STATE 1 comes back running. Settled"
        " on the bench (2026-12-13 13:06Z and 13:30Z)."
    ),
    (
        "Restore details: the longer silence follows any message with *RST in it,"
        " the shorter one a message without *RST that sets every header of the sim's"
        " learn string except labels and optional SETH copies. Others bring none."
        " Messages during the silence take effect at once and their replies come"
        " when it ends. A"
        " *RST resets CH1 to 100 mV/div (2026-12-19) and otherwise uses the"
        " new sim's settings. It leaves the run state, the record,"
        " headers, the lock and the events. A restore's settings neither zero the"
        " count nor restart a run; its STATE 1 takes effect once the rest of it has"
        " applied, so a run it starts takes the setup it restores, while STATE 0"
        " stops the scope where it stands in the string; and it cancels a"
        " zeroing still to come: the bench changed V/div 0.08 s before one, and the"
        " count read 1 after it (13:30Z). Not yet settled on the bench."
        " Read every setting after a bare reset and time queries during replay."
    ),
    (
        "Labels: CH<x>:LABel takes one double-quoted string (Prog 2-101), a"
        " doubled quote inside it one quote, and a ? or ; inside it the label's;"
        " CH<x>:LABel? reads it back in double quotes. Its errors: no string 109,"
        " a second string 108, the query with an argument 108, a value not in"
        " double quotes (single quotes included) 104, and a string holding a byte"
        " outside printable ASCII (space to ~) 151 'Invalid string data', the"
        " stricter guess, as the bench never set a label; a refused label stays"
        " as it was. A new sim's labels are empty, and *RST empties them as it"
        " resets the other modelled settings. SET? carries each channel's label"
        " after the channels' scales and before :TRIG:A:MOD, where the bench's"
        ' header order has them (2026-12-12; it read only empty ones, :CH1:LAB "").'
        " Moving or omitting labels leaves offset clipping and the shorter"
        " silence without *RST unchanged. To settle: set CH1's label to plain text, then to text"
        " holding a doubled quote, a ? and a ;, and read CH1:LAB? and SET? each"
        " time; send labels holding a tab, 0x7F and 0x80, each followed by"
        " :CH2:SCA 1, and read *ESR?, ALLEv?, CH1:LAB? and CH2:SCA?; set a label,"
        " send *RST and read CH1:LAB?; restore a learn string from CH2 at 1 V/div"
        " with a 25 V offset, its labels moved before :ACQ:STOPA and then after"
        " its last unit, and read the offset back. Not yet settled on the bench."
    ),
    (
        "Screenshots: SAVe:IMAGe:FILEFormat and HARDCopy:INKSaver read PNG and 1, as"
        " found; HARDCopy START answers a bare PNG of 480 x 234 (8-bit RGB, no block"
        " header) and a trailing LF, in 1.7 s, the slowest seen (2026-12-09; about"
        " 1 s on 2026-12-13), whether running, stopped or armed. Settled on the"
        " bench (2026-12-09 and 2026-12-13 13:33Z)."
    ),
    (
        "Screenshot details: the PNG is the sim's own drawing, not the scope's"
        " layout: a graticule and the channels that are on, as the record on screen"
        " holds them, with their scales. Nothing else that the scope shows is on it,"
        " digital lines included. HARDCopy START in"
        " BMP or TIFF isn't modelled: the sim raises SimNotModelled. Not yet settled"
        " on the bench."
    ),
    (
        "WFMOutpre on an off channel: WFMOutpre:XZEro? with DATa:SOUrce on a channel"
        " that is off gets no reply, the device hangs, and events 2244 (with the"
        " query as sent) and 420 wait in the queue. Settled on the bench (2026-12-13"
        " 13:10Z)."
    ),
    (
        "Other queries on an off channel: every other WFMOutpre query, WFMOutpre?"
        " and WAVFrm? hang the same way. The bench tried only XZEro?. Not yet"
        " settled on the bench."
    ),
    (
        "A late reply: a read that finds the late reply of a read that timed out"
        " throws it away (the kernel's wrong-bTag case) and the device hangs, with"
        " no event. Settled on the bench (2026-12-13 13:36Z)."
    ),
    (
        "An unanswered read: a read with nothing coming hangs the device and queues"
        " 420, as after the off channel's query, the bench's only such read. Not yet"
        " settled on the bench."
    ),
    (
        "Recovery: a hung scope stayed hung through 20 s of waiting and a rebind of"
        " the usbtmc driver; re-authorizing its USB device brought it back as a new"
        " connection, with its settings and event queue kept, each time. Settled on"
        " the bench (2026-12-13 13:10Z and 13:36Z)."
    ),
    (
        "Hung writes: after a hang the scope took the next write, whose read then"
        " timed out, and every write after that timed out after the descriptor's"
        " timeout (the kernel logged -110), through a reopen and a rebind of the"
        " driver, until a re-authorization. Settled on the bench (2026-12-13 13:10Z"
        " and 13:36Z)."
    ),
    (
        "Hang details: a hung sim sends nothing and drops the one message it takes;"
        " neither waiting, a replug nor a re-authorization that leaves it hung gives"
        " it another; it stays hung through a replug; a re-authorization also keeps"
        " the record; reauthorize_recovers=False is the branch in which a"
        " re-authorization re-enumerates the device but leaves it hung. Not yet"
        " settled on the bench."
    ),
    (
        "A clear: a USBTMC clear times out and hangs the scope until a power cycle,"
        " which a re-authorization doesn't end, and its writes then fail at once"
        " (the endpoint stalled, -32); a status-byte read does the same. The bench"
        " saw it once, a clear sent while a reply was pending (2026-12-09); the sim"
        " does it for every clear. Not yet settled on the bench."
    ),
    (
        "An unavailable composition: analog RIB WAVFrm? with a DATa:COMPosition that"
        " DATa:COMPosition:AVAILable? doesn't list replies, with no hang and no"
        " event of its own. Settled on the bench (2026-12-13 13:13Z)."
    ),
    (
        "Waveform replies: analog RIB WAVFrm? answers the 19 fields in the bench's"
        " formats, the block and an LF; the WFMOutpre queries answer one field each,"
        " the record's for a channel in it. YOFf is the channel's position in"
        " digitizing levels, as the bench's CH3 and CH4 read (13:06Z), and"
        " WFMOutpre:FILTERFreq? FilterVu's frequency, which the sim doesn't model"
        " and leaves at full bandwidth (the bench's 200000000 for CH2 with its"
        " 20 MHz limit, 13:06Z). An unavailable composition's codes are the same as"
        " an available one's. DATa:COMPosition:AVAILable? reads COMPOSITE_YT,"
        "COMPOSITE_ENV in Sample except after a cut or READY stop. Average"
        " showed SINGULAR_YT at width 2 on 2026-12-19 (p. B-2). Not yet settled"
        " on the bench. Compare unavailable data and FilterVu at both widths."
    ),
    (
        "Transfer times: WAVFrm? took 0.75 to 0.96 s for 125,000 points (0.79 s"
        " mostly; the slowest after a restore), 0.75 s for 100,000, 2.73 to 2.76 s"
        " for 1.25 million at width 1 (454 kB/s overall) and 4.95 s at width 2"
        " (505 kB/s); the first 64 KiB of one came in 0.68 s. Settled on the bench"
        " (2026-12-13 13:06Z, 13:13Z and 13:29Z)."
    ),
    (
        "Transfer pacing: the sim's WAVFrm? sends its first byte after 0.57 s and"
        " the rest at 570 kB/s, in transfers of the size each read asks for, which"
        " gives 0.79 s for 125,000 points, 2.76 s for 1.25 million at width 1 and"
        " 4.96 s at width 2: a fit to the bench's times, not its slowest after a"
        " restore. Not yet settled on the bench."
    ),
    (
        "Power cycle: the settings survive and the acquisition doesn't. Settled on"
        " the bench (2026-12-09)."
    ),
    (
        "Power-cycle details: the sim comes back stopped, with no record, a count of"
        " 0, headers on, the lock as it was, and an event queue holding only 401"
        " (ESR 128); a hang of any cause ends. Not yet settled on the bench."
    ),
    (
        "A new sim: the settings the bench found (CH4 on at 5 V a division, CH1 to"
        " CH3 off, CH3 and CH4 at -2 and -0.06 divisions, 40 ms a division with a"
        " 100k record, an edge trigger on the line in Auto, rising, 20 ns holdoff,"
        " DATa:SOUrce CH4), the first channels of them for a smaller model; but"
        " stopped with no record, quiet analog channels, live mains, headers on,"
        " the panel unlocked and 401 queued. Not yet settled on the bench."
    ),
    (
        "The panel lock: LOCk? reads NON or ALL; UNLock ALL and LOCk NONe release"
        " it, LOCk ALL sets it, and a test may set it. A learn string carrying"
        " :LOC NON releases it too: the bench's restores carried :LOC NON, but the"
        " panel was never locked before them. The bench has read only NON. Not yet"
        " settled on the bench."
    ),
    (
        "Counting: on 2026-12-13 NUMACq dropped to 0 within 0.1 to 0.5 s of"
        " a RUN, before the Single ended. In Sample the count can still be 0"
        " at STATE 0 before"
        " rising to 1. On 2026-12-19 in Average at 400 ns/div with a 1 MHz"
        " trigger, polls about 150 ms apart showed"
        " 5, 7, 10, 13 and 16, ARMED at 5 and STATE 0 at 16. With a 0.5 s delay the"
        " final count was 4 at STATE 0. Running, the scope counts"
        " each acquisition, and a stop keeps the count. A count still to come"
        " when the next RUN arrives can land after it, before the RUN's zeroing"
        " takes it to 0 ([0.115, SAV, 0], [0.179, SAV, 1], [0.458, SAV, 0])."
        " Assume every Average acquisition counts immediately on completion,"
        " whether triggered or forced. Not yet settled on the bench. Poll"
        " NUMACq and STATE closely across each completion in both cases at"
        " fast and slow timebases to measure any lag."
    ),
    (
        "Trigger states: a Single reads ARMED while it fills the pre-trigger part,"
        " READY once it waits (1.0 to 2.5 s after the RUN at 1 ms to 0.2 s a"
        " division), and TRIG once triggered. For up to about 1.4 s after a RUN,"
        " TRIGger:STATE? can still show the previous acquisition's state, a READY"
        " included after a Single stopped in READY. Once stopped: after a Single"
        " ended, its last state (TRIG, or READY after a quick force) showed for"
        " 0.06 to 0.27 s before SAV; after a remote STOP in READY, READY read within"
        " about 70 ms of it; after a stop from the panel's Run/Stop in READY, SAV"
        " read at once. In Average, TRIG appeared between four forces on"
        " 2026-12-13 at a fast timebase. On 2026-12-19 a centred 1 MHz"
        " trigger gave ARMED at count 5 of 16 at 400 ns/div. With a 0.5 s"
        " delay READY also appeared. Show ARMED through natural Average"
        " re-arm and pre-trigger refill. After a force keep TRIG for re-arm"
        " and assume ARMED during the refill only if it takes longer than"
        " a 0.1 s poll. Check by polling the trigger state and count between"
        " forces at slow timebases. Not yet settled on the bench."
    ),
    (
        "Auto and roll: an analog Single in Auto at 1 ms/div with nothing to trigger"
        " on waited at READY; at 40 ms a division and slower the running scope"
        " rolled (AUTO), and a Single completed in about 1 s with no trigger."
        " Settled on the bench (2026-12-13 12:55Z)."
    ),
    (
        "Forces: with edge triggering, TRIGger FORCe in READY completed a Single within 0.15 s at 1 ms a"
        " division; sent while ARMED, it acted when the fill ended; in Average 4"
        " with nothing to trigger on, four forces took the count through 1, 2, 3"
        " and 4; none queued an event. Settled on the bench (2026-12-13 13:06Z and"
        " 13:29Z)."
    ),
    (
        "Stopped changes: while stopped, the trigger mode, the slope, a channel"
        " turned on, V/div and time/div each zero NUMACq a moment after the write"
        " (one read straight after a V/div change still showed 1), and the scope"
        " stays stopped with its record. A change of acquisition mode zeroes it"
        " within about a second, and a sooner read still shows the old count."
        " A fetch, the DATa writes and HEADer OFF"
        " leave the count alone, and a restore keeps it. Settled on the bench"
        " (2026-12-13 12:53Z, 13:29Z and 13:30Z, and 2026-12-22)."
    ),
    (
        "Stop in READY: both Singles left NUMACq 0 and only COMPOSITE_YT."
        " On 2026-12-13 13:06Z the new data began with -128. On 2026-12-19"
        " the previous trace survived byte for byte. Default to that harder"
        " case because the data looks valid. keep_ready_record=False selects"
        " the placeholder (No recording), as cancelled arms gave on 2026-12-22,"
        " and on 2026-12-23 after 10 s and 40 s, each after a good record."
        " Not yet settled on the bench. Repeat with the same prior trace at"
        " different times in READY to isolate the cause."
    ),
    (
        "No recording: on 2026-12-22 a Single that ended before one acquisition was"
        " complete left an empty screen and count 0, after the panel's Run/Stop and"
        " after a remote STOP in READY. WAVFrm? then sent a placeholder, whose times"
        " were the same at every time/div and record length tried. CH1: 100000"
        " points, 1 ns apart, from -50 us, all off the scale, at the V/div set now."
        " D0: 100000 points, 0.4 ns apart, from -500 us, all high."
        " Settled on the bench (2026-12-22)."
    ),
    (
        "No recording, guesses: the 2026-12-13 13:06Z reply had the same shape and"
        " began with -128, so take -128 throughout, all sixteen lines high, zeros"
        " in the digital word's upper half and 10 us/div in both descriptions."
        " A channel was offered as COMPOSITE_YT or as SINGULAR_YT, and what decides"
        " it isn't known: placeholder_composition says which. Assume a continuous"
        " run stopped before its first acquisition with nothing on screen does the"
        " same, and that a channel turned on later answers as after any record."
        " A trace kept after a stop in READY (Stop in READY) isn't a placeholder."
        " Not yet settled on the bench. Read whole replies for a channel and the"
        " lines after each kind of stop, with and without an earlier record."
    ),
    (
        "USB replug: continuous acquisition carried on (NUMACq 65 to 3117)."
        " A waiting Single stayed READY with zero count and unchanged settings."
        " Settled on the bench (2026-12-19)."
    ),
    (
        "Records as acquired: after V/div or time/div changed while stopped,"
        " WAVFrm? returned the same data and the same preamble as before; a channel"
        " turned on after the record answers with a preamble of its settings now."
        " The same after CH1's position moved from 0 to 2 divisions, by a restored"
        " setup: YOFf stayed 0 and the volts the same, though the trace on the"
        " screen moved. A new record there had YOFf 50, and its volts were right."
        " Settled on the bench (2026-12-13 13:29Z and 13:41Z, and 2026-12-23)."
    ),
    (
        "Panel presses: Force Trig while waiting in READY is a remote force (the"
        " same states, count and WFId); Single while waiting re-arms (READY, ARMED,"
        " READY, the count staying 0); Single while stopped starts a Single;"
        " Run/Stop pressed twice runs, then stops; no press queues an event."
        " Settled on the bench (2026-12-13 16:18Z and 16:20Z)."
    ),
    (
        "Acquisition timing: each the slowest the bench saw. NUMACq drops 0.46 s"
        " after a RUN or a panel press (as late as 0.41 to 0.46 s, 13:30Z) and"
        " 1.0 s after a setting change, stopped or restarting a run (anywhere from"
        " 0.05 to 1.0 s, 13:29Z), and counts Sample 0.67 s after it ends"
        " (the bench's count came within about 0.53 to 0.62 s of the end: a forced"
        " Sample Single at 13:29Z read 0 at 0.16 s and 1 at 0.67 s after the force,"
        " having ended within 0.15 s of it);"
        " a count still to come when a RUN arrives lands at most 0.17 s after the"
        " RUN, before its zeroing (the bench's landed between 0.115 and 0.179 s"
        " after a RUN sent within about 70 ms of the end, 13:30Z). TRIGger:STATE?"
        " shows the previous state for 1.4 s after a RUN (ARMED first at 1.249 to"
        " 1.416 s, 13:30Z), and the last for 0.3 s after any stop, a Single's end,"
        " a STOP or a panel press alike (the bench's longest, 0.27 s, followed an"
        " end; its stops showed less), so a stale READY at the next RUN"
        " shows only if the RUN comes within those 0.3 s. With delay on,"
        " the record centre falls at the delay from the trigger. On 2026-12-19"
        " a remote Single at 1 s/div reached READY after 1.38 s with 5 s delay"
        " (no pre-trigger fill) and 5.99 s with zero delay (5 s before the"
        " trigger). This confirms the delay's effect on fill time. Allow the"
        " part before the trigger plus 1.5 s, the slowest overhead seen"
        " (2026-12-13 13:30Z, READY at 2.399 and 2.508 s at 0.2 s/div)."
        " The rest fills after the trigger. With delay off, assume the"
        " trigger_position"
        " parameter (default 50) is the percentage of the record before the"
        " trigger (pp. 2-167 to 2-169). Check at both ends with delay off."
        " A force in READY triggers 0.27 s later (TRIG by 0.268 s at 0.1 s a division, 16:18Z;"
        " at 1 ms a division a forced Single ended within 0.15 s). A roll Single"
        " takes 10 divisions and 0.66 s (1.06 s at 40 ms a division; the bench's"
        " 1.055 s, 12:55Z). A run's further acquisitions re-arm in 0.06 s and the"
        " pre-trigger part of the record (Average 16 at 1 ms a division took about 75 ms each)."
        " For Average the 2026-12-19 fit uses two points. Keep 60 ms plus"
        " pre-trigger fill for the centred 1 MHz case. With delay on and no"
        " pre-trigger part allow another 90 ms before a further edge, giving"
        " about 0.65 s per acquisition with 0.5 s delay. Poll across delays"
        " around the end of the pre-trigger fill to check the fit."
        " Assume the scope ignores further"
        " forces while a trigger is pending or during the post-trigger fill."
        " To check the spacing, force Average 4 at 40 ms and 1 s a division,"
        " comparing 0.4 s gaps with ten divisions plus 0.35 s. Track NUMACq"
        " through completion. Not yet settled on the bench."
    ),
    (
        "Triggering: analog edge triggers fire at each crossing of the source's"
        " level with the slope: a sine's (amplitude_v is its peak), never a steady"
        " or absent signal's, and the line's 60 Hz at its zero crossings, whatever"
        " the level; a channel coupled to GND never triggers; holdoff is ignored."
        " A Single in Auto waits for a trigger below 40 ms a division; running in"
        " Auto, READY waits 0.1 s for one before the scope triggers itself (AUTO,"
        " an untriggered record); in Average the scope doesn't roll. Not yet"
        " settled on the bench."
    ),
    (
        "Logic settings: LOG, class LOGIC, function AND, X or HIGH, clock NON"
        " or D8 and edge RIS, conditions TRU, MORET and LESST. DELT, LESSL and"
        " MOREL read together, initially 8 ns. The bench saw 1 ns become 2 ns,"
        " 20 s become 4 s, both silently, unlike the 39.6 ns to 10 s range in Prog"
        " p. 2-322. The limit rounds to the nearest whole ns: 2.5 read 3, 11.5 read"
        " 12 and 123.4 read 123. The holdoff has 4 ns steps: 25 ns read 24, and 125"
        " read 124. D8 still read HIGH once made the clock, and X"
        " written to it then, with the trigger on edge, took. LOW written to"
        " D8 as the clock brought no event. The bench read D8 only after clearing"
        " the clock, and it read X, so two rules fit: the write is ignored while D8"
        " is the clock, or D8 becomes X as the clock clears. A saved state trigger,"
        " whose clock comes before D8 X, came back exactly, its clock included."
        " Settled on the bench (2026-12-21 and 2026-12-22)."
    ),
    (
        "Logic firing: a pattern that is TRUe fires as it starts (D8 fell 4 ns before"
        " the trigger), and a state trigger at the clock's edge (2 ns before), with"
        " the pattern line low. MOREThan fires when the pattern ends, if it lasted"
        " longer than the limit, not when the limit passes: with 200 us, D8 rose 2 ns"
        " before the trigger. With a limit longer than the pattern ever lasted, it"
        " never fired. LESSThan fires there too, if it was shorter: a pattern of"
        " 0.51 ms fired 16 ns after its end with 0.7 ms, and not with 0.3 ms. A"
        " limit left behind doesn't stop a state trigger. On a GPIB bus two state"
        " triggers fired at the first clock edge that matched, 8 ns before the"
        " trigger with 8 ns samples."
        " Settled on the bench (2026-12-22 and 2026-12-23)."
    ),
    (
        "Logic triggering: never infer a match. Suppress roll and Auto."
        " Only script_logic_trigger supplies a logic event, once, as a match that"
        " starts at the named sample from READY. With MOREThan and LESSThan the"
        " lines' own signals say when it ends. Assume a pattern exactly as long as the"
        " limit doesn't fire."
        " Prog p. 2-294 describes force in READY for any"
        " trigger type and says it is ignored otherwise. The bench saw an edge"
        " force latch in ARMED on 2026-12-13. Assume remote and panel forces"
        " under logic act just as for edges, including that latch. A force"
        " leaves the scripted event pending for the next acquisition."
        " Assume LOW, FALL and any digital clock (Prog pp. 2-320 to"
        " 2-321), analog inputs X only, and one time clamped to 2 ns through"
        " 4 s. Setting the clock line's input at the panel clears the clock (user"
        " manual p. 68). Assume any remote write of it reads X at once and"
        " leaves the clock set. Check by storing HIGH on D8, making it the clock,"
        " writing LOW and reading both back. Treat changes, and such"
        " writes, as level writes"
        " for restarts and counting. Keep the existing edge timings"
        " for fills and counts. A pending script lasts until it fires or is replaced."
        " Assume that the holdoff rounds down, at any length. Check with 27 ns. "
        "Not yet settled on the bench."
    ),
    (
        "Other changes: the level, the offset, the coupling and the position zero"
        " NUMACq while stopped as the settled changes do; any write of these does,"
        " even of the value already set, and turning a channel off doesn't. A"
        " change during a run starts the run over. On 2026-12-19 a waiting"
        " panel Single at 1 s/div restarted on Sample to Average and NUMAVG"
        " 4 to 8. Both showed stale READY, ARMED, then READY with count 0."
        " Assume every such write restarts a waiting Single, and a new mode any run."
        " Once on 2026-12-22, after Sample to Average in a run triggered twice a"
        " second, the count stayed 0 and the trigger READY for over 4 s. The sim"
        " doesn't do that. Assume the same mode again leaves a stopped count alone."
        " Check identical writes in each phase."
        " Model restarts with the count zeroing 1.0 s later"
        " and the previous state showing again for 1.4 s; a RUN while running and a"
        " panel Single do the same, with the count zeroing 0.46 s later. Since"
        " gain preserves input settings (2026-12-19), conservatively count any"
        " actual gain change as a vertical change. Check NUMACq after changing"
        " gain both stopped and running. On a trigger-mode"
        " change mid-Single, keep showing the previous state through the new fill"
        " so no new ARMED gives the restart away. To check, switch Normal to Auto"
        " in READY and poll the state and count above and below 40 ms/div. Not yet"
        " settled on the bench."
    ),
    (
        "Stops and runs: a continuous run keeps its last complete trace and"
        " count (2026-12-19, Normal at 1 s/div, stopped halfway through the"
        " next acquisition with 125000 valid points and count 3). Assume all"
        " -128 for a channel in a Single stopped partway through Average. A stop"
        " before the first acquisition is under No recording. A run starting brings a"
        " count still to come forward so it lands before the run's zeroing, a"
        " zeroing drops only a zeroing still to come after it, and a restore drops"
        " only a zeroing still to come; running, each"
        " acquisition is counted, but a roll run's count stays at 1 (the bench read"
        " 1 while rolling). Between Sample acquisitions TRIGger:STATE? shows"
        " TRIG, or AUTO after one the scope triggered itself, continuous runs"
        " included. Check by stopping during each fill with and without a"
        " prior trace, reading the whole record and polling the count."
        " On 2026-12-22 the scope offered only COMPOSITE_YT for a channel of an"
        " Average cut at 4 of 16, and only SINGULAR_YT for one cut at 3 once the mode"
        " was changed to Sample. The sim offers SINGULAR_YT in Average too."
        " Not yet settled on the bench."
    ),
    (
        "Record data: the codes come from each channel's signal and its scale,"
        " offset, position and coupling at the time, 25 digitizing levels a"
        " division, with seeded one-level noise. Sample clipped at ±127"
        " on 2026-12-19. Reserve -128 for interrupted traces. At width 2"
        " the code is the high byte. The sim doesn't average, so it clips"
        " at ±32512, inside the clip bands seen on averaged traces. Verify"
        " the noise and low byte by repeating DC and clipped sine captures"
        " at both widths and several average counts. A sine's period is"
        " fitted to a whole number of points over at least 4096 points. A channel"
        " gives the data of the last record it was in since the last power cycle,"
        " or zeros. Not yet settled on the bench."
    ),
    (
        "Panel details: press_run() presses the one Run/Stop button, so it runs a"
        " stopped scope and stops a running one; press_stop() presses it only while"
        " the scope runs. A panel Run runs continuously (STOPAfter RUNSTop) and a"
        " panel Single sets SEQuence; turn() sets a setting as its write would,"
        " with no command logged. Not yet settled on the bench."
    ),
    (
        "Timing: replies are ready at once but for SET? (3.22 s), HARDCopy START"
        " (1.7 s), the WFMOutpre queries (0.29 s), DATa:COMPosition:AVAILable?"
        " (0.28 s) and WAVFrm? (paced), the first four just over the slowest the"
        " bench saw (0.13 to 0.28 s for a WFMOutpre query, 0.03 to 0.28 s for the"
        " compositions); the bench took 10 to 30 ms for most other replies, and up"
        " to 0.17 s. Not yet settled on the bench."
    ),
]


@dataclass(frozen=True)
class SimEvent:
    """One entry of ``SimMSO2000.log``, at ``t`` on the sim's clock. ``kind`` is:

    - ``command`` (``seq``, ``connection``, ``text``, ``headers``: each unit's long
      header or None, ``lost``: it came while hung and was dropped);
    - ``hang`` (``cause``, ``connection``), ``reauthorize`` (``identity``,
      ``connection``, ``was_hung``, ``hung``), ``power_cycle``, ``unplug``,
      ``replug``, ``clear`` or ``read_stb``;
    - ``run`` (``origin``: ``remote`` or ``panel``, ``single``, ``restart``: it
      started over a run in progress), ``stop`` (``origin``, ``record``: the
      interrupted acquisition, even if the previous trace stayed on screen), ``force`` (``origin``, ``outcome``:
      ``triggers``, ``latched`` or ``ignored``) or ``panel`` (``action``:
      ``force``, ``single``, ``run_stop`` with ``running`` after it, or ``turn``
      with ``setting`` and ``value``; ``origin`` ``panel``);
    - ``acquisition``, at its end (``id``, ``start_t``, ``trigger_t``, ``end_t``,
      ``forced``, ``force_origin``, ``untriggered``, ``complete``, ``origin``,
      ``channels``, ``mode``: as its Acquisition has them);
    - ``waveform`` (``seq``, ``source``, ``acquisition``: the record its data came
      from, or None; ``current``: that record is the last one; ``composition``,
      ``available``) or ``not_modelled`` (``seq``, ``what``)."""

    t: float
    kind: str
    detail: dict


@dataclass(frozen=True)
class Signal:
    """What a test puts on an input: a sine of ``amplitude_v`` peak at ``freq_hz``,
    a steady ``amplitude_v`` (``dc``), or nothing. Its phase is 0 at every whole
    cycle of the sim's clock."""

    kind: Literal["sine", "dc", "none"] = "none"
    amplitude_v: float = 0.0
    freq_hz: float = 0.0


LINE = Signal("sine", amplitude_v=1.0, freq_hz=LINE_HZ)  # the line: always there


@dataclass
class ChannelState:
    """One analog channel's settings, as the scope holds them."""

    on: bool = False
    scale: float = 0.5  # V/div at the probe tip
    offset: float = 0.0
    coupling: str = "DC"
    gain: float = 1.0  # the probe's output over input (0.1 for a 10x probe)
    bandwidth: float = 200e6  # Hz
    probe_type: str = NO_PROBE
    trigger_level: float = 0.0
    asked_level: float | None = None  # as last written, before the screen held it
    position: float = 0.0  # divisions above the centre graticule
    label: str = ""  # CH<x>:LABel's text, unquoted

    def _tip_limit(self, volts: float, *, lower: bool = False) -> float:
        # Stay inside the decimal input limit even for a repeating quotient.
        exact = Fraction(str(volts)) / Fraction(str(self.gain))
        try:
            tip = float(exact)
        except OverflowError:
            return math.nextafter(math.inf, 0)
        rounded = Fraction(str(tip))
        if lower and rounded < exact:
            return math.nextafter(tip, math.inf)
        if not lower and rounded > exact:
            return math.nextafter(tip, 0)
        return tip

    def offset_limit(self) -> float:
        low_band = Fraction(str(self.scale)) * Fraction(str(self.gain)) <= Fraction(
            1, 5
        )
        return self._tip_limit(1 if low_band else 25)

    def set_level(self, value: float) -> None:
        """Round to a digitizing step, then hold to the displayed screen."""
        scale = Fraction(str(self.scale))
        step = scale / LEVELS_PER_DIV[1]
        centre = Fraction(str(self.offset)) - Fraction(str(self.position)) * scale
        # Exact decimal inputs keep half steps such as 1.4 / 0.08 at 17.5.
        steps = abs(Fraction(str(value))) / step
        nearest = (steps + Fraction(1, 2)) // 1
        rounded = -nearest if value < 0 else nearest
        # Shift the screen limits, keeping the grid anchored at zero.
        low = math.ceil(centre / step - 123)
        high = math.floor(centre / step + 123)
        self.trigger_level = float(min(max(rounded, low), high) * step)

    def clip_settings(self) -> None:
        low, high = VOLTS_RANGE
        self.scale = min(
            max(self.scale, self._tip_limit(low, lower=True)), self._tip_limit(high)
        )
        limit = self.offset_limit()
        self.offset = min(max(self.offset, -limit), limit)


@dataclass(frozen=True)
class DigitalSignal:
    """A 0 to 3.3 V square wave, or voltage changes at named samples."""

    half_period: int = 0
    steps: tuple[tuple[int, float], ...] = ()

    def edge(self, first: int, threshold: float, rising: bool) -> int | None:
        """Index of the next matching transition, starting at sample first."""
        if self.half_period:
            if 0 <= threshold < 3.3:
                period = 2 * self.half_period
                phase = self.half_period if rising else 0
                return first + (phase - first) % period
            return None
        previous = 0 > threshold
        for index, volts in self.steps:
            high = volts > threshold
            if index >= first and high != previous and high == rising:
                return index
            previous = high
        return None

    def add_bit(
        self, words: np.ndarray, first: int, threshold: float, bit: int
    ) -> None:
        """Set this line's bit over each high part of the record."""
        if self.half_period:
            if threshold < 0:
                words |= bit
            elif threshold < 3.3:
                # Repeat one cycle, including its phase at the first sample.
                period = 2 * self.half_period
                cycle = np.arange(period) + first % period
                high = cycle % period >= self.half_period
                words |= np.tile(
                    high.astype(np.uint32) * bit, words.size // period + 1
                )[: words.size]
            return
        start, high = 0, 0 > threshold
        for index, volts in self.steps:
            stop = max(0, index - first)
            if high:
                words[start:stop] |= bit
            start, high = stop, volts > threshold
        if high:
            words[start:] |= bit


@dataclass
class LineState:
    """One digital input. All eight lines of a pod share a threshold."""

    on: bool = False
    threshold: float = 1.4
    label: str = ""


@dataclass
class DigitalRecord:
    """One collection, including the inputs that were off during acquisition."""

    lines: dict[str, LineState]
    signals: dict[str, DigitalSignal]
    length: int
    dt: float
    xzero: float
    first: int  # sample in the input scripts at the start of this record

    def codes(self) -> bytes:
        words = np.zeros(self.length, dtype=np.uint32)
        for name, line in self.lines.items():
            bit = 1 << int(name[1:])
            self.signals[name].add_bit(words, self.first, line.threshold, bit)
        return words.astype(">u4", copy=False).tobytes()


@dataclass
class Acquisition:
    """One record the scope made: ``id`` (from 1); when its fill began
    (``start_t``), something triggered it (``trigger_t``, None if nothing did) and
    it ended (``end_t``); whether a force triggered it (``forced``, by
    ``force_origin``: ``remote`` or ``panel``); whether nothing did
    (``untriggered``: rolling, or Auto triggering itself); whether it ran to its
    end (``complete``; one cut short by a stop holds only -128 codes, though the
    lines of an Average cut partway hold data); whether WAVFrm? sends only the
    ``placeholder`` for it, no acquisition being complete; what started its run (``origin``: ``remote``, ``panel``, or ``test`` for ``acquire()``); and
    the analog channels that were on. On an MSO, ``digital`` holds all sixteen
    lines, on or off.

    The rest is what its preamble describes, as acquired: the mode, time/div, the
    actual record length, the delay, and each channel's settings and signal.
    ``codes`` holds a channel's codes when a test sets them, one signed byte a
    point; otherwise they are made from its signal."""

    id: int
    start_t: float
    trigger_t: float | None
    end_t: float
    channels: frozenset[str]
    forced: bool = False
    force_origin: str | None = None
    untriggered: bool = False
    complete: bool = True
    origin: str = "remote"
    mode: str = "SAM"
    time_scale: float = 40e-3
    length: int = 125_000
    delay: float = 0.0
    settings: dict[str, ChannelState] = field(default_factory=dict)
    signals: dict[str, Signal] = field(default_factory=dict)
    codes: dict[str, bytes] = field(default_factory=dict)
    displayed: bool = True  # an interrupted acquisition may never replace the trace
    digital: DigitalRecord | None = None
    placeholder: bool = False


@dataclass
class _Acquiring:
    """A run in progress: what started it (``origin``) and when (``started``), the
    trigger state it shows until ``started + stale_s`` (``stale``), and the
    acquisition under way: its ``phase`` (ARMED, READY, TRIG or AUTO) until
    ``phase_end``, when its fill began, and what triggered it."""

    origin: str
    started: float
    stale: str
    phase: str
    phase_end: float
    acq_start: float
    roll: bool
    single: bool  # a restore can overwrite STOPAfter before it sends STATE 0
    scan_from: float = -math.inf  # READY: triggers count from here
    ready_t: float | None = None  # sample zero of the digital inputs
    trigger_t: float | None = None
    force_origin: str | None = None  # what forced the trigger under way
    force_at: float | None = None  # READY: when a force on its way triggers
    pending: str | None = None  # and whose it is
    latched: str | None = None  # ARMED: a force waiting for the fill, by its origin
    hide_rearm: bool = False  # trigger mode changed mid-Single
    done: int = 0  # acquisitions this run has completed
    between: str | None = None  # the last trigger state between acquisitions
    after_force: bool = False


class _Signals(dict[str, Signal]):
    """``SimMSO2000.signals``: setting an entry first brings the acquisition up to
    the clock, so nothing before that moment saw the new signal."""

    def __init__(self, sim: SimMSO2000, signals: Mapping[str, Signal]) -> None:
        super().__init__(signals)
        self._sim = sim

    def __setitem__(self, name: str, value: Signal) -> None:
        with self._sim._mutex:  # a worker thread may be moving the sim on
            self._sim._advance()
            super().__setitem__(name, value)


# The settings a new sim starts with: the bench's, 2026-12-13 12:52Z, per channel.
_FOUND_CHANNELS = (
    {"scale": 500e-3},
    {"scale": 2e-3, "coupling": "AC", "bandwidth": TWENTY_MHZ},
    {"scale": 2.0, "trigger_level": 1.44, "position": -2.0},
    {"on": True, "scale": 5.0, "trigger_level": 200e-3, "position": -60e-3},
)


@dataclass
class _Reply:
    """A reply on its way to the host: what is left of it, when its first byte is
    ready, and the rate the rest follows at (bytes a second)."""

    data: bytes
    ready_at: float
    rate: float = math.inf
    sent: int = 0

    def ready(self, size: int, now: float) -> bool:
        """Whether a transfer of up to ``size`` bytes of it is ready at ``now``."""
        end = self.sent + min(size, len(self.data))
        return self.ready_at + end / self.rate <= now


class SimNotModelled(Exception):
    """A test asked the sim for something it doesn't model."""


class _Hang(Exception):
    """The unit gets no reply, and the device hangs."""

    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


TIME_STEPS = time_steps(*TIME_SCALE_RANGE)


def _esr_bit(code: int) -> int:
    if code == POWER_ON[0]:
        return PON
    if 100 <= code < 200:
        return CME
    if 200 <= code < 300 or 2000 <= code < 3000 or code == 528:
        return EXE
    if 300 <= code < 400:
        return DDE
    if 400 <= code < 500:
        return QYE
    return 0


def _channel_count(model: str) -> int:
    m = re.search(r"(\d)\D*$", model)
    return int(m[1]) if m else 4


def _full_bandwidth(model: str) -> float:
    m = re.search(r"\d\d(\d)\d", model)
    return BANDWIDTH_BY_DIGIT.get(m[1], 200e6) if m else 200e6


def _is_label(unit: Unit) -> bool:
    """Whether ``unit`` sets a channel's label."""
    return (
        not unit.query
        and re.fullmatch(r"(?:CH|D)\d+:LABEL", unit.long or "") is not None
    )


def _quoted(label: str) -> str:
    """A label in double quotes, as CH<x>:LABel? and SET? write it."""
    return '"' + label.replace('"', '""') + '"'


def _half_record(tdiv: float, length: int) -> float:
    """Seconds from either end of an analog record to its centre. Points are never
    closer than 1 ns, so a fast record is longer than the screen (bench 2026-12-22,
    at 2 ns/div)."""
    return max(PRE_DIVS * tdiv, length / MAX_SAMPLE_RATE / 2)


def _plain(value: float, unit: str) -> str:
    """A scale as a person writes it, such as 500 mV, in ASCII."""
    for size, prefix in ((1, ""), (1e-3, "m"), (1e-6, "u")):
        if value >= size * (1 - 1e-9):
            return f"{value / size:.6g} {prefix}{unit}"
    return f"{value / 1e-9:.4g} n{unit}"


def _byte(code: int) -> int:
    """A digitized sample as a byte. Reserve -128 for missing data."""
    return min(127, max(-127, code)) & 0xFF


def _waveform_codes(
    signal: Signal,
    state: ChannelState,
    *,
    points: int,
    dt: float,
    i0: float,
    t_ref: float,
    noise: list[int],
) -> bytes:
    """``points`` 8-bit codes of ``signal`` as a channel set to ``state`` digitizes
    it, point ``i`` at ``t_ref + (i - i0) * dt`` on the sim's clock: the screen's
    divisions in digitizing levels, ``((V - offset) / scale + position) * 25``, plus
    ``noise`` (repeated). To stay quick without numpy, a sine's stretch of at least 4096 points
    is fitted to a whole number of its cycles and repeated; a slow one is worked out
    on a coarser grid. Either way the phase at ``i0`` is exact."""

    def code(volts: float) -> int:
        divisions = (volts - state.offset) / state.scale + state.position
        return round(divisions * LEVELS_PER_DIV[1])

    blocked = state.coupling == "GND" or (
        signal.kind == "dc" and state.coupling == "AC"
    )
    still = signal.kind == "sine" and signal.freq_hz <= 0
    if blocked or still or signal.kind == "none" or signal.amplitude_v == 0:
        level = code(0.0)
    elif signal.kind == "dc":
        level = code(signal.amplitude_v)
    else:
        table = [
            code(signal.amplitude_v * math.sin(2 * math.pi * k / SINE_STEPS))
            for k in range(SINE_STEPS)
        ]
        phase0 = (signal.freq_hz * t_ref) % 1.0  # cycles, at point i0
        step = signal.freq_hz * dt  # cycles a point
        if 1 / step <= 16384:
            cycles = max(1, math.ceil(4096 * step))
            length = max(1, round(cycles / step))
            step = cycles / length
            stretch = bytes(
                _byte(
                    table[int(((phase0 + (k - i0) * step) % 1.0) * SINE_STEPS)]
                    + noise[k % len(noise)]
                )
                for k in range(length)
            )
            return (stretch * (points // length + 1))[:points]
        every = max(1, math.ceil(points / 8192))
        coarse = (
            _byte(
                table[int(((phase0 + (j * every - i0) * step) % 1.0) * SINE_STEPS)]
                + noise[j % len(noise)]
            )
            for j in range(math.ceil(points / every))
        )
        return b"".join(bytes((c,)) * every for c in coarse)[:points]
    stretch = bytes(_byte(level + e) for e in noise)
    return (stretch * (points // len(stretch) + 1))[:points]


# --- The simulator ----------------------------------------------------------------


class SimMSO2000(SimDevice):
    """A simulated Tek MSO/DPO2000 scope (the module docstring says what it models).

    - ``model``, ``firmware`` and ``serial`` make its identity; ``channels`` is its
      analog channel count, and its full bandwidth comes from ``model``.
    - ``clock``: replies, the restore's silence, the acquisition and the log are
      measured on it.
    - ``reauthorize_recovers``: whether ``reauthorize()`` ends a hang (the bench's
      case), or only re-enumerates the device and leaves it hung.
    - ``kill_after`` and ``stall_after`` (test-only, as for the 2230's sim): after
      handling a message that starts with it (as sent, or in the long form), send
      this process SIGKILL, or make the next ``handle`` first sleep 60 s of real
      time.
    - The timings, each defaulting to the module constant of its name in capitals
      (SIM_ASSUMPTIONS): ``transfer_bps`` (WAVFrm?'s rate), ``reset_lag_s``,
      ``zero_lag_s``, ``stale_s``, ``fill_s``, ``count_lag_s``, ``late_count_s``,
      ``force_lag_s``, ``roll_s``, ``rearm_s``, ``linger_s`` and ``auto_wait_s``;
      they stay attributes a test may change.
    - ``keep_ready_record``: keep the previous trace after stopping a Single in
      READY (2026-12-19). False leaves no recording (2026-12-13 and 2026-12-22).
    - ``placeholder_composition``, an attribute a test may set: what is offered for
      a channel in Sample when there is no recording.
    - ``trigger_position``: the percentage of the record before the trigger while
      the delay is off, 0 to 100 (HORizontal:POSition, p. 2-169; the sim takes no
      command for it). Check with the delay off and several panel positions.
    - ``seed``: the codes' noise comes from it, so the same seed and the same steps
      give the same codes.
    - ``signals``: what is on the inputs to begin with (nothing but the line).

    Its settings are plain attributes tests may read and set: ``header``, ``lock``
    (``"NON"`` or ``"ALL"``), ``alias``, ``stop_after``, ``acq_mode``,
    ``num_avg``, ``trigger_type``, ``trigger_mode``, ``trigger_source``, ``slope``,
    ``holdoff``, ``time_scale``, ``delay_mode``, ``delay_time``, ``record_length``
    (nominal), ``data_source``, ``data_composition``, ``data_resolution``,
    ``data_encoding``, ``data_width``, ``data_start``, ``data_stop``,
    ``image_format``, ``ink_saver``, ``channels`` (a ChannelState per name,
    ``probe_type`` included) and ``reply_delay_s``; and ``signals``, a Signal per
    channel and for ``LINE``. On MSO models, ``lines`` holds D0 through D15.
    Use ``set_digital_signal`` to supply voltage steps in place of a square wave
    and ``_record_codes(record, "DIG")`` for the collection as big-endian words.

    The acquisition moves on with the clock, and these read it as of now:
    ``running``, ``numacq``, ``trigger_state``, ``record`` (the last record, or
    None), ``acquisitions`` and ``log``. A test may set ``numacq``,
    ``trigger_state`` (while stopped: what it reads, and shows stale at the next
    RUN) and ``record``. Test controls: ``acquire()``, and the panel's
    ``press_run()``, ``press_stop()``, ``press_single()``, ``press_force()`` and
    ``turn(setting, value)``.
    """

    def __init__(
        self,
        *,
        model: str = MODEL,
        firmware: str = FIRMWARE,
        serial: str = SERIAL,
        channels: int = 4,
        clock: Callable[[], float] = time.monotonic,
        reauthorize_recovers: bool = True,
        kill_after: str | None = None,
        stall_after: str | None = None,
        transfer_bps: float = TRANSFER_BPS,
        reset_lag_s: float = RESET_LAG_S,
        zero_lag_s: float = ZERO_LAG_S,
        stale_s: float = STALE_S,
        fill_s: float = FILL_S,
        count_lag_s: float = COUNT_LAG_S,
        late_count_s: float = LATE_COUNT_S,
        force_lag_s: float = FORCE_LAG_S,
        roll_s: float = ROLL_S,
        rearm_s: float = REARM_S,
        linger_s: float = LINGER_S,
        auto_wait_s: float = AUTO_WAIT_S,
        keep_ready_record: bool = True,
        trigger_position: float = TRIGGER_POSITION,
        seed: int = 0,
        signals: Mapping[str, Signal] | None = None,
    ) -> None:
        if channels not in (2, 4):
            raise ValueError(
                f"the family's scopes have 2 or 4 channels, not {channels}"
            )
        if not 0 <= trigger_position <= 100:
            raise ValueError(
                f"the trigger position is 0 to 100 %, not {trigger_position}"
            )
        self._mutex = threading.RLock()
        self.model = model
        self.firmware = firmware
        self.serial = serial
        self.channel_count = channels
        self.bandwidth_hz = _full_bandwidth(model)
        self.clock = clock
        self.reauthorize_recovers = reauthorize_recovers
        self.kill_after = kill_after
        self.stall_after = stall_after
        self.reply_delay_s = dict(REPLY_DELAY_S)
        self.transfer_bps = transfer_bps
        self.reset_lag_s = reset_lag_s
        self.zero_lag_s = zero_lag_s
        self.stale_s = stale_s
        self.fill_s = fill_s
        self.count_lag_s = count_lag_s
        self.late_count_s = late_count_s
        self.force_lag_s = force_lag_s
        self.roll_s = roll_s
        self.rearm_s = rearm_s
        self.linger_s = linger_s
        self.auto_wait_s = auto_wait_s
        self.keep_ready_record = keep_ready_record
        self.placeholder_composition = "COMPOSITE_YT"
        self.trigger_position = trigger_position
        self.seed = seed
        self._logic_sample: int | None = None

        self._default_settings()
        self.header = True
        self.lock = "NON"
        self.esr = PON
        self.stalled = False
        self.connection = 0
        quiet = {name: Signal() for name in self.channel_names}
        self.signals = _Signals(self, {**quiet, "LINE": LINE, **(signals or {})})
        self.digital_signals = {
            name: DigitalSignal(half_period=5 + i) for i, name in enumerate(self.lines)
        }

        self._log_entries: list[SimEvent] = []
        self._acquiring: _Acquiring | None = None
        self._count = 0
        self._counts: list[tuple[float, int]] = []  # NUMACq to come: (when, value)
        self._stopped_state = "SAV"  # TRIGger:STATE? while stopped, once settled
        self._linger_state = "SAV"  # and just after a stop, until _linger_until
        self._linger_until = -math.inf
        self._stopped_ready = False
        self._record: Acquisition | None = None
        self._acquisitions: list[Acquisition] = []
        self._live_from = 0  # records from this index on survived the last power cycle
        self._codes_cache: dict[tuple[int, str], bytes] = {}
        self.last_screen = b""  # the PNG the last HARDCopy START sent
        self._in_restore = False  # the message being run applies a learn string
        self._held_run = False  # its STATE 1, applied once the rest has
        self._actor = "remote"  # who a setting change comes from: remote or panel
        self._gone = False
        self._events_pending: list[tuple[int, str]] = [POWER_ON]
        self._events_ready: list[tuple[int, str]] = []
        self._replies: list[_Reply] = []
        self._request_size: int | None = None  # the last read's, if it said
        self._quiet_until = -math.inf
        self._needs_power_cycle = False  # hung by a clear: re-authorizing won't do
        self._took_hung_write = False  # the one write a hang still takes is used
        self._seq = 0
        self._stall_next = False
        # The labels left out: a learn string may hold them anywhere, or not at all.
        self._learn_order = tuple(
            unit.long
            for unit in parse(self._learn_string())
            if unit.long is not None and not unit.common and not _is_label(unit)
        )
        self._learn_paths = frozenset(self._learn_order)

    # --- The acquisition, as of now ---------------------------------------------

    @property
    def running(self) -> bool:
        with self._mutex:
            self._advance()
            return self._acquiring is not None

    @property
    def numacq(self) -> int:
        with self._mutex:
            self._advance()
            return self._count

    @numacq.setter
    def numacq(self, value: int) -> None:
        with self._mutex:
            self._advance()
            self._counts = []
            self._count = value

    @property
    def trigger_state(self) -> str:
        with self._mutex:
            self._advance()
            return self._shown(self.clock())

    @trigger_state.setter
    def trigger_state(self, value: str) -> None:
        with self._mutex:
            self._advance()
            if self._acquiring is not None:
                raise ValueError("set the trigger state while the scope is stopped")
            self._stopped_state = value
            self._linger_until = -math.inf

    @property
    def record(self) -> Acquisition | None:
        with self._mutex:
            self._advance()
            return self._record

    @record.setter
    def record(self, value: Acquisition | None) -> None:
        with self._mutex:
            self._stopped_ready = False
            self._record = value

    @property
    def acquisitions(self) -> list[Acquisition]:
        with self._mutex:
            self._advance()
            return self._acquisitions

    @property
    def log(self) -> list[SimEvent]:
        with self._mutex:
            self._advance()
            return self._log_entries

    def advance(self) -> None:
        """Bring the acquisition up to the clock. Every entry point does this
        first; a test needn't."""
        with self._mutex:
            self._advance()

    @property
    def channel_names(self) -> tuple[str, ...]:
        return tuple(f"CH{n}" for n in range(1, self.channel_count + 1))

    # --- SimDevice ---------------------------------------------------------------

    @property
    def gone(self) -> bool:
        return self._gone

    @gone.setter
    def gone(self, value: bool) -> None:
        with self._mutex:
            self._advance()
            if value and not self._gone:
                self.connection += 1  # a replug is a new connection
                self._replies = []
                self._log("unplug", connection=self.connection)
            elif not value and self._gone:
                self._log("replug", connection=self.connection)
            self._gone = value

    def handle(self, message: bytes) -> None:
        if self._stall_next:
            self._stall_next = False
            time.sleep(STALL_S)
        text = message.decode("latin-1").removesuffix("\n")
        with self._mutex:
            self._advance()
            self._seq += 1
            units = parse(text)
            self._log(
                "command",
                seq=self._seq,
                connection=self.connection,
                text=text,
                headers=tuple(unit.logged for unit in units),
                lost=self.stalled,
            )
            if self.stalled:  # a hung scope takes nothing
                return
            if units and self._replies:
                self._replies = []
                self._queue_event(*INTERRUPTED)
            self._execute(units)
            long_text = ";".join(u.logged or u.header for u in units)
            if self.stall_after is not None and self._starts(
                text, long_text, self.stall_after
            ):
                self._stall_next = True
            if self.kill_after is not None and self._starts(
                text, long_text, self.kill_after
            ):
                # Die holding the lock, so nothing more reaches the scope; on
                # macOS kill can return before the process dies.
                os.kill(os.getpid(), signal.SIGKILL)
                while True:
                    signal.pause()

    def next_transfer(self, max_len: int) -> tuple[bytes, bool] | None:
        with self._mutex:
            if self.stalled or not self._ready(max_len):
                return None
            reply = self._replies[0]
            if len(reply.data) > max_len:
                chunk, reply.data = reply.data[:max_len], reply.data[max_len:]
                reply.sent += max_len
                return chunk, False
            del self._replies[0]
            return reply.data, True

    def reply_pending(self) -> bool:
        with self._mutex:
            size = self._request_size
            if self.stalled or not self._replies:
                return False
            return not self._ready(size or len(self._replies[0].data))

    def on_read_request(self, size: int) -> None:
        """A read asks for a transfer of up to ``size`` bytes: a paced reply
        (WAVFrm?'s) is ready once that much of it has come."""
        with self._mutex:
            self._request_size = size

    def on_unanswered_read(self) -> None:
        """A read found nothing ready or coming: the scope queues 420 and hangs."""
        with self._mutex:
            if not self.stalled:
                self._queue_event(*UNTERMINATED)
                self._hang("unanswered read")

    def bulk_out_fault(self) -> int | None:
        """How a write fares (``SimKernelPort`` asks before each one). A hung scope
        takes the next write and then times out every write, as the bench saw; one
        hung by a clear fails them at once, its endpoint stalled (SIM_ASSUMPTIONS)."""
        with self._mutex:
            if not self.stalled:
                return None
            if self._needs_power_cycle:
                return errno.EPIPE
            if not self._took_hung_write:
                self._took_hung_write = True
                return None
            return errno.ETIMEDOUT

    def on_stale_discarded(self) -> None:
        """The port threw away a late reply (the bench's wrong-bTag case): the scope
        hangs (bench 2026-12-13 13:36Z)."""
        with self._mutex:
            self._hang("late reply discarded")

    def clear(self) -> None:
        """USBTMC INITIATE_CLEAR: it times out, and the scope hangs until a power
        cycle (SIM_ASSUMPTIONS)."""
        with self._mutex:
            self._log("clear", connection=self.connection)
            self._replies = []
            self._needs_power_cycle = True
            self._hang("clear")
        raise TimeoutError(errno.ETIMEDOUT, "the clear timed out, as on the scope")

    def stb(self) -> int:
        """READ_STB: treated as a clear is (SIM_ASSUMPTIONS)."""
        with self._mutex:
            self._log("read_stb", connection=self.connection)
            self._needs_power_cycle = True
            self._hang("status byte read")
        raise TimeoutError(errno.ETIMEDOUT, "READ_STB timed out")

    # --- Recovery ----------------------------------------------------------------

    def reauthorize(self, identity: Mapping[str, Any] | None = None) -> None:
        """Beamfind's re-authorization of the USB device, given the identity it
        checked: a new connection, settings, record and events kept; a hang ends
        if ``reauthorize_recovers`` and no clear caused it."""
        with self._mutex:
            self._advance()
            was_hung = self.stalled
            self.connection += 1
            self._replies = []
            if self.stalled and self.reauthorize_recovers:
                self.stalled = self._needs_power_cycle
            self._log(
                "reauthorize",
                identity=None if identity is None else dict(identity),
                connection=self.connection,
                was_hung=was_hung,
                hung=self.stalled,
            )

    def power_cycle(self) -> None:
        """Off and on again: a new connection; the settings are kept (bench
        2026-12-09) and the acquisition is lost; any hang ends. ``gone`` is left
        alone."""
        with self._mutex:
            self._advance()
            was_hung = self.stalled
            self.connection += 1
            self._replies = []
            self._quiet_until = -math.inf
            self.stalled = self._needs_power_cycle = False
            self.header = True
            self._acquiring = None
            self._stopped_state = "SAV"
            self._linger_until = -math.inf
            self.record = None
            self._live_from = len(self._acquisitions)
            self._codes_cache.clear()
            self._count = 0
            self._counts = []
            self.esr = PON
            self._events_pending = [POWER_ON]
            self._events_ready = []
            self._log("power_cycle", connection=self.connection, was_hung=was_hung)

    # --- Test controls -----------------------------------------------------------

    def set_digital_signal(
        self, name: str, steps: tuple[tuple[int, float], ...]
    ) -> None:
        """Replace a square wave with (sample, volts) changes, initially 0 V.

        Sample zero is READY for each acquisition (negative indices give its
        history), or the first point for acquire(). Each step lasts to the next.
        """
        with self._mutex:
            self._advance()
            if name not in self.lines:
                raise ValueError(f"unknown digital line {name}")
            changes = tuple((index, volts) for index, volts in steps)
            if any(a[0] >= b[0] for a, b in itertools.pairwise(changes)):
                raise ValueError("digital signal samples must increase")
            self.digital_signals[name] = DigitalSignal(steps=changes)

    def script_logic_trigger(self, sample: int) -> None:
        """Fire once for a match that starts at this digital sample after READY, even
        if the lines don't match there. With "longer than" or "shorter than" it
        triggers where the lines then leave the pattern, if the limit allows."""
        if not isinstance(sample, int) or sample < 0:
            raise ValueError("expected a nonnegative digital sample index")
        with self._mutex:
            self._advance()
            run = self._acquiring
            if run is not None and run.phase == "READY" and self.trigger_type == "LOG":
                assert run.ready_t is not None
                if run.ready_t + sample * self._digital_grid()[1] < run.scan_from:
                    raise ValueError("the scripted trigger sample has passed")
            self._logic_sample = sample

    def acquire(self) -> Acquisition:
        """Test control: one acquisition completes now, of the channels that are on,
        as if triggered now, and the count reads 1 in Sample or the average count in
        Average at once. A run in progress carries on."""
        with self._mutex:
            self._advance()
            now = self.clock()
            record = self._add_record(
                start_t=now, trigger_t=now, end_t=now, origin="test"
            )
            self._counts = []
            self._count = 1 if self.acq_mode == "SAM" else self.num_avg
            return record

    def press_force(self) -> None:
        """The panel's Force Trig: a remote force, with no event (bench 16:18Z)."""
        with self._mutex:
            self._advance()
            self._log("panel", action="force", origin="panel")
            self._force("panel")

    def press_single(self) -> None:
        """The panel's Single: a new Single, stopped or running; while one waits it
        re-arms (bench 16:18Z and 16:20Z). No event."""
        with self._mutex:
            self._advance()
            self._log("panel", action="single", origin="panel")
            self.stop_after = "SEQ"
            self._begin_run("panel")

    def press_run(self) -> None:
        """The panel's Run/Stop pressed: it is one button, so it runs a stopped
        scope and stops a running one (bench 16:20Z)."""
        self._press_run_stop()

    def press_stop(self) -> None:
        """The panel's Run/Stop pressed to stop: pressed only while the scope runs,
        so a stopped scope stays as it is."""
        with self._mutex:
            self._advance()
            if self._acquiring is not None:
                self._press_run_stop()

    def turn(self, setting: str, value: str) -> None:
        """A knob turned or a menu set at the panel: ``setting`` (a header) takes
        ``value`` as its write would, with what follows from that (a stopped
        change, a restart), but no command logged and no event. ValueError if the
        sim has no such setting or refuses the value."""
        with self._mutex:
            self._advance()
            units = parse(f"{setting} {value}")
            if len(units) != 1 or units[0].query or units[0].common:
                raise ValueError(f"not a setting the panel sets: {setting!r}")
            self._actor = "panel"
            try:
                reply = self._run(units[0])
            except Refused as refusal:
                raise ValueError(f"the panel can't: {refusal.text}") from None
            finally:
                self._actor = "remote"
            if reply is not None:
                raise ValueError(f"not a setting the panel sets: {setting!r}")
            self._log(
                "panel",
                action="turn",
                origin="panel",
                setting=units[0].long,
                value=value,
            )

    def _press_run_stop(self) -> None:
        with self._mutex:
            self._advance()
            running = self._acquiring is None
            self._log("panel", action="run_stop", origin="panel", running=running)
            if running:
                self.stop_after = "RUNST"
                self._begin_run("panel")
            else:
                self._end_run("panel")

    # --- The acquisition ---------------------------------------------------------

    def _advance(self) -> None:
        """Carry the run through every change due by now, in time order: fills
        ending, triggers, forces, acquisitions ending, the next one starting. Then
        apply the counts due."""
        now = self.clock()
        while (run := self._acquiring) is not None:
            t, what = self._next_event(run)
            if t > now:
                if run.phase == "READY":
                    run.scan_from = max(run.scan_from, now)
                break
            self._step(run, t, what)
        self._apply_counts(now)

    def _next_event(self, run: _Acquiring) -> tuple[float, str]:
        if run.phase == "ARMED":
            return run.phase_end, "filled"
        if run.phase in ("TRIG", "AUTO"):
            return run.phase_end, "end"
        due = (run.phase_end, "auto")  # READY: inf unless running in Auto
        if run.force_at is not None and run.force_at < due[0]:
            due = (run.force_at, "force")
        trigger = self._next_trigger(run)
        if trigger is not None and trigger < due[0]:
            due = (trigger, "trigger")
        return due

    def _spans(self) -> tuple[float, float]:
        """The parts of a record made now before and after its trigger, in seconds
        (SIM_ASSUMPTIONS, Acquisition timing): with the delay on, the record's
        centre is the delay after the trigger; with it off, ``trigger_position`` %
        of the record is before the trigger."""
        half = PRE_DIVS * self.time_scale
        if self.delay_mode:
            return max(0.0, half - self.delay_time), max(0.0, half + self.delay_time)
        pre = 2 * half * self.trigger_position / 100
        return pre, 2 * half - pre

    def _centre(self) -> float:
        """Where a record made now has its centre, in seconds from its trigger."""
        if self.delay_mode:
            return self.delay_time
        return PRE_DIVS * self.time_scale - self._spans()[0]

    def _step(self, run: _Acquiring, t: float, what: str) -> None:
        post = self._spans()[1]
        if what == "filled" and run.latched is not None:
            run.ready_t = t
            self._trigger(run, t, run.latched)
            run.latched = None
        elif what == "filled":
            run.phase, run.scan_from, run.force_at = "READY", t, None
            if self._delayed_rearm(run):
                run.scan_from += 0.09  # fit to the December 19 delayed Average
            run.ready_t = run.scan_from
            auto = (
                self.trigger_type != "LOG"
                and self.trigger_mode == "AUTO"
                and self.stop_after != "SEQ"
            )
            run.phase_end = t + self.auto_wait_s if auto else math.inf
        elif what == "force":
            self._trigger(run, t, run.pending)
        elif what == "trigger":
            if self.trigger_type == "LOG":
                self._logic_sample = None
            self._trigger(run, t, None)
        elif what == "auto":  # running in Auto: it triggers itself
            run.phase, run.phase_end = "AUTO", t + post
        else:
            self._complete(run, t)

    def _trigger(self, run: _Acquiring, t: float, forced_by: str | None) -> None:
        run.phase, run.trigger_t, run.force_origin = "TRIG", t, forced_by
        run.force_at = None
        run.phase_end = t + self._spans()[1]

    def _next_trigger(self, run: _Acquiring) -> float | None:
        """Next scripted logic event or matching edge from the READY scan."""
        after = run.scan_from
        if self.trigger_type == "LOG":
            if self._logic_sample is None:
                return None
            assert run.ready_t is not None
            sample = self._logic_sample
            if self.logic_when != "TRU" and self.logic_clock == "NON":
                sample = self._pattern_end(sample)
            if sample is None:
                return None
            return run.ready_t + sample * self._digital_grid()[1]
        if self.trigger_type != "EDG":
            return None
        source = self.trigger_source
        if source in self.lines:
            assert run.ready_t is not None
            _, dt = self._digital_grid()
            first = math.ceil((after - run.ready_t) / dt)
            index = self.digital_signals[source].edge(
                first, self.lines[source].threshold, self.slope == "RIS"
            )
            return None if index is None else run.ready_t + index * dt
        signal = self.signals.get(source, Signal())
        if signal.kind != "sine":
            return None
        if signal.freq_hz <= 0 or signal.amplitude_v <= 0:
            return None
        if source == "LINE":
            ratio = 0.0  # the line triggers at its zero crossings
        else:
            state = self.channels[source]
            if (
                state.coupling == "GND"
                or abs(state.trigger_level) >= signal.amplitude_v
            ):
                return None
            ratio = state.trigger_level / signal.amplitude_v
        rising = math.asin(ratio) / (2 * math.pi)  # cycles
        phase = rising if self.slope == "RIS" else 0.5 - rising
        f = signal.freq_hz
        t = (math.ceil(after * f - phase) + phase) / f
        return t if t > after else t + 1 / f

    def _pattern_end(self, start: int) -> int | None:
        """The sample where the lines leave the pattern that starts at ``start``, or
        None if they never do or the limit rules it out."""
        ends = [
            self.digital_signals[name].edge(
                start + 1, self.lines[name].threshold, rising=value == "LOW"
            )
            for name, value in self.logic_inputs.items()
            if value != "X"
        ]
        end = min((e for e in ends if e is not None), default=None)
        if end is None:
            return None
        over = (end - start) * self._digital_grid()[1] - self.logic_time
        return end if (over > 0 if self.logic_when == "MORET" else over < 0) else None

    def _complete(self, run: _Acquiring, t: float) -> None:
        self._record_run(run, t, complete=True)
        run.done += 1
        lag = 0 if self.acq_mode == "AVE" else self.count_lag_s
        self._count_at(t + lag, min(run.done, 1) if run.roll else run.done)
        target = 1 if self.acq_mode == "SAM" else self.num_avg
        if self.stop_after == "SEQ" and run.done >= target:
            self._halt(run, t)
            return
        run.between = "AUTO" if run.trigger_t is None else "TRIG"
        run.after_force = run.force_origin is not None
        run.acq_start, run.trigger_t, run.force_origin = t, None, None
        run.ready_t = None
        run.force_at = run.latched = None
        if run.roll:
            run.phase, run.phase_end = "AUTO", t + ROLL_DIVS * self.time_scale
        else:
            run.phase = "ARMED"
            run.phase_end = t + self.rearm_s + self._spans()[0]

    def _begin_run(self, origin: str, lag: float | None = None) -> None:
        """A RUN, a panel press or a restart: a new run from now, showing the
        trigger state of the moment for ``stale_s``; the count drops after ``lag``
        (``reset_lag_s`` unless a setting change restarted it)."""
        now = self.clock()
        restart = self._acquiring is not None
        roll = (
            self.trigger_type != "LOG"
            and not (self.trigger_source in self.lines and self.stop_after == "SEQ")
            and self.trigger_mode == "AUTO"
            and self.acq_mode == "SAM"
            and self.time_scale >= ROLL_FROM_S * (1 - 1e-9)
        )
        if roll:
            phase, end = "AUTO", now + ROLL_DIVS * self.time_scale + self.roll_s
        else:
            phase, end = "ARMED", now + self._spans()[0] + self.fill_s
        self._acquiring = _Acquiring(
            origin,
            now,
            self._shown(now),
            phase,
            end,
            acq_start=now,
            roll=roll,
            single=self.stop_after == "SEQ",
        )
        lag = self.reset_lag_s if lag is None else lag
        # A count still to come lands soon after the RUN, before its zeroing
        # (bench 13:30Z: 1 at 0.179 s, 0 at 0.458 s, the RUN within 70 ms of the end).
        soon = now + self.late_count_s
        self._counts = [(min(t, soon), v) if v else (t, v) for t, v in self._counts]
        self._count_at(now + lag, 0, supersede=True)
        single = self.stop_after == "SEQ"
        self._log("run", origin=origin, single=single, restart=restart)

    def _end_run(self, origin: str) -> None:
        """Stop without changing the count. READY has two observed outcomes."""
        run = self._acquiring
        if run is None:
            return
        now = self.clock()
        ready = run.single and not run.done and run.phase == "READY"
        keep = not run.single or (ready and self.keep_ready_record)
        # Record the interruption in the acquisition history even when the
        # interrupted acquisition never reaches the display or WAVFrm?.
        last = self._acquisitions[-1] if self._acquisitions else None
        record = self._record_run(
            run, now, complete=False, displayed=not keep or self._record is None
        )
        if record.displayed and not run.done:
            self._leave_no_recording(record)
        elif run.single and run.done and last is not None and last.digital is not None:
            # An Average cut partway: its lines hold real data (bench 2026-12-22),
            # taken to be its last whole acquisition's.
            record.digital = last.digital
            record.codes["DIG"] = last.digital.codes()
        self._stopped_ready = ready
        self._halt(run, now)
        self._log("stop", origin=origin, record=record.id)

    def _leave_no_recording(self, record: Acquisition) -> None:
        """Give ``record`` the placeholder's fixed shape (SIM_ASSUMPTIONS)."""
        record.placeholder = True
        record.length = PLACEHOLDER_POINTS
        record.time_scale = PLACEHOLDER_TIME_SCALE
        record.delay = 0.0
        if record.digital is not None:
            record.digital.length = PLACEHOLDER_POINTS
            record.digital.dt = PLACEHOLDER_LINES_DT
            record.digital.xzero = PLACEHOLDER_LINES_ZERO
            record.codes["DIG"] = b"\x00\x00\xff\xff" * PLACEHOLDER_POINTS

    def _halt(self, run: _Acquiring, t: float) -> None:
        self._linger_state = self._shown(t)
        self._linger_until = t + self.linger_s
        self._stopped_state = "SAV"
        self._acquiring = None

    def _force(self, origin: str) -> None:
        """TRIGger FORCe or the panel's Force Trig: in READY it triggers
        ``force_lag_s`` later; in ARMED it waits for the fill; else nothing."""
        run = self._acquiring
        if run is not None and run.phase == "READY" and run.force_at is None:
            run.force_at, run.pending = self.clock() + self.force_lag_s, origin
            outcome = "triggers"
        elif run is not None and run.phase == "ARMED":
            run.latched, outcome = origin, "latched"
        else:
            outcome = "ignored"
        self._log("force", origin=origin, outcome=outcome)

    def _setting_changed(self) -> None:
        """A setting the scope restarts or zeroes its count for (SIM_ASSUMPTIONS,
        Stopped changes and Other changes): running, the run starts over; either
        way the count drops after ``zero_lag_s``. A learn string's settings do
        neither (bench 13:30Z)."""
        if self._in_restore:
            return
        if self._acquiring is not None:
            self._begin_run(self._actor, self.zero_lag_s)
        else:
            self._count_at(self.clock() + self.zero_lag_s, 0, supersede=True)

    def _delayed_rearm(self, run: _Acquiring) -> bool:
        return (
            self.acq_mode == "AVE"
            and run.done > 0
            and self.delay_mode
            and self._spans()[0] == 0
        )

    def _shown(self, now: float) -> str:
        """What TRIGger:STATE? reads at ``now``: while running, the stale state,
        then the phase. Average can show a refill or delayed READY between
        acquisitions (SIM_ASSUMPTIONS, Trigger states)."""
        run = self._acquiring
        if run is not None:
            if now < run.started + self.stale_s or (
                run.hide_rearm and run.phase == "ARMED" and not run.done
            ):
                return run.stale
            if self.trigger_type == "LOG":
                return run.phase
            if run.phase in ("ARMED", "READY") and run.between is not None:
                if (
                    self.acq_mode == "AVE"
                    and run.phase == "ARMED"
                    and run.between == "TRIG"
                ):
                    pre = self._spans()[0]
                    if not run.after_force or (
                        pre > 0.1 and now >= run.phase_end - pre
                    ):
                        return "ARMED"
                if run.phase == "READY" and self._delayed_rearm(run):
                    return run.phase
                return run.between
            return run.phase
        return self._linger_state if now < self._linger_until else self._stopped_state

    def _count_at(self, t: float, value: int, *, supersede: bool = False) -> None:
        """NUMACq reads ``value`` from ``t``. A zeroing ``supersede``s the counts
        still to come after ``t``; one due before still lands, and the zeroing
        then takes it to 0 (bench 13:30Z)."""
        if supersede:
            self._counts = [c for c in self._counts if c[0] <= t]
        self._counts.append((t, value))

    def _apply_counts(self, now: float) -> None:
        due = sorted((c for c in self._counts if c[0] <= now), key=lambda c: c[0])
        if due:
            self._count = due[-1][1]
            self._counts = [c for c in self._counts if c[0] > now]

    def _record_run(
        self, run: _Acquiring, t: float, *, complete: bool, displayed: bool = True
    ) -> Acquisition:
        return self._add_record(
            start_t=run.acq_start,
            ready_t=run.ready_t,
            trigger_t=run.trigger_t,
            end_t=t,
            forced=run.force_origin is not None,
            force_origin=run.force_origin,
            untriggered=run.trigger_t is None,
            complete=complete,
            displayed=displayed,
            origin=run.origin,
        )

    def _add_record(self, *, ready_t: float | None = None, **facts: Any) -> Acquisition:
        """A new record of the channels on now, with the settings it was made
        with; it is the record from here on, and logged at its end."""
        record = Acquisition(
            id=len(self._acquisitions) + 1,
            channels=frozenset(n for n, s in self.channels.items() if s.on),
            mode=self.acq_mode,
            time_scale=self.time_scale,
            length=self._actual_record(),
            delay=self._centre(),
            settings={n: replace(s) for n, s in self.channels.items()},
            signals=dict(self.signals),
            **facts,
        )
        if self.lines:
            length, dt = self._digital_grid()
            xzero = self._digital_zero(length, dt)
            first = 0
            if ready_t is not None and record.trigger_t is not None:
                first = round((record.trigger_t - ready_t + xzero) / dt)
            record.digital = DigitalRecord(
                {n: replace(line) for n, line in self.lines.items()},
                dict(self.digital_signals),
                length,
                dt,
                xzero,
                first,
            )
        self._acquisitions.append(record)
        if record.displayed:
            self.record = record
        self._log(
            "acquisition",
            t=record.end_t,
            id=record.id,
            start_t=record.start_t,
            trigger_t=record.trigger_t,
            end_t=record.end_t,
            forced=record.forced,
            force_origin=record.force_origin,
            untriggered=record.untriggered,
            complete=record.complete,
            origin=record.origin,
            channels=sorted(record.channels),
            mode=record.mode,
        )
        return record

    # --- Internals ---------------------------------------------------------------

    def _default_settings(self) -> None:
        """The settings a new sim has, and *RST restores (SIM_ASSUMPTIONS)."""
        self.alias = False
        self.stop_after = "RUNST"
        self.acq_mode = "SAM"
        self.num_avg = 16
        self.trigger_type = "EDG"
        self.trigger_mode = "AUTO"
        self.trigger_source = "LINE"
        self.logic_class = "LOGIC"
        self.logic_function = "AND"
        self.logic_channels = dict.fromkeys(self.channel_names, "X")
        self.logic_clock = "NON"
        self.logic_edge = "RIS"
        self.logic_when = "TRU"
        self.logic_time = 8e-9
        self.slope = "RIS"
        self.holdoff = 20e-9
        self.time_scale = 40e-3
        self.delay_mode = True
        self.delay_time = 0.0
        self.record_length = 100_000
        names = self.channel_names
        self.data_source = "CH4" if "CH4" in names else names[0]
        self.control = self.data_source
        self.lines = (
            {f"D{i}": LineState() for i in range(16)}
            if self.model.upper().startswith("MSO")
            else {}
        )
        self.logic_inputs = dict.fromkeys(self.lines, "X")
        self.data_composition = "COMPOSITE_YT"
        self.data_resolution = "FULL"
        self.data_encoding = "RIB"
        self.data_width = 1
        self.data_start = 1
        self.data_stop = 1_250_000
        self.image_format = "PNG"
        self.ink_saver = True
        self.channels = {}
        for name, found in zip(names, _FOUND_CHANNELS):
            state = ChannelState(bandwidth=self.bandwidth_hz)
            for key, value in found.items():
                setattr(state, key, value)
            self.channels[name] = state

    def _log(self, kind: str, t: float | None = None, **detail: Any) -> None:
        self._log_entries.append(
            SimEvent(self.clock() if t is None else t, kind, detail)
        )

    def _hang(self, cause: str) -> None:
        if not self.stalled:
            self.stalled = True
            self._took_hung_write = False
            self._log("hang", cause=cause, connection=self.connection)

    def _ready(self, size: int) -> bool:
        return bool(self._replies) and self._replies[0].ready(size, self.clock())

    def _queue_event(self, code: int, text: str) -> None:
        self.esr |= _esr_bit(code)
        if len(self._events_ready) + len(self._events_pending) == 128:
            # The last slot may already be readable after *ESR? (Prog p. 3-4).
            last = self._events_pending or self._events_ready
            last[-1] = (350, "Queue Overflow")
            self.esr |= _esr_bit(350)
            return
        self._events_pending.append((code, text))

    @staticmethod
    def _starts(text: str, long_text: str, prefix: str) -> bool:
        return text.startswith(prefix) or long_text.startswith(prefix)

    def _execute(self, units: list[Unit]) -> None:
        sets = {u.long for u in units if u.long is not None and not u.query}
        self._in_restore = "*RST" in sets or self._learn_paths <= sets
        if self._in_restore:  # a zeroing still to come doesn't come (bench 13:30Z)
            self._counts = [c for c in self._counts if c[1] != 0]
        try:
            replies, delay, rate, applied = self._run_units(units)
            held = self._held_run
        finally:  # what the message held back goes with it, whatever happened
            self._in_restore = False
            self._held_run = False
        if held:  # a learn string's RUN, now its setup is in
            self._begin_run(self._actor)
        now = self.clock()
        if "*RST" in applied:
            self._quiet_until = max(self._quiet_until, now + RESTORE_SILENCE_S)
        elif self._learn_paths <= applied:
            self._quiet_until = max(self._quiet_until, now + RESTORE_SILENCE_NO_RST_S)
        if replies:
            ready_at = max(now + delay, self._quiet_until)
            self._replies.append(_Reply(b";".join(replies) + b"\n", ready_at, rate))

    def _learned_settings(self, units: list[Unit]) -> set[int]:
        """Only settings inside a complete learn string get restore semantics.
        Labels can move. A separate write appended to the string stays explicit.
        """
        order = self._learn_order
        # Match each setup with or without its complete SETH group. A trailing
        # alias must not change how the preceding setup is recognised.
        orders = [order]
        if self.lines:
            aliases = tuple(f"TRIGGER:A:SETH:THR:{n}" for n in self.lines)
            i = order.index("DATA:ENCDG")
            orders.append(order[:i] + aliases + order[i:])
        at = [i for i, unit in enumerate(units) if not _is_label(unit)]
        saved = set()
        for start, i in enumerate(at):
            if units[i].logged != order[0]:
                continue
            for candidate in orders:
                block = at[start : start + len(candidate)]
                if tuple(units[j].logged for j in block) == candidate:
                    saved.update(block)
                    break
        return saved

    def _run_units(
        self, units: list[Unit]
    ) -> tuple[list[bytes], float, float, set[str]]:
        """Each unit in turn, until one fails: the replies, how long they take to be
        ready and at what rate they follow, and the headers set."""
        replies: list[bytes] = []
        delay, rate = 0.0, math.inf
        applied: set[str] = set()
        saved = self._learned_settings(units) if self._in_restore else set()
        for index, unit in enumerate(units):
            try:
                reply = self._run(unit, learned=index in saved)
            except Refused as refusal:
                self._held_run = False
                self._queue_event(refusal.code, refusal.text)
                return [], delay, rate, applied
            except _Hang as hang:
                self._held_run = False
                self._hang(hang.cause)
                return [], delay, rate, applied
            if unit.long is not None and not unit.query:
                applied.add(unit.long)
            if reply is not None:
                replies.append(reply)
                delay = max(delay, self._reply_delay(unit.long or ""))
                if unit.long == "WAVFRM":
                    rate = self.transfer_bps
        return replies, delay, rate, applied

    def _has_input(self, pattern: str, suffix: int | None) -> bool:
        if ":LOGIc:" in pattern and not self.lines:
            return False
        if "D<x>" in pattern:
            return f"D{suffix}" in self.lines
        if suffix is not None:
            return 1 <= suffix <= self.channel_count
        return ":DIGital:" not in pattern or bool(self.lines)

    def _run(self, unit: Unit, *, learned: bool = False) -> bytes | None:
        command = unit.command
        if (
            command is None
            or (command.replay_only and not learned)
            or not self._has_input(command.pattern, unit.suffix)
        ):
            raise Refused(113, f"Undefined header; {unit.header.removesuffix('?')}")
        handler = command.query if unit.query else command.set
        if handler is None:
            text = f"Command error; Command not allowed; {unit.header} "
            raise Refused(100, text)
        method, *fixed = handler
        assert method is not None
        call = Call(unit.args, unit.suffix, unit.header)
        if learned and method in ("_set_scale", "_set_offset"):
            reply = getattr(self, method)(call, *fixed, learned=True)
        else:
            reply = getattr(self, method)(call, *fixed)
        if isinstance(reply, str):
            if unit.query and self.header and not unit.common:
                reply = f":{unit.short} {reply}"
            return reply.encode("latin-1")
        return reply

    def _reply_delay(self, long: str) -> float:
        """The delay of the reply to ``long``: its own, or for a WFMOutpre query
        WFMOutpre's. Only HARDCopy START itself waits for the picture."""
        delays = self.reply_delay_s
        if long in delays:
            return delays[long]
        head = long.split(":")[0]
        return delays.get(head, 0.0) if head in BY_FIRST_NODE else 0.0

    def _not_modelled(self, what: str) -> SimNotModelled:
        self._log("not_modelled", seq=self._seq, what=what)
        return SimNotModelled(f"the sim doesn't model {what}")

    def _actual_record(self) -> int:
        longer = round(self.record_length * 1.25)
        fits = longer <= MAX_SAMPLE_RATE * 10 * self.time_scale * (1 + 1e-9)
        return longer if fits else self.record_length

    def _available(self, call: Call) -> str:
        call.none()
        if self.data_source == "DIG":
            self._check_waveform_source(call)
        return ",".join(self._compositions())

    def _compositions(self) -> tuple[str, ...]:
        cut = self._record is not None and not self._record.complete
        if self.data_source == "DIG" or self.acq_mode != "SAM":
            return ("SINGULAR_YT",)
        if cut and self._record.mode != "SAM":
            return ("SINGULAR_YT",)  # a cut Average (bench 2026-12-22)
        if cut and self._record.placeholder:
            return (self.placeholder_composition,)
        if self._stopped_ready or cut:
            return ("COMPOSITE_YT",)  # bench 2026-12-13 13:06Z, stopped in READY
        return ("COMPOSITE_YT", "COMPOSITE_ENV")

    def _digital_preamble(self) -> dict[str, str]:
        source = self._source_record("DIG")
        if source is None:
            length, dt = self._digital_grid()
            tdiv, zero = self.time_scale, self._digital_zero(length, dt)
        else:
            record = source.digital
            assert record is not None
            length, dt = record.length, record.dt
            tdiv, zero = source.time_scale, record.xzero
        points = max(0, min(self.data_stop, length) - self.data_start + 1)
        wfid = (
            f'"Digital, unknown coupling, {si(tdiv, "s")}/div,'
            f' {length} points, Digital mode"'
        )
        fields = (
            "4",
            "32",
            "BIN",
            self.data_encoding[:2],
            "MSB",
            wfid,
            str(points),
            "Y",
            '"s"',
            nr3(dt),
            nr3(zero),
            "0",
            '"State"',
            "1.0000",
            "0.0E+0",
            "0.0E+0",
            "SINGULAR_YT",
            str(length),
            "0",
        )
        return dict(zip((name.upper() for name in PREAMBLE), fields, strict=True))

    def _preamble_fields(self, ch: str) -> dict[str, str]:
        """The preamble of ``ch``'s waveform, keyed by the WFMOutpre headers' long
        forms, in WAVFrm?'s order (bench 2026-12-13 12:55Z): the record as acquired
        if ``ch`` was in it, else ``ch``'s settings now (bench 13:29Z and 13:41Z).
        The transfer's own fields (width, points) are as set now."""
        if ch == "DIG":
            return self._digital_preamble()
        record = self._record
        if record is not None and ch in record.channels:
            state = self.channels[ch] if record.placeholder else record.settings[ch]
            tdiv, length = record.time_scale, record.length
            acq_mode, delay = record.mode, record.delay
        else:
            state, tdiv, length = (
                self.channels[ch],
                self.time_scale,
                self._actual_record(),
            )
            acq_mode = self.acq_mode
            delay = self._centre()
        width = self.data_width
        points = max(0, min(self.data_stop, length) - self.data_start + 1)
        mode = "Sample" if acq_mode == "SAM" else "Average"
        wfid = (
            f'"{ch.title()}, {state.coupling} coupling, {si(state.scale, "V")}/div,'
            f' {si(tdiv, "s")}/div, {length} points, {mode} mode"'
        )
        fields = (
            str(width),
            str(8 * width),
            "BIN",
            "RI",
            "MSB",
            wfid,
            str(points),
            "Y",
            '"s"',
            nr3(2 * _half_record(tdiv, length) / length),
            nr3(delay - _half_record(tdiv, length)),
            "0",
            '"V"',
            nr3(state.scale / LEVELS_PER_DIV[width]),
            nr3(state.position * LEVELS_PER_DIV[width]),
            nr3(state.offset),
            self.data_composition,
            str(length),
            # FilterVu's frequency, which the sim leaves at full bandwidth, not the
            # channel's own limit (bench 2026-12-13 13:06Z: 200000000 for CH2 at
            # 20 MHz).
            str(round(self.bandwidth_hz)),
        )
        return dict(zip((name.upper() for name in PREAMBLE), fields))

    def _check_waveform_source(self, call: Call) -> None:
        """An inactive source hangs before any transfer settings are checked."""
        if self.data_source == "DIG":
            active = any(line.on for line in self.lines.values())
        else:
            active = self.channels[self.data_source].on
        if not active:
            self._queue_event(
                NOT_ACTIVE, f"Source waveform is not active; {call.header}"
            )
            self._queue_event(*UNTERMINATED)
            raise _Hang("query on an off channel")
        if self.data_source != "DIG" and self.data_encoding == "RPB":
            raise self._not_modelled(f"{call.header} on {self.data_source} with RPB")

    def _source_record(self, ch: str) -> Acquisition | None:
        """The record ``ch``'s data comes from: the one on screen for the digital
        lines, and for a channel the last it was in since the last power cycle
        (bench 13:41Z)."""
        record = self._record
        if ch == "DIG" or (record is not None and ch in record.channels):
            return record
        live = self._acquisitions[self._live_from :]
        return next(
            (r for r in reversed(live) if r.displayed and ch in r.channels), None
        )

    def _codes(self, ch: str) -> bytes:
        """The points DATa:STARt to DATa:STOP of ``ch``'s data, as long as its
        preamble says, at the data width (16-bit codes carry the 8-bit sample in
        their high byte). Zeros where it was never in a record."""
        if ch == "DIG":
            source = self._source_record(ch)
            codes = (
                self._record_codes(source, ch)
                if source
                else bytes(4 * self._digital_grid()[0])
            )
            return codes[4 * (self.data_start - 1) : 4 * self.data_stop]
        record = self._record
        if record is not None and ch in record.channels:
            length = record.length
        else:
            length = self._actual_record()
        source = self._source_record(ch)
        codes = self._record_codes(source, ch) if source is not None else b""
        codes = codes.ljust(length, b"\x00")[:length]
        part = codes[self.data_start - 1 : min(self.data_stop, length)]
        if self.data_width == 1:
            return part
        wide = bytearray(2 * len(part))
        wide[0::2] = part
        return bytes(wide)

    def _record_codes(self, record: Acquisition, ch: str) -> bytes:
        """``ch``'s codes in ``record``: a test's, -128 for a record cut short, or
        made from its signal and settings (kept for the last few asked)."""
        if ch in record.codes:
            return record.codes[ch]
        if not record.complete:
            if ch == "DIG" and record.digital is not None:
                return bytes(record.digital.length * 4)
            return bytes((NO_DATA,)) * record.length
        key = (record.id, ch)
        if key not in self._codes_cache:
            if len(self._codes_cache) >= 8:
                del self._codes_cache[next(iter(self._codes_cache))]
            self._codes_cache[key] = self._make_codes(record, ch)
        return self._codes_cache[key]

    def _make_codes(self, record: Acquisition, ch: str) -> bytes:
        if ch == "DIG":
            assert record.digital is not None
            return record.digital.codes()
        half = _half_record(record.time_scale, record.length)
        dt = 2 * half / record.length
        first = record.delay - half  # point 0, from the trigger
        if record.trigger_t is not None:
            t_ref = record.trigger_t
        else:
            # untriggered: where the trigger would be, ending the post-trigger fill
            t_ref = record.end_t - max(
                0.0, POST_DIVS * record.time_scale + record.delay
            )
        draw = random.Random(zlib.crc32(f"{self.seed}:{record.id}:{ch}".encode()))
        return _waveform_codes(
            record.signals.get(ch, Signal()),
            record.settings[ch],
            points=record.length,
            dt=dt,
            i0=-first / dt,
            t_ref=t_ref,
            noise=[draw.choice(NOISE) for _ in range(NOISE_POINTS)],
        )

    def _learn_string(self) -> str:
        """SET?'s reply: the modelled settings, in the bench's order and short
        spellings (bench 2026-12-13 13:06Z)."""
        names = self.channel_names
        chans = self.channels

        def saved(value: float) -> str:
            spelling = nr3(value)
            return spelling if float(spelling) == value else str(value)

        units = [
            "*RST",
            f":ACQ:STOPA {self.stop_after}",
            f"STATE {int(self._acquiring is not None)}",
            f"MOD {self.acq_mode}",
            "NUME INFI",
            f"NUMAV {self.num_avg}",
            f":HEAD {int(self.header)}",
            f":LOC {self.lock}",
            f":ALI {int(self.alias)}",
            f":HARDC:INKS {int(self.ink_saver)}",
            f":SAV:IMAG:FILEF {self.image_format}",
        ]
        units += [f":{n}:THRE {nr3(s.threshold)}" for n, s in self.lines.items()]
        units += [f":{n}:LAB {_quoted(s.label)}" for n, s in self.lines.items()]
        units += [
            f":HOR:SCA {nr3(self.time_scale)}",
            f"RECO {self._actual_record()}",
            f"DEL:MOD {int(self.delay_mode)}",
            f"TIM {nr3(self.delay_time)}",
        ]
        units += [
            (":SEL:" if i == 0 else "") + f"{name} {int(chans[name].on)}"
            for i, name in enumerate(names)
        ]
        if self.lines:
            units += [f"{n} {int(s.on)}" for n, s in self.lines.items()]
            units.append(f"CONTRO {self.control}")
        for node, value in (
            ("PRO:GAIN", lambda s: saved(s.gain)),
            ("BAN", lambda s: nr3(s.bandwidth)),
            ("COUP", lambda s: s.coupling),
            ("OFFS", lambda s: saved(s.offset)),
            ("POS", lambda s: nr3(s.position)),
            ("SCA", lambda s: saved(s.scale)),
        ):
            units += [f":{name}:{node} {value(chans[name])}" for name in names]
        # After the scales, before the trigger (bench 2026-12-12's header order).
        units += [f":{name}:LAB {_quoted(chans[name].label)}" for name in names]
        units += [f":TRIG:A:MOD {self.trigger_mode}", f"TYP {self.trigger_type}"]
        units += [
            ("LEV:" if i == 0 else "") + f"{name} {nr3(chans[name].trigger_level)}"
            for i, name in enumerate(names)
        ]
        thresholds = [f"{n} {nr3(s.threshold)}" for n, s in self.lines.items()]
        units += thresholds
        if thresholds:
            units += [":TRIG:A:LOW:" + thresholds[0], *thresholds[1:]]
        units += [
            f":TRIG:A:HOLD:TIM {nr3(self.holdoff)}",
            f":TRIG:A:EDGE:SOU {self.trigger_source}",
            f"SLO {self.slope}",
        ]
        if self.lines:
            # The bench (2026-12-21) writes the clock before the D inputs. The
            # clock line's own input, replayed after it, leaves the clock set.
            limit = saved(self.logic_time)
            units += [
                f":TRIG:A:LOGI:CLA {self.logic_class}",
                f"FUNC {self.logic_function}",
                "THR:" + thresholds[0],
                *thresholds[1:],
                f":TRIG:A:LOGI:INP:CH1 {self.logic_channels['CH1']}",
                *(f"{name} {self.logic_channels[name]}" for name in names[1:]),
                f"CLOC:SOU {self.logic_clock}",
                f"EDGE {self.logic_edge}",
                f":TRIG:A:LOGI:INP:D0 {self.logic_inputs['D0']}",
                *(f"{n} {v}" for n, v in self.logic_inputs.items() if n != "D0"),
                f":TRIG:A:LOGI:PAT:WHE {self.logic_when}",
                f"WHE:LESSL {limit}",
                f"MOREL {limit}",
                f":TRIG:A:LOGI:PAT:DELT {limit}",
            ]
            # Preserve the analog learn string's absence of :SET even inside
            # :SETH. This fifth copy adds no setting to an analog-only setup.
            if (
                self.data_source == "DIG"
                or self.trigger_source in self.lines
                or self.trigger_type == "LOG"
                or any(line != LineState() for line in self.lines.values())
            ):
                units += [":TRIG:A:SETH:THR:" + thresholds[0], *thresholds[1:]]
        units += [
            f":DAT:ENC {self.data_encoding}",
            f"SOU {self.data_source}",
            f"STAR {self.data_start}",
            f"STOP {self.data_stop}",
            f"RESO {self.data_resolution}",
            f"COMP {self.data_composition}",
        ]
        return ";".join(units)

    # --- Handlers: common commands, status and the session -----------------------

    def _idn(self, call: Call) -> str:
        call.none()
        return f"{MAKER},{self.model},{self.serial},{CONFIG_TOKEN} FV:{self.firmware} "

    def _esr(self, call: Call) -> str:
        call.none()
        value, self.esr = self.esr, 0
        self._events_ready, self._events_pending = self._events_pending, []
        return str(value)

    def _rst(self, call: Call) -> None:
        call.none()
        self._held_run = False
        self._default_settings()
        # CH1's reset scale in the December 19 restore experiment differs
        # from the 500 mV/div found at startup on December 13.
        self.channels["CH1"].scale = 0.1

    def _allev(self, call: Call) -> str:
        call.none()
        if self._events_ready:
            ready, self._events_ready = self._events_ready, []
            return ",".join(f'{code},"{text}"' for code, text in ready)
        return PENDING_EVENTS if self._events_pending else NO_EVENTS

    def _set_header(self, call: Call) -> None:
        self.header = call.switch()

    def _header(self, call: Call) -> str:
        call.none()
        return str(int(self.header))

    def _set_lock(self, call: Call) -> None:
        self.lock = call.keyword("ALL", "NONe")

    def _lock(self, call: Call) -> str:
        call.none()
        return self.lock

    def _unlock(self, call: Call) -> None:
        call.keyword("ALL")
        self.lock = "NON"

    def _set_alias(self, call: Call) -> None:
        self.alias = call.switch()

    def _alias(self, call: Call) -> str:
        call.none()
        return str(int(self.alias))

    def _learn(self, call: Call) -> str:
        call.none()
        if self.header:
            raise self._not_modelled("SET? with headers on")
        return self._learn_string()

    # --- Handlers: acquisition and trigger ---------------------------------------

    def _set_acq_state(self, call: Call) -> None:
        on = call.switch(on="RUN", off="STOP")
        if on and self._in_restore:  # before the settings: run once they are in
            self._held_run = True
        elif on:
            self._begin_run(self._actor)  # running, it starts over
        else:  # a stop acts where it stands, with the settings of the moment
            self._held_run = False
            self._end_run(self._actor)

    def _acq_state(self, call: Call) -> str:
        call.none()
        return str(int(self._acquiring is not None))

    def _set_stop_after(self, call: Call) -> None:
        self.stop_after = call.keyword("RUNSTop", "SEQuence")

    def _stop_after(self, call: Call) -> str:
        call.none()
        return self.stop_after

    def _set_acq_mode(self, call: Call) -> None:
        previous = self.acq_mode
        self.acq_mode = call.keyword("SAMple", "AVErage")
        if self.acq_mode != previous:
            self._setting_changed()
        else:
            self._restart_waiting_single()

    def _acq_mode(self, call: Call) -> str:
        call.none()
        return self.acq_mode

    def _set_numavg(self, call: Call) -> None:
        count = call.integer()
        if count not in AVERAGE_COUNTS:
            raise call.refuse(222, "Data out of range")
        self.num_avg = count
        self._restart_waiting_single()

    def _restart_waiting_single(self) -> None:
        run = self._acquiring
        if run is not None and run.single and run.phase == "READY":
            self._setting_changed()

    def _numavg(self, call: Call) -> str:
        call.none()
        return str(self.num_avg)

    def _set_numenv(self, call: Call) -> None:
        # Only the value the learn string carries (SIM_ASSUMPTIONS, SET?).
        call.keyword("INFInite")

    def _numacq(self, call: Call) -> str:
        call.none()
        return str(self._count)

    def _trigger_state(self, call: Call) -> str:
        call.none()
        return self._shown(self.clock())

    def _set_trigger(self, call: Call) -> None:
        call.keyword("FORCe")
        self._force(self._actor)

    def _set_trigger_type(self, call: Call) -> None:
        previous = self.trigger_type
        self.trigger_type = call.keyword("EDGe", "LOGic", "PULSe", "BUS", "VIDeo")
        if "LOG" in (previous, self.trigger_type):
            self._setting_changed()

    def _trigger_type(self, call: Call) -> str:
        call.none()
        return self.trigger_type

    def _set_trigger_mode(self, call: Call) -> None:
        previous = self.trigger_mode
        self.trigger_mode = call.keyword("AUTO", "NORMal")
        self._setting_changed()
        if (
            self._acquiring is not None
            and self.stop_after == "SEQ"
            and self.trigger_mode != previous
            and not self._in_restore
        ):
            self._acquiring.hide_rearm = True

    def _trigger_mode(self, call: Call) -> str:
        call.none()
        return self.trigger_mode

    def _set_trigger_source(self, call: Call) -> None:
        previous = self.trigger_source
        self.trigger_source = call.keyword(*self.channel_names, "LINE", *self.lines)
        if previous in self.lines or self.trigger_source in self.lines:
            self._setting_changed()

    def _trigger_source(self, call: Call) -> str:
        call.none()
        return self.trigger_source

    def _set_slope(self, call: Call) -> None:
        self.slope = call.keyword("RISe", "FALL")
        self._setting_changed()

    def _slope(self, call: Call) -> str:
        call.none()
        return self.slope

    def _set_holdoff(self, call: Call) -> None:
        low, high = HOLDOFF_RANGE
        # Rounded down. The small addition keeps a whole step whole in floating point.
        steps = math.floor(call.number() * 1e9 / HOLDOFF_STEP_NS + 1e-6)
        self.holdoff = min(max(steps * HOLDOFF_STEP_NS / 1e9, low), high)

    def _holdoff(self, call: Call) -> str:
        call.none()
        return nr3(self.holdoff)

    def _source_level(self, call: Call) -> str:
        call.none()
        if self.trigger_source not in self.lines:
            raise Refused(113, f"Undefined header; {call.header.removesuffix('?')}")
        return nr3(self.lines[self.trigger_source].threshold)

    def _set_level(self, call: Call) -> None:
        state = self.channels[call.channel]
        state.asked_level = call.number()
        state.set_level(state.asked_level)
        self._setting_changed()

    def _level(self, call: Call) -> str:
        call.none()
        return nr3(self.channels[call.channel].trigger_level)

    # --- Logic trigger settings -----------------------------------------------

    def _set_logic_constant(self, call: Call, value: str) -> None:
        call.keyword(value)
        if value == "LOGIC":
            self.logic_class = value
        elif value == "AND":
            self.logic_function = value
        else:
            self.logic_channels[call.channel] = value

    def _logic_constant(self, call: Call, value: str) -> str:
        call.none()
        if value == "LOGIC":
            return self.logic_class
        if value == "AND":
            return self.logic_function
        return self.logic_channels[call.channel]

    def _set_logic_input(self, call: Call) -> None:
        value = call.keyword("HIGH", "LOW", "X")
        if self.logic_clock == call.line:
            if self._actor == "panel":
                self.logic_clock = "NON"  # user manual p. 68
            else:
                value = "X"  # a guess at when (SIM_ASSUMPTIONS, Logic triggering)
        self.logic_inputs[call.line] = value
        self._setting_changed()

    def _logic_input(self, call: Call) -> str:
        call.none()
        return self.logic_inputs[call.line]

    def _set_clock_source(self, call: Call) -> None:
        self.logic_clock = call.keyword("NONe", *self.lines)
        self._setting_changed()

    def _clock_source(self, call: Call) -> str:
        call.none()
        return self.logic_clock

    def _set_clock_edge(self, call: Call) -> None:
        self.logic_edge = call.keyword("RISe", "FALL")
        self._setting_changed()

    def _clock_edge(self, call: Call) -> str:
        call.none()
        return self.logic_edge

    def _set_when(self, call: Call) -> None:
        self.logic_when = call.keyword("TRUe", "MOREThan", "LESSThan")
        self._setting_changed()

    def _when(self, call: Call) -> str:
        call.none()
        return self.logic_when

    def _set_logic_time(self, call: Call) -> None:
        ns = (Fraction(str(call.number())) * 10**9 + Fraction(1, 2)) // 1
        self.logic_time = min(max(ns, 2), 4 * 10**9) / 1e9
        self._setting_changed()

    def _logic_time(self, call: Call) -> str:
        call.none()
        return nr3(self.logic_time)

    # --- Handlers: channels and the timebase -------------------------------------

    def _set_select(self, call: Call) -> None:
        on = self.channels[call.channel].on = call.switch()
        self._move_control(call.channel, on)
        if on:
            self._setting_changed()

    def _select(self, call: Call) -> str:
        call.none()
        return str(int(self.channels[call.channel].on))

    def _set_scale(self, call: Call, *, learned: bool = False) -> None:
        state = self.channels[call.channel]
        value = call.number()
        state.scale = value if learned else truncate(value)
        state.clip_settings()
        state.set_level(state.trigger_level)
        self._setting_changed()

    def _scale(self, call: Call) -> str:
        call.none()
        return nr3(self.channels[call.channel].scale)

    def _set_offset(self, call: Call, *, learned: bool = False) -> None:
        state = self.channels[call.channel]
        offset = call.number()
        limit = state.offset_limit()
        if abs(offset) > limit and not learned:
            raise call.refuse(222, "Data out of range")
        state.offset = min(max(offset, -limit), limit)
        state.set_level(state.trigger_level)
        self._setting_changed()

    def _offset(self, call: Call) -> str:
        call.none()
        return nr3(self.channels[call.channel].offset)

    def _set_position(self, call: Call) -> None:
        low, high = POSITION_RANGE
        state = self.channels[call.channel]
        state.position = min(max(call.number(), low), high)
        asked = state.asked_level
        state.set_level(state.trigger_level if asked is None else asked)
        self._setting_changed()

    def _position(self, call: Call) -> str:
        call.none()
        return nr3(self.channels[call.channel].position)

    def _set_coupling(self, call: Call) -> None:
        self.channels[call.channel].coupling = call.keyword("AC", "DC", "GND")
        self._setting_changed()

    def _coupling(self, call: Call) -> str:
        call.none()
        return self.channels[call.channel].coupling

    @staticmethod
    def _label_text(call: Call) -> str:
        given = call.one()
        if not _DOUBLE_QUOTED.fullmatch(given):
            raise call.refuse(104, "Data type error")
        if not all(" " <= c <= "~" for c in given):  # the stricter guess
            raise call.refuse(151, "Invalid string data")
        return given[1:-1].replace('""', '"')

    def _set_label(self, call: Call) -> None:
        self.channels[call.channel].label = self._label_text(call)

    def _label(self, call: Call) -> str:
        call.none()
        return _quoted(self.channels[call.channel].label)

    def _set_gain(self, call: Call) -> None:
        gain = call.number()
        if gain <= 0:
            raise call.refuse(222, "Data out of range")
        state = self.channels[call.channel]
        # Compare logarithms directly so even a very small gain can snap.
        ratio = min(PROBE_RATIOS, key=lambda r: abs(math.log(r) + math.log(gain)))
        snapped = 1 / ratio
        if snapped != state.gain:
            # Preserve the input values exactly at the 200 mV/div boundary.
            factor = Fraction(str(state.gain)) / Fraction(str(snapped))
            state.scale = float(Fraction(str(state.scale)) * factor)
            state.offset = float(Fraction(str(state.offset)) * factor)
            state.gain = snapped
            state.set_level(state.trigger_level)
            self._setting_changed()

    def _gain(self, call: Call) -> str:
        call.none()
        return nr3(self.channels[call.channel].gain)

    def _probe_type(self, call: Call) -> str:
        call.none()
        return f'"{self.channels[call.channel].probe_type}"'

    def _set_bandwidth(self, call: Call) -> None:
        state = self.channels[call.channel]
        given = call.one().upper()
        if given in spellings("TWEnty"):
            state.bandwidth = TWENTY_MHZ
        elif given in spellings("FULl"):
            state.bandwidth = self.bandwidth_hz
        else:
            value = call.number()
            if value <= 0:
                raise call.refuse(222, "Data out of range")
            split = math.sqrt(TWENTY_MHZ * self.bandwidth_hz)
            state.bandwidth = TWENTY_MHZ if value < split else self.bandwidth_hz

    def _bandwidth(self, call: Call) -> str:
        call.none()
        return nr3(self.channels[call.channel].bandwidth)

    def _set_time_scale(self, call: Call) -> None:
        value = call.number()
        if value <= 0:
            raise call.refuse(222, "Data out of range")
        self.time_scale = min(TIME_STEPS, key=lambda s: abs(math.log(s / value)))
        self._setting_changed()

    def _time_scale(self, call: Call) -> str:
        call.none()
        return nr3(self.time_scale)

    def _set_delay_mode(self, call: Call) -> None:
        self.delay_mode = call.switch()

    def _delay_mode(self, call: Call) -> str:
        call.none()
        return str(int(self.delay_mode))

    def _set_delay_time(self, call: Call) -> None:
        self.delay_time = call.number()

    def _delay_time(self, call: Call) -> str:
        call.none()
        return nr3(self.delay_time)

    def _set_record_length(self, call: Call) -> None:
        # The learn string writes the actual length, so it is accepted back.
        nominal = {100_000: 100_000, 125_000: 100_000}
        nominal |= {1_000_000: 1_000_000, 1_250_000: 1_000_000}
        given = call.integer()
        if given not in nominal:
            raise call.refuse(222, "Data out of range")
        self.record_length = nominal[given]

    def _record_length(self, call: Call) -> str:
        call.none()
        return str(self._actual_record())

    # --- Digital lines --------------------------------------------------------

    def _move_control(self, name: str, on: bool) -> None:
        if on:
            self.control = name
        elif self.control == name:
            inputs = self.channels | self.lines
            self.control = next((n for n, state in inputs.items() if state.on), "CH1")

    def _set_control(self, call: Call) -> None:
        self.control = call.keyword(*self.channels, *self.lines)

    def _control(self, call: Call) -> str:
        call.none()
        return self.control

    def _set_line(self, call: Call) -> None:
        line = self.lines[call.line]
        line.on = call.switch()
        self._move_control(call.line, line.on)
        if self._acquiring is not None:
            self._setting_changed()

    def _line(self, call: Call) -> str:
        call.none()
        return str(int(self.lines[call.line].on))

    def _set_digital_label(self, call: Call) -> None:
        label = self._label_text(call)
        if len(label) > 31 or '"' in label:
            raise call.refuse(151, "Invalid string data")
        self.lines[call.line].label = label

    def _digital_label(self, call: Call) -> str:
        call.none()
        return _quoted(self.lines[call.line].label)

    def _set_threshold(self, call: Call) -> None:
        value = {"TTL": 1.4, "ECL": -1.3}.get(call.one().upper())
        if value is None:
            value = min(20, max(-20, call.number()))
        steps = math.floor(abs(Fraction(str(value))) * 50 + Fraction(1, 2))
        threshold = math.copysign(steps / 50, value)
        assert call.suffix is not None
        first = call.suffix // 8 * 8
        for i in range(first, first + 8):
            self.lines[f"D{i}"].threshold = threshold
        self._setting_changed()

    def _threshold(self, call: Call) -> str:
        call.none()
        return nr3(self.lines[call.line].threshold)

    def _digital_grid(self) -> tuple[int, float]:
        """Points and seconds per point, capped at 1 GS/s or 500 MS/s."""
        length = self._actual_record()
        dt = max(1 / MAX_SAMPLE_RATE, 10 * self.time_scale / length)
        pods = {i // 8 for i, line in enumerate(self.lines.values()) if line.on}
        if len(pods) == 2 and dt <= 1 / MAX_SAMPLE_RATE:
            return length // 2, dt * 2
        return length, dt

    def _digital_zero(self, length: int, dt: float) -> float:
        if self.delay_mode:
            return self.delay_time - length * dt / 2
        return -length * dt * self.trigger_position / 100

    def _digital_length(self, call: Call) -> str:
        call.none()
        return nr3(self._digital_grid()[0])

    def _digital_rate(self, call: Call) -> str:
        call.none()
        return nr3(1 / self._digital_grid()[1])

    # --- Handlers: waveform transfer ---------------------------------------------

    def _set_source(self, call: Call) -> None:
        if call.one().upper() in self.lines:
            raise self._not_modelled(f"DATa:SOUrce {call.one()}")
        if self.lines and call.one().upper() in spellings("DIGital"):
            self.data_source = "DIG"
        else:
            self.data_source = call.keyword(*self.channel_names)

    def _source(self, call: Call) -> str:
        call.none()
        return self.data_source

    def _set_composition(self, call: Call) -> None:
        self.data_composition = call.keyword(
            "COMPOSITE_YT", "COMPOSITE_ENV", "SINGULAR_YT"
        )

    def _composition(self, call: Call) -> str:
        call.none()
        return self.data_composition

    def _set_resolution(self, call: Call) -> None:
        self.data_resolution = call.keyword("FULL", "REDUced")

    def _resolution(self, call: Call) -> str:
        call.none()
        return self.data_resolution

    def _set_encoding(self, call: Call) -> None:
        self.data_encoding = call.keyword("RIBinary", "RPBinary")

    def _encoding(self, call: Call) -> str:
        call.none()
        return self.data_encoding

    @property
    def data_width(self) -> int:
        return 4 if self.data_source == "DIG" else self._analog_width

    @data_width.setter
    def data_width(self, width: int) -> None:
        self._analog_width = width

    def _set_width(self, call: Call) -> None:
        width = call.integer()
        if self.data_source == "DIG":
            if width == 4:
                return
            raise Refused(528, f"Parameter out of range; {call.header} {call.one()}")
        if width not in (1, 2):
            raise call.refuse(222, "Data out of range")
        self.data_width = width

    def _width(self, call: Call) -> str:
        call.none()
        return str(self.data_width)

    def _set_start(self, call: Call) -> None:
        self.data_start = self._point(call)

    def _start(self, call: Call) -> str:
        call.none()
        return str(self.data_start)

    def _set_stop(self, call: Call) -> None:
        self.data_stop = self._point(call)

    def _stop(self, call: Call) -> str:
        call.none()
        return str(self.data_stop)

    @staticmethod
    def _point(call: Call) -> int:
        point = call.integer()
        if point < 1:
            raise call.refuse(222, "Data out of range")
        return point

    def _preamble(self, call: Call, name: str | None) -> str:
        call.none()
        self._check_waveform_source(call)
        fields = self._preamble_fields(self.data_source)
        if name is not None:
            return fields[name]
        if self.header:
            raise self._not_modelled("WFMOutpre? with headers on")
        return ";".join(fields.values())

    def _wavfrm(self, call: Call) -> bytes:
        call.none()
        self._check_waveform_source(call)
        if self.header:
            raise self._not_modelled("WAVFrm? with headers on")
        ch = self.data_source
        if ch == "DIG":
            if self.data_composition != "SINGULAR_YT":
                raise self._not_modelled(f"WAVFrm? on DIG with {self.data_composition}")
            if self.data_resolution != "FULL":
                raise self._not_modelled(f"WAVFrm? on DIG with {self.data_resolution}")
        data = self._codes(ch)
        size = str(len(data))
        source = self._source_record(ch)
        self._log(
            "waveform",
            seq=self._seq,
            source=ch,
            acquisition=None if source is None else source.id,
            current=source is not None and source is self._record,
            composition=self.data_composition,
            available=self.data_composition in self._compositions(),
        )
        preamble = ";".join(self._preamble_fields(ch).values())
        return f"{preamble};#{len(size)}{size}".encode("latin-1") + data

    # --- Handlers: screen images -------------------------------------------------

    def _set_image_format(self, call: Call) -> None:
        self.image_format = call.keyword("PNG", "BMP", "TIFf")

    def _image_format(self, call: Call) -> str:
        call.none()
        return self.image_format

    def _set_ink_saver(self, call: Call) -> None:
        self.ink_saver = call.switch()

    def _ink_saver(self, call: Call) -> str:
        call.none()
        return str(int(self.ink_saver))

    def _hardcopy(self, call: Call) -> bytes:
        call.keyword("START")
        if self.image_format != "PNG":
            raise self._not_modelled(f"HARDCopy START in {self.image_format}")
        return self._draw_screen()

    def _draw_screen(self) -> bytes:
        """The record on screen: ten divisions about its centre, each trace where
        its channel's position puts it now (bench 2026-12-23)."""
        record, tdiv = self.record, self.time_scale
        traces: dict[str, tuple[np.ndarray, str]] = {}
        if record is not None and record.complete:
            tdiv = record.time_scale
            half = PRE_DIVS * tdiv
            for name, state in self.channels.items():
                if state.on and name in record.channels:
                    codes = np.frombuffer(self._record_codes(record, name), np.int8)
                    beyond = 1 - half / _half_record(tdiv, record.length)
                    cut = round(codes.size * beyond / 2)
                    was = record.settings[name]
                    moved = round((state.position - was.position) * LEVELS_PER_DIV[1])
                    shown = codes[cut : codes.size - cut].astype(np.int16) + moved
                    traces[name] = shown, _plain(was.scale, "V")
        return draw(traces, f"{_plain(tdiv, 's')}/div", LEVELS_PER_DIV[1])


def simulator(
    unit: UnitConfig,
    state_file: Path | None,
    kill_after: str | None,
    stall_after: str | None,
) -> SimMSO2000:
    """The driver's simulator hook: the unit's simulated scope, answering *IDN? with
    the bench file's serial. Its model and firmware come from the environment's
    ``BEAMFIND_SIM_MODEL`` and ``BEAMFIND_SIM_FIRMWARE`` if set (the MSO2024B on
    v1.56 otherwise), and its channel count from the model number's last digit.
    ``state_file`` is ignored: the simulated scope keeps no state between
    processes, so a restarted server finds a fresh one."""
    model = os.environ.get("BEAMFIND_SIM_MODEL") or MODEL
    firmware = os.environ.get("BEAMFIND_SIM_FIRMWARE") or FIRMWARE
    return SimMSO2000(
        model=model,
        firmware=firmware,
        serial=unit.instrument_serial,
        channels=_channel_count(model),
        kill_after=kill_after,
        stall_after=stall_after,
    )
