"""The Tektronix DMM4020 meter, simulated, and the Fluke 8808A and Fluke 45 it shares
a command set with.

``SimDMM4020`` is the meter the meter tests run against, over RS-232 through
``SimSerialPort`` (``beamfind.sim.serial_port``). Its fidelity is a safety property, so
it follows the bench where the bench has spoken (the DMM4020 runs of 2026-12-13) and the
DMM4020 Users Manual (077-0364-02) elsewhere; page numbers below are that manual's,
whose chapter 4 and appendix A match the Fluke 8808A Users Manual's page for page, and
"F45" pages are the Fluke 45 Users Manual's. ``SIM_ASSUMPTIONS`` is its list of guesses
and bench facts, in ``tests/sim/assumptions/fluke45.txt``: each says whether the bench
has settled it. Where it has to guess, it guesses the stricter way: it never accepts
what the meter might refuse. Its tables and timings are in
``beamfind.sim._fluke45_tables``.

``model`` picks the meter: a DMM4020, an 8808A (the same meter under Fluke's name) or
a Fluke 45, which has its own manual's tables.

What it models:
- **The link:** bytes arrive through ``receive_bytes`` and leave through ``output``,
  at the times the port gives. A line ends at CR, LF or CR LF, and a partial line
  waits, however long, for later bytes to complete it. Lines queue and run in order,
  case ignored. Each is answered with its reply, then a prompt line: ``=>``, ``?>``
  (a command error, ``*ESR?`` bit 5) or ``!>`` (an execution error, bit 4). With echo
  on, every byte comes back as it arrives, Ctrl-C included. A command that takes time (a reading, a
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
                if self.state.echo and (byte == CTRL_C or not self.state.menu):
                    self._send(now, bytes([byte]))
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
            self._answer([], EXECUTION_ERROR, t, fault)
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
        self._answer(replies, prompt, t, line.fault)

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
