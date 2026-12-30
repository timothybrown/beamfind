"""What the simulated scopes without a count of their recordings have in common.

A scope can show wrong data that looks right. So every acquisition here has a number
and its whole history (``Acquisition``), for tests alone: nothing of it is ever sent.
``RecordingScope`` lets triggers come and records fill, each at its own time, and carries
the USBTMC link, the panel and the power switch. A family adds its settings, its commands
and its answers to what its guide leaves open.
"""

import errno
import re
import threading
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, fields, replace
from itertools import pairwise
from math import asin, ceil, inf, pi
from typing import Any, ClassVar, Literal

import numpy as np

from beamfind.sim.rigol_dp800 import _Refused

AUTO_WAIT_S = 0.1  # then an AUTO sweep triggers by itself
REARM_S = 0.05  # between two acquisitions of a run
REPLY_DELAY_S = 0.05
BYTES_PER_S = 1e6
NUMBER = re.compile(r"[+-]?(\d+\.?\d*|\.\d+)(E[+-]?\d{1,3})?")

Origin = Literal["server", "panel", "scope", "power"]
Cause = Literal["trigger", "force key", "force command", "auto"]


@dataclass(frozen=True)
class SimEvent:
    """One entry of the log, in the order things happened.

    ``origin`` is who caused it: the ``server``, the ``panel``, the ``scope`` by
    itself or the ``power`` switch. Kinds: ``write`` and ``query`` (a command as
    received), ``refused`` (it did nothing, with the error's code), ``ignored`` (it
    did nothing and says so nowhere), ``error``, ``key``, ``clear``, ``power``,
    ``change`` (a setting, ``old`` and ``new``), ``start``, ``trigger``, ``stop`` (the
    acquisition's number in ``new``) and ``read`` (its ``Read`` in ``new``).
    """

    t: float
    origin: Origin
    kind: str
    detail: str
    old: Any = None
    new: Any = None


@dataclass(frozen=True)
class Signal:
    """What a test puts on an input, in volts at the probe's tip: a steady ``level``
    (``high``), one ``step`` from ``low`` to ``high`` at a time on the clock, a ``sine``
    between the two or a ``square`` that goes high at every whole cycle of the clock.
    ``noise`` is how many codes a sample can be off, either way."""

    kind: Literal["level", "step", "sine", "square"] = "level"
    high: float = 0.0
    low: float = 0.0
    hz: float = 0.0
    at: float = 0.0
    noise: int = 0

    def volts(self, t: np.ndarray) -> np.ndarray:
        if self.kind == "level":
            return np.full(t.shape, self.high)
        if self.kind == "sine":
            wave = np.sin(2 * pi * (t * self.hz % 1.0))
            return (self.high + self.low + (self.high - self.low) * wave) / 2
        up = t >= self.at if self.kind == "step" else t * self.hz % 1.0 < 0.5
        return np.where(up, self.high, self.low)

    def crosses(self, level: float, slope: str, after: float) -> float:
        """When it next passes ``level``, without its noise. Never is infinity."""
        low, high = sorted((self.low, self.high))
        if self.kind == "level" or not low < level <= high:
            return inf
        falls = self.high < self.low
        if self.kind == "step":
            wanted = slope in ("RFAL", "NEG" if falls else "POS")
            return self.at if wanted and self.at >= after else inf
        up, down = 0.0, 0.5
        if self.kind == "sine":
            up = asin((2 * level - low - high) / (self.high - self.low)) / (2 * pi)
            down = 0.5 - up
        if falls:
            up, down = down, up
        phases = {"POS": (up,), "NEG": (down,), "RFAL": (up, down)}[slope]
        return min((ceil(after * self.hz - p) + p) / self.hz for p in phases)


LINE = Signal("sine", 1.0, -1.0, hz=50.0)


class Input:
    """What a channel's settings do to its signal."""

    def sees(self, signal: Signal) -> Signal:
        low, high = signal.low, signal.high
        if signal.kind == "level":
            low = high
        middle = {"AC": (low + high) / 2}.get(self.coupling, 0.0)
        gain = 0 if self.coupling == "GND" else -1 if self.invert else 1
        return replace(signal, low=gain * (low - middle), high=gain * (high - middle))


class ScopeSettings:
    """What follows from a scope's settings. ``inputs`` are its channels' names."""

    inputs: ClassVar[tuple[str, ...]]
    divisions: ClassVar[int]  # across the screen

    @property
    def names(self) -> tuple[str, ...]:
        """The channels that are on."""
        return tuple(n for n, c in zip(self.inputs, self.channels, strict=True) if c.on)

    @property
    def share(self) -> int:
        """Among how many the memory and the sampling are split."""
        return {0: 1, 1: 1, 2: 2}.get(len(self.names), 4)

    @property
    def length_s(self) -> float:
        return self.points / self.rate

    @property
    def start_s(self) -> float:
        """The first point's time, counted from the trigger."""
        return self.time_offset - self.length_s / 2

    def channel(self, name: str) -> Any:
        return self.channels[self.inputs.index(name)]


# What the wait for a trigger takes at once, with no new start.
TRIGGER_SETTINGS = {
    "sweep",
    "trigger_type",
    "source",
    "slope",
    "level",
    "trigger_coupling",
    "holdoff",
    "noise_reject",
}
NOISE = np.random.default_rng(1).integers(0, 1 << 30, 10_007)


@dataclass(frozen=True)
class Piece:
    """Points ``first`` up to ``last`` of the memory, counted from 0, and whose they
    are. Point 0 would be ``source``'s sample ``sample``, taken at ``t``."""

    first: int
    last: int
    source: Acquisition
    t: float
    sample: int = 0


@dataclass
class Acquisition:
    """One attempt at a record, and the truth about it: its ``number`` (from 1), when
    it ``began``, ``triggered`` and ``ended`` on the clock, what triggered it (``by``,
    None for nothing), whether it was filled to its end (``whole``), and the settings
    in force. ``pieces`` is what the memory held at its end: its own samples, and
    what was there before behind them, if it was cut short. It's empty if the
    attempt never got into the memory."""

    number: int
    began: float
    settings: Any  # the family's own
    own_numbers: bool  # whether the memory has other numbers than the screen
    signals: Mapping[str, Sequence[tuple[float, Signal]]]
    triggered: float | None = None
    by: Cause | None = None
    ended: float | None = None
    whole: bool = False
    pieces: tuple[Piece, ...] = ()
    kind: ClassVar[type] = np.uint8  # of a code
    ends: ClassVar[tuple[int, int]] = 0, 255  # what's beyond them reads as one of them

    @property
    def channels(self) -> tuple[str, ...]:
        return self.settings.names

    @property
    def filled(self) -> tuple[int, int]:
        """Its own points in the memory: the first, counted from 0, and the one after
        the last."""
        own = [p for p in self.pieces if p.source is self]
        return (own[0].first, own[-1].last) if own else (0, 0)

    @property
    def ready(self) -> float:
        """When the part before the trigger is full."""
        return self.began + max(0.0, -self.settings.start_s)

    def codes(self, name: str, first: int = 0, last: int | None = None) -> np.ndarray:
        """What the memory held for one channel. A point that nothing had filled
        is 0."""
        last = self.settings.points if last is None else last
        return self.at(name, np.arange(first, last))

    def at(self, name: str, points: np.ndarray) -> np.ndarray:
        codes = np.zeros(points.shape, self.kind)
        for piece in self.pieces:
            if name in piece.source.channels:
                here = (points >= piece.first) & (points < piece.last)
                codes[here] = piece.source._sampled(name, piece, points[here])
        return codes

    def volts(self, name: str, codes: np.ndarray | None = None) -> np.ndarray:
        """The same, or some of these ``codes``, in volts by its own settings."""
        step, origin, reference = self.numbers(name)
        codes = self.codes(name) if codes is None else codes
        return (codes.astype(float) - origin - reference) * step

    def numbers(self, name: str) -> tuple[float, int, int]:
        return self.settings.channel(name).numbers(self.own_numbers)

    def _sampled(self, name: str, piece: Piece, points: np.ndarray) -> np.ndarray:
        channel = self.settings.channel(name)
        step, origin, reference = self.numbers(name)
        t = piece.t + points / self.settings.rate
        codes = np.empty(points.shape, self.kind)
        history = [*self.signals[name], (inf, Signal())]
        draws = (
            piece.sample
            + points
            + 1237 * self.number
            + 411 * [*self.signals].index(name)
        )
        for (since, signal), (until, _) in pairwise(history):
            here = (t >= since) & (t < until)
            clean = channel.sees(signal).volts(t[here]) / step
            noise = NOISE[draws[here] % len(NOISE)] % (2 * signal.noise + 1)
            codes[here] = self.coded(clean, noise - signal.noise, origin + reference)
        return codes

    @staticmethod
    def coded(clean: np.ndarray, noise: np.ndarray, middle: float) -> np.ndarray:
        """The codes of a signal that is ``clean`` steps from 0, which has ``middle``."""
        return np.clip(np.rint(clean) + noise + middle, 0, 255)


@dataclass(frozen=True, eq=False)
class Read:
    """One block of points as it was sent, for tests alone: when it was asked for, its
    channel and points (counted from 1), whether they're the ``screen``'s or the
    memory's, the acquisition that they came from (None for none) and the settings then.
    """

    t: float
    channel: str
    screen: bool
    first: int
    last: int
    record: Acquisition | None
    settings: Any
    codes: np.ndarray


def words(text: str) -> dict[str, str]:
    """Each word as the guide prints it, long and short, with what a query gives."""
    short = {word: re.sub("[a-z]", "", word) for word in text.split()}
    return {w.upper(): s for w, s in short.items()} | {s: s for s in short.values()}


def nearest_step(value: float, low: float, high: float) -> float:
    """The nearest of 1, 2, 5, 10 and so on from ``low`` to ``high``."""
    steps = [float(f"{s}e{p}") for p in range(-10, 4) for s in (1, 2, 5)]
    near = [s for s in steps if low * 0.999 <= s <= high * 1.001]
    return min(near, key=lambda step: abs(step - value))


def within(value: float, low: float, high: float) -> float:
    if not low - abs(low) * 1e-9 <= value <= high + abs(high) * 1e-9:
        raise _Refused(-222)
    return value


class RecordingScope:
    """A scope as the simulated kernel port drives it (``beamfind.sim.kernel``).

    Give the port the same ``clock``. ``answers`` picks how it behaves where the guide
    is silent, and may be changed at any time.

    For tests: ``acquisitions`` is every attempt at a record since the start,
    ``memory`` the one in the memory (or None), ``reads`` every block of points that was
    sent, ``running`` whether it acquires, and ``log`` what happened. ``put`` changes the signal on an input. The ``panel_``
    methods are a person at the front. They raise ValueError for a value or a setting
    that the scope doesn't have, and do nothing while its keys are locked.
    """

    # The family's: its name, its channels and the word before a channel's number, the
    # word for a trigger from the mains, how far a level can be from the middle in
    # divisions, its commands and its settings from the factory.
    family: ClassVar[str]
    channels: tuple[str, ...]
    channel_word: ClassVar[str]
    mains: ClassVar[str]
    level_divisions: ClassVar[float]
    commands: ClassVar[tuple]
    factory: ClassVar[type]
    acquisition: ClassVar[type[Acquisition]] = Acquisition
    own_numbers = False  # Acquisition.own_numbers

    def __init__(
        self,
        model: str,
        serial: str,
        firmware: str,
        clock: Callable[[], float],
        answers: Any,
        modelled: bool = True,
    ) -> None:
        self._lock = threading.RLock()
        self.clock = clock
        self.model = model
        self.serial = serial
        self.firmware = firmware
        self.answers = answers
        self.modelled = modelled
        self.reply_delay_s = REPLY_DELAY_S
        self.bytes_per_s = BYTES_PER_S
        self.keeps_settings = True  # through a power cycle
        self.signals = {name: [(-inf, Signal())] for name in self.channels}
        self._powered = True
        self._unplugged = False
        self.stalled = False
        self.connection = 0
        self._replies: deque[tuple[float, bytes]] = deque()
        self._log: list[SimEvent] = []
        self._acquisitions: list[Acquisition] = []
        self.reads: list[Read] = []
        self.settings = self.factory()
        self._origin: Origin = "power"
        self._t = clock()
        self._power_up()

    def _power_up(self) -> None:
        self.locked = False
        self._memory: Acquisition | None = None
        self._stale_until = -inf
        self._run: Acquisition | None = None
        self._scan_from = -inf
        self._begin(self._t)

    # --- What tests read --------------------------------------------------------

    @property
    def log(self) -> list[SimEvent]:
        with self._lock:
            self._advance()
            return self._log

    @property
    def acquisitions(self) -> list[Acquisition]:
        with self._lock:
            self._advance()
            return self._acquisitions

    @property
    def memory(self) -> Acquisition | None:
        with self._lock:
            self._advance()
            return self._memory

    @property
    def running(self) -> bool:
        with self._lock:
            self._advance()
            return self._run is not None

    def put(self, name: str, signal: Signal) -> None:
        """Change what is on an input from now on. The jump itself isn't an edge that
        a trigger sees: use a ``step`` for one."""
        with self._acting("panel"):
            self._event("change", f"signal on {name}", new=signal)
            self.signals[name].append((self._t, signal))
            self._scan_from = max(self._scan_from, self._t)

    # --- Time, and who acts -----------------------------------------------------

    @contextmanager
    def _acting(self, origin: Origin, t: float | None = None) -> Iterator[None]:
        with self._lock:
            if t is None:
                self._advance()
                t = self.clock()
            self._origin, self._t = origin, t
            yield

    def _event(self, kind: str, detail: str = "", old: Any = None, new: Any = None):
        self._log.append(SimEvent(self._t, self._origin, kind, detail, old, new))

    def _advance(self) -> None:
        """Let triggers come and records fill, each at its own time."""
        now = self.clock()
        while self._powered and (run := self._run) is not None:
            if run.triggered is None:
                due, by = self._next_trigger(run)
                if due > now:
                    return
                with self._acting("scope", due):
                    self._trigger(run, by)
            full = run.triggered + run.settings.start_s + run.settings.length_s
            if full > now:
                return
            with self._acting("scope", full):
                self._complete(run)

    # --- The acquisition --------------------------------------------------------

    def _begin(self, t: float) -> None:
        """Start one attempt. An unfinished one is given up."""
        if self._run is not None:
            self._run.ended = self._t
        self._replace(running=True, **self._due())
        number = len(self._acquisitions) + 1
        now = self.settings, self.own_numbers, self.signals
        self._run = self.acquisition(number, t, *now)
        self._acquisitions.append(self._run)
        self._scan_from = t
        self._event("start", new=number)

    def _due(self) -> dict[str, Any]:
        """Settings that waited for a start."""
        return {}

    def _next_trigger(self, run: Acquisition) -> tuple[float, Cause]:
        now, due = self.settings, inf
        after = max(self._scan_from, self._ready(run))
        if now.trigger_type == "EDGE" and now.source not in now.inputs:
            due = LINE.crosses(0.0, now.slope, after)
        elif now.trigger_type == "EDGE":
            signal = now.channel(now.source).sees(self.signals[now.source][-1][1])
            due = signal.crosses(now.level, now.slope, after)
        if now.sweep == "AUTO" and due > after + AUTO_WAIT_S:
            return after + AUTO_WAIT_S, "auto"
        return due, "trigger"

    def _ready(self, run: Acquisition) -> float:
        """From when a trigger counts."""
        return run.began if self.answers.early_trigger else run.ready

    def _trigger(self, run: Acquisition, by: Cause) -> None:
        run.triggered, run.by = self._t, by
        self._event("trigger", by, new=run.number)

    def _own(self, run: Acquisition, last: int) -> Piece:
        lack = round(max(0.0, run.ready - run.triggered) * run.settings.rate)
        return Piece(min(lack, last), last, run, run.triggered + run.settings.start_s)

    def _complete(self, run: Acquisition) -> None:
        own = self._own(run, run.settings.points)
        run.whole = own.first == 0
        self._end(run, "the record is full", (own,))
        if self.settings.sweep != "SING":
            self._begin(self._t + REARM_S)

    def _end(self, run: Acquisition, why: str, own: tuple[Piece, ...] = ()) -> None:
        """End an attempt. With pieces of its own it becomes the record in memory,
        with what they don't cover left as it was."""
        self._run, run.ended = None, self._t
        self._event("stop", why, new=run.number)
        if own:
            points, old = run.settings.points, self._memory
            first, last = own[0].first, own[-1].last
            behind = old.pieces if old else ()
            front = [replace(p, last=min(p.last, first)) for p in behind]
            rest = [
                replace(p, first=max(p.first, last), last=min(p.last, points))
                for p in behind
            ]
            pieces = (*front, *own, *rest)
            run.pieces = tuple(p for p in pieces if p.first < p.last)
            self._memory = run

    def _halt(self) -> bool:
        """Stop before the record is full. Whether a Single was still waiting."""
        run, points = self._run, self._run.settings.points
        since = self._t - run.began
        if run.triggered is not None:
            since = self._t - run.triggered - run.settings.start_s
        done = max(0, int(since * run.settings.rate + 1e-6))
        if run.triggered is not None:
            self._end(run, "cut short", (self._own(run, min(done, points)),))
            return False
        if self.settings.sweep != "SING":  # the last whole record stays
            self._end(run, "cut short")
            return False
        kept, own = self.answers.stopped_memory, ()
        if kept == "overwritten" and done:
            # Round and round until a trigger: the newest lap, then the one before.
            laps, last = divmod(done, points)
            lap_s = run.settings.length_s
            own = (Piece(0, last, run, run.began + laps * lap_s, laps * points),)
            if laps:
                t, sample = run.began + (laps - 1) * lap_s, (laps - 1) * points
                own += (Piece(last, points, run, t, sample),)
        self._end(run, "cut short", own)
        if kept == "nothing":
            self._memory = None
        return True

    def _start(self) -> None:
        if self._run is None:
            self._stale_until = self._t + self.answers.stale_s
        self._begin(self._t)

    def _start_key(self) -> None:
        if self._run is None:
            self._start()

    def _stop_key(self) -> None:
        if self._run is not None:
            self._halt()

    def _single(self) -> None:
        self._replace(sweep="SING")
        self._start()

    def _force(self) -> None:
        run = self._run
        waits = run is not None and run.triggered is None
        if waits and self._t >= self._ready(run) and self.settings.sweep != "AUTO":
            server = self._origin == "server"
            self._trigger(run, "force command" if server else "force key")
        else:
            self._event("ignored", "there's no wait to end")

    # --- Settings ---------------------------------------------------------------

    def _replace(
        self, channel: str | None = None, running: bool | None = None, **changes: Any
    ) -> bool:
        """Change settings, with whatever has to follow. True if any did."""
        old = self.settings
        if channel is None:
            new = replace(old, **changes)
        else:
            new = self._with_channel(old, channel, **changes)
        new = self._fitted(new, self._run is not None if running is None else running)
        for each in fields(new):
            before, after = getattr(old, each.name), getattr(new, each.name)
            if before != after:
                self._event("change", each.name, before, after)
        self.settings = new
        return new != old

    def _with_channel(self, settings: Any, name: str, **changes: Any) -> Any:
        old = settings.channel(name)
        new = replace(old, **changes)
        if new.probe != old.probe:
            gain = new.probe / old.probe
            new = replace(new, scale=old.scale * gain, offset=old.offset * gain)
            if settings.source == name:
                settings = replace(settings, level=settings.level * gain)
        most = new.most_offset
        new = replace(new, offset=min(max(new.offset, -most), most))
        at = self.channels.index(name)
        channels = (*settings.channels[:at], new, *settings.channels[at + 1 :])
        return replace(settings, channels=channels)

    def _fitted(self, new: Any, running: bool) -> Any:
        low, high = new.time_offsets
        if running and not low <= new.time_offset <= high:
            new = replace(new, time_offset=min(max(new.time_offset, low), high))
        if new.source in new.inputs:
            low, high = self._levels(new)
            new = replace(new, level=min(max(new.level, low), high))
        return new

    def _levels(self, settings: Any) -> tuple[float, float]:
        channel = settings.channel(settings.source)
        most = self.level_divisions * channel.scale
        return -most - channel.offset, most - channel.offset

    def _change(self, name: str, value: Any, channel: str | None = None) -> None:
        """One setting, once it's known to be right, and what it does to the scope."""
        run = self._run
        changed = self._replace(channel, **{name: value})
        if run is None:
            if name == "sweep" and self.answers.sweep_starts:
                self._start_key()
        elif changed and name in TRIGGER_SETTINGS:
            if run.triggered is None:
                run.settings = self.settings
                self._scan_from = max(self._scan_from, self._t)
        elif changed and (run.triggered is None or self.answers.fill_restarts):
            self._begin(self._t)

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
            if self.answers.recovers_by != "reopen":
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
            if self.answers.recovers_by == "nothing":
                return False
            self._recover()
            return True

    def stb(self) -> int:
        raise OSError(errno.EIO, f"READ_STB isn't known to work on a {self.family}")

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
        """Keep an error, on a scope that has a list of them."""

    def _command(self, text: str) -> None:
        header, _, rest = text.upper().partition(" ")
        query = header.endswith("?")
        self._event("query" if query else "write", text)
        try:
            reply = self._run_command(header.removesuffix("?"), query, rest)
        except _Refused as refused:
            self._queue(refused.args[0])
            self._event("refused", str(refused.args[0]))
        else:
            if reply is not None:
                data = reply if isinstance(reply, bytes) else f"{reply}\n".encode()
                takes = self.reply_delay_s + len(data) / self.bytes_per_s
                self._replies.append((self.clock() + takes, data))

    def _run_command(self, header: str, query: bool, rest: str) -> str | bytes | None:
        if ";" not in rest and (self.modelled or header == "*IDN"):
            for pattern, *forms in self.commands:
                found = pattern.fullmatch(header)
                if found and (form := forms[query]):
                    method, *fixed = form
                    args = rest.split(",") if rest else []
                    if not pattern.groups:
                        return getattr(self, method)(args, *fixed)
                    if (name := self.channel_word + found[1]) in self.channels:
                        return getattr(self, method)(args, *fixed, channel=name)
        raise _Refused(-113)

    @staticmethod
    def _one(args: list[str], words: Mapping[str, Any] | None) -> Any:
        """The only argument, as one of ``words`` or as a number with no unit."""
        if len(args) == 1:
            if words is None and NUMBER.fullmatch(args[0]):
                return float(args[0])
            if words is not None and args[0] in words:
                return words[args[0]]
        raise _Refused(-224)

    @staticmethod
    def _none(args: list[str]) -> None:
        if args:
            raise _Refused(-224)

    def _s_key(self, args: list[str], method: str) -> None:
        """A command that does what a key does."""
        self._none(args)
        getattr(self, method)()

    # --- The screen ---------------------------------------------------------------

    def _shown(self, record: Acquisition, name: str, points: np.ndarray) -> np.ndarray:
        """The record as the screen draws it, by the settings of now, with 100 points a
        division."""
        now, then, (lowest, highest) = self.settings, record.settings, record.ends
        t = now.time_offset + (points / 100 - now.divisions / 2) * now.time_scale
        at = np.rint((t - then.start_s) * then.rate).astype(int)
        inside = (at >= 0) & (at < then.points)
        step, origin, reference = now.channel(name).numbers(own=False)
        kept = record.at(name, at)
        volts = record.volts(name, kept)
        codes = np.clip(np.rint(volts / step) + origin + reference, lowest, highest)
        if then.channel(name).numbers(own=False) == (step, origin, reference):
            cut_off = (kept == lowest) | (kept == highest)
            codes = np.where(cut_off, kept, codes)
        return np.where(inside, codes, 0).astype(record.kind)

    # --- The panel and the power switch -------------------------------------------

    def _press(self, key: str) -> bool:
        """Whether the key does anything."""
        if not self._powered:
            raise ValueError("the scope has no power")
        self._event("key", key)
        if self._keys_dead():
            self._event("ignored", "the keys are locked")
            return False
        return True

    def _keys_dead(self) -> bool:
        return self.locked

    def _panel_key(self, key: str, action: Callable[[], None]) -> None:
        with self._acting("panel"):
            if self._press(key):
                action()

    def panel_run_stop(self) -> None:
        key = self._start_key if not self.running else self._stop_key
        self._panel_key("Run/Stop", key)

    def panel_single(self) -> None:
        self._panel_key("Single", self._single)

    def panel_force(self) -> None:
        self._panel_key("Force", self._force)

    def panel_set(self, channel: str | None = None, **settings: Any) -> None:
        """Turn a knob or pick from a menu: the fields of ``Settings``, or with a
        channel those of ``Channel``."""
        for name, value in settings.items():
            with self._acting("panel"):
                if self._press(f"{channel or ''} {name} {value}".strip()):
                    try:
                        self._assign(name, value, channel)
                    except _Refused:
                        raise ValueError(f"the scope has no {name} {value}") from None

    def switch_off(self) -> None:
        with self._acting("power"):
            if self._powered:
                self._event("power", "off")
                if self._run is not None:
                    self._end(self._run, "no power")
                if not self._unplugged:
                    self._disconnect()
                self._powered = False

    def switch_on(self) -> None:
        with self._acting("power"):
            if not self._powered:
                self._powered = True
                self._event("power", "on")
                if not self.keeps_settings:
                    self.settings = self.factory()
                self._power_up()

    def power_cycle(self) -> None:
        self.switch_off()
        self.switch_on()
