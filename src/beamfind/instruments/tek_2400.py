"""Tektronix's 2445B, 2455B, 2465B and 2467B with Option 10, behind a network adapter.

These are analog scopes: they give settings, cursor and counter readings and their own
measurements, and no recording. The commands come from the 24X5B/2467B Option 10 Instrument
Interfacing Guide (070-6859-00, "IG"). What the bench showed was on one 2465B with firmware
FV10 (2026-12-25), which this driver was then confirmed on (2026-12-26). The others rest on
the guide.

**It says who it is with ``ID?``,** and doesn't know ``*IDN?``. It has no serial number.

**A reply** has names, short or long, as another program on the bus may have set it
(``LONgform``, ``PATh``). Both lengths are read. If a reply comes without its name,
``PATh ON`` goes out once. With nothing to say it sends one byte, FF, and that's what a
question gets that it refuses: ``EVEnt?`` has the reason.

**A new question ends an old reply** that nobody read, also on a new connection. So after a
lost reply nothing is needed but the next question.

**While it measures it answers nothing** and may hold the bus. So a read's answer is waited
for 45 s longer than the read's own time (``Vxi11.late_s``).

**A cursor reading is a bare number.** With a VAR knob out of its detent it's a ratio in
percent or degrees, and nothing in the number says so. So it gets a unit only if it's the
divisions times the scale, and the readout doesn't say RATIO (``cursors_of``).

**1.0E+95 to 1.0E+99 stand for failures.** Without a signal VOLts gives three of them and a
real average between, and no event.

**The setup is text** (``SETtings?``), and each setting goes back by its own command. The A
trigger's level isn't compared while the scope moves it by itself (AUTOLevel).

**A knob that's turned takes the scope out of remote,** and it refuses every setting until
it's let go (event 201, bench). ``put_back`` doesn't wait for that.

**The input coupling has four places,** and the fourth is 50 ohms with DC. Beamfind shows them as a
coupling and an impedance, as other scopes have them.
"""

import math
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from beamfind.catalog.model import Catalog, load_catalog, short_form
from beamfind.catalog.scpi import CommandRefused, ParsedCommand, render
from beamfind.config import UnitConfig
from beamfind.instruments.base import IdentitySequence, ModelRow, ToolError
from beamfind.scope.analog import (
    Accepted,
    AnalogChannel,
    AnalogChannelIn,
    AnalogConfigureArgs,
    AnalogScope,
    AnalogStatus,
    AnalogSweeps,
    AnalogTrigger,
    Cursors,
    CursorsArgs,
    Left,
    Value,
    What,
)
from beamfind.scope.base import lost_50_ohms, unchanged
from beamfind.sim.tek_2400 import sim_adapter
from beamfind.sim.vxi11 import SimGateway
from beamfind.transports.open import Vxi11
from beamfind.workers import SequenceContext

NOTHING = "\xff"
CHANNELS = ("CH1", "CH2", "CH3", "CH4")
# How often put_back sends what still differs, and how long the counter may take.
ROUNDS = 3
COUNTER_S = 10.0
# How far past a limit the scope can read a place, by its own steps (bench: 0.0026).
ROUNDING_DIV = 0.003


@dataclass(frozen=True, kw_only=True)
class AnalogRow(ModelRow):
    """A model, with its fastest sweep in seconds per division (IG p. 6-4)."""

    fastest_s: float
    profile: Annotated[str | None, Field(exclude_if=lambda name: name is None)] = (
        "tek_2400b"
    )


def _row(model: str, fastest_s: float) -> AnalogRow:
    seen = model == "2465B"
    return AnalogRow(
        idn_maker="TEK",
        idn_model=model,
        pid=None,
        name_seen=seen,
        # Each step of the bench sheet (2026-12-26)
        bench_checked=frozenset({"SYS:FV10 BB:FV02 GPIB:FV04"} if seen else ()),
        from_manual=True,
        # A profile of its own, so that its bench records don't count for the others
        profile="tek2465b" if seen else "tek_2400b",
        fastest_s=fastest_s,
    )


# What each event says (IG pp. B-3, B-4), in our words. 401 and 403 are no errors: it was
# turned on, or somebody pressed a button.
EVENTS = {
    101: "it doesn't know the command",
    102: "a delimiter after the command is wrong",
    103: "it doesn't know the argument",
    104: "a delimiter in the argument is wrong",
    105: "it wanted a number",
    106: "an argument is missing",
    107: "a delimiter between commands is wrong",
    108: "a checksum is wrong",
    109: "a byte count is wrong",
    201: "somebody used the panel, so it was in local mode and refused a setting. Set it"
    " again once nobody touches it",
    202: "settings were lost as it went back to local",
    203: "the bus was stuck",
    204: "the command doesn't go with the other settings",
    205: "a number is out of range",
    250: "a diagnostic is running",
    251: "a step of a diagnostic is running",
    253: "it doesn't have that option",
    254: "the option isn't in the mode for that",
    255: "somebody used the panel, and the command was lost",
    302: "it has a system error",
    350: "its math pack has an error",
    550: "a value was changed to the next one that it has",
    650: "no measurement is ready yet",
    750: "an option has an error",
    751: "a value is over its range",
    752: "no probe is there",
    753: "a 50 ohm input got too much voltage, so it went to 1 megohm and ground",
}
_NO_ERRORS = {401, 402, 403, *range(770, 779)}

# The settings by their full names, which every reply is read into.
_ONE = ["DELAy", "HMOde", "CTT", "READOut", "LOCk", "PATh", "WARNing", "RESolution"]
_NAMES = {
    **dict.fromkeys(CHANNELS, "VOLts VARiable POSition COUpling INVert"),
    "ATRigger": "BENdsa COUpling HOLdoff MODe SLOpe SOUrce LEVel READY TRIGD",
    "BTRigger": "MODe DSLope DLEVel COUpling SLOpe SOUrce LEVel",
    "VMOde": "CH1 CH2 CH3 CH4 ADD BWLimit INVert CHOp",
    "HORizontal": "ASEcdiv BSEcdiv MAGnify POSition TRACEsep",
    "DELTa": "MODe TRACKing",
    "DTIme": "REFerence DELTa",
    "DVOlts": "REFerence DELTa",
    "INTEnsity": "READOut SWEep",
    "MSETup": "AUTOSetup MINFreq UNITs STArt STOP",
    "COUNt": "MODe EVEnt",
    "DBEvents": "SWEep STArt EVEnt COUNt",
    "LTRigger": "ASWeep BSWeep",
    "WREcognizer": "RADix CLOck WORd",
}
# The catalog's entry for each setting that a setup can put back, in the order they go: a
# sweep before the mode that needs it, A before B, which follows it, a scale before the
# places on it, and the first cursor's distance last (``_cursors_go``).
_ENTRIES = {
    "HORizontal ASEcdiv": "horizontal.a_scale",
    "HORizontal BSEcdiv": "horizontal.b_scale",
    "HORizontal MAGnify": "horizontal.magnify",
    "HORizontal POSition": "horizontal.position",
    "HORizontal TRACEsep": "horizontal.separation",
    "HMOde": "horizontal.mode",
    "DELAy": "delay",
    # Before the B trigger, whose mode the counter sets (IG p. 6-34).
    "COUNt MODe": "counter.mode",
    "COUNt EVEnt": "counter.event",
    "CTT": "counter",
    **{
        f"{ch} {name}": f"channel.{entry}"
        for ch in CHANNELS
        for name, entry in (
            ("VOLts", "scale"),
            ("VARiable", "variable"),
            ("POSition", "position"),
            ("COUpling", "coupling"),
        )
    },
    **{f"VMOde {ch}": "display.channel" for ch in CHANNELS},
    "VMOde ADD": "display.add",
    "VMOde INVert": "display.invert",
    "VMOde CHOp": "display.chop",
    "VMOde BWLimit": "display.bandwidth",
    **{
        f"{header} {name}": f"trigger.{which}.{entry}"
        for header, which in (("ATRigger", "a"), ("BTRigger", "b"))
        for name, entry in (
            ("MODe", "mode"),
            ("SOUrce", "source"),
            ("COUpling", "coupling"),
            ("SLOpe", "slope"),
            ("LEVel", "level"),
        )
    },
    "ATRigger BENdsa": "trigger.a.b_ends",
    "ATRigger HOLdoff": "trigger.a.holdoff",
    "DELTa TRACKing": "cursors.tracking",
    "DTIme REFerence": "cursors.time.reference",
    "DTIme DELTa": "cursors.time.delta",
    "DVOlts REFerence": "cursors.volts.reference",
    "DVOlts DELTa": "cursors.volts.delta",
    # After the places: with the cursors off, one can move the sweep's delay (IG p. 6-11).
    "DELTa MODe": "cursors.mode",
    "READOut": "screen.readout",
    "MSETup MINFreq": "measure.slowest",
    "INTEnsity READOut": "screen.intensity.readout",
    "INTEnsity SWEep": "screen.intensity.traces",
}
# What a setup has to have (bench). One that's missing in it couldn't be compared, and would be
# left wrong without a word. CH3 and CH4 have no VAR knob and no coupling, and not every
# scope has the counter.
_ALWAYS = frozenset(_ENTRIES) - {
    *(f"{ch} {name}" for ch in ("CH3", "CH4") for name in ("VARiable", "COUpling")),
    *("CTT", "COUNt MODe", "COUNt EVEnt"),
} | {f"MSETup {name}" for name in ("AUTOSetup", "UNITs", "STArt", "STOP")}
_CURSORS = {"DTIme": "cursors.time", "DVOlts": "cursors.volts"}
_BRIGHTNESS = ("INTEnsity READOut", "INTEnsity SWEep")
# CH2 INVert is VMOde INVert again.
_NOT_COMPARED = ("CH2 INVert",)

_COUPLINGS = {"AC": "ac", "DC": "dc", "GND": "gnd", "FIF": "dc"}
_IMPEDANCES = dict.fromkeys(("AC", "DC", "GND"), "1Mohm") | {"FIF": "50ohm"}
_TRIGGER_COUPLINGS = {
    "DC": "dc",
    "AC": "ac",
    "HFR": "hf_reject",
    "LFR": "lf_reject",
    "NOI": "noise_reject",
}
_MODES = {
    "AUTOB": "auto",
    "AUTOL": "auto_level",
    "NOR": "normal",
    "SGL": "single",
    "RUN": "runs after the delay",
    "TRIGGERA": "waits for its trigger",
}
_SHOWN = {"ASW": "a", "BSW": "b", "ALT": "a_and_b", "XY": "xy"}
_SLOPES = {"PLU": "rising", "MINU": "falling"}
_SOURCES = {"LIN": "line", "VER": "vertical"} | {ch: ch for ch in CHANNELS}
_CURSOR_MODES = {
    "OFF": "off",
    "CPERT": "frequency",
    "PERT": "frequency",
    "CTIM": "time",
    "TIM": "time",
    "VOL": "volts",
}
_COUNTS = {
    "FRE": ("frequency", "Hz"),
    "PER": ("period", "s"),
    "TOT": ("total", "counts"),
}

# What each measurement gives, in the order of a real scope's reply. For the width the
# guide's table has another one (p. 6-30).
_GIVES: dict[What, tuple[str, tuple[tuple[str, str], ...]]] = {
    "frequency": ("FREquency", (("frequency", "Hz"), ("period", "s"))),
    "volts": (
        "VOLts",
        (
            ("peak_to_peak", "V"),
            ("average", "V"),
            ("highest", "V"),
            ("lowest", "V"),
        ),
    ),
    "width": (
        "WIDth",
        (("high", "s"), ("high_part", "%"), ("low", "s"), ("low_part", "%")),
    ),
    "rise": ("RISe", (("rise", "s"),)),
    "fall": ("FALl", (("fall", "s"),)),
    "time": ("TIMe", (("time", "s"),)),
}
# IG pp. 6-30 and 6-31, and for the counter p. 6-33
_FAILED = {
    99: "the signal is too small or too slow, or it isn't on the channel that's measured",
    98: "with AC coupling there's no average and no peak",
    97: "the signal is too small",
    96: "the signal is too small, and the input is AC coupled",
}
_NOT_COUNTED = {
    99: "the B trigger is missing",
    98: "the A trigger is missing",
    97: "the time is under 1 % of the full scale",
    96: "the total is too large",
    95: "the A trigger has several channels as its source",
}

OUTPUTS = [
    "CALIBRATOR on the front: a square wave of 0.4 V into 1 megohm, always on.",
    (
        "On the rear: A GATE and B GATE, which follow the sweeps, and CH 2 SIGNAL OUT, 20 mV a"
        " division of channel 2's signal. A scope with the word recognizer has WORD RECOG OUT"
        " too. No command switches them."
    ),
]


def _spells(word: str, name: str) -> bool:
    """Whether ``word`` is ``name`` in its short form or any longer one. The scope's own short
    names are sometimes longer than the guide's capitals (WARN)."""
    return len(word) >= len(short_form(name)) and name.upper().startswith(word.upper())


def _whole(reply: str) -> str:
    """Without the CR LF that the scope adds if its terminator is set to LF (IG p. 4-2)."""
    return reply.rstrip("\r\n")


def _number(text: str | None) -> float | None:
    try:
        value = float(text or "")
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def _switch(text: str | None) -> bool | None:
    return {"ON": True, "OFF": False}.get((text or "").upper())


def _word(text: str | None, words: Mapping[str, str]) -> str | None:
    """The first of ``words`` that ``text`` begins with."""
    if text is None:
        return None
    return next((v for k, v in words.items() if text.upper().startswith(k)), None)


def split_setup(text: str) -> dict[str, str]:
    """``SETtings?``'s settings by full name, such as ``CH1 VOLts``. A header that this
    driver doesn't know keeps the scope's name. ValueError for text in another form."""
    found: dict[str, str] = {}
    for part in text.strip().removesuffix(";").split(";"):
        header, space, rest = part.strip().partition(" ")
        if not space or not rest:
            raise ValueError(f"{part[:40]!r} isn't a setting")
        if (one := next((n for n in _ONE if _spells(header, n)), None)) is not None:
            found[one] = rest
            continue
        full = next((n for n in _NAMES if _spells(header, n)), None)
        for each in rest.split(","):
            word, colon, value = each.partition(":")
            if not word or (colon and not value):
                raise ValueError(f"{part[:40]!r} has an empty setting")
            if full is None or not colon:
                found[header if not colon else f"{header} {word}"] = value or word
                continue
            names = _NAMES[full].split()
            name = next((n for n in names if _spells(word, n)), word)
            found[f"{full} {name}"] = value
    return found


def _same(was: str, now: str) -> bool:
    a, b = _number(was), _number(now)
    if a is not None and b is not None:
        return a == b
    # A word can be short in one and long in the other: DC, or FIF and FIFTY.
    long, short = sorted((was.upper(), now.upper()), key=len, reverse=True)
    return long == short or (len(short) > 2 and long.startswith(short))


def _shown(s: Mapping[str, str]) -> list[str] | None:
    """The channels shown, or None if one of them can't be read."""
    on = {ch: _switch(s.get(f"VMOde {ch}")) for ch in CHANNELS}
    return None if None in on.values() else [ch for ch in CHANNELS if on[ch]]


def _close(a: float, b: float) -> bool:
    """Whether they're the same number to the three digits that the scope gives."""
    return math.isclose(a, b, rel_tol=0.006)


class Tek2400(AnalogScope):
    model = "tek_2400"
    reached_by = (Vxi11(behind_adapter=True, late_s=45.0),)
    models = (
        _row("2445B", 10e-9),
        _row("2455B", 10e-9),
        _row("2465B", 5e-9),
        _row("2467B", 5e-9),
    )
    vid = None
    catalog_file = "tek_2400.json"
    family_label = "Tek 2465B family"
    bench_sheet = "scope-2465b"
    checked_text = "a 2465B on firmware SYS:FV10 BB:FV02 GPIB:FV04"
    untested_sentence = (
        "Compare what it reads with the scope's screen before you rely on it."
    )
    no_class_requests = None
    quarantine_exit = "safe"
    identity_sequence = IdentitySequence(question="ID?")
    absent_next_step = (
        "check that the scope is on and its bus address is the one in the bench file's link."
        " While it makes one of its own measurements it answers nothing, for up to a minute"
        " and a half. If Beamfind says that it doesn't ask the address again by itself, ask"
        " it again with bench_identify_network, which the user approves"
    )

    @staticmethod
    def simulator(
        unit: UnitConfig,
        state_file: Path | None,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> SimGateway:
        assert unit.link is not None and unit.gateway_serial is not None
        return sim_adapter(
            unit.link, unit.gateway_serial, clock=clock, sleep=time.sleep
        )

    @classmethod
    def identity_fields(cls, reply: str) -> list[str]:
        """``ID TEK/2465B,V81.1,SYS:FV10,BB:FV02,CTT:FV01,GPIB:FV04;``. The firmware is that
        of the scope, its buffer board and its bus option. The other options have their
        own."""
        maker, rest = reply.strip().removeprefix("ID ").removesuffix(";").split("/")
        model, _, *parts = rest.split(",")
        ours = [p for p in parts if p.partition(":")[0] in ("SYS", "BB", "GPIB")]
        return [maker, model, "none", " ".join(ours)]

    # Whether the next reply is to a direct command.
    _asked_directly = False
    # What the counter's last reading was of, or None if that may have changed since.
    _counted: tuple[str | None, ...] | None = None

    # Asking

    def _bare(
        self,
        ctx: SequenceContext,
        entry: str,
        args: dict | None = None,
        deadline_s: float | None = None,
    ) -> str:
        """A reply without its semicolon. ToolError with the scope's reason if it refused."""
        reply = _whole(ctx.query(entry, args, deadline_s=deadline_s))
        if reply == NOTHING:
            raise self._refused(ctx)
        if not reply.endswith(";"):
            ctx.poison(f"a reply didn't end as this scope's do: {reply[:60]!r}")
        return reply.removesuffix(";")

    def _refused(self, ctx: SequenceContext) -> ToolError:
        events = self.read_errors(ctx)
        ctx.skip_error_collection()
        why = "; ".join(events) or "it gave no reason"
        return ToolError(
            f"{self.unit.name} didn't answer that: {why}; {unchanged(ctx)}",
            unit=self.unit.name,
        )

    def _named(
        self, ctx: SequenceContext, entry: str, name: str, args: dict | None = None
    ) -> str:
        """The same for a reply that begins with ``name``, which is taken off it."""
        for again in (True, False):
            reply = self._bare(ctx, entry, args)
            header, _, rest = reply.partition(" ")
            if rest and _spells(header, name):
                return rest
            if again:  # PATh is off, which another program on the bus did
                with ctx.framing():
                    ctx.send("system.names", {"on": True})
        ctx.poison(f"a reply didn't begin with {name}: {reply[:60]!r}")

    def _one(self, ctx: SequenceContext, entry: str, name: str, only: str) -> str:
        """One of a header's settings."""
        return self._named(ctx, entry, name, {"only": only}).partition(":")[2]

    def collect_errors(self, ctx: SequenceContext) -> list[str]:
        return self.read_errors(ctx)

    def read_errors(self, ctx: SequenceContext) -> list[str]:
        """``EVEnt?`` until it says 0: the scope keeps one event of each of three kinds, the
        most serious first (IG p. 6-14)."""
        found = []
        for _ in range(8):
            reply = _whole(ctx.query("event"))
            said = re.fullmatch(r"(?:EVE[A-Z]* )?(\d+);", reply)
            if said is None:
                ctx.poison(f"EVEnt? read {reply[:40]!r}, not an event's number")
            code = int(said[1])
            if code == 0:
                break
            if code not in _NO_ERRORS:
                found.append(f"{code} {EVENTS.get(code, 'an event the guide lacks')}")
        return found

    def setup_text(self, ctx: SequenceContext) -> str:
        reply = "ATR " + self._named(ctx, "setup.text", "ATRigger")
        try:
            found = split_setup(reply)
        except ValueError as error:
            ctx.poison(f"SETtings? didn't give the scope's settings: {error}")
        if not found.keys() & _ALWAYS:
            ctx.poison("SETtings? came without the scope's settings")
        return reply

    # Status

    def status_of(self, ctx: SequenceContext, setup: str) -> AnalogStatus:
        s = split_setup(setup)
        identity = ctx.unit.identity
        assert identity is not None

        def trigger(header: str) -> AnalogTrigger:
            return AnalogTrigger(
                mode=_word(s.get(f"{header} MODe"), _MODES),
                source=_word(s.get(f"{header} SOUrce"), _SOURCES),
                coupling=_word(s.get(f"{header} COUpling"), _TRIGGER_COUPLINGS),
                slope=_word(s.get(f"{header} SLOpe"), _SLOPES),
                level=_number(s.get(f"{header} LEVel")),
            )

        result = AnalogStatus(
            model=identity.row.idn_model,
            firmware=identity.firmware,
            health=ctx.unit.health,
            channels={ch: self._channel(s, ch) for ch in CHANNELS},
            sum_shown=_switch(s.get("VMOde ADD")),
            ch2_inverted=_switch(s.get("VMOde INVert")),
            bandwidth_limited=_switch(s.get("VMOde BWLimit")),
            sweeps=AnalogSweeps(
                shown=_word(s.get("HMOde"), _SHOWN),
                a_seconds_per_div=_number(s.get("HORizontal ASEcdiv")),
                b_seconds_per_div=_number(s.get("HORizontal BSEcdiv")),
                calibrated=_sweeps_calibrated(s),
                magnified=_switch(s.get("HORizontal MAGnify")),
                position_div=_number(s.get("HORizontal POSition")),
                b_delay_div=_number(s.get("DELAy")),
            ),
            a_trigger=trigger("ATRigger"),
            b_trigger=trigger("BTRigger"),
            holdoff=_number(s.get("ATRigger HOLdoff")),
            triggered=self._light(ctx, "TRIGD"),
            single_ready=self._light(ctx, "READY"),
            cursors=self.cursors_of(ctx, setup),
            counter=_counter_of(s),
            readout=self._readout(ctx),
            outputs=list(OUTPUTS),
            notices=list(ctx.unit.notices),
        )
        result._generation = ctx.unit.generation
        return result

    @staticmethod
    def _channel(s: Mapping[str, str], ch: str) -> AnalogChannel:
        knob = _number(s.get(f"{ch} VARiable"))
        return AnalogChannel(
            shown=_switch(s.get(f"VMOde {ch}")),
            volts_per_div=_number(s.get(f"{ch} VOLts")),
            # CH3 and CH4 have no such knob.
            calibrated=(knob == 0) if ch in CHANNELS[:2] and knob is not None else None,
            position_div=_number(s.get(f"{ch} POSition")),
            coupling=_word(s.get(f"{ch} COUpling"), _COUPLINGS),
            impedance=_word(s.get(f"{ch} COUpling"), _IMPEDANCES),
        )

    def _light(self, ctx: SequenceContext, name: str) -> bool | None:
        try:
            return _switch(self._one(ctx, "trigger.a", "ATRigger", name))
        except ToolError as refused:  # one light less, and not a status less
            ctx.note(f"{name} couldn't be read: {refused.what}")
            return None

    def _readout(self, ctx: SequenceContext) -> str | None:
        try:
            row = self._named(ctx, "screen.top_row", "MESsage")
        except ToolError as refused:
            ctx.note(f"The readout couldn't be read: {refused.what}")
            return None
        # Its symbols come as other characters, such as * for the delta sign (bench).
        words = row.strip('"').split()
        return " ".join(w for w in words if re.fullmatch(r"[\w.+%<>-]+", w, re.ASCII))

    # Cursors

    def cursors_of(self, ctx: SequenceContext, setup: str) -> Cursors:
        s = split_setup(setup)
        mode = _word(s.get("DELTa MODe"), _CURSOR_MODES)
        if mode in (None, "off"):
            return Cursors(mode=mode)
        volts = mode == "volts"
        header = "DVOlts" if volts else "DTIme"
        divisions = _number(s.get(f"{header} DELTa"))
        entry = "cursors.volts.value" if volts else "cursors.time.value"
        reading = self._value(mode, None, self._bare(ctx, entry), {})
        row = self._readout(ctx)
        ratio = "RATIO" in row if row else None  # None: nothing there to tell it
        delays = not volts and _is_delay(s)
        if delays and _word(s.get("BTRigger MODe"), {"RUN": "run"}) is None:
            reading.value = None
            reading.problem = (
                "between two delays the scope gives a right time only if the B sweep runs"
                " after the delay, and it waits for its trigger"
            )
        shown = _shown(s) or [""]
        # untested: tek-2465b-cursors-on-ch3
        # Whose they are with only CH3 or CH4 shown, nobody has seen.
        of = shown[0] if volts and shown[0] in CHANNELS[:2] else None
        if reading.value is not None and divisions is not None:
            reading.unit = self._unit_of(s, mode, reading.value, divisions, of, ratio)
        return Cursors(
            mode=mode,
            reference_div=_number(s.get(f"{header} REFerence")),
            delta_div=divisions,
            reading=reading,
            of=of,
        )

    @staticmethod
    def _unit_of(
        s: Mapping[str, str],
        mode: str,
        value: float,
        divisions: float,
        of: str | None,
        ratio: bool | None,
    ) -> str | None:
        """What a cursor reading is in, if the settings account for it: divisions times a
        scale, or with RATIO in the readout percent of five divisions."""
        if ratio:
            # untested: tek-2465b-degrees
            if mode == "frequency":
                return None  # degrees, says the guide's user manual; nobody has seen it
            return "%" if _close(value, divisions / 5 * 100) else None
        if mode == "volts":
            scale = _number(s.get(f"{of} VOLts"))
            calibrated = _number(s.get(f"{of} VARiable")) == 0
            right = scale is not None and _close(value, divisions * scale)
            return "V" if calibrated and right else None
        # Two delays are measured on the A sweep, whichever is shown (IG p. 7-13).
        shown, delays = _word(s.get("HMOde"), _SHOWN), _is_delay(s)
        by_b = shown == "b" and not delays
        scale = _number(s.get("HORizontal BSEcdiv" if by_b else "HORizontal ASEcdiv"))
        if not (shown and scale and _is_step(scale) and _sweeps_calibrated(s)):
            return None
        # A turned knob can bring B onto another step. Then only the readout tells.
        of_five = divisions / 5 * (100 if mode == "time" else 360)
        if ratio is None and _close(value, of_five):
            return None
        # untested: tek-2465b-magnifier
        # Whether the scope counts the magnifier into its number, nobody has seen.
        scales = (
            (scale, scale / 10) if _switch(s.get("HORizontal MAGnify")) else (scale,)
        )
        seconds = value if mode == "time" else (1 / value if value else math.inf)
        if any(_close(seconds, divisions * each) for each in scales):
            return "s" if mode == "time" else "Hz"
        return None

    def place_cursors(
        self, ctx: SequenceContext, setup: str, args: CursorsArgs
    ) -> None:
        header = "DVOlts" if args.mode == "volts" else "DTIme"
        shown = _word(split_setup(setup).get("HMOde"), _SHOWN)
        timed = args.mode in ("time", "frequency")
        if timed and shown is None:
            raise ToolError(
                f"couldn't read which sweep the scope shows; {unchanged(ctx)}",
                unit=self.unit.name,
            )
        if timed and shown == "a_and_b":  # IG p. 6-11
            raise ToolError(
                f"the scope has no {args.mode} cursors while it shows both sweeps;"
                f" {unchanged(ctx)}",
                unit=self.unit.name,
                next_step=f'show one with {self.unit.name}_configure, "sweeps": {{"shown":'
                ' "a"}, or ask the user which one',
            )
        if args.reference_div is not None and args.delta_div is not None:
            low, high = (-4.0, 4.0) if header == "DVOlts" else (-0.05, 9.95)
            first = args.reference_div
            second = round(args.reference_div + args.delta_div, 6)
            if not (low <= first <= high and low <= second <= high):
                raise ToolError(
                    f"both cursors have to be from {low:g} to {high:g} divisions, and these"
                    f" would be at {first:g} and {second:g}; {unchanged(ctx)}",
                    unit=self.unit.name,
                )
        modes = {"time": "CTIMe", "frequency": "CPERTime", "volts": "VOLts"}
        ctx.send("cursors.mode", {"mode": modes.get(args.mode, "OFF")})
        if args.reference_div is not None:
            self._cursors_go(ctx, header, args.reference_div, args.delta_div)

    def _cursors_go(
        self,
        ctx: SequenceContext,
        header: str,
        reference: float | None,
        delta: float | None,
        *,
        back: bool = False,
    ) -> None:
        """One at a time, and never both out of range: the second onto the first, then the
        first to its place, then the second to its own. None moves if one can't."""
        if reference is None or delta is None:
            raise ValueError(f"{header}'s places can't be read")
        places = (("DELTa", 0.0), ("REFerence", reference), ("DELTa", delta))
        for each in [
            self._prepared(f"{header} {n}", at, back=back) for n, at in places
        ]:
            ctx.send(*each)

    # Counter

    def counter_reading(self, ctx: SequenceContext, setup: str) -> Value:
        s = split_setup(setup)
        if (s.get("CTT") or "OFF").upper() == "OFF":
            raise ToolError(
                "the counter is off, or the scope doesn't have one; nothing was read",
                unit=self.unit.name,
                next_step=f'turn it on with {self.unit.name}_configure, such as "counter":'
                ' "frequency"',
            )
        what = _word(s.get("COUNt MODe"), {k: k for k in _COUNTS})
        name, unit = _COUNTS.get(what or "", ("reading", None))
        name = _counter_of(s) if unit else name
        if not _spells(s["CTT"], "COUNt"):
            name, unit = "reading", None  # a delay's: another function of the counter
        end = ctx.clock() + COUNTER_S
        now = tuple(s.get(n) for n in ("CTT", "COUNt MODe", "COUNt EVEnt"))
        if now != self._counted and self._bare(ctx, "counter.ready") == "1":
            # It has no name, and may be from before the function was changed.
            self._bare(ctx, "counter.reading", {"when": "IMMediate"})
        self._counted = now
        while self._bare(ctx, "counter.ready") != "1":
            if ctx.clock() >= end:
                raise ToolError(
                    f"the counter had no reading within {COUNTER_S:g} s",
                    unit=self.unit.name,
                    next_step="ask the user whether the scope is triggered (its TRIG'D light)",
                )
            self.sleep(0.5)
        return self._value(
            name,
            unit,
            self._bare(ctx, "counter.reading", {"when": "IMMediate"}),
            _NOT_COUNTED,
        )

    def _value(
        self, name: str, unit: str | None, text: str, failures: Mapping[int, str]
    ) -> Value:
        number = _number(text)
        if number is None:
            return Value(name=name, value=None, unit=unit, problem=f"it read {text!r}")
        if number >= 0.99e95:
            code = round(math.log10(number))
            why = failures.get(code, "the scope gives no reason that the guide has")
            return Value(name=name, value=None, unit=unit, problem=why)
        return Value(name=name, value=number, unit=unit)

    # Measuring

    def measured_channel(self, setup: str) -> str:
        s = split_setup(setup)
        shown = _shown(s)
        if shown is None:
            raise ToolError(
                "couldn't read which channels are shown; nothing was sent",
                unit=self.unit.name,
            )
        if not shown or shown[0] not in CHANNELS[:2]:
            raise ToolError(
                "the scope measures CH1 or CH2, whichever is shown first, and neither is"
                " shown; nothing was sent",
                unit=self.unit.name,
                next_step=f"show the channel with {self.unit.name}_configure",
            )
        return shown[0]

    def slowest_signal(self, ctx: SequenceContext, *, slow: bool) -> None:
        ctx.send("measure.slowest", {"lowest": "HZ10" if slow else "HZ50"})

    def measured(self, ctx: SequenceContext, what: What) -> list[Value]:
        word, gives = _GIVES[what]
        said = self._bare(ctx, "measure.value", {"what": word}).split(",")
        if len(said) != len(gives):
            raise ToolError(
                f"the scope gave {len(said)} numbers for {what}, not {len(gives)}, so none"
                f" was used: {','.join(said)[:80]}",
                unit=self.unit.name,
            )
        return [
            self._value(name, unit, text, _FAILED)
            for (name, unit), text in zip(gives, said, strict=True)
        ]

    # Setting

    def check_parsed(self, parsed: ParsedCommand) -> None:
        if parsed.entry.id == "channel.position" and parsed.kind == "set":
            self._check_position(parsed.args["x"], parsed.args["divisions"])

    def before_direct(self, ctx: SequenceContext, parsed: ParsedCommand) -> None:
        if parsed.entry.id.startswith("counter"):
            self._counted = None

    def _check_position(self, channel: int, divisions: float) -> None:
        if channel > 2 and abs(divisions) > 4:
            raise ToolError(
                f"CH{channel} goes from -4 to 4 divisions, not to {divisions:g}; nothing was"
                " sent",
                unit=self.unit.name,
            )

    def direct_snapshot(self, ctx: SequenceContext, parsed: ParsedCommand) -> dict:
        """What the header of the command says about itself, before and after."""
        header = parsed.form.wire.split(" ")[0].format(**parsed.args)
        text = f"{header}?"
        for entry in self._catalog.entries:
            query = entry.query
            if query is None or query.internal or " " in entry.pattern:
                continue
            args = {"x": parsed.args["x"]} if header in CHANNELS else {}
            if query.wire.format(**args or {"x": 0}) == text:
                return {text: self._bare(ctx, entry.id, args or None)}
        return {}

    @cached_property
    def _catalog(self) -> Catalog:
        return load_catalog(self.catalog_path())

    def before_query(self, ctx: SequenceContext, parsed: ParsedCommand) -> None:
        self._asked_directly = True

    def observe_reply(self, ctx: SequenceContext, entry_id: str, reply: str) -> None:
        """A direct question that the scope refused has no answer to show."""
        direct, self._asked_directly = self._asked_directly, False
        if direct and _whole(reply) == NOTHING:
            raise self._refused(ctx)

    def _prepared(
        self, name: str, value: Any, *, back: bool = False
    ) -> tuple[str, dict[str, Any]]:
        """The entry and arguments that set ``name``, such as ``CH1 VOLts``. ValueError for
        a value that the scope wouldn't take. ``back``: it's one that the scope gave, which
        can lie a hair past what it takes, -4.0004 for -4. That goes back as the limit."""
        entry = self._catalog.entry(_ENTRIES[name])
        assert entry.set is not None
        args = {}
        if "x" in entry.infixes:
            args["x"] = int(re.findall(r"CH(\d)", name)[0])
        [arg] = entry.set.args
        if arg.type == "bool":
            value = _switch(value) if isinstance(value, str) else value
            if value is None:
                raise ValueError(f"{name} is neither on nor off")
        elif arg.values:
            full = [v for v in arg.values if _spells(str(value), v)]
            if not full:
                raise ValueError(f"{name} can't be set to {value}")
            value = full[0]
        else:
            value = float(value)
            if (
                back
                and arg.unit == "div"
                and arg.min is not None
                and arg.max is not None
            ):
                within = min(max(value, arg.min), arg.max)
                value = within if abs(value - within) < ROUNDING_DIV else value
        args |= {arg.name: value}
        try:
            render(entry.set, args)
        except CommandRefused as refused:
            raise ValueError(refused.reason) from None
        return entry.id, args

    def put_back(
        self, ctx: SequenceContext, saved: str, *, brightness: bool
    ) -> list[Left]:
        was = split_setup(saved)
        self._counted = None
        failed: set[str] = set()
        ended: set[str] = set()  # inputs that were at 50 ohms, and weren't before
        for _ in range(ROUNDS):
            now = split_setup(self.setup_text(ctx))
            differ = self._different(was, now, brightness=brightness)
            to_send = [
                n for n in _ENTRIES if n in differ and n in was and n not in failed
            ]
            inputs = {n for n in to_send if n in ("CH1 COUpling", "CH2 COUpling")}
            # Nobody says here what voltage there is, so 50 ohms go off and never on.
            to_send = [
                n
                for n in to_send
                if n not in inputs or _word(was[n], _IMPEDANCES) != "50ohm"
            ]
            ended |= {n for n in inputs if _word(now.get(n), _IMPEDANCES) == "50ohm"}
            if not to_send:
                break
            a, b = "HORizontal ASEcdiv", "HORizontal BSEcdiv"
            if a in to_send and b in was and b not in to_send:  # A takes B with it
                to_send.insert(to_send.index(a) + 1, b)
            placed = set()
            for name in to_send:
                header = name.partition(" ")[0]
                try:
                    if header in _CURSORS:
                        if header not in placed:
                            placed.add(header)
                            places = [
                                _number(was.get(f"{header} {n}"))
                                for n in ("REFerence", "DELTa")
                            ]
                            self._cursors_go(ctx, header, *places, back=True)
                    else:
                        ctx.send(*self._prepared(name, was[name], back=True))
                except (ValueError, KeyError) as error:
                    failed.add(name)
                    ctx.note(f"{name} wasn't sent: {error}")
        else:
            differ = self._different(
                was, split_setup(self.setup_text(ctx)), brightness=brightness
            )
        for name in sorted(ended - differ.keys()):
            ctx.note(f"{lost_50_ohms(name.partition(' ')[0])}.")
        return [
            Left(setting=name, was=was.get(name, "not in the setup"), now=now_is)
            for name, now_is in differ.items()
        ]

    def _same(self, name: str, was: str, now: str) -> bool:
        """Whether a setting reads the same. A word that the catalog knows is told from
        another by it, since AUTO alone could be two."""
        form = self._catalog.entry(_ENTRIES[name]).set if name in _ENTRIES else None
        values = form.args[0].values if form is not None else None
        if values:
            a, b = ([v for v in values if _spells(word, v)] for word in (was, now))
            if a or b:
                return a == b
        return _same(was, now)

    def _different(
        self, was: Mapping[str, str], now: Mapping[str, str], *, brightness: bool
    ) -> dict[str, str]:
        """What isn't as it was, as it is now. AUTOLevel moves the A trigger's level."""
        skipped = {*_NOT_COMPARED, *(() if brightness else _BRIGHTNESS)}
        moves = "ATRigger LEVel"
        auto = _word(was.get("ATRigger MODe"), _MODES) == "auto_level"
        if auto and moves in was and moves in now:
            skipped.add(moves)
        return {
            name: now.get(name, "not there")
            for name in (*was, *sorted(_ALWAYS - was.keys()))
            if name not in skipped
            and (
                name not in was
                or name not in now
                or not self._same(name, was[name], now[name])
            )
        }

    def check_change(self, args: AnalogConfigureArgs) -> None:
        def refuse(what: str) -> None:
            raise ToolError(f"{what}; nothing was sent", unit=self.unit.name)

        for ch, change in args.channels.items():
            if change.position_div is not None:
                self._check_position(int(ch[2]), change.position_div)
            own = change.coupling or change.calibrated or change.impedance
            if ch in CHANNELS[2:] and own:
                refuse(f"{ch} has no coupling, no 50 ohms and no VAR knob")
            if change.impedance == "50ohm" and change.coupling in ("ac", "gnd"):
                refuse(f"{ch}'s 50 ohms are always DC coupled, not {change.coupling}")
        sweeps = args.sweeps
        for name, seconds, most in (
            ("a_seconds_per_div", sweeps.a_seconds_per_div, 1.5),
            ("b_seconds_per_div", sweeps.b_seconds_per_div, 0.15),
        ):
            if seconds is not None and not 5e-9 <= seconds <= most:
                refuse(f"{name} goes from 5e-09 to {most:g}, not to {seconds:g}")
        if sweeps.position_div is not None and abs(sweeps.position_div) > 5.46:
            refuse("the sweep's position goes from -5.46 to 5.46 divisions")

    def _place(
        self, ctx: SequenceContext, ch: str, change: AnalogChannelIn
    ) -> str | None:
        """Where an input's coupling goes for what was asked, or None if it's there. A
        coupling alone doesn't switch the 50 ohms off."""
        if change.impedance == "50ohm":
            return "FIFty"
        place = change.coupling.upper() if change.coupling else None
        if change.impedance == "1Mohm" and place:
            return place
        now = self._impedance(ctx, ch)
        if now != "50ohm":
            return place
        if change.impedance == "1Mohm":
            return "DC"
        if change.coupling == "dc":
            ctx.note(f"{ch} stays at 50 ohms, which are DC coupled.")
            return None
        raise ToolError(
            f"{ch}'s input is at 50 ohms, where it's always DC coupled; {unchanged(ctx)}",
            unit=self.unit.name,
            next_step='give "impedance": "1Mohm" too, if the circuit doesn\'t need the 50 ohms',
        )

    def _impedance(self, ctx: SequenceContext, ch: str) -> str:
        """An input's impedance now."""
        only = {"x": int(ch[2]), "only": "COUpling"}
        now = self._named(ctx, "channel", ch, only).partition(":")[2]
        if (impedance := _word(now, _IMPEDANCES)) is None:
            raise ToolError(
                f"couldn't read {ch}'s coupling ({now!r}); {unchanged(ctx)}",
                unit=self.unit.name,
            )
        return impedance

    def change(self, ctx: SequenceContext, args: AnalogConfigureArgs) -> list[Accepted]:
        def coded(words: Mapping[str, str], value: str | None) -> str | None:
            return next((k for k, v in words.items() if v == value), None)

        sweeps, trigger = args.sweeps, args.a_trigger
        # What was asked for, by the tool's name; the setting; how it's read
        wanted: list[tuple[str, Any, str, Callable[[str | None], Any]]] = []
        to_send: dict[str, Any] = {}

        def want(label, value, name, sent, read) -> None:
            if value is not None:
                wanted.append((label, value, name, read))
                if sent is not None:
                    to_send[name] = sent

        def words(table: Mapping[str, str]) -> Callable[[str | None], str | None]:
            return lambda text: _word(text, table)

        for ch, c in args.channels.items():
            want(f"{ch}.shown", c.shown, f"VMOde {ch}", c.shown, _switch)
            want(
                f"{ch}.volts_per_div",
                c.volts_per_div,
                f"{ch} VOLts",
                c.volts_per_div,
                _number,
            )
            want(
                f"{ch}.calibrated",
                c.calibrated,
                f"{ch} VARiable",
                0,
                lambda text: _number(text) == 0,
            )
            want(
                f"{ch}.position_div",
                c.position_div,
                f"{ch} POSition",
                c.position_div,
                _number,
            )
            if c.coupling or c.impedance:
                name = f"{ch} COUpling"
                place = self._place(ctx, ch, c)
                want(f"{ch}.coupling", c.coupling, name, place, words(_COUPLINGS))
                want(f"{ch}.impedance", c.impedance, name, place, words(_IMPEDANCES))
        if args.counter is not None:
            self._bare(ctx, "counter")  # refused by a scope that has none
            self._counted = None
        if args.counter not in (None, "off"):
            modes = {name: word for word, (name, _) in _COUNTS.items()}
            to_send |= {"COUNt MODe": modes[args.counter], "COUNt EVEnt": "ATRigger"}
        on = "OFF" if args.counter == "off" else "COUNt"
        want("counter", args.counter, "CTT", on, lambda _: _counter_of(now))
        for label, name in (
            ("sum_shown", "VMOde ADD"),
            ("ch2_inverted", "VMOde INVert"),
            ("bandwidth_limited", "VMOde BWLimit"),
        ):
            value = getattr(args, label)
            want(label, value, name, value, _switch)
        for label, name, read in (
            ("a_seconds_per_div", "HORizontal ASEcdiv", _number),
            ("b_seconds_per_div", "HORizontal BSEcdiv", _number),
            ("magnified", "HORizontal MAGnify", _switch),
            ("position_div", "HORizontal POSition", _number),
        ):
            value = getattr(sweeps, label)
            want(f"sweeps.{label}", value, name, value, read)
        want(
            "sweeps.shown",
            sweeps.shown,
            "HMOde",
            coded(_SHOWN, sweeps.shown),
            words(_SHOWN),
        )
        for label, name, table in (
            ("mode", "MODe", _MODES),
            ("source", "SOUrce", _SOURCES),
            ("coupling", "COUpling", _TRIGGER_COUPLINGS),
            ("slope", "SLOpe", _SLOPES),
        ):
            value = getattr(trigger, label)
            sent = coded(table, value)
            want(f"a_trigger.{label}", value, f"ATRigger {name}", sent, words(table))
        for label, name in (("level", "LEVel"), ("holdoff", "HOLdoff")):
            value = getattr(trigger, label)
            want(f"a_trigger.{label}", value, f"ATRigger {name}", value, _number)
        try:
            ready = [self._prepared(n, to_send[n]) for n in _ENTRIES if n in to_send]
        except ValueError as error:
            raise ToolError(f"{error}; {unchanged(ctx)}", unit=self.unit.name) from None
        for each in ready:
            ctx.send(*each)
        now = split_setup(self.setup_text(ctx))
        return [
            Accepted(setting=label, requested=value, accepted=read(now.get(name)))
            for label, value, name, read in wanted
        ]


def _counter_of(s: Mapping[str, str]) -> str | None:
    """Which function of the counter is on, by ``configure``'s names, or the scope's word."""
    on = s.get("CTT")
    if on is None or on.upper() == "OFF":
        return on and "off"
    what = _word(s.get("COUNt MODe"), {k: name for k, (name, _) in _COUNTS.items()})
    if not what or not _spells(on, "COUNt"):
        return on
    words = (s.get("COUNt EVEnt") or "").upper().startswith("WRE")
    return f"{what} of the word recognizer" if words else what


def _sweeps_calibrated(s: Mapping[str, str]) -> bool | None:
    """Whether the VAR knob is in its detent. It turns the A sweep if that's shown alone
    (bench), and else B (operators manual 070-6860-00, p. 5-14). None if what's shown isn't
    read."""
    shown = _word(s.get("HMOde"), _SHOWN)
    turned = "BSEcdiv" if shown in ("b", "a_and_b") else "ASEcdiv"
    return _is_step(_number(s.get(f"HORizontal {turned}"))) if shown else None


def _is_delay(s: Mapping[str, str]) -> bool:
    """Whether the time is that between two delays of the B sweep and not between cursors:
    with both sweeps shown always, and with B alone in the modes without a C (IG pp. 6-11,
    7-13). If what's shown can't be read, it may be."""
    shown = _word(s.get("HMOde"), _SHOWN)
    named = _word(s.get("DELTa MODe"), {"TIM": "yes", "PERT": "yes"}) is not None
    return shown in ("a_and_b", None) or (shown == "b" and named)


def _is_step(seconds: float | None) -> bool | None:
    """Whether it's one of a sweep's steps, 1, 2 or 5. Between them the VAR knob is turned
    (bench), and beyond the slowest, 0.5 s, too."""
    if not seconds:
        return None
    if seconds > 0.51:
        return False
    digit = seconds / 10 ** math.floor(math.log10(seconds) + 1e-9)
    return any(math.isclose(digit, step, rel_tol=1e-3) for step in (1, 2, 5))
