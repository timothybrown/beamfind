"""OWON's SPE supplies on their USB cable, simulated from OWON's two manuals and from what
owners have reported. Nobody on the project has one.

A set gets no answer, or ``ERR`` if the supply refuses it. After a trip the output is off,
and nobody has written what ``OUTP?`` says then. So a test can ask for both: whether it's
``on``, and which way its ``switch`` is by its own word.

``Sides`` has a setting for each open question. Its defaults are the sides that are harder
for a driver. ``SIM_ASSUMPTIONS`` lists each behaviour with its page or its owner, in
``tests/sim/assumptions/owon_spe.txt``.
"""

import heapq
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from math import exp, inf
from typing import Any, Literal

from beamfind.sim.korad_ka import NOTHING, Load, Origin, SimEvent, _up_to_now
from beamfind.transports.serial import LineSettings

BYTE_S = 10 / 115200
ANSWER_S = 0.005
AFTER_SET_S, AFTER_ANSWER_S = 0.3, 0.1  # a command that comes sooner is too soon
RENEWED_S = 0.3  # how often it measures
RISE_S = 1.5
START_S = 2.0
# What empties the output with nothing connected within a second.
CAPACITOR_F, BLEED_OHMS = 470e-6, 400.0

MODELS = {
    "SPE3051": (30, 5),
    "SPE3102": (30, 10),
    "SPE3103": (30, 10),
    "SPE6053": (60, 5),
    "SPE6102": (60, 10),
    "SPE6103": (60, 10),
    "DC310S": (30, 10),  # Kiprim's
}
_STEPS = {"volts": Decimal("0.01"), "amps": Decimal("0.001")}
_SETTING = re.compile(r"(VOLT|CURR)(:LIM)?(?: (\d+\.?\d*)|\?)")
# It takes each word long or short, in any case (PM pp. 1, 2).
_WORDS = re.compile(r"\b(MEAS|VOLT|CURR|POW|OUTP|LIM)(?:URE|AGE|ENT|ER|UT|IT)\b")
_NAMES = {
    ("VOLT", None): "volts",
    ("CURR", None): "amps",
    ("VOLT", ":LIM"): "ovp",
    ("CURR", ":LIM"): "ocp",
}


@dataclass(frozen=True)
class Sides:
    """What nobody can say of a real one. The first of each is the default."""

    # What OUTP? says, and what stands between the values of an answer with several
    switch_says: Literal["words", "digits"] = "words"
    between: Literal[",", " "] = ","
    # What OUTP? says after a trip, until it's told or pressed off
    after_trip: Literal["on", "off"] = "on"
    # What takes the sign of a trip away
    trip_ends: Literal["an on", "an off"] = "an on"
    info: bool = True  # whether it knows MEAS:ALL:INFO?
    # Whether a new over-current level trips it while current flows
    level_trips: bool = True
    # A command that comes too soon: ERR and nothing done, or taken
    too_soon: Literal["refused", "taken"] = "refused"


class SimOwonSPE:
    """A supply as the simulated serial port drives it (``SimLineDevice``). Give the port the
    same ``clock``. ``sides`` can be changed at any time. The ``panel_`` methods are a
    person's keys. ``spoil`` changes an answer on its way, or loses it with None."""

    def __init__(
        self,
        model: str = "SPE6103",
        *,
        serial: str = "1234567",
        firmware: str = "V5.2.0",
        sides: Sides = Sides(),
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lock = threading.RLock()
        self.clock = clock
        maker = "KIPRIM" if model.startswith("DC") else "OWON"
        self.name = f"{maker},{model},{serial},FV:{firmware}"
        volts, amps = map(Decimal, MODELS[model])
        self.tops = {"volts": volts, "amps": amps}
        self.tops |= {"ovp": volts + 2, "ocp": amps + Decimal("0.2")}
        self.sides = sides
        self.spoil: Callable[[str, bytes], bytes | None] = lambda asked, answer: answer
        self._log: list[SimEvent] = []
        self._volts, self._amps = Decimal(5), Decimal(1)
        self._ovp, self._ocp = self.tops["ovp"], self.tops["ocp"]
        self._load = NOTHING
        self._unplugged = False
        self._was, self._changed_at = 0.0, clock()
        self._before = 0.0, 0.0, 0  # what it had measured when something last changed
        self._power_up()
        self._ready_at = clock()  # it has been on for a while

    def _power_up(self) -> None:
        self._powered = True
        self._ready_at = self.clock() + START_S
        self._on = self._switch = False
        self._tripped: Literal["ovp", "ocp", "otp", "other"] | None = None
        self._forget()

    def _forget(self) -> None:
        """What the link had under way is lost."""
        self._partial = b""
        self._sent: list[tuple[float, int, bytes]] = []
        self._count = 0
        self._busy_until = -inf  # before this a command is too soon

    # What tests ask

    @property
    @_up_to_now
    def log(self) -> list[SimEvent]:
        return self._log

    @property
    @_up_to_now
    def on(self) -> bool:
        """Whether it gives power."""
        return self._on

    @property
    @_up_to_now
    def switch(self) -> bool:
        """Whether it says that it's on."""
        return self._switch

    @property
    @_up_to_now
    def tripped(self) -> str | None:
        return self._tripped

    @property
    @_up_to_now
    def meter(self) -> tuple[float, float]:
        """The volts and amps at its terminals."""
        return self._terminals(self.clock())

    @property
    @_up_to_now
    def setpoints(self) -> tuple[Decimal, Decimal]:
        return self._volts, self._amps

    # The output

    def _target(self) -> tuple[float, float, int]:
        """The volts and amps that it settles at, and its state (PM p. 7). It gives current
        and takes none."""
        load = self._load
        if not self._on:
            return load.volts, 0.0, 3 if self._tripped else 0
        limit = float(self._amps)
        over = max(0.0, float(self._volts) - load.volts)
        drop = limit * load.ohms if limit else 0.0  # the most that it can keep up
        if over > drop:
            return load.volts + drop, limit, 2
        return load.volts + over, over / load.ohms if over else 0.0, 1

    def _terminals(self, at: float) -> tuple[float, float]:
        """It rises evenly, and falls as the capacitor at the output empties."""
        volts, amps, _ = self._target()
        since, ohms = max(0.0, at - self._changed_at), self._load.ohms
        if self._was > volts and ohms:
            seconds = CAPACITOR_F / (1 / BLEED_OHMS + 1 / ohms)
            return volts + (self._was - volts) * exp(-since / seconds), amps
        if self._was < volts and self._on:
            share = min(1.0, since / RISE_S)
            return self._was + (volts - self._was) * share, amps * share
        return volts, amps

    def _measured(self, at: float) -> tuple[float, float, int]:
        """Its volts, amps and state as it last measured them."""
        last = at - at % RENEWED_S
        if last < self._changed_at:
            return self._before
        return *self._terminals(last), self._target()[2]

    def _change(self, at: float, origin: Origin, **changes: Any) -> None:
        """Change these, and trip if that's what follows."""
        self._before = self._measured(at)
        self._was, self._changed_at = self._terminals(at)[0], at
        for name, new in changes.items():
            old = getattr(self, f"_{name}")
            if old != new:
                setattr(self, f"_{name}", new)
                self._log.append(SimEvent(at, origin, "change", name, old, new))
        if "ocp" in changes and self.sides.level_trips and self._target()[1]:
            self._trip(at, "ocp")

    def _trip(self, at: float, which: Literal["ovp", "ocp", "otp", "other"]) -> None:
        self._log.append(SimEvent(at, "supply", "trip", which))
        stays = self._switch and self.sides.after_trip == "on"
        self._change(at, "supply", tripped=which, on=False, switch=stays)

    def _turn(self, at: float, origin: Origin, on: bool) -> None:
        ends = on or self.sides.trip_ends == "an off"
        tripped = None if ends else self._tripped
        self._change(at, origin, on=on, switch=on, tripped=tripped)

    # The line

    @property
    def gone(self) -> bool:
        """Its USB chip is inside, so the port goes with the power."""
        return self._unplugged or not self._powered

    @gone.setter
    @_up_to_now
    def gone(self, value: bool) -> None:
        self._unplugged = value
        if value:
            self._forget()

    def line_settings_match(self, settings: LineSettings) -> bool:
        words = settings.parity, settings.flow_control
        numbers = settings.baud, settings.data_bits, settings.stop_bits
        return words == ("none", "none") and numbers == (115200, 8, 1)

    def _advance(self, now: float) -> None:
        """It trips once the volts or the amps have come up to the level."""
        volts, amps, _ = self._target()
        due, rise = [], volts - self._was if self._on else 0.0
        for which, gives, level, over in (
            ("ovp", volts, float(self._ovp), volts - float(self._ovp) > 0),
            ("ocp", amps, float(self._ocp), amps >= float(self._ocp)),
        ):
            if self._on and over:
                begins, whole = (self._was, rise) if which == "ovp" else (0.0, gives)
                share = max(0.0, (level - begins) / whole) if rise > 0 else 0.0
                due.append((self._changed_at + RISE_S * share, which))
        if due and min(due)[0] <= now:
            self._trip(*min(due))

    @_up_to_now
    def receive_bytes(self, data: bytes, now: float) -> None:
        if now < self._ready_at:
            self._note(now, "unheard", data)
            return
        *whole, self._partial = (self._partial + data).split(b"\n")
        for line in whole:
            self._command(line, now, now)

    @_up_to_now
    def output(self, now: float, settings: LineSettings) -> bytes:
        data = b""
        while self._sent and self._sent[0][0] <= now:
            data += heapq.heappop(self._sent)[2]
        return data if self.line_settings_match(settings) else b""

    def _note(self, at: float, kind: str, data: bytes) -> None:
        text = data.decode("ascii", "backslashreplace")
        self._log.append(SimEvent(at, "computer", kind, text))

    def _command(self, data: bytes, began: float, at: float) -> None:
        asked = data.decode("ascii", "backslashreplace")
        text = _WORDS.sub(r"\1", asked.upper())
        soon = began < self._busy_until and self.sides.too_soon == "refused"
        answer = None if soon else self._answer(text)
        if answer is None and not soon and self._act(text, at):
            self._note(at, "command", data)
            self._busy_until = at + AFTER_SET_S
            return
        self._note(at, "refused" if answer is None else "command", data)
        if (
            told := self.spoil(asked, (answer or "ERR").encode() + b"\r\n")
        ) is not None:
            for nth, byte in enumerate(told):
                self._send(at + ANSWER_S + nth * BYTE_S, bytes([byte]))
        self._busy_until = at + ANSWER_S + len(told or b"") * BYTE_S + AFTER_ANSWER_S

    def _send(self, at: float, byte: bytes) -> None:
        self._count += 1  # keeps bytes of the same moment in order
        heapq.heappush(self._sent, (at, self._count, byte))

    def _answer(self, text: str) -> str | None:
        volts, amps, state = self._measured(self.clock())
        word = {"words": ("OFF", "ON"), "digits": ("0", "1")}[self.sides.switch_says]
        three = [f"{value:.3f}" for value in (volts, amps, volts * amps)]
        if (found := _SETTING.fullmatch(text)) and found[3] is None:
            return f"{getattr(self, f'_{_NAMES[found[1], found[2]]}'):.3f}"
        match text:
            case "*IDN?":
                return self.name
            case "OUTP?":
                return word[self._switch]
            case "MEAS:VOLT?" | "MEAS:CURR?" | "MEAS:POW?":
                return three[("VOLT", "CURR", "POW").index(text[5:-1])]
            case "MEAS:ALL?":
                return self.sides.between.join(three[:2])
            case "MEAS:ALL:INFO?" if not self.sides.info:
                return "ERR"
            case "MEAS:ALL:INFO?":
                flags = [word[self._tripped == one] for one in ("ovp", "ocp", "otp")]
                return self.sides.between.join([*three, *flags, str(state)])
        return None

    def _act(self, text: str, at: float) -> bool:
        """Carry out a set. False if it refuses it."""
        if found := re.fullmatch(r"OUTP (ON|OFF|1|0)", text):
            self._turn(at, "computer", found[1] in ("ON", "1"))
            return True
        if not (found := _SETTING.fullmatch(text)):
            return False
        name = _NAMES[found[1], found[2]]
        step = _STEPS["volts" if found[1] == "VOLT" else "amps"]
        if (value := Decimal(found[3])) > self.tops[name] or value % step:
            return False
        self._change(at, "computer", **{name: value})
        return True

    # At the bench

    @_up_to_now
    def panel_output(self) -> None:
        """Its On/Off key, which toggles."""
        if self._powered:
            self._turn(self.clock(), "panel", not self._switch)

    @_up_to_now
    def panel_set(self, **values: float) -> None:
        """Volts, amps, or the level of a shutoff (``ovp``, ``ocp``), at the knob."""
        if self._powered:
            new = {name: Decimal(str(value)) for name, value in values.items()}
            self._change(self.clock(), "panel", **new)

    @_up_to_now
    def connect(self, load: Load) -> None:
        """Connect something else to its terminals, or ``NOTHING``."""
        self._change(self.clock(), "panel", load=load)

    @_up_to_now
    def shut_off(self, why: Literal["otp", "other"]) -> None:
        """By too much heat, or by a failure that it gives no reason for."""
        self._trip(self.clock(), why)

    @_up_to_now
    def switch_off(self) -> None:
        """At its power button."""
        now = self.clock()
        self._log.append(SimEvent(now, "power", "power", "off"))
        self._change(now, "power", on=False, switch=False, tripped=None)
        self._forget()
        self._powered = False

    @_up_to_now
    def switch_on(self) -> None:
        if not self._powered:
            self._log.append(SimEvent(self.clock(), "power", "power", "on"))
            self._power_up()
