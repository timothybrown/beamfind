"""Korad's KA3005P family on a serial line, simulated from what others have written.

Nobody on the project has one. The makers' command sheets say little, so most of this is
what owners have reported, or a guess. ``SIM_ASSUMPTIONS`` is the list of all of it, with
where each comes from, in ``tests/sim/assumptions/korad_ka.txt``.

A set gets no answer, and "on" is one bit of one bare byte. So ``SimKoradKA`` keeps four
things apart, and a test can ask for each: what it was ``told``, whether it's ``on``, the
``status`` that it answers, and what a ``meter`` at its terminals would show.

``Sides`` has a setting for each open question. Its defaults are the sides that are harder
for a driver. ``BadLine`` is what a poor cable does, and is off by default.
"""

import functools
import heapq
import random
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal
from math import exp, inf
from typing import Any, Literal

from beamfind.transports.serial import LineSettings

BYTE_S = 10 / 9600
CHARACTER_GAP_S = 0.010  # with no byte for this long, a command is over
ANSWER_S = 0.020
AFTER_SET_S = 0.5
AFTER_ANSWER_S = 0.080
SIXTH_BYTE_S = 0.050
SECOND_PART_S = 0.045
NAME_HELD_S = 2.0
KEYS_BACK_S = 20.0
START_S = 1.0
LINK_RESET_S = 0.5
# What empties the output with nothing connected within half a second.
CAPACITOR_F = 330e-6
BLEED_OHMS = 300.0

# Each model's maker, volts and amps.
MODELS = {
    "KA3003P": ("KORAD", 30, 3),
    "KA3005P": ("KORAD", 30, 5),
    "KA6003P": ("KORAD", 60, 3),
    "320-KA3005P": ("RND", 30, 5),
    "72-2535": ("TENMA", 30, 3),
    "72-2540": ("TENMA", 30, 5),
    "72-2550": ("TENMA", 60, 3),
}
_STEPS = {"volts": Decimal("0.01"), "amps": Decimal("0.001")}
_SETPOINT = re.compile(r"([VI])SET1:([0-9]*\.?[0-9]*)")
_WHOLE = re.compile(r"VSET1:[0-9]{1,2}\.[0-9]{2}|ISET1:[0-9]\.[0-9]{3}")
_NUMBERED = re.compile(r"(OUT|OCP|OVP|BEEP)([01])|(RCL|SAV)([1-5])")

Origin = Literal["computer", "panel", "supply", "power"]


@dataclass(frozen=True)
class Sides:
    """What nobody can say of a real one. The first of each is the default."""

    # A command within 0.5 s of a set, or before 80 ms after an answer
    too_soon: Literal["dropped", "taken"] = "dropped"
    # The byte after the answer to ISET1?: the sixth of the last *IDN?, a NUL or none
    after_iset: Literal["name", "nul", "none"] = "name"
    status_after_trip: Literal[0xFF, 0x30] = 0xFF
    # What the output does when a trip is cleared
    trip_cleared: Literal["on", "off"] = "on"
    # What VOUT1? answers while the output is off
    volts_while_off: Literal["zero", "terminals"] = "zero"
    name_once: bool = False  # *IDN? is answered only once after each power-up
    name_in_parts: bool = False
    # Several *IDN? within 2 s of a set: answered together, only one, or each by itself
    names_after_set: Literal["joined", "one", "each"] = "joined"
    # What the output does at a new setpoint while it's on
    set_while_on: Literal["on", "off"] = "on"
    # A command that was cut in the middle
    cut_command: Literal["acts", "ignored"] = "acts"
    port_opened: Literal["nothing", "reset"] = "nothing"
    keys: Literal["dead", "work"] = "dead"  # while a program talks to it
    mains_off: Literal["port stays", "port goes"] = "port stays"


@dataclass(frozen=True)
class BadLine:
    """What the line does by chance: ``lost`` and ``late`` for each answer, ``dropped``
    for each command. ``strays`` come so many times a second, each as up to ``burst`` of
    one and the same byte of ``stray_bytes``."""

    lost: float = 0.0
    late: float = 0.0
    dropped: float = 0.0
    strays: float = 0.0
    stray_bytes: bytes = b"\x00"
    burst: int = 1


@dataclass(frozen=True)
class Load:
    """What's connected: ``ohms``, in series with ``volts`` of its own for a battery."""

    ohms: float = inf
    volts: float = 0.0


NOTHING = Load()
SHORT = Load(0.0)


@dataclass(frozen=True)
class SimEvent:
    """One entry of the log. ``origin`` is who caused it.

    Kinds: ``command`` (it was taken), ``dropped`` (it came too soon, or the line lost
    it), ``unheard`` (nobody was there to hear it), ``unknown``, ``refused`` (a setpoint
    that it can't have), ``lost`` and ``late`` (an answer), ``key``, ``dead key``,
    ``trip``, ``power``, and a ``change`` of what ``detail`` names, from ``old`` to
    ``new``.
    """

    t: float
    origin: Origin
    kind: str
    detail: str
    old: Any = None
    new: Any = None


def _up_to_now[**P, R](method: Callable[P, R]) -> Callable[P, R]:
    """One caller at a time, after everything that was due has happened."""

    @functools.wraps(method)
    def call(*args: P.args, **kwargs: P.kwargs) -> R:
        self: Any = args[0]
        with self._lock:
            self._advance(self.clock())
            return method(*args, **kwargs)

    return call


class SimKoradKA:
    """A supply as the simulated serial port drives it (``SimLineDevice``).

    ``serial=None`` is an older one, whose name has no serial number. Give the port the
    same ``clock``. ``sides`` and ``line`` can be changed at any time, and ``seed`` gives
    the same chances again. The ``panel_`` methods are a person's keys and say whether the
    key did anything.
    """

    def __init__(
        self,
        model: str = "KA3005P",
        *,
        serial: str | None = "1234567",
        firmware: str | None = None,
        sides: Sides = Sides(),
        line: BadLine = BadLine(),
        seed: int = 0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lock = threading.RLock()
        self.clock = clock
        maker, volts, amps = MODELS[model]
        firmware = firmware or ("V2.0" if serial is None else "V5.8")
        space = "" if serial is None and maker == "KORAD" else " "
        self.name = space.join((maker, model, firmware))
        if serial is not None:
            self.name += f" SN:{serial}"
        self.tops = {"volts": volts + 1, "amps": Decimal(amps) + Decimal("0.1")}
        self.sides = sides
        self.line = line
        self.log: list[SimEvent] = []
        self._chance = random.Random(seed)
        self._next_stray = inf
        self._told: bool | None = None
        self._memories = [[Decimal("12.00"), Decimal("1.000")] for _ in range(5)]
        self._load = NOTHING
        self._was = 0.0  # the volts at the terminals when something last changed
        self._changed_at = clock()
        self._unplugged = False
        self._power_up()
        self._ready_at = clock()  # it has been on for a while

    def _power_up(self) -> None:
        self._powered = True
        self._ready_at = self.clock() + START_S
        self._on = self._ocp = self._ovp = False
        self._beep = True
        self._tripped: Literal["ocp", "ovp"] | None = None
        self._comes_back = False  # once the trip is cleared
        self._selected = 0
        self._volts, self._amps = self._memories[0]
        self._named = False
        self._sixth = b"\x00"
        self._last_talk = -inf
        self._forget()

    def _forget(self) -> None:
        """What the link had under way is lost."""
        self._partial = b""
        self._began = self._over_at = 0.0
        self._sent: list[tuple[float, int, bytes]] = []
        self._count = 0
        self._deaf: list[tuple[float, float]] = []  # when it drops what comes
        self._last_set = self._names_end = -inf

    # --- What tests ask ---------------------------------------------------------

    @property
    @_up_to_now
    def told(self) -> bool | None:
        """What the last OUT1 or OUT0 said that anybody sent, taken or not."""
        return self._told

    @property
    @_up_to_now
    def on(self) -> bool:
        """Whether it gives power."""
        return self._on

    @property
    @_up_to_now
    def status(self) -> int:
        """The byte that it would answer to STATUS?."""
        return self._status()

    @property
    @_up_to_now
    def meter(self) -> tuple[float, float]:
        """The volts and amps at its terminals."""
        return self._terminals(self.clock())

    @property
    @_up_to_now
    def setpoints(self) -> tuple[Decimal, Decimal]:
        return self._volts, self._amps

    # --- The output -------------------------------------------------------------

    def _target(self) -> tuple[float, float, bool]:
        """The volts and amps that it settles at, and whether the current limit holds
        it. It gives current and takes none."""
        load = self._load
        if not self._on:
            return load.volts, 0.0, False
        limit = float(self._amps)
        over = max(0.0, float(self._volts) - load.volts)
        drop = limit * load.ohms if limit else 0.0  # the most that it can keep up
        if over > drop:
            return load.volts + drop, limit, True
        return load.volts + over, over / load.ohms if over else 0.0, False

    def _terminals(self, at: float) -> tuple[float, float]:
        """Rises are at once. Falls take as long as the capacitor at the output."""
        volts, amps, _ = self._target()
        ohms = self._load.ohms
        if self._was > volts and ohms:
            seconds = CAPACITOR_F / (1 / BLEED_OHMS + 1 / ohms)
            fallen = exp(-max(0.0, at - self._changed_at) / seconds)
            volts += (self._was - volts) * fallen
        return volts, amps

    def _status(self) -> int:
        if self._tripped:
            return self.sides.status_after_trip
        steady = not self._target()[2]
        bits = (steady, 0, 0, 0, self._beep, self._ocp, self._on, self._ovp)
        return sum(1 << n for n, bit in enumerate(bits) if bit)

    def _change(self, at: float, origin: Origin, **changes: Any) -> None:
        """Change these, and trip if that's what follows."""
        self._was, self._changed_at = self._terminals(at)[0], at
        for name, new in changes.items():
            old = getattr(self, f"_{name}")
            if old != new:
                setattr(self, f"_{name}", new)
                self.log.append(SimEvent(at, origin, "change", name, old, new))
        volts, _, limited = self._target()
        if self._on and self._ocp and limited:
            self._trip(at, "ocp")
        elif self._on and self._ovp and volts > float(self._volts) + 0.005:
            self._trip(at, "ovp")

    def _trip(self, at: float, which: Literal["ocp", "ovp"]) -> None:
        self.log.append(SimEvent(at, "supply", "trip", which))
        self._comes_back = self._on
        self._change(at, "supply", tripped=which, on=False)

    def _set(self, at: float, origin: Origin, name: str, value: Decimal) -> None:
        """A setpoint, which goes into the selected memory too."""
        self._memories[self._selected][name == "amps"] = value
        stays = self._on and (origin == "panel" or self.sides.set_while_on == "on")
        self._change(at, origin, **{name: value, "on": stays})

    def _recall(self, at: float, origin: Origin, number: int) -> None:
        """A key turns the output off, and a command may turn it on."""
        self._selected = number - 1
        volts, amps = self._memories[self._selected]
        on = origin == "computer" and not self._tripped
        self._change(at, origin, volts=volts, amps=amps, on=on)

    def _protect(
        self, at: float, origin: Origin, which: Literal["ocp", "ovp"], on: bool
    ) -> None:
        """Turn OCP or OVP on or off, which clears its trip."""
        changes: dict[str, Any] = {which: on}
        if self._tripped == which and not on:
            on_again = self._comes_back and self.sides.trip_cleared == "on"
            changes |= {"tripped": None, "on": on_again}
        self._change(at, origin, **changes)
        if which == "ovp" and on and origin == "computer" and not self._tripped:
            self._trip(at, "ovp")

    # --- The line ---------------------------------------------------------------

    @property
    def gone(self) -> bool:
        """Whether its port isn't there. The output doesn't care."""
        goes = self.sides.mains_off == "port goes"
        return self._unplugged or (goes and not self._powered)

    @gone.setter
    @_up_to_now
    def gone(self, value: bool) -> None:
        self._unplugged = value
        if value:
            self._forget()

    def line_settings_match(self, settings: LineSettings) -> bool:
        words = settings.parity, settings.flow_control
        numbers = settings.baud, settings.data_bits, settings.stop_bits
        return words == ("none", "none") and numbers == (9600, 8, 1)

    @_up_to_now
    def port_opened(self, now: float) -> None:
        self._next_stray = inf
        if self.sides.port_opened == "reset" and self._powered:
            self._forget()
            self._ready_at = max(self._ready_at, now + LINK_RESET_S)

    @_up_to_now
    def receive_bytes(self, data: bytes, now: float) -> None:
        if not self._powered or now < self._ready_at:
            self._hear_out(data)
            self._note(now, "unheard", data)
            return
        self._began = self._began if self._partial else now
        self._partial += data
        self._over_at = now + CHARACTER_GAP_S
        self._last_talk = now

    @_up_to_now
    def output(self, now: float, settings: LineSettings) -> bytes:
        self._stray(now)
        data = b""
        while self._sent and self._sent[0][0] <= now:
            data += heapq.heappop(self._sent)[2]
        return data if self.line_settings_match(settings) else b""

    def _stray(self, now: float) -> None:
        """What the line brings in by itself, from the first read on."""
        line = self.line
        if not line.strays:
            self._next_stray = inf
        elif self._next_stray == inf:
            self._next_stray = now + self._chance.expovariate(line.strays)
        while self._next_stray <= now:
            at, byte = self._next_stray, self._chance.choice(line.stray_bytes)
            for _ in range(self._chance.randint(1, line.burst)):
                self._send(at, bytes([byte]))
                at += self._chance.uniform(0.05, 0.5)
            self._next_stray += self._chance.expovariate(line.strays)

    def _happens(self, chance: float) -> bool:
        return chance > 0 and self._chance.random() < chance

    def _note(self, at: float, kind: str, data: bytes) -> None:
        text = data.decode("ascii", "backslashreplace")
        self.log.append(SimEvent(at, "computer", kind, text))

    def _advance(self, now: float) -> None:
        """A command has no end of its own: it's over when no more comes."""
        if self._partial and self._over_at <= now:
            data, self._partial = self._partial, b""
            self._command(data, self._began, self._over_at)

    def _hear_out(self, data: bytes) -> None:
        if data in (b"OUT0", b"OUT1"):
            self._told = data == b"OUT1"

    def _command(self, data: bytes, began: float, at: float) -> None:
        self._hear_out(data)
        deaf = any(start <= began < end for start, end in self._deaf)
        self._deaf = [span for span in self._deaf if span[1] > at]
        if self._happens(self.line.dropped) or (
            deaf and self.sides.too_soon == "dropped"
        ):
            self._note(at, "dropped", data)
            return
        text = data.decode("ascii", "backslashreplace")
        if text == "*IDN?":
            self._note(at, "command", data)
            self._say_name(at)
        elif (reply := self._reply(text)) is not None:
            self._note(at, "command", data)
            end = self._say(at + ANSWER_S, reply)
            self._deaf.append((at, end + AFTER_ANSWER_S))
        elif self._act(text, data, at):
            self._last_set = at
            self._deaf.append((at, at + AFTER_SET_S))
        else:
            self._note(at, "unknown", data)

    def _reply(self, text: str) -> list[tuple[float, bytes]] | None:
        """The parts of an answer, each with its pause before it."""
        volts, amps = self._terminals(self._over_at)
        if not self._on and self.sides.volts_while_off == "zero":
            volts = 0.0
        match text:
            case "STATUS?":
                return [(0, bytes([self._status()]))]
            case "VSET1?":
                return [(0, b"%05.2f" % self._volts)]
            case "VOUT1?":
                return [(0, b"%05.2f" % volts)]
            case "IOUT1?":
                return [(0, b"%05.3f" % amps)]
            case "ISET1?":
                sixth = {"name": self._sixth, "nul": b"\x00", "none": b""}
                late = SIXTH_BYTE_S, sixth[self.sides.after_iset]
                return [(0, b"%05.3f" % self._amps), late]
        return None

    def _say_name(self, at: float) -> None:
        if self.sides.name_once and self._named:
            return
        name = self.name.encode("ascii")
        parts = [(0.0, name)]
        if self.sides.name_in_parts:
            parts = [(0.0, name[:-2]), (SECOND_PART_S, name[-2:])]
        start = at + ANSWER_S
        held = (
            self.sides.names_after_set != "each" and at < self._last_set + NAME_HELD_S
        )
        if held:
            waiting = at < self._names_end
            if waiting and self.sides.names_after_set == "one":
                self._note(at, "lost", b"*IDN?")
                return
            start = max(self._last_set + NAME_HELD_S, self._names_end)
        self._named, self._sixth = True, name[5:6]
        self._names_end = self._say(start, parts)
        self._deaf.append((start if held else at, self._names_end + AFTER_ANSWER_S))

    def _say(self, at: float, parts: list[tuple[float, bytes]]) -> float:
        """Send an answer, and return when it's over."""
        lost, late = (self._happens(c) for c in (self.line.lost, self.line.late))
        delay = self._chance.uniform(0.1, 2.0) if late else 0.0
        text = b"".join(data for _, data in parts)
        if lost or late:
            self._note(at, "lost" if lost else "late", text)
        for pause, data in parts:
            at += pause if data else 0
            for byte in data:
                if not lost:
                    self._send(at + delay, bytes([byte]))
                at += BYTE_S
        return at

    def _send(self, at: float, byte: bytes) -> None:
        self._count += 1  # keeps bytes of the same moment in order
        heapq.heappush(self._sent, (at, self._count, byte))

    def _act(self, text: str, data: bytes, at: float) -> bool:
        """Carry out a set. False if it isn't one."""
        if found := _SETPOINT.fullmatch(text):
            if self.sides.cut_command == "ignored" and not _WHOLE.fullmatch(text):
                return False
            name = "volts" if found[1] == "V" else "amps"
            value = Decimal("0" + found[2]).quantize(_STEPS[name], ROUND_DOWN)
            if value > self.tops[name]:
                self._note(at, "refused", data)
            else:
                self._note(at, "command", data)
                self._set(at, "computer", name, value)
            return True
        if not (found := _NUMBERED.fullmatch(text)):
            return False
        self._note(at, "command", data)
        switch, on = found[1], found[2] == "1"
        if switch == "OUT":
            self._change(at, "computer", on=on and not self._tripped)
        elif switch == "BEEP":
            self._change(at, "computer", beep=on)
        elif switch:
            self._protect(at, "computer", "ocp" if switch == "OCP" else "ovp", on)
        elif found[3] == "RCL":
            self._recall(at, "computer", int(found[4]))
        else:
            self._memories[int(found[4]) - 1] = [self._volts, self._amps]
        return True

    # --- At the bench -----------------------------------------------------------

    def _key(self, name: str) -> bool:
        now = self.clock()
        works = self._powered and now >= self._ready_at
        if self.sides.keys == "dead":
            works = works and now >= self._last_talk + KEYS_BACK_S
        kind = "key" if works else "dead key"
        self.log.append(SimEvent(now, "panel", kind, name))
        return works

    @_up_to_now
    def panel_output(self) -> bool:
        if works := self._key("output"):
            on = not self._on and not self._tripped
            self._change(self.clock(), "panel", on=on)
        return works

    @_up_to_now
    def panel_knob(self, name: Literal["volts", "amps"], value: float) -> bool:
        new = Decimal(str(value)).quantize(_STEPS[name])
        if not 0 <= new <= self.tops[name]:
            raise ValueError(f"it has no {value} {name}")
        if works := self._key(name):
            self._set(self.clock(), "panel", name, new)
        return works

    @_up_to_now
    def panel_memory(self, number: Literal[1, 2, 3, 4]) -> bool:
        if works := self._key(f"M{number}"):
            self._recall(self.clock(), "panel", number)
        return works

    @_up_to_now
    def panel_protection(self, which: Literal["ocp", "ovp"]) -> bool:
        """The OCP or the OVP key, which also clears its trip."""
        if works := self._key(which):
            on = not getattr(self, f"_{which}")
            self._protect(self.clock(), "panel", which, on)
        return works

    @_up_to_now
    def connect(self, load: Load) -> None:
        """Connect something else to its terminals, or ``NOTHING``."""
        self._change(self.clock(), "panel", load=load)

    @_up_to_now
    def switch_off(self) -> None:
        """At its mains switch, which always works."""
        now = self.clock()
        self.log.append(SimEvent(now, "power", "power", "off"))
        self._change(now, "power", on=False, tripped=None)
        self._forget()
        self._powered = False

    @_up_to_now
    def switch_on(self) -> None:
        if not self._powered:
            self.log.append(SimEvent(self.clock(), "power", "power", "on"))
            self._power_up()
