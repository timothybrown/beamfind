"""Siglent's SPD3303X, SPD3303X-E, SPD1305X and SPD1168X supplies over USB, simulated from
Siglent's quick start, for the last two from their user manual E03B, and from what owners have
reported. Nobody on the project has one.

**What the supply says about an output and what the output does can part.** An ``OUTPut``
that comes too soon changes only the first, and an over-current trip only the second. So a
test can ask for each: which outputs are ``live``, the ``status`` word, and what a ``meter``
at the terminals shows. No answer says anything about CH3.

**An SPD1305X and an SPD1168X have CH1 alone,** and other places in their status word: bit 5
is the 4-wire sense there, not CH2 (``Model``).

``Sides`` has a setting for each open question. Its defaults are the sides that are harder
for a driver. ``SIM_ASSUMPTIONS`` lists each behaviour with its page or its owner, in
``tests/sim/assumptions/siglent_spd.txt``.
"""

import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from math import exp
from typing import Any, Literal

from beamfind.sim.korad_ka import NOTHING, Load, _up_to_now

ANSWER_S = 0.02
AFTER_SET_S, AFTER_ANSWER_S = 0.3, 0.1  # an OUTPut that comes sooner is too soon
# With nothing connected, 32 V are down to 0.5 V after a second.
CAPACITOR_F, BLEED_OHMS = 470e-6, 530.0


@dataclass(frozen=True)
class Model:
    """The step of its volts and amps, the most that it takes of each, its outputs, and how old
    what it says that it measures can be."""

    step: str = "0.001"
    volts: str = "32"
    amps: str = "3.2"
    outputs: tuple[str, ...] = ("CH1", "CH2", "CH3")
    renews_s: float = 0.0


MODELS = {
    "SPD3303X": Model(),
    "SPD3303X-E": Model(step="0.01"),
    "SPD1305X": Model(volts="30", amps="5", outputs=("CH1",), renews_s=0.34),
    "SPD1168X": Model(volts="16", amps="8", outputs=("CH1",), renews_s=0.34),
}
NO_ERROR = "0 No Error"

_SETPOINT = re.compile(
    r"(CH[12]):(VOLT(?:AGE)?|CURR(?:ENT)?)(?:\?| (\d+\.?\d*|\.\d+))", re.IGNORECASE
)
_SWITCH = re.compile(r"OUTP(?:UT)? (CH[123]),(ON|OFF)", re.IGNORECASE)
_MEASURE = re.compile(
    r"MEAS(?:URE)?:(VOLT(?:AGE)?|CURR(?:ENT)?|POWER?)\? (CH[12])", re.IGNORECASE
)
_SYSTEM = re.compile(
    r"SYST(?:EM)?:(ERR(?:OR)?|VERS(?:ION)?|STAT(?:US)?)\?", re.IGNORECASE
)

Mode = Literal["independent", "series", "parallel"]
Origin = Literal["remote", "panel", "supply", "power"]


@dataclass(frozen=True)
class Sides:
    """What nobody can say of a real one. The first of each is the default."""

    # An OUTPut too soon after another message: only what the supply says changes
    too_soon: Literal["half", "taken"] = "half"
    # An OUTPut for what the supply already says about that output
    same_again: Literal["nothing", "acts"] = "nothing"
    # An OUTPut with a line feed behind it
    line_feed: Literal["taken", "ignored"] = "taken"
    measures_ch1: bool = True  # whether MEASure...? CH1 gets an answer
    series: Literal[0x0C, 0x00] = 0x0C  # the two mode bits in series
    after_trip: Literal["on", "off"] = "on"  # what the status says then
    digits: Literal[1, 4] = 1  # the fewest in the status word
    lock: Literal["keys", "remote too"] = "keys"  # what a lock stops


@dataclass(frozen=True)
class SimEvent:
    """One entry of the log. ``origin`` is who caused it.

    Kinds: ``set`` and ``ask`` (taken), ``half`` (an ``OUTPut`` that came too soon),
    ``ignored`` (it does nothing), ``unknown`` (the same, and an error is left), ``key``,
    ``dead key``, ``trip``, ``power``, and a ``change`` of what ``detail`` names, from
    ``old`` to ``new``.
    """

    t: float
    origin: Origin
    kind: str
    detail: str
    channel: str | None = None
    old: Any = None
    new: Any = None


@dataclass
class Output:
    """``on`` is whether it gives power, and ``says`` what the supply takes it for."""

    amps: Decimal
    volts: Decimal = Decimal(0)
    on: bool = False
    says: bool = False
    trips_at: Decimal | None = None  # None: no over-current shutoff
    load: Load = NOTHING
    # The timer: its steps of volts, amps and seconds that are left, the one that runs first,
    # and when that ends. It waits while the output is off, and has no end then.
    timer: bool = False
    steps: list[tuple[Decimal, Decimal, float]] = field(default_factory=list)
    due: float | None = None
    was: float = 0.0  # the volts at the terminals when something last changed
    changed_at: float = 0.0


class SimSiglentSPD:
    """A supply as the simulated USB port drives it (``beamfind.sim.kernel``). Give the port
    the same ``clock``.

    ``sides`` can be changed at any time. The ``panel_`` methods are a person's keys, and say
    whether the key did anything.
    """

    def __init__(
        self,
        model: str = "SPD3303X",
        *,
        serial: str = "1234567",
        firmware: str = "1.01.01.02.05",
        hardware: str = "V3.0",
        sides: Sides = Sides(),
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lock = threading.RLock()
        self.clock = clock
        self.model, self.serial = model, serial
        self.firmware, self.hardware = firmware, hardware
        what = MODELS[model]
        self.step, self.names = Decimal(what.step), what.outputs
        self.tops = {"volts": Decimal(what.volts), "amps": Decimal(what.amps)}
        self.renews_s = what.renews_s
        self.sides = sides
        self._log: list[SimEvent] = []
        self._unplugged = False
        self.stalled = False
        self.connection = 0
        self._answer: tuple[float, bytes] | None = None
        self._ready_for_switch = 0.0  # before this an OUTPut is too soon
        self._slide = Decimal("3.3")  # CH3's switch at the front
        self.loads = dict.fromkeys(self.names, NOTHING)
        self._power_up()

    def _power_up(self) -> None:
        self._powered, self.locked = True, False
        self.mode: Mode = "independent"
        self.sense = False  # the 4-wire one of a supply with one output
        self.error = NO_ERROR
        self._outputs = {
            name: Output(
                self.tops["amps"],
                volts=self._slide if name == "CH3" else Decimal(0),
                load=load,
            )
            for name, load in self.loads.items()
        }
        self._measured: dict[str, tuple[float, float]] = {}
        self._renewed = -1  # which of its measurements that was

    # --- What tests ask ---------------------------------------------------------

    @property
    @_up_to_now
    def log(self) -> list[SimEvent]:
        return self._log

    @_up_to_now
    def live(self) -> set[str]:
        """The outputs that give power."""
        return {name for name, output in self._outputs.items() if output.on}

    @property
    @_up_to_now
    def status(self) -> int:
        """The word that it would answer to SYSTem:STATus?."""
        return self._status()

    @_up_to_now
    def meter(self, name: str) -> tuple[float, float]:
        """The volts and amps at one output's terminals."""
        return self._terminals(self._outputs[name], self.clock())

    @_up_to_now
    def setpoints(self, name: str) -> tuple[Decimal, Decimal]:
        return self._outputs[name].volts, self._outputs[name].amps

    # --- The outputs ------------------------------------------------------------

    @staticmethod
    def _target(output: Output) -> tuple[float, float, bool]:
        """The volts and amps that it settles at, and whether the current limit holds it. It
        gives current and takes none."""
        load = output.load
        if not output.on:
            return load.volts, 0.0, False
        limit = float(output.amps)
        over = max(0.0, float(output.volts) - load.volts)
        drop = limit * load.ohms if limit else 0.0  # the most that it can keep up
        if over > drop:
            return load.volts + drop, limit, True
        return load.volts + over, over / load.ohms if over else 0.0, False

    def _terminals(self, output: Output, at: float) -> tuple[float, float]:
        """Rises are at once. Falls take as long as the capacitor at the output."""
        volts, amps, _ = self._target(output)
        ohms = output.load.ohms
        if output.was > volts and ohms:
            seconds = CAPACITOR_F / (1 / BLEED_OHMS + 1 / ohms)
            fallen = exp(-max(0.0, at - output.changed_at) / seconds)
            volts += (output.was - volts) * fallen
        return volts, amps

    def _renew(self, at: float) -> None:
        """What it measured last, before anything changes at this time."""
        if not self.renews_s or (nth := int(at / self.renews_s)) == self._renewed:
            return
        self._renewed, then = nth, nth * self.renews_s
        self._measured = {n: self._terminals(o, then) for n, o in self._outputs.items()}

    def _follows(self, name: str) -> bool:
        """Whether CH1 drives it, so that neither its commands nor its keys do anything."""
        return name == "CH2" and self.mode != "independent"

    def _status(self) -> int:
        modes = {"independent": 0x04, "parallel": 0x08, "series": self.sides.series}
        word = modes[self.mode] if len(self.names) > 1 else self.sense << 5
        for bit, name in enumerate(self.names[:2]):
            output = self._outputs[name]
            word |= self._target(output)[2] << bit
            word |= output.says << (4 + bit) | output.timer << (6 + bit)
        return word

    def _change(self, at: float, origin: Origin, name: str, **new: Any) -> None:
        """Change these of one output, and of CH2 what follows CH1 in series and in
        parallel. Then see to its timer and to its trip."""
        self._renew(at)
        output = self._outputs[name]
        output.was, output.changed_at = self._terminals(output, at)[0], at
        for key, value in new.items():
            if (old := getattr(output, key)) != value:
                setattr(output, key, value)
                event = SimEvent(at, origin, "change", key, name, old, value)
                self._log.append(event)
        if name == "CH1" and self.mode != "independent":
            shared = {"volts", "amps", "on", "says"} & new.keys()
            self._change(at, "supply", "CH2", **{key: new[key] for key in shared})
        self._pace(at, name)
        level = output.trips_at
        if output.on and level is not None and self._target(output)[1] >= float(level):
            self._log.append(SimEvent(at, "supply", "trip", "over-current", name))
            says = output.says and self.sides.after_trip == "on"
            self._change(at, "supply", name, on=False, says=says)

    # --- The timers -------------------------------------------------------------

    def _pace(self, at: float, name: str) -> None:
        """A step runs while its output is on, and waits while it's off."""
        output = self._outputs[name]
        runs = output.timer and output.on
        if not runs and output.due is None:
            return
        volts, amps, seconds = output.steps[0]
        if not runs:
            output.steps[0], output.due = (volts, amps, output.due - at), None
        elif output.due is None:
            output.due = at + seconds
            self._change(at, "supply", name, volts=volts, amps=amps)

    def _advance(self, now: float) -> None:
        """Each step of a timer ends at its own time, and the timer with the last one."""
        while due := [
            (output.due, name)
            for name, output in self._outputs.items()
            if output.due is not None and output.due <= now
        ]:
            at, name = min(due)
            output = self._outputs[name]
            output.due = None
            del output.steps[0]
            self._change(at, "supply", name, timer=bool(output.steps))

    # --- The link (SimDevice) ---------------------------------------------------

    @property
    def gone(self) -> bool:
        return self._unplugged or not self._powered

    @gone.setter
    @_up_to_now
    def gone(self, value: bool) -> None:
        """Pull the USB cable, or plug it in again. The outputs don't care."""
        if value and not self._unplugged:
            self._disconnect()
        self._unplugged = value

    def _disconnect(self) -> None:
        self.connection += 1
        self.stalled, self._answer = False, None

    @_up_to_now
    def handle(self, message: bytes) -> None:
        now, text = self.clock(), message.decode("latin-1")
        soon = now < self._ready_for_switch - 1e-6  # a sleep ends a hair early at times
        if "?" in text:
            reply = self._reply(text.strip())
            self._note(now, "unknown" if reply is None else "ask", text)
            busy_until = now + ANSWER_S + AFTER_ANSWER_S
            if reply:
                self._answer = now + ANSWER_S, reply.encode() + b"\n"
        else:
            self._take(now, text, soon)
            busy_until = now + AFTER_SET_S
        self._ready_for_switch = max(self._ready_for_switch, busy_until)

    def _note(
        self, at: float, kind: str, text: str, channel: str | None = None
    ) -> None:
        self._log.append(SimEvent(at, "remote", kind, text.strip(), channel))
        if kind == "unknown":
            self.error = "1 Unknown Command"

    def _reply(self, text: str) -> str | None:
        """Empty for a question that it knows and doesn't answer."""
        if text.upper() == "*IDN?":
            fields = "Siglent Technologies", self.model, self.serial, self.firmware
            return f"{', '.join(fields)},{self.hardware}"
        if found := _SYSTEM.fullmatch(text):
            what = found[1][:4].upper()
            if what == "STAT":
                return f"0x{self._status():0{self.sides.digits}x}"
            said = self.firmware if what == "VERS" else self.error
            self.error = self.error if what == "VERS" else NO_ERROR
            return said
        found = _MEASURE.fullmatch(text)
        if found and found[2].upper() in self.names:
            what, name = found[1][0].upper(), found[2].upper()
            if name == "CH1" and not self.sides.measures_ch1:
                return ""
            self._renew(self.clock())
            now = self._terminals(self._outputs[name], self.clock())
            volts, amps = self._measured.get(name, now)
            value = {"V": volts, "C": amps, "P": volts * amps}[what]
            return f"{Decimal(value).quantize(self.step):.3f}"
        found = _SETPOINT.fullmatch(text)
        if found and found[3] is None and found[1].upper() in self.names:
            output = self._outputs[found[1].upper()]
            return f"{output.volts if found[2][0] in 'Vv' else output.amps:.3f}"
        return None

    def _take(self, at: float, text: str, soon: bool) -> None:
        """Carry out what isn't a question."""
        found = _SWITCH.fullmatch(text.strip()) or _SETPOINT.fullmatch(text.strip())
        if found is None or found[1].upper() not in self.names:
            return self._note(at, "unknown", text)
        name = found[1].upper()
        if self.locked and self.sides.lock == "remote too":
            return self._note(at, "ignored", text, name)
        follows = self._follows(name)
        if found.re is _SETPOINT:
            key = "volts" if found[2][0] in "Vv" else "amps"
            value = Decimal(found[3]).quantize(self.step)
            if follows or value > self.tops[key]:
                return self._note(at, "ignored", text, name)
            self._note(at, "set", text, name)
            return self._change(at, "remote", name, **{key: value})
        on = found[2].upper() == "ON"
        if follows or (text.endswith("\n") and self.sides.line_feed == "ignored"):
            return self._note(at, "ignored", text, name)
        if soon and self.sides.too_soon == "half":
            self._note(at, "half", text, name)
            return self._change(at, "remote", name, says=on)
        self._note(at, "set", text, name)
        if self._outputs[name].says != on or self.sides.same_again == "acts":
            self._change(at, "remote", name, says=on, on=on)
        return None

    def next_transfer(self, max_len: int) -> tuple[bytes, bool] | None:
        with self._lock:
            if self._answer is None or self.reply_pending():
                return None
            at, data = self._answer
            self._answer = (at, data[max_len:]) if data[max_len:] else None
            return data[:max_len], self._answer is None

    def reply_pending(self) -> bool:
        answer = self._answer
        return answer is not None and answer[0] > self.clock()

    def on_unanswered_read(self) -> None:
        self.stalled = True

    def on_open(self) -> bool:
        self.stalled, self._answer = False, None
        return True

    def clear(self) -> bool:
        return False

    def stb(self) -> int:
        return 0

    # --- At the bench -----------------------------------------------------------

    def _key(self, name: str) -> bool:
        works = self._powered and not self.locked
        kind = "key" if works else "dead key"
        self._log.append(SimEvent(self.clock(), "panel", kind, name))
        return works

    @_up_to_now
    def panel_lock(self) -> None:
        """A long press of the lock key, which locks every other one or frees them."""
        self.locked = not self.locked

    @_up_to_now
    def panel_output(self, name: str) -> bool:
        """An output's own key. It goes by what the output does, as its light."""
        if works := self._key(name) and not self._follows(name):
            on = not self._outputs[name].on
            self._change(self.clock(), "panel", name, on=on, says=on)
        return works

    @_up_to_now
    def panel_sense(self) -> bool:
        """The Vsense key of a supply with one output."""
        if works := self._key("Vsense"):
            self.sense = not self.sense
        return works

    @_up_to_now
    def panel_all(self) -> bool:
        """The ALL ON/OFF key."""
        if works := self._key("ALL"):
            on = not any(output.on for output in self._outputs.values())
            for name in self._outputs:
                if not self._follows(name):
                    self._change(self.clock(), "panel", name, on=on, says=on)
        return works

    @_up_to_now
    def panel_set(self, name: str, **settings: float | None) -> bool:
        """The ``volts`` and ``amps`` of CH1 or CH2, and ``trips_at``, the over-current
        shutoff, with None to end it."""
        if works := self._key(f"{name} settings") and not self._follows(name):
            new = {
                key: None if value is None else Decimal(str(value)).quantize(self.step)
                for key, value in settings.items()
            }
            self._change(self.clock(), "panel", name, **new)
        return works

    @_up_to_now
    def panel_mode(self, mode: Mode) -> bool:
        """The Ser or the Para key. CH2 then follows CH1, and no timer runs."""
        if works := self._key(mode):
            now, first = self.clock(), self._outputs["CH1"]
            for name in ("CH1", "CH2") if mode != "independent" else ():
                self._change(now, "panel", name, timer=False)
            event = SimEvent(now, "panel", "change", "mode", None, self.mode, mode)
            self._log.append(event)
            self.mode = mode
            same = {key: getattr(first, key) for key in ("volts", "amps", "on", "says")}
            self._change(now, "panel", "CH1", **same)  # which CH2 takes over
        return works

    @_up_to_now
    def panel_timer(self, name: str, *steps: tuple[float, float, float]) -> bool:
        """Start a timer with up to five steps of volts, amps and seconds, or with none
        end the one that's on."""
        works = self._key("TIMER") and self.mode == "independent"
        if works:
            output, now = self._outputs[name], self.clock()
            self._change(now, "panel", name, timer=False)
            output.steps = [(Decimal(str(v)), Decimal(str(a)), s) for v, a, s in steps]
            self._change(now, "panel", name, timer=bool(steps))
        return works

    @_up_to_now
    def panel_slide(self, volts: Literal["2.5", "3.3", "5"]) -> None:
        """CH3's switch, which no lock reaches."""
        self._slide = Decimal(volts)
        self._change(self.clock(), "panel", "CH3", volts=self._slide)

    @_up_to_now
    def connect(self, name: str, load: Load) -> None:
        """Connect something else to an output's terminals, or ``NOTHING``."""
        self.loads[name] = load
        self._change(self.clock(), "panel", name, load=load)

    @_up_to_now
    def mains(self, on: bool) -> None:
        """Its power switch, which always works. On while it's on is off and on again."""
        now = self.clock()
        self._log.append(SimEvent(now, "power", "power", "on" if on else "off"))
        for name in self._outputs:
            self._change(now, "power", name, on=False, says=False, timer=False)
        if self._powered:
            self._disconnect()
        self._powered = False
        if on:
            self._power_up()
