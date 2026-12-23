"""The Keithley 2220 and 2230 supplies, simulated (Design 15; plan Task 14).

``Sim2230`` is the instrument every later 2230 test runs against: the driver's, the
tools' and the safety property's. Its fidelity is a safety property, so it follows
the bench where the bench has spoken (``docs/Instruments.md``, the 2230 section) and
the programmer manual (Series 2200 Programming Technical Reference, 2220S-907-01
Rev B) elsewhere. Its assumptions are in ``SIM_ASSUMPTIONS``, each saying whether the
bench has settled it. Where it has to guess, it guesses the stricter way: it never
accepts what the supply might refuse, and never protects what the supply might not.

What it models:
- **Models:** any 2220 or 2230 model name, on any firmware string, as its
  ``*IDN?`` reply gives them; by default the bench's 2230-30-1 on 1.15-1.03. Other
  names and firmware change only that reply, and a 2220 is that 2230 with CH3
  absent (``SIM_ASSUMPTIONS``: other models and firmware, and two-channel models).
- **Recognition** from its own command table, written from the manual's syntax and
  its capitals (the short form), not from the catalog's: a misspelt wire form in the
  catalog then fails against it. An unrecognised header queues ``170, "Invalid
  command"`` and gets no reply, so reading after it wedges the sim (``stalled``)
  until a USBTMC clear, as the supply does. Every ``OUTPut:PON`` form is one of them
  (ruling R26), and is also recorded in ``pon_received``.
- **Local mode:** the catalog replies and local ``*CLS`` follow the 2026-12-11
  16:17Z bench run. Applying -200 to other forms is an extrapolation.
- **Outputs:** ``OUTPUT:ENABLE?`` reads the enable; ``CHANNEL:OUTPUT?`` reads
  whether the master and enable are on and the channel has not timed out
  (bench 2026-12-11 16:29Z and 17:50Z).
- **Readings:** a resistive load per channel (``loads``, ohms; none is an open
  circuit) with constant-current limiting, answered in ``%g`` form. An output that
  is off reads 0, or the voltage ``leave_voltage`` left on it.
- **Timers** per channel, run on ``clock``: a live channel's count runs from when it
  went live, and while its timer is on its deadline is that moment plus the delay set
  now, so a delay write or TIMER ON moves the deadline, never the start, and one
  already passed turns the channel off at once (bench 2026-12-12, the four
  timer-rearm runs). The sim also models **caps** (``VOLTage:LIMit``), setups
  (``*SAV``, ``*RCL``), the error queue and delayed replies.
- **Clears** leave the outputs as they were, and each is logged in ``clear_log`` with
  the channels live then (bench 2026-12-11 16:45Z and 16:46Z).
  ``clear_drops_outputs=True`` plays a model or firmware that turns its outputs off
  at a clear instead (SIM_ASSUMPTIONS: clears on other firmware): the master goes
  off, after the log has named what was live.
- **Power cycles** (``power_cycle()``): every output drops, and the state the supply
  saved comes back, as it stood ``SAVE_DELAY_S`` (2 s) before the power loss: the
  setpoints, caps, enables and timer arming with POSetup RCL0, and, with
  ``output_recall`` (the panel's Output Recall setting, off by default as on the
  bench's unit), the master and each channel live at any moment from then to the
  power loss, its timer counting afresh from power-up (bench 2026-12-11 16:50Z and
  2026-12-13; SIM_ASSUMPTIONS: power-on output, saved outputs and saved settings at
  power-up).
- **READ_STB fails with EIO,** as on the bench (ruling R32), so only a driver that
  reads blind (StbMode.NONE) works against it. ``answers_read_stb=True`` makes a
  device that answers it, with MAV set once a reply is ready, for tests that need one.
- **Transitions:** every change to the master, an enable, a setpoint, a cap, a timer
  setting or a channel's live state, with its origin: the ``server`` (a message), the
  ``panel`` (a test's front-panel action), a ``timer``, the ``power`` or a ``clear``
  that drops the outputs (``clear_drops_outputs``).
- **Test controls:** ``ignore_next``, ``garble_next``, ``error_on_next`` and
  ``hold_next``; ``gone`` (unplugged); ``power_cycle()``; and the test-only
  ``kill_after`` and ``stall_after`` for the cross-process tests.

A control's prefix, like ``reply_delay_s``'s, matches a message that starts with it
as sent, or with each header word in its long form (``VOLT 5`` matches ``VOLTAGE``).
A message takes its controls when it arrives, so one set while it is held applies to
the next matching message.

Timers are evaluated whenever the sim is used: by ``handle``, the port's reads,
``live``, ``measured``, ``tick`` and the panel actions. After advancing a
fake clock, call ``tick()`` (or ``live()``) before reading ``transitions``.
"""

import errno
import json
import math
import os
import re
import signal
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from itertools import count
from pathlib import Path
from typing import Any, Literal

from beamfind.sim.kernel import SimDevice
from beamfind.supply.combine import PARALLEL_I1I2, SERIES_V1V2
from beamfind.transports.usbtmc import MAV

CHANNELS = ("CH1", "CH2", "CH3")
# *IDN?'s third field for a sim given no serial, a placeholder: a simulated unit
# takes its bench file's instrument_serial.
SERIAL = "1234567"
IDN = f"Keithley instruments, 2230-30-1, {SERIAL}, 1.15-1.03"  # Instruments, 2026-12-09
VERSION = "1991.1"  # SYSTEM:VERSION? (probe, 2026-12-10)
MODULE = "6300  , 1.03"  # SYSTEM:MODULE?, with its two spaces (probe, 2026-12-10)
NO_TEXT = "No Text Data!"  # DISPLAY:TEXT? with no text set (probe, 2026-12-10)
GARBLED = "?#!"

# Each channel's range. A never-set cap reads 30.1 V on CH1 and CH2 and 6.1 V on CH3
# (bench, 2026-12-10), taken as the most each can be set to; the currents are the
# 2230-30-1's nameplate. A 2220's CH1 and CH2 take the same (SIM_ASSUMPTIONS).
VOLTS_MAX = {"CH1": 30.1, "CH2": 30.1, "CH3": 6.1}
AMPS_MAX = {"CH1": 1.5, "CH2": 1.5, "CH3": 5.0}
# The channels of each series, by how its model names start.
_SERIES_CHANNELS = {"2220": CHANNELS[:2], "2230": CHANNELS}
TIMER_MIN_S, TIMER_MAX_S = 0.01, 60000.0  # OUTPut:TIMer:DELay (p. 2-31)
TEXT_MAX = 48  # DISPlay:TEXT (p. 2-14)
SLOTS = range(1, 31)  # *SAV and *RCL (p. 2-23, 2-24)
ERROR_QUEUE_SIZE = 32  # p. 3-9

# How long a reply takes to become ready, per prefix: MEASure about 0.66 s on the
# bench, FETCh 4 ms (Instruments).
DEFAULT_REPLY_DELAY_S = {"MEASURE": 0.66}
HOLD_LIMIT_S = 10.0  # the longest a hold_next waits for its release
STALL_S = 60  # stall_after's real-time sleep

# How late the supply saves its state for a power-up: the bench saw 1 to 2 s, by hand,
# with Output Recall on (2026-12-13); the longer is the stricter guess, as more
# outputs turned off come back and more changes are lost (SIM_ASSUMPTIONS: saved
# outputs and saved settings at power-up).
SAVE_DELAY_S = 2.0
# The default setup (p. C-1), restored by *RST and by a power cycle with POSetup RST.
DEFAULT_VOLTS = 1.0
DEFAULT_AMPS = 0.1
DEFAULT_TIMER_S = 60.0

# Standard Event Status Register bits (p. 3-4) and Status Byte bits (p. 3-3).
OPC, QYE, DDE, EXE, CME, PON = 0x01, 0x04, 0x08, 0x10, 0x20, 0x80
EAV, ESB, RQS = 0x04, 0x20, 0x40
# Operation condition bits (p. 3-5): output on, constant current, constant voltage.
COND_ON, COND_CC, COND_CV = 0x08, 0x02, 0x01

COMBINE_MODES = ("NONE", "SERIES", "PARALLEL", "TRACK")
PAIRED_MODE_REPLIES = {"SERIES": "Series", "PARALLEL": "Parallel"}
PAIRED_RATINGS = {"SERIES": SERIES_V1V2.rating, "PARALLEL": PARALLEL_I1I2.rating}
MEMBER_RATING = (30.0, 1.5)  # 2230-30-1 nameplate, independent of the 30.1 V cap

NO_ERROR = '0, "No error"'
INVALID = (170, "Invalid command")  # fw 1.15-1.03's text (bench, 2026-12-10)
EXECUTION = (-200, "Execution error")  # bench run 1
INTERRUPTED = (-410, "Query INTERRUPTED")  # bench, 2026-12-10
OVERFLOW = (-350, "Queue overflow")  # the brief's text (p. 3-9)
# The manual's texts (tables 3-10, 3-11); the firmware's weren't seen.
BAD_SUFFIX = (114, "Numeric suffix is invalid value")
WRONG_TYPE = (140, "Wrong type of parameter(s)")
WRONG_COUNT = (150, "Wrong number of parameters")
UNMATCHED_QUOTE = (160, "Unmatched quotation mark in parameters (single/double)")
TOO_LONG = (191, "Too many char")
CONFLICT = (-221, "Settings conflict")
OUT_OF_RANGE = (-222, "Data out of range")
OVERFLOWED = (120, "Parameter overflowed")  # bench, 2026-12-15 and 2026-12-17

SIM_ASSUMPTIONS: list[str] = [
    (
        "Local mode: the bench found 47 of 81 query forms answered, with"
        " selected-channel queries reading the panel's channel. The other catalog"
        " forms got no reply and queued -200. A read without a reply wedges the"
        " transport. Local *CLS leaves earlier errors queued; the -200 the sim also"
        " queues for it is its own assumption."
        " Settled on the bench (2026-12-11 16:17Z)."
    ),
    (
        "Other local forms: the sim extrapolates -200 to unrecognised queries and"
        " to settings generally, with SYSTem:REMote and SYSTem:LOCal accepted."
        " The bench also saw selection, setpoint, output and cap writes refused in"
        " local."
        " On 2026-12-09 *OPT? got no reply and left the error queue empty, with"
        " its mode unrecorded. Not yet settled on the bench."
    ),
    (
        "Cap writes in local mode: after SYSTem:LOCal, a VOLTage:LIMit or"
        " VOLTage:LIMit:STATe write queues -200 and changes nothing, as the"
        " selection and setpoint writes do, while INSTrument:SELect?,"
        " VOLTage:LIMit? and VOLTage:LIMit:STATe? answer."
        " Settled on the bench (2026-12-15, fw 1.15-1.03)."
    ),
    (
        "Every OUTPut:PON form, set or query, is unrecognised in remote: 170, no"
        " reply and no change. The sim uses the same -200 for"
        " local PON queries as for other unanswered local queries. The bench"
        " excluded PON from the 2026-12-11 16:17Z matrix and has exercised only"
        " its query forms in remote. Not yet settled on the bench."
    ),
    (
        "CHANnel:OUTPut and OUTPut:ENABle both set the enable in the sim except"
        " for the paired stop below. The bench used OUTPut:ENABle alone on"
        " 2026-12-11 17:50Z. The driver sends both for a per-channel stop."
        " Not yet settled on the bench."
    ),
    (
        "A channel is live when the master and enable are on and its timer has"
        " not expired since it went live. CHANnel:OUTPut? follows the live state."
        " Settled on the bench (2026-12-11 16:29Z and 17:50Z)."
    ),
    (
        "A disabled channel's timer does not start at master-on."
        " Settled on the bench (2026-12-11 17:50Z)."
    ),
    (
        "Live-edge timer start: the sim starts an armed timer when its channel"
        " goes live. The panel enable about 7.9 s after master-on is inferred"
        " from the 30 s timer's expiry near 38 s (bench 2026-12-11 17:50Z)."
        " The run did not observe the enable time. Not yet settled on the bench."
    ),
    (
        "Timer expiry: expiry leaves its enable set but switches"
        " its live output off, and switches the master off if no output remains"
        " live. Settled on the bench (2026-12-11 16:29Z and 17:50Z)."
    ),
    (
        "Rearming after expiry: the sim lets a timed-out channel go live again on"
        " a rising master edge, or on a rising enable edge with the master on;"
        " the bench hasn't tested those edges, nor same-value OUTPut or OUTPut:ENABle"
        " writes, which don't rearm it here. Setpoint writes don't relight it: the"
        " same voltage, a current and a changed voltage each applied, with the"
        " master on, and the channel stayed off (bench 2026-12-12 13:10:54Z,"
        " relight). Extrapolated from that run: APPLy (VOLTage and CURRent with a"
        " selection, p. 2-25) doesn't relight it either, nor does a timer write"
        " (OUTPut:TIMer:DELay or OUTPut:TIMer) on it. Not yet settled on the bench."
    ),
    (
        "The sim's panel Output key can turn the master on with all channels"
        " disabled. Remote OUTPUT ON is ignored in that state (bench 2026-12-11"
        " 16:37Z); the panel path was not tested. Not yet settled on the bench."
    ),
    (
        "A live channel's timer counts from when the channel went live: while the"
        " timer is on, its deadline is that moment plus the delay set now. A delay"
        " write or TIMER ON recomputes the deadline and never restarts the count:"
        " the same delay, a shorter one, a longer one, and TIMER OFF then ON all"
        " kept the original start, and a delay shorter than the time already live"
        " turned the channel off at once, as an expiry does (the four timer-rearm"
        " runs, each on a channel whose timer was on when it went live; the sim"
        " also turns it off at once for a delay equal to that time, untested);"
        " a setpoint write alone didn't restart it either. Settled on the"
        " bench (2026-12-11 16:29Z and 2026-12-12 12:57Z to 13:07Z)."
    ),
    (
        "A channel that went live with its timer off, then had TIMER ON written: the"
        " sim counts from when it went live, as the toggle run suggests;"
        " timer_on_starts_count=True starts the count at that TIMER ON instead"
        " (later toggles resume it). Not yet settled: the bench hasn't tried it."
    ),
    (
        "Caps on a channel that is off: VOLTage:LIMit and VOLTage:LIMit:STATe are"
        " taken and read back as written, and an active cap can be raised. Turning a"
        " cap off keeps the setpoints. A VOLTage above an active cap is refused with"
        ' 120, "Parameter overflowed", and changes nothing. A cap that goes active'
        " below the setpoint, whether its value is written below it while the cap is"
        " on or the cap is turned on with its value below it, lowers the setpoint to"
        " the cap, without an error. A cap written below the setpoint while it is off"
        " is taken, and the setpoint is kept. Seen on one channel of a 2230-30-1, in"
        " remote mode, with every output off and nothing connected."
        " Settled on the bench (2026-12-15, fw 1.15-1.03)."
    ),
    (
        "Caps beyond that check: APPLy and VOLTage:UP above an active cap are"
        " refused with 120, as VOLTage is. A cap that goes active below a live"
        " channel's setpoint lowers it as it does an off channel's, and the output"
        " follows the setpoint down. *RCL of a setup whose cap is on below its"
        " setpoint, and the panel's Max Volt Set, lower it the same way, and the"
        " panel's V-set is held to an active cap. Local mode entered with the Menu"
        " key refuses the cap writes as local mode entered with SYSTem:LOCal did. A"
        " 2220, and other firmware, do as the 2230-30-1 on fw 1.15-1.03 did. Not yet"
        " settled on the bench."
    ),
    (
        "Ranges: independently, 0 to 30.1 V on CH1 and CH2 and 0 to 6.1 V on CH3"
        " (what a never-set cap reads, taken as each channel's maximum),"
        " 0 to 1.5 A, 1.5 A and 5 A (the nameplate), and a timer delay of"
        " 0.01 to 60000 s (p. 2-31), kept as sent."
        " Setpoints are quantized first. Outside these ranges the sim queues -222."
        " The sim assumes CH1 accepts setpoints up to the ratings in the"
        " programming reference (p. 2-17), 60 V / 1.5 A in SERIES and 30 V / 3 A"
        " in PARALLEL, and queues 120 above them. It takes cap writes up to"
        " the observed 60.2 V in SERIES or 30.1 V in PARALLEL."
        " Each channel has its own STEP values. Not yet settled on the bench."
    ),
    (
        "Only plain NRf numbers are taken: MIN, MAX, DEF, UP, DOWN and unit suffixes,"
        " which the manual allows, are refused with 140, since the server never sends"
        " them. Booleans are 0, 1, ON or OFF; OUTPut:ENABle"
        " takes 0 or 1 (p. 2-29); a string is quoted, at most 48 characters, else"
        " 191. Not yet settled on the bench."
    ),
    (
        "Argument errors: a wrong count queues 150, a wrong type 140, an unmatched"
        " quote 160, a value out of range -222 and a numeric suffix that names none"
        " of the model's channels (other than 1 to 3 on a 2230)"
        " 114 (the manual's codes and texts, tables 3-10 and 3-11: the firmware's 170"
        " text differs from the manual's, so these may too), and the command has no"
        " effect. A query with an argument error gives no reply, so the read wedges."
        " Not yet settled on the bench."
    ),
    (
        "Also unrecognised (170; a query wedges): a set form of a query-only header,"
        " a query of a set-only one, a bare header that matches two commands"
        " (STATus:OPERation:INSTrument?), a header without its numeric suffix, and a"
        " chained message (';', p. 2-5), which the server never sends. Not yet"
        " settled on the bench."
    ),
    (
        "Not modelled, so answered as unrecognised (170; a query wedges): *TRG,"
        " TRIGger, *TST?, SYSTem:KEY, INSTrument:COUPle's set and the triggered-level"
        " sets, all refused by the catalog. INSTrument:COUPle? therefore reads NONE"
        " and the triggered levels read 0, as found on the bench. Not yet settled"
        " on the bench."
    ),
    (
        "A reply queues behind an unread one (as ScriptedDevice"
        " does), though the manual says each new message empties the output queue (p."
        " 3-9). Not yet settled on the bench."
    ),
    (
        "READ_STB fails with EIO and changes nothing. The bench saw it fail"
        " once, after *IDN?, and that it always"
        " fails is the assumption. answers_read_stb=True gives a device that answers"
        " it, with MAV set once a reply is ready: more permissive than the supply,"
        " for tests only. Not yet settled on the bench."
    ),
    (
        'Status: the sim queues -350, "Queue overflow" as the 32nd entry. Page 3-9'
        ' says the 32nd event becomes event code 350, "Queue Overflow"; table 3-12'
        ' gives -350 as "Too many errors", the text the bench read when the queue'
        " overflowed (2026-12-11 16:17Z). Errors set *ESR? bits by class (p. 3-4),"
        " and *STB? has EAV, MAV, ESB and the summary bit (p. 3-3). The"
        " operation and questionable event registers aren't latched, the questionable"
        " conditions read 0, and the operation conditions are computed (on, CC, CV)."
        " Not yet settled on the bench."
    ),
    (
        "*SAV and *RCL store and restore setpoints, enables, caps and timer settings"
        " (user manual p. 17 lists setpoints and protection settings; the enables are"
        " assumed). Both are refused with -221 in a combined mode (user manual p. 9),"
        " and *RCL of an empty slot with -200. *RST restores the default setup (p."
        " C-1) and leaves the enables. A setup recalled on a live channel moves its"
        " timer's deadline as a delay or TIMER ON write does, never its count's"
        " start (extrapolated from the 2026-12-12 timer-rearm runs). Not yet settled"
        " on the bench."
    ),
    (
        "APPLy selects its channel (p. 2-25: it replaces INST, VOLT and CURR) and"
        " takes exactly three arguments. Not yet settled on the bench."
    ),
    (
        "Combined mode readbacks: INSTrument:COMbine? replies Series, Parallel or"
        " NONE. In Series and Parallel, selecting CH2 is ignored without error,"
        " MEASure:VOLTage? CH2 is silent without error and ALL repeats CH1's"
        " voltage in the CH2 slot (the first run); MEASure:CURRent? CH1, CH3 and"
        " ALL reply, ALL repeating CH1's current in the CH2 slot, without error"
        " (the second). Both runs had the outputs off. Settled on the bench"
        " (2026-12-11 16:23:51Z and 2026-12-12 13:14:40Z)."
    ),
    (
        "Live SERIES stop: on a 2230-30-1 with CH1 at 2 V / 0.1 A"
        " (1.997 V / 0.0998 A under load) and CH3 disabled, selecting CH3 and"
        " CH1 kept SERIES. CHANNEL:OUTPUT OFF then OUTPUT:ENABLE 0 on CH1 left"
        " the master and pair off at 0.5 s. ALL voltages were 0 / 0.0074 /"
        " 0.00008 V and CH1 read enabled but off, without errors. Within"
        " 6 s the mode read NONE, CH1 and CH2 were both enabled at 1 V / 0.1 A"
        " each and the cap range was back to 30.1 V from 60.2 V."
        " Settled on the bench (2026-12-17 09:58–09:59Z)."
    ),
    (
        "Live pair, master OUTPUT OFF: on a 2230-30-1 with no load, SERIES at 3 V"
        " and then PARALLEL at 2 V, 0.1 A each. OUTPUT OFF alone stopped the pair,"
        " once in each mode. 0.5 s later OUTPUT? and CH1's CHANNEL:OUTPUT? read 0"
        " and its enable still 1. MEASure:VOLTage? ALL read 0.057 V and 0.036 V"
        " after 1 s, and the mode stayed. While live, ALL gave the pair's own"
        " voltage in the CH1 and CH2 slots, and a selection of CH2 was ignored."
        " Settled on the bench (2026-12-23 15:06–15:07Z)."
    ),
    (
        "SERIES with the master off: of the commands tried on the 2230-30-1,"
        " only OUTPUT:ENABLE 0 on CH1 dropped SERIES, with NONE at the first"
        " poll (0 s). Master OUTPUT OFF, CHANNEL:OUTPUT OFF on CH1 or CH3,"
        " OUTPUT:ENABLE 0 on CH3, INSTRUMENT:SELECT CH1 and CH1's OUTPUT:ENABLE 1,"
        " OUTPUT:TIMER:DELAY 0.1, OUTPUT:TIMER OFF, VOLTAGE 1 and CURRENT 0.1"
        " kept SERIES. Settled on the bench (2026-12-17 14:01Z)."
    ),
    (
        "Remote combine commands: INSTRUMENT:COMBINE:SERIES, :PARALLEL and :OFF"
        " gave no errors. INSTRUMENT:COMBINE? read Series, Parallel and NONE,"
        " with matching OUTPUT:SERIES? and OUTPUT:PARALLEL? replies. CH3 stayed"
        " selectable. Its settings and CH1's timer settings read back unchanged."
        " CH2 was skipped while paired. Its timer read off with a 0.1 s delay"
        " before and after each round trip."
        " Settled on the bench (2026-12-17 14:01Z)."
    ),
    (
        "Combined setpoints: CH1 took VOLTAGE 40 in SERIES and CURRENT 2.5 in"
        " PARALLEL. CURRENT 1.6 in SERIES, VOLTAGE 50 above an active 45 V"
        " SERIES cap and VOLTAGE 31 in PARALLEL left CH1's setpoints unchanged"
        ' and each queued 120, "Parameter overflowed".'
        " Settled on the bench (2026-12-17 14:01Z)."
    ),
    (
        "Cap values across a remote combine: starting with both caps off at"
        " 30.1 V each, CH1 read 60.2 V in SERIES and both read 30.1 V after"
        " :OFF. Leaving SERIES with CH1 at 45 V gave 22.5 V on each member."
        " CH1 read 22.5 V in PARALLEL and both read 22.5 V after :OFF."
        " Entering SERIES again gave 45 V on CH1."
        " Settled on the bench (2026-12-17 14:01Z)."
    ),
    (
        "Live SERIES timer: with CH3 disabled, CH1 set the total voltage."
        " MEASURE:VOLTAGE? ALL repeated it in CH2's slot (1.996 V at 2 V,"
        " then 2.495 V at 2.5 V). CH1's 10 s timer ended the pair at about"
        " 10.1 s. The master read 0, CH1 stayed enabled and SERIES held."
        " Settled on the bench (2026-12-17 14:01Z)."
    ),
    (
        "Remote combine setpoints and caps: on the 2230-30-1 with outputs and"
        " caps off, :SERIES and :PARALLEL set CH1 to 1 V / 0.1 A even from"
        " 2 V and 3 V. :OFF reset both members to 1 V / 0.1 A even from"
        " 7 V / 0.05 A in SERIES or 4 V / 0.5 A in PARALLEL. Re-entering"
        " SERIES did not recall 7 V. From caps of 20 V and 30.1 V, CH1 read"
        " their sum in SERIES and 20 V in PARALLEL. Without a cap change,"
        " :OFF restored each member's own value. Both caps stayed off."
        " Settled on the bench (2026-12-19)."
    ),
    (
        "Remote combine assumptions: the sim switches both caps off even if"
        " active, keeps CH1's enable and enables CH2, so the driver cannot"
        " count on protection or on CH2 staying off with the master on."
        " It keeps CH2's timer settings and hidden cap value, applies the same"
        " rules even with live outputs and leaves the master alone. Entering"
        " TRACK from a pair splits a SERIES cap equally and bounds CH1's"
        " setpoints to the member rating. Beamfind refuses the direct TRACK"
        " command. Not yet settled on the bench."
    ),
    (
        "Paired-mode extrapolations: neither per-channel write alone stops a"
        " live pair in the sim. Only consecutive CHANNEL:OUTPUT OFF and"
        " OUTPUT:ENABLE 0 on CH1 in SERIES get credit for stopping it. In"
        " PARALLEL even those two leave it live. The sim assumes the same mode"
        " changes with live outputs, in PARALLEL (not drop-tested) and for a"
        " panel-selected CH2. On an OUTPUT:ENABLE 0 exit it enables both"
        " channels, splits CH1's voltage in SERIES or current in PARALLEL,"
        " copies the other setting and respects active caps. It splits a"
        " combined SERIES cap as on :OFF so re-entry cannot add CH2 twice."
        " Every exit to separate channels bounds both members' setpoints"
        " at their individual ratings of 30 V and 1.5 A."
        " CH3 stops alone. Master OUTPUT OFF does with CH3 live as it does with"
        " the pair alone. CH1's timer also ends the pair in PARALLEL. A live"
        " CH3 keeps running, so the pair's timeout cannot count as stopping it."
        " The sim extends the other paired readbacks to live outputs and"
        " assumes MEASure:CURRent? CH2 is silent like voltage and entering a"
        " paired mode moves a CH2 selection to CH1."
        " Not yet settled on the bench."
    ),
    (
        "Leaving combined mode at the panel: only on a panel move to NONE, the sim"
        " sets both CH1 and CH2 caps to 10.5 V and disables them, copies CH1 voltage"
        " to CH2 and CH2 current to CH1, and enables CH2. The single bench run"
        " went Series, Parallel, NONE (2026-12-11 16:23:51Z). Which step caused"
        " each change is unknown. The sim does not model combined circuit"
        " behavior. Not yet settled on the bench."
    ),
    (
        "The front panel's actions work in remote mode too: the worst case, in which"
        " the user can change anything at any time. At the bench (2026-12-11) the"
        " real 2230's panel stayed locked in remote mode, the Output key included,"
        " except for Menu, which returned it to local (press_menu); the sim keeps"
        " every panel action working in remote"
        " mode on purpose, as the worst case. SYSTem:RWLock in remote mode keeps it,"
        " and the panel lock isn't modelled; in local mode it has no effect (p. 2-48)"
        " and, like every setting there, queues -200. Not yet settled on the bench."
    ),
    (
        "A replug keeps every setting, remote mode and a wedge; only queued replies"
        " are lost, and a message held (hold_next) across it is applied as usual,"
        " since the supply stayed powered with the bytes it had received. The bench"
        " hasn't unplugged a powered supply; it has seen the USB connection drop and"
        " the supply enumerate again at a power cycle (2026-12-11 16:50Z). A power"
        " cycle: the outputs drop and come back as the Power-on output and Saved"
        " outputs at power-up entries have them, and the settings come back with"
        " SYSTem:POSetup RCL0, as the Saved settings at power-up entry has them, or"
        " reset to the default setup with RST (p. C-1), which the bench hasn't tried."
        " The rest is assumed: after it, remote off, CH1 selected, the error queue"
        " empty, *ESR?"
        " PON, no display text, and *ESE and *SRE kept unless *PSC is 1 (p. 2-14); a"
        " message held across a power cycle is lost. Not yet settled on the bench."
    ),
    (
        "Power-on output: with Output Recall off (Menu > User Settings: its factory"
        " default, and the bench supply's setting), every output comes up off, the"
        " master with it, whatever was on before, and with RCL0 the setpoints, caps,"
        " enables and timer arming survive (2026-12-11 16:50Z). With it on, tried by"
        " hand (2026-12-13): outputs that were on when the power went come back on,"
        " the master with them; a restored output's timer runs, turning it off 5 s"
        " after power-up on a 5 s delay; and an output its timer had turned off stays"
        " off, whether or not other channels kept the master on. The unit saves its"
        " state late: switched off straight after a timer fired, the output came back"
        " on, and given 1 to 2 s, it stayed off. output_recall plays the setting, off"
        " by default. Settled on the bench (2026-12-11 16:50Z and 2026-12-13)."
    ),
    (
        "Saved outputs at power-up: the bench timed the save lag by hand at 1 to 2 s,"
        " so the state saved may be the one at any moment of the last 2 s before the"
        " power loss. With output_recall, the sim restores the master if it was on at"
        " any moment of those 2 s, and each channel live at any moment of those 2 s,"
        " enabling it if need be: the stricter guess, which brings back the most. So"
        " an output turned off in those 2 s comes back on, whether its timer, the"
        " panel or a remote OUTPUT OFF turned it off (the bench tried only a timer),"
        " and so does one switched on in them, even if it went off again: the bench"
        " hasn't tried a turn-on just before a power loss. A channel live at no moment"
        " of them stays off. A restored channel takes its other settings, its cap and"
        " timer arming among them, as they stood 2 s before (Saved settings at"
        " power-up), so one armed and turned on within those 2 s can come back live"
        " with the cap and timer it had before them, none if it had none: a state no"
        " single save produces, on the stricter side. With POSetup RST, the restored"
        " channels come back at the default setup, their caps and timers off. A"
        " restored channel whose timer is on counts afresh from power-up: on a 5 s"
        " delay the bench couldn't tell that from carrying on with what was left, and"
        " afresh gives the later deadline. Not yet settled on the bench."
    ),
    (
        "Saved settings at power-up: setpoints, caps, enables and timer arming come"
        " back as they stood 2 s before the power loss, with Output Recall on or off:"
        " the bench showed that delay for the outputs, and the sim applies it to the"
        " rest by guess. It is the stricter guess, since a change made just before"
        " the power loss, a tightened cap included, can then be lost. Two exceptions,"
        " both for the enables with Output Recall on (Saved outputs at power-up): a"
        " channel restored live is enabled; and where the master was off 2 s before,"
        " every other channel's enable and timeout latch come back as at the first"
        " moment of those 2 s the master was on. With POSetup RST, the settings come"
        " back at the default setup instead. A supply just powered up has saved what it"
        " restored, so a second power loss within 2 s brings that back. Not yet"
        " settled on the bench."
    ),
    (
        "A new sim: every channel disabled, at 1 V and 0.1 A, with its timer off at"
        " 60 s and its cap at the maximum and off (p. C-1); the master off, local"
        " mode, CH1 selected; *ESE 60, *SRE 48 and *PSC 0, as found on the bench. The"
        " factory default enables every channel (user manual p. 18) and the bench"
        " found CH1 and CH2 enabled. Every channel off is the conservative start, and"
        " the tool tests assume CH2 starts disabled (with CH2 enabled, every preview"
        " would list it): tests enable what they need. Not yet settled on the bench."
    ),
    (
        "Readings are exact, with no noise and no settling time: on purpose, the sim"
        " reads an output that goes off as exactly 0 at once, unless a test left"
        " voltage on it (the Voltage left entry), and a channel without a load draws"
        " nothing. The bench measured otherwise: with the outputs off,"
        " each channel read under 1 mV, with about 0.1 to 0.3 mA of reading offset"
        " (2026-12-10 and 2026-12-11); CH2 read 0.75 V just after a real turn-off,"
        " discharging into the scope (2026-12-10); and the first reading,"
        " 1.1 s after a turn-on, had already settled (2026-12-11). FETCh reads the"
        " same values as MEASure, at once (the bench saw 4 ms); MEASure's reply"
        " takes 0.66 s, as on the bench (2026-12-09). Settled on the bench"
        " (2026-12-09, 2026-12-10 and 2026-12-11)."
    ),
    (
        "Voltage left on an output that is off: the bench has shown one, CH2's"
        " 0.75 V just after a turn-off (2026-12-10). The rest is a guess: that"
        " something else driving an output holds its reading, of either sign, that a"
        " discharge falls exponentially from the turn-off, that the output draws no"
        " current meanwhile and switches as it would without it, and that in series"
        " or parallel CH2's slot repeats what is left on CH1. Not yet settled on the"
        " bench."
    ),
    (
        "The USBTMC clear keeps the error queue and queues -410 when it drops a"
        " queued reply (bench 2026-12-10). The 2026-12-11 16:17Z local-query run"
        " retained errors across clears and observed overflow. The sim uses"
        " the manual's queue capacity; the firmware's exact overflow handling"
        " was not isolated. Not yet settled on the bench."
    ),
    (
        "A USBTMC clear leaves live outputs, enables and readings unchanged (the"
        " two live-clear runs, which didn't read the setpoints back: the sim keeps"
        " them too), and preserves remote mode (REM stayed lit through those runs,"
        " and a probe with the outputs off). Every clear logs the time and live"
        " channels."
        " Settled on the bench (2026-12-11 16:45Z, 16:46Z and 16:50Z)."
    ),
    (
        "Single-quoted display text: the sim assumes single-quote delimiters are"
        " accepted and behave like double quotes. Not yet settled on the bench."
    ),
    (
        "Other models and firmware: every 2230 model name, and every firmware"
        " string on any model, is simulated as the bench's 2230-30-1 on 1.15-1.03,"
        " differing only in what the *IDN? reply names. A clear that turns the"
        " outputs off is a separate switch, which any model and firmware may be"
        " given, the bench's own included (the Clears on other firmware entry). The"
        " 2220 names follow the Two-channel models entry and otherwise behave the"
        " same. Not yet settled on the bench."
    ),
    (
        "Two-channel models: a 2220 is simulated as the bench's 2230-30-1 on"
        " 1.15-1.03 with CH3 absent: the same remote and local modes and timers, and"
        " the same clears unless told to turn the outputs off at one, as any model"
        " may be (the Clears on other firmware entry), with CH1 and CH2 keeping the"
        " 2230's ranges and never-set caps."
        " ALL replies carry two values. In series or parallel, selecting CH2 is"
        " ignored without error and ALL repeats CH1's value in CH2's slot. CH3 is"
        " an argument error (140), as is a numeric suffix above 2 (114): a setting"
        " naming it has no effect, and a query naming it gets no reply, so the read"
        " wedges until a clear, the stricter guess. Not yet settled on the bench."
    ),
    (
        "Clears on other firmware: what a USBTMC clear does to live outputs has been"
        " seen only on the bench's 2230-30-1 on 1.15-1.03, which kept them on. Another"
        " model or firmware might turn them off. The sim keeps them unless"
        " clear_drops_outputs is set, a switch apart from the model and firmware, so"
        " any of them may be given it, the bench's own included; then a clear turns"
        " the master off, after clear_log has recorded the channels live before it."
        " Not yet settled on the bench."
    ),
]

Origin = Literal["server", "panel", "timer", "power", "clear"]


@dataclass(frozen=True)
class Transition:
    """One change, at ``t`` on the sim's clock. ``channel`` is None for the master."""

    t: float
    origin: Origin
    channel: str | None
    field: str
    old: Any
    new: Any


@dataclass
class ChannelState:
    """One channel's settings, and its timer's state on the sim's clock:
    ``live_since``, when it went live (None while it isn't); ``timer_start``, when its
    count started (its live edge; with ``timer_on_starts_count``, the first TIMER ON
    after a live edge with the timer off; None while no count runs); and
    ``timer_deadline``, ``timer_start`` plus the delay set now while the timer is on,
    or None."""

    volts: float = DEFAULT_VOLTS
    amps: float = DEFAULT_AMPS
    enabled: bool = False
    vlimit: float = 30.1
    vlimit_on: bool = False
    # A panel entry leaves the two member caps separate. Only split a cap
    # that was summed or written on the carrier in SERIES.
    series_cap: bool = False
    # Only a remote :OFF restores this value, and only until the sum changes.
    pre_series_cap: float | None = None
    timer_on: bool = False
    timer_delay: float = DEFAULT_TIMER_S
    timer_deadline: float | None = None
    live_since: float | None = None
    timer_start: float | None = None
    volts_step: float = 0.001  # VOLTAGE:STEP? and CURRENT:STEP? (probe, 2026-12-10)
    amps_step: float = 0.001
    timed_out: bool = False  # volatile; never part of a saved setup
    # What its terminals read while it is off (``leave_voltage``).
    left_volts: float = 0.0
    left_decay_s: float | None = None
    left_since: float = 0.0


# The fields *SAV stores and *RCL restores, per channel.
SETUP_FIELDS = ("volts", "amps", "enabled", "vlimit", "vlimit_on", "timer_on")
SETUP_FIELDS += ("timer_delay",)


@dataclass(frozen=True)
class _Saved:
    """What a power loss finds saved (``Sim2230._saved``). ``settings``: each
    channel's ``SETUP_FIELDS`` and timeout latch as they stood ``SAVE_DELAY_S``
    before it. ``lit``: the master was on at some moment of those seconds, and
    ``live`` the channels live at some moment of them, which Output Recall brings
    back. ``off``: each channel's enable and timeout latch at the first moment of
    them the master was on, which keep a channel Output Recall doesn't bring back
    off."""

    settings: dict[str, dict[str, Any]]
    lit: bool
    live: set[str]
    off: dict[str, tuple[bool, bool]]


class _Refused(Exception):
    """The command fails with this error and has no effect (and no reply)."""

    def __init__(self, error: tuple[int, str]) -> None:
        super().__init__(error)
        self.code, self.text = error


# --- The command table ------------------------------------------------------------


@dataclass(frozen=True)
class _Node:
    mnemonic: str  # as the manual prints it: capitals are the short form
    optional: bool
    suffix: bool  # takes a numeric suffix (<x>)

    @property
    def long(self) -> str:
        return self.mnemonic.upper()

    def spells(self, word: str) -> bool:
        word = word.upper()
        return word == self.long or word == re.sub("[a-z]", "", self.mnemonic)


_PATTERN = re.compile(
    r"(\[[A-Z][A-Za-z]*:\])?[A-Z][A-Za-z]*(<x>)?"
    r"(\[:[A-Z][A-Za-z]*\]|:[A-Z][A-Za-z]*(<x>)?)*"
)
_PATTERN_NODE = re.compile(r"\[:?([A-Za-z]+):?\]|([A-Za-z]+)(<x>)?")
_SUFFIXED = re.compile(r"([A-Za-z]+)(\d{1,6})")


def _nodes(pattern: str) -> tuple[_Node, ...]:
    if not _PATTERN.fullmatch(pattern):
        raise ValueError(f"not a pattern: {pattern!r}")
    return tuple(
        _Node(m[1] or m[2], m[1] is not None, m[3] is not None)
        for m in _PATTERN_NODE.finditer(pattern)
    )


def _match(
    nodes: tuple[_Node, ...], words: list[str]
) -> tuple[list[str], int | None] | None:
    """Each word's long form, and the numeric suffix, if ``words`` spell ``nodes``."""
    if not nodes:
        return ([], None) if not words else None
    node, rest = nodes[0], nodes[1:]
    if words:
        word, suffix = words[0], None
        if node.suffix:
            m = _SUFFIXED.fullmatch(word)
            spelt = m is not None and node.spells(m[1])
            suffix = int(m[2]) if spelt else None
        else:
            spelt = node.spells(word)
        if spelt and (tail := _match(rest, words[1:])) is not None:
            long = node.long + ("" if suffix is None else str(suffix))
            return [long, *tail[0]], suffix if suffix is not None else tail[1]
    return _match(rest, words) if node.optional else None


# A handler is a method name and any fixed arguments after the call.
Handler = tuple[str, ...]


@dataclass(frozen=True)
class _Command:
    pattern: str
    set: Handler | None
    query: Handler | None
    local: bool = False  # a set that takes effect in local mode too

    @property
    def nodes(self) -> tuple[_Node, ...]:
        return _nodes(self.pattern)


def _c(
    pattern: str,
    on_set: str | Handler | None,
    on_query: str | Handler | None,
    local: bool = False,
) -> _Command:
    def handler(given: str | Handler | None) -> Handler | None:
        return (given,) if isinstance(given, str) else given

    return _Command(pattern, handler(on_set), handler(on_query), local)


_COMMON = {
    # p. 2-13 to 2-50. *TRG and *TST? aren't modelled (SIM_ASSUMPTIONS).
    "*CLS": _c("*CLS", "_cls", None),
    "*ESE": _c("*ESE", "_set_ese", "_ese"),
    "*ESR": _c("*ESR", None, "_esr"),
    "*IDN": _c("*IDN", None, "_idn"),
    "*OPC": _c("*OPC", "_set_opc", "_opc"),
    "*PSC": _c("*PSC", "_set_psc", "_psc"),
    "*RCL": _c("*RCL", "_rcl", None),
    "*RST": _c("*RST", "_rst", None),
    "*SAV": _c("*SAV", "_sav", None),
    "*SRE": _c("*SRE", "_set_sre", "_sre"),
    "*STB": _c("*STB", None, "_stb_query"),
    "*WAI": _c("*WAI", "_wai", None),
}

_OPER = "STATus:OPERation"
_QUES = "STATus:QUEStionable"
_TABLE = [
    # Written from the manual's syntax lines, with its misprints corrected as the
    # catalog's descriptions explain (p. 2-25 CHANnel:OUTPut, p. 2-32 [:IMMediate],
    # p. 2-44 QUEStionable, APPLy). TRIGger, SYSTem:KEY and the trigger sets aren't
    # modelled (SIM_ASSUMPTIONS).
    _c("DISPlay[:WINDow][:STATe]", "_set_display", "_display"),
    _c("DISPlay[:WINDow]:TEXT[:DATA]", "_set_text", "_text"),
    _c("DISPlay[:WINDow]:TEXT:CLEar", "_clear_text", None),
    _c("FETCh[:SCALar]:CURRent[:DC]", None, ("_reading", "amps")),
    _c("FETCh[:SCALar]:VOLTage[:DC]", None, ("_reading", "volts")),
    _c("FETCh[:SCALar]:POWer[:DC]", None, ("_reading", "watts")),
    _c("MEASure[:SCALar]:CURRent[:DC]", None, ("_reading", "amps", True)),
    _c("MEASure[:SCALar]:POWer[:DC]", None, ("_reading", "watts")),
    _c("MEASure[:SCALar][:VOLTage][:DC]", None, ("_reading", "volts", True)),
    _c("INSTrument:COMbine", None, "_combine"),
    _c("INSTrument:COMbine:OFF", ("_set_combine", "NONE"), None),
    _c("INSTrument:COMbine:PARAllel", ("_set_combine", "PARALLEL"), None),
    _c("INSTrument:COMbine:SERies", ("_set_combine", "SERIES"), None),
    _c("INSTrument:COMbine:TRACk", ("_set_combine", "TRACK"), None),
    _c("INSTrument:COUPle[:TRIGger]", None, ("_constant", "NONE")),
    _c("INSTrument:SELect", "_set_select", "_select"),
    _c("[SOURce:]APPLy", "_apply", None),
    _c("[SOURce:]CHANnel:OUTPut[:STATe]", "_set_channel_output", "_channel_output"),
    _c("[SOURce:]CURRent[:LEVel][:IMMediate][:AMPLitude]", "_set_amps", "_amps"),
    _c(
        "[SOURce:]CURRent[:LEVel]:UP[:IMMediate][:AMPLitude]",
        ("_step", "amps", 1),
        None,
    ),
    _c(
        "[SOURce:]CURRent[:LEVel]:DOWN[:IMMediate][:AMPLitude]",
        ("_step", "amps", -1),
        None,
    ),
    _c(
        "[SOURce:]CURRent[:LEVel][:IMMediate]:STEP[:INCRement]",
        ("_set_step", "amps"),
        ("_get_step", "amps"),
    ),
    _c("[SOURce:]CURRent:TRIGgered[:IMMediate]", None, ("_constant", "0")),
    _c("[SOURce:]OUTPut:ENABle", "_set_enable", "_enable"),
    _c(
        "[SOURce:]OUTPut:PARallel[:STATe]",
        ("_set_mode", "PARALLEL"),
        ("_mode", "PARALLEL"),
    ),
    _c("[SOURce:]OUTPut:SERies", ("_set_mode", "SERIES"), ("_mode", "SERIES")),
    _c("[SOURce:]OUTPut[:STATe][:ALL]", "_set_master", "_master"),
    _c("[SOURce:]OUTPut:TIMer:DELay", "_set_timer_delay", "_timer_delay"),
    _c("[SOURce:]OUTPut:TIMer[:STATe]", "_set_timer", "_timer"),
    _c("[SOURce:]VOLTage[:LEVel][:IMMediate][:AMPLitude]", "_set_volts", "_volts"),
    _c(
        "[SOURce:]VOLTage[:LEVel]:UP[:IMMediate][:AMPLitude]",
        ("_step", "volts", 1),
        None,
    ),
    _c(
        "[SOURce:]VOLTage[:LEVel]:DOWN[:IMMediate][:AMPLitude]",
        ("_step", "volts", -1),
        None,
    ),
    _c(
        "[SOURce:]VOLTage[:LEVel][:IMMediate]:STEP[:INCRement]",
        ("_set_step", "volts"),
        ("_get_step", "volts"),
    ),
    # Also every spelling of [SOURce:]VOLTage:TRIGgered[:IMMediate] (p. 2-36).
    _c(
        "[SOURce:]VOLTage[:LEVel]:TRIGgered[:IMMediate][:INCRement]",
        None,
        ("_constant", "0"),
    ),
    _c("[SOURce:]VOLTage:LIMit[:LEVel]", "_set_vlimit", "_vlimit"),
    _c("[SOURce:]VOLTage:LIMit:STATe", "_set_vlimit_state", "_vlimit_state"),
    _c(
        f"{_OPER}:ENABle",
        ("_set_register", "oper.enable"),
        ("_register", "oper.enable"),
    ),
    _c(f"{_OPER}[:EVENt]", None, ("_event", "oper.event")),
    # Printed query only (p. 2-38), though table 2-5 calls it a set too.
    _c(f"{_OPER}:INSTrument[:ENABle]", None, ("_register", "oper.inst.enable")),
    _c(f"{_OPER}:INSTrument[:EVENt]", None, ("_event", "oper.inst.event")),
    _c(f"{_OPER}:INSTrument:ISUMmary<x>:CONDition", None, "_condition"),
    _c(
        f"{_OPER}:INSTrument:ISUMmary<x>:ENABle",
        ("_set_register", "oper.isum{x}.enable"),
        ("_register", "oper.isum{x}.enable"),
    ),
    _c(
        f"{_OPER}:INSTrument:ISUMmary<x>[:EVENt]",
        None,
        ("_event", "oper.isum{x}.event"),
    ),
    _c(
        f"{_QUES}:ENABle",
        ("_set_register", "ques.enable"),
        ("_register", "ques.enable"),
    ),
    _c(f"{_QUES}[:EVENt]", None, ("_event", "ques.event")),
    _c(
        f"{_QUES}:INSTrument:ENABle",
        ("_set_register", "ques.inst.enable"),
        ("_register", "ques.inst.enable"),
    ),
    _c(f"{_QUES}:INSTrument[:EVENt]", None, ("_event", "ques.inst.event")),
    _c(f"{_QUES}:INSTrument:ISUMmary<x>:CONDition", None, ("_constant", "0")),
    _c(
        f"{_QUES}:INSTrument:ISUMmary<x>:ENABle",
        ("_set_register", "ques.isum{x}.enable"),
        ("_register", "ques.isum{x}.enable"),
    ),
    _c(
        f"{_QUES}:INSTrument:ISUMmary<x>[:EVENt]",
        None,
        ("_event", "ques.isum{x}.event"),
    ),
    _c("SYSTem:ERRor", None, "_error"),
    _c("SYSTem:LOCal", ("_set_remote", False), None, local=True),
    _c("SYSTem:MODUle", None, ("_constant", MODULE)),
    _c("SYSTem:POSetup", "_set_posetup", "_posetup"),
    _c("SYSTem:REMote", ("_set_remote", True), None, local=True),
    _c("SYSTem:RWLock", ("_set_remote", True), None),
    _c("SYSTem:VERSion", None, ("_constant", VERSION)),
]
_TABLE_NODES = [(command, command.nodes) for command in _TABLE]
# fw 1.15-1.03 doesn't implement it (ruling R26): every form is unrecognised.
_PON_NODES = _nodes("[SOURce:]OUTPut:PON[:STATe]")

# Bench 2026-12-11 16:17Z (R67): the 47 answering query wires, grouped by
# command and, for FETCH/MEASURE, the four tested channel arguments.
_BY_PATTERN = {command.pattern: command for command in _TABLE}
_LOCAL_QUERIES = {_COMMON["*IDN"], _COMMON["*OPC"]} | {
    _BY_PATTERN[pattern]
    for pattern in (
        "[SOURce:]CHANnel:OUTPut[:STATe]",
        "[SOURce:]CURRent[:LEVel][:IMMediate]:STEP[:INCRement]",
        "[SOURce:]CURRent:TRIGgered[:IMMediate]",
        "[SOURce:]CURRent[:LEVel][:IMMediate][:AMPLitude]",
        "INSTrument:COMbine",
        "INSTrument:COUPle[:TRIGger]",
        "INSTrument:SELect",
        "[SOURce:]OUTPut:ENABle",
        "[SOURce:]OUTPut:PARallel[:STATe]",
        "[SOURce:]OUTPut:SERies",
        "[SOURce:]OUTPut:TIMer:DELay",
        "[SOURce:]OUTPut:TIMer[:STATe]",
        "[SOURce:]OUTPut[:STATe][:ALL]",
        "SYSTem:ERRor",
        "SYSTem:MODUle",
        "SYSTem:POSetup",
        "SYSTem:VERSion",
        "[SOURce:]VOLTage:LIMit:STATe",
        "[SOURce:]VOLTage:LIMit[:LEVel]",
        "[SOURce:]VOLTage[:LEVel][:IMMediate]:STEP[:INCRement]",
        "[SOURce:]VOLTage[:LEVel][:IMMediate][:AMPLitude]",
    )
}
_LOCAL_READINGS = {
    _BY_PATTERN[pattern]
    for pattern in (
        "FETCh[:SCALar]:CURRent[:DC]",
        "FETCh[:SCALar]:VOLTage[:DC]",
        "FETCh[:SCALar]:POWer[:DC]",
        "MEASure[:SCALar]:CURRent[:DC]",
        "MEASure[:SCALar][:VOLTage][:DC]",
        "MEASure[:SCALar]:POWer[:DC]",
    )
}
# Of the state file: 2 added the queued replies and clear_log; 3 each channel's
# live_since and timer_start; 4 the model and firmware. A file of any other version
# is refused.
STATE_VERSION = 4


# --- Messages ---------------------------------------------------------------------


@dataclass(frozen=True)
class Sent:
    """A command with the selection and remote mode sampled when due to execute."""

    seq: int
    text: str
    channel: str | None
    remote: bool | None
    discarded: bool = False


@dataclass(frozen=True)
class _Message:
    text: str  # as received, without its LF
    empty: bool = False  # white space only: ignored (p. 2-2)
    query: bool = False
    command: _Command | None = None  # None: unrecognised
    suffix: int | None = None
    long: str | None = None  # the text with each header word in its long form
    args: tuple[str, ...] = ()
    unmatched_quote: bool = False
    pon: bool = False  # an OUTPut:PON form (in any unit of a chained message)

    def matches(self, prefix: str) -> bool:
        return self.text.startswith(prefix) or (
            self.long is not None and self.long.startswith(prefix)
        )


def _split(text: str, separator: str) -> tuple[list[str], bool]:
    """``text`` split at ``separator`` outside quoted strings, in which a doubled
    quote stands for one; and whether a quote is left open."""
    parts: list[str] = []
    current: list[str] = []
    quote = None
    i = 0
    while i < len(text):
        char = text[i]
        if quote is None and char == separator:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
            if quote is None and char in "\"'":
                quote = char
            elif char == quote:
                if text[i + 1 : i + 2] == quote:
                    current.append(quote)
                    i += 1
                else:
                    quote = None
        i += 1
    parts.append("".join(current))
    return parts, quote is not None


def _header(unit: str) -> tuple[str, str]:
    """A message unit's header and the text of its arguments."""
    m = re.match(r"\s*(\S*)\s*(.*?)\s*$", unit, re.DOTALL)
    assert m is not None
    return m[1], m[2]


def _recognise(header: str) -> tuple[_Command | None, int | None, str | None, bool]:
    """The command ``header`` names (without its '?'), its suffix, its long
    spelling, and whether it is an OUTPut:PON form."""
    if header.startswith("*"):
        command = _COMMON.get(header.upper())
        return command, None, header.upper() if command else None, False
    words = header.removeprefix(":").split(":")
    if _match(_PON_NODES, words) is not None:
        return None, None, None, True
    found = [(c, m) for c, nodes in _TABLE_NODES if (m := _match(nodes, words))]
    if len(found) != 1:  # unrecognised, or ambiguous
        return None, None, None, False
    command, (long_words, suffix) = found[0]
    return command, suffix, ":".join(long_words), False


def _parse(text: str) -> _Message:
    units, _ = _split(text, ";")
    if len(units) == 1 and not units[0].strip():
        return _Message(text, empty=True)
    pon = any(_recognise(_header(u)[0].removesuffix("?"))[3] for u in units)
    if len(units) > 1:  # chained (p. 2-5): not taken
        return _Message(text, pon=pon)
    header, arg_text = _header(units[0])
    query = header.endswith("?")
    command, suffix, long, _ = _recognise(header.removesuffix("?"))
    if command is None:
        return _Message(text, query=query, pon=pon)
    args, unmatched = _split(arg_text, ",") if arg_text else ([], False)
    long_text = long + ("?" if query else "") + (" " + arg_text if arg_text else "")
    return _Message(
        text,
        query=query,
        command=command,
        suffix=suffix,
        long=long_text,
        args=tuple(arg.strip() for arg in args),
        unmatched_quote=unmatched,
        pon=pon,
    )


# --- Arguments --------------------------------------------------------------------

_NRF = re.compile(r"[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?")
_NR1 = re.compile(r"[+-]?\d{1,9}")


def _number(text: str) -> float:
    if not _NRF.fullmatch(text):
        raise _Refused(WRONG_TYPE)
    value = float(text)
    if not math.isfinite(value):
        raise _Refused(OUT_OF_RANGE)
    return value


def _integer(text: str) -> int:
    if not _NR1.fullmatch(text):
        raise _Refused(WRONG_TYPE)
    return int(text)


def _boolean(text: str) -> bool:
    match text.upper():
        case "ON" | "1":
            return True
        case "OFF" | "0":
            return False
    raise _Refused(WRONG_TYPE)


def _keyword(text: str, choices: tuple[str, ...]) -> str:
    if text.upper() not in choices:
        raise _Refused(WRONG_TYPE)
    return text.upper()


def _string(text: str) -> str:
    if len(text) < 2 or text[0] not in "\"'" or text[-1] != text[0]:
        raise _Refused(WRONG_TYPE)
    quote, body = text[0], text[1:-1]
    if quote in body.replace(quote * 2, ""):  # a second string after the first
        raise _Refused(WRONG_TYPE)
    # Bench 2026-12-11 16:21Z: doubled quotes appear verbatim on the display.
    if len(body) > TEXT_MAX:
        raise _Refused(TOO_LONG)
    return body


def _decimal(value: float) -> str:
    """The shortest decimal, as setpoints read back ("5", "0.2"; bench 2026-12-10)."""
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


@dataclass(frozen=True)
class _Call:
    args: tuple[str, ...]
    suffix: int | None

    def none(self) -> None:
        if self.args:
            raise _Refused(WRONG_COUNT)

    def one(self) -> str:
        if len(self.args) != 1:
            raise _Refused(WRONG_COUNT)
        return self.args[0]


@dataclass(frozen=True)
class _Controls:
    """The test controls a message took when it came: an ignore_next prefix, a
    garble_next prefix and an error_on_next entry, each None if none matched."""

    ignore: str | None
    garble: str | None
    error: tuple[str, int, str] | None


# --- The simulator ----------------------------------------------------------------


def _channel_names(model: str) -> tuple[str, ...]:
    """The channels ``model`` has, from its series: CH1 and CH2 for a 2220, CH1 to
    CH3 for a 2230. Any other model is refused."""
    for series, names in _SERIES_CHANNELS.items():
        if model.startswith(series):
            return names
    raise ValueError(f"not a 2220 or 2230 model: {model!r}")


class Sim2230(SimDevice):
    """A simulated Keithley 2220 or 2230 (the module docstring says what it models).

    - ``loads``: ohms per channel; a channel not named drives an open circuit.
    - ``clock``: replies, timers and transitions are measured on it.
    - ``reply_delay_s``: how long a reply takes to become ready, per prefix (module
      docstring), added to the defaults (``MEASURE`` 0.66 s).
    - ``state_file``: the state is loaded from it, if it exists, and written to it
      after every change: every handled message, read, wedge, clear, replug, timer,
      panel action and power cycle. It is the instrument's whole state, a wedge
      (``stalled``) and queued replies included, so a restarted server finds the
      supply as the last one left it.
    - ``kill_after`` (test-only): after handling a message that starts with it, write
      the state and send this process SIGKILL (Task 25).
    - ``stall_after`` (test-only): after handling a message that starts with it, the
      next ``handle`` first sleeps 60 s of real time (Task 22).
    - ``timer_on_starts_count``: the other branch of the one untested timer case
      (SIM_ASSUMPTIONS): a channel that went live with its timer off starts its count
      at the TIMER ON written afterwards, not at its live edge.
    - ``answers_read_stb``: answer READ_STB (``stb()``) instead of failing it with
      EIO as the supply does (ruling R32); for tests of a device that answers it.
    - ``clear_drops_outputs``: a USBTMC clear turns the master off, as a model or
      firmware the bench hasn't checked might (SIM_ASSUMPTIONS); a plain attribute a
      test may set later too. ``clear_log`` still records what was live before it,
      and the drop is recorded as ``clear`` transitions.
    - ``seq``: an optional counter shared with observers for numbering ``sent``.
    - ``serial``: the third field of its ``*IDN?`` reply (``SERIAL`` by default); a
      simulated unit is given its bench file's ``instrument_serial``.
    - ``model`` and ``firmware``: the instrument it plays, and the second and fourth
      fields of its ``*IDN?`` reply; by default the bench's 2230-30-1 on 1.15-1.03.
      A model starting 2220 has CH1 and CH2, one starting 2230 CH1 to CH3, and any
      other is refused: ``channel_names``, with ``volts_max`` and ``amps_max`` their
      ranges. A state file another model or firmware saved is refused too. A test
      may set ``firmware`` before the first ``*IDN?``, but not ``model``, which
      the channels follow.

    Its state is in plain attributes, which tests may set: ``remote``, ``selected``,
    ``master``, ``output_recall`` (the panel's Output Recall setting, Menu > User
    Settings, which nothing remote reads: False, its factory default and the bench
    unit's setting, brings every output up off; True brings back those live at any
    moment of the ``SAVE_DELAY_S`` before the power loss, as ``power_cycle`` says),
    ``posetup``, ``combine``, ``errors``, ``setups``, ``setpoint_quantum``,
    ``channels``. ``received`` records intake. ``sent`` records each command as it
    reaches execution. A power cycle that discards a command leaves its selection
    and remote mode unknown and sets ``discarded``.
    The other logs are ``pon_received``, ``transitions`` and ``clear_log`` (each
    USBTMC clear, with the clock time and the channels live then; ``clears`` counts
    them).
    """

    def __init__(
        self,
        loads: dict[str, float] | None = None,
        clock: Callable[[], float] = time.monotonic,
        *,
        reply_delay_s: Mapping[str, float] = {},
        state_file: Path | None = None,
        kill_after: str | None = None,
        stall_after: str | None = None,
        timer_on_starts_count: bool = False,
        answers_read_stb: bool = False,
        clear_drops_outputs: bool = False,
        seq: Iterator[int] | None = None,
        serial: str = SERIAL,
        model: str = "2230-30-1",
        firmware: str = "1.15-1.03",
    ) -> None:
        self.model = model
        self.firmware = firmware
        self.channel_names = _channel_names(model)
        self.volts_max = {ch: VOLTS_MAX[ch] for ch in self.channel_names}
        self.amps_max = {ch: AMPS_MAX[ch] for ch in self.channel_names}
        loads = dict(loads or {})
        if unknown := loads.keys() - set(self.channel_names):
            raise ValueError(f"no such channel: {', '.join(sorted(unknown))}")
        self.loads = loads
        self.clock = clock
        self.reply_delay_s = DEFAULT_REPLY_DELAY_S | dict(reply_delay_s)
        self.state_file = None if state_file is None else Path(state_file)
        self.kill_after = kill_after
        self.stall_after = stall_after
        self.timer_on_starts_count = timer_on_starts_count
        self.answers_read_stb = answers_read_stb
        self.clear_drops_outputs = clear_drops_outputs
        self.serial = serial

        self.remote = False
        self.selected = "CH1"
        self.master = False
        # Output Recall, off: its factory default, as the bench's unit is set
        # (2026-12-13). Off, every output comes up off at a power cycle.
        self.output_recall = False
        self.posetup = "RCL0"  # SYSTEM:POSETUP? (probe, 2026-12-10)
        self.combine = "NONE"
        self._paired_channel_off = False
        self.errors: list[str] = []
        self.setups: dict[int, dict[str, dict[str, Any]]] = {}
        self.setpoint_quantum = 0.001
        self.channels = {
            ch: ChannelState(vlimit=self.volts_max[ch]) for ch in self.channel_names
        }
        self.received: list[str] = []
        self.sent: list[Sent] = []
        self._seq = count() if seq is None else seq
        self.pon_received: list[str] = []
        self.transitions: list[Transition] = []
        self.clear_log: list[tuple[float, frozenset[str]]] = []
        self.display_on = True
        self.display_text: str | None = None
        self.ese, self.sre, self.psc = 60, 48, 0  # as found (probe, 2026-12-10)
        self.esr = PON
        self.registers: dict[str, int] = {}
        self.stalled = False
        self.connection = 0

        self._gone = False
        self._replies: list[tuple[bytes, float]] = []  # (data, ready_at)
        self._ignores: list[str] = []
        self._garbles: list[str] = []
        self._errors_next: list[tuple[str, int, str]] = []
        self._holds: list[tuple[str, threading.Event]] = []
        self._stall_next = False
        self._power_cycles = 0  # this instance's, so a held message knows of one
        self._lock = threading.RLock()
        self._origin: Origin = "server"
        self._t = 0.0
        if self.state_file is not None and self.state_file.exists():
            self._load(json.loads(self.state_file.read_text()))

    # --- SimDevice ---------------------------------------------------------------

    @property
    def gone(self) -> bool:
        return self._gone

    @gone.setter
    def gone(self, value: bool) -> None:
        with self._lock:
            if value and not self._gone:
                self.connection += 1  # ruling R17: the replug is a new connection
                self._replies = []
            self._gone = value
            self._save()

    @property
    def clears(self) -> int:
        """How many USBTMC clears the sim has taken."""
        return len(self.clear_log)

    def handle(self, message: bytes) -> None:
        if self._stall_next:
            self._stall_next = False
            time.sleep(STALL_S)
        text = message.decode("latin-1").removesuffix("\n")
        with self._lock:
            self._tick()
            self.received.append(text)
            parsed = _parse(text)
            if parsed.pon:
                self.pon_received.append(text)
            self._took(parsed)
            # The controls that apply to this message are those set before it came:
            # one set while it is held applies to the next.
            power_cycles = self._power_cycles
            hold = self._take(self._holds, parsed)
            taken = _Controls(
                self._take(self._ignores, parsed),
                self._take(self._garbles, parsed) if parsed.query else None,
                self._take(self._errors_next, parsed),
            )
        if hold is not None:
            hold[1].wait(HOLD_LIMIT_S)
        with self._lock:
            self._tick()
            if self._power_cycles != power_cycles:
                # A power cycle while it was held lost it (ruling R34(b)); the
                # controls wait for the next message, and it neither stalls nor
                # kills. A replug doesn't: the supply kept the bytes it had.
                self._record_send(text, None, discarded=True)
                self._give_back(taken)
                self._save()
                return
            self._record_send(text, self.selected)
            if taken.ignore is None:
                with self._acting("server"):
                    self._execute(parsed, taken)
                # A deadline the message moved into the past fires now (bench
                # 2026-12-12 13:00:36Z: off at the change).
                self._tick()
            else:  # ignored: no effect, no error; the other controls wait
                self._give_back(_Controls(None, taken.garble, taken.error))
            self._save()
            if self.kill_after is not None and parsed.matches(self.kill_after):
                # Crash holding the lock so no readback can change the saved state.
                os.kill(os.getpid(), signal.SIGKILL)
                # On macOS kill can return before the process dies.
                while True:
                    signal.pause()
            if self.stall_after is not None and parsed.matches(self.stall_after):
                self._stall_next = True

    def next_transfer(self, max_len: int) -> tuple[bytes, bool] | None:
        with self._lock:
            self._tick()
            if not self._ready():
                return None
            data, ready_at = self._replies[0]
            if len(data) > max_len:
                self._replies[0] = (data[max_len:], ready_at)
                self._save()
                return data[:max_len], False
            del self._replies[0]
            self._save()
            return data, True

    def reply_pending(self) -> bool:
        with self._lock:
            return bool(self._replies) and not self._ready()

    def on_unanswered_read(self) -> None:
        with self._lock:
            self.stalled = True
            self._save()

    def clear(self) -> None:
        """USBTMC INITIATE_CLEAR: logged in ``clear_log`` with the channels live then.
        It preserves the outputs and remote mode (bench 2026-12-11 16:45Z,
        16:46Z and 16:50Z), unless ``clear_drops_outputs``: then, once it is logged,
        it turns the master off, recorded as ``clear`` transitions (SIM_ASSUMPTIONS:
        clears on other firmware)."""
        with self._lock:
            self._tick()
            self.clear_log.append((self.clock(), frozenset(self._live())))
            if self.clear_drops_outputs:
                with self._acting("clear"):
                    self._set(None, "master", False)
            self.stalled = False
            if self._replies:
                self._replies = []
                self._queue_error(INTERRUPTED)
            self._save()

    def stb(self) -> int:
        """READ_STB: EIO, as fw 1.15-1.03 gives (bench, 2026-12-10), unless
        ``answers_read_stb``; then the status byte, with MAV once a reply is ready."""
        if not self.answers_read_stb:
            raise OSError(errno.EIO, "READ_STB failed, as on the 2230 (EIO)")
        with self._lock:
            self._tick()
            return self._status_byte()

    # --- Reading the state -------------------------------------------------------

    def tick(self) -> None:
        """Run the timers up to now on the clock."""
        with self._lock:
            self._tick()

    def live(self) -> set[str]:
        """The channels whose outputs are on now."""
        with self._lock:
            self._tick()
            return self._live()

    def measured(self, channel: str) -> tuple[float, float]:
        """``channel``'s output now, (volts, amps): its load with constant-current
        limiting, or no load; while it is off, what ``leave_voltage`` left, and 0 A."""
        with self._lock:
            self._tick()
            return self._measure(self._channel_name(channel))

    def leave_voltage(
        self, channel: str, volts: float, decay_s: float | None = None
    ) -> None:
        """What ``channel``'s terminals read whenever it is off: ``volts``, held as by
        something else that drives them, or with ``decay_s``, a time constant,
        falling from now and afresh from each turn-off. 0 takes it away."""
        with self._lock:
            state = self.channels[self._channel_name(channel)]
            state.left_volts, state.left_decay_s = volts, decay_s
            state.left_since = self.clock()
            self._save()

    # --- The front panel ---------------------------------------------------------

    def panel_press_output(self) -> None:
        """The Output On/Off key: the master switch."""
        with self._operation("panel"):
            self._set(None, "master", not self.master)

    def panel_set(
        self, channel: str, volts: float | None = None, amps: float | None = None
    ) -> None:
        """V-set and I-set; the voltage is held to the cap while it is on."""
        ch = self._channel_name(channel)
        state = self.channels[ch]
        if volts is not None:
            volts = self._quantize(volts)
            if not 0 <= volts <= self.volts_max[ch]:
                raise ValueError(f"{ch} takes 0 to {self.volts_max[ch]} V, not {volts}")
        if amps is not None:
            amps = self._quantize(amps)
            if not 0 <= amps <= self.amps_max[ch]:
                raise ValueError(f"{ch} takes 0 to {self.amps_max[ch]} A, not {amps}")
        with self._operation("panel"):
            if volts is not None:
                if state.vlimit_on:
                    volts = min(volts, state.vlimit)
                self._set(ch, "volts", volts)
            if amps is not None:
                self._set(ch, "amps", amps)

    def panel_enable(self, channel: str, on: bool) -> None:
        """Menu > Enable Channels."""
        ch = self._channel_name(channel)
        with self._operation("panel"):
            self._set(ch, "enabled", bool(on))

    def panel_select(self, channel: str) -> None:
        """A channel's Select key."""
        ch = self._channel_name(channel)
        with self._operation("panel"):
            self.selected = ch

    def panel_set_vlimit(self, channel: str, volts: float, on: bool) -> None:
        """Menu > Protection Settings > Max Volt Set."""
        ch = self._channel_name(channel)
        volts = self._quantize(volts)
        top = self.volts_max[ch]
        if not 0 <= volts <= top:
            raise ValueError(f"{ch}'s cap takes 0 to {top} V, not {volts}")
        with self._operation("panel"):
            self._set(ch, "vlimit", volts)
            self._set(ch, "vlimit_on", bool(on))
            self._hold_to_cap(ch)

    def panel_combine(self, mode: str) -> None:
        """Menu > Track CH1/CH2 or Combine CH1+CH2: NONE, SERIES, PARALLEL or TRACK."""
        if mode not in COMBINE_MODES:
            raise ValueError(
                f"combine is one of {', '.join(COMBINE_MODES)}, not {mode!r}"
            )
        with self._operation("panel"):
            was_combined = self.combine != "NONE"
            self._set_combine_mode(mode)
            if was_combined and mode == "NONE":
                # Apply the changes observed after the complete panel sequence
                # (bench 2026-12-11 16:23:51Z) on the exit edge (R69).
                for ch in ("CH1", "CH2"):
                    self._set(ch, "vlimit_on", False)
                    self._set(ch, "vlimit", 10.5)
                self._set("CH2", "volts", self.channels["CH1"].volts)
                self._set("CH1", "amps", self.channels["CH2"].amps)
                self._set("CH2", "enabled", True)

    def press_menu(self) -> None:
        """The Menu key. In remote mode it returns the 2230 to local and changes
        nothing else (the owner's test, 2026-12-11: Menu brought REM back to local
        control); the menus it opens aren't modelled. It adds no transition. In local
        mode it changes nothing."""
        with self._lock:
            if not self.remote:
                return
            self.remote = False
            self._save()

    def power_cycle(self) -> None:
        """Turn the supply off and on again: a new USB connection (ruling R17) and
        every output off, then the state it saved restored, as ``power``
        transitions. What it saved is the state as it stood ``SAVE_DELAY_S`` before
        the power loss (``_saved``): its setpoints, caps, enables and timer arming
        come back, as SYSTem:POSetup RCL0 keeps them (bench 2026-12-11 16:50Z), or
        the default setup with RST. With ``output_recall``, so do the master and
        each channel live at any moment from then to the power loss, each counting
        afresh from power-up (bench 2026-12-13, by hand; SIM_ASSUMPTIONS: power-on
        output, saved outputs and saved settings at power-up). ``gone`` is left
        alone."""
        with self._lock:
            self._tick()  # a timer due before the power loss fires at its deadline
            saved = self._saved(self.clock())
            self._power_cycles += 1
            self.connection += 1
            self._replies = []
            self.stalled = False  # re-enumeration clears halts
            with self._acting("power"):
                self._set(None, "master", False)
            with self._acting("power"):
                for ch in self.channel_names:
                    self._set(ch, "timed_out", False)
                    for name in SETUP_FIELDS:
                        self._set(ch, name, saved.settings[ch][name])
                    # Only history the old simulator left (a state file it saved)
                    # holds a setpoint above an active cap: the bench rule holds.
                    self._hold_to_cap(ch)
                if self.posetup == "RST":
                    self._default_setup()
                self.remote = False
                self.selected = "CH1"
                self.errors = []
                self.esr = PON
                self.display_text = None
                if self.psc:
                    self.ese = self.sre = 0
                if self.output_recall and saved.lit:
                    # A channel its timer had turned off stays off (bench
                    # 2026-12-13): the master's edge clears each latch, so each one
                    # not coming back is set again as it was.
                    self._set(None, "master", True)
                    for ch in self.channel_names:
                        if ch in saved.live:
                            self._set(ch, "enabled", True)
                        else:
                            enabled, latched = saved.off[ch]
                            self._set(ch, "enabled", enabled)
                            self._set(ch, "timed_out", latched)
            self._save()

    # --- Faults and test controls ------------------------------------------------

    def ignore_next(self, prefix: str) -> None:
        """Take the next matching message with no effect and no error; a query taken
        so gets no reply, so the next read wedges."""
        with self._lock:
            self._ignores.append(prefix)

    def garble_next(self, prefix: str) -> None:
        """The next matching query answers ``?#!``."""
        with self._lock:
            self._garbles.append(prefix)

    def error_on_next(self, prefix: str, code: int, text: str) -> None:
        """After the next matching message, which still takes effect, queue the
        error ``<code>, "<text>"``."""
        with self._lock:
            self._errors_next.append((prefix, code, text))

    def hold_next(self, prefix: str) -> threading.Event:
        """Handling the next matching message waits until the returned event is set,
        for at most ``HOLD_LIMIT_S``, and then goes on. It is recorded in
        ``received`` before it waits. Controls set while it waits apply to later
        messages. A power cycle meanwhile loses the held message, which then neither
        stalls nor kills; a replug doesn't, since the supply keeps the bytes it had
        received (ruling R34(b))."""
        event = threading.Event()
        with self._lock:
            self._holds.append((prefix, event))
        return event

    # --- Internals: time, changes and replies ------------------------------------

    @contextmanager
    def _operation(self, origin: Origin) -> Iterator[None]:
        with self._lock:
            self._tick()
            with self._acting(origin):
                yield
            self._save()

    @contextmanager
    def _acting(self, origin: Origin, t: float | None = None) -> Iterator[None]:
        """Changes made inside are ``origin``'s at ``t`` (now, by default). On the
        way out, each channel whose live state changed gets a transition. A channel
        that went off ends its count. One that went live starts it there (bench
        2026-12-11 17:50Z; 2026-12-12 timer-rearm), whether or not its timer is on,
        unless ``timer_on_starts_count`` and its timer is off. That includes one a
        power-up restores (``power``): its count starts afresh at power-up, the
        later of the two deadlines the bench couldn't tell apart (2026-12-13;
        SIM_ASSUMPTIONS: saved outputs at power-up)."""
        self._origin = origin
        self._t = self.clock() if t is None else t
        before = self._live()
        # Only the very next operation can complete the two-write paired stop.
        following_off = self._paired_channel_off
        try:
            yield
        finally:
            if following_off:
                self._paired_channel_off = False
            after = self._live()
            for ch in self.channel_names:
                if (ch in before) == (ch in after):
                    continue
                self.transitions.append(
                    Transition(self._t, origin, ch, "live", ch in before, ch in after)
                )
                state = self.channels[ch]
                if ch in after:
                    state.live_since = self._t
                    counts = state.timer_on or not self.timer_on_starts_count
                    if counts and origin in ("server", "panel", "power"):
                        state.timer_start = self._t
                    else:
                        state.timer_start = None
                else:
                    state.live_since = state.timer_start = None
                    state.left_since = self._t
                self._retime(ch)

    def _set(self, channel: str | None, name: str, value: Any) -> None:
        """Set a channel's field, or the master (``channel`` None), recording the
        change, if it is one."""
        target = self if channel is None else self.channels[channel]
        old = getattr(target, name)
        if old == value:
            return
        setattr(target, name, value)
        if name == "vlimit":
            target.pre_series_cap = None
        # Rearming on a fresh master or enable edge is the unsettled choice.
        if name == "master" and value:
            for ch in self.channel_names:
                self._set(ch, "timed_out", False)
        elif name == "enabled":
            self._set(channel, "timed_out", False)
        self.transitions.append(
            Transition(self._t, self._origin, channel, name, old, value)
        )

    def _saved(self, now: float) -> _Saved:
        """What a power loss at ``now`` finds saved, from the ``SAVE_DELAY_S``
        before it (``_Saved``). It undoes, newest first, each recorded change not
        older than that, back to the first that is, or to the last power-up: a unit
        that has just powered up has saved what it restored. A change recorded after
        ``now`` (on a clock that has since restarted) is older, and ends the walk
        too. A channel live at some moment of the delay is live now or has a live
        edge in it: those edges are recorded as each operation ends, so a state
        partway through one never counts."""
        master = lit = self.master
        state = {
            ch: {name: getattr(channel, name) for name in (*SETUP_FIELDS, "timed_out")}
            for ch, channel in self.channels.items()
        }
        live = self._live()

        def latches() -> dict[str, tuple[bool, bool]]:
            return {ch: (was["enabled"], was["timed_out"]) for ch, was in state.items()}

        off: dict[str, tuple[bool, bool]] = {}  # set below if the master was on
        for t in reversed(self.transitions):
            if t.origin == "power" or not now - SAVE_DELAY_S <= t.t <= now:
                break
            if t.field == "live":
                live.add(t.channel)
            elif t.channel is None:
                lit = True
                if t.new:  # just after the master went on
                    off = latches()
                master = t.old
            elif t.field in state.get(t.channel, {}):
                state[t.channel][t.field] = t.old
        if master:
            off = latches()
        return _Saved(state, lit, live, off)

    def _retime(self, ch: str, timer_on_edge: bool = False) -> None:
        """``ch``'s deadline from its count's start and the delay set now (bench
        2026-12-12 timer-rearm): one already passed is now, so the next tick turns it
        off at once, as an expiry. ``timer_on_edge``: its timer just turned on, which
        starts a count that hasn't started (``timer_on_starts_count``)."""
        state = self.channels[ch]
        if ch not in self._live():
            state.timer_deadline = None
            return
        if timer_on_edge and state.timer_start is None:
            state.timer_start = self._t
        if state.timer_on and state.timer_start is not None:
            state.timer_deadline = max(state.timer_start + state.timer_delay, self._t)
        else:
            state.timer_deadline = None

    def _tick(self) -> None:
        now = self.clock()
        fired = False
        while due := [
            (state.timer_deadline, ch)
            for ch, state in self.channels.items()
            if state.timer_deadline is not None and state.timer_deadline <= now
        ]:
            deadline, ch = min(due)
            # Cleared whatever happens: a test may have turned the channel off behind
            # the sim's back, and then no live transition would clear it.
            self.channels[ch].timer_deadline = None
            fired = True
            if ch in self._live():
                with self._acting("timer", t=deadline):
                    # Bench 2026-12-11 16:29Z and 17:50Z: expiry preserves enables.
                    self._set(ch, "timed_out", True)
                    if ch == "CH1" and self.combine in PAIRED_MODE_REPLIES:
                        # CH1's timer ends the pair, even with CH2 enabled.
                        self._set("CH2", "timed_out", True)
                    if not self._live():
                        self._set(None, "master", False)
        if fired:
            self._save()

    def _live(self) -> set[str]:
        return {
            ch
            for ch, state in self.channels.items()
            if self.master and state.enabled and not state.timed_out
        }

    def _measure(self, ch: str) -> tuple[float, float]:
        state = self.channels[ch]
        if ch not in self._live():
            if state.left_decay_s is None:
                return state.left_volts, 0.0
            off_s = self.clock() - state.left_since
            return state.left_volts * math.exp(-off_s / state.left_decay_s), 0.0
        load = self.loads.get(ch)
        if load is None:
            return state.volts, 0.0
        if load <= 0:
            return 0.0, state.amps
        if state.volts / load <= state.amps:
            return state.volts, state.volts / load
        return state.amps * load, state.amps

    def _hold_to_cap(self, ch: str) -> None:
        """An active cap below the channel's setpoint lowers the setpoint to it, live
        or not (bench 2026-12-15, outputs off); a live output follows it."""
        state = self.channels[ch]
        if state.vlimit_on and state.volts > state.vlimit:
            self._set(ch, "volts", state.vlimit)

    def _ready(self) -> bool:
        return bool(self._replies) and self._replies[0][1] <= self.clock()

    def _status_byte(self) -> int:
        byte = (EAV if self.errors else 0) | (MAV if self._ready() else 0)
        if self.esr & self.ese:
            byte |= ESB
        if byte & self.sre & ~RQS:
            byte |= RQS
        return byte

    def _queue_error(self, error: tuple[int, str]) -> None:
        code, text = error
        if 100 <= code < 200:
            self.esr |= CME
        elif -300 < code <= -200:
            self.esr |= EXE
        elif -500 < code <= -400:
            self.esr |= QYE
        elif code:
            self.esr |= DDE
        if len(self.errors) < ERROR_QUEUE_SIZE - 1:
            self.errors.append(f'{code}, "{text}"')
        elif len(self.errors) == ERROR_QUEUE_SIZE - 1:
            self.errors.append('{}, "{}"'.format(*OVERFLOW))

    def _take(self, controls: list, message: _Message):
        """Remove and return the first control whose prefix ``message`` matches."""
        for i, control in enumerate(controls):
            prefix = control if isinstance(control, str) else control[0]
            if message.matches(prefix):
                return controls.pop(i)
        return None

    def _took(self, message: _Message) -> None:
        """``handle`` has taken ``message`` in, in the same step under the lock as it
        records it in ``received``, before any hold. It does nothing: a test's
        observer wraps it to record each message as the sim takes it in, and follows
        it to ``_execute``, which is given the same ``message``."""

    def _record_send(
        self, text: str, channel: str | None, *, discarded: bool = False
    ) -> None:
        """Record wire text under the lock, after any hold and before execution."""
        self.sent.append(
            Sent(
                next(self._seq),
                text,
                channel,
                None if discarded else self.remote,
                discarded,
            )
        )

    def _execute(self, message: _Message, taken: _Controls) -> None:
        reply = None
        try:
            reply = self._run(message)
        except _Refused as refusal:
            self._queue_error((refusal.code, refusal.text))
        if reply is not None:
            if taken.garble is not None:
                reply = GARBLED
            delays = [s for p, s in self.reply_delay_s.items() if message.matches(p)]
            ready_at = self.clock() + max(delays, default=0.0)
            self._replies.append(((reply + "\n").encode("latin-1"), ready_at))
        elif taken.garble is not None:  # only a reply uses it up
            self._garbles.insert(0, taken.garble)
        if taken.error is not None:
            self._queue_error(taken.error[1:])

    def _give_back(self, taken: _Controls) -> None:
        """Return controls taken for a message that was lost, for the next one."""
        for controls, control in (
            (self._ignores, taken.ignore),
            (self._garbles, taken.garble),
            (self._errors_next, taken.error),
        ):
            if control is not None:
                controls.insert(0, control)

    def _answers_in_local(self, message: _Message) -> bool:
        """Whether this form answered in local (bench 2026-12-11 16:17Z)."""
        if message.command in _LOCAL_READINGS:
            targets = (*self.channel_names, "ALL")
            return len(message.args) == 1 and message.args[0].upper() in targets
        return message.command in _LOCAL_QUERIES and not message.args

    def _run(self, message: _Message) -> str | None:
        if message.empty:
            return None
        if message.query and not self.remote and not self._answers_in_local(message):
            raise _Refused(EXECUTION)  # -200, no reply; the read wedges (R67)
        command = message.command
        handler = (
            None
            if command is None
            else (command.query if message.query else command.set)
        )
        if handler is None:
            raise _Refused(INVALID)
        channels = len(self.channel_names)
        if message.suffix is not None and not 1 <= message.suffix <= channels:
            raise _Refused(BAD_SUFFIX)
        if not message.query and not self.remote and not command.local:
            raise _Refused(EXECUTION)
        if message.unmatched_quote:
            raise _Refused(UNMATCHED_QUOTE)
        method, *fixed = handler
        return getattr(self, method)(_Call(message.args, message.suffix), *fixed)

    # --- Internals: helpers for the handlers -------------------------------------

    def _channel_name(self, channel: str) -> str:
        if channel not in self.channel_names:
            raise ValueError(f"no such channel: {channel!r}")
        return channel

    def _quantize(self, value: float) -> float:
        q = self.setpoint_quantum
        return round(round(value / q) * q, 9) + 0.0

    def _sel(self) -> ChannelState:
        return self.channels[self.selected]

    def _checked(self, ch: str, quantity: str, value: float) -> float:
        """Quantize first. A combined overflow or an active cap violation gives 120."""
        value = self._quantize(value)
        state = self.channels[ch]
        paired = ch == "CH1" and self.combine in PAIRED_RATINGS
        volts, amps = (
            PAIRED_RATINGS[self.combine]
            if paired
            else (self.volts_max[ch], self.amps_max[ch])
        )
        top = volts if quantity == "volts" else amps
        if not 0 <= value <= top:
            raise _Refused(OVERFLOWED if paired and value > top else OUT_OF_RANGE)
        if quantity == "volts" and state.vlimit_on and value > state.vlimit:
            raise _Refused(OVERFLOWED)
        return value

    def _target(self, text: str, allow_all: bool = False) -> str:
        choices = self.channel_names + (("ALL",) if allow_all else ())
        return _keyword(text, choices)

    def _slot(self, call: _Call) -> int:
        slot = _integer(call.one())
        if slot not in SLOTS:
            raise _Refused(OUT_OF_RANGE)
        if self.combine != "NONE":
            raise _Refused(CONFLICT)
        return slot

    def _default_setup(self) -> None:
        self._set(None, "master", False)
        for ch in self.channels:
            self._set(ch, "volts", DEFAULT_VOLTS)
            self._set(ch, "amps", DEFAULT_AMPS)
            self._set(ch, "vlimit", self.volts_max[ch])
            self._set(ch, "vlimit_on", False)
            self._set(ch, "timer_delay", DEFAULT_TIMER_S)
            self._set(ch, "timer_on", False)

    def _operation_condition(self, ch: str) -> int:
        if ch not in self._live():
            return 0
        state = self.channels[ch]
        load = self.loads.get(ch)
        cc = load is not None and (load <= 0 or state.volts / load > state.amps)
        return COND_ON | (COND_CC if cc else COND_CV)

    # --- Handlers: common commands -----------------------------------------------

    def _idn(self, call: _Call) -> str:
        call.none()
        maker = IDN.split(", ")[0]
        return f"{maker}, {self.model}, {self.serial}, {self.firmware}"

    def _cls(self, call: _Call) -> None:
        call.none()
        self.errors = []
        self.esr = 0
        for name in self.registers:
            if name.endswith(".event"):
                self.registers[name] = 0

    def _ese(self, call: _Call) -> str:
        call.none()
        return str(self.ese)

    def _set_ese(self, call: _Call) -> None:
        self.ese = self._mask(call)

    def _esr(self, call: _Call) -> str:
        call.none()
        value, self.esr = self.esr, 0
        return str(value)

    def _opc(self, call: _Call) -> str:
        call.none()
        return "1"

    def _set_opc(self, call: _Call) -> None:
        call.none()
        self.esr |= OPC

    def _psc(self, call: _Call) -> str:
        call.none()
        return str(self.psc)

    def _set_psc(self, call: _Call) -> None:
        self.psc = 1 if _integer(call.one()) else 0

    def _sre(self, call: _Call) -> str:
        call.none()
        return str(self.sre)

    def _set_sre(self, call: _Call) -> None:
        self.sre = self._mask(call)

    def _stb_query(self, call: _Call) -> str:
        call.none()
        return str(self._status_byte())

    def _wai(self, call: _Call) -> None:
        call.none()

    def _sav(self, call: _Call) -> None:
        slot = self._slot(call)
        self.setups[slot] = {
            ch: {name: getattr(state, name) for name in SETUP_FIELDS}
            for ch, state in self.channels.items()
        }

    def _rcl(self, call: _Call) -> None:
        slot = self._slot(call)
        if slot not in self.setups:
            raise _Refused(EXECUTION)
        for ch, saved in self.setups[slot].items():
            was_on = self.channels[ch].timer_on
            for name in SETUP_FIELDS:
                self._set(ch, name, saved[name])
            self._hold_to_cap(ch)
            self._retime(ch, timer_on_edge=saved["timer_on"] and not was_on)

    def _rst(self, call: _Call) -> None:
        call.none()
        self._default_setup()

    def _mask(self, call: _Call) -> int:
        value = _integer(call.one())
        if not 0 <= value <= 255:
            raise _Refused(OUT_OF_RANGE)
        return value

    # --- Handlers: display, readings and channels --------------------------------

    def _display(self, call: _Call) -> str:
        call.none()
        return "1" if self.display_on else "0"

    def _set_display(self, call: _Call) -> None:
        self.display_on = _boolean(call.one())

    def _text(self, call: _Call) -> str:
        # Settled on the bench, so not an assumption: DISPlay:TEXT? reads the stored
        # text, or No Text Data! when unset (probe 2026-12-10); in double-quoted
        # strings semicolons and doubled quotes are kept verbatim (2026-12-11 16:21Z).
        call.none()
        return NO_TEXT if self.display_text is None else self.display_text

    def _set_text(self, call: _Call) -> None:
        self.display_text = _string(call.one())

    def _clear_text(self, call: _Call) -> None:
        call.none()
        self.display_text = None

    def _reading(
        self, call: _Call, quantity: str, paired_measure: bool = False
    ) -> str | None:
        if len(call.args) > 1:
            raise _Refused(WRONG_COUNT)
        which = self._target(call.args[0], allow_all=True) if call.args else None
        channels = self.channel_names if which == "ALL" else (which or self.selected,)
        if paired_measure and self.combine in PAIRED_MODE_REPLIES:
            # Bench 2026-12-11 16:23:51Z for voltage, 2026-12-12 13:14:40Z for current
            # (ALL repeats CH1 in CH2's slot). CH2 current is an assumption, and so is
            # a 2220's ALL, which has no CH3 slot.
            if which == "CH2":
                return None
            if which == "ALL":
                channels = ("CH1", "CH1") + self.channel_names[2:]
        values = []
        for ch in channels:
            volts, amps = self._measure(ch)
            values.append(
                {"volts": volts, "amps": amps, "watts": volts * amps}[quantity]
            )
        return ", ".join(f"{value:g}" for value in values)

    def _constant(self, call: _Call, reply: str) -> str:
        call.none()
        return reply

    def _combine(self, call: _Call) -> str:
        call.none()
        return PAIRED_MODE_REPLIES.get(self.combine, self.combine)

    def _set_combine(self, call: _Call, mode: str) -> None:
        call.none()
        if mode != "TRACK":
            # Only the remote combine forms. Panel changes and OUTPUT:ENABLE 0
            # have their own observations and exit rules.
            for name in ("CH1", "CH2"):
                self._set(name, "vlimit_on", False)
            self._set("CH2", "enabled", True)
            if mode == "NONE":
                self._uncombine_members()
            else:
                self._combine_members(mode)
        self._set_combine_mode(mode)

    def _combine_members(self, mode: str) -> None:
        ch1, ch2 = self.channels["CH1"], self.channels["CH2"]
        if mode == "SERIES" and self.combine != "SERIES":
            original = ch1.vlimit
            self._set("CH1", "vlimit", self._quantize(original + ch2.vlimit))
            ch1.pre_series_cap = original
            ch1.series_cap = True
        self._set("CH1", "volts", DEFAULT_VOLTS)
        self._set("CH1", "amps", DEFAULT_AMPS)

    def _uncombine_members(self) -> None:
        ch1 = self.channels["CH1"]
        if self.combine == "SERIES" and ch1.pre_series_cap is not None:
            self._set("CH1", "vlimit", ch1.pre_series_cap)
            ch1.series_cap = False
        for name in ("CH1", "CH2"):
            self._set(name, "volts", DEFAULT_VOLTS)
            self._set(name, "amps", DEFAULT_AMPS)

    def _set_combine_mode(
        self, mode: str, *, split: tuple[float, float] | None = None
    ) -> None:
        ch1 = self.channels["CH1"]
        if self.combine == "SERIES" and mode != "SERIES" and ch1.series_cap:
            half = ch1.vlimit / 2
            for name in ("CH1", "CH2"):
                self._set(name, "vlimit", half)
            ch1.series_cap = False
        if self.combine in PAIRED_RATINGS and mode not in PAIRED_RATINGS:
            # Bound the panel's source values before it copies them. An enable
            # drop instead supplies the split setpoints, subject to active caps.
            max_volts, max_amps = MEMBER_RATING
            for name in ("CH1", "CH2"):
                channel = self.channels[name]
                volts, amps = split or (channel.volts, channel.amps)
                if split is not None and channel.vlimit_on:
                    volts = min(volts, channel.vlimit)
                self._set(name, "volts", min(volts, max_volts))
                self._set(name, "amps", min(amps, max_amps))
        self.combine = mode
        if mode in PAIRED_MODE_REPLIES and self.selected == "CH2":
            self.selected = "CH1"

    def _mode(self, call: _Call, mode: str) -> str:
        call.none()
        return "1" if self.combine == mode else "0"

    def _set_mode(self, call: _Call, mode: str) -> None:
        if _boolean(call.one()):
            self._set_combine_mode(mode)
        elif self.combine == mode:
            self._set_combine_mode("NONE")

    def _select(self, call: _Call) -> str:
        call.none()
        return self.selected

    def _set_select(self, call: _Call) -> None:
        channel = self._target(call.one())
        if channel == "CH2" and self.combine in PAIRED_MODE_REPLIES:
            return  # bench 2026-12-11 16:23:51Z: ignored without a queued error
        self.selected = channel

    def _apply(self, call: _Call) -> None:
        if len(call.args) != 3:
            raise _Refused(WRONG_COUNT)
        ch = self._target(call.args[0])
        volts = self._checked(ch, "volts", _number(call.args[1]))
        amps = self._checked(ch, "amps", _number(call.args[2]))
        self.selected = ch
        self._set(ch, "volts", volts)
        self._set(ch, "amps", amps)

    def _volts(self, call: _Call) -> str:
        call.none()
        return _decimal(self._sel().volts)

    def _set_volts(self, call: _Call) -> None:
        ch = self.selected
        self._set(ch, "volts", self._checked(ch, "volts", _number(call.one())))

    def _amps(self, call: _Call) -> str:
        call.none()
        return _decimal(self._sel().amps)

    def _set_amps(self, call: _Call) -> None:
        ch = self.selected
        self._set(ch, "amps", self._checked(ch, "amps", _number(call.one())))

    def _get_step(self, call: _Call, quantity: str) -> str:
        call.none()
        return _decimal(getattr(self._sel(), f"{quantity}_step"))

    def _set_step(self, call: _Call, quantity: str) -> None:
        step = self._quantize(_number(call.one()))
        top = (self.volts_max if quantity == "volts" else self.amps_max)[self.selected]
        if not 0 <= step <= top:
            raise _Refused(OUT_OF_RANGE)
        setattr(self._sel(), f"{quantity}_step", step)

    def _step(self, call: _Call, quantity: str, sign: int) -> None:
        call.none()
        state, ch = self._sel(), self.selected
        target = getattr(state, quantity) + sign * getattr(state, f"{quantity}_step")
        self._set(ch, quantity, self._checked(ch, quantity, target))

    def _master(self, call: _Call) -> str:
        call.none()
        return "1" if self.master else "0"

    def _set_master(self, call: _Call) -> None:
        on = _boolean(call.one())
        # Bench 2026-12-11 16:37Z (R64): OUTPUT ON is ignored with all enables off.
        if on and not any(state.enabled for state in self.channels.values()):
            return
        self._set(None, "master", on)

    def _enable(self, call: _Call) -> str:
        call.none()
        return "1" if self._sel().enabled else "0"

    def _set_enable(self, call: _Call) -> None:
        value = _integer(call.one())
        if value not in (0, 1):
            raise _Refused(OUT_OF_RANGE)
        if not value and self._pair_selected():
            # The bench checked a live pair only after both CH1 writes in
            # SERIES. Dropping the mode alone proves no stop.
            if self._paired_channel_off:
                self._set(None, "master", False)
            self._leave_pair()
            return
        self._set(self.selected, "enabled", bool(value))

    def _channel_output(self, call: _Call) -> str:
        call.none()
        return "1" if self.selected in self._live() else "0"

    def _set_channel_output(self, call: _Call) -> None:
        on = _boolean(call.one())
        if not on and self._pair_selected():
            self._paired_channel_off = (
                self.combine == "SERIES" and self.selected == "CH1"
            )
            return
        self._set(self.selected, "enabled", on)

    def _pair_selected(self) -> bool:
        return self.combine in PAIRED_MODE_REPLIES and self.selected != "CH3"

    def _leave_pair(self) -> None:
        ch1 = self.channels["CH1"]
        volts = self._quantize(ch1.volts / 2) if self.combine == "SERIES" else ch1.volts
        amps = self._quantize(ch1.amps / 2) if self.combine == "PARALLEL" else ch1.amps
        self._set_combine_mode("NONE", split=(volts, amps))
        for name in ("CH1", "CH2"):
            self._set(name, "enabled", True)

    def _timer(self, call: _Call) -> str:
        call.none()
        return "1" if self._sel().timer_on else "0"

    def _set_timer(self, call: _Call) -> None:
        on = _boolean(call.one())
        ch = self.selected
        was_on = self._sel().timer_on
        self._set(ch, "timer_on", on)
        self._retime(ch, timer_on_edge=on and not was_on)

    def _timer_delay(self, call: _Call) -> str:
        call.none()
        return _decimal(self._sel().timer_delay)

    def _set_timer_delay(self, call: _Call) -> None:
        delay = _number(call.one())
        if not TIMER_MIN_S <= delay <= TIMER_MAX_S:
            raise _Refused(OUT_OF_RANGE)
        ch = self.selected
        self._set(ch, "timer_delay", round(delay, 6))
        self._retime(ch)

    def _vlimit(self, call: _Call) -> str:
        call.none()
        return _decimal(self._sel().vlimit)

    def _set_vlimit(self, call: _Call) -> None:
        volts = self._quantize(_number(call.one()))
        top = self.volts_max[self.selected]
        if self.selected == "CH1" and self.combine == "SERIES":
            top += self.volts_max["CH2"]
        if not 0 <= volts <= top:
            raise _Refused(OUT_OF_RANGE)
        self._set(self.selected, "vlimit", volts)
        self._sel().series_cap = self.selected == "CH1" and self.combine == "SERIES"
        self._hold_to_cap(self.selected)

    def _vlimit_state(self, call: _Call) -> str:
        call.none()
        return "1" if self._sel().vlimit_on else "0"

    def _set_vlimit_state(self, call: _Call) -> None:
        self._set(self.selected, "vlimit_on", _boolean(call.one()))
        self._hold_to_cap(self.selected)

    # --- Handlers: status and system ---------------------------------------------

    def _register(self, call: _Call, name: str) -> str:
        call.none()
        return str(self.registers.get(name.format(x=call.suffix), 0))

    def _set_register(self, call: _Call, name: str) -> None:
        self.registers[name.format(x=call.suffix)] = self._mask(call)

    def _event(self, call: _Call, name: str) -> str:
        call.none()
        key = name.format(x=call.suffix)
        value = self.registers.get(key, 0)
        self.registers[key] = 0  # reading an event register resets it
        return str(value)

    def _condition(self, call: _Call) -> str:
        call.none()
        return str(self._operation_condition(f"CH{call.suffix}"))

    def _error(self, call: _Call) -> str:
        call.none()
        return self.errors.pop(0) if self.errors else NO_ERROR

    def _posetup(self, call: _Call) -> str:
        call.none()
        return self.posetup

    def _set_posetup(self, call: _Call) -> None:
        self.posetup = _keyword(call.one(), ("RST", "RCL0"))

    def _set_remote(self, call: _Call, remote: bool) -> None:
        call.none()
        self.remote = remote

    # --- Persistence -------------------------------------------------------------

    _SAVED = (
        "remote", "selected", "master", "output_recall", "posetup", "combine",
        "errors", "received", "pon_received", "display_on",
        "display_text", "ese", "sre", "psc", "esr", "registers", "stalled",
        "connection",
    )  # fmt: skip

    def _save(self) -> None:
        if self.state_file is None:
            return
        state = {name: getattr(self, name) for name in self._SAVED}
        state["version"] = STATE_VERSION
        state["model"], state["firmware"] = self.model, self.firmware
        state["setups"] = {str(slot): setup for slot, setup in self.setups.items()}
        state["channels"] = {ch: asdict(s) for ch, s in self.channels.items()}
        state["transitions"] = [asdict(t) for t in self.transitions]
        state["clear_log"] = [[t, sorted(live)] for t, live in self.clear_log]
        state["replies"] = [[d.decode("latin-1"), at] for d, at in self._replies]
        partial = self.state_file.with_name(self.state_file.name + ".partial")
        partial.write_text(json.dumps(state))
        os.replace(partial, self.state_file)

    def _load(self, state: Any) -> None:
        """The state a state file holds. One of another version is refused, naming
        the file and how to start afresh, and so is a file saved by another model or
        firmware than this sim plays."""
        fresh = (
            "; remove it (or give --sim-state another directory) to start a fresh"
            f" simulated {self.model}"
        )

        def incomplete(error: Exception) -> ValueError:
            return ValueError(
                f"{self.state_file}: an incomplete Sim2230 state file"
                f" ({error!r}){fresh}"
            )

        version = state.get("version") if isinstance(state, dict) else None
        if version != STATE_VERSION:
            raise ValueError(
                f"{self.state_file}: not a Sim2230 state file of version"
                f" {STATE_VERSION}{fresh}"
            )
        try:
            model, firmware = state["model"], state["firmware"]
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            raise incomplete(error) from error
        if (model, firmware) != (self.model, self.firmware):
            raise ValueError(
                f"{self.state_file}: the state of a simulated {model} on firmware"
                f" {firmware}, not of the {self.model} on firmware {self.firmware}"
                f" this sim plays{fresh}"
            )
        try:
            for name in self._SAVED:
                setattr(self, name, state[name])
            self.setups = {int(slot): v for slot, v in state["setups"].items()}
            self.channels = {
                ch: ChannelState(**s) for ch, s in state["channels"].items()
            }
            self.transitions = [Transition(**t) for t in state["transitions"]]
            self.clear_log = [(t, frozenset(live)) for t, live in state["clear_log"]]
            self._replies = [(d.encode("latin-1"), at) for d, at in state["replies"]]
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            raise incomplete(error) from error
        # A file the simulator saved before the bench check of 2026-12-15 may hold
        # a setpoint above its channel's active cap, which the 2230 never keeps: it
        # is lowered to the cap, as the bench showed. A cap that is off leaves its
        # setpoint alone. Nothing is recorded: the file's own history stands.
        for channel in self.channels.values():
            if channel.vlimit_on and channel.volts > channel.vlimit:
                channel.volts = channel.vlimit
