"""The Tektronix AFG2021 generator, simulated.

``SimTekAFG`` is the generator every later AFG test runs against. It follows the
bench where the bench has spoken (runs 1 to 4 of 2026-12-13, the exploration of
2026-12-09, and Beamfind driving one on firmware 1.1.9 on 2026-12-21;
docs/Instruments.md, the AFG2021 section) and the programmer manual
(077-0587-01) and Quick Start manual (071-2926-00) only where it must. Its
assumptions are in ``SIM_ASSUMPTIONS``, each saying whether the bench has settled
it. Where it has to guess, it guesses the stricter way: it never answers what the
generator might leave unanswered, never accepts what it might refuse, and never
recovers where it might not.

What it models:
- **Recognition** from its own command table, written from the manual's headers and
  their capitals (the short form), on ``_tek_mso2000_wire``'s nodes. The numeric
  suffix of ``SOURce`` and ``OUTPut`` defaults to 1 (manual p. 2-7). Chained units
  follow the compound-header rule. An unknown header queues ``-113`` and has no
  effect; an unknown query also gets no reply, so a read after it times out.
- **Refusals change nothing:** a write out of range queues ``-222`` with the unit as
  received, as the bench's texts read.
- **Levels and the AFG's own limit pair are held open-circuit** and shown at the
  load setting: shown = open-circuit x R/(R + 50), or the open-circuit value at
  High Z. A load change only changes what is shown.
- **The unit:** the last writer wins, the server or the panel, and the amplitude
  replies in it. Phase replies in radians.
- **Shape and mode side effects:** a shape change lowers the frequency to the new
  shape's maximum and drops a run mode the shape can't take; the run modes (AM, FM,
  PM, FSK, PWM, sweep, burst) exclude each other; dBm becomes Vpp at High Z.
- **The limit pair** refuses writes beyond it, shrinks the levels when tightened and
  raises the other limit when one is written past it.
- **Output state:** only ``OUTPut1 ON`` (any accepted spelling) or the panel's
  Channel On/Off turns it on. ``*RST``, Default Setup, ``*RCL`` and power-up in
  either power-on setting leave it off.
- **The panel lock** (``SYSTem:KLOCk``), freed by Cancel pressed twice, and the
  power-on setting (``MEMory:STATe:RECall:AUTo``: Default or Last).
- **The real output,** apart from what the AFG reports (``real_output()``): noise
  add halves the signal but not the readback, DC is its offset, an off output is
  0 V. **Trigger Out** (``trigger_out()``) runs, output on or off, except in DC.
- **The link:** one request per read, as the simulated kernel drives it. A reply
  answers the oldest read request the AFG holds. A read that times out leaves its
  request held, so every later reply answers the previous read and the kernel drops
  it as a late reply: the link stays one request behind (run 1). Only a power
  cycle, or the resync (a query written with no read request, its reply collected
  by ``raw_transfer``, until one finds nothing), puts it back in step. An unread
  reply is dropped by the next message with ``-410``; a long reply that has started
  stays open, refusing writes, until it is read to its end. READ_STB reads 0 while
  idle and fails with EIO while a reply waits (``SIM_ASSUMPTIONS``).
- **Arbitrary waveforms:** edit memory (``TRACe:DEFine``, ``TRACe:DATA`` blocks of
  14-bit big-endian codes), copies to and from the user slots, playing either, and
  the catalog.
- **Panel actions and power,** each in ``log`` with its origin (``server``,
  ``panel`` or ``power``), as is each change of the output, so a test or a checker
  can tell what the server did from what a person did without the generator class.

Not modelled: the AFG3000 family, settled-level transients (``SIM_ASSUMPTIONS``),
external modulation and trigger inputs, the USB stick, and setup files.
"""

import copy
import errno
import math
import re
import struct
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal, InvalidOperation
from itertools import count

from beamfind.sim._tek_mso2000_wire import (
    NUMBER,
    Node,
    Refused,
    match_nodes,
    pattern_nodes,
    split,
)

SIM_ASSUMPTIONS: list[str] = [
    (
        "Identity: *IDN? reads TEKTRONIX,AFG2021,<serial>,SCPI:99.0 FV:<firmware>"
        " with no space before its LF; at power-up *ESR? reads 128 and the error"
        ' queue holds -500,"Power on". Settled on the bench (2026-12-13).'
        " Firmware 1.1.9 gave the same identity on 2026-12-21."
    ),
    (
        "Other models: only the AFG2021 is modelled. The AFG3000 family, whose"
        " commands and behaviour differ, isn't modelled at all. Not yet settled on"
        " the bench."
    ),
    (
        "Transients: switching and live changes aren't modelled between settled"
        " levels. Run 2b (2026-12-13) saw a 0.54 V peak on a 0.5 V DC turn-on."
        " On 2026-12-21 (firmware 1.1.9) a 0.5 Vpp sine at High Z came on partway"
        " through its cycle, about 24 mV past a 0.17 V step, and settled in about"
        " 0.3 us. No turn-off was captured."
        " Transients remain unbounded. Not yet settled on the bench."
    ),
    (
        "Error texts: -222, -221, -113 and -440 read as the bench's did, with the"
        " unit as received after the dash (a write's header and a space when -113"
        " drops its arguments). Other refusals (-104, -108, -109, -131, -141) use"
        " the SCPI message with an empty detail in the same form. Not yet settled"
        " on the bench."
    ),
    (
        "Unknown commands: a header outside the modelled set, or a modelled header"
        " in a form the sim doesn't model, is an undefined header (-113): a write"
        " has no effect and a query gets no reply, as an undefined query did on the"
        " bench. Not yet settled on the bench."
    ),
    (
        "Load scaling: levels and the limit pair are held open-circuit and shown at"
        " the load setting, open-circuit x R/(R+50), or open-circuit at High Z."
        " Runs 1 and 2 saw the readback scale and the physical output stay put."
        " Settled on the bench (2026-12-13)."
    ),
    (
        "Level rounding: run 1 showed +/-953 mV for 1.905 Vpp at 1 kohm."
        " Assume high and low use the displayed offset and Vpp, rounded half up."
        " At maximum this keeps the wider +/-9.525 V even though the limits read"
        " +/-9.524 V. No maximum waveform was measured there. Not yet settled on"
        " the bench."
    ),
    (
        "Levels at 10 Vpp: at High Z, 10.005 Vpp reads 10.01 Vpp, +5.005 V and"
        " -5.005 V, the same as 10.01 Vpp. Settled on the bench"
        " (2026-12-21, firmware 1.1.9)."
    ),
    (
        "Hidden digits: Vpp and offset are kept as sent, finer than the four"
        " digits the AFG shows, and an endpoint write keeps the other end as"
        " held, not as shown. A peak is judged as the AFG displays it: a"
        " displayed peak up to half a display step past a cover, limit or grant"
        " counts as at the bound. With the readings' own rounding, the true peak"
        " can lie about 1 mV past below 10 Vpp, and about 8 mV past at 10 Vpp"
        " and above, where the amplitude shows in 10 mV steps. Requested values"
        " and predicted level changes get no allowance. On 2026-12-21 (firmware"
        " 1.1.9) 1.0004 Vpp read 1.000 Vpp and +/-500 mV, also after high was set"
        " to 0.5 V, and 10.005 Vpp read as 10.01 Vpp does. The readings are too"
        " coarse to show what is kept. Not yet settled on the bench."
    ),
    (
        "Level ranges: the open-circuit amplitude runs from 20 mVpp to 20 Vpp and"
        " every level stays within the limit pair, itself within +/-10 V open"
        " circuit (+/-5 V into 50 ohms); a write beyond any of them is refused with"
        " -222 and changes nothing (10 Vpp into 50 ohms: Quick Start p. 1)."
        " Run 1 confirmed the numeric refusals it tried. Assume the same in DC,"
        " though DC's real output is its offset alone. Assume high and low refuse"
        " MINimum and MAXimum with -221. Not yet settled on the bench."
    ),
    (
        "Load setting: 1 ohm to 10 kohm, kept to 3 digits or 1 ohm, or INFinity"
        " for High Z (manual p. 2-33); 0 ohm is refused with -222, as on the"
        " bench, and so is anything above 10 kohm. Not yet settled on the bench"
        " beyond 0, 50 and 1000 ohms and High Z."
    ),
    (
        "Limit pair: run 1 saw tightening shrink the waveform about its offset"
        " and low above high raise high to low plus the minimum amplitude."
        " For an excluded offset assume minimum amplitude and clamp the offset"
        " to the nearest feasible edge. Assume the reverse crossing lowers low,"
        " refusing either crossing beyond +/-10 V open circuit. Not yet settled"
        " on the bench."
    ),
    (
        "Frequency: run 1 accepted 20 MHz on sine and refused 25 MHz. Switching"
        " from 20 MHz to ramp gave 200 kHz and back to sine kept it. Pulse gave"
        " 10 MHz and refused 20 MHz. Noise accepted 20 MHz and DC kept it."
        " Settled on the bench (2026-12-13)."
    ),
    (
        "Frequency bounds: assume 1 mHz minimum throughout. Use 20 MHz for"
        " sine, noise and DC, 10 MHz for pulse, square and arbitrary waveforms,"
        " and 200 kHz otherwise. Assume strict bounds before rounding to 1 uHz"
        " or 12 digits (manual p. 2-48), lowering to the cap on a shape change."
        " Not yet settled on the bench."
    ),
    (
        "Sweep endpoints: run 4 read 505 kHz centre and 990 kHz span for"
        " 10 kHz to 1 MHz. Assume changing centre preserves span and vice"
        " versa. Allow zero span at the centre. Require both endpoints inside"
        " inclusive 1 mHz and 20 MHz bounds before and after rounding the"
        " decimal input. Not yet settled on the bench."
    ),
    (
        "Sweep to 20 MHz: a sweep from 100 kHz to 20 MHz reads 10.05 MHz centre"
        " and 19.9 MHz span. Writing the readings back gives no error and changes"
        " nothing. Settled on the bench (2026-12-21, firmware 1.1.9)."
    ),
    (
        "Run modes: AM, FM, PM, FSK, PWM, sweep and burst exclude each other, so"
        " turning one on turns the others off; a shape change drops a mode the"
        " shape can't take (manual p. 2-55); turning a mode on with such a shape"
        " is refused with -221. Settled on the bench (2026-12-13) for AM and FM,"
        " burst and FM, burst and sweep, and the shape changes run 1 made."
    ),
    (
        "Units: run 1 read a 1 Vpp sine in Vrms and dBm at 50 ohms. High Z"
        " refused dBm and replaced it with Vpp. Assume conversion from stored"
        " amplitude before rounding, dBm into the selected load, and Vpp alone"
        " on other shapes (switch to Vpp or refuse other units with -221)."
        " Not yet settled on the bench."
    ),
    (
        "Conversion overflow: treat unrepresentable numbers and dBm overflow"
        " like run 1's out-of-range writes (-222, unchanged), and reject them"
        " at the panel. Not yet settled on the bench."
    ),
    (
        "Phase: set in radians or degrees within +/-2 pi rad and read in radians"
        " with five decimals; refused with -221 for DC, noise and pulse (manual"
        " p. 2-56). Settled on the bench (2026-12-13), except the refusal."
    ),
    (
        "Output state: only OUTPut1 ON or 1 and the panel's Channel On/Off turn"
        " it on. OFF and 0 turn it off. Runs 2 and 3 saw ON, OFF, a panel stop,"
        " and *RST, Default Setup and both power-up modes leaving the output off."
        " Run 1 saw *RST keep Default. On 2026-12-21 the output was found on when"
        " Beamfind first connected, for a reason nobody established. Numeric spellings (only 1 and 0, other"
        " numbers refused with -222) and *RST keeping Last are assumptions."
        " Not yet settled on the bench."
    ),
    (
        "Output switching: OUTPut1 ON and OUTPut1 OFF switch the output, and"
        " OUTPut1? then reads 1 or 0. Settled on the bench"
        " (2026-12-21, firmware 1.1.9)."
    ),
    (
        "Panel lock: SYSTem:KLOCk ON locks every key, Channel On/Off included, and"
        " only Cancel pressed twice frees it at the panel. Server writes still act"
        " (run 3). Assume *RST and a power cycle both preserve the lock."
        " Not yet settled on the bench."
    ),
    (
        "Panel actions: Channel On/Off turns the output on if off and off if on;"
        " an amplitude or offset beyond the limit pair can't be entered (Quick"
        " Start p. 12) and changes nothing. Not yet settled on the bench beyond"
        " run 3's amplitude, unit and Default Setup."
    ),
    (
        "Setups: *SAV (slots 1 to 4) and *RCL (0 to 4, 0 being the setup at the"
        " last switch-off) carry every setting but the output, the power-on"
        " setting and the lock (manual pp. 2-36 and 2-37); recalling an empty slot"
        " is refused with -221. Run 2b saved slot 4 live, switched off and recalled"
        " the levels, load and limits with the output still off. Forcing an"
        " already live output off on recall is an extension. Not yet settled on"
        " the bench."
    ),
    (
        "Other settings: the modulation, pulse, sweep, burst and trigger settings"
        " keep the bench's defaults and take values within the manual's ranges, or"
        " a guessed range where it gives none. MINimum and MAXimum select the"
        " feasible endpoints. The real output's voltage bounds don't move with"
        " them. Not yet settled on the bench."
    ),
    (
        "Manual trigger: assume *TRG and TRIGger[:SEQuence][:IMMediate]"
        " (manual p. 2-95) are accepted without changing the voltage bounds."
        " Not yet settled on the bench."
    ),
    (
        "Triggered burst: TRIGger[:SEQuence][:IMMediate] fires one burst at"
        " about the set amplitude. With an external trigger source and nothing"
        " connected there, a 5-cycle burst of a 1 kHz, 0.5 Vpp sine gave 5 cycles,"
        " 0.52 Vpp on the scope, with about 0 V before and after. The sim gives"
        " only the bounds. Settled on the bench (2026-12-21, firmware 1.1.9) for"
        " that burst."
    ),
    (
        "Pulse timing: run 1 read a 1 us period, 500 ns width and 18 ns edges."
        " In runs 2 and 2b the period followed the frequency and the FM and PWM"
        " deviations changed without writes to them. The cause was not isolated."
        " Run 2c did not reproduce the changes."
        " Run 4's 10 kHz pulse left 100 us, 50 us and 50% with DUTY held."
        " On 2026-12-21 (firmware 1.1.9) a duty reading 33.333% read 33.332% once"
        " the frequency went from 10 to 25 kHz, as if worked out again from the"
        " rounded width. The sim still reads 33.333%."
        " Assume entering pulse and changing frequency use the reciprocal"
        " period. A period write sets the reciprocal frequency only in pulse"
        " mode. Other shapes leave the pulse settings stored separately. Hold"
        " duty or width on either change and derive the other from the new"
        " period (manual pp. 2-61 to 2-65). Not yet settled on the bench."
    ),
    (
        "Pulse period and width: on the pulse shape, with DUTY held, both follow"
        " the frequency. At"
        " 33.333% a 10 kHz pulse reads 100 us and 33.333 us, and a 25 kHz one"
        " 40 us and 13.333 us. Settled on the bench (2026-12-21, firmware 1.1.9)."
    ),
    (
        "Pulse duty: 33.33335% is accepted at 1 MHz and reads 33.333%, with a"
        " width of 333.33 ns. Settled on the bench (2026-12-21, firmware 1.1.9)."
    ),
    (
        "Pulse bounds: assume -222 without adjustment if width, duty or either"
        " transition cannot fit. Require a direct period write to accommodate"
        " the previous width too. Use inward-rounded width bounds for both"
        " width and duty so a maximum reads back as a feasible width"
        " (manual pp. 2-61 to 2-65)."
        " The bench differed on 2026-12-21 (firmware 1.1.9). Back on sine after a"
        " 25 kHz pulse, with duty set to 50%, the AFG accepted a 1 us period and"
        " then read a 13.333 us width and 50% duty. The sim makes that width 20 us"
        " and refuses the period."
        " Not yet settled on the bench."
    ),
    (
        "Framing: run 1 got only the first reply and -440 for *IDN?;*OPT?."
        " Stop at the second query with -440 for any first query, even one"
        " without a reply. Not yet settled on the bench beyond that pair."
    ),
    (
        "Real output: noise add halves the signal while VOLTage? still reads the"
        " whole amplitude, and every shape and mode stays within offset plus or"
        " minus half the amplitude, which real_output() gives as its bounds; an"
        " arbitrary waveform is taken to be full scale, and noise add is taken on"
        " every shape. Settled on the bench (2026-12-13), except those two."
    ),
    (
        "Trigger Out: runs at the output frequency, output on or off, divided by 3"
        " above 4.9 MHz and by 5 above 14.7 MHz (Quick Start p. 58), and stops in"
        " DC. Settled on the bench (2026-12-13) for sine and DC. On 2026-12-21"
        " (firmware 1.1.9), with a 1 kHz sine on, it was a 1 kHz square wave from"
        " about 0 to 3.3 V, with 3.52 V peaks."
    ),
    (
        "Wedge: a read request the AFG can't answer is held, and the next reply"
        " answers it, so the link stays one request behind until a power cycle or"
        " the resync; each further timed-out read adds one. Reopening and a USBTMC"
        " clear don't cure it. Settled on the bench (2026-12-13)."
    ),
    (
        "Wedge errors: -420 is queued once, when a read times out after a query"
        " that had no reply and no other request is held; -410 for each reply the"
        " next message drops. Assume a transfer already at the endpoint survives"
        " a message or clear even if the host hasn't polled. The bench's counts"
        " of each error varied from run to run."
        " Not yet settled on the bench."
    ),
    (
        "Raw reads: collecting without a new request can drain a held reply."
        " With nothing available the raw read times out after zero bytes"
        " (afg-raw-drain.json, drain 1 and raw read 2). The device returns None"
        " to the waiting kernel. Settled on the bench (2026-12-13)."
    ),
    (
        "Dropped reply: a raw read collects nothing from a query sent without a"
        " read request, and the next message drops that reply and queues one"
        ' -410,"Query INTERRUPTED". Beamfind does this each time it connects.'
        " Settled on the bench (2026-12-21, firmware 1.1.9), twice."
    ),
    (
        "Raw requests: the AFG held the request tagged 0x55 behind a previous"
        " one (2026-12-13). Assume it also keeps both requests during a slow"
        " waveform, even if the host fails to collect the first transfer."
        " Not yet settled on the bench."
    ),
    (
        "Read errors: allow EIO before or after the AFG accepts a request."
        " Assume an accepted request can still deliver its whole transfer"
        " after the failed read. Not yet settled on the bench."
    ),
    (
        "Open replies: run 1c cut a waveform read at 100 ms. Two *IDN? writes"
        " completed without a usable reply before writes including OFF timed"
        " out. Completion alone cannot show that a command acted. From the first"
        " request through collection of the final byte, assume every write times"
        " out without delivery and clear leaves the reply open. Not yet settled"
        " on the bench."
    ),
    (
        "Reply timing: run 1 measured about 0.82 s for a 262 kB waveform and"
        " typically 9 ms for short replies. Assume 10 ms idle through 4096 bytes and"
        " a constant transfer rate above that. Run 1's 225 kB drain took 0.62 s."
        " Start each long transfer only once its request and the data are"
        " available and the preceding transfer has finished."
        " Not yet settled on the bench."
    ),
    (
        "Slow operations: run 1c saw 141 ms for *OPC? after defining 131072"
        " points. Runs 2 and 2b saw up to 120 ms after ON, 58 ms after OFF,"
        " 450 ms after reset and 392 ms after recall. Output readback took"
        " 598 ms after PWM setup in run 4 and 977 ms after AM then FM in run 1."
        " On 2026-12-21 (firmware 1.1.9) *OPC? answered about 21 ms after a"
        " 1024-point upload."
        " Assume line replies wait from each successful write for 150 ms on"
        " any definition, 120/60 ms on ON/OFF, 450/400 ms on reset/recall,"
        " 1 s on run modes, 350 ms on shapes and 170 ms on limits. Overlapping"
        " waits end at the latest deadline. Blocks keep their own timing."
        " Not yet settled on the bench."
    ),
    (
        "Status byte: READ_STB and *STB? read 0 when idle, as on the bench, and"
        " ESB (32) is set when an enabled event bit is set. Not yet settled on"
        " the bench."
    ),
    (
        "READ_STB while a reply waits: assume it fails with EIO, as the 2230's"
        " did after *IDN? on the bench (2026-12-10). The AFG was only seen to"
        " answer it while idle. answers_read_stb_while_waiting=True sets MAV"
        " (16) instead, for tests of a generator that answers. Not yet settled"
        " on the bench."
    ),
    (
        "Arbitrary waveforms: define, upload 14-bit big-endian codes, copy and"
        " play worked with 1000 points. Run 4 played alternating 0 and 16382."
        " Settled on the bench (2026-12-09 and 2026-12-13). On 2026-12-21"
        " (firmware 1.1.9) 1024 points holding 0, 16382 and the bytes of LF, a"
        " semicolon and a question mark uploaded and copied to a user slot without"
        " an error."
    ),
    (
        "Blocks cut short: assume a block that ends before its declared length"
        " stays open across messages. The AFG takes every later byte, *IDN? and"
        " OFF included, as block data, with no reply and no effect, until the"
        " length is reached; the whole is then handled as one message. Only a"
        " power cycle ends it. The bench never cut an upload. Not yet settled"
        " on the bench."
    ),
    (
        "Waveform refusals: assume 2 to 131072 points initialized to 8191."
        " Refuse a byte count mismatch with -104, including excess bytes apart"
        " from a final LF or CR LF. After a block, treat a semicolon as data"
        " unless it introduces a recognised command header (run 1 tested"
        " compound text only). Refuse the wrong point count or a code over"
        " 16382 with -222. Refuse copying to a playing or locked slot and playing"
        " an empty slot with -221. Not yet settled on the bench."
    ),
    (
        "USB unplug: a new connection invalidates old descriptors and drops"
        " replies. Power, panel, output and unanswered requests survive. Run 1"
        " found the wedge survived USB reset and reauthorization. Cable removal"
        " alone is an assumption. Not yet settled on the bench."
    ),
    (
        "Power cycles: run 3 saw the output come up off with factory settings"
        " (Default) or the previous levels, load, frequency and limits (Last)."
        " USB reappeared about 12-13 s after switch-on. Settled on the bench"
        " (2026-12-13)."
    ),
    (
        "Power timing and memory: start already enumerated. Allow 13 s after"
        " switch-on for USB, with the panel working immediately. Without power"
        " all keys are inert and both outputs stop. Last restores the whole setup."
        " Saved setups and user waveforms persist, edit memory returns to 1000"
        " points. Settled on the bench (2026-12-22) for both outputs stopping without"
        " power (CH1 and Trigger Out at 0 V). The rest is assumed."
    ),
]

SOURCE_OHMS = 50.0
PEAK_OC = 10.0  # the open-circuit peak, either polarity (+/-5 V into 50 ohms)
MIN_AMP_OC = 0.020  # 10 mVpp into 50 ohms
MAX_AMP_OC = 2 * PEAK_OC
HIGH_Z = math.inf
EPS = 1e-9  # tolerance for comparing levels written as decimals
MIN_FREQ = 1e-3
USB_STARTUP_S = 13.0
LONG_REPLY = 4096  # longer replies come at the bench's rate
SHORT_REPLY_S = 0.010
# Time from a successful write until a line reply can be ready (runs 1 to 4).
LINE_DELAY_S = {
    "s_define": 0.150,
    "s_rst": 0.450,
    "s_rcl": 0.400,
    "s_mode": 1.0,
    "s_frequency_mode": 1.0,
    "s_shape": 0.350,
    "s_limit": 0.170,
}
BENCH_RATE = 262153 / 0.82  # bytes per second: TRACe:DATA? of 131072 points
ARB_MAX = 16382  # the largest 14-bit code
ARB_POINTS = (2, 131072)
ARB_DEFAULT = 8191
USER_SLOTS = ("USER1", "USER2", "USER3", "USER4")

MAX_FREQ = {
    "SIN": 20e6,
    "PRN": 20e6,
    "DC": 20e6,
    "PULS": 10e6,
    "SQU": 10e6,
    "EMEM": 10e6,
    **{slot: 10e6 for slot in USER_SLOTS},
}
OTHER_MAX_FREQ = 200e3  # ramp and the other standard shapes
# FUNCtion's arguments (manual p. 2-55); each replies in its short form. EFILe
# (a file on the USB stick) isn't modelled.
SHAPES = ("SINusoid", "SQUare", "PULSe", "RAMP", "PRNoise", "DC", "SINC")
SHAPES += ("GAUSsian", "LORentz", "ERISe", "EDECay", "HAVersine", "EMEMory")
SHAPES += USER_SLOTS
MODULATED = {"SIN", "SQU", "RAMP", "SINC", "GAUS", "LOR", "ERIS", "EDEC", "HAV"}
MODULATED |= {"EMEM", *USER_SLOTS}
MODE_SHAPES = {
    "AM": MODULATED,
    "FM": MODULATED,
    "PM": MODULATED,
    "FSK": MODULATED,
    "SWEEP": MODULATED,
    "PWM": {"PULS"},
    "BURST": MODULATED | {"PULS"},
}
NO_PHASE = {"DC", "PRN", "PULS"}

ERRORS = {
    -104: "Data type error; ",
    -108: "Parameter not allowed; ",
    -109: "Missing parameter; ",
    -113: "Undefined header; unrecognized command",
    -131: "Invalid suffix; ",
    -141: "Invalid character data; ",
    -221: "Settings conflict; ",
    -222: "Data out of range; parameter out of range",
    -251: "Missing mass storage; ",
    -410: "Query INTERRUPTED",
    -420: "Query UNTERMINATED",
    -440: "Query UNTERMINATED after indefinite response; ",
    -500: "Power on",
}


def esr_bit(code: int) -> int:
    """The event status bit an error code sets (manual pp. 3-6 and 3-7)."""
    if code <= -500:
        return 128
    if code <= -400:
        return 4
    if code <= -300:
        return 8
    if code <= -200:
        return 16
    return 32


def shown_at_load(open_circuit: float, load: float) -> float:
    """A level held open-circuit as the AFG shows it at ``load`` ohms."""
    if math.isinf(load):
        return open_circuit
    return open_circuit * load / (load + SOURCE_OHMS)


def fmt(value: float, sig: int, resolution: float, zero: str = "0.0E0") -> str:
    """A number as the AFG writes it: an exponent that is a multiple of three and
    as many decimals as ``sig`` significant digits or ``resolution`` allow,
    whichever is fewer, rounded half up."""
    if abs(value) < 1e-12:
        return zero
    exact = Decimal(f"{value:.12g}")
    exponent = math.floor(math.log10(abs(value)) / 3) * 3
    for _ in range(2):
        mantissa = exact.scaleb(-exponent)
        whole = len(str(int(abs(mantissa)))) if abs(mantissa) >= 1 else 1
        by_resolution = exponent - round(math.log10(resolution))
        decimals = max(0, min(sig - whole, by_resolution))
        rounded = mantissa.quantize(Decimal(1).scaleb(-decimals), ROUND_HALF_UP)
        if abs(rounded) < 1000:
            return f"{rounded}E{exponent}"
        exponent += 3
    return f"{rounded}E{exponent}"


def quantised(value: float, sig: int, resolution: float) -> float:
    return float(fmt(value, sig, resolution, "0"))


def _rounded_frequency(value: Decimal) -> Decimal:
    """The coarser of 1 microhertz and 12 digits (manual p. 2-48)."""
    step = Decimal(1).scaleb(max(-6, value.adjusted() - 11))
    return value.quantize(step, ROUND_HALF_UP)


@dataclass(frozen=True)
class SimEvent:
    """One entry of the log: ``origin`` is ``server``, ``panel`` or ``power``.

    Kinds: ``write`` (a unit the server sent that acted, as received), ``refused``
    (a unit that didn't, with its code), ``output`` (``on`` or ``off``, from any
    origin), the panel's ``channel``, ``amplitude``, ``offset``, ``unit``,
    ``default``, ``power_on_setting``, ``unlock`` and ``locked`` (a key the lock
    refused), and the power's ``off`` and ``on`` (with the power-on setting)."""

    t: float
    origin: str
    kind: str
    detail: str


@dataclass(frozen=True)
class RealOutput:
    """What leaves the connector, open-circuit, as opposed to what the AFG reports.
    ``high`` and ``low`` bound the settled waveform only. ``signal_vpp`` is
    the waveform's own swing (halved by noise add). Off is 0 V. Use
    ``shown_at_load`` for the voltage across a known load."""

    on: bool
    shape: str
    frequency: float
    signal_vpp: float
    offset: float
    high: float
    low: float
    noise_add: bool


@dataclass(frozen=True)
class TriggerOut:
    running: bool
    frequency: float | None


@dataclass
class _Setup:
    """Everything *SAV, *RCL and the power-on Last setting carry. Levels are
    open-circuit volts."""

    load: float = 50.0
    shape: str = "SIN"
    frequency: float = 1e6
    amplitude: float = 2.0
    offset: float = 0.0
    limit_high: float = PEAK_OC
    limit_low: float = -PEAK_OC
    unit: str = "VPP"
    phase: float = 0.0
    polarity: str = "NORM"
    mode: str | None = None  # the run mode, if not continuous
    noise_add: bool = False
    trigger_mode: str = "TRIG"
    noise_level: int = 10
    sweep: tuple[Decimal, Decimal] = (Decimal("100e3"), Decimal("1e6"))
    other: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class _Setting:
    """A numeric setting with a range and reply format, or a keyword."""

    pattern: str
    default: object
    low: float = 0.0
    high: float = 0.0
    reply: Callable[[float], str] | None = None
    choices: tuple[str, ...] = ()
    units: tuple[str, ...] = ()


def _sig(sig: int, resolution: float = 1e-12, zero: str = "0.0E0"):
    return lambda value: fmt(value, sig, resolution, zero)


def _fixed(decimals: int):
    return lambda value: f"{value:.{decimals}f}"


SOURCES = ("INTernal", "EXTernal")
INTERNAL_SHAPES = ("SINusoid", "SQUare", "TRIangle", "RAMP", "NRAMp", "PRNoise")
INTERNAL_SHAPES += (*USER_SLOTS, "EMEMory")
_MOD_FREQ = {"low": 2e-3, "high": 50e3, "reply": _sig(4), "units": ("HZ",)}

# Manual pages: ramp symmetry p. 2-54, AM p. 2-37, internal modulation p. 2-38 and
# its PM, FM, FSK and PWM pages, pulse pp. 2-61 to 2-66, sweep pp. 2-70 to 2-73,
# burst pp. 2-41 to 2-43, trigger p. 2-95. Defaults are the bench's (run 1).
SETTINGS = [
    _Setting("FUNCtion:RAMP:SYMMetry", 50.0, 0, 100, _fixed(1), units=("PCT",)),
    _Setting("AM[:DEPTh]", 50.0, 0, 120, _fixed(1), units=("PCT",)),
    _Setting("AM:INTernal:FREQuency", 10e3, **_MOD_FREQ),
    _Setting("AM:INTernal:FUNCtion", "SIN", choices=INTERNAL_SHAPES),
    _Setting("AM:SOURce", "INT", choices=SOURCES),
    _Setting("FM[:DEViation]", 1e6, 0, 10e6, _sig(7, 1e-2), units=("HZ",)),
    _Setting("FM:INTernal:FREQuency", 10e3, **_MOD_FREQ),
    _Setting("FM:INTernal:FUNCtion", "SIN", choices=INTERNAL_SHAPES),
    _Setting("FM:SOURce", "INT", choices=SOURCES),
    _Setting("PM[:DEViation]", math.pi / 2, 0, math.pi, _fixed(5), units=("RAD",)),
    _Setting("PM:INTernal:FREQuency", 10e3, **_MOD_FREQ),
    _Setting("PM:INTernal:FUNCtion", "SIN", choices=INTERNAL_SHAPES),
    _Setting("PM:SOURce", "INT", choices=SOURCES),
    _Setting("FSKey[:FREQuency]", 1e6, 1e-3, 20e6, _sig(7, 1e-2), units=("HZ",)),
    _Setting("FSKey:INTernal:RATE", 50.0, **_MOD_FREQ),
    _Setting("FSKey:SOURce", "INT", choices=SOURCES),
    _Setting("PWM[:DEViation]:DCYCle", 5.0, 0, 50, _fixed(1), units=("PCT",)),
    _Setting("PWM:INTernal:FREQuency", 10e3, **_MOD_FREQ),
    _Setting("PWM:INTernal:FUNCtion", "SIN", choices=INTERNAL_SHAPES),
    _Setting("PWM:SOURce", "INT", choices=SOURCES),
    _Setting("PULSe:DCYCle", 50.0, 0.001, 99.999, _fixed(3), units=("PCT",)),
    _Setting("PULSe:DELay", 0.0, 0, 1000, _sig(5), units=("S",)),
    _Setting("PULSe:HOLD", "DUTY", choices=("WIDTh", "DUTY")),
    _Setting("PULSe:PERiod", 1e-6, 100e-9, 1000, _sig(12, 1e-11), units=("S",)),
    _Setting("PULSe:TRANsition[:LEADing]", 18e-9, 18e-9, 1, _sig(4), units=("S",)),
    _Setting("PULSe:TRANsition:TRAiling", 18e-9, 18e-9, 1, _sig(4), units=("S",)),
    _Setting("PULSe:WIDTh", 500e-9, 30e-9, 1000, _sig(5), units=("S",)),
    _Setting("SWEep:HTIMe", 0.0, 0, 300, _sig(4, 1e-3), units=("S",)),
    _Setting("SWEep:MODE", "AUTO", choices=("AUTO", "MANual")),
    _Setting("SWEep:RTIMe", 1e-3, 0, 300, _sig(4, 1e-3), units=("S",)),
    _Setting("SWEep:SPACing", "LIN", choices=("LINear", "LOGarithmic")),
    _Setting("SWEep:TIME", 10e-3, 1e-3, 300, _sig(4, 1e-3), units=("S",)),
    _Setting("BURSt:MODE", "TRIG", choices=("TRIGgered", "GATed")),
    _Setting("BURSt:NCYCles", 5, 1, 1e6, _sig(7, 1)),
    _Setting("BURSt:TDELay", 0.0, 0, 85, _sig(5), units=("S",)),
]
PULSE_PERIOD = "PULSe:PERiod"
PULSE_WIDTH = "PULSe:WIDTh"
PULSE_DUTY = "PULSe:DCYCle"
PULSE_LEAD = "PULSe:TRANsition[:LEADing]"
PULSE_TRAIL = "PULSe:TRANsition:TRAiling"
PULSE_SETTINGS = {
    s.pattern: s
    for s in SETTINGS
    if s.pattern in (PULSE_PERIOD, PULSE_WIDTH, PULSE_DUTY, PULSE_LEAD, PULSE_TRAIL)
}
# Settings outside [SOURce[1]], each its own root.
ROOT_SETTINGS = [
    _Setting("TRIGger[:SEQuence]:SOURce", "TIM", choices=("TIMer", "EXTernal")),
    _Setting("TRIGger[:SEQuence]:SLOPe", "POS", choices=("POSitive", "NEGative")),
    _Setting("TRIGger[:SEQuence]:TIMer", 1e-3, 1e-6, 500, _sig(4), units=("S",)),
]
# Queries with a fixed reply (bench, run 1).
FIXED = {
    "SYSTem:VERSion": "1999.0",
    "SYSTem:ULANguage": "ENGL",
    "SYSTem:BEEPer[:STATe]": "1",
    "SYSTem:KCLick[:STATe]": "1",
    "DISPlay[:WINDow]:TEXT[:DATA]": '""',
    "DISPlay:BRIGhtness": "0.75",
    "DISPlay:SAVer[:STATe]": "1",
    "STATus:OPERation:CONDition": "0",
    "STATus:OPERation:ENABle": "0",
    "STATus:QUEStionable:CONDition": "0",
    "STATus:QUEStionable:ENABle": "0",
    "[:SOURce<x>]:ROSCillator:SOURce": "INT",
    "[:SOURce<x>]:FUNCtion:EFILe": '""',
}

PREFIXES = {"EX": 1e18, "PE": 1e15, "T": 1e12, "G": 1e9, "MA": 1e6, "K": 1e3}
PREFIXES |= {"M": 1e-3, "U": 1e-6, "N": 1e-9, "P": 1e-12}


@dataclass(frozen=True)
class _Unit:
    """One message unit: its text as received, and what it resolved to."""

    text: str
    header: str
    query: bool
    args: tuple[str, ...]
    command: _Command | None
    suffix: int | None

    def refuse(self, code: int, detail: str = "") -> Refused:
        if code == -113:
            unit = self.header if self.query else self.header + " "
        else:
            unit = self.text
        return Refused(code, f"{ERRORS[code]}{detail} - {unit}")

    def none(self) -> None:
        if self.args:
            raise self.refuse(-108)

    def one(self) -> str:
        if not self.args:
            raise self.refuse(-109)
        if len(self.args) > 1:
            raise self.refuse(-108)
        return self.args[0]

    def keyword(self, *choices: str) -> str:
        """The short form of the choice the argument spells."""
        given = self.one().upper()
        for choice in choices:
            node = Node(choice, False, False)
            if given in (node.long, node.short):
                return node.short
        raise self.refuse(-141)

    def switch(self) -> bool:
        given = self.one().upper()
        if given in ("ON", "OFF"):
            return given == "ON"
        if NUMBER.fullmatch(given):
            value, _ = self.number()
            return round(value) != 0
        raise self.refuse(-141)

    def number(
        self,
        units: tuple[str, ...] = (),
        arg: str | None = None,
        *,
        exact: bool = False,
    ):
        """The argument as a number and the unit it named (or None). MINimum and
        MAXimum come back as those words. Keep decimal digits for exact bounds."""
        given = (self.one() if arg is None else arg).strip()
        upper = given.upper()
        for word in ("MINimum", "MAXimum"):
            node = Node(word, False, False)
            if upper in (node.long, node.short):
                return node.short, None
        m = NUMBER.match(given)
        if m is None:
            raise self.refuse(-104)
        value, suffix = float(m[0]), upper[m.end() :].strip()
        if not math.isfinite(value):
            raise self.refuse(-222)
        if exact:
            try:
                value = Decimal(m[0])
            except InvalidOperation:
                raise self.refuse(-222) from None
            if value.is_zero():
                value = Decimal(0)  # A zero span's exponent sets no resolution.
        if not suffix:
            return value, None
        for unit in units:
            if suffix == unit:
                return value, unit
            if unit == "HZ" and suffix == "MHZ":
                return value * 1_000_000, unit
            prefix = suffix.removesuffix(unit)
            scalable = unit not in ("DBM", "DEG", "RAD", "PCT")
            if scalable and suffix.endswith(unit) and prefix in PREFIXES:
                if exact:
                    return value * Decimal(str(PREFIXES[prefix])), unit
                if unit == "S":
                    # Keep equal pulse boundaries equal across SI prefixes.
                    return float(
                        Decimal(str(value)) * Decimal(str(PREFIXES[prefix]))
                    ), unit
                return value * PREFIXES[prefix], unit
        raise self.refuse(-131)


@dataclass(frozen=True)
class _Command:
    pattern: str
    set: str | None
    query: str | None
    setting: _Setting | None = None
    mode: str | None = None  # the run mode a STATe command switches
    suffix: int = 1  # the numeric suffix SOURce<x> or OUTPut<x> must have


def _commands() -> list[_Command]:
    s, o = "[:SOURce<x>]:", "OUTPut<x>"
    table = [
        _Command(f"{o}[:STATe]", "s_output", "q_output"),
        _Command(f"{o}:IMPedance", "s_load", "q_load"),
        _Command(f"{o}:POLarity", "s_polarity", "q_polarity"),
        _Command("OUTPut:TRIGger:MODE", "s_trigger_mode", "q_trigger_mode"),
        _Command("TRIGger[:SEQuence][:IMMediate]", "s_nothing", None),
        _Command(f"{s}FUNCtion[:SHAPe]", "s_shape", "q_shape"),
        _Command(f"{s}FREQuency[:CW]", "s_frequency", "q_frequency"),
        _Command(f"{s}FREQuency:FIXed", "s_frequency", "q_frequency"),
        _Command(f"{s}FREQuency:MODE", "s_frequency_mode", "q_frequency_mode"),
        _Command(f"{s}FREQuency:STARt", "s_sweep", "q_sweep"),
        _Command(f"{s}FREQuency:STOP", "s_sweep", "q_sweep"),
        _Command(f"{s}FREQuency:CENTer", "s_sweep", "q_sweep"),
        _Command(f"{s}FREQuency:SPAN", "s_sweep", "q_sweep"),
        _Command(f"{s}VOLTage[:LEVel][:IMMediate][:AMPLitude]", "s_amp", "q_amp"),
        _Command(f"{s}VOLTage:UNIT", "s_unit", "q_unit"),
        _Command(f"{s}VOLTage[:LEVel][:IMMediate]:OFFSet", "s_offset", "q_offset"),
        _Command(f"{s}VOLTage[:LEVel][:IMMediate]:HIGH", "s_level", "q_level"),
        _Command(f"{s}VOLTage[:LEVel][:IMMediate]:LOW", "s_level", "q_level"),
        _Command(f"{s}VOLTage:LIMit:HIGH", "s_limit", "q_limit"),
        _Command(f"{s}VOLTage:LIMit:LOW", "s_limit", "q_limit"),
        _Command(f"{s}PHASe[:ADJust]", "s_phase", "q_phase"),
        _Command(f"{s}COMBine:FEED", "s_feed", "q_feed"),
        _Command("SOURce3:POWer[:LEVel][:IMMediate][:AMPLitude]", "s_noise", "q_noise"),
        _Command("SYSTem:ERRor[:NEXT]", None, "q_error"),
        _Command("SYSTem:KLOCk[:STATe]", "s_klock", "q_klock"),
        _Command("MEMory:STATe:RECall:AUTo", "s_recall_auto", "q_recall_auto"),
        _Command("MEMory:STATe:VALid", None, "q_valid"),
        _Command("MEMory:STATe:LOCK", None, "q_state_lock"),
        _Command("MEMory:STATe:DELete", "s_state_delete", None),
        _Command("MMEMory:CDIRectory", None, "q_no_stick"),
    ]
    for mode, pattern in (
        ("AM", "AM:STATe"),
        ("FM", "FM:STATe"),
        ("PM", "PM:STATe"),
        ("FSK", "FSKey:STATe"),
        ("PWM", "PWM:STATe"),
        ("BURST", "BURSt[:STATe]"),
    ):
        table.append(_Command(f"{s}{pattern}", "s_mode", "q_mode", mode=mode))
    for root in ("TRACe", "DATA"):
        table += [
            _Command(f"{root}:CATalog", None, "q_catalog"),
            _Command(f"{root}:DEFine", "s_define", None),
            _Command(f"{root}[:DATA]", "s_data", "q_data"),
            _Command(f"{root}:POINts", None, "q_points"),
            _Command(f"{root}:COPY", "s_copy", None),
            _Command(f"{root}:DELete[:NAME]", "s_delete", None),
            _Command(f"{root}:LOCK[:STATe]", "s_trace_lock", "q_trace_lock"),
        ]
    for setting in SETTINGS:
        table.append(_Command(s + setting.pattern, "s_other", "q_other", setting))
    for setting in ROOT_SETTINGS:
        table.append(_Command(setting.pattern, "s_other", "q_other", setting))
    for pattern in FIXED:
        table.append(_Command(pattern, None, "q_fixed"))
    return table


COMMANDS = [(command, pattern_nodes(command.pattern)) for command in _commands()]
COMMON = {
    "*IDN": ("", "q_idn"),
    "*OPT": ("", "q_opt"),
    "*OPC": ("s_opc", "q_opc"),
    "*WAI": ("s_nothing", ""),
    "*TRG": ("s_nothing", ""),
    "*CLS": ("s_cls", ""),
    "*ESR": ("", "q_esr"),
    "*ESE": ("s_ese", "q_ese"),
    "*SRE": ("s_sre", "q_sre"),
    "*STB": ("", "q_stb"),
    "*PSC": ("s_psc", "q_psc"),
    "*RST": ("s_rst", ""),
    "*SAV": ("s_sav", ""),
    "*RCL": ("s_rcl", ""),
}
DEFAULT_SUFFIX = {"SOUR", "SOURCE", "OUTP", "OUTPUT"}


def _recognise(words: list[str]) -> tuple[_Command, int | None]:
    """The command ``words`` (upper case) spell. A SOURce or OUTPut root with no
    digits takes the suffix 1 (manual p. 2-7)."""
    candidates = [words]
    if words and words[0] in DEFAULT_SUFFIX:
        candidates.append([words[0] + "1", *words[1:]])
    for candidate in candidates:
        found = [
            (command, m[2])
            for command, nodes in COMMANDS
            if (m := match_nodes(nodes, candidate)) is not None
        ]
        if len(found) == 1:
            return found[0]
    raise LookupError(words)


def _block_open(text: str) -> bool:
    """Whether ``text`` ends inside a definite-length block, as
    ``_split_units`` finds blocks: one cut short still owes bytes."""
    i, quote = 0, ""
    while i < len(text):
        char = text[i]
        if quote:
            quote = "" if char == quote else quote
        elif char in "\"'":
            quote = char
        elif char == "#" and i + 1 < len(text) and text[i + 1] in "123456789":
            digits = int(text[i + 1])
            length = text[i + 2 : i + 2 + digits]
            if not length or (len(length) < digits and length.isdigit()):
                return True  # the length itself is still coming
            if length.isdigit() and len(length) == digits:
                end = i + 2 + digits + int(length)
                if end > len(text):
                    return True
                i = end
                continue
        i += 1
    return False


def _split_units(text: str) -> list[str]:
    """``text`` split at semicolons outside quoted strings and definite-length
    blocks (``#<n><length><bytes>``), whose bytes may be anything."""
    parts, start, i, quote = [], 0, 0, ""
    while i < len(text):
        char = text[i]
        if quote:
            quote = "" if char == quote else quote
        elif char in "\"'":
            quote = char
        elif char == "#" and i + 1 < len(text) and text[i + 1] in "123456789":
            digits = int(text[i + 1])
            length = text[i + 2 : i + 2 + digits]
            if length.isdigit() and len(length) == digits:
                i += 2 + digits + int(length)
                continue
        elif char == ";":
            parts.append(text[start:i])
            start = i + 1
        i += 1
    parts.append(text[start:])
    return parts


# A trace name, then a definite-length block: #, its length's digit count, the
# length, and that many bytes.
BLOCK = re.compile(r"\s*(\w+)\s*,\s*(#([1-9]))", re.ASCII)


def _parse(text: str) -> list[_Unit]:
    units: list[_Unit] = []
    prefix: list[str] = []
    parts = _split_units(text)
    after_block = False
    for index, part in enumerate(parts):
        m = re.match(r"\s*(\S*)\s*", part)
        assert m is not None
        header, arg_text = m[1], part[m.end() :]
        if not header and not after_block:
            continue
        query = header.endswith("?")
        name = header.removesuffix("?")
        path = prefix
        if name.startswith("*"):
            command = _Command(name.upper(), "", "") if name.upper() in COMMON else None
            suffix = None
        else:
            words = (
                name[1:].split(":")
                if name.startswith(":")
                else prefix + name.split(":")
            )
            path = words[:-1]
            try:
                command, suffix = _recognise([w.upper() for w in words])
            except LookupError:
                command, suffix = None, None
        if after_block and (command is None or suffix not in (None, command.suffix)):
            # 0x3b can start another sample. Put it and the unrecognised tail
            # back in the block so _s_data checks the whole byte count.
            previous = units.pop()
            trace, data = previous.args
            units.append(replace(previous, args=(trace, data + ";" + part)))
            after_block = False
            continue
        prefix = path
        block = BLOCK.match(arg_text)
        digits = int(block[3]) if block else 0
        length = arg_text[block.end() : block.end() + digits] if block else ""
        after_block = block is not None and length.isdigit() and len(length) == digits
        if after_block:
            assert block is not None
            # Only a final terminator can follow the block. Keep any excess
            # for the byte count check in _s_data, even if it is whitespace.
            end = block.end() + digits + int(length)
            if index == len(parts) - 1 and arg_text[end:] in ("\n", "\r\n"):
                arg_text = arg_text[:end]
            args: tuple[str, ...] = (block[1], arg_text[block.start(2) :])
            unit_text = (header + " " + block[1] + ",#...").strip()
        else:
            arg_text = arg_text.strip()
            args = tuple(a.strip() for a in split(arg_text, ",")) if arg_text else ()
            unit_text = part.strip()
        units.append(_Unit(unit_text, header, query, args, command, suffix))
    return units


@dataclass
class _Reply:
    """A reply available at ``ready_at``. Each long transfer occupies the link
    until its last byte reaches the endpoint."""

    data: bytes
    ready_at: float
    rate: float | None  # bytes per second, or None for a short reply
    sent: int = 0

    def arrival(self, size: int, requested_at: float) -> float:
        if self.rate is None:
            return self.ready_at
        count = min(len(self.data) - self.sent, size)
        return max(self.ready_at, requested_at) + count / self.rate


@dataclass
class _Transfer:
    data: bytes
    eom: bool
    request: int  # the read request it answers
    long_reply: bool


class SimTekAFG:
    """A simulated AFG2021, as the simulated kernel port drives it
    (``beamfind.sim.kernel.SimDevice``).

    ``clock`` is the clock its replies are timed on. ``power_on`` is the power-on
    setting it starts with (``"default"`` or ``"last"``). It starts as if just
    powered up in Default. For tests and later layers:
    - ``raw_transfer(max_len)`` collects a transfer with no read request, as a raw
      bulk-IN read does; ``requests_behind`` counts the read requests it holds
      unanswered, and ``reply_open`` says a long reply has started and not ended;
    - ``real_output()`` and ``trigger_out()``: what leaves the connectors;
    - ``log``: every server write, panel action, power event and output change;
    - the panel: ``panel_channel_on_off()``, ``panel_set_amplitude()``,
      ``panel_set_offset()``, ``panel_set_unit()``, ``panel_default_setup()``,
      ``panel_set_power_on()`` and ``panel_cancel_twice()``, each returning whether
      it acted (the lock refuses every key but Cancel);
    - the power switch: ``switch_off()``, ``switch_on()`` and ``power_cycle()``;
    - ``answers_read_stb_while_waiting``: READ_STB gives MAV while a reply waits,
      instead of failing with EIO (``SIM_ASSUMPTIONS``).
    """

    tracks_request_tags = True  # next_transfer checks the request each piece answers

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        serial: str = "1234567",
        firmware: str = "1.1.9",
        power_on: str = "default",
        rate: float = BENCH_RATE,
        answers_read_stb_while_waiting: bool = False,
    ) -> None:
        self.clock = clock
        self.answers_read_stb_while_waiting = answers_read_stb_while_waiting
        self.serial = serial
        self.firmware = firmware
        self.rate = rate
        self._powered = True
        self._unplugged = False
        self._usb_ready_at = clock()
        self.stalled = False  # never: writes fail through bulk_out_fault instead
        self.connection = 0
        self.log: list[SimEvent] = []
        self.recall_auto = power_on == "last"
        self.saved: dict[int, _Setup] = {}
        self.user: dict[str, tuple[int, ...]] = {}
        self.user_locked: set[str] = set()
        self._lock = threading.RLock()
        self._ids = count(1)
        self.setup = _Setup()
        self.output_on = False
        self.klock = False
        self._power_up()

    # --- Power ------------------------------------------------------------------

    def _power_up(self) -> None:
        last = self.saved.get(0) if self.recall_auto else None
        self.setup = copy.deepcopy(last) if last is not None else _Setup()
        self.output_on = False
        self.errors: list[tuple[int, str]] = []
        self.esr = 0
        self.ese = 0
        self.sre = 0
        self.psc = True
        self.edit = (ARB_DEFAULT,) * 1000
        # Read requests in arrival order (id, size, time).
        self._requests: deque[tuple[int, int, float]] = deque()
        self._endpoint: deque[_Transfer] = deque()
        self._reply: _Reply | None = None
        self._line_ready_at = self.clock()
        self._current = 0  # the read request the port is waiting on
        self._unanswered_query = False
        self._cut_block = ""  # a message that ended inside a block
        self._queue(-500)

    def switch_off(self) -> None:
        """The power switch off: the node goes, the output with it, and the setup
        is kept as the last one (slot 0)."""
        with self._lock:
            if not self._powered:
                return
            self._set_output(False, "power")
            self.saved[0] = copy.deepcopy(self.setup)
            self._disconnect()
            self._requests.clear()
            self._powered = False
            self._event("power", "off", "")

    def switch_on(self) -> None:
        """The power switch on: a new USB device, in the power-on setting."""
        with self._lock:
            if self._powered:
                return
            self._powered = True
            self._usb_ready_at = self.clock() + USB_STARTUP_S
            self._power_up()
            self._event("power", "on", "last" if self.recall_auto else "default")

    def power_cycle(self) -> None:
        self.switch_off()
        self.switch_on()

    # --- The link (SimDevice) ----------------------------------------------------

    @property
    def gone(self) -> bool:
        with self._lock:
            return (
                not self._powered
                or self._unplugged
                or self.clock() < self._usb_ready_at
            )

    @gone.setter
    def gone(self, value: bool) -> None:
        """Unplug or reconnect USB without touching the power switch."""
        with self._lock:
            if value and not self._unplugged:
                self._disconnect()
            self._unplugged = value

    def _disconnect(self) -> None:
        if not self.gone:
            self.connection += 1
        self._endpoint.clear()
        self._reply = None
        self._unanswered_query = False

    @property
    def requests_behind(self) -> int:
        """Read requests the AFG holds that no reply has answered yet."""
        with self._lock:
            return len(self._requests)

    @property
    def reply_open(self) -> bool:
        with self._lock:
            return self._open()

    def _open(self) -> bool:
        # A ready transfer belongs to the endpoint before a write or clear
        # can interrupt the reply, whether or not the host has polled.
        self._pump()
        # The first request commits the transfer before any bytes are ready.
        # Its last piece can still be at the endpoint after _pump clears _reply.
        reply = self._reply
        if reply is not None and (
            reply.sent or (reply.rate is not None and self._requests)
        ):
            return True
        return any(piece.long_reply for piece in self._endpoint)

    def _pump(self) -> None:
        """Answer held requests from the output queue, oldest first, with each piece
        that is ready."""
        now = self.clock()
        while self._requests and self._reply is not None:
            request, size, requested_at = self._requests[0]
            reply = self._reply
            arrival = reply.arrival(size, requested_at)
            if now < arrival:
                return
            reply.ready_at = arrival
            self._requests.popleft()
            piece = reply.data[reply.sent : reply.sent + size]
            reply.sent += len(piece)
            eom = reply.sent >= len(reply.data)
            self._endpoint.append(
                _Transfer(piece, eom, request, reply.rate is not None)
            )
            if eom:
                self._reply = None

    def on_read_request(self, size: int) -> None:
        with self._lock:
            self._current = next(self._ids)
            self._requests.append((self._current, max(1, size), self.clock()))
            self._pump()

    def next_transfer(self, max_len: int) -> tuple[bytes, bool] | None:
        with self._lock:
            self._pump()
            if not self._endpoint:
                return None
            transfer = self._endpoint.popleft()
            if transfer.request != self._current:
                # It answers an earlier read: the kernel drops it on its tag.
                return b"", transfer.eom
            return transfer.data[:max_len], transfer.eom

    def raw_transfer(self, max_len: int) -> tuple[bytes, bool] | None:
        """A raw bulk-IN read: the next transfer at the endpoint, whatever request it
        answers, with no new request. None means nothing is ready. If nothing
        arrives by the deadline, the kernel read times out after zero bytes."""
        with self._lock:
            self._pump()
            if not self._endpoint:
                return None
            transfer = self._endpoint[0]
            if len(transfer.data) > max_len:
                piece, transfer.data = transfer.data[:max_len], transfer.data[max_len:]
                return piece, False
            self._endpoint.popleft()
            return transfer.data, transfer.eom

    def reply_pending(self) -> bool:
        with self._lock:
            self._pump()
            return (
                not self._endpoint and self._reply is not None and bool(self._requests)
            )

    def on_unanswered_read(self) -> None:
        with self._lock:
            if self._unanswered_query and len(self._requests) == 1:
                self._queue(-420)
                self._unanswered_query = False

    def bulk_out_fault(self) -> int | None:
        with self._lock:
            return errno.ETIMEDOUT if self._open() else None

    def clear(self) -> None:
        """USBTMC INITIATE_CLEAR: drops an unread reply, nothing else."""
        with self._lock:
            if not self._open() and self._reply is not None:
                self._reply = None
                self._queue(-410)

    def stb(self) -> int:
        with self._lock:
            waiting = self._reply is not None or bool(self._endpoint)
            if waiting and not self.answers_read_stb_while_waiting:
                raise OSError(errno.EIO, "READ_STB failed while a reply waits")
            return (16 if waiting else 0) | self._esb()

    def _esb(self) -> int:
        return 32 if self.esr & self.ese else 0

    def handle(self, message: bytes) -> None:
        with self._lock:
            if self.gone or self._open():
                return  # bulk_out_fault refuses it first through the port
            reply = self._reply
            if reply is not None:
                self._reply = None
                self._queue(-410)
            # Latin-1 keeps every byte of a block; the terminator, if any, is
            # whitespace the parser strips, outside any block.
            text = self._cut_block + message.decode("latin-1")
            self._cut_block = ""
            if _block_open(text):
                # Everything up to the block's length is its data.
                self._cut_block = text
                self._unanswered_query = False
                return
            response = None
            queried = False
            for unit in _parse(text):
                if unit.query:
                    if queried:
                        self._queue(-440, f"{ERRORS[-440]} - {unit.text}")
                        break
                    queried = True
                try:
                    answer = self._run(unit)
                except Refused as refused:
                    self._queue(refused.code, refused.text)
                    self._event("server", "refused", f"{refused.code} {unit.text}")
                    continue
                if unit.query:
                    response = answer
                else:
                    self._event("server", "write", unit.text)
            self._unanswered_query = queried and response is None
            if response is not None:
                data = (response + "\n").encode("latin-1")
                rate = self.rate if len(data) > LONG_REPLY else None
                ready_at = self.clock()
                if rate is None:
                    ready_at += SHORT_REPLY_S
                    if not data.startswith(b"#"):
                        ready_at = max(ready_at, self._line_ready_at)
                self._reply = _Reply(data, ready_at, rate)
            self._pump()

    # --- Running units ----------------------------------------------------------

    def _run(self, unit: _Unit) -> str | None:
        command = unit.command
        if command is None:
            raise unit.refuse(-113)
        if unit.header.startswith("*"):
            method = COMMON[command.pattern][1 if unit.query else 0]
        else:
            if unit.suffix not in (None, command.suffix):
                raise unit.refuse(-113)
            method = command.query if unit.query else command.set
        if not method:
            raise unit.refuse(-113)
        answer = getattr(self, "_" + method)(unit)
        if method == "s_output":
            delay = 0.120 if self.output_on else 0.060
        else:
            delay = LINE_DELAY_S.get(method, 0.0)
        if delay:
            self._line_ready_at = max(self._line_ready_at, self.clock() + delay)
        return answer

    def _queue(self, code: int, text: str | None = None) -> None:
        if text is None:
            text = ERRORS[code]
        if len(self.errors) >= 64:
            self.errors[-1] = (-350, "Queue overflow")
        else:
            self.errors.append((code, text))
        self.esr |= esr_bit(code)

    def _event(self, origin: str, kind: str, detail: str) -> None:
        self.log.append(SimEvent(self.clock(), origin, kind, detail))

    def _set_output(self, on: bool, origin: str) -> None:
        if on != self.output_on:
            self.output_on = on
            self._event(origin, "output", "on" if on else "off")

    # Common commands

    def _q_idn(self, unit: _Unit) -> str:
        unit.none()
        return f"TEKTRONIX,AFG2021,{self.serial},SCPI:99.0 FV:{self.firmware}"

    def _q_opt(self, unit: _Unit) -> str:
        unit.none()
        return "0"

    def _q_opc(self, unit: _Unit) -> str:
        unit.none()
        return "1"

    def _s_opc(self, unit: _Unit) -> None:
        unit.none()
        self.esr |= 1

    def _s_nothing(self, unit: _Unit) -> None:
        unit.none()

    def _s_cls(self, unit: _Unit) -> None:
        unit.none()
        self.errors.clear()
        self.esr = 0

    def _q_esr(self, unit: _Unit) -> str:
        unit.none()
        value, self.esr = self.esr, 0
        return str(value)

    def _byte(self, unit: _Unit) -> int:
        value, _ = unit.number()
        if isinstance(value, str) or not 0 <= value <= 255:
            raise unit.refuse(-222)
        return round(value)

    def _s_ese(self, unit: _Unit) -> None:
        self.ese = self._byte(unit)

    def _q_ese(self, unit: _Unit) -> str:
        unit.none()
        return str(self.ese)

    def _s_sre(self, unit: _Unit) -> None:
        self.sre = self._byte(unit)

    def _q_sre(self, unit: _Unit) -> str:
        unit.none()
        return str(self.sre)

    def _q_stb(self, unit: _Unit) -> str:
        unit.none()
        return str(self._esb())

    def _s_psc(self, unit: _Unit) -> None:
        self.psc = unit.switch()

    def _q_psc(self, unit: _Unit) -> str:
        unit.none()
        return "1" if self.psc else "0"

    def _s_rst(self, unit: _Unit) -> None:
        unit.none()
        self._default_setup("server")

    def _default_setup(self, origin: str) -> None:
        self._set_output(False, origin)
        self.setup = _Setup()

    def _slot(self, unit: _Unit, low: int) -> int:
        value, _ = unit.number()
        if isinstance(value, str) or value != int(value) or not low <= value <= 4:
            raise unit.refuse(-222)
        return int(value)

    def _s_sav(self, unit: _Unit) -> None:
        self.saved[self._slot(unit, 1)] = copy.deepcopy(self.setup)

    def _s_rcl(self, unit: _Unit) -> None:
        saved = self.saved.get(self._slot(unit, 0))
        if saved is None:
            raise unit.refuse(-221)
        self._set_output(False, "server")
        self.setup = copy.deepcopy(saved)

    def _q_error(self, unit: _Unit) -> str:
        unit.none()
        if not self.errors:
            return '0,"No error"'
        code, text = self.errors.pop(0)
        return f'{code},"{text}"'

    # Output

    def _s_output(self, unit: _Unit) -> None:
        given = unit.one().upper()
        if given not in ("ON", "OFF", "1", "0"):
            raise unit.refuse(-222 if NUMBER.fullmatch(given) else -141)
        self._set_output(given in ("ON", "1"), "server")

    def _q_output(self, unit: _Unit) -> str:
        unit.none()
        return "1" if self.output_on else "0"

    def _s_load(self, unit: _Unit) -> None:
        given = unit.one().upper()
        if given in ("INF", "INFINITY"):
            load = HIGH_Z
        else:
            value, _ = unit.number(("OHM",))
            if value == "MIN":
                value = 1.0
            elif value == "MAX":
                value = 10e3
            assert isinstance(value, float)
            if not 1 - EPS <= value <= 10e3 + EPS:
                raise unit.refuse(-222)
            load = max(1.0, round(quantised(value, 3, 1)))
        self.setup.load = load
        if math.isinf(load) and self.setup.unit == "DBM":
            self.setup.unit = "VPP"

    def _q_load(self, unit: _Unit) -> str:
        unit.none()
        load = self.setup.load
        return "99.0E36" if math.isinf(load) else fmt(load, 3, 1)

    def _s_polarity(self, unit: _Unit) -> None:
        self.setup.polarity = unit.keyword("NORMal", "INVerted")

    def _q_polarity(self, unit: _Unit) -> str:
        unit.none()
        return self.setup.polarity

    def _s_trigger_mode(self, unit: _Unit) -> None:
        self.setup.trigger_mode = unit.keyword("TRIGger", "SYNC")

    def _q_trigger_mode(self, unit: _Unit) -> str:
        unit.none()
        return self.setup.trigger_mode

    # Shape, frequency and modes

    def _s_shape(self, unit: _Unit) -> None:
        given = unit.one().upper()
        shape = "USER1" if given == "USER" else unit.keyword(*SHAPES)
        if shape in USER_SLOTS and shape not in self.user:
            raise unit.refuse(-221)
        setup = self.setup
        self._set_frequency(
            unit, shape, min(setup.frequency, self._max_frequency(shape))
        )
        setup.shape = shape
        if setup.mode is not None and shape not in MODE_SHAPES[setup.mode]:
            setup.mode = None
        if shape != "SIN":
            setup.unit = "VPP"

    def _q_shape(self, unit: _Unit) -> str:
        unit.none()
        return self.setup.shape

    def _max_frequency(self, shape: str) -> float:
        return MAX_FREQ.get(shape, OTHER_MAX_FREQ)

    def _frequency(self, unit: _Unit, low: float, high: float) -> Decimal:
        value, _ = unit.number(("HZ",), exact=True)
        lower, upper = Decimal(str(low)), Decimal(str(high))
        if isinstance(value, str):
            return lower if value == "MIN" else upper
        if not lower <= value <= upper:
            raise unit.refuse(-222)
        return value

    def _s_frequency(self, unit: _Unit) -> None:
        shape = self.setup.shape
        frequency = self._frequency(unit, MIN_FREQ, self._max_frequency(shape))
        self._set_frequency(unit, shape, float(_rounded_frequency(frequency)))

    def _set_frequency(self, unit: _Unit, shape: str, frequency: float) -> None:
        if shape == "PULS":
            self._set_pulse_period(unit, 1 / Decimal(str(frequency)))
        self.setup.frequency = frequency

    def _limits_query(self, unit: _Unit) -> str | None:
        """MINimum or MAXimum, if a query names one."""
        if not unit.args:
            return None
        word, _ = unit.number()
        if not isinstance(word, str):
            raise unit.refuse(-108)
        return word

    def _q_frequency(self, unit: _Unit) -> str:
        word = self._limits_query(unit)
        value = {"MIN": MIN_FREQ, "MAX": self._max_frequency(self.setup.shape)}.get(
            word or ""
        )
        return fmt(value or self.setup.frequency, 12, 1e-6)

    def _s_frequency_mode(self, unit: _Unit) -> None:
        sweep = unit.keyword("CW", "FIXed", "SWEep") == "SWE"
        self._switch_mode(unit, "SWEEP", sweep)

    def _q_frequency_mode(self, unit: _Unit) -> str:
        unit.none()
        return "SWE" if self.setup.mode == "SWEEP" else "CW"

    def _switch_mode(self, unit: _Unit, mode: str, on: bool) -> None:
        setup = self.setup
        if not on:
            if setup.mode == mode:
                setup.mode = None
            return
        if setup.shape not in MODE_SHAPES[mode]:
            raise unit.refuse(-221)
        setup.mode = mode

    def _s_mode(self, unit: _Unit) -> None:
        assert unit.command is not None and unit.command.mode is not None
        self._switch_mode(unit, unit.command.mode, unit.switch())

    def _q_mode(self, unit: _Unit) -> str:
        unit.none()
        assert unit.command is not None
        return "1" if self.setup.mode == unit.command.mode else "0"

    def _leaf(self, unit: _Unit) -> str:
        """The first four letters of the unit's last node, upper case."""
        return unit.header.removesuffix("?").split(":")[-1].upper()[:4]

    def _s_sweep(self, unit: _Unit) -> None:
        which = self._leaf(unit)
        requested = self._frequency(unit, 0 if which == "SPAN" else MIN_FREQ, 20e6)
        # Rounding a centre or span must not hide an out-of-range endpoint.
        for value in (requested, _rounded_frequency(requested)):
            start, stop = self.setup.sweep
            if which == "STAR":
                start = value
            elif which == "STOP":
                stop = value
            elif which == "CENT":
                half = (stop - start) / 2
                start, stop = value - half, value + half
            else:
                centre = (start + stop) / 2
                start, stop = centre - value / 2, centre + value / 2
            if (
                min(start, stop) < Decimal(str(MIN_FREQ))
                or max(start, stop) > 20_000_000
            ):
                raise unit.refuse(-222)
        self.setup.sweep = start, stop

    def _q_sweep(self, unit: _Unit) -> str:
        unit.none()
        start, stop = self.setup.sweep
        which = self._leaf(unit)
        value = {
            "STAR": start,
            "STOP": stop,
            "CENT": (start + stop) / 2,
            "SPAN": stop - start,
        }[which]
        return fmt(float(value), 9, 1e-6)

    def _s_phase(self, unit: _Unit) -> None:
        if self.setup.shape in NO_PHASE:
            raise unit.refuse(-221)
        value, named = unit.number(("RAD", "DEG"))
        if value in ("MIN", "MAX"):
            value = -2 * math.pi if value == "MIN" else 2 * math.pi
        assert isinstance(value, float)
        if named == "DEG":
            value = math.radians(value)
        if abs(value) > 2 * math.pi + EPS:
            raise unit.refuse(-222)
        self.setup.phase = value

    def _q_phase(self, unit: _Unit) -> str:
        word = self._limits_query(unit)
        value = {"MIN": -2 * math.pi, "MAX": 2 * math.pi}.get(word or "")
        return f"{self.setup.phase if value is None else value:.5f}"

    def _s_feed(self, unit: _Unit) -> None:
        given = unit.one()
        if len(given) < 2 or given[0] not in "\"'" or given[-1] != given[0]:
            raise unit.refuse(-104)
        inner = given[1:-1].upper()
        if inner not in ("", "NOIS", "NOISE"):
            raise unit.refuse(-222)
        self.setup.noise_add = bool(inner)

    def _q_feed(self, unit: _Unit) -> str:
        unit.none()
        return '"NOIS"' if self.setup.noise_add else '""'

    def _s_noise(self, unit: _Unit) -> None:
        given, _ = unit.number(("PCT",))
        value = {"MIN": 0.0, "MAX": 50.0}[given] if isinstance(given, str) else given
        if not 0 <= value <= 50:
            raise unit.refuse(-222)
        self.setup.noise_level = round(value)

    def _q_noise(self, unit: _Unit) -> str:
        unit.none()
        return str(self.setup.noise_level)

    # Levels

    @property
    def _k(self) -> float:
        return shown_at_load(1.0, self.setup.load)

    def _shown_levels(self) -> tuple[float, float, float, float]:
        """Amplitude (Vpp), offset, high and low as the AFG shows them."""
        amplitude = quantised(self.setup.amplitude * self._k, 4, 1e-4)
        offset = quantised(self.setup.offset * self._k, 4, 1e-3)
        return amplitude, offset, offset + amplitude / 2, offset - amplitude / 2

    def _fits(self, amplitude: float, offset: float) -> bool:
        setup = self.setup
        return (
            MIN_AMP_OC - EPS <= amplitude <= MAX_AMP_OC + EPS
            and offset + amplitude / 2 <= setup.limit_high + EPS
            and offset - amplitude / 2 >= setup.limit_low - EPS
        )

    def _max_amplitude(self) -> float:
        setup = self.setup
        room = min(setup.limit_high - setup.offset, setup.offset - setup.limit_low)
        return max(MIN_AMP_OC, min(MAX_AMP_OC, 2 * room))

    def _in_unit(self, vpp_shown: float, unit: str) -> float:
        if unit == "VPP":
            return vpp_shown
        rms = vpp_shown / (2 * math.sqrt(2))
        if unit == "VRMS":
            return rms
        return 10 * math.log10(rms**2 / self.setup.load / 1e-3)

    def _from_unit(self, value: float, unit: str) -> float:
        if unit == "VPP":
            return value
        if unit == "VRMS":
            return value * 2 * math.sqrt(2)
        try:
            rms = math.sqrt(10 ** (value / 10) * 1e-3 * self.setup.load)
        except OverflowError:
            return math.inf  # Both the panel and remote writes reject this in _fits.
        return rms * 2 * math.sqrt(2)

    def _s_amp(self, unit: _Unit) -> None:
        value, named = unit.number(("VPP", "VRMS", "DBM", "V"))
        setup = self.setup
        if value == "MIN":
            amplitude = MIN_AMP_OC
        elif value == "MAX":
            amplitude = self._max_amplitude()
        else:
            assert isinstance(value, float)
            if named == "V":
                if setup.unit == "DBM":
                    raise unit.refuse(-131)
                named = setup.unit
            named = named or setup.unit
            if named != "VPP" and (setup.shape != "SIN" or self._dbm_at_high_z(named)):
                raise unit.refuse(-221)
            amplitude = self._from_unit(value, named) / self._k
        if not self._fits(amplitude, setup.offset):
            raise unit.refuse(-222)
        setup.amplitude = amplitude

    def _dbm_at_high_z(self, unit: str) -> bool:
        return unit == "DBM" and math.isinf(self.setup.load)

    def _q_amp(self, unit: _Unit) -> str:
        word = self._limits_query(unit)
        amplitude = self.setup.amplitude
        if word is not None:
            amplitude = MIN_AMP_OC if word == "MIN" else self._max_amplitude()
        shown = self._in_unit(amplitude * self._k, self.setup.unit)
        return fmt(shown, 4, 1e-3 if self.setup.unit == "DBM" else 1e-4)

    def _s_unit(self, unit: _Unit) -> None:
        chosen = unit.keyword("VPP", "VRMS", "DBM")
        if chosen != "VPP" and (
            self.setup.shape != "SIN" or self._dbm_at_high_z(chosen)
        ):
            raise unit.refuse(-221)
        self.setup.unit = chosen

    def _q_unit(self, unit: _Unit) -> str:
        unit.none()
        return self.setup.unit

    def _volts(self, unit: _Unit) -> float | str:
        value, _ = unit.number(("V",))
        return value if isinstance(value, str) else value / self._k

    def _s_offset(self, unit: _Unit) -> None:
        setup = self.setup
        value = self._volts(unit)
        if isinstance(value, str):
            room = setup.limit_high - setup.amplitude / 2
            value = room if value == "MAX" else setup.limit_low + setup.amplitude / 2
        if not self._fits(setup.amplitude, value):
            raise unit.refuse(-222)
        setup.offset = value

    def _q_offset(self, unit: _Unit) -> str:
        unit.none()
        return fmt(self._shown_levels()[1], 4, 1e-3)

    def _s_level(self, unit: _Unit) -> None:
        setup = self.setup
        high = self._leaf(unit) == "HIGH"
        value = self._volts(unit)
        if isinstance(value, str):
            raise unit.refuse(-221)
        top = setup.offset + setup.amplitude / 2
        bottom = setup.offset - setup.amplitude / 2
        top, bottom = (value, bottom) if high else (top, value)
        amplitude, offset = top - bottom, (top + bottom) / 2
        if not self._fits(amplitude, offset):
            raise unit.refuse(-222)
        setup.amplitude, setup.offset = amplitude, offset

    def _q_level(self, unit: _Unit) -> str:
        unit.none()
        _, _, high, low = self._shown_levels()
        return fmt(high if self._leaf(unit) == "HIGH" else low, 4, 1e-3, "0E-3")

    def _s_limit(self, unit: _Unit) -> None:
        setup = self.setup
        high = self._leaf(unit) == "HIGH"
        value = self._volts(unit)
        if isinstance(value, str):
            # Each limit runs from one edge to the other edge less the minimum
            # amplitude.
            room = PEAK_OC - MIN_AMP_OC
            value = {
                (True, "MAX"): PEAK_OC,
                (True, "MIN"): -room,
                (False, "MAX"): room,
                (False, "MIN"): -PEAK_OC,
            }[high, value]
        if abs(value) > PEAK_OC + EPS:
            raise unit.refuse(-222)
        limit_high, limit_low = setup.limit_high, setup.limit_low
        if high:
            limit_high = value
            limit_low = min(limit_low, value - MIN_AMP_OC)
        else:
            limit_low = value
            limit_high = max(limit_high, value + MIN_AMP_OC)
        if max(abs(limit_high), abs(limit_low)) > PEAK_OC + EPS:
            raise unit.refuse(-222)
        setup.limit_high, setup.limit_low = limit_high, limit_low
        self._fit_levels()

    def _fit_levels(self) -> None:
        """Bring the levels inside a tightened limit pair (run 1)."""
        setup = self.setup
        if self._fits(setup.amplitude, setup.offset):
            return
        low_edge = setup.limit_low + MIN_AMP_OC / 2
        high_edge = setup.limit_high - MIN_AMP_OC / 2
        if low_edge - EPS <= setup.offset <= high_edge + EPS:
            setup.amplitude = self._max_amplitude()
        else:
            setup.amplitude = MIN_AMP_OC
            setup.offset = min(max(setup.offset, low_edge), high_edge)

    def _q_limit(self, unit: _Unit) -> str:
        word = self._limits_query(unit)
        high = self._leaf(unit) == "HIGH"
        value = self.setup.limit_high if high else self.setup.limit_low
        if word is not None:
            room = PEAK_OC - MIN_AMP_OC
            value = PEAK_OC if word == "MAX" else -PEAK_OC
            value = -room if high and word == "MIN" else value
            value = room if not high and word == "MAX" else value
        return fmt(value * self._k, 4, 1e-3, "0E-3")

    # Generic settings

    def _pulse_value(self, name: str) -> Decimal:
        return Decimal(str(self.setup.other.get(name, PULSE_SETTINGS[name].default)))

    def _width_bounds(self, period: Decimal) -> tuple[Decimal, Decimal]:
        """Allow for both transitions and the duty range (manual pp. 2-61 to 2-65)."""

        def step(width: Decimal) -> Decimal:
            # Five significant digits, with at most picosecond precision.
            return Decimal(1).scaleb(max(-12, width.adjusted() - 4))

        edges = self._pulse_value(PULSE_LEAD) + self._pulse_value(PULSE_TRAIL)
        duty = PULSE_SETTINGS[PULSE_DUTY]
        minimum = Decimal(str(PULSE_SETTINGS[PULSE_WIDTH].low))
        low = max(
            minimum, Decimal("0.625") * edges, period * Decimal(str(duty.low)) / 100
        )
        high = min(
            period - Decimal("0.8") * edges, period * Decimal(str(duty.high)) / 100
        )
        return low.quantize(step(low), ROUND_CEILING), high.quantize(
            step(high), ROUND_FLOOR
        )

    def _set_pulse_period(self, unit: _Unit, period: Decimal) -> None:
        """Check the held setting before committing a frequency or shape change."""
        other = self.setup.other
        if other.get("PULSe:HOLD", "DUTY") == "DUTY":
            duty = self._pulse_value(PULSE_DUTY)
            width = period * duty / 100
        else:
            width = self._pulse_value(PULSE_WIDTH)
            duty = 100 * width / period
        low, high = self._width_bounds(period)
        if not low <= width <= high:
            raise unit.refuse(-222)
        other[PULSE_PERIOD] = float(period)
        other[PULSE_WIDTH] = float(width)
        other[PULSE_DUTY] = float(duty)

    def _pulse_bounds(self, setting: _Setting) -> tuple[float, float]:
        """Solve the constraints for a direct write (manual pp. 2-61 to 2-65)."""
        period = self._pulse_value(PULSE_PERIOD)
        width = self._pulse_value(PULSE_WIDTH)
        if setting.pattern in (PULSE_WIDTH, PULSE_DUTY):
            low, high = self._width_bounds(period)
            if setting.pattern == PULSE_DUTY:
                step = Decimal("0.001")
                low = (100 * low / period).quantize(step, ROUND_CEILING)
                high = (100 * high / period).quantize(step, ROUND_FLOOR)
            return float(low), float(high)
        lead, trail = self._pulse_value(PULSE_LEAD), self._pulse_value(PULSE_TRAIL)
        if setting.pattern == PULSE_PERIOD:
            minimum = width + Decimal("0.8") * (lead + trail)
            return max(setting.low, float(minimum)), setting.high
        other = trail if setting.pattern == PULSE_LEAD else lead
        room = min(width / Decimal("0.625"), (period - width) / Decimal("0.8"))
        return setting.low, min(setting.high, float(room - other))

    def _s_pulse(self, unit: _Unit, setting: _Setting) -> None:
        low, high = self._pulse_bounds(setting)
        number, _ = unit.number(setting.units)
        if isinstance(number, str):
            number = low if number == "MIN" else high
        if not low <= number <= high:
            raise unit.refuse(-222)
        value = Decimal(str(number))
        if setting.pattern == PULSE_PERIOD:
            self._set_pulse_period(unit, value)
            if self.setup.shape == "PULS":
                self.setup.frequency = float(1 / value)
            return
        other = self.setup.other
        if setting.pattern == PULSE_WIDTH:
            other[PULSE_DUTY] = float(100 * value / self._pulse_value(PULSE_PERIOD))
        elif setting.pattern == PULSE_DUTY:
            other[PULSE_WIDTH] = float(self._pulse_value(PULSE_PERIOD) * value / 100)
        other[setting.pattern] = number

    def _s_other(self, unit: _Unit) -> None:
        setting = unit.command.setting  # type: ignore[union-attr]
        assert setting is not None
        if setting.pattern in PULSE_SETTINGS:
            self._s_pulse(unit, setting)
            return
        if setting.choices:
            value: object = unit.keyword(*setting.choices)
        else:
            given = unit.one().upper()
            if setting.pattern == "BURSt:NCYCles" and given in ("INF", "INFINITY"):
                value = math.inf
            else:
                number, _ = unit.number(setting.units)
                low, high = setting.low, setting.high
                if number in ("MIN", "MAX"):
                    number = float(low if number == "MIN" else high)
                assert isinstance(number, float)
                if not low - EPS <= number <= high + EPS:
                    raise unit.refuse(-222)
                value = number
        self.setup.other[setting.pattern] = value

    def _q_other(self, unit: _Unit) -> str:
        unit.none()
        setting = unit.command.setting  # type: ignore[union-attr]
        assert setting is not None
        value = self.setup.other.get(setting.pattern, setting.default)
        if isinstance(value, str):
            return value
        if value == math.inf:
            return "9.9E37"
        assert setting.reply is not None and isinstance(value, int | float)
        return setting.reply(float(value))

    def _q_fixed(self, unit: _Unit) -> str:
        unit.none()
        assert unit.command is not None
        return FIXED[unit.command.pattern]

    # System and memory

    def _s_klock(self, unit: _Unit) -> None:
        self.klock = unit.switch()

    def _q_klock(self, unit: _Unit) -> str:
        unit.none()
        return "1" if self.klock else "0"

    def _s_recall_auto(self, unit: _Unit) -> None:
        self.recall_auto = unit.switch()

    def _q_recall_auto(self, unit: _Unit) -> str:
        unit.none()
        return "1" if self.recall_auto else "0"

    def _q_valid(self, unit: _Unit) -> str:
        return "1" if self._slot(unit, 0) in self.saved else "0"

    def _q_state_lock(self, unit: _Unit) -> str:
        self._slot(unit, 0)
        return "0"

    def _s_state_delete(self, unit: _Unit) -> None:
        self.saved.pop(self._slot(unit, 1), None)

    def _q_no_stick(self, unit: _Unit) -> None:
        raise unit.refuse(-251)

    # Arbitrary waveforms

    def _trace(self, unit: _Unit, arg: str, *allowed: str) -> str:
        given = arg.strip().upper()
        names = {"EMEM": "EMEM", "EMEMORY": "EMEM", "USER": "USER1"}
        names |= {slot: slot for slot in USER_SLOTS}
        name = names.get(given)
        if name is None or name not in allowed:
            raise unit.refuse(-141)
        return name

    def _q_catalog(self, unit: _Unit) -> str:
        unit.none()
        held = [slot for slot in USER_SLOTS if slot in self.user]
        return ",".join(f'"{name}"' for name in [*held, "EMEM"])

    def _s_define(self, unit: _Unit) -> None:
        if not unit.args or len(unit.args) > 2:
            raise unit.refuse(-109 if not unit.args else -108)
        self._trace(unit, unit.args[0], "EMEM")
        points = 1000
        if len(unit.args) == 2:
            value, _ = unit.number((), unit.args[1])
            if isinstance(value, str) or value != int(value):
                raise unit.refuse(-104)
            points = int(value)
            if not ARB_POINTS[0] <= points <= ARB_POINTS[1]:
                raise unit.refuse(-222)
        self.edit = (ARB_DEFAULT,) * points

    def _s_data(self, unit: _Unit) -> None:
        if len(unit.args) != 2:
            raise unit.refuse(-109 if len(unit.args) < 2 else -108)
        self._trace(unit, unit.args[0], "EMEM")
        block = unit.args[1]
        m = re.fullmatch(r"#([1-9])", block[:2])
        if m is None:
            raise unit.refuse(-104)
        digits = int(m[1])
        length = block[2 : 2 + digits]
        data = block[2 + digits :].encode("latin-1")
        if not length.isdigit() or int(length) != len(data) or len(data) % 2:
            raise unit.refuse(-104)
        codes = struct.unpack(f">{len(data) // 2}H", data)
        if len(codes) != len(self.edit) or max(codes, default=0) > ARB_MAX:
            raise unit.refuse(-222)
        self.edit = codes

    def _q_data(self, unit: _Unit) -> str:
        if len(unit.args) > 1:
            raise unit.refuse(-108)
        if unit.args:
            self._trace(unit, unit.args[0], "EMEM")
        data = struct.pack(f">{len(self.edit)}H", *self.edit)
        return f"#{len(str(len(data)))}{len(data)}" + data.decode("latin-1")

    def _q_points(self, unit: _Unit) -> str:
        if len(unit.args) > 1:
            raise unit.refuse(-108)
        if unit.args:
            self._trace(unit, unit.args[0], "EMEM")
        return str(len(self.edit))

    def _s_copy(self, unit: _Unit) -> None:
        if len(unit.args) != 2:
            raise unit.refuse(-109 if len(unit.args) < 2 else -108)
        target = self._trace(unit, unit.args[0], "EMEM", *USER_SLOTS)
        source = self._trace(unit, unit.args[1], "EMEM", *USER_SLOTS)
        if (target == "EMEM") == (source == "EMEM"):
            raise unit.refuse(-141)
        if target == "EMEM":
            if source not in self.user:
                raise unit.refuse(-221)
            self.edit = self.user[source]
            return
        if self.setup.shape == target or target in self.user_locked:
            raise unit.refuse(-221)
        self.user[target] = self.edit

    def _s_delete(self, unit: _Unit) -> None:
        slot = self._trace(unit, unit.one(), *USER_SLOTS)
        if self.setup.shape == slot or slot in self.user_locked:
            raise unit.refuse(-221)
        self.user.pop(slot, None)

    def _s_trace_lock(self, unit: _Unit) -> None:
        if len(unit.args) != 2:
            raise unit.refuse(-109 if len(unit.args) < 2 else -108)
        slot = self._trace(unit, unit.args[0], *USER_SLOTS)
        locked = _Unit(unit.text, unit.header, False, (unit.args[1],), None, None)
        if locked.switch():
            self.user_locked.add(slot)
        else:
            self.user_locked.discard(slot)

    def _q_trace_lock(self, unit: _Unit) -> str:
        slot = self._trace(unit, unit.one(), *USER_SLOTS)
        return "1" if slot in self.user_locked else "0"

    # --- What leaves the connectors -----------------------------------------------

    def real_output(self) -> RealOutput:
        """The output as it really is, open-circuit (``shown_at_load`` gives it
        across a load): bounds of offset plus or minus half the amplitude, DC its
        offset, an off output 0 V, and noise add halving the signal."""
        with self._lock:
            setup = self.setup
            if not self._powered or not self.output_on:
                return RealOutput(False, setup.shape, 0.0, 0.0, 0.0, 0.0, 0.0, False)
            if setup.shape == "DC":
                offset = setup.offset
                return RealOutput(True, "DC", 0.0, 0.0, offset, offset, offset, False)
            signal = setup.amplitude / 2 if setup.noise_add else setup.amplitude
            return RealOutput(
                True,
                setup.shape,
                setup.frequency,
                signal,
                setup.offset,
                setup.offset + setup.amplitude / 2,
                setup.offset - setup.amplitude / 2,
                setup.noise_add,
            )

    def trigger_out(self) -> TriggerOut:
        with self._lock:
            if not self._powered or self.setup.shape == "DC":
                return TriggerOut(False, None)
            frequency = self.setup.frequency
            if frequency > 14.7e6:
                frequency /= 5
            elif frequency > 4.9e6:
                frequency /= 3
            return TriggerOut(True, frequency)

    # --- The front panel -----------------------------------------------------------

    def _key(self, action: str) -> bool:
        """Whether a key works now; one the lock refuses is logged."""
        if not self._powered:
            return False
        if self.klock:
            self._event("panel", "locked", action)
            return False
        return True

    def panel_channel_on_off(self) -> bool:
        """The Channel On/Off key: turns the output on if off, off if on."""
        with self._lock:
            if not self._key("channel"):
                return False
            on = not self.output_on
            self._event("panel", "channel", "on" if on else "off")
            self._set_output(on, "panel")
            return True

    def panel_set_amplitude(self, value: float) -> bool:
        """An amplitude entered in the display's unit; one beyond the limits can't
        be entered (Quick Start p. 12)."""
        with self._lock:
            if not self._key("amplitude"):
                return False
            setup = self.setup
            if self._dbm_at_high_z(setup.unit):
                return False
            amplitude = self._from_unit(value, setup.unit) / self._k
            if not self._fits(amplitude, setup.offset):
                return False
            setup.amplitude = amplitude
            self._event("panel", "amplitude", f"{value:g} {setup.unit}")
            return True

    def panel_set_offset(self, value: float) -> bool:
        with self._lock:
            if not self._key("offset"):
                return False
            offset = value / self._k
            if not self._fits(self.setup.amplitude, offset):
                return False
            self.setup.offset = offset
            self._event("panel", "offset", f"{value:g} V")
            return True

    def panel_set_unit(self, unit: str) -> bool:
        with self._lock:
            if not self._key("unit"):
                return False
            if unit not in ("VPP", "VRMS", "DBM"):
                raise ValueError(unit)
            if unit != "VPP" and (
                self.setup.shape != "SIN" or self._dbm_at_high_z(unit)
            ):
                return False
            self.setup.unit = unit
            self._event("panel", "unit", unit)
            return True

    def panel_default_setup(self) -> bool:
        """Default Setup, confirmed: as *RST (run 3)."""
        with self._lock:
            if not self._key("default"):
                return False
            self._event("panel", "default", "")
            self._default_setup("panel")
            return True

    def panel_set_power_on(self, setting: str) -> bool:
        """The power-on setting in the utility menu: ``default`` or ``last``."""
        with self._lock:
            if setting not in ("default", "last"):
                raise ValueError(setting)
            if not self._key("power_on_setting"):
                return False
            self.recall_auto = setting == "last"
            self._event("panel", "power_on_setting", setting)
            return True

    def panel_cancel_twice(self) -> None:
        """Cancel pressed twice: frees the lock (Quick Start p. 23)."""
        with self._lock:
            if self._powered and self.klock:
                self.klock = False
                self._event("panel", "unlock", "")
