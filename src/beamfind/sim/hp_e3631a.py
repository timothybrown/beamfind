"""HP's and Agilent's E3631A triple supply on a GPIB bus or a serial line, simulated from
its User's Guide alone (E3631-90002, edition 10; the pages here are its own).

None has been on the bench. Where the guide is silent the guess is the one that's harder
for a driver, unless its entry says otherwise. ``SIM_ASSUMPTIONS`` is the list of them, in
``tests/sim/assumptions/hp_e3631a.txt``.

One switch turns all three outputs on and off. N25V's volts are 0 or below, here as on the
wire. ``SimE3631A`` sits at a link of ``SimGateway``, behind a pretend adapter, and
``SimLineE3631A`` at the far end of a ``SimSerialPort``.
"""

import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from math import inf
from typing import Any

from beamfind.sim.rigol_dp800 import Origin, SimEvent, _header, _Refused
from beamfind.sim.vxi11 import SimAnswerer, SimGateway
from beamfind.transports.serial import LineSettings

IDENTITY = "HEWLETT-PACKARD,E3631A,0,2.1-5.0-1.0"
NAMES = "P6V", "P25V", "N25V"
PAIR = {"P25V": "N25V", "N25V": "P25V"}  # which can track each other
# The furthest volts and the most amps that each takes, the amps after a reset (p. 91), and
# the steps of the volts and the amps (p. 187).
RATINGS = {
    "P6V": ("6.18", "5.15", "5", "0.0005", "0.0005"),
    "P25V": ("25.75", "1.03", "1", "0.0015", "0.0001"),
    "N25V": ("-25.75", "1.03", "1", "0.0015", "0.0001"),
}
CC, CV = 1, 2  # pp. 114, 121
OFF_VOLTS, OFF_AMPS = 0.5, 0.05  # under 0.6 V and 60 mA, the wrong way round (p. 96)
LONGEST_DELAY_S = 3600  # p. 101
QUEUE = 20  # p. 103
BUFFER = 100  # characters that it takes in (p. 74)
FACTORY = 9600, 8, "none", 2  # baud, data bits, parity and stop bits (p. 72)
ERRORS = {
    -104: "Data type error",
    -108: "Parameter not allowed",
    -109: "Missing parameter",
    -113: "Undefined header",
    -114: "Header suffix out of range",
    -211: "Trigger ignored",
    -222: "Data out of range",
    -224: "Illegal parameter value",
    -350: "Queue overflow",
    -410: "Query INTERRUPTED",
    -420: "Query UNTERMINATED",
    514: "Command allowed only with RS-232",
    521: "Input buffer overflow",
    550: "Command not allowed in local",
    800: "P25V and N25V coupled by track system",
    801: "P25V and N25V coupled by trigger subsystem",
}


_OUTPUTS = {name: name for name in NAMES}
_SWITCH = {"ON": True, "1": True, "OFF": False, "0": False}
_WORDS: dict[str, dict[str, Any]] = {
    "output": _SWITCH,
    "tracking": _SWITCH,
    "selected": _OUTPUTS,
    "source": {"BUS": "BUS", "IMM": "IMM", "IMMEDIATE": "IMM"},
}


@dataclass
class State:
    """What the supply is set to, and what it keeps in a place in its memory (p. 105). New,
    it's as after a reset."""

    volts: dict[str, Decimal] = field(
        default_factory=lambda: dict.fromkeys(NAMES, Decimal(0))
    )
    amps: dict[str, Decimal] = field(
        default_factory=lambda: {name: Decimal(RATINGS[name][2]) for name in NAMES}
    )
    output: bool = False  # the one switch
    tracking: bool = False
    selected: str = "P6V"
    source: str = "BUS"
    delay: Decimal = Decimal(0)


_REGISTER = "STATus:QUEStionable:INSTrument:ISUMmary<n>:CONDition"
_NOW, _NEXT = "[:LEVel][:IMMediate][:AMPLitude]", "[:LEVel]:TRIGgered[:AMPLitude]"
# Each header with its method as a setting and as a question, and what both take first.
_COMMANDS = tuple(
    (_header(pattern), forms, first)
    for pattern, *forms, first in (
        ("*IDN", None, "_q_idn", ()),
        ("*TRG", "_s_trigger", None, ()),
        ("INITiate[:IMMediate]", "_s_initiate", None, ()),
        ("TRIGger[:SEQuence]:DELay", "_s_delay", "_q_delay", ()),
        ("TRIGger[:SEQuence]:SOURce", "_s_word", "_q_word", ("source",)),
        ("OUTPut[:STATe]", "_s_word", "_q_word", ("output",)),
        ("OUTPut:TRACk[:STATe]", "_s_track", "_q_word", ("tracking",)),
        ("INSTrument[:SELect]", "_s_word", "_q_word", ("selected",)),
        ("INSTrument:COUPle[:TRIGger]", "_s_couple", "_q_couple", ()),
        ("[SOURce:]VOLTage" + _NOW, "_s_level", "_q_level", ("volts",)),
        ("[SOURce:]CURRent" + _NOW, "_s_level", "_q_level", ("amps",)),
        ("[SOURce:]VOLTage" + _NEXT, "_s_pending", "_q_pending", ("volts",)),
        ("[SOURce:]CURRent" + _NEXT, "_s_pending", "_q_pending", ("amps",)),
        ("APPLy", None, "_q_apply", ()),
        ("MEASure[:VOLTage][:DC]", None, "_q_measured", (0,)),
        ("MEASure:CURRent[:DC]", None, "_q_measured", (1,)),
        (_REGISTER, None, "_q_regulates", ()),
        ("SYSTem:ERRor", None, "_q_error", ()),
        ("SYSTem:VERSion", None, "_q_version", ()),
        ("SYSTem:REMote", "_s_remote", None, (True,)),
        ("SYSTem:LOCal", "_s_remote", None, (False,)),
    )
)
_BARE = {"_s_trigger", "_s_initiate", "_s_remote"}  # settings that take nothing more
_NAMED = {"_q_apply", "_q_measured"}  # questions that may name an output


def _nr3(value: Decimal | float) -> str:
    return f"{float(value) + 0:+.8E}"  # never -0


class SimE3631A:
    """One supply at the end of a GPIB link. ``ohms`` is the load of each output, and
    ``unregulated`` what the register of one that isn't regulated says, 0 or 3.

    A person at the panel is ``knob``, ``output_key``, ``track_key``, ``store``, ``recall``
    and ``local``. ``other`` is another program on the same bus.

    Two of the things that the guide leaves open have a setting:

    - ``rounds``: whether a setting reads back in the supply's own steps.
    - ``wakes_stored``: whether the levels for a trigger count as stored after a power-on,
      at 0 V and the amps of a reset, though nobody stored any.
    """

    by_bus = True  # so any message puts it in remote
    talks = False  # whether it answers questions in local

    def __init__(
        self,
        *,
        identity: str = IDENTITY,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lock = threading.RLock()
        self.clock = clock
        self.identity = identity
        self.ohms = dict.fromkeys(NAMES, inf)
        self.unregulated: dict[str, int] = {}
        self.rounds = self.wakes_stored = True
        self.reply_delay_s = 0.05  # p. 187, and twice that for a measurement
        self.gone = False
        self.connection = 0  # one more at each power-on
        self.errors: list[int] = []
        self.places = {place: State() for place in (1, 2, 3)}  # as delivered (p. 58)
        self._log: list[SimEvent] = []
        self._origin: Origin = "power"
        self._when = clock()
        self._replies: deque[tuple[float, bytes]] = deque()
        self._message = b""
        self._wake()

    def _wake(self) -> None:
        """How it is after a power-on: off, 0 V, not tracking (pp. 60, 104, 105)."""
        self._now = State()
        kept = State()
        self.pending = {"volts": kept.volts, "amps": kept.amps}
        if not self.wakes_stored:
            self.pending = {"volts": {}, "amps": {}}
        self.coupled: tuple[str, ...] = ()
        self.armed = self.remote = False
        self._moves: tuple[str, ...] = ()  # the outputs that the next trigger is for
        # Each trigger that waits: when it acts, and the levels that it sets.
        self._waiting: list[tuple[float, list[tuple[str, str, Decimal]]]] = []
        self.errors.clear()
        self._replies.clear()
        self._message = b""

    # What tests read

    @property
    def now(self) -> State:
        with self._acting("supply"):
            return self._now

    @property
    def log(self) -> list[SimEvent]:
        with self._acting("supply"):
            return self._log

    def measured(self, name: str) -> tuple[float, float, int]:
        """The volts and amps at one output's terminals, and how it regulates."""
        with self._acting("supply"):
            return self._measured(name)

    def _measured(self, name: str) -> tuple[float, float, int]:
        ohms, sign = self.ohms[name], -1 if name == "N25V" else 1
        if not self._now.output:
            volts = min(OFF_VOLTS, OFF_AMPS * ohms)
            return -sign * volts, -volts / ohms if ohms else -OFF_AMPS, 0
        volts, amps = abs(float(self._now.volts[name])), float(self._now.amps[name])
        wanted = volts / ohms if ohms else (inf if volts else 0.0)
        mode = CC if wanted > amps else CV
        if mode == CC:
            volts, wanted = amps * ohms, amps
        return sign * volts, wanted, self.unregulated.get(name, mode)

    # Who acts

    @contextmanager
    def _acting(self, origin: Origin) -> Iterator[None]:
        """A trigger that's due acts first, by itself and at its own time."""
        with self._lock:
            while self._waiting and self._waiting[0][0] <= self.clock():
                self._origin = "supply"
                self._when, levels = self._waiting.pop(0)
                for level in levels:
                    self._set_level(*level)
            self._origin, self._when = origin, self.clock()
            yield

    def _event(self, kind: str, detail: str = "") -> None:
        self._log.append(SimEvent(self._when, self._origin, kind, detail))

    def _set(self, setting: str, value: Any, name: str | None = None) -> None:
        held = vars(self._now) if name is None else getattr(self._now, setting)
        old = held[name or setting]
        if old != value:
            held[name or setting] = value
            who = self._when, self._origin, "change", setting, name
            self._log.append(SimEvent(*who, old, value))

    def _set_level(self, setting: str, name: str, value: Decimal) -> None:
        self._set(setting, value, name)
        if setting == "volts" and self._now.tracking and name in PAIR:
            self._set(setting, -value, PAIR[name])

    # The panel, whose keys work once Local was pressed (p. 14)

    def local(self) -> None:
        with self._acting("panel"):
            self.remote = False

    @contextmanager
    def _at_panel(self) -> Iterator[None]:
        with self._acting("panel"):
            self.remote = False
            yield

    def knob(self, name: str, **levels: Any) -> None:
        """Somebody selects an output and turns its ``volts`` or ``amps``."""
        with self._at_panel():
            self._set("selected", name)
            for setting, value in levels.items():
                self._set_level(setting, name, self._level(setting, str(value)))

    def output_key(self) -> None:
        """Output On/Off, which goes to the other state each time (p. 60)."""
        with self._at_panel():
            self._set("output", not self._now.output)

    def track_key(self) -> None:
        with self._at_panel():
            self._track(not self._now.tracking)

    def store(self, place: int) -> None:
        assert place in self.places
        with self._at_panel():
            self.places[place] = deepcopy(self._now)

    def recall(self, place: int) -> None:
        """Tracking comes back too, and ends a coupling that it can't be on with."""
        with self._at_panel():
            kept = deepcopy(self.places[place])
            if kept.tracking and set(PAIR) <= set(self.coupled):
                self.coupled = ()
            for setting, value in vars(kept).items():
                if isinstance(value, dict):
                    for name, level in value.items():
                        self._set(setting, level, name)
                else:
                    self._set(setting, value)

    def power_cycle(self) -> None:
        with self._acting("power"):
            self.connection += 1
            self._wake()
            self._event("power")

    def other(self, text: str) -> None:
        """A setting from another program. The log has what it does as the panel's, since
        it isn't the server's."""
        with self._acting("panel"):
            self._command(text)

    # The link

    def hear(self, data: bytes, end: bool) -> int:
        with self._acting("server"):
            if self.gone:
                return 15
            self._message += data
            if end:
                text, self._message = self._message.decode("latin-1"), b""
                self._command(text.removesuffix("\n").removesuffix("\r"))
        return 0

    def say(self, size: int, wait_s: float) -> tuple[float, bytes, bool] | None:
        with self._acting("server"):
            if self.gone or not self._replies:
                if not self.gone:
                    self._queue(-420)
                return None
            ready, data = self._replies.popleft()
            if (delay := max(0.0, ready - self.clock())) > wait_s:
                self._replies.appendleft((ready, data))
                return None
            if len(data) > size:
                self._replies.appendleft((ready, data[size:]))
            return delay, data[:size], len(data) <= size

    def _queue(self, code: int) -> None:
        if len(self.errors) < QUEUE:
            self.errors.append(code)
        else:
            self.errors[-1] = -350

    def _command(self, text: str) -> None:
        header, _, rest = text.upper().removeprefix(":").partition(" ")
        query = header.endswith("?")
        self.remote = self.remote or self.by_bus
        self._event("query" if query else "write", text)
        try:
            reply = self._run(header.removesuffix("?"), query, rest.strip())
        except _Refused as refused:
            self._queue(refused.args[0])
            self._event("refused", str(refused.args[0]))
        else:
            if reply is not None:
                self._answer(reply, 2 if header.startswith("MEAS") else 1)

    def _answer(self, reply: str, slow: int) -> None:
        """One that nobody read stays, and comes before the new one (pp. 128, 142)."""
        if self._replies:
            self._queue(-410)
        ready = self.clock() + self.reply_delay_s * slow
        self._replies.append((ready, f"{reply}\n".encode("latin-1")))

    def _run(self, header: str, query: bool, rest: str) -> str | None:
        for pattern, forms, first in _COMMANDS:
            if (found := pattern.fullmatch(header)) and (name := forms[query]):
                heard = self.remote or (query and self.talks)
                if not heard and first != (True,):  # all but SYST:REM
                    break
                takes = name in _NAMED if query else name not in _BARE
                if rest and not takes:
                    raise _Refused(-108)
                if takes and not rest and not query:
                    raise _Refused(-109)
                more = [*found.groups(), *([rest] if rest else [])]
                return getattr(self, name)(*first, *more)
        raise _Refused(-113 if self.remote else 550)

    # Sets

    def _level(self, setting: str, text: str) -> Decimal:
        """A number for the selected output, in its steps. N25V takes 0 and below (p. 91)."""
        volts, amps, _, *steps = map(Decimal, RATINGS[self._now.selected])
        top, step = (volts, steps[0]) if setting == "volts" else (amps, steps[1])
        value = self._number(text)
        if not min(top, 0) <= value <= max(top, 0):
            raise _Refused(-222)
        if self.rounds:
            whole = min((abs(value) / step).quantize(Decimal(1)), abs(top) // step)
            value = (whole * step).copy_sign(top)
        return value + 0  # never -0

    def _number(self, text: str) -> Decimal:
        try:
            value = Decimal(text)
        except InvalidOperation:
            raise _Refused(-104) from None
        if not value.is_finite():
            raise _Refused(-104)
        return value

    def _one_of(self, choices: dict[str, Any], text: str) -> Any:
        if text not in choices:
            raise _Refused(-224)
        return choices[text]

    def _s_word(self, setting: str, text: str) -> None:
        self._set(setting, self._one_of(_WORDS[setting], text))

    def _s_track(self, setting: str, text: str) -> None:
        self._track(self._one_of(_WORDS[setting], text))

    def _track(self, on: bool) -> None:
        """N25V first takes the volts of P25V (p. 96)."""
        if on and set(PAIR) <= set(self.coupled):
            raise _Refused(801)
        self._set("tracking", on)
        if on:
            self._set("volts", -self._now.volts["P25V"], "N25V")

    def _s_couple(self, text: str) -> None:
        listed = text.replace(" ", "").split(",")
        named = set({"ALL": NAMES, "NONE": ()}.get(text, listed))
        if not named <= set(NAMES):
            raise _Refused(-224)
        if self._now.tracking and set(PAIR) <= named:
            raise _Refused(800)
        self.coupled = tuple(name for name in NAMES if name in named)

    def _s_level(self, setting: str, text: str) -> None:
        self._set_level(setting, self._now.selected, self._level(setting, text))

    def _s_pending(self, setting: str, text: str) -> None:
        self.pending[setting][self._now.selected] = self._level(setting, text)

    def _s_delay(self, text: str) -> None:
        value = self._number(text)
        if not 0 <= value <= LONGEST_DELAY_S:
            raise _Refused(-222)
        self._set("delay", value)

    def _s_initiate(self) -> None:
        """At once with IMM, whatever the delay, or ready for ``*TRG`` (p. 101)."""
        chosen = self._now.selected
        self._moves = self.coupled if chosen in self.coupled else (chosen,)
        self.armed = self._now.source == "BUS"
        if not self.armed:
            self._trigger(0)

    def _s_trigger(self) -> None:
        if not self.armed or self._now.source != "BUS":
            raise _Refused(-211)
        self.armed = False
        self._trigger(float(self._now.delay))

    def _trigger(self, delay_s: float) -> None:
        """It takes the levels that are stored now, and leaves the others that wait."""
        taken = [
            (setting, name, levels[name])
            for name in self._moves
            for setting, levels in self.pending.items()
            if name in levels
        ]
        self._waiting.append((self.clock() + delay_s, taken))
        self._waiting.sort(key=lambda each: each[0])

    def _s_remote(self, on: bool) -> None:
        if self.by_bus:
            raise _Refused(514)
        self.remote = on

    # Queries

    def _q_idn(self) -> str:
        return self.identity

    def _q_delay(self) -> str:
        return _nr3(self._now.delay)

    def _q_word(self, setting: str) -> str:
        held = getattr(self._now, setting)
        return str(int(held)) if isinstance(held, bool) else held

    def _q_couple(self) -> str:
        whole = {(): "NONE", NAMES: "ALL"}
        return whole.get(self.coupled, ",".join(self.coupled))

    def _q_level(self, setting: str) -> str:
        return _nr3(getattr(self._now, setting)[self._now.selected])

    def _q_pending(self, setting: str) -> str:
        """The level that's stored, or the present one if none is (pp. 97, 98)."""
        now = getattr(self._now, setting)
        return _nr3((now | self.pending[setting])[self._now.selected])

    def _q_apply(self, text: str | None = None) -> str:
        name = self._one_of(_OUTPUTS, text or self._now.selected)
        return f'"{self._now.volts[name]:.6f},{self._now.amps[name]:.6f}"'

    def _q_measured(self, which: int, text: str | None = None) -> str:
        name = self._one_of(_OUTPUTS, text or self._now.selected)
        step = float(RATINGS[name][3 + which])  # the same as for setting (p. 187)
        return _nr3(round(self._measured(name)[which] / step) * step)

    def _q_regulates(self, number: str) -> str:
        if number not in ("1", "2", "3"):
            raise _Refused(-114)
        return f"{self._measured(NAMES[int(number) - 1])[2]:+d}"

    def _q_error(self) -> str:
        code = self.errors.pop(0) if self.errors else 0
        return f'{code:+d},"{ERRORS.get(code, "No error")}"'

    def _q_version(self) -> str:
        return "1995.0"


def _line(settings: LineSettings) -> tuple[int, int, str, int]:
    return settings.baud, settings.data_bits, settings.parity, settings.stop_bits


class SimLineE3631A(SimE3631A):
    """The same on RS-232. It takes nothing but ``SYST:REM`` until it's in remote, and sends
    a character only while the computer's DTR is up. ``computer_ready`` moves that line,
    which an opening of the port raises.

    ``talks`` is the other side: in local it answers questions, and takes no setting.

    ``held`` is how many characters it still takes in while it answers, up to 10 (p. 74)."""

    by_bus = False

    def __init__(
        self,
        *,
        identity: str = IDENTITY,
        clock: Callable[[], float] = time.monotonic,
        line_settings: LineSettings | None = None,
    ) -> None:
        # As set at its panel, or as delivered. The stop bits are always two (p. 72).
        self.line = (*_line(line_settings)[:3], 2) if line_settings else FACTORY
        self.held = 0
        self._up = False
        self._going = b""  # the answer that's on its way out
        self._next_at = 0.0  # when its next character goes
        self._sent: list[tuple[float, int]] = []  # each character with its time
        super().__init__(identity=identity, clock=clock)

    def _wake(self) -> None:
        super()._wake()
        self._going = b""

    def port_opened(self, now: float) -> None:
        self.computer_ready(True)

    def computer_ready(self, up: bool) -> None:
        with self._acting("server"):
            self._move(self.clock())
            self._up = up
            self._next_at = max(self._next_at, self.clock())

    def line_settings_match(self, settings: LineSettings) -> bool:
        return _line(settings) == self.line

    def output(self, now: float, settings: LineSettings) -> bytes:
        with self._acting("server"):
            self._move(now)
            out = bytes(character for at, character in self._sent if at <= now)
            self._sent = [each for each in self._sent if each[0] > now]
            return out if self.line_settings_match(settings) else b""

    def receive_bytes(self, data: bytes, now: float) -> None:
        with self._acting("server"):
            self._move(now)
            for part in data.splitlines(keepends=True):
                room = (self.held if self._going else BUFFER) - len(self._message)
                self._message += part[: max(0, room)]
                if len(part) > room:
                    self._queue(521)
                self._move(now)

    def _move(self, now: float) -> None:
        """Send what's due by now, and take the next message once the answer is out."""
        while True:
            while self._going and self._up and self._next_at <= now:
                self._sent.append((self._next_at, self._going[0]))
                self._going = self._going[1:]
                self._next_at += 11 / self.line[0]  # p. 72
            if self._going or b"\n" not in self._message:
                return
            line, _, self._message = self._message.partition(b"\n")
            self._command(line.decode("latin-1").removesuffix("\r"))

    def _answer(self, reply: str, slow: int) -> None:
        self._going = f"{reply}\r\n".encode("latin-1")
        self._next_at = self.clock() + self.reply_delay_s * slow


def sim_adapter(
    link: str,
    serial: str,
    *,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> SimGateway:
    """An adapter with this serial number, and the supply at ``link``."""
    says = SimAnswerer({b"*IDN?\n": f"ACME,GPIB adapter,{serial},1.0\n".encode()})
    devices = {"inst0": says, link: SimE3631A(clock=clock)}
    return SimGateway(devices, clock=clock, sleep=sleep)
