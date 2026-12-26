"""HP's and Agilent's 6631B to 6634B, 66332A and 6611C to 6614C on a GPIB bus, simulated from
their guides alone: the programming guide 5962-8198 (P) and the user's guides 5962-8196 (U)
and 5962-8194 (V).

None has been on the bench. Where the guides are silent the guess is the one that's harder
for a driver, unless its entry says otherwise. ``SIM_ASSUMPTIONS`` is the list of them, in
``tests/sim/assumptions/hp66xx.txt``.
"""

import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from math import inf
from typing import Any

from beamfind.sim.rigol_dp800 import Origin, SimEvent, _header, _Refused
from beamfind.sim.vxi11 import SimAnswerer, SimGateway

# The most volts, amps and over-voltage level that each takes (P p. 43), with the steps of
# the volts and the amps (U pp. 49, 50, V pp. 49, 50).
MODELS = {
    "6631B": ("8.190", "10.237", "12", "0.002", "0.00263"),
    "6632B": ("20.475", "5.1188", "22", "0.005", "0.00132"),
    "66332A": ("20.475", "5.1188", "22", "0.005", "0.00132"),
    "6633B": ("51.188", "2.0475", "55", "0.0125", "0.000526"),
    "6634B": ("102.38", "1.0238", "110", "0.025", "0.000263"),
    "6611C": ("8.190", "5.1188", "12", "0.002", "0.00125"),
    "6612C": ("20.475", "2.0475", "22", "0.005", "0.0005"),
    "6613C": ("51.188", "1.0238", "55", "0.0125", "0.00025"),
    "6614C": ("102.38", "0.5118", "110", "0.025", "0.000125"),
}
CV, CC, SINKS, ARMED = 256, 1024, 2048, 32  # P p. 61
FAULTS = {"OV": 1, "OC": 2, "FS": 4, "OT": 16, "RI": 512}  # P p. 33
QUEUE = 9  # P p. 90
ERRORS = {
    -113: "Undefined header",
    -222: "Data out of range",
    -224: "Illegal parameter value",
    -350: "Too many errors",
    -410: "Query INTERRUPTED",
    -420: "Query UNTERMINATED",
    5: "No relay option present",
    602: "Command only applies to RS-232 interface",
}
_SWITCH = {"ON": True, "1": True, "OFF": False, "0": False}


@dataclass
class State:
    """What the supply is set to, and what ``*SAV`` keeps of it."""

    volts: Decimal
    amps: Decimal
    ovp: Decimal
    output: bool = False  # the switch, which a trip leaves alone
    ocp_on: bool = False
    faults: frozenset[str] = field(default_factory=frozenset)

    @property
    def live(self) -> bool:
        return self.output and not self.faults


_COMMANDS = tuple(
    (_header(pattern), on_set, on_query)
    for pattern, on_set, on_query in (
        ("*IDN", None, "_q_idn"),
        ("*OPT", None, "_q_opt"),
        ("*CLS", "_s_nothing", None),
        ("*RST", "_s_reset", None),
        ("*TRG", "_s_trigger", None),
        ("OUTPut[:STATe]", "_s_output", "_q_output"),
        ("OUTPut:PROTection:CLEar", "_s_clear", None),
        ("OUTPut:PROTection:DELay", None, "_q_delay"),
        ("OUTPut:PON:STATe", None, "_q_poweron"),
        ("OUTPut:RI:MODE", None, "_q_inhibit"),
        ("OUTPut:RELay:POLarity", None, "_q_polarity"),
        ("[SOURce:]VOLTage[:LEVel][:IMMediate][:AMPLitude]", "_s_volts", "_q_volts"),
        ("[SOURce:]CURRent[:LEVel][:IMMediate][:AMPLitude]", "_s_amps", "_q_amps"),
        ("[SOURce:]VOLTage[:LEVel]:TRIGgered[:AMPLitude]", None, "_q_trigger_volts"),
        ("[SOURce:]CURRent[:LEVel]:TRIGgered[:AMPLitude]", None, "_q_trigger_amps"),
        ("[SOURce:]VOLTage:PROTection[:LEVel]", "_s_ovp", "_q_ovp"),
        ("[SOURce:]CURRent:PROTection:STATe", "_s_ocp", "_q_ocp"),
        ("[SOURce:]VOLTage:ALC:BANDwidth", None, "_q_bandwidth"),
        ("STATus:OPERation:CONDition", None, "_q_operation"),
        ("STATus:QUEStionable:CONDition", None, "_q_questionable"),
        ("MEASure[:SCALar]:VOLTage[:DC]", None, "_q_measured_volts"),
        ("MEASure[:SCALar]:CURRent[:DC]", None, "_q_measured_amps"),
        ("SYSTem:ERRor", None, "_q_error"),
        ("SYSTem:LANGuage", None, "_q_language"),
        ("SYSTem:VERSion", None, "_q_version"),
        ("SYSTem:LOCal", "_s_only_rs232", None),
    )
)


def _nr3(value: Decimal | float) -> str:
    return f"{Decimal(str(value)):+.5E}"


class SimHP66xx:
    """One supply at the end of a GPIB link, with one output that Beamfind calls CH1.

    ``ohms`` is the load, and ``held`` the volts of something else at the terminals, such as
    a battery. A person at the panel is ``panel``, ``panel_output``, ``panel_clear`` and
    ``local``. ``fault`` is the supply's own: ``FS``, ``OT`` or ``RI``.

    What the guides leave open has a setting each:

    - ``trip_reads_on``: whether ``OUTP?`` goes on saying 1 after a trip.
    - ``clear_restores``: whether a clear turns the output on that a trip had turned off,
      though an OFF came in between.
    - ``rounds``: whether a setting reads back in the supply's own steps.
    - ``both_modes``: whether it says constant voltage and constant current at once.
    - ``early``: how far below its level the over-voltage shutoff acts, as a share of what
      the guides allow, from 0 for exactly there to 1.
    """

    names = ("CH1",)

    def __init__(
        self,
        model: str = "6632B",
        *,
        maker: str = "HEWLETT-PACKARD",
        serial: str = "0",
        firmware: str = "A.01.04",
        options: str = "0",
        language: str = "SCPI",
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lock = threading.RLock()
        self.clock = clock
        self.model, self.maker, self.serial = model, maker, serial
        self.firmware, self.options, self.language = firmware, options, language
        most = [Decimal(each) for each in MODELS[model]]
        self.max_volts, self.max_amps, self.max_ovp, *self._steps = most
        self.ohms, self.held = inf, 0.0
        self.trip_reads_on = self.clear_restores = True
        self.rounds = self.both_modes = False
        self.early = 1.0
        self.armed, self.reversed = False, False
        self.input_low = False  # the inhibit input at the back
        self.poweron, self.inhibit = "RST", "LATC"
        self.trigger_levels = Decimal(0), self.max_amps / 10
        self.reply_delay_s = 0.02
        self.harmed = False  # whether a command had the shutoff short a battery
        self.remote = self.gone = False
        self.connection = 0
        self.errors: list[int] = []
        self._log: list[SimEvent] = []
        self._origin: Origin = "power"
        self._replies: deque[tuple[float, bytes]] = deque()
        self._message = b""
        self._was_on = False  # as it tripped
        self.older_amps = self.max_amps / 256  # P p. 83, about
        self.saved = self._factory()
        self.now = self._factory()
        self._wake()

    def _factory(self) -> State:
        return State(Decimal(0), self.max_amps / 10, self.max_ovp)

    def _wake(self) -> None:
        """P pp. 19, 56, and in the older language p. 83, with the output on at 0 V."""
        self.now = replace(self.saved) if self.poweron == "RCL0" else self._factory()
        self.now.faults = frozenset()
        if self.language != "SCPI":
            self.now = replace(self._factory(), output=True, amps=self.older_amps)
        self.armed = self.remote = self.reversed = self._was_on = False
        self.errors.clear()
        self._replies.clear()
        self._message = b""

    # What tests read

    @property
    def log(self) -> list[SimEvent]:
        return self._log

    def measured(self) -> tuple[float, float, int]:
        """The volts and amps at the terminals, and how it regulates (P p. 61)."""
        now = self.now
        if not now.live:  # on some the relays are open then, and hide what's there
            opens = "760" in self.options and not self.model.endswith("C")
            return 0.0 if opens else self.held, 0.0, 0
        volts, amps = float(now.volts), float(now.amps)
        if self.held > volts:  # it takes current in, up to the amps set (U p. 20)
            return self.held, -amps, SINKS
        wanted = volts / self.ohms if self.ohms else (inf if volts else 0.0)
        if wanted > amps:
            return amps * self.ohms, amps, CC
        return volts, wanted, CV

    # Who acts

    @contextmanager
    def _acting(self, origin: Origin) -> Iterator[None]:
        with self._lock:
            self._origin = origin
            yield
            self._origin = "supply"
            if self.inhibit == "LIVE" and self.input_low != ("RI" in self.now.faults):
                flip = self.now.faults ^ {"RI"}  # the output follows it (P p. 57)
                self._set("faults", flip)
            volts, _, mode = self.measured()
            if volts > float(self.now.ovp) - self.early * self._may_be_off():
                by_command = origin == "server" and "OV" not in self.now.faults
                self.harmed |= by_command and self.held > 0
                self._trip("OV")
            if self.now.ocp_on and mode == CC:
                self._trip("OC")

    def _may_be_off(self) -> float:
        """How far from its level the over-voltage shutoff may act (U p. 49, V p. 49)."""
        fixed = {"66332A": 0.24, "6611C": 0.2}.get(self.model)
        fixed = fixed or {"1": 0.1, "2": 0.24, "3": 0.6, "4": 1.2}[self.model[3]]
        return 0.024 * float(self.now.ovp) + fixed

    def _trip(self, which: str) -> None:
        if which not in self.now.faults:
            self._was_on = self.now.output or self._was_on
            self._set("faults", self.now.faults | {which})

    def _event(self, kind: str, detail: str = "") -> None:
        self._log.append(SimEvent(self.clock(), self._origin, kind, detail))

    def _set(self, setting: str, value: Any) -> None:
        old = getattr(self.now, setting)
        if old != value:
            setattr(self.now, setting, value)
            who = self.clock(), self._origin, "change", setting, "CH1"
            self._log.append(SimEvent(*who, old, value))

    # The panel

    def panel(self, **settings: Any) -> None:
        with self._acting("panel"):
            for name, value in settings.items():
                number = name in ("volts", "amps", "ovp")
                self._set(name, Decimal(str(value)) if number else value)

    def panel_output(self, on: bool) -> None:
        self.panel(output=on)

    def panel_clear(self) -> None:
        with self._acting("panel"):
            self._clear()

    def connect(self, *, ohms: float | None = None, held: float | None = None) -> None:
        with self._acting("panel"):
            self.ohms = self.ohms if ohms is None else ohms
            self.held = self.held if held is None else held

    def pull(self, low: bool) -> None:
        """The wire on the inhibit input. LATC shuts the output off, and only a clear ends
        that. LIVE follows it."""
        with self._acting("panel"):
            self.input_low = low
            if low and self.inhibit == "LATC":
                self._trip("RI")

    def fault(self, which: str) -> None:
        with self._acting("supply"):
            self._trip(which)

    def local(self) -> None:
        self.remote = False

    def power_cycle(self) -> None:
        with self._acting("power"):
            self.connection += 1
            self._wake()
            self._event("power")

    # The link

    def hear(self, data: bytes, end: bool) -> int:
        with self._lock:
            if self.gone:
                return 15
            self._message += data
            if end:
                text, self._message = self._message.decode("latin-1"), b""
                if self._replies:  # P p. 14: the unread answer is lost
                    self._replies.clear()
                    self._queue(-410)
                with self._acting("server"):
                    self._command(text.removesuffix("\n"))
        return 0

    def say(self, size: int, wait_s: float) -> tuple[float, bytes, bool] | None:
        with self._lock:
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
        self.remote = True
        self._event("query" if query else "write", text)
        try:
            reply = self._run(header.removesuffix("?"), query, rest)
        except _Refused as refused:
            self._queue(refused.args[0])
            self._event("refused", str(refused.args[0]))
        else:
            if reply is not None:
                ready = self.clock() + self.reply_delay_s
                self._replies.append((ready, f"{reply}\n".encode("latin-1")))

    def _run(self, header: str, query: bool, rest: str) -> str | None:
        """In the older language it knows only the question which one it speaks (P p. 69)."""
        knows = self.language == "SCPI" or (query and header.startswith("SYST"))
        if knows and ";" not in rest:
            for pattern, *forms in _COMMANDS:
                if pattern.fullmatch(header) and (name := forms[query]):
                    if bool(rest) is (query or name in _BARE):
                        raise _Refused(-224)
                    return getattr(self, name)(*([rest] if rest else []))
        raise _Refused(-113)

    # Sets

    def _s_nothing(self) -> None:
        self.errors.clear()

    def _s_reset(self) -> None:
        self.armed = self.reversed = False
        for name in ("output", "volts", "amps", "ovp", "ocp_on"):
            self._set(name, getattr(self._factory(), name))

    def _s_trigger(self) -> None:
        if self.armed:
            self.armed = False
            for name, value in zip(("volts", "amps"), self.trigger_levels, strict=True):
                self._set(name, value)

    def _s_only_rs232(self) -> None:
        raise _Refused(602)

    def _switched(self, text: str) -> bool:
        if text not in _SWITCH:
            raise _Refused(-224)
        return _SWITCH[text]

    def _s_output(self, text: str) -> None:
        self._set("output", self._switched(text))

    def _s_ocp(self, text: str) -> None:
        self._set("ocp_on", self._switched(text))

    def _s_clear(self) -> None:
        self._clear()

    def _clear(self) -> None:
        """P p. 56: the output is as it was before the fault, so it can come on."""
        if self.now.faults and self.clear_restores and self._was_on:
            self._set("output", True)
        self._was_on = False
        self._set("faults", frozenset())

    def _number(self, text: str, top: Decimal) -> Decimal:
        try:
            value = Decimal(text)
        except InvalidOperation:
            raise _Refused(-224) from None
        if not 0 <= value <= top:
            raise _Refused(-222)
        return value

    def _s_volts(self, text: str) -> None:
        self._set("volts", self._number(text, self.max_volts))

    def _s_amps(self, text: str) -> None:
        self._set("amps", self._number(text, self.max_amps))

    def _s_ovp(self, text: str) -> None:
        self._set("ovp", self._number(text, self.max_ovp))

    # Queries

    def _q_idn(self) -> str:
        return f"{self.maker},{self.model},{self.serial},{self.firmware}"

    def _q_opt(self) -> str:
        return self.options

    def _q_output(self) -> str:
        on = self.now.output if self.trip_reads_on else self.now.live
        return "1" if on else "0"

    def _q_delay(self) -> str:
        return _nr3(Decimal("0.08"))

    def _q_poweron(self) -> str:
        return self.poweron

    def _q_inhibit(self) -> str:
        return self.inhibit

    def _q_polarity(self) -> str:
        if "760" not in self.options:
            raise _Refused(5)
        return "REV" if self.reversed else "NORM"

    def _read_back(self, value: Decimal, step: Decimal) -> str:
        return _nr3(
            (value / step).quantize(Decimal(1)) * step if self.rounds else value
        )

    def _q_volts(self) -> str:
        return self._read_back(self.now.volts, self._steps[0])

    def _q_amps(self) -> str:
        return self._read_back(self.now.amps, self._steps[1])

    def _q_trigger_volts(self) -> str:
        return _nr3(self.trigger_levels[0])

    def _q_trigger_amps(self) -> str:
        return _nr3(self.trigger_levels[1])

    def _q_ovp(self) -> str:
        return _nr3(self.now.ovp)

    def _q_ocp(self) -> str:
        return str(int(self.now.ocp_on))

    def _q_bandwidth(self) -> str:
        if self.model.endswith("C"):
            raise _Refused(-113)
        return _nr3(15000)

    def _q_operation(self) -> str:
        mode = self.measured()[2]
        if self.both_modes and mode in (CV, CC):
            mode = CV | CC
        return f"{mode | ARMED * self.armed:+d}"

    def _q_questionable(self) -> str:
        return f"{sum(FAULTS[name] for name in self.now.faults):+d}"

    def _q_measured_volts(self) -> str:
        return _nr3(round(self.measured()[0], 5))

    def _q_measured_amps(self) -> str:
        return _nr3(round(self.measured()[1], 6))

    def _q_error(self) -> str:
        code = self.errors.pop(0) if self.errors else 0
        return f'{code:+d},"{ERRORS.get(code, "No error")}"'

    def _q_language(self) -> str:
        return self.language

    def _q_version(self) -> str:
        return "1995.0"


# Sets that take nothing behind them.
_BARE = {"_s_nothing", "_s_reset", "_s_trigger", "_s_clear", "_s_only_rs232"}


def sim_adapter(
    link: str,
    serial: str,
    *,
    model: str = "6632B",
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> SimGateway:
    """An adapter with this serial number, and the supply at ``link``."""
    says = SimAnswerer({b"*IDN?\n": f"ACME,GPIB adapter,{serial},1.0\n".encode()})
    devices = {"inst0": says, link: SimHP66xx(model, clock=clock)}
    return SimGateway(devices, clock=clock, sleep=sleep)
