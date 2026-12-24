"""Rigol DP800 supplies over USBTMC, simulated from Rigol's two guides alone.

No DP800 has been on the bench. Each behaviour here is either what Rigol's DP800
Programming Guide (PGH03109-1110) or DP800 User's Guide (UGH04109-1110) says or a guess,
and where they are silent or contradict themselves the guess is the one that's harder
for a driver, unless its entry says otherwise. ``SIM_ASSUMPTIONS`` is the list of them,
each with its page, in ``tests/sim/assumptions/rigol_dp800.txt``.

``SimRigolDP800`` is a DP832, DP822 or DP821, each with or without the A. The DP831,
DP811 and DP813 answer ``*IDN?`` and nothing else.

Several things here move an output with no command from the server: tracking, on/off
sync, the supply's timer and delayer, its trigger inputs, a trip and the panel. The
``log`` says for each change who caused it.
"""

import errno
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from decimal import ROUND_CEILING, Decimal
from math import inf
from typing import Any, Literal

OPTIONS = (
    "DP8-ACCURACY",
    "DP8-ANALYZER",
    "DP8-MONITOR",
    "DP8-LAN",
    "DP8-RS232",
    "DP8-TRIGGER",
)
TRIGGER_LINES = ("D0", "D1", "D2", "D3")
REPLY_DELAY_S = 0.2
SETTLE_ROUNDS = 8  # more than trips and held inputs ever need
ERROR_QUEUE_SIZE = 20

# Only the first text is the guide's. The others are SCPI's own.
ERRORS = {
    -113: "Undefined header; keyword cannot be found",
    -211: "Trigger ignored",
    -221: "Settings conflict",
    -222: "Data out of range",
    -224: "Illegal parameter value",
    -350: "Queue overflow",
    -410: "Query INTERRUPTED",
    -420: "Query UNTERMINATED",
}

Origin = Literal["server", "panel", "supply", "power"]
Protection = Literal["OVP", "OCP"]


@dataclass(frozen=True)
class SimEvent:
    """One entry of the log, in the order things happened.

    ``origin`` is who caused it: the ``server`` (also for what tracking and sync copy
    from its command), the ``panel`` (also a load, a wire or a switch that a test
    moves), the ``supply`` by itself or the ``power`` switch.

    Kinds: ``write`` and ``query`` (a command as received, before it acts),
    ``refused`` (the last one did nothing, with the error's code), ``error`` (a query
    error's code), ``key``, ``clear`` and ``power``. A ``change`` names the setting in ``detail``, with its channel if
    it has one and its ``old`` and ``new`` values.
    """

    t: float
    origin: Origin
    kind: str
    detail: str
    channel: str | None = None
    old: Any = None
    new: Any = None


@dataclass(frozen=True)
class _Rating:
    """One channel's figures: the ratings, the settable maxima, the most that a trip
    level takes, and the current step and lowest OCP level, each with the
    high-resolution option and without."""

    amps: str
    max_volts: str
    max_amps: str
    max_ovp: str
    max_ocp: str
    amps_step: tuple[str, str]
    min_ocp: tuple[str, str]


@dataclass(frozen=True)
class _Model:
    channels: tuple[_Rating, ...] = ()  # none: only *IDN? is modelled
    pair: tuple[str, ...] = ()  # the channels that can track each other
    all_options: bool = False


_30V = _Rating("3", "32", "3.2", "33", "3.3", ("0.001", "0.001"), ("0.001", "0.001"))
_5V = replace(_30V, max_volts="5.3", max_ovp="5.5")
_20V = _Rating("5", "21", "5.3", "22", "5.5", ("0.001", "0.01"), ("0.0001", "0.01"))
_5V_16A = _Rating(
    "16", "5.3", "16.4", "5.5", "16.8", ("0.001", "0.01"), ("0.001", "0.01")
)
_60V = _Rating("1", "63", "1.05", "66", "1.1", ("0.0001", "0.001"), ("0.0001", "0.01"))
_8V = _Rating("10", "8.4", "10.5", "8.8", "11", ("0.001", "0.01"), ("0.001", "0.01"))

_BASE_MODELS = {
    "DP832": _Model((_30V, _30V, _5V), pair=("CH1", "CH2")),
    "DP822": _Model((_20V, _5V_16A)),
    "DP821": _Model((_60V, _8V)),
    "DP831": _Model(),
    "DP813": _Model(),
    "DP811": _Model(),
}
MODELS = _BASE_MODELS | {
    name + "A": replace(model, all_options=True) for name, model in _BASE_MODELS.items()
}
_VOLTS_STEP = ("0.001", "0.01")


@dataclass
class _Program:
    """The timer's or the delayer's groups on one channel, and where it is in them.
    A timer's group is (volts, amps, seconds), a delayer's (on, seconds)."""

    steps: tuple[tuple, ...]
    cycles: int | None = 1  # None: without end
    end: str = "OFF"
    index: int = 0  # groups finished
    due: float | None = None  # when the group running now ends


@dataclass
class _Channel:
    volts: Decimal
    amps: Decimal
    ovp: Decimal
    ocp: Decimal
    output: bool = False
    ovp_on: bool = False
    ocp_on: bool = False
    tripped: frozenset[str] = frozenset()  # what QUES? answers YES to
    latched: bool = False  # the trip itself, which blocks an ON
    track: bool = False
    timer: bool = False
    delayer: bool = False
    # What the output carries in place of its setpoints: the timer's levels.
    levels: tuple[Decimal, Decimal] | None = None
    programs: dict[str, _Program] = field(
        default_factory=lambda: {
            "timer": _Program(((Decimal(1), Decimal(1), 1),)),
            "delayer": _Program(((False, 1),)),
        }
    )
    trigger_levels: tuple[Decimal, Decimal] = (Decimal(0), Decimal("0.1"))


@dataclass
class _Line:
    """A trigger input's settings."""

    enabled: bool = False
    channels: tuple[str, ...] = ("CH1",)
    type: str = "RISE"
    response: str = "OFF"


@dataclass
class _Bus:
    """The bus trigger that ``*TRG`` and ``:INITiate`` use."""

    immediate: bool = False
    delay_s: int = 0
    coupled: tuple[str, ...] = ()
    armed: bool = False
    due: float | None = None
    targets: tuple[str, ...] = ()  # what it will act on then


class _Refused(Exception):
    """The command does nothing, has no reply and queues this error."""


def _header(pattern: str) -> re.Pattern[str]:
    """A printed header as a pattern: its capitals are the short form, brackets hold
    what may be left out, and ``<n>`` is the channel."""

    def word(found: re.Match[str]) -> str:
        short = "".join(c for c in found[0] if not c.islower())
        return f"(?:{found[0].upper()}|{short})"

    text = pattern.replace("*", r"\*").replace("[", "(?:").replace("]", ")?")
    return re.compile(re.sub("[A-Z][A-Za-z]*", word, text).replace("<n>", r"(\d*)"))


# Each header, then the method for its set form and for its query, with anything fixed
# that the method also takes.
_COMMANDS = tuple(
    (_header(pattern), on_set, on_query)
    for pattern, on_set, on_query in (
        ("*IDN", None, ("_q_idn",)),
        ("*OPT", None, ("_q_opt",)),
        ("*CLS", ("_s_nothing",), None),
        ("*TRG", ("_s_trg",), None),
        (":INITiate[:IMMediate]", ("_s_init",), None),
        (":TRIGger:IN:IMMEdiate", ("_s_trigger_init",), None),
        (":INSTrument:NSELect", ("_s_select",), ("_q_select",)),
        (
            "[:SOURce[<n>]]:VOLTage[:LEVel][:IMMediate][:AMPLitude]",
            ("_s_setpoint", "volts"),
            ("_q_setpoint", "volts"),
        ),
        (
            "[:SOURce[<n>]]:CURRent[:LEVel][:IMMediate][:AMPLitude]",
            ("_s_setpoint", "amps"),
            ("_q_setpoint", "amps"),
        ),
        ("[:SOURce[<n>]]:VOLTage:PROTection:CLEar", ("_s_clear_and_on", "OVP"), None),
        ("[:SOURce[<n>]]:CURRent:PROTection:CLEar", ("_s_clear_and_on", "OCP"), None),
        (":MEASure:ALL[:DC]", None, ("_q_measure",)),
        (":OUTPut[:STATe]", ("_s_output",), ("_q_switch", "output")),
        (":OUTPut:CVCC", None, ("_q_mode",)),
        (":OUTPut:MODE", None, ("_q_mode",)),
        (":OUTPut:OVP[:STATe]", ("_s_switch", "ovp_on"), ("_q_switch", "ovp_on")),
        (":OUTPut:OCP[:STATe]", ("_s_switch", "ocp_on"), ("_q_switch", "ocp_on")),
        (":OUTPut:OVP:VALue", ("_s_level", "ovp"), ("_q_level", "ovp")),
        (":OUTPut:OCP:VALue", ("_s_level", "ocp"), ("_q_level", "ocp")),
        (":OUTPut:OVP:QUES", None, ("_q_tripped", "OVP")),
        (":OUTPut:OVP:ALAR", None, ("_q_tripped", "OVP")),
        (":OUTPut:OCP:QUES", None, ("_q_tripped", "OCP")),
        (":OUTPut:OCP:ALAR", None, ("_q_tripped", "OCP")),
        (":OUTPut:OVP:CLEAR", ("_s_clear", "OVP"), None),
        (":OUTPut:OCP:CLEAR", ("_s_clear", "OCP"), None),
        (":OUTPut:TRACk", ("_s_track",), ("_q_track",)),
        (":SYSTem:ONOFFSync", ("_s_sync",), ("_q_sync",)),
        (":SYSTem:TRACKMode", ("_s_track_mode",), ("_q_track_mode",)),
        (":TIMEr[:STATe]", ("_s_program", "timer"), ("_q_program", "timer")),
        (":DELAY[:STATe]", ("_s_program", "delayer"), ("_q_program", "delayer")),
        (":TRIGger:IN[:ENABle]", ("_s_line",), ("_q_line",)),
        (":TRIGger:OUT[:ENABle]", None, ("_q_trigger_output",)),
        (":SYSTem:ERRor", None, ("_q_error",)),
        (":SYSTem:LOCal", ("_s_remote", False), None),
        (":SYSTem:REMote", ("_s_remote", True), None),
        (":SYSTem:POWEron", None, ("_q_power_on",)),
    )
)
_NUMBER = re.compile(r"([+-]?(?:\d+\.?\d*|\.\d+)(?:E[+-]?\d{1,2})?)(M?[VA])?")
_SWITCH = {"ON": True, "OFF": False}


def _rounded_up(value: Decimal, step: Decimal) -> Decimal:
    return (value / step).quantize(Decimal(1), ROUND_CEILING) * step + 0  # never -0


def _shown(value: Decimal, step: Decimal) -> str:
    return f"{value:.{-step.as_tuple().exponent}f}"


class SimRigolDP800:
    """A DP800 as the simulated kernel port drives it (``beamfind.sim.kernel``).

    ``options`` lists what a model without the A has fitted. Give the port the same
    ``clock``. ``loads`` is ohms per channel, where no entry is an open circuit.
    ``left_volts`` is what stays on a channel's terminals while its output is off.

    The ``panel_`` methods are a person at the front. They raise ValueError for a value
    or a setting that the supply doesn't have.
    ``drive_line`` is the wire on a trigger input, and ``shut_off`` the supply's
    monitor or over-temperature protection turning an output off.

    Two settings play another supply than the default:
    - ``recovers_by`` is what ends a wedge and drops an unread reply: a USBTMC
      ``"clear"``, a ``"reopen"`` as well as a clear, or ``"nothing"`` short of a replug
      or a power cycle;
    - ``label_only_clear = True``: ``:OUTPut:OVP:CLEAR`` and ``:OUTPut:OCP:CLEAR``
      clear what ``QUES?`` answers and leave the output blocked.
    """

    def __init__(
        self,
        model: str = "DP832",
        *,
        options: Iterable[str] = (),
        serial: str = "1234567",
        firmware: str = "00.01.17",
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lock = threading.RLock()
        self.clock = clock
        self.model = model
        self.serial = serial
        self.firmware = firmware
        self._row = MODELS[model]
        self.options = frozenset(OPTIONS if self._row.all_options else options)
        if unknown := self.options - set(OPTIONS):
            raise ValueError(f"no such option: {sorted(unknown)}")
        self._fine = 0 if "DP8-ACCURACY" in self.options else 1
        self.volts_step = Decimal(_VOLTS_STEP[self._fine])
        self.names = tuple(f"CH{n}" for n in range(1, len(self._row.channels) + 1))
        self._ratings = dict(zip(self.names, self._row.channels, strict=True))
        self.loads: dict[str, float] = {}
        self.left_volts: dict[str, float] = {}
        self.reply_delay_s = REPLY_DELAY_S
        self.recovers_by: Literal["clear", "reopen", "nothing"] = "clear"
        self.label_only_clear = False
        self._powered = True
        self._unplugged = False
        self.stalled = False
        self.connection = 0
        self.power_on_last = False
        self.remote = False
        self.errors: list[int] = []
        self._replies: deque[tuple[float, bytes]] = deque()
        self._high = dict.fromkeys(TRIGGER_LINES, False)  # what the wires carry
        self._log: list[SimEvent] = []
        self._origin: Origin = "power"
        self._t = clock()
        self._factory()

    def _factory(self) -> None:
        self._channels = {
            name: _Channel(
                volts=Decimal(0),
                amps=Decimal(rating.amps),
                ovp=Decimal(rating.max_ovp),
                ocp=Decimal(rating.max_ocp),
            )
            for name, rating in self._ratings.items()
        }
        self.selected = "CH1"
        self.sync = False
        self.track_together = True
        self._lines = {name: _Line() for name in TRIGGER_LINES}
        self.trigger_outputs: set[str] = set()  # those on; tests add to it
        self._bus = _Bus()

    # --- What tests read --------------------------------------------------------

    @property
    def log(self) -> list[SimEvent]:
        with self._lock:
            self._advance()
            return self._log

    def channel(self, name: str) -> _Channel:
        """A copy of the channel's state now."""
        with self._lock:
            self._advance()
            return replace(self._channels[name])

    def measured(self, name: str) -> tuple[float, float]:
        """The volts and amps at the terminals now."""
        with self._lock:
            self._advance()
            return self._output(name)[:2]

    # --- Time, and who acts -----------------------------------------------------

    @contextmanager
    def _acting(self, origin: Origin, t: float | None = None) -> Iterator[None]:
        """What changes inside is ``origin``'s doing, at ``t`` or now. What the supply
        does about it by itself follows."""
        with self._lock:
            if t is None:
                self._advance()
                t = self.clock()
            self._origin, self._t = origin, t
            yield
            if self._powered:
                self._origin = "supply"
                self._settle()

    def _settle(self) -> None:
        """Let trips and held inputs act until nothing more changes, so that whatever
        is asked next gets the state that lasts."""
        for _ in range(SETTLE_ROUNDS):
            changes = len(self._log)
            self._trip()
            self._hold_lines()
            if len(self._log) == changes:
                return

    def _event(self, kind: str, detail: str = "") -> None:
        self._log.append(SimEvent(self._t, self._origin, kind, detail))

    def _set(self, name: str | None, setting: str, value: Any) -> None:
        """Change one setting of a channel, or of the supply, and log it."""
        target = self if name is None else self._channels[name]
        old = getattr(target, setting)
        if old != value:
            setattr(target, setting, value)
            self._log.append(
                SimEvent(self._t, self._origin, "change", setting, name, old, value)
            )

    def _advance(self) -> None:
        """Run what came due by itself, each at its own time and in order."""
        now = self.clock()
        while self._powered:
            due = [
                (program.due, name, which)
                for name, channel in self._channels.items()
                for which, program in channel.programs.items()
                if program.due is not None
            ]
            if self._bus.due is not None:
                due.append((self._bus.due, "", "bus"))
            if not due or min(due)[0] > now:
                return
            t, name, which = min(due)
            with self._acting("supply", t):
                if which == "bus":
                    self._bus.due = None
                    self._bus_fires(self._bus.targets)
                else:
                    self._next_group(name, which)

    # --- Outputs ----------------------------------------------------------------

    def _output(self, name: str) -> tuple[float, float, str]:
        channel = self._channels[name]
        if not channel.output:
            return self.left_volts.get(name, 0.0), 0.0, "CV"
        return self._into_load(name, *(channel.levels or (channel.volts, channel.amps)))

    def _into_load(
        self, name: str, volts: Decimal, amps: Decimal
    ) -> tuple[float, float, str]:
        v, limit, load = float(volts), float(amps), self.loads.get(name, inf)
        wanted = round(v / load, 9) if load else (inf if v else 0.0)
        if wanted > limit:
            return round(limit * load, 9), limit, "CC"
        return v, wanted, "CV" if wanted < limit else "UR"

    def _over(self, name: str, volts: float, amps: float) -> frozenset[str]:
        """The protections that are on and that this output would trip."""
        channel = self._channels[name]
        over = set()
        if channel.ovp_on and volts > float(channel.ovp):
            over.add("OVP")
        if channel.ocp_on and amps > float(channel.ocp):
            over.add("OCP")
        return frozenset(over)

    def _trip(self) -> None:
        for name, channel in self._channels.items():
            over = self._over(name, *self._output(name)[:2])
            if channel.output and over:
                self._set(name, "tripped", channel.tripped | over)
                self._set(name, "latched", True)
                self._switch(name, False)

    def _partner(self, name: str) -> str | None:
        pair = self._row.pair
        return pair[1 - pair.index(name)] if name in pair else None

    def _follows(self, name: str) -> bool:
        """Whether only its partner is tracked, so that it can't be set by itself."""
        partner = self._partner(name)
        return partner is not None and (
            self._channels[partner].track and not self._channels[name].track
        )

    def _switch(self, name: str, on: bool) -> None:
        """Switch one output, and with sync its partner as well. An ON is copied even
        if this one was on already, but not if a trip blocks it."""
        channel, partner = self._channels[name], self._partner(name)
        changes = channel.output != on
        self._switch_one(name, on)
        if self.sync and partner and channel.output == on and (on or changes):
            self._switch_one(partner, on)

    def _switch_one(self, name: str, on: bool) -> None:
        channel = self._channels[name]
        if channel.output == on or (on and channel.latched):
            return
        self._set(name, "output", on)
        if not on:
            channel.programs["timer"].due = None
            self._set(name, "levels", None)
        elif channel.timer:
            self._start(name, "timer")

    def _set_volts(self, name: str, volts: Decimal) -> None:
        """Set one channel's volts, and its partner's if this one is tracked."""
        partner = self._partner(name)
        copied = partner is not None and self._channels[name].track
        for each in (name, partner) if copied else (name,):
            self._set(each, "volts", volts)
            self._back_to_setpoints(each)

    def _back_to_setpoints(self, name: str) -> None:
        if self._channels[name].programs["timer"].due is None:
            self._set(name, "levels", None)

    def _set_track(self, name: str, on: bool) -> None:
        for each in self._row.pair if self.track_together else (name,):
            self._set(each, "track", on)

    # --- The timer and the delayer ----------------------------------------------

    def _set_program(self, name: str, which: str, on: bool) -> bool:
        """Turn a channel's timer or delayer on or off. Never both on at once."""
        channel = self._channels[name]
        other = "delayer" if which == "timer" else "timer"
        if on and getattr(channel, other):
            return False
        if getattr(channel, which) != on:
            self._set(name, which, on)
            channel.programs[which].due = None
            if on and (which == "delayer" or channel.output):
                self._start(name, which)
        return True

    def _start(self, name: str, which: str) -> None:
        self._channels[name].programs[which].index = 0
        self._run_group(name, which)

    def _run_group(self, name: str, which: str) -> None:
        program = self._channels[name].programs[which]
        *levels, seconds = program.steps[program.index % len(program.steps)]
        program.due = self._t + seconds
        if which == "timer":
            self._set(name, "levels", tuple(levels))
        else:
            self._switch(name, levels[0])

    def _next_group(self, name: str, which: str) -> None:
        program = self._channels[name].programs[which]
        program.index += 1
        if program.cycles is None or program.index < program.cycles * len(
            program.steps
        ):
            self._run_group(name, which)
            return
        program.due = None
        self._set(name, which, False)
        if program.end != "LAST":
            self._switch(name, program.end == "ON")
        elif which == "delayer":
            self._switch(name, program.steps[-1][0])

    # --- Triggers ---------------------------------------------------------------

    def _line_acts(self, line: _Line) -> None:
        for name in line.channels:
            on = line.response == "ON" or (
                line.response == "ALTER" and not self._channels[name].output
            )
            self._switch(name, on)

    def _level_met(self, name: str) -> bool:
        line = self._lines[name]
        wanted = {"HIGH": True, "LOW": False}.get(line.type)
        return line.enabled and wanted == self._high[name]

    def _enable_line(self, name: str, on: bool) -> None:
        line = self._lines[name]
        if line.enabled != on:
            line.enabled = on
            self._event("change", f"trigger input {name} {'on' if on else 'off'}")
            if self._level_met(name):
                self._line_acts(line)

    def _hold_lines(self) -> None:
        """A level that is still there goes on switching what it controls. If two
        inputs disagree about a channel, or with sync about a pair, the ON wins."""
        held: dict[str, bool] = {}
        for name, line in self._lines.items():
            if self._level_met(name) and line.response != "ALTER":
                for channel in line.channels:
                    held[channel] = held.get(channel, False) or line.response == "ON"
        pair = self._row.pair if self.sync else ()
        if any(held.get(channel) for channel in pair):
            held = {name: on for name, on in held.items() if on or name not in pair}
        for channel, on in held.items():
            if self._channels[channel].output != on:
                self._switch(channel, on)

    def _bus_targets(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys((self.selected, *self._bus.coupled)))

    def _bus_fires(self, targets: tuple[str, ...]) -> None:
        """Every triggered channel takes its trigger levels and comes on."""
        for name in targets:
            volts, amps = self._channels[name].trigger_levels
            self._set(name, "amps", amps)
            self._set_volts(name, volts)
            self._switch(name, True)

    # --- The link (SimDevice) ---------------------------------------------------

    @property
    def gone(self) -> bool:
        with self._lock:
            return self._unplugged or not self._powered

    @gone.setter
    def gone(self, value: bool) -> None:
        """Pull the USB cable, or plug it in again. Everything else goes on."""
        with self._lock:
            if value and not self._unplugged and self._powered:
                self._disconnect()
            self._unplugged = value

    def _disconnect(self) -> None:
        self.connection += 1
        self._recover()

    def _recover(self) -> None:
        self.stalled = False
        self._replies.clear()

    def on_open(self) -> bool:
        """A new descriptor. Returns whether it dropped what was unread."""
        with self._lock:
            if self.recovers_by != "reopen":
                return False
            self._recover()
            return True

    def next_transfer(self, max_len: int) -> tuple[bytes, bool] | None:
        with self._lock:
            if not self._replies or self._replies[0][0] > self.clock():
                return None
            ready_at, data = self._replies.popleft()
            if len(data) > max_len:
                self._replies.appendleft((ready_at, data[max_len:]))
            return data[:max_len], len(data) <= max_len

    def reply_pending(self) -> bool:
        with self._lock:
            return bool(self._replies) and self._replies[0][0] > self.clock()

    def on_unanswered_read(self) -> None:
        with self._acting("server"):
            self.stalled = True
            self._link_error(-420)

    def clear(self) -> bool:
        """Returns False if it did nothing, so that a late reply stays late."""
        with self._acting("server"):
            self._event("clear")
            if self.recovers_by == "nothing":
                return False
            self._recover()
            return True

    def stb(self) -> int:
        raise OSError(errno.EIO, "READ_STB isn't known to work on a DP800")

    def handle(self, message: bytes) -> None:
        with self._lock:
            if self.gone or self.stalled:
                return
            for line in message.decode("latin-1").removesuffix("\n").split("\n"):
                if line:
                    with self._acting("server"):
                        if self._replies:
                            self._link_error(-410)
                        self._command(line)

    def _link_error(self, code: int) -> None:
        self._queue(code)
        self._event("error", str(code))

    def _queue(self, code: int) -> None:
        if len(self.errors) < ERROR_QUEUE_SIZE:
            self.errors.append(code)
        else:
            self.errors[-1] = -350

    def _command(self, text: str) -> None:
        header, _, rest = text.upper().partition(" ")
        query = header.endswith("?")
        self._event("query" if query else "write", text)
        if self.names:
            self._set(None, "remote", True)
        try:
            reply = self._run(header.removesuffix("?"), query, rest)
        except _Refused as refused:
            self._queue(refused.args[0])
            self._event("refused", str(refused.args[0]))
        else:
            if reply is not None:
                ready_at = self.clock() + self.reply_delay_s
                self._replies.append((ready_at, (reply + "\n").encode("ascii")))

    def _run(self, header: str, query: bool, rest: str) -> str | None:
        if ";" not in rest and (self.names or header == "*IDN"):
            for pattern, *forms in _COMMANDS:
                found = pattern.fullmatch(header)
                if found and (form := forms[query]):
                    method, *fixed = form
                    args = rest.split(",") if rest else []
                    if pattern.groups:
                        args.insert(0, f"CH{found[1]}" if found[1] else self.selected)
                    return getattr(self, method)(args, *fixed)
        raise _Refused(-113)

    # --- Arguments --------------------------------------------------------------

    def _name(self, args: list[str]) -> str:
        """Take the channel off the front. Without one it's the selected channel."""
        if not args or not args[0].startswith("CH"):
            return self.selected
        if args[0] not in self._channels:
            raise _Refused(-224)
        return args.pop(0)

    def _last(self, args: list[str], choices: Iterable[str]) -> str:
        if len(args) != 1 or args[0] not in choices:
            raise _Refused(-224)
        return args[0]

    def _end(self, args: list[str]) -> None:
        if args:
            raise _Refused(-224)

    def _paired(self) -> None:
        if not self._row.pair:
            raise _Refused(-113)

    def _step(self, name: str, quantity: str) -> Decimal:
        if quantity in ("volts", "ovp"):
            return self.volts_step
        return Decimal(self._ratings[name].amps_step[self._fine])

    def _checked(self, name: str, quantity: str, value: Decimal) -> Decimal:
        """The value as the supply keeps it. Raises ValueError if it's out of range."""
        rating = self._ratings[name]
        step, low = self._step(name, quantity), Decimal(0)
        if quantity == "ovp":
            low = step
        elif quantity == "ocp":
            low = step = Decimal(rating.min_ocp[self._fine])
        if not low <= value <= Decimal(getattr(rating, "max_" + quantity)):
            raise ValueError(f"{name} doesn't take {value} for {quantity}")
        return _rounded_up(value, step)

    def _value(self, args: list[str], name: str, quantity: str) -> Decimal:
        unit = "V" if quantity in ("volts", "ovp") else "A"
        found = _NUMBER.fullmatch(args[0]) if len(args) == 1 else None
        if found is None or (found[2] or unit)[-1] != unit:
            raise _Refused(-224)
        value = Decimal(found[1])
        if found[2] == "M" + unit:
            sign, digits, exponent = value.as_tuple()
            value = Decimal((sign, digits, exponent - 3))
        try:
            return self._checked(name, quantity, value)
        except ValueError:
            raise _Refused(-222) from None

    # --- Commands ---------------------------------------------------------------

    def _q_idn(self, args: list[str]) -> str:
        self._end(args)
        return f"RIGOL TECHNOLOGIES,{self.model},{self.serial},{self.firmware}"

    def _q_opt(self, args: list[str]) -> str:
        self._end(args)
        return ",".join(name if name in self.options else "0" for name in OPTIONS)

    def _s_nothing(self, args: list[str]) -> None:
        self._end(args)

    def _q_error(self, args: list[str]) -> str:
        self._end(args)
        if not self.errors:
            return '0,"No error"'
        code = self.errors.pop(0)
        return f'{code},"{ERRORS[code]}"'

    def _s_remote(self, args: list[str], remote: bool) -> None:
        self._end(args)
        self._set(None, "remote", remote)

    def _q_power_on(self, args: list[str]) -> str:
        self._end(args)
        return "LAST" if self.power_on_last else "DEFAULT"

    def _s_select(self, args: list[str]) -> None:
        numbers = [name[2:] for name in self.names]
        self._set(None, "selected", "CH" + self._last(args, numbers))

    def _q_select(self, args: list[str]) -> str:
        self._end(args)
        return self.selected[2:]

    def _s_setpoint(self, args: list[str], quantity: str) -> None:
        name = self._name(args)
        value = self._value(args, name, quantity)
        if quantity == "volts":
            if not self._follows(name):
                self._set_volts(name, value)
        else:
            self._set(name, "amps", value)
            self._back_to_setpoints(name)

    def _q_setpoint(self, args: list[str], quantity: str) -> str:
        return self._q_level(args, quantity)

    def _s_level(self, args: list[str], quantity: str) -> None:
        name = self._name(args)
        self._set(name, quantity, self._value(args, name, quantity))

    def _q_level(self, args: list[str], quantity: str) -> str:
        name = self._name(args)
        self._end(args)
        step = self._step(name, quantity)
        if quantity == "ocp":  # an OCP level can be finer than the amps
            step = min(step, Decimal(self._ratings[name].min_ocp[self._fine]))
        return _shown(getattr(self._channels[name], quantity), step)

    def _q_measure(self, args: list[str]) -> str:
        name = self._name(args)
        self._end(args)
        volts, amps, _ = self._output(name)
        return f"{volts:.4f},{amps:.4f},{volts * amps:.3f}"

    def _q_mode(self, args: list[str]) -> str:
        name = self._name(args)
        self._end(args)
        return self._output(name)[2]

    def _s_output(self, args: list[str]) -> None:
        name = self._name(args)
        on = _SWITCH[self._last(args, _SWITCH)]
        if not (self.sync and self._follows(name)):
            self._switch(name, on)

    def _s_switch(self, args: list[str], setting: str) -> None:
        name = self._name(args)
        self._set(name, setting, _SWITCH[self._last(args, _SWITCH)])

    def _q_switch(self, args: list[str], setting: str) -> str:
        name = self._name(args)
        self._end(args)
        return "ON" if getattr(self._channels[name], setting) else "OFF"

    def _q_tripped(self, args: list[str], which: Protection) -> str:
        name = self._name(args)
        self._end(args)
        return "YES" if which in self._channels[name].tripped else "NO"

    def _s_clear(self, args: list[str], which: Protection) -> None:
        name = self._name(args)
        self._end(args)
        self._clear_label(name, which, keep_latched=self.label_only_clear)

    def _clear_label(
        self, name: str, which: Protection, *, keep_latched: bool = False
    ) -> None:
        channel = self._channels[name]
        self._set(name, "tripped", channel.tripped - {which})
        if not channel.tripped and not keep_latched:
            self._set(name, "latched", False)

    def _s_clear_and_on(self, args: list[str], which: Protection) -> None:
        """The spelling that also turns the output on, tripped or not."""
        name = self._name(args)
        self._end(args)
        channel = self._channels[name]
        levels = channel.volts, channel.amps
        if channel.timer:
            levels = channel.programs["timer"].steps[0][:2]
        if which in self._over(name, *self._into_load(name, *levels)[:2]):
            raise _Refused(-221)
        self._clear_label(name, which)
        self._switch(name, True)

    def _s_track(self, args: list[str]) -> None:
        name = self._name(args)
        on = _SWITCH[self._last(args, _SWITCH)]
        if self._partner(name) is None:
            raise _Refused(-221)
        self._set_track(name, on)

    def _q_track(self, args: list[str]) -> str:
        name = self._name(args)
        self._end(args)
        if self._partner(name) is None:
            return "NONE"
        return "ON" if self._channels[name].track else "OFF"

    def _s_sync(self, args: list[str]) -> None:
        self._paired()
        self._set(None, "sync", _SWITCH[self._last(args, _SWITCH)])

    def _q_sync(self, args: list[str]) -> str:
        self._paired()
        self._end(args)
        return "ON" if self.sync else "OFF"

    def _s_track_mode(self, args: list[str]) -> None:
        self._paired()
        together = self._last(args, ("SYNC", "INDE")) == "SYNC"
        self._set(None, "track_together", together)

    def _q_track_mode(self, args: list[str]) -> str:
        self._paired()
        self._end(args)
        return "SYNC" if self.track_together else "INDE"

    def _s_program(self, args: list[str], which: str) -> None:
        on = _SWITCH[self._last(args, _SWITCH)]
        if not self._set_program(self.selected, which, on):
            raise _Refused(-221)

    def _q_program(self, args: list[str], which: str) -> str:
        self._end(args)
        return "ON" if getattr(self._channels[self.selected], which) else "OFF"

    def _needs_trigger_option(self) -> None:
        if "DP8-TRIGGER" not in self.options:
            raise _Refused(-113)

    def _line_name(self, args: list[str]) -> str:
        self._needs_trigger_option()
        if not args or args[0] not in TRIGGER_LINES:
            raise _Refused(-224)
        return args.pop(0)

    def _s_line(self, args: list[str]) -> None:
        name = self._line_name(args)
        self._enable_line(name, _SWITCH[self._last(args, _SWITCH)])

    def _q_line(self, args: list[str]) -> str:
        name = self._line_name(args)
        self._end(args)
        return f"{name},{'ON' if self._lines[name].enabled else 'OFF'}"

    def _q_trigger_output(self, args: list[str]) -> str:
        name = self._line_name(args)
        self._end(args)
        return f"{name},{'ON' if name in self.trigger_outputs else 'OFF'}"

    def _s_trigger_init(self, args: list[str]) -> None:
        self._needs_trigger_option()
        self._s_init(args)

    def _s_init(self, args: list[str]) -> None:
        self._end(args)
        if self._bus.immediate:
            self._bus_fires(self._bus_targets())
        else:
            self._bus.armed = True

    def _s_trg(self, args: list[str]) -> None:
        self._end(args)
        if not self._bus.armed:
            raise _Refused(-211)
        self._bus.armed = False
        self._bus.targets = self._bus_targets()
        self._bus.due = self._t + self._bus.delay_s

    # --- The panel, the wires and the power switch --------------------------------

    def _press(self, key: str) -> None:
        if not self._powered:
            raise ValueError("the supply has no power")
        self._event("key", key)

    @contextmanager
    def _panel(self, key: str) -> Iterator[None]:
        """A person changes a setting. In remote they press Back first."""
        with self._acting("panel"):
            self._press(key)
            self._set(None, "remote", False)
            yield

    def panel_output_key(self, name: str) -> None:
        """Press a channel's On/Off key, which works in remote as well."""
        with self._acting("panel"):
            self._press(f"{name} on/off")
            if not (self.sync and self._follows(name)):
                self._switch(name, not self._channels[name].output)

    def panel_select(self, name: str) -> None:
        with self._panel(name):
            self._set(None, "selected", self.names[self.names.index(name)])

    def panel_set(
        self, name: str, *, volts: str | None = None, amps: str | None = None
    ) -> None:
        with self._panel(f"{name} setpoint"):
            if amps is not None:
                self._set(name, "amps", self._checked(name, "amps", Decimal(amps)))
                self._back_to_setpoints(name)
            if volts is not None:
                if self._follows(name):
                    raise ValueError(f"{name} only follows its partner's volts")
                self._set_volts(name, self._checked(name, "volts", Decimal(volts)))

    def panel_set_protection(
        self,
        name: str,
        which: Protection,
        *,
        on: bool | None = None,
        level: str | None = None,
    ) -> None:
        setting = which.lower()
        with self._panel(f"{name} {which}"):
            if level is not None:
                kept = self._checked(name, setting, Decimal(level))
                self._set(name, setting, kept)
            if on is not None:
                self._set(name, setting + "_on", on)

    def panel_clear_trip(self, name: str) -> None:
        """Clear the trip and leave the output off."""
        with self._panel(f"{name} clear"):
            self._set(name, "tripped", frozenset())
            self._set(name, "latched", False)

    def panel_set_track(self, name: str, on: bool) -> None:
        if self._partner(name) is None:
            raise ValueError(f"{name} has no partner to track")
        with self._panel(f"{name} track"):
            self._set_track(name, on)

    def panel_set_pair(
        self, *, sync: bool | None = None, track_together: bool | None = None
    ) -> None:
        """The on/off sync, and whether tracking is set for both channels at once."""
        if not self._row.pair:
            raise ValueError(f"a {self.model} has no pair")
        with self._panel("pair"):
            if sync is not None:
                self._set(None, "sync", sync)
            if track_together is not None:
                self._set(None, "track_together", track_together)

    def panel_set_program(
        self,
        name: str,
        which: Literal["timer", "delayer"],
        on: bool,
        steps: Sequence[tuple] = (),
        *,
        cycles: int | None = 1,
        end: str = "OFF",
    ) -> bool:
        """Give a channel's timer (volts, amps, seconds) groups or its delayer
        (on, seconds) groups, then turn it on or off. None is cycles without end."""
        if end not in (("OFF", "LAST") if which == "timer" else ("ON", "OFF", "LAST")):
            raise ValueError(f"the {which} doesn't end in {end}")
        if which == "timer":
            steps = [
                (
                    self._checked(name, "volts", Decimal(volts)),
                    self._checked(name, "amps", Decimal(amps)),
                    seconds,
                )
                for volts, amps, seconds in steps
            ]
        if any(step[-1] < 1 for step in steps):
            raise ValueError("a group lasts at least a second")
        with self._panel(f"{name} {which}"):
            channel = self._channels[name]
            if steps:
                if getattr(channel, which):
                    return False
                channel.programs[which] = _Program(tuple(steps), cycles, end)
            return self._set_program(name, which, on)

    def panel_set_trigger_input(
        self,
        line: str,
        on: bool,
        *,
        channels: Sequence[str] = ("CH1",),
        type: Literal["RISE", "FALL", "HIGH", "LOW"] = "RISE",
        response: Literal["ON", "OFF", "ALTER"] = "OFF",
    ) -> None:
        if "DP8-TRIGGER" not in self.options:
            raise ValueError("the trigger option isn't fitted")
        with self._panel(f"trigger input {line}"):
            self._enable_line(line, False)
            self._lines[line] = _Line(False, tuple(channels), type, response)
            self._enable_line(line, on)

    def set_bus_trigger(
        self,
        name: str,
        volts: str,
        amps: str,
        *,
        immediate: bool = False,
        delay_s: int = 0,
        coupled: Sequence[str] = (),
    ) -> None:
        """What a trigger over the bus does to this channel, and how it's timed."""
        with self._panel("bus trigger"):
            self._channels[name].trigger_levels = (
                self._checked(name, "volts", Decimal(volts)),
                self._checked(name, "amps", Decimal(amps)),
            )
            self._bus = _Bus(immediate, delay_s, tuple(coupled))

    def panel_set_power_on(self, *, last: bool) -> None:
        with self._panel("power-on"):
            self._set(None, "power_on_last", last)

    def drive_line(self, name: str, high: bool) -> None:
        """Put a level on a trigger input. Nothing connected counts as low."""
        with self._acting("panel"):
            line, was = self._lines[name], self._high[name]
            self._high[name] = high
            if was != high:
                self._event("change", f"wire on {name} {'high' if high else 'low'}")
                if not self._powered:
                    return
                self._origin = "supply"
                edge = line.type == ("RISE" if high else "FALL")
                if (line.enabled and edge) or self._level_met(name):
                    self._line_acts(line)

    def set_load(self, name: str, ohms: float | None) -> None:
        """Connect a resistor to a channel. None takes it away."""
        if name not in self._channels or (ohms is not None and ohms < 0):
            raise ValueError("no such load")
        with self._acting("panel"):
            self._event("change", f"load on {name} {ohms}")
            self.loads.pop(name, None)
            if ohms is not None:
                self.loads[name] = ohms

    def shut_off(self, name: str) -> None:
        """The supply turns an output off by itself, with no trip to show for it."""
        with self._acting("supply"):
            self._switch(name, False)

    def switch_off(self) -> None:
        with self._acting("power"):
            if not self._powered:
                return
            self._event("power", "off")
            for name, channel in self._channels.items():
                self._set(name, "output", False)
                self._set(name, "levels", None)
                for program in channel.programs.values():
                    program.due = None
            self._bus.due = None
            self._bus.armed = False
            if not self._unplugged:
                self._disconnect()
            self._powered = False

    def switch_on(self) -> None:
        """Power up with the outputs off, in the state the power-on setting picks. What
        was running then starts again by itself."""
        with self._acting("power"):
            if self._powered:
                return
            self._powered = True
            self._event("power", "on, last" if self.power_on_last else "on, default")
            self.remote = False
            self.errors = []
            if not self.power_on_last:
                self._factory()
            self._origin = "supply"
            for name, channel in self._channels.items():
                if channel.delayer:
                    self._start(name, "delayer")

    def power_cycle(self) -> None:
        self.switch_off()
        self.switch_on()
