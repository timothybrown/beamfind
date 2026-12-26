"""A Tektronix 2445B, 2455B, 2465B or 2467B with Option 10 on a GPIB bus, simulated.

It answers as the bench's 2465B did on 2026-12-25 (firmware FV10), and as Tektronix's
interfacing guide says (070-6859-00) where nobody has looked. What is which, and what's a
guess, is in ``SIM_ASSUMPTIONS`` (``tests/sim/assumptions/tek_2400.txt``).

It sits at a link of ``SimGateway`` (``hear`` and ``say``), behind a pretend adapter.
"""

import math
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

from beamfind.sim.vxi11 import SimAnswerer, SimGateway

MODELS = ("2445B", "2455B", "2465B", "2467B")
OPTIONS = "SYS:FV10,BB:FV02,CTT:FV01,GPIB:FV04"
NOTHING = b"\xff"  # what it says when it has nothing to say
# The longest times the bench saw, which the simulator always takes
REPLY_S, SETUP_S = 2.2, 4.0
# How long a measurement takes, and with MINFreq at HZ10 (p. 6-28)
MEASURE_S = {
    "FREquency": 4.8,
    "WIDth": 6.3,
    "VOLts": 7.8,
    "RISe": 10.8,
    "FALl": 10.8,
    "TIMe": 6.0,
}
SLOW_S = 90.0
VOLTS_OF = ("PK2pk", "AVGvolts", "MAXimum", "MINimum")
# The steps of a channel's position and of a volts cursor, in divisions
POSITION, CURSOR = 0.0025882, 0.0007
VOLTS = tuple(m * 10**e for e in range(-3, 1) for m in (1, 2, 5))[1:]  # 2 mV to 5 V
SECONDS = (*(m * 10.0**e for e in range(-9, 0) for m in (1, 2, 5)), 1.5)[2:]
SWITCH = ("ON", "OFF")
INPUTS = ("CH1", "CH2", "CH3", "CH4")
COUPLINGS = ("AC", "DC", "HFRej", "LFRej", "NOIserej")


@dataclass(frozen=True)
class Setting:
    """``kind`` is the words it takes, or the lowest and highest number. ``small`` numbers
    are written with an exponent (``100.0E-3``)."""

    start: str | float
    kind: tuple[str, ...] | tuple[float, float]
    small: bool = False


def _channel(position: float, *more: tuple[str, Setting]) -> dict[str, Setting]:
    most = 11.0 if more else 4.0
    first = {"VOLts": Setting(0.5, (0, 5e6), True)}
    return first | dict(more) | {"POSition": Setting(position, (-most, most))}


_VAR = ("VARiable", Setting(0.0, (0.0, 10.0)))
_COUPLING = {"COUpling": Setting("DC", ("AC", "DC", "GND", "FIFty"))}
_LEVEL = Setting(0.05, (-math.inf, math.inf))
_SLOPE = Setting("PLUs", ("PLUs", "MINUs"))
# Each header's settings, in the order of its replies. The simulator has its own spellings,
# from the guide's pages, so a misspelt wire in the catalog fails here.
HEADERS: dict[str, dict[str, Setting]] = {
    "ATRigger": {
        "BENdsa": Setting("OFF", SWITCH),
        "COUpling": Setting("DC", COUPLINGS),
        "HOLdoff": Setting(0.0, (0.0, 10.0)),
        "MODe": Setting("AUTOLevel", ("AUTOBaseline", "AUTOLevel", "NORmal", "SGLseq")),
        "SLOpe": _SLOPE,
        "SOUrce": Setting("CH1", (*INPUTS, "LINe", "VERtical")),
        "LEVel": _LEVEL,
    },
    "BTRigger": {
        "MODe": Setting("RUN", ("RUN", "TRIGGERAble")),
        "DSLope": _SLOPE,
        "DLEVel": Setting(0.0, (-math.inf, math.inf)),
        "COUpling": Setting("DC", COUPLINGS),
        "SLOpe": _SLOPE,
        "SOUrce": Setting("CH1", (*INPUTS, "VERtical")),
        "LEVel": Setting(-0.1, (-math.inf, math.inf)),
    },
    "CH1": _channel(-0.16, _VAR) | _COUPLING,
    "CH2": _channel(-1.069, _VAR) | _COUPLING | {"INVert": Setting("OFF", SWITCH)},
    "CH3": _channel(-2.003),
    "CH4": _channel(-3.0),
    "VMOde": {
        **{ch: Setting("ON" if ch == "CH1" else "OFF", SWITCH) for ch in INPUTS},
        **dict.fromkeys(("ADD", "BWLimit", "INVert", "CHOp"), Setting("OFF", SWITCH)),
    },
    "HORizontal": {
        "ASEcdiv": Setting(50e-9, (5e-9, 1.5), True),
        "BSEcdiv": Setting(50e-9, (5e-9, 0.15), True),
        "MAGnify": Setting("OFF", SWITCH),
        "POSition": Setting(-0.881, (-5.46, 5.46)),
        "TRACEsep": Setting(0.0, (-4.0, 0.0)),
    },
    "DELTa": {
        "MODe": Setting(
            "OFF", ("OFF", "CPERTime", "CTIMe", "PERTime", "TIMe", "VOLts")
        ),
        "TRACKing": Setting("OFF", SWITCH),
    },
    "DTIme": {
        "REFerence": Setting(4.014, (-0.05, 9.95)),
        "DELTa": Setting(2.6993, (-10.0, 10.0)),
    },
    "DVOlts": {
        "REFerence": Setting(-1.8732, (-4.0, 4.0)),
        "DELTa": Setting(3.7471, (-8.0, 8.0)),
    },
    "INTEnsity": {
        "READOut": Setting(141.0, (0.0, 255.0)),
        "SWEep": Setting(91.0, (0.0, 255.0)),
    },
    "MSETup": {
        "AUTOSetup": Setting("AUTOSetup", ("AUTOSetup",)),
        "MINFreq": Setting("HZ50", ("HZ50", "HZ10")),
        "UNITs": Setting("VOLts", ("VOLts", "PERCent")),
        "STArt": Setting("CH1P:0.0", ()),
        "STOP": Setting("CH1N:0.0", ()),
    },
    "COUNt": {
        "MODe": Setting("FREquency", ("FREquency", "PERiod", "TOTal")),
        "EVEnt": Setting("ATRigger", ("ATRigger", "WREcognizer")),
    },
}
# Headers with one value and no names in it
SINGLE: dict[str, Setting] = {
    "HMOde": Setting("ASWeep", ("ALTernate", "ASWeep", "BSWeep", "XY")),
    "DELAy": Setting(-0.05, (-0.05, 9.95)),
    "LOCk": Setting("LLO", ("ON", "OFF", "LLO")),
    "OPC": Setting("OFF", SWITCH),
    "PATh": Setting("ON", SWITCH),
    "LONGform": Setting("OFF", SWITCH),
    "PID": Setting("ON", SWITCH),
    "READOut": Setting("ON", SWITCH),
    "RQS": Setting("OFF", SWITCH),
    "SWRQS": Setting("OFF", SWITCH),
    "WARNing": Setting("ON", SWITCH),
    "CTT": Setting("OFF", ("OFF", "COUNt", "DBEvents", "LTRigger")),
}
# What a header is given only for the asking
ASKED = {"ATRigger": ("READY", "TRIGD", "MAXimum", "MINImum")}
ASKED |= {ch: ("PRObe",) for ch in INPUTS}
# Questions with no setting behind them, and commands. Each has a method here.
ACTIONS = {
    "ID": "_id",
    "EVEnt": "_event",
    "ERRor": "_event",
    "HELp": "_help",
    "SETtings": "_settings",
    "TDELta": "_time_reading",
    "VDELta": "_volts_reading",
    "MESsage": "_top_row",
    "VALue": "_value",
    "CTRdy": "_counter_ready",
    "CTSend": "_counter_reading",
    "CYCles": "_cycles",
    "HRSon": "_hours",
}
# SETtings? in its order: a header, or one with only these settings, or a fixed text
SETUP = (
    *("ATRigger", "BTRigger", *INPUTS, ("DELTa", "TRACKing"), "HMOde", "DELAy"),
    *("DTIme", "DVOlts", "HORizontal", "HMOde", "DELTa", "INTEnsity", "LOCk"),
    *("MSETup", "OPC", "PATh", "PID", "READOut", "RQS", "SWRQS", "VMOde", "WARNing"),
    *("CTT", "COUNt", "=DBE SWE:ASW,STA:ATR,EVE:BTR,COUN:7", "=LTR ASW:AAN"),
    *("=RES R10P", "CTT", "=WRE RAD:BIN,CLO:UPC,WOR:#Y0 00000000 00000000"),
)
# The three levels of events, the most serious first; of each only the newest is kept
_LEVELS = ((100, 400), (500, 700), (400, 500), (700, 800))
_NUMBER = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:E[+-]?\d+)?")


class _Event(Exception):
    """The command isn't carried out, and this event waits."""


@dataclass
class Signal:
    """A sine on an input: its frequency, half its height and its middle."""

    hz: float = 1e6
    amplitude_v: float = 0.25
    middle_v: float = 0.0


def short(name: str) -> str:
    return re.sub("[a-z]", "", name)


def spells(word: str, name: str) -> bool:
    """Whether ``word``, in capitals, is ``name`` or a part of it from its short form on."""
    return len(word) >= len(short(name)) and name.upper().startswith(word)


def plain(value: float) -> str:
    """``0.0``, ``-17.55``, ``2.6993``."""
    text = f"{value + 0.0:.4f}".rstrip("0")
    return text + "0" if text.endswith(".") else text


def scaled(value: float, digits: int = 3) -> str:
    """``100.0E-3``, ``2.699E-6``, ``54.0``: an exponent in steps of three, or none."""
    if not value:
        return "0.0"
    value = float(f"{value:.{digits - 1}E}")
    power = 3 * math.floor(math.log10(abs(value)) / 3 + 1e-9)
    text = plain(round(value / 10**power, digits))
    return text if power == 0 else f"{text}E{power:+d}"


def next_step(wanted: float, steps: tuple[float, ...], factor: float = 1) -> float:
    return factor * next((s for s in steps if s * factor >= wanted * 0.9999), steps[-1])


@dataclass
class Sim2400:
    """The scope at the end of its link. ``signals`` is what each input gets, or None, and
    ``probes`` each one's attenuation. ``sweep_var`` is how much slower the SEC/DIV VAR knob
    makes the A sweep: 1 is its detent. ``off`` is its power switch, and ``touched`` says that
    somebody is turning a knob."""

    clock: Callable[[], float]
    model: str = "2465B"
    signals: dict[str, Signal | None] = field(
        default_factory=lambda: {"CH1": Signal(), "CH2": None}
    )
    probes: dict[str, int] = field(default_factory=lambda: dict.fromkeys(INPUTS, 1))
    sweep_var: float = 1.0
    off: bool = False
    touched: bool = False
    line_feeds: bool = False  # its terminator is set to LF (p. 4-2)
    events: list[int] = field(default_factory=lambda: [401])
    received: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.settings: dict[str, str | float] = {
            f"{header} {name}": s.start
            for header, named in HEADERS.items()
            for name, s in named.items()
        } | {header: s.start for header, s in SINGLE.items()}
        self.counted: float | None = None  # a reading of the counter that waits
        self._lock = threading.RLock()
        self._message = b""
        self._reply: bytes | None = None
        self._ready_at = self._deaf_until = 0.0
        self._level_seen = 0

    # The panel

    def turn(self, name: str, value: str | float) -> None:
        """A knob or a button, such as ``CH1 VARiable``: what it's at from now on."""
        with self._lock:
            assert name in self.settings, name
            self.settings[name] = value

    # The bus

    def hear(self, data: bytes, end: bool) -> int:
        with self._lock:
            if self.off or self.clock() < self._deaf_until:
                return 15  # what the adapter says when nobody listens
            self._message += data
            if end:
                message, self._message = self._message, b""
                self._reply = None  # a new message throws an unread reply away
                self._carry_out(message.decode("latin-1").strip())
        return 0

    def say(self, size: int, wait_s: float) -> tuple[float, bytes, bool] | None:
        with self._lock:
            if self.off:
                return None
            after = max(0.0, self._ready_at - self.clock())
            if after > wait_s:
                return None
            reply = self._reply or NOTHING + (b"\r\n" if self.line_feeds else b"")
            part, rest = reply[:size], reply[size:]
            self._reply = rest or None
            return after, part, not rest

    def _carry_out(self, message: str) -> None:
        self.received.append(message)
        self._takes = REPLY_S
        replies = []
        for command in message.split(";"):
            if not command.strip():
                continue
            try:
                said = self._command(command.strip().upper())
            except _Event as event:
                self._happens(event.args[0])
                continue
            if said is not None:
                replies.append(said)
        if replies:
            end = ";\r\n" if self.line_feeds else ";"
            self._reply = (";".join(replies) + end).encode("latin-1")
        self._ready_at = self.clock() + self._takes

    def _happens(self, code: int) -> None:
        """Of each level only the newest event is kept."""
        level = next(lv for lv in _LEVELS if lv[0] <= code < lv[1])
        self.events = [e for e in self.events if not level[0] <= e < level[1]]
        self.events.append(code)
        self.events.sort(
            key=lambda e: next(i for i, (a, b) in enumerate(_LEVELS) if a <= e < b)
        )

    def _command(self, text: str) -> str | None:
        head, _, rest = text.partition(" ")
        rest, asks = rest.replace(" ", ""), head.endswith("?")
        word = head.removesuffix("?")
        for name, method in ACTIONS.items():
            if spells(word, name):
                if not asks and name not in ("HELp", "CTSend"):
                    raise _Event(101)
                return getattr(self, method)(rest)
        for header in (*HEADERS, *SINGLE):
            if spells(word, header):
                break
        else:
            raise _Event(101)
        if asks:
            return self._show(header, rest.split(",") if rest else [])
        if self.touched:  # it has left remote
            raise _Event(201)
        if header in SINGLE:
            self._set(header, SINGLE[header], rest or "ON")
            return None
        if header in ("ATRigger", "BTRigger") and spells(rest, "INIt50"):
            self._set_level(header)
            return None
        if not rest:
            raise _Event(106)
        for part in rest.split(","):
            named, colon, value = part.partition(":")
            if not colon:
                raise _Event(104)
            name = self._named(HEADERS[header], named)
            self._set(f"{header} {name}", HEADERS[header][name], value)
        return None

    @staticmethod
    def _named(names: dict[str, Setting] | tuple[str, ...], word: str) -> str:
        found = [name for name in names if spells(word, name)]
        if not found:
            raise _Event(103)
        return found[0]

    # Settings

    def _set(self, name: str, setting: Setting, text: str) -> None:
        low = setting.kind[0] if setting.kind else ""
        if isinstance(low, str):
            assert all(isinstance(each, str) for each in setting.kind)
            words = tuple(str(each) for each in setting.kind)
            self.settings[name] = self._named(words, text)
        else:
            if not _NUMBER.fullmatch(text):
                raise _Event(105)
            value, high = float(text), setting.kind[1]
            assert not isinstance(high, str)
            if not low <= value <= high:
                raise _Event(205)
            self.settings[name] = value
        self._settle(name)

    def _number(self, name: str) -> float:
        value = self.settings[name]
        assert isinstance(value, float | int)
        return value

    def _settle(self, name: str) -> None:
        """What the scope makes of a new value, and what else it changes for it."""
        head, _, which = name.partition(" ")
        if which == "VOLts":
            self._up_to_step(name, VOLTS if head in ("CH1", "CH2") else (0.1, 0.5))
        elif which in ("ASEcdiv", "BSEcdiv"):
            fastest = 5e-9 if self.model in ("2465B", "2467B") else 10e-9
            if self._number(name) < fastest:
                self.settings[name] = fastest
                self._happens(550)
            steps = SECONDS if which == "ASEcdiv" else (*SECONDS[:-4], 0.15)
            self._up_to_step(name, steps)
            self.sweep_var = 1.0
            a, b = "HORizontal ASEcdiv", "HORizontal BSEcdiv"
            # B follows A, as on the bench. A follows a B that's slower (p. 6-4).
            if which == "ASEcdiv" or self._number(b) > self._number(a):
                other = b if which == "ASEcdiv" else a
                self.settings[other] = min(
                    self._number(name), 0.05 if other == b else 1.5
                )
        elif which == "POSition" and head in INPUTS:
            steps = round(self._number(name) / POSITION)
            self.settings[name] = round(steps * POSITION, 3)
        elif head == "DVOlts":
            steps = round(self._number(name) / CURSOR)
            self.settings[name] = round(steps * CURSOR, 4)
        elif name == "HMOde" and self.settings[name] == "BSWeep":
            if self._number("HORizontal ASEcdiv") == self._number("HORizontal BSEcdiv"):
                self.settings[name] = "ASWeep"
                raise _Event(204)
        elif which == "LEVel":
            self._level_seen = 0
        elif name == "CTT" and self.settings[name] != "OFF":  # p. 6-34
            self.settings["BTRigger MODe"] = "RUN"
        elif name == "DELTa MODe" and str(self.settings[name]).startswith("C"):
            # In A sweep the cursors' two names mean the same, and it says the shorter.
            if self.settings["HMOde"] in ("ASWeep", "XY"):
                self.settings[name] = str(self.settings[name])[1:]
            elif self.settings["HMOde"] == "ALTernate":  # p. 6-11
                self.settings[name] = "OFF"
                raise _Event(204)
        if head in ("DTIme", "DVOlts"):
            low, high = (-0.05, 9.95) if head == "DTIme" else (-4.0, 4.0)
            both = self._number(f"{head} REFerence") + self._number(f"{head} DELTa")
            if not low - 0.001 <= both <= high + 0.001:
                self._happens(205)

    def _up_to_step(self, name: str, steps: tuple[float, ...]) -> None:
        """The step that's asked for, or else the next higher one, with an event."""
        wanted = self._number(name)
        step = next_step(wanted, steps, self.probes.get(name[:3], 1))
        if not math.isclose(step, wanted, rel_tol=1e-4):
            self._happens(550)
        self.settings[name] = step

    def _set_level(self, header: str) -> None:
        signal = self.signals.get(str(self.settings[f"{header} SOUrce"]))
        self.settings[f"{header} LEVel"] = signal.middle_v if signal else 0.0

    # Replies

    def _name(self, name: str) -> str:
        return name.upper() if self.settings["LONGform"] == "ON" else short(name)

    def _show(self, header: str, only: list[str]) -> str:
        path = self.settings["PATh"] == "ON"
        if header in SINGLE:
            if only:
                raise _Event(103)
            value = self._value_of(header, SINGLE[header])
            return f"{self._name(header)} {value}" if path else value
        named = HEADERS[header]
        parts = []
        for word in only or [name.upper() for name in named]:
            asked = [n for n in ASKED.get(header, ()) if spells(word, n)]
            if asked:
                name, value = asked[0], self._asked(header, asked[0])
            else:
                name = self._named(named, word)
                value = self._value_of(f"{header} {name}", named[name])
            parts.append(f"{self._name(name)}:{value}" if path else value)
        said = ",".join(parts)
        return f"{self._name(header)} {said}" if path else said

    def _value_of(self, name: str, setting: Setting) -> str:
        if name == "CH2 INVert":  # one switch with two names
            name = "VMOde INVert"
        value = self.settings[name]
        if isinstance(value, str):
            return value if not setting.kind else self._name(value)
        if name == "ATRigger LEVel":
            value = self._level()
        turned = "ASEcdiv" if self.settings["HMOde"] in ("ASWeep", "XY") else "BSEcdiv"
        if name == f"HORizontal {turned}":
            value *= self.sweep_var
        return scaled(value) if setting.small else plain(value)

    def _level(self) -> float:
        """In AUTOLevel the scope moves it by itself, though not right after a set."""
        level = self._number("ATRigger LEVel")
        self._level_seen += 1
        if self.settings["ATRigger MODe"] == "AUTOLevel" and self._level_seen > 1:
            level = round(0.05 + (self._level_seen * 37 % 11) / 100, 2)
        return level

    def _asked(self, header: str, name: str) -> str:
        if name == "PRObe":
            return f"X{self.probes[header]}"
        signal = self.signals.get(str(self.settings["ATRigger SOUrce"]))
        if name in ("READY", "TRIGD"):
            single = self.settings["ATRigger MODe"] == "SGLseq"
            lit = single if name == "READY" else signal is not None and not single
            return "ON" if lit else "OFF"
        half = signal.amplitude_v if signal else 0.0
        middle = signal.middle_v if signal else 0.0
        return plain(middle + (half if name == "MAXimum" else -half))

    # What has a method of its own. Each takes what comes after the header.

    def _id(self, _rest: str) -> str:
        return f"ID TEK/{self.model},V81.1,{OPTIONS}"

    def _event(self, _rest: str) -> str:
        code = self.events.pop(0) if self.events else 0
        return f"{self._name('EVEnt')} {code}"

    def _help(self, _rest: str) -> str:
        names = sorted(self._name(n) for n in (*HEADERS, *SINGLE))
        return f"{self._name('HELp')} {','.join(names)}"

    def _cycles(self, _rest: str) -> str:
        return f"{self._name('CYCles')} 321"

    def _hours(self, _rest: str) -> str:
        return f"{self._name('HRSon')} 4321"

    def _settings(self, _rest: str) -> str:
        self._takes = SETUP_S
        parts = []
        for each in SETUP:
            if isinstance(each, tuple):
                parts.append(self._show(each[0], [each[1].upper()]))
            else:
                parts.append(each[1:] if each[0] == "=" else self._show(each, []))
        return ";".join(parts)

    def _ratio(self, volts: bool) -> bool:
        """Whether a cursor reading is a ratio, since a knob is out of its detent."""
        if volts:
            return self.settings[f"{self._lowest} VARiable"] not in (0, "?")
        return self.sweep_var != 1.0

    @property
    def _lowest(self) -> str:
        """The lowest-numbered channel that's shown, which the volts cursors belong to."""
        shown = [c for c in INPUTS[:2] if self.settings[f"VMOde {c}"] == "ON"]
        return shown[0] if shown else "CH1"

    def _time_reading(self, _rest: str) -> str:
        mode = self.settings["DELTa MODe"]
        if mode in ("OFF", "VOLts"):
            raise _Event(204)
        cursors, mode = str(mode).startswith("C"), str(mode).removeprefix("C")
        divisions = self._number("DTIme DELTa")
        if self._ratio(volts=False):
            return scaled(divisions / 5 * (100 if mode == "TIMe" else 360))
        # Cursors go by the sweep that's shown, two delays by A (p. 7-13).
        b = cursors and self.settings["HMOde"] == "BSWeep"
        seconds = divisions * self._number(
            f"HORizontal {'BSEcdiv' if b else 'ASEcdiv'}"
        )
        if mode == "TIMe":
            return scaled(seconds, 4)
        return scaled(1 / seconds if seconds else 0.0)

    def _volts_reading(self, _rest: str) -> str:
        if self.settings["DELTa MODe"] != "VOLts":
            raise _Event(204)
        divisions = self._number("DVOlts DELTa")
        if self._ratio(volts=True):
            return scaled(divisions / 5 * 100)
        return scaled(divisions * self._number(f"{self._lowest} VOLts"))

    def _top_row(self, _rest: str) -> str:
        """The readout's top row. The cursors' digits aren't in it."""
        if self.settings["READOut"] == "OFF":
            return f'{self._name("MESsage")} "{"":<37}"'
        mode = str(self.settings["DELTa MODe"]).removeprefix("C")
        level = f"A1  {self._number('ATRigger LEVel'):6.3f} V"
        if self.settings["CH1 VARiable"]:
            level = ""
        cursors = {"OFF": "", "TIMe": "*            #", "PERTime": "(*        MH"}
        shown = cursors.get(str(mode), ")V1         $V")
        if mode != "OFF" and self._ratio(volts=mode == "VOLts"):
            shown = "RATIO         " + ("%" if mode != "PERTime" else "DEG")
        return f'{self._name("MESsage")} "{level:<21}{shown:<16}"'

    def _value(self, rest: str) -> str:
        """One of the scope's own measurements. Meanwhile it hears nothing."""
        word, _, one = rest.partition(":")
        what = self._named(tuple(MEASURE_S), word)
        slow = self.settings["MSETup MINFreq"] == "HZ10"
        self._takes = SLOW_S if slow else MEASURE_S[what]
        self._deaf_until = self.clock() + self._takes
        signal = self.signals.get(self._lowest)
        self._rescale(signal, what)
        numbers = self._measured(signal, what)
        if one:
            if what != "VOLts":
                raise _Event(103)
            numbers = (numbers[VOLTS_OF.index(self._named(VOLTS_OF, one))],)
        return ",".join(scaled(n, 4) if n < 1e90 else f"{n:.1E}" for n in numbers)

    @staticmethod
    def _measured(signal: Signal | None, what: str) -> tuple[float, ...]:
        if signal is None:
            if what == "VOLts":  # the average is a real number among flags
                return (1e97, 600e-6, 1e97, 1e97)
            return (1e99,) * {"FREquency": 2, "WIDth": 4}.get(what, 1)
        hz, half, middle = signal.hz, signal.amplitude_v, signal.middle_v
        return {
            "FREquency": (hz, 1 / hz),
            # High, and low, each with its share: not the order of the guide's table
            "WIDth": (0.504 / hz, 50.4, 0.496 / hz, 49.6),
            "VOLts": (2 * half, middle, middle + half, middle - half),
            "RISe": (0.295 / hz,),
            "FALl": (0.295 / hz,),
            "TIMe": (0.5 / hz,),
        }[what]

    def _rescale(self, signal: Signal | None, what: str) -> None:
        """What a measurement changes for itself, and leaves so."""
        channel, edge = self._lowest, what in ("RISe", "FALl")
        volts, sweep = (10e-3 if what == "VOLts" else 5e-3), 2e-3
        if signal is not None:
            volts = next_step(signal.amplitude_v * 0.8, VOLTS, self.probes[channel])
            sweep = next_step((0.1 if edge else 0.2) / signal.hz, SECONDS)
        self.settings |= {
            f"{channel} VOLts": volts,
            f"{channel} POSition": 0.003,
            "HORizontal ASEcdiv": sweep,
            "HORizontal BSEcdiv": min(sweep, 0.05),
            "HORizontal POSition": -0.001,
            "INTEnsity READOut": round(self._number("INTEnsity READOut") * 0.75),
        }
        if edge:
            traces = self._number("INTEnsity SWEep")
            self.settings["INTEnsity SWEep"] = round(traces * 0.88)
        if what == "FALl":
            self.settings |= {"ATRigger SLOpe": "MINUs", "BTRigger SLOpe": "MINUs"}
        if what == "TIMe":
            self.settings["BTRigger LEVel"] = 0.0
        self.sweep_var = 1.0

    def _counter_ready(self, _rest: str) -> str:
        if self.settings["CTT"] == "OFF":
            raise _Event(254)
        return "0" if self.counted is None else "1"

    def _counter_reading(self, _rest: str) -> str | None:
        if self.settings["CTT"] == "OFF":
            raise _Event(254)
        reading, self.counted = self.counted, None
        return None if reading is None else scaled(reading, 4)


def sim_adapter(
    link: str,
    serial: str,
    *,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> SimGateway:
    """An adapter with this serial number, and the scope at ``link``."""
    says = SimAnswerer({b"*IDN?\n": f"ACME,GPIB adapter,{serial},1.0\n".encode()})
    devices = {"inst0": says, link: Sim2400(clock)}
    return SimGateway(devices, clock=clock, sleep=sleep)
