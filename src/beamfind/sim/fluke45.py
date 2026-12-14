"""The Tektronix DMM4020 meter, simulated, and the Fluke 8808A and Fluke 45 it shares
a command set with.

``SimDMM4020`` is the meter the meter tests run against, over RS-232 through
``SimSerialPort`` (``beamfind.sim.serial_port``). Its fidelity is a safety property,
so it follows the bench where the bench has spoken (the DMM4020 runs of 2026-12-13)
and the DMM4020 Users Manual (077-0364-02) elsewhere; page numbers below are that
manual's, whose chapter 4 and appendix A match the Fluke 8808A Users Manual's page
for page. Its guesses are in ``SIM_ASSUMPTIONS``, each saying whether the bench has
settled it. Where it has to guess, it guesses the stricter way: it never accepts what
the meter might refuse.

``model`` picks the identity it answers with: a DMM4020, an 8808A or a Fluke 45.

What it models:
- **The link:** bytes arrive through ``receive_bytes`` and leave through ``output``,
  at the times the port gives. A line ends at CR, LF or CR LF, and a partial line
  waits, however long, for later bytes to complete it. Lines queue and run in order,
  case ignored. Each is answered with its reply, then a prompt line: ``=>``, ``?>``
  (a command error, ``*ESR?`` bit 5) or ``!>`` (an execution error, bit 4). With echo
  on, the line itself comes back first.
- **Ctrl-C** (0x03) answers ``=>`` at once, clears a partial line and drops queued
  lines.
- **Joined commands:** ``;`` runs each command in turn, and their replies come back
  on one line, joined by ``;``. After an error the rest of the line is dropped. When
  more than two queries run before any error, the line replies ``0`` and sets bit 2.
- **Status:** ``*ESR?`` (read and clear), ``*ESE``, ``*SRE``, ``*STB?``, ``*CLS``,
  ``*OPC`` and ``*OPC?``. Bit 7 is set in a new sim, as at power-up.
- **State** (``state``, a ``MeterState``): the primary and secondary functions with
  the secondary pairing rules, the range code and autorange, the rate, trigger type,
  format, modifiers and their values, the print rate, the wire mode, echo, the line
  settings, the serial and the status registers. A primary function command turns
  the secondary off and clears the modifiers. Continuity and diode run at a fixed
  range and rate F.

Not built yet: readings (``VAL?``, ``MEAS?`` and their timing), ``*TRG``, ``*RST``,
``REMS`` and ``LOCS``, the front panel, the current jacks, ``SAVE`` and ``CALL``,
power cycles, the ``PRINT`` stream (``PRINT`` records its rate) and the Fluke 45's
own tables, so a model ``"45"`` differs from a DMM4020 only in its identity. Those
commands answer ``?>``, as unrecognised. Until readings are built, autorange reports
range 1, the value ``REL`` and the MIN MAX modifiers start from is 0, and a reading
is always ready (``*STB?`` bit 4).

Test hooks:
- ``next_line("ignore")`` drops the next complete line unrun, with no answer, as an
  open panel menu does; ``next_line("garble")`` runs it and answers with bytes that
  aren't a reply (no prompt). Calls queue, one per line.
- ``mute(True)`` cuts the link: until ``mute(False)``, nothing crosses either way,
  Ctrl-C included. What was already sent still arrives.
- ``gone`` unplugs the cable (the port raises ENODEV); the meter keeps its state.
- Setting ``serial`` puts another meter of the same model on the cable: bit 7 is set,
  as at its power-up, and the first meter's partial line goes with it.

The log (``log``) holds a ``SimEvent`` for each line received, each prompt sent,
each Ctrl-C and each change to ``state``, field by field, with its origin: the
``server`` (the link), the ``panel``, the ``power`` or the current ``lead``.
"""

import bisect
import itertools
import math
import re
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from beamfind.sim._fluke45_tables import (
    AUDIO_DB_REFS,
    BENCH_LINE_SETTINGS,
    CME,
    COMP,
    DB,
    DB_REFS,
    DBPOWER,
    DDE,
    ESB,
    EXE,
    FIXED_RANGE,
    FIXES_RANGE,
    FORMATS,
    HOLD,
    HOLD_THRESHOLDS,
    IDENTITIES,
    MAV,
    MAX,
    MIN,
    MINMAX,
    MSS,
    OPC,
    PAIRS,
    PON,
    PRIMARIES,
    PRINT_RATES,
    QYE,
    RANGES,
    RATES,
    REGISTER,
    REL,
    SERIAL,
    TRIGGERS,
    VOLTS,
    Model,
)
from beamfind.transports.serial import LineSettings

Origin = Literal["server", "panel", "power", "lead"]
NextLine = Literal["ignore", "garble"]

READY, COMMAND_ERROR, EXECUTION_ERROR = "=>", "?>", "!>"
CTRL_C, CR, LF = 0x03, 0x0D, 0x0A
END = b"\r\n"
MAX_LINE_BYTES = 120  # the longest line the bench sent, which ran (run 1)
MAX_QUERIES = 2  # the most queries one line answers (run 1; the limit is a guess)
GARBLED = b"?#!" + END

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
        "Ctrl-C: the byte 0x03 answers => at once. It clears a partial line and"
        " drops the lines queued behind it: a *TRG sent while a MEAS? waited never"
        " answered. *IDN? answered as usual after it, and Ctrl-C then CR LF gives"
        " two prompts. Settled on the bench (2026-12-13 run 1)."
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
        " still takes effect, as a query before one still answers. Not yet settled on"
        " the bench."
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
        "Other identities: an 8808A answers FLUKE, 8808A, <serial>, 2.5 D2.0, its"
        " manual's form (p. 4-6) with the DMM4020's firmware, and a Fluke 45 answers"
        " FLUKE, 45, <serial>, 1.0 D1.0, its manual's example. Neither model has"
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
        " the same function (p. 3-6), and otherwise the secondary function's top"
        " range. A VAC secondary read 5 and a FREQ secondary 4 just after selection"
        " (2026-12-13 run 1). An ADC secondary read 6 on 2026-12-09, but 5 in run 3"
        " with the lead in the 10 A jack, where autorange picks the 2 A range; the"
        " sim's current secondaries take their top range whatever the jack. Whether"
        " a secondary later moves off its starting range is untried. Not yet settled"
        " on the bench."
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
        " exist. Not yet settled on the bench."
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
        " guess). RANGE fixes the range (RANGE 1, then AUTO? read 0 in run 3), FIXED"
        " keeps the present one, and AUTO autoranges again. While REL or MIN MAX is"
        " on, AUTO is refused (p. 4-21), and so is RANGE (a guess). RATE takes S, M"
        " or F in either case (p. 4-22), TRIGGER 1 to 5 (p. 4-24), FORMAT 1 or 2"
        " (p. 4-25) and PRINT the print rates of p. 4-5. Not yet settled on the"
        " bench."
    ),
    (
        "Wire mode: WIRE2 and WIRE4 work in ohms, and FUNC1? reads OHMS in either,"
        " so the wire mode can't be read back (2026-12-13 run 3). The sim refuses"
        " them outside ohms (p. 4-18) and starts in 2-wire. Not yet settled on the"
        " bench."
    ),
    (
        "Modifiers: the commands and their MOD? bits follow the manual (pp. 4-19 to"
        " 4-21 and 4-24). REL, RELSET, MIN, MAX, MNMX and their set forms fix the"
        " range in use. dB and dB power need a volts function, and dB power a"
        " reference of 2, 4, 8 or 16 ohms. DBCLR also clears dB power, REL and MIN"
        " MAX. COMP turns Touch Hold on, and COMPCLR turns both off. HOLDTHRESH takes"
        " 1 to 4 and DBREF 1 to 21. The sim's own guesses: MIN, MAX and MNMX are one"
        " modifier, which MOD? shows as 1, 2 or 3, and a value set beyond the"
        " function's top range is refused. The bench read only MOD? 0, HOLDTHRESH? 1"
        " and DBREF? 1. Not yet settled on the bench."
    ),
    (
        "RELCLR and MMCLR: they restore autorange, as does anything else that clears"
        " REL or MIN MAX (DBCLR, a function change), where the manual says they"
        " return to the ranging mode set before (pp. 4-20, 4-21): the stricter guess."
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
        " 4-24), and the limits start at 0 (p. 3-25). Not yet settled on the bench."
    ),
    (
        "Echo: with echo on, the sim repeats each complete line as received, ended"
        " with CR LF, before its reply. A Ctrl-C isn't repeated, nor is a line the"
        " meter drops. The bench has run with echo off only, when the meter sent"
        " prompts and repeated nothing. Not yet settled on the bench."
    ),
    (
        "Line settings: no byte crosses in either direction unless the port's baud,"
        " data bits, parity, stop bits and flow control match the meter's. Real"
        " mismatched settings garble bytes rather than lose them; the transport finds"
        " no answer to its Ctrl-C either way. Not yet settled on the bench."
    ),
]


@dataclass
class MeterState:
    """Everything the meter holds that a command, the panel or the power changes."""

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
    esr: int = PON
    ese: int = 0
    sre: int = 0


@dataclass(frozen=True)
class SimEvent:
    """One event, at ``t`` on the sim's clock.

    ``kind`` is ``"line"`` (a command line received: ``text``, and ``fault`` if a
    ``next_line`` hook took it), ``"prompt"`` (``prompt``, and the ``reply`` before
    it or None), ``"garbled"`` (``data``, sent instead of a prompt), ``"clear"`` (a
    Ctrl-C: the ``partial`` line cleared and the queued lines ``dropped``) or
    ``"set"`` (a change to one ``MeterState`` field: ``field``, ``old``, ``new``).
    """

    t: float
    origin: Origin
    kind: str
    detail: dict[str, Any]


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
        self.gone = False
        self.log: list[SimEvent] = []
        self.state = MeterState(
            serial=serial,
            echo=echo,
            line_settings=line_settings or BENCH_LINE_SETTINGS,
        )
        self._clock = clock
        self._lock = threading.RLock()
        self._partial = bytearray()  # the line coming in
        self._after_cr = False  # the last byte ended a line with CR
        self._queue: deque[tuple[float, bytes]] = deque()  # (arrived, line)
        # A command that takes time keeps the meter busy; none is modelled yet.
        self._busy_until = -math.inf
        self._sent: list[tuple[float, int, bytes]] = []  # (due, order, bytes)
        self._order = itertools.count()
        self._next_lines: deque[NextLine] = deque()
        self._muted = False
        self._queries: dict[str, Callable[[float], str]] = self._query_table()
        self._actions: dict[str, Callable[[float], None]] = self._action_table()
        self._settings: dict[str, Callable[[str, float], None]] = self._setting_table()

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
                    self._queue.append((now, bytes(self._partial)))
                    self._partial.clear()
                else:
                    self._after_cr = False
                    if len(self._partial) <= MAX_LINE_BYTES:  # past it, too long
                        self._partial.append(byte)
            self._advance(now)

    def output(self, now: float) -> bytes:
        with self._lock:
            self._advance(now)
            due = bisect.bisect_right(self._sent, (now, math.inf, b""))
            data = b"".join(chunk for _, _, chunk in self._sent[:due])
            del self._sent[:due]
            return data

    def line_settings_match(self, settings: LineSettings) -> bool:
        mine = self.state.line_settings
        return (
            settings.baud,
            settings.data_bits,
            settings.parity,
            settings.stop_bits,
            settings.flow_control,
        ) == (
            mine.baud,
            mine.data_bits,
            mine.parity,
            mine.stop_bits,
            mine.flow_control,
        )

    # --- Test hooks -----------------------------------------------------------------

    def next_line(self, action: NextLine) -> None:
        """The next complete line is dropped (``"ignore"``) or answered with bytes
        that aren't a reply (``"garble"``)."""
        if action not in ("ignore", "garble"):
            raise ValueError(f"next_line takes 'ignore' or 'garble', not {action!r}")
        with self._lock:
            self._next_lines.append(action)

    def mute(self, on: bool) -> None:
        """Cut the link (True) or restore it (False)."""
        with self._lock:
            if on and not self._muted:
                now = self._clock()
                self._advance(now)
                # What was still to come is lost; what was sent arrives.
                self._sent = [item for item in self._sent if item[0] <= now]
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
            self._set("serial", value, now, "power")
            self._set("esr", self.state.esr | PON, now, "power")

    # --- Running lines --------------------------------------------------------------

    def _advance(self, now: float) -> None:
        """Run the queued lines whose turn has come by ``now``."""
        while self._queue:
            arrived, line = self._queue[0]
            start = max(arrived, self._busy_until)
            if start > now:
                return
            self._queue.popleft()
            self._run_line(line, start)

    def _ctrl_c(self, now: float) -> None:
        self._advance(now)  # lines completed before it run first
        dropped = [_shown(line) for _, line in self._queue]
        self._log(
            now, "server", "clear", partial=_shown(self._partial), dropped=dropped
        )
        self._queue.clear()
        self._partial.clear()
        self._after_cr = False
        self._log(now, "server", "prompt", prompt=READY, reply=None)
        self._send(now, READY.encode("ascii") + END)

    def _run_line(self, line: bytes, t: float) -> None:
        fault = self._next_lines.popleft() if self._next_lines else None
        detail: dict[str, Any] = {"text": _shown(line)}
        if fault is not None:
            detail["fault"] = fault
        self._log(t, "server", "line", **detail)
        if fault == "ignore":
            return
        if len(line) > MAX_LINE_BYTES:
            self._set("esr", self.state.esr | DDE, t)
            self._answer(line, [], EXECUTION_ERROR, t, fault)
            return
        commands = [part.strip() for part in line.decode("latin-1").split(";")]
        replies: list[str] = []
        prompt = READY
        for command in commands:
            try:
                reply = self._run_command(command, t)
            except _Refused as refused:
                self._set("esr", self.state.esr | refused.bit, t)
                prompt = refused.prompt
                break
            if reply is not None:
                replies.append(reply)
        if len(replies) > MAX_QUERIES:  # the queries that ran, up to any error
            replies = ["0"]
            self._set("esr", self.state.esr | QYE, t)
        self._answer(line, replies, prompt, t, fault)

    def _run_command(self, command: str, t: float) -> str | None:
        """Run one command; its reply, or None. Raises _Refused."""
        if not command:
            return None
        header, _, args = command.partition(" ")
        header = header.upper()
        args = args.strip().upper()
        if header in self._settings:
            self._settings[header](args, t)
            return None
        if header not in self._queries and header not in self._actions:
            raise _command_error()
        if args:
            raise _command_error()
        if header in self._queries:
            return self._queries[header](t)
        self._actions[header](t)
        return None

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
        """Send ``data`` at ``due``; on a cut link or an unplugged cable it's lost."""
        if self._muted or self.gone:
            return
        bisect.insort(self._sent, (due, next(self._order), data))

    def _log(self, t: float, origin: Origin, kind: str, **detail: Any) -> None:
        self.log.append(SimEvent(t, origin, kind, detail))

    def _set(self, field: str, value: Any, t: float, origin: Origin = "server") -> None:
        """Change one field of the state, logging the change."""
        old = getattr(self.state, field)
        if old == value:
            return
        setattr(self.state, field, value)
        self._log(t, origin, "set", field=field, old=old, new=value)

    # --- The command table ----------------------------------------------------------

    def _query_table(self) -> dict[str, Callable[[float], str]]:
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
        }

    def _action_table(self) -> dict[str, Callable[[float], None]]:
        actions: dict[str, Callable[[float], None]] = {
            "*CLS": lambda t: self._set("esr", 0, t),
            "*OPC": lambda t: self._set("esr", self.state.esr | OPC, t),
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
            "COMP": lambda t: self._enter(COMP | HOLD, t),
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
                "hold_threshold", _whole(args, HOLD_THRESHOLDS), t
            ),
            "DBREF": lambda args, t: self._set("db_ref", _whole(args, DB_REFS), t),
            "RELSET": self._rel_set,
            "MINSET": lambda args, t: self._min_max_set(MIN, args, t),
            "MAXSET": lambda args, t: self._min_max_set(MAX, args, t),
            "MNMXSET": lambda args, t: self._min_max_set(MINMAX, args, t),
            "COMPHI": lambda args, t: self._set("compare_hi", _real(args), t),
            "COMPLO": lambda args, t: self._set("compare_lo", _real(args), t),
        }

    # --- Queries --------------------------------------------------------------------

    def _identity(self) -> str:
        maker, model, firmware = IDENTITIES[self.model]
        return f"{maker}, {model}, {self.state.serial}, {firmware}"

    def _read_esr(self, t: float) -> str:
        value = self.state.esr
        self._set("esr", 0, t)
        return str(value)

    def _status_byte(self, t: float) -> int:
        state = self.state
        byte = MAV if self._reading_ready(t) else 0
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
        if self.state.function in FIXED_RANGE:
            return 1
        if self.state.autorange:
            return self._autorange_code(t)
        return self.state.range_code

    def _secondary_range(self, t: float) -> int:
        secondary = self._secondary()
        if secondary == self.state.function:
            return self._primary_range(t)
        return len(RANGES[secondary])

    def _compare(self, t: float) -> str:
        if not self.state.modifiers & COMP:
            raise _execution_error()
        return "-"  # no reading has completed

    # Until readings are built: what autorange picks, the reading REL and MIN MAX
    # start from, and whether a reading is ready.

    def _autorange_code(self, t: float) -> int:
        return 1

    def _present_value(self, t: float) -> float:
        return 0.0

    def _reading_ready(self, t: float) -> bool:
        return True

    # --- Functions and ranges -------------------------------------------------------

    def _primary(self, function: str, t: float) -> None:
        state = self.state
        self._set("function", function, t)
        self._set("secondary", None, t)
        self._leave(state.modifiers, t)
        codes = RANGES.get(function)
        if codes is not None and state.range_code > len(codes):
            self._set("range_code", len(codes), t)

    def _pair(self, function: str, t: float) -> None:
        if self.state.function not in PAIRS[function]:
            raise _execution_error()
        self._set("secondary", function, t)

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
            self._set("range_code", self._autorange_code(t), t)
            self._set("autorange", False, t)

    def _range(self, args: str, t: float) -> None:
        self._not_fixed_range()
        if self.state.modifiers & FIXES_RANGE:
            raise _execution_error()
        codes = range(1, len(RANGES[self.state.function]) + 1)
        self._set("range_code", _whole(args, codes), t)
        self._set("autorange", False, t)

    def _rate(self, args: str, t: float) -> None:
        if args not in RATES:
            raise _execution_error()
        self._not_fixed_range()
        self._set("rate", args, t)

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
        if abs(value) > RANGES[self.state.function][-1]:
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


def _whole(args: str, allowed: range | frozenset[int]) -> int:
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
