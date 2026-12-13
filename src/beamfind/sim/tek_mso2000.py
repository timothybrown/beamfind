"""The Tektronix MSO/DPO2000 scope family, simulated: the core.

``SimMSO2000`` is the scope every scope test runs against: the driver's, the tools'
and the safety property's. Its fidelity is a safety property, so it follows the
bench where the bench has spoken (``docs/Instruments.md``, the scope's 2026-12-13
entries, from an MSO2024B on firmware v1.56) and the programmer manual
(077-0738-00) only where it must. Its assumptions are in ``SIM_ASSUMPTIONS``, each
saying whether the bench has settled it. Where it has to guess, it guesses the
stricter way: it never answers what the scope might leave unanswered, and never
recovers where the scope might not.

What it models:
- **Recognition** from its own command table, written from the manual's headers and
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
  ``reauthorize()`` (when ``reauthorize_recovers``) or ``power_cycle()``; a USBTMC
  clear or status-byte read hangs it until a power cycle.
- **A log** (``log``) of every command, hang, recovery, acquisition and waveform
  served, for the safety oracle.

The acquisition model (Single, the trigger states, the counter's timing, panel
presses) is not here yet: ``ACQUIRE:STATE`` only sets the run state, and the test
control ``acquire()`` completes one acquisition at once. ``_set_running``,
``acquire`` and ``_preamble_fields`` are the seams it grows from.

A test control or an attribute set by a test changes the scope at once. Everything
is measured on ``clock``; replies wait on it, and a hung device ignores it.
"""

import errno
import math
import os
import re
import signal
import struct
import threading
import time
import zlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from beamfind.config import UnitConfig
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

# How long a reply takes to be ready, by the long form of its header: SET? 3.2 s
# (bench 2026-12-13 13:06Z), HARDCOPY START up to 1.7 s (bench 2026-12-09).
REPLY_DELAY_S = {"SET": 3.2, "HARDCOPY": 1.7}
RESTORE_SILENCE_S = 10.5  # a learn string with its *RST (bench 2026-12-13 13:30Z)
RESTORE_SILENCE_NO_RST_S = 8.7  # without it
STALL_S = 60  # stall_after's real-time sleep

PNG_SIZE = (480, 234)  # the display's resolution (bench 2026-12-13 13:33Z)
MAX_SAMPLE_RATE = 1e9  # caps the 1.25x record at fast timebases (Record length)
TIME_SCALE_RANGE = (2e-9, 100.0)  # s/div (p. 2-170)
VOLTS_RANGE = (2e-3, 5.0)  # V/div at 1x (5 V: bench 2026-12-09; 2 mV: 12:52Z)
HOLDOFF_RANGE = (20e-9, 8.0)  # p. 2-315
TWENTY_MHZ = 20e6
# Full bandwidth by the model number's third digit: x00x, x01x and x02x.
BANDWIDTH_BY_DIGIT = {"0": 70e6, "1": 100e6, "2": 200e6}
AVERAGE_COUNTS = tuple(2**n for n in range(1, 10))  # 2 to 512 (p. 2-61)
NO_PROBE = "No Probe Detected"  # bench 2026-12-13 12:52Z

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
        " WFMOutpre:FILTERFreq? and the record lengths as integers. Settled on the"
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
        " gets no reply. Not modelled at all: TRIGger FORCe and the panel (the"
        " acquisition model's), *CLS, *OPC, BUSY?, DESE, *ESE, VERBose, CURVe? and"
        " every header outside the typed tools' set. Not yet settled on the bench."
    ),
    (
        "Arguments: keywords in short or long form; ON, OFF or a number for a"
        " switch; plain numbers. Errors: an unknown keyword 141 (the bench saw 141"
        " for a bus type on 2026-12-09), a non-number 104, a value outside the"
        " manual's set 222 (ACQuire:NUMAVg not a power of two from 2 to 512,"
        " DATa:WIDth other than 1 or 2, a record length other than 100000, 125000,"
        " 1000000 or 1250000), too many arguments 108 and none 109. Only the values"
        " the typed tools send are modelled: CH1 to CH4 (and LINE for the trigger),"
        " RIBinary, SAMple and AVErage. Not yet settled on the bench."
    ),
    (
        "Rounding: CH<x>:SCAle keeps three significant digits, truncated (p. 2-108),"
        " within 2 mV to 5 V a division at the probe's gain of 1 (5 V: the bench,"
        " 2026-12-09); time/div snaps to the nearest 1, 2, 4 step from 2 ns to 100 s;"
        " holdoff is held to 20 ns to 8 s (p. 2-315); a bandwidth number rounds"
        " geometrically to 20 MHz or full. Offsets, levels and the delay are kept"
        " as sent. Not yet settled on the bench."
    ),
    (
        "Record length: the scope takes 1.25 times the nominal length (125000 for"
        " 100000, 1250000 for 1000000) unless that would sample faster than 1 GS/s,"
        " and then the nominal length. The bench saw 125000 at 40 ms and 1 ms a"
        " division, 1250000 at 1 ms, and 100000 points at 10 us; the rule between"
        " is the sim's. Not yet settled on the bench."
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
        " queue has no limit. Not yet settled on the bench."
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
        " about 3.2 s. The sim's string holds only the settings it models, in the"
        " bench's order and spellings. Settled on the bench (2026-12-13 13:06Z)."
    ),
    (
        "Restore: a learn string sent back with a leading :SET is refused whole"
        " (event 100, ESR 32, nothing applied, an answer at once). Sent as read it"
        " applies, and nothing answers for 10.5 s with the *RST or 8.7 s without;"
        " one carrying STATE 0 leaves the scope stopped with the same record and"
        " count, unlocked when it carries :LOC NON, with no events; one carrying"
        " STATE 1 comes back running. Settled on the bench (2026-12-13 13:06Z and"
        " 13:30Z)."
    ),
    (
        "Restore details: the 10.5 s silence follows any message with *RST in it,"
        " the 8.7 s one a message without *RST that sets every header of the sim's"
        " learn string; other messages bring none. Messages during the silence take"
        " effect at once and their replies come when it ends. A *RST resets the"
        " modelled settings to a new sim's, and leaves the run state, the record,"
        " headers, the lock and the events. Not yet settled on the bench."
    ),
    (
        "Screenshots: SAVe:IMAGe:FILEFormat and HARDCopy:INKSaver read PNG and 1, as"
        " found; HARDCopy START answers a bare PNG of 480 x 234 (8-bit RGB, no block"
        " header) and a trailing LF, in 1.7 s, the slowest seen (2026-12-09; about"
        " 1 s on 2026-12-13), whether running, stopped or armed. Settled on the"
        " bench (2026-12-09 and 2026-12-13 13:33Z)."
    ),
    (
        "Screenshot details: the PNG is the sim's own fixed picture, whatever the"
        " screen shows, and smaller than the scope's 3 to 16 kB. HARDCopy START in"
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
        "Hang details: a hung sim takes no message (the simulated port fails its"
        " writes with EPIPE, where the kernel logged timeouts, -110), sends nothing"
        " and stays hung through a replug; a re-authorization also keeps the record;"
        " reauthorize_recovers=False is the branch in which a re-authorization"
        " re-enumerates the device but leaves it hung. Not yet settled on the"
        " bench."
    ),
    (
        "A clear: a USBTMC clear times out and hangs the scope until a power cycle,"
        " which a re-authorization doesn't end; a status-byte read does the same."
        " The bench saw it once, a clear sent while a reply was pending"
        " (2026-12-09); the sim does it for every clear. Not yet settled on the"
        " bench."
    ),
    (
        "An unavailable composition: WAVFrm? with a DATa:COMPosition that"
        " DATa:COMPosition:AVAILable? doesn't list replies, with no hang and no"
        " event of its own. Settled on the bench (2026-12-13 13:13Z)."
    ),
    (
        "Waveform replies: WAVFrm? answers the 19 preamble fields in the bench's"
        " formats, the block and an LF; the WFMOutpre queries answer one field each."
        " The sim's preamble describes the channel's settings now, not the record's,"
        " with YOFf 0 (vertical position isn't modelled); its codes are the record's"
        " (zero before any), and those of an unavailable composition are the same."
        " DATa:COMPosition:AVAILable? reads COMPOSITE_YT,COMPOSITE_ENV in Sample, as"
        " on the bench, and SINGULAR_YT in Average (p. B-2). Not yet settled on the"
        " bench."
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
        " CH3 off, 40 ms a division with a 100k record, an edge trigger on the line"
        " in Auto, rising, 20 ns holdoff, DATa:SOUrce CH4), the first channels of"
        " them for a smaller model; but stopped with no record, headers on, the"
        " panel unlocked and 401 queued. Not yet settled on the bench."
    ),
    (
        "The panel lock: LOCk? reads NON or ALL; UNLock ALL and LOCk NONe release"
        " it, LOCk ALL sets it, and a test may set it. The bench has read only NON."
        " Not yet settled on the bench."
    ),
    (
        "Acquisition: in this core ACQuire:STATE only sets the run state;"
        " TRIGger:STATE? reads SAV stopped, and AUTO or READY running by the trigger"
        " mode; ACQuire:NUMACq? reads what the last acquisition left, 1 in Sample or"
        " the average count in Average; the test control acquire() completes one"
        " acquisition at once. Not yet settled on the bench."
    ),
    (
        "Timing: replies are ready at once but for SET? and HARDCopy START; the"
        " bench took 10 to 30 ms for most replies and 0.1 to 0.25 s for WFMOutpre"
        " queries. Not yet settled on the bench."
    ),
]


@dataclass(frozen=True)
class SimEvent:
    """One entry of ``SimMSO2000.log``, at ``t`` on the sim's clock. ``kind`` is
    ``command`` (``seq``, ``connection``, ``text``, ``headers``: each unit's long
    header or None, ``lost``: it came while hung), ``hang`` (``cause``,
    ``connection``), ``reauthorize`` (``identity``, ``connection``, ``was_hung``,
    ``hung``), ``power_cycle``, ``unplug``, ``replug``, ``clear``, ``read_stb``,
    ``acquisition`` (``id``, ``channels``), ``waveform`` (``seq``, ``source``,
    ``acquisition``: the record it served, or None; ``composition``,
    ``available``) or ``not_modelled`` (``seq``, ``what``)."""

    t: float
    kind: str
    detail: dict


@dataclass
class Acquisition:
    """One completed acquisition: ``id`` (from 1), when it ended, the channels that
    were on, and per channel its codes, one signed byte a point (none: zeros)."""

    id: int
    t: float
    channels: frozenset[str]
    codes: dict[str, bytes] = field(default_factory=dict)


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


# The settings a new sim starts with: the bench's, 2026-12-13 12:52Z, per channel.
_FOUND_CHANNELS = (
    {"scale": 500e-3},
    {"scale": 2e-3, "coupling": "AC", "bandwidth": TWENTY_MHZ},
    {"scale": 2.0, "trigger_level": 1.44},
    {"on": True, "scale": 5.0, "trigger_level": 200e-3},
)


class SimNotModelled(Exception):
    """A test asked the sim for something it doesn't model."""


class _Refused(Exception):
    """The unit fails with this event and has no effect (and no reply)."""

    def __init__(self, code: int, text: str) -> None:
        super().__init__(code, text)
        self.code, self.text = code, text


class _Hang(Exception):
    """The unit gets no reply, and the device hangs."""

    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


# --- The command table ------------------------------------------------------------


@dataclass(frozen=True)
class _Node:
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


_SUFFIXED = re.compile(r"([A-Z_]+?)(\d+)")


def _nodes(pattern: str) -> tuple[_Node, ...]:
    nodes = []
    for token in re.findall(r"\[:[^\]]+\]|[^:\[]+", pattern):
        optional = token.startswith("[:")
        name = token.strip("[:]")
        suffix = name.endswith("<x>")
        nodes.append(_Node(name.removesuffix("<x>"), optional, suffix))
    return tuple(nodes)


def _match(
    nodes: tuple[_Node, ...], words: list[str]
) -> tuple[list[str], list[str], int | None] | None:
    """The long and short spelling of each word, and the numeric suffix, if
    ``words`` (upper case) spell ``nodes``."""
    if not nodes:
        return ([], [], None) if not words else None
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
            number = "" if suffix is None else str(suffix)
            return (
                [node.long + number, *tail[0]],
                [node.short + number, *tail[1]],
                suffix if suffix is not None else tail[2],
            )
    return _match(rest, words) if node.optional else None


# A handler is a method name and any fixed arguments after the call.
Handler = tuple[str | None, ...]


@dataclass(frozen=True)
class _Command:
    pattern: str
    set: Handler | None
    query: Handler | None

    @property
    def nodes(self) -> tuple[_Node, ...]:
        return _nodes(self.pattern)


def _c(
    pattern: str, on_set: str | Handler | None, on_query: str | Handler | None
) -> _Command:
    def handler(given: str | Handler | None) -> Handler | None:
        return (given,) if isinstance(given, str) else given

    return _Command(pattern, handler(on_set), handler(on_query))


_COMMON = {
    "*ESR": _c("*ESR", None, "_esr"),
    "*IDN": _c("*IDN", None, "_idn"),
    "*RST": _c("*RST", "_rst", None),
}

# The preamble's fields, in WAVFrm?'s order (bench 2026-12-13 12:55Z), as the
# WFMOutpre headers name them.
_PREAMBLE = (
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

_TABLE = [
    # The manual's headers (077-0738-00), for the forms the typed tools use and
    # those the learn string carries.
    _c("ACQuire:MODe", "_set_acq_mode", "_acq_mode"),
    _c("ACQuire:NUMACq", None, "_numacq"),
    _c("ACQuire:NUMAVg", "_set_numavg", "_numavg"),
    _c("ACQuire:STATE", "_set_acq_state", "_acq_state"),
    _c("ACQuire:STOPAfter", "_set_stop_after", "_stop_after"),
    _c("ALIas[:STATE]", "_set_alias", "_alias"),
    _c("ALLEv", None, "_allev"),
    _c("CH<x>:BANdwidth", "_set_bandwidth", "_bandwidth"),
    _c("CH<x>:COUPling", "_set_coupling", "_coupling"),
    _c("CH<x>:OFFSet", "_set_offset", "_offset"),
    _c("CH<x>:PRObe:GAIN", "_set_gain", "_gain"),
    _c("CH<x>:PRObe:ID:TYPE", None, "_probe_type"),
    _c("CH<x>:SCAle", "_set_scale", "_scale"),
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
    _c("HORizontal:RECOrdlength", "_set_record_length", "_record_length"),
    _c("HORizontal:SCAle", "_set_time_scale", "_time_scale"),
    _c("LOCk", "_set_lock", "_lock"),
    _c("SAVe:IMAGe:FILEFormat", "_set_image_format", "_image_format"),
    _c("SELect:CH<x>", "_set_select", "_select"),
    _c("SET", None, "_learn"),
    _c("TRIGger:A:EDGE:SLOpe", "_set_slope", "_slope"),
    _c("TRIGger:A:EDGE:SOUrce", "_set_trigger_source", "_trigger_source"),
    _c("TRIGger:A:HOLDoff:TIMe", "_set_holdoff", "_holdoff"),
    _c("TRIGger:A:LEVel:CH<x>", "_set_level", "_level"),
    _c("TRIGger:A:MODe", "_set_trigger_mode", "_trigger_mode"),
    _c("TRIGger:A:TYPe", "_set_trigger_type", "_trigger_type"),
    _c("TRIGger:STATE", None, "_trigger_state"),
    _c("UNLock", "_unlock", None),
    _c("WAVFrm", None, "_wavfrm"),
    _c("WFMOutpre", None, ("_preamble", None)),
    *(_c(f"WFMOutpre:{name}", None, ("_preamble", name.upper())) for name in _PREAMBLE),
]
_TABLE_NODES = [(command, command.nodes) for command in _TABLE]


# --- Messages ---------------------------------------------------------------------


@dataclass(frozen=True)
class _Unit:
    """One message unit: ``header`` as received (with any colon and '?'), and,
    when recognised, its command, suffix and full path in each form."""

    header: str
    query: bool
    args: tuple[str, ...]
    command: _Command | None = None
    suffix: int | None = None
    long: str | None = None  # "SELECT:CH1", "*IDN"
    short: str | None = None  # "SEL:CH1"
    common: bool = False

    @property
    def logged(self) -> str | None:
        return None if self.long is None else self.long + ("?" if self.query else "")


def _split(text: str, separator: str) -> list[str]:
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


def _recognise(words: list[str]) -> tuple[_Command, list[str], list[str], int | None]:
    found = [(c, m) for c, nodes in _TABLE_NODES if (m := _match(nodes, words))]
    if len(found) != 1:
        raise LookupError(words)
    command, (long, short, suffix) = found[0]
    return command, long, short, suffix


def _parse(text: str) -> list[_Unit]:
    """The units of one message, each header resolved to its full path by Tek's
    compound-header rule. Empty units are dropped."""
    units: list[_Unit] = []
    prefix: list[str] = []
    for part in _split(text, ";"):
        m = re.match(r"\s*(\S*)\s*(.*?)\s*$", part, re.DOTALL)
        assert m is not None
        header, arg_text = m[1], m[2]
        if not header:
            continue
        query = header.endswith("?")
        name = header.removesuffix("?")
        args = tuple(a.strip() for a in _split(arg_text, ",")) if arg_text else ()
        if name.startswith("*"):
            command = _COMMON.get(name.upper())
            spelt = name.upper() if command else None
            units.append(_Unit(header, query, args, command, None, spelt, spelt, True))
            continue
        relative = name.split(":")
        words = name[1:].split(":") if name.startswith(":") else prefix + relative
        prefix = words[:-1]
        try:
            command, long, short, suffix = _recognise([w.upper() for w in words])
        except LookupError:
            units.append(_Unit(header, query, args))
            continue
        units.append(
            _Unit(header, query, args, command, suffix, ":".join(long), ":".join(short))
        )
    return units


# --- Arguments and formats ----------------------------------------------------------

_NUMBER = re.compile(r"[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?")


def _spellings(mnemonic: str) -> tuple[str, str]:
    node = _Node(mnemonic, False, False)
    return node.long, node.short


@dataclass(frozen=True)
class _Call:
    args: tuple[str, ...]
    suffix: int | None
    header: str  # as received, for the event texts

    @property
    def channel(self) -> str:
        return f"CH{self.suffix}"

    def refuse(self, code: int, message: str) -> _Refused:
        return _Refused(code, f"{message}; {self.header}")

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
            if given in _spellings(choice):
                return _spellings(choice)[1]
        raise self.refuse(141, "Invalid enumeration")

    def switch(self, on: str = "ON", off: str = "OFF") -> bool:
        given = self.one().upper()
        if given in (on, "ON"):
            return True
        if given in (off, "OFF"):
            return False
        if _NUMBER.fullmatch(given):
            return float(given) != 0
        raise self.refuse(141, "Invalid enumeration")

    def number(self) -> float:
        given = self.one()
        if not _NUMBER.fullmatch(given):
            raise self.refuse(104, "Data type error")
        return float(given)

    def integer(self) -> int:
        value = self.number()
        if value != int(value):
            raise self.refuse(104, "Data type error")
        return int(value)


def _nr3(value: float) -> str:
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


_PREFIXES = {-9: "n", -6: "u", -3: "m", 0: "", 3: "k", 6: "M"}


def _si(value: float, unit: str) -> str:
    """Four significant digits and an SI prefix, as in WFMOutpre:WFId? (500.0mV)."""
    if value == 0:
        return f"0.000{unit}"
    engineering = min(max(math.floor(math.log10(abs(value)) / 3) * 3, -9), 6)
    mantissa = float(f"{value / 10**engineering:.4g}")
    if abs(mantissa) >= 1000 and engineering < 6:
        engineering += 3
        mantissa = float(f"{value / 10**engineering:.4g}")
    decimals = max(0, 3 - math.floor(math.log10(abs(mantissa))))
    return f"{mantissa:.{decimals}f}{_PREFIXES[engineering]}{unit}"


def _truncate(value: float, digits: int = 3) -> float:
    if value <= 0:
        return value
    step = 10 ** (math.floor(math.log10(value)) - digits + 1)
    return round(math.floor(round(value / step, 9)) * step, 12)


def _time_steps() -> tuple[float, ...]:
    low, high = TIME_SCALE_RANGE
    steps = []
    for decade in range(-9, 3):
        for m in (1, 2, 4):
            step = round(m * 10.0**decade, 12)
            if low <= step <= high:
                steps.append(step)
    return tuple(steps)


_TIME_STEPS = _time_steps()


def _png(width: int, height: int) -> bytes:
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


SCREEN_PNG = _png(*PNG_SIZE)


def _esr_bit(code: int) -> int:
    if code == POWER_ON[0]:
        return PON
    if 100 <= code < 200:
        return CME
    if 200 <= code < 300 or 2000 <= code < 3000:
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


# --- The simulator ----------------------------------------------------------------


class SimMSO2000(SimDevice):
    """A simulated Tek MSO/DPO2000 scope (the module docstring says what it models).

    - ``model``, ``firmware`` and ``serial`` make its identity; ``channels`` is its
      analog channel count, and its full bandwidth comes from ``model``.
    - ``clock``: replies, the restore's silence and the log are measured on it.
    - ``reauthorize_recovers``: whether ``reauthorize()`` ends a hang (the bench's
      case), or only re-enumerates the device and leaves it hung.
    - ``kill_after`` and ``stall_after`` (test-only, as for the 2230's sim): after
      handling a message that starts with it (as sent, or in the long form), send
      this process SIGKILL, or make the next ``handle`` first sleep 60 s of real
      time.

    Its settings are plain attributes tests may read and set: ``header``, ``lock``
    (``"NON"`` or ``"ALL"``), ``alias``, ``running``, ``stop_after``, ``acq_mode``,
    ``num_avg``, ``numacq``, ``trigger_state``, ``trigger_type``, ``trigger_mode``,
    ``trigger_source``, ``slope``, ``holdoff``, ``time_scale``, ``delay_mode``,
    ``delay_time``, ``record_length`` (nominal), ``data_source``,
    ``data_composition``, ``data_resolution``, ``data_encoding``, ``data_width``,
    ``data_start``, ``data_stop``, ``image_format``, ``ink_saver``, ``channels``
    (a ChannelState per name, ``probe_type`` included) and ``reply_delay_s``. Its
    record: ``record`` (the last acquisition, or None), ``acquisitions`` and
    ``log``.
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
    ) -> None:
        if channels not in (2, 4):
            raise ValueError(
                f"the family's scopes have 2 or 4 channels, not {channels}"
            )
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

        self._default_settings()
        self.header = True
        self.lock = "NON"
        self.running = False
        self.numacq = 0
        self.trigger_state = "SAV"
        self.record: Acquisition | None = None
        self.acquisitions: list[Acquisition] = []
        self.esr = PON
        self.log: list[SimEvent] = []
        self.stalled = False
        self.connection = 0

        self._gone = False
        self._events_pending: list[tuple[int, str]] = [POWER_ON]
        self._events_ready: list[tuple[int, str]] = []
        self._replies: list[tuple[bytes, float]] = []  # (data, ready_at)
        self._quiet_until = -math.inf
        self._needs_power_cycle = False  # hung by a clear: re-authorizing won't do
        self._seq = 0
        self._stall_next = False
        self._mutex = threading.RLock()
        self._learn_paths = frozenset(
            unit.long
            for unit in _parse(self._learn_string())
            if unit.long is not None and not unit.common
        )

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
            self._seq += 1
            units = _parse(text)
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
            kill = self.kill_after is not None and self._starts(
                text, long_text, self.kill_after
            )
        if kill:
            os.kill(os.getpid(), signal.SIGKILL)

    def next_transfer(self, max_len: int) -> tuple[bytes, bool] | None:
        with self._mutex:
            if self.stalled or not self._ready():
                return None
            data, ready_at = self._replies[0]
            if len(data) > max_len:
                self._replies[0] = (data[max_len:], ready_at)
                return data[:max_len], False
            del self._replies[0]
            return data, True

    def reply_pending(self) -> bool:
        with self._mutex:
            return not self.stalled and bool(self._replies) and not self._ready()

    def on_unanswered_read(self) -> None:
        """A read found nothing ready or coming: the scope queues 420 and hangs."""
        with self._mutex:
            if not self.stalled:
                self._queue_event(*UNTERMINATED)
                self._hang("unanswered read")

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
            was_hung = self.stalled
            self.connection += 1
            self._replies = []
            self._quiet_until = -math.inf
            self.stalled = self._needs_power_cycle = False
            self.header = True
            self.running = False
            self.trigger_state = "SAV"
            self.record = None
            self.numacq = 0
            self.esr = PON
            self._events_pending = [POWER_ON]
            self._events_ready = []
            self._log("power_cycle", connection=self.connection, was_hung=was_hung)

    # --- The acquisition seam ----------------------------------------------------

    def acquire(self) -> Acquisition:
        """Test control: one acquisition completes now, of the channels that are on.
        The count reads 1 in Sample, or the average count in Average."""
        with self._mutex:
            record = Acquisition(
                id=len(self.acquisitions) + 1,
                t=self.clock(),
                channels=frozenset(n for n, s in self.channels.items() if s.on),
            )
            self.acquisitions.append(record)
            self.record = record
            self.numacq = 1 if self.acq_mode == "SAM" else self.num_avg
            self._log("acquisition", id=record.id, channels=sorted(record.channels))
            return record

    def _set_running(self, on: bool) -> None:
        self.running = on
        if not on:
            self.trigger_state = "SAV"
        else:
            self.trigger_state = "AUTO" if self.trigger_mode == "AUTO" else "READY"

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
        self.slope = "RIS"
        self.holdoff = 20e-9
        self.time_scale = 40e-3
        self.delay_mode = True
        self.delay_time = 0.0
        self.record_length = 100_000
        names = self.channel_names
        self.data_source = "CH4" if "CH4" in names else names[0]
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

    def _log(self, kind: str, **detail: Any) -> None:
        self.log.append(SimEvent(self.clock(), kind, detail))

    def _hang(self, cause: str) -> None:
        if not self.stalled:
            self.stalled = True
            self._log("hang", cause=cause, connection=self.connection)

    def _ready(self) -> bool:
        return bool(self._replies) and self._replies[0][1] <= self.clock()

    def _queue_event(self, code: int, text: str) -> None:
        self._events_pending.append((code, text))
        self.esr |= _esr_bit(code)

    @staticmethod
    def _starts(text: str, long_text: str, prefix: str) -> bool:
        return text.startswith(prefix) or long_text.startswith(prefix)

    def _execute(self, units: list[_Unit]) -> None:
        replies: list[bytes] = []
        delay = 0.0
        applied: set[str] = set()
        for unit in units:
            try:
                reply = self._run(unit)
            except _Refused as refusal:
                self._queue_event(refusal.code, refusal.text)
                replies = []
                break
            except _Hang as hang:
                self._hang(hang.cause)
                replies = []
                break
            if unit.long is not None and not unit.query:
                applied.add(unit.long)
            if reply is not None:
                replies.append(reply)
                delay = max(delay, self.reply_delay_s.get(unit.long or "", 0.0))
        now = self.clock()
        if "*RST" in applied:
            self._quiet_until = max(self._quiet_until, now + RESTORE_SILENCE_S)
        elif self._learn_paths <= applied:
            self._quiet_until = max(self._quiet_until, now + RESTORE_SILENCE_NO_RST_S)
        if replies:
            ready_at = max(now + delay, self._quiet_until)
            self._replies.append((b";".join(replies) + b"\n", ready_at))

    def _run(self, unit: _Unit) -> bytes | None:
        command = unit.command
        if command is None or (
            unit.suffix is not None and not 1 <= unit.suffix <= self.channel_count
        ):
            raise _Refused(113, f"Undefined header; {unit.header.removesuffix('?')}")
        handler = command.query if unit.query else command.set
        if handler is None:
            text = f"Command error; Command not allowed; {unit.header} "
            raise _Refused(100, text)
        method, *fixed = handler
        assert method is not None
        reply = getattr(self, method)(
            _Call(unit.args, unit.suffix, unit.header), *fixed
        )
        if isinstance(reply, str):
            if unit.query and self.header and not unit.common:
                reply = f":{unit.short} {reply}"
            return reply.encode("latin-1")
        return reply

    def _not_modelled(self, what: str) -> SimNotModelled:
        self._log("not_modelled", seq=self._seq, what=what)
        return SimNotModelled(f"the sim doesn't model {what}")

    def _actual_record(self) -> int:
        longer = round(self.record_length * 1.25)
        fits = longer <= MAX_SAMPLE_RATE * 10 * self.time_scale * (1 + 1e-9)
        return longer if fits else self.record_length

    def _available(self, call: _Call) -> str:
        call.none()
        return ",".join(self._compositions())

    def _compositions(self) -> tuple[str, ...]:
        if self.acq_mode == "SAM":
            return ("COMPOSITE_YT", "COMPOSITE_ENV")
        return ("SINGULAR_YT",)

    def _preamble_fields(self, ch: str) -> dict[str, str]:
        """The preamble of ``ch``'s waveform, keyed by the WFMOutpre headers' long
        forms, in WAVFrm?'s order (bench 2026-12-13 12:55Z)."""
        state = self.channels[ch]
        width = self.data_width
        length = self._actual_record()
        points = max(0, min(self.data_stop, length) - self.data_start + 1)
        mode = "Sample" if self.acq_mode == "SAM" else "Average"
        wfid = (
            f'"{ch.title()}, {state.coupling} coupling, {_si(state.scale, "V")}/div,'
            f' {_si(self.time_scale, "s")}/div, {length} points, {mode} mode"'
        )
        delay = self.delay_time if self.delay_mode else 0.0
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
            _nr3(10 * self.time_scale / length),
            _nr3(delay - 5 * self.time_scale),
            "0",
            '"V"',
            _nr3(state.scale / (25 if width == 1 else 6400)),
            _nr3(0.0),
            _nr3(state.offset),
            self.data_composition,
            str(length),
            str(round(state.bandwidth)),
        )
        return dict(zip((name.upper() for name in _PREAMBLE), fields))

    def _off_source(self, call: _Call) -> None:
        """A waveform query on an off channel: no reply, and the scope hangs."""
        if not self.channels[self.data_source].on:
            self._queue_event(
                NOT_ACTIVE, f"Source waveform is not active; {call.header}"
            )
            self._queue_event(*UNTERMINATED)
            raise _Hang("query on an off channel")

    def _codes(self, ch: str) -> bytes:
        """The points DATa:STARt to DATa:STOP of ``ch`` in the record, at the data
        width (16-bit codes carry the 8-bit sample in their high byte)."""
        length = self._actual_record()
        record = self.record
        codes = record.codes.get(ch, b"") if record is not None else b""
        codes = codes.ljust(length, b"\x00")[:length]
        part = codes[self.data_start - 1 : min(self.data_stop, length)]
        if self.data_width == 1:
            return part
        wide = bytearray(2 * len(part))
        wide[0::2] = part
        return bytes(wide)

    def _learn_string(self) -> str:
        """SET?'s reply: the modelled settings, in the bench's order and short
        spellings (bench 2026-12-13 13:06Z)."""
        names = self.channel_names
        chans = self.channels
        units = [
            "*RST",
            f":ACQ:STOPA {self.stop_after}",
            f"STATE {int(self.running)}",
            f"MOD {self.acq_mode}",
            f"NUMAV {self.num_avg}",
            f":HEAD {int(self.header)}",
            f":LOC {self.lock}",
            f":ALI {int(self.alias)}",
            f":HARDC:INKS {int(self.ink_saver)}",
            f":SAV:IMAG:FILEF {self.image_format}",
            f":HOR:SCA {_nr3(self.time_scale)}",
            f"RECO {self._actual_record()}",
            f"DEL:MOD {int(self.delay_mode)}",
            f"TIM {_nr3(self.delay_time)}",
        ]
        units += [
            (":SEL:" if i == 0 else "") + f"{name} {int(chans[name].on)}"
            for i, name in enumerate(names)
        ]
        for node, value in (
            ("PRO:GAIN", lambda s: _nr3(s.gain)),
            ("BAN", lambda s: _nr3(s.bandwidth)),
            ("COUP", lambda s: s.coupling),
            ("OFFS", lambda s: _nr3(s.offset)),
            ("SCA", lambda s: _nr3(s.scale)),
        ):
            units += [f":{name}:{node} {value(chans[name])}" for name in names]
        units += [f":TRIG:A:MOD {self.trigger_mode}", f"TYP {self.trigger_type}"]
        units += [
            ("LEV:" if i == 0 else "") + f"{name} {_nr3(chans[name].trigger_level)}"
            for i, name in enumerate(names)
        ]
        units += [
            f":TRIG:A:HOLD:TIM {_nr3(self.holdoff)}",
            f":TRIG:A:EDGE:SOU {self.trigger_source}",
            f"SLO {self.slope}",
            f":DAT:ENC {self.data_encoding}",
            f"SOU {self.data_source}",
            f"STAR {self.data_start}",
            f"STOP {self.data_stop}",
            f"RESO {self.data_resolution}",
            f"COMP {self.data_composition}",
        ]
        return ";".join(units)

    # --- Handlers: common commands, status and the session -----------------------

    def _idn(self, call: _Call) -> str:
        call.none()
        return f"{MAKER},{self.model},{self.serial},{CONFIG_TOKEN} FV:{self.firmware} "

    def _esr(self, call: _Call) -> str:
        call.none()
        value, self.esr = self.esr, 0
        self._events_ready, self._events_pending = self._events_pending, []
        return str(value)

    def _rst(self, call: _Call) -> None:
        call.none()
        self._default_settings()

    def _allev(self, call: _Call) -> str:
        call.none()
        if self._events_ready:
            ready, self._events_ready = self._events_ready, []
            return ",".join(f'{code},"{text}"' for code, text in ready)
        return PENDING_EVENTS if self._events_pending else NO_EVENTS

    def _set_header(self, call: _Call) -> None:
        self.header = call.switch()

    def _header(self, call: _Call) -> str:
        call.none()
        return str(int(self.header))

    def _set_lock(self, call: _Call) -> None:
        self.lock = call.keyword("ALL", "NONe")

    def _lock(self, call: _Call) -> str:
        call.none()
        return self.lock

    def _unlock(self, call: _Call) -> None:
        call.keyword("ALL")
        self.lock = "NON"

    def _set_alias(self, call: _Call) -> None:
        self.alias = call.switch()

    def _alias(self, call: _Call) -> str:
        call.none()
        return str(int(self.alias))

    def _learn(self, call: _Call) -> str:
        call.none()
        if self.header:
            raise self._not_modelled("SET? with headers on")
        return self._learn_string()

    # --- Handlers: acquisition and trigger ---------------------------------------

    def _set_acq_state(self, call: _Call) -> None:
        self._set_running(call.switch(on="RUN", off="STOP"))

    def _acq_state(self, call: _Call) -> str:
        call.none()
        return str(int(self.running))

    def _set_stop_after(self, call: _Call) -> None:
        self.stop_after = call.keyword("RUNSTop", "SEQuence")

    def _stop_after(self, call: _Call) -> str:
        call.none()
        return self.stop_after

    def _set_acq_mode(self, call: _Call) -> None:
        self.acq_mode = call.keyword("SAMple", "AVErage")

    def _acq_mode(self, call: _Call) -> str:
        call.none()
        return self.acq_mode

    def _set_numavg(self, call: _Call) -> None:
        count = call.integer()
        if count not in AVERAGE_COUNTS:
            raise call.refuse(222, "Data out of range")
        self.num_avg = count

    def _numavg(self, call: _Call) -> str:
        call.none()
        return str(self.num_avg)

    def _numacq(self, call: _Call) -> str:
        call.none()
        return str(self.numacq)

    def _trigger_state(self, call: _Call) -> str:
        call.none()
        return self.trigger_state

    def _set_trigger_type(self, call: _Call) -> None:
        self.trigger_type = call.keyword("EDGe", "LOGic", "PULSe", "BUS", "VIDeo")

    def _trigger_type(self, call: _Call) -> str:
        call.none()
        return self.trigger_type

    def _set_trigger_mode(self, call: _Call) -> None:
        self.trigger_mode = call.keyword("AUTO", "NORMal")

    def _trigger_mode(self, call: _Call) -> str:
        call.none()
        return self.trigger_mode

    def _set_trigger_source(self, call: _Call) -> None:
        self.trigger_source = call.keyword(*self.channel_names, "LINE")

    def _trigger_source(self, call: _Call) -> str:
        call.none()
        return self.trigger_source

    def _set_slope(self, call: _Call) -> None:
        self.slope = call.keyword("RISe", "FALL")

    def _slope(self, call: _Call) -> str:
        call.none()
        return self.slope

    def _set_holdoff(self, call: _Call) -> None:
        low, high = HOLDOFF_RANGE
        self.holdoff = min(max(call.number(), low), high)

    def _holdoff(self, call: _Call) -> str:
        call.none()
        return _nr3(self.holdoff)

    def _set_level(self, call: _Call) -> None:
        self.channels[call.channel].trigger_level = call.number()

    def _level(self, call: _Call) -> str:
        call.none()
        return _nr3(self.channels[call.channel].trigger_level)

    # --- Handlers: channels and the timebase -------------------------------------

    def _set_select(self, call: _Call) -> None:
        self.channels[call.channel].on = call.switch()

    def _select(self, call: _Call) -> str:
        call.none()
        return str(int(self.channels[call.channel].on))

    def _set_scale(self, call: _Call) -> None:
        state = self.channels[call.channel]
        low, high = (v / state.gain for v in VOLTS_RANGE)
        state.scale = min(max(_truncate(call.number()), low), high)

    def _scale(self, call: _Call) -> str:
        call.none()
        return _nr3(self.channels[call.channel].scale)

    def _set_offset(self, call: _Call) -> None:
        self.channels[call.channel].offset = call.number()

    def _offset(self, call: _Call) -> str:
        call.none()
        return _nr3(self.channels[call.channel].offset)

    def _set_coupling(self, call: _Call) -> None:
        self.channels[call.channel].coupling = call.keyword("AC", "DC", "GND")

    def _coupling(self, call: _Call) -> str:
        call.none()
        return self.channels[call.channel].coupling

    def _set_gain(self, call: _Call) -> None:
        gain = call.number()
        if gain <= 0:
            raise call.refuse(222, "Data out of range")
        self.channels[call.channel].gain = gain

    def _gain(self, call: _Call) -> str:
        call.none()
        return _nr3(self.channels[call.channel].gain)

    def _probe_type(self, call: _Call) -> str:
        call.none()
        return f'"{self.channels[call.channel].probe_type}"'

    def _set_bandwidth(self, call: _Call) -> None:
        state = self.channels[call.channel]
        given = call.one().upper()
        if given in _spellings("TWEnty"):
            state.bandwidth = TWENTY_MHZ
        elif given in _spellings("FULl"):
            state.bandwidth = self.bandwidth_hz
        else:
            value = call.number()
            if value <= 0:
                raise call.refuse(222, "Data out of range")
            split = math.sqrt(TWENTY_MHZ * self.bandwidth_hz)
            state.bandwidth = TWENTY_MHZ if value < split else self.bandwidth_hz

    def _bandwidth(self, call: _Call) -> str:
        call.none()
        return _nr3(self.channels[call.channel].bandwidth)

    def _set_time_scale(self, call: _Call) -> None:
        value = call.number()
        if value <= 0:
            raise call.refuse(222, "Data out of range")
        self.time_scale = min(_TIME_STEPS, key=lambda s: abs(math.log(s / value)))

    def _time_scale(self, call: _Call) -> str:
        call.none()
        return _nr3(self.time_scale)

    def _set_delay_mode(self, call: _Call) -> None:
        self.delay_mode = call.switch()

    def _delay_mode(self, call: _Call) -> str:
        call.none()
        return str(int(self.delay_mode))

    def _set_delay_time(self, call: _Call) -> None:
        self.delay_time = call.number()

    def _delay_time(self, call: _Call) -> str:
        call.none()
        return _nr3(self.delay_time)

    def _set_record_length(self, call: _Call) -> None:
        # The learn string writes the actual length, so it is accepted back.
        nominal = {100_000: 100_000, 125_000: 100_000}
        nominal |= {1_000_000: 1_000_000, 1_250_000: 1_000_000}
        given = call.integer()
        if given not in nominal:
            raise call.refuse(222, "Data out of range")
        self.record_length = nominal[given]

    def _record_length(self, call: _Call) -> str:
        call.none()
        return str(self._actual_record())

    # --- Handlers: waveform transfer ---------------------------------------------

    def _set_source(self, call: _Call) -> None:
        self.data_source = call.keyword(*self.channel_names)

    def _source(self, call: _Call) -> str:
        call.none()
        return self.data_source

    def _set_composition(self, call: _Call) -> None:
        self.data_composition = call.keyword(
            "COMPOSITE_YT", "COMPOSITE_ENV", "SINGULAR_YT"
        )

    def _composition(self, call: _Call) -> str:
        call.none()
        return self.data_composition

    def _set_resolution(self, call: _Call) -> None:
        self.data_resolution = call.keyword("FULL", "REDUced")

    def _resolution(self, call: _Call) -> str:
        call.none()
        return self.data_resolution

    def _set_encoding(self, call: _Call) -> None:
        self.data_encoding = call.keyword("RIBinary")

    def _encoding(self, call: _Call) -> str:
        call.none()
        return self.data_encoding

    def _set_width(self, call: _Call) -> None:
        width = call.integer()
        if width not in (1, 2):
            raise call.refuse(222, "Data out of range")
        self.data_width = width

    def _width(self, call: _Call) -> str:
        call.none()
        return str(self.data_width)

    def _set_start(self, call: _Call) -> None:
        self.data_start = self._point(call)

    def _start(self, call: _Call) -> str:
        call.none()
        return str(self.data_start)

    def _set_stop(self, call: _Call) -> None:
        self.data_stop = self._point(call)

    def _stop(self, call: _Call) -> str:
        call.none()
        return str(self.data_stop)

    @staticmethod
    def _point(call: _Call) -> int:
        point = call.integer()
        if point < 1:
            raise call.refuse(222, "Data out of range")
        return point

    def _preamble(self, call: _Call, name: str | None) -> str:
        call.none()
        self._off_source(call)
        fields = self._preamble_fields(self.data_source)
        if name is not None:
            return fields[name]
        if self.header:
            raise self._not_modelled("WFMOutpre? with headers on")
        return ";".join(fields.values())

    def _wavfrm(self, call: _Call) -> bytes:
        call.none()
        self._off_source(call)
        if self.header:
            raise self._not_modelled("WAVFrm? with headers on")
        ch = self.data_source
        data = self._codes(ch)
        size = str(len(data))
        record = self.record
        self._log(
            "waveform",
            seq=self._seq,
            source=ch,
            acquisition=(
                record.id if record is not None and ch in record.channels else None
            ),
            composition=self.data_composition,
            available=self.data_composition in self._compositions(),
        )
        preamble = ";".join(self._preamble_fields(ch).values())
        return f"{preamble};#{len(size)}{size}".encode("latin-1") + data

    # --- Handlers: screen images -------------------------------------------------

    def _set_image_format(self, call: _Call) -> None:
        self.image_format = call.keyword("PNG", "BMP", "TIFf")

    def _image_format(self, call: _Call) -> str:
        call.none()
        return self.image_format

    def _set_ink_saver(self, call: _Call) -> None:
        self.ink_saver = call.switch()

    def _ink_saver(self, call: _Call) -> str:
        call.none()
        return str(int(self.ink_saver))

    def _hardcopy(self, call: _Call) -> bytes:
        call.keyword("START")
        if self.image_format != "PNG":
            raise self._not_modelled(f"HARDCopy START in {self.image_format}")
        return SCREEN_PNG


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
