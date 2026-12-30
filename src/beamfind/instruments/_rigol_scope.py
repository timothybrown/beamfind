"""What Rigol's oscilloscopes since the DS1000Z have in common: their words, their error
list, their settings and the points of their screen.

``RigolScope`` is the ``UncountedScope`` of the families here. Every command goes by its ID
in the family's own catalog, so where two families spell one differently the code is the
same. What differs is an attribute or a small method of the family. The pages in the
comments are those of the DS1000Z's guide (DS PG), of the DHO800's (DHO PG) and of the
MSO5000's (MSO PG)."""

import math
import re
import zlib
from abc import ABCMeta
from collections.abc import Mapping
from contextlib import nullcontext
from types import MappingProxyType
from typing import Any

from beamfind.catalog.scpi import ParsedCommand
from beamfind.instruments.base import OutputState, ToolError
from beamfind.scope.driver import PanelLock, StopAfter, TimedScreenImage
from beamfind.scope.types import (
    AUTO,
    AcquisitionChange,
    AcquisitionSettings,
    ChannelChange,
    ChannelSettings,
    LogicChange,
    RawWaveform,
    SampleMeaning,
    Timebase,
    TimebaseChange,
    TriggerChange,
    TriggerSettings,
    whole_png,
)
from beamfind.scope.uncounted import (
    NOTHING_TO_SEND,
    ChannelDetails,
    ScopeDetails,
    Turned,
    UncountedScope,
)
from beamfind.scope.waveform import Waveform, validity
from beamfind.scope.with_generator import GeneratorScope
from beamfind.transports.base import ContractViolation
from beamfind.workers import SequenceContext

# What the replies say, and the words that go out for them.
SWITCH = {"1": True, "0": False}
_COUPLINGS = {"AC": "ac", "DC": "dc", "GND": "gnd"}
_BANDWIDTHS = {"20M": "20mhz", "100M": "100mhz", "200M": "200mhz", "250M": "250mhz"}
_BANDWIDTHS |= {"OFF": "full"}
_UNITS = {"VOLT": "V", "WATT": "W", "AMP": "A", "UNKN": "unknown"}
TIME_MODES = {"MAIN": "yt", "XY": "xy", "ROLL": "roll"}
SWEEPS = {"AUTO": "auto", "NORM": "normal", "SING": "single"}
_SLOPES = {"POS": "rising", "NEG": "falling", "RFAL": "either"}
_TRIGGER_COUPLINGS = {
    "AC": "ac", "DC": "dc", "LFR": "low-frequency reject", "HFR": "high-frequency reject",
}  # fmt: skip
SOURCES = {f"CHAN{n}": f"CH{n}" for n in range(1, 5)}
SOURCES |= {f"D{n}": f"D{n}" for n in range(16)}
# The types that have a holdoff (DS PG p. 2-165, DHO PG p. 303).
_HOLDOFF_TYPES = ("EDGE", "PULS", "RUNT", "WIND", "SLOP", "PATT", "DEL", "DUR")
# Only for some types and sources (DS PG pp. 2-164 to 2-168).
_SOME_TRIGGERS = (
    "trigger.holdoff", "trigger.coupling", "trigger.noise_reject",
    "trigger.edge.source", "trigger.edge.slope", "trigger.edge.level",
)  # fmt: skip
_ANY_EDGE = ("trigger.edge.source", "trigger.edge.slope")
_STATUS = ("TD", "WAIT", "RUN", "AUTO", "STOP")  # DS PG p. 2-164
_SEND = {
    "slope": {"rising": "POSitive", "falling": "NEGative", "either": "RFALl"},
    "mode": {"auto": "AUTO", "normal": "NORMal"},
}  # fmt: skip
# The generator's switch: one guide has 1 and 0, the other ON and OFF.
SWITCHED: Mapping[str, OutputState] = MappingProxyType(
    {"1": "on", "ON": "on", "0": "off", "OFF": "off"}
)
# An owner's scope began a Single again when it came less than this after a setting.
# untested: dho800-waits
SETTLES_S = 1.5
# untested: dho800-normal-mode
SET_TO_NORMAL = (
    "The scope's trigger mode was auto, in which a single recording can end without a"
    " trigger. Beamfind set it to normal."
)
ABSENT_NEXT_STEP = (
    f"{NOTHING_TO_SEND} Otherwise check that the scope is on and connected, then call"
    " again: that opens a new connection. If it still doesn't answer, unplug its USB or"
    " network cable and plug it in again, and if that doesn't help, switch it off and on"
)
NUMBER = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[Ee][+-]?\d+)?")
_WHOLE = re.compile(r"[+-]?\d+")
_ERROR = re.compile(r'([+-]?\d+)\s*,\s*"?(.*?)"?')
_MOST_ERRORS = 30  # neither guide says how many there can be


def out_by_hand(scope: str, plain: str) -> str:
    """The way out for a scope that never answers about a generator it doesn't have: no
    turn-off reads off then, so Beamfind changes nothing about its entry."""
    return (
        f"If {scope} has no generator option, or its trial is over, it may never answer"
        " this driver's questions. Then, once GI and GII are off at the scope, the user"
        f" changes `driver` to {plain} in the bench file by hand and runs"
        " `beamfind restart --force`. The scope's page says how"
    )


def _fields(preamble: str) -> tuple[list[str], list[float]]:
    """What it has between its commas, as text and as numbers. NaN isn't a number."""
    fields = [field.strip() for field in preamble.split(",")]
    return fields, [float(f) if NUMBER.fullmatch(f) else math.nan for f in fields]


def _without_spoiled_text(png: bytes) -> bytes:
    """A picture without the texts in it whose checksum is wrong, as an owner's DS1202Z-E
    sent them. The image's own parts stay as they came, for ``whole_png`` to check."""
    # untested: ds1000z-picture-text
    kept, at = png[:8], 8
    while at + 12 <= len(png):
        end = at + 12 + int.from_bytes(png[at : at + 4])
        body, checksum = png[at + 4 : end - 4], png[end - 4 : end]
        text = body[:4] in (b"tEXt", b"zTXt", b"iTXt")
        if not text or zlib.crc32(body).to_bytes(4) == checksum:
            kept += png[at:end]
        at = end
    return kept + png[at:]


class RigolScope(UncountedScope, metaclass=ABCMeta):
    """The base of a family. Its attributes, beside those of ``UncountedScope``:

    - ``sources``: each word for an edge trigger's source, and what it's called here.
      ``line_source`` is the word for the mains, if the family has it.
    - ``trigger_types``: the types of a trigger that have no holdoff, and
      ``holdoff_types`` those that have one.
    - ``acquisitions``: each acquisition mode's word, and what it's called here.
      ``sent_acquisitions`` has the long words of those that Beamfind sets.
    - ``screen_points``: how many a read of the screen gives. ``levels`` is how many of
      their codes make a division, ``rails`` their lowest and highest, less the middle.
    - ``point_format``: the word for their format, and its number in the preamble.
      ``counts_apart`` says whether their count is a setting of its own.
    - ``picture``: the arguments that ask for a PNG.
    - ``points_within_s`` and ``picture_within_s``: how long one answer with points or a
      picture may take, if that's less than the catalog's time.
    - ``depths``: each record length and how it's sent, if that isn't its number.
    - ``shows_first``: whether a channel that's off ignores its settings, so that one is
      turned on before the rest goes out.
    - ``elsewhere``: the models of the family that another driver has, and its name.

    They have no annotations here, which ``check_kept`` would take for a change of the
    scope class's own."""

    line_source = None
    holdoff_types = _HOLDOFF_TYPES
    counts_apart = shows_first = False
    depths = MappingProxyType({})
    points_within_s = picture_within_s = None
    elsewhere = MappingProxyType({})

    @classmethod
    def unlisted(cls, maker: str, model: str, reply: str) -> str:
        said = super().unlisted(maker, model, reply)
        other = cls.elsewhere.get(cls.name_of(model))
        if other is None or not maker.upper().startswith("RIGOL"):
            return said
        return f"{said}: its driver is {other}. Use that in the bench file"

    @staticmethod
    def name_of(model: str) -> str:
        """How ``elsewhere`` writes a model that ``*IDN?`` gives."""
        return model

    # Replies. One in none of the known forms is None: not read.

    def _reply(self, ctx: SequenceContext, entry: str, n: int | None = None) -> str:
        try:
            return ctx.query(entry, n and {"n": n}).strip()
        except ContractViolation:
            return ""

    def _word[T](
        self, ctx: SequenceContext, entry: str, words: Mapping[str, T], n=None
    ) -> T | None:
        return words.get(self._reply(ctx, entry, n))

    def _real(self, ctx: SequenceContext, entry: str, n=None) -> float | None:
        reply = self._reply(ctx, entry, n)
        return float(reply) if NUMBER.fullmatch(reply) else None

    def _above_0(self, ctx: SequenceContext, entry: str, n=None) -> float | None:
        value = self._real(ctx, entry, n)
        return value if value is not None and value > 0 else None

    def _whole(self, ctx: SequenceContext, entry: str) -> int | None:
        reply = self._reply(ctx, entry)
        return int(reply) if _WHOLE.fullmatch(reply) else None

    def _n(self, ctx: SequenceContext, ch: str) -> int:
        """A channel's number, if this model has it. Nothing is sent."""
        assert ctx.unit.identity is not None
        names = ctx.unit.identity.row.channel_names()
        if ch not in names:
            raise ToolError(
                f"{self.unit.name} has CH1 to {names[-1]}, and no {ch}",
                unit=self.unit.name,
            )
        return int(ch[2:])

    # Direct queries

    def before_query(self, ctx: SequenceContext, parsed: ParsedCommand) -> None:
        """Refuse what the guide has only for some models, triggers or modes: the scope may
        not answer it, and a lost answer costs the connection (DS PG pp. 2-161 to 2-168)."""
        entry, why = parsed.entry.id, None
        if "n" in parsed.args:
            self._n(ctx, f"CH{parsed.args['n']}")
        if entry == "timebase.offset":
            mode = self._time_mode(ctx)
            if mode is None or self._rolls(ctx, mode):
                why = "the scope runs in roll mode, or its time mode couldn't be read"
        elif entry in _SOME_TRIGGERS:
            now = self.trigger_get(ctx)
            channel = (now.source or "").startswith("CH")
            if entry == "trigger.holdoff":
                if self._reply(ctx, "trigger.type") not in self.holdoff_types:
                    why = f"the trigger's type is {now.type or 'not read'}"
            elif now.type != "edge" or not (
                channel
                or entry in _ANY_EDGE
                or (entry == "trigger.edge.level" and self._has_level(now.source))
            ):
                why = "that needs an edge trigger on one of its channels"
        if why:
            raise ToolError(
                f"the scope may not answer {parsed.form.wire}: {why}; it wasn't sent",
                unit=self.unit.name,
                next_step=f"{self.unit.name}_status has every setting that applies now",
            )

    # Session

    def on_connect(self, ctx: SequenceContext) -> None:
        """Reads only: the errors from before, so that no call takes them for its own."""
        for error in self.read_errors(ctx):
            ctx.note(f"The scope had this error from before: {error}")

    def collect_errors(self, ctx: SequenceContext) -> list[str]:
        return self.read_errors(ctx)

    def read_errors(self, ctx: SequenceContext) -> list[str]:
        """Each query takes one off (DS PG p. 2-150, DHO PG p. 268). 0 is taken for none left,
        which neither guide says. The rest stays for the next call if a turn-off waits."""
        found = []
        while len(found) < _MOST_ERRORS and not (
            self.output_bearing and ctx.turn_off_waiting
        ):
            try:
                reply = ctx.query("system.error").strip()
            except ContractViolation as error:
                ctx.poison(str(error))
            error = _ERROR.fullmatch(reply)
            if error is None:
                ctx.poison(f":SYSTem:ERRor? read {reply!r}, not a number and a text")
            if int(error[1]) == 0:
                break
            found.append(f"{error[1]} {error[2]}")
        return found

    def panel_lock_state(self, ctx: SequenceContext) -> PanelLock:
        locked = self._word(ctx, "system.lock", SWITCH)
        return {None: "unknown", True: "locked", False: "unlocked"}[locked]

    def panel_release(self, ctx: SequenceContext) -> None:
        ctx.send("system.lock", {"state": "OFF"})

    # Channels

    def channel_get(self, ctx: SequenceContext, ch: str) -> ChannelSettings:
        n = self._n(ctx, ch)
        return ChannelSettings(
            enabled=self._word(ctx, "channel.display", SWITCH, n),
            volts_per_div=self._above_0(ctx, "channel.scale", n),
            offset_v=self._real(ctx, "channel.offset", n),
            coupling=self._word(ctx, "channel.coupling", _COUPLINGS, n),
            probe_ratio=self._above_0(ctx, "channel.probe", n),
            bandwidth_limit=self._word(ctx, "channel.bandwidth", _BANDWIDTHS, n),
        )

    def channel_details(self, ctx: SequenceContext, ch: str) -> ChannelDetails:
        n = self._n(ctx, ch)
        return ChannelDetails(
            unit=self._word(ctx, "channel.unit", _UNITS, n),
            inverted=self._word(ctx, "channel.invert", SWITCH, n),
            fine_scale=self._word(ctx, "channel.fine_scale", SWITCH, n),
        )

    def channel_set(
        self, ctx: SequenceContext, ch: str, change: ChannelChange
    ) -> ChannelSettings:
        """The probe ratio first, which moves the others (DS PG p. 2-14, DHO PG p. 76)."""
        n = self._n(ctx, ch)
        sends = (
            ("probe", "ratio", change.probe_ratio),
            ("scale", "volts_per_div", change.volts_per_div),
            ("offset", "volts", change.offset_v),
            ("coupling", "coupling", change.coupling and change.coupling.upper()),
            (
                "bandwidth",
                "limit",
                {word: sent for sent, word in _BANDWIDTHS.items()}.get(
                    change.bandwidth_limit
                ),
            ),
            ("display", "state", change.enabled),
        )
        if self.shows_first and change.enabled:
            sends = (sends[-1], *sends[:-1])
        for entry, name, value in sends:
            if value is not None:
                ctx.send(f"channel.{entry}", {"n": n, name: value})
        return self.channel_get(ctx, ch)

    def probe_ratio_settable(self, ctx: SequenceContext, ch: str) -> bool:
        """The scope knows no probe that sets its own."""
        return bool(self._n(ctx, ch))

    # Time

    def _time_mode(self, ctx: SequenceContext) -> str | None:
        """ "yt", "xy" or "roll"."""
        return self._word(ctx, "timebase.mode", TIME_MODES)

    def _rolls(self, ctx: SequenceContext, mode: str | None) -> bool:
        """Whether it has no offset, which it lacks only while it runs in roll mode (DS PG
        p. 2-161, DHO PG p. 289)."""
        return mode == "roll" and self.running(ctx) is not False

    def _points_in(self, reply: str) -> int | None:
        """How many points an answer about the depth says. It can come as 1.000E+6 (DHO PG
        p. 21). No I/O."""
        points = float(reply) if NUMBER.fullmatch(reply) else 0.0
        return int(points) if points >= 1 and points.is_integer() else None

    def _depth_word(self, length: int | str) -> str:
        """How a record length is sent. No I/O."""
        if not self.depths:
            return str(length).upper()
        if length != "auto" and length not in self.depths:
            raise ToolError(
                f"the scope has no record_length {length}. It has"
                f" {', '.join(map(str, self.depths))}, the longest with fewer channels on",
                unit=self.unit.name,
            )
        return self.depths.get(length, "AUTO")

    def timebase_get(self, ctx: SequenceContext) -> Timebase:
        depth = self._reply(ctx, "acquire.depth")
        points = self._points_in(depth)
        rolls = self._rolls(ctx, self._time_mode(ctx))
        return Timebase(
            seconds_per_div=self._above_0(ctx, "timebase.scale"),
            delay_s=None if rolls else self._real(ctx, "timebase.offset"),
            record_length_nominal=AUTO if depth == "AUTO" else points,
            record_length_actual=points,
        )

    def timebase_set(self, ctx: SequenceContext, change: TimebaseChange) -> Timebase:
        length = change.record_length_nominal
        points = None if length is None else self._depth_word(length)
        if change.seconds_per_div is not None:
            ctx.send("timebase.scale", {"seconds_per_div": change.seconds_per_div})
        if points is not None:
            ctx.send("acquire.depth", {"points": points})
        if change.delay_s is not None:
            ctx.send("timebase.offset", {"seconds": change.delay_s})
        return self.timebase_get(ctx)

    # Trigger

    def _has_level(self, source: str | None) -> bool:
        """DS PG p. 2-168."""
        return (source or "").startswith("CH")

    def trigger_get(self, ctx: SequenceContext) -> TriggerSettings:
        """Only what applies to the type: the scope may not answer the rest."""
        types = self.holdoff_types + self.trigger_types
        kind = self._reply(ctx, "trigger.type")
        source = slope = level = None
        if kind == "EDGE":
            source = self._word(ctx, "trigger.edge.source", self.sources)
            slope = self._word(ctx, "trigger.edge.slope", _SLOPES)
            if self._has_level(source):
                level = self._real(ctx, "trigger.edge.level")
        holdoff = None
        if kind in self.holdoff_types:
            holdoff = self._above_0(ctx, "trigger.holdoff")
        return TriggerSettings(
            type=kind.lower() if kind in types else None,
            mode=self._word(ctx, "trigger.sweep", SWEEPS),
            source=source,
            slope=slope,
            level_v=level,
            holdoff_s=holdoff,
        )

    def trigger_set(
        self, ctx: SequenceContext, change: TriggerChange | LogicChange
    ) -> TriggerSettings:
        assert isinstance(change, TriggerChange)
        source = change.source
        if source is not None:
            if source == "line" and self.line_source is None:
                raise ToolError(
                    "this scope can't trigger on the mains", unit=self.unit.name
                )
            line = source == "line"
            source = self.line_source if line else f"CHANnel{self._n(ctx, source)}"
        sends = (
            ("trigger.type", "type", change.type and change.type.upper()),
            ("trigger.edge.source", "source", source),
            ("trigger.edge.slope", "slope", _SEND["slope"].get(change.slope)),
            ("trigger.edge.level", "volts", change.level_v),
            ("trigger.holdoff", "seconds", change.holdoff_s),
            ("trigger.sweep", "sweep", _SEND["mode"].get(change.mode)),
        )
        for entry, name, value in sends:
            if value is not None:
                ctx.send(entry, {name: value})
        return self.trigger_get(ctx)

    def _position(self, ctx: SequenceContext) -> int | None:
        return self._whole(ctx, "trigger.position")

    def scope_details(
        self, ctx: SequenceContext, trigger: TriggerSettings
    ) -> ScopeDetails:
        coupling = noise = None
        if trigger.source is not None and trigger.source.startswith("CH"):
            coupling = self._word(ctx, "trigger.coupling", _TRIGGER_COUPLINGS)
            noise = self._word(ctx, "trigger.noise_reject", SWITCH)
        return ScopeDetails(
            sample_rate_hz=self._above_0(ctx, "acquire.rate"),
            time_mode=self._time_mode(ctx),
            zoom=self._word(ctx, "timebase.zoom", SWITCH),
            trigger_coupling=coupling,
            noise_reject=noise,
            trigger_position=self._position(ctx),
        )

    # Acquisition

    def status_word(self, ctx: SequenceContext) -> str | None:
        return self._word(ctx, "trigger.status", {word: word for word in _STATUS})

    def says_stopped(self, word: str) -> bool:
        """The state after a :STOP (DS PG pp. 2-114, 2-224, DHO PG p. 302)."""
        return word == "STOP"

    def acquisition_get(self, ctx: SequenceContext) -> AcquisitionSettings:
        mode = self._word(ctx, "acquire.type", self.acquisitions)
        averages = self._whole(ctx, "acquire.averages") if mode == "average" else None
        running = self.running(ctx)
        return AcquisitionSettings(mode=mode, averages=averages, running=running)

    def acquisition_set(
        self, ctx: SequenceContext, change: AcquisitionChange
    ) -> AcquisitionSettings:
        """A mode that the family lacks isn't sent: the read-back then says that it wasn't
        taken."""
        if change.mode in (None, "average") or change.averages is not None:
            raise ToolError(
                "Beamfind doesn't set averages on this scope, which has no way to tell"
                " how many are done",
                unit=self.unit.name,
            )
        if change.mode in self.sent_acquisitions:
            ctx.send("acquire.type", {"type": self.sent_acquisitions[change.mode]})
        return self.acquisition_get(ctx)

    def run(self, ctx: SequenceContext) -> None:
        ctx.send("acquire.run")

    def stop(self, ctx: SequenceContext) -> None:
        ctx.send("acquire.stop")

    def single(self, ctx: SequenceContext) -> None:
        ctx.send("acquire.single")

    def single_in_normal(self, ctx: SequenceContext) -> None:
        """An owner's scope ended a Single in AUTO without a trigger. Another's began it
        again when a setting had just been sent."""
        # untested: dho800-normal-mode
        mode = self._word(ctx, "trigger.sweep", SWEEPS)
        if mode != "normal":  # after a Single it may be back at what it was before
            ctx.send("trigger.sweep", {"sweep": "NORMal"})
        if mode == "auto":
            ctx.note(SET_TO_NORMAL)
        # untested: dho800-waits
        self.sleep(SETTLES_S)
        if mode != "normal" and self._word(ctx, "trigger.sweep", SWEEPS) != "normal":
            raise ToolError(
                "the scope didn't take the normal trigger mode, and in another one a single"
                " recording can end without a trigger",
                unit=self.unit.name,
                next_step="set the trigger mode to normal at the scope, then try again",
            )
        ctx.send("acquire.single")

    def force(self, ctx: SequenceContext) -> None:
        ctx.send("trigger.force")

    def stop_after(self, ctx: SequenceContext) -> StopAfter | None:
        sweep = self._word(ctx, "trigger.sweep", SWEEPS)
        if sweep is None:
            return None
        return "sequence" if sweep == "single" else "runstop"

    # The screen's points

    def channel_on(self, ctx: SequenceContext, ch: str) -> bool:
        on = self._word(ctx, "channel.display", SWITCH, self._n(ctx, ch))
        if on is None:
            raise ToolError(f"couldn't read whether {ch} is on", unit=self.unit.name)
        return on

    def _check_on(self, ctx: SequenceContext, ch: str) -> None:
        if not self.channel_on(ctx, ch):
            raise ToolError(
                f"{ch} is off, so it isn't on the screen", unit=self.unit.name
            )

    def waveform_read(
        self, ctx: SequenceContext, ch: str, *, width: int
    ) -> RawWaveform:
        """The points of the screen (DS PG pp. 2-222 to 2-230, DHO PG pp. 401 to 414), and
        beside them what tells their volts and times. Samples and offset lose the middle of
        their range, since a recording's are signed. The numbers are read before and after,
        and have to fit the scale: a channel that isn't in the recording may answer with
        noise. Each setting is read back, since a channel that's off can be refused, with
        the one from before still chosen."""
        n, count, (word, number) = (
            self._n(ctx, ch),
            self.screen_points,
            self.point_format,
        )
        if width != self.bytes_a_point:
            size = {1: "one byte", 2: "two bytes"}[self.bytes_a_point]
            raise ToolError(f"this scope's points are read as {size} each")
        self._check_on(ctx, ch)
        asked = [
            ("source", "source", f"CHANnel{n}", f"CHAN{n}"),
            ("mode", "mode", "NORMal", "NORM"),
            ("format", "format", word, word),
            ("start", "point", 1, 1),
            ("stop", "point", count, count),
        ]
        if self.counts_apart:
            asked.append(("points", "points", count, count))
        for entry, name, value, reads in asked:
            ctx.send(f"waveform.{entry}", {name: value})
            reply = self._reply(ctx, f"waveform.{entry}")
            whole = isinstance(reads, int) and _WHOLE.fullmatch(reply)
            if (int(reply) if whole else reply) != reads:
                raise ToolError(
                    f"the scope didn't take the waveform's {entry}: it reads {reply!r},"
                    f" not {reads}",
                    unit=self.unit.name,
                    # An owner's DHO814 gave only what a slow recording had so far.
                    next_step="stop the scope (run false), then read the screen"
                    if entry == "stop"
                    else None,
                )
        preamble = self._reply(ctx, "waveform.preamble")
        details = self.channel_details(ctx, ch)
        # One with outputs has no such mark, which would hold up its stop after a restart.
        reading = f"reading {ch} from the screen"
        with nullcontext() if self.output_bearing else ctx.busy(10, reading):
            self._check_on(ctx, ch)
            codes = ctx.query_bytes("waveform.data", deadline_s=self.points_within_s)
        if len(codes) != count * width:
            came = f"{len(codes) / width:g}"
            raise Turned(f"it came as {came} points, not {count}")
        after = self._reply(ctx, "waveform.preamble")
        same = details == self.channel_details(ctx, ch)
        scale = self._above_0(ctx, "channel.scale", n)
        time_scale = self._above_0(ctx, "timebase.scale")
        fields, numbers = _fields(preamble)
        if len(fields) != 10 or numbers[:3] != [number, 0, count] or numbers[6] != 0:
            raise Turned(
                f"its preamble isn't that of the screen's {count} points: {preamble!r}"
            )
        # The fourth field may count the averages that are done.
        if not same or _fields(after)[1][4:] != numbers[4:]:
            raise Turned("somebody was changing it while it was read")
        step, origin, reference = numbers[7:]
        # DS PG pp. 2-227 and 2-228, DHO PG pp. 408 and 410.
        fits = self._step_fits(step, (scale or 0) / self.levels, ch)
        fits &= math.isclose(numbers[4], (time_scale or 0) / 100, rel_tol=0.01)
        if not fits or not math.isfinite(origin + reference + numbers[5]):
            raise Turned(
                f"its numbers don't fit its scale or the time ({fields[7]} a step,"
                f" {fields[4]} s a point), so it may not be in the recording that the"
                " scope holds"
            )
        if (why := self._doubt(ctx, n, scale or 0, numbers)) is not None:
            raise Turned(why)
        if details.unit is None:
            raise ToolError(f"couldn't read {ch}'s unit", unit=self.unit.name)
        middle = 1 << (8 * width - 1)
        kept: dict[str, Any] = {
            "XZERO": fields[5],
            "XINCR": fields[4],
            "YMULT": fields[7],
            "YOFF": f"{origin + reference - middle:.17g}",
            "YZERO": "0",
            "UNIT": details.unit,
            "INVERTED": {None: "", True: "1", False: "0"}[details.inverted],
            "PREAMBLE": preamble,
        }
        import numpy as np

        # The low byte comes first, and a recording is kept with the high one first. Turning
        # the highest bit is the same as taking the middle off.
        signed = np.frombuffer(codes, f"<u{width}") ^ middle
        return RawWaveform(ch, kept, signed.astype(f">u{width}").tobytes(), width, None)

    def _step_fits(self, step: float, by_scale: float, ch: str) -> bool:
        """Whether a code's step is the one that the channel's scale gives."""
        return math.isclose(step, by_scale, rel_tol=1e-3)

    def _doubt(
        self, ctx: SequenceContext, n: int, scale: float, preamble: list[float]
    ) -> str | None:
        """What else speaks against a channel's numbers, or None."""
        return None

    def to_waveform(self, raw: RawWaveform) -> Waveform:
        import numpy as np

        codes = np.frombuffer(raw.codes, dtype=f">i{raw.width}")
        clipped = self.sample_meaning(raw).clipped
        return Waveform(
            channel=raw.channel,
            codes=codes,
            t0=float(raw.preamble["XZERO"]),
            dt=float(raw.preamble["XINCR"]),
            y_mult=float(raw.preamble["YMULT"]),
            y_off=float(raw.preamble["YOFF"]),
            y_zero=0.0,
            valid=validity(codes, rails=clipped),
            provenance={"rails": list(clipped)},
        )

    def sample_meaning(self, raw: RawWaveform) -> SampleMeaning:
        """What's at the edge of the codes' range or beyond was cut off."""
        inverted = {"1": True, "0": False}.get(raw.preamble["INVERTED"])
        return SampleMeaning(self.rails, raw.preamble["UNIT"], inverted)

    def _as_png(self, picture: bytes) -> bytes:
        return _without_spoiled_text(picture)

    def screen_image(self, ctx: SequenceContext) -> TimedScreenImage:
        """A PNG. It takes no setting."""
        running, taken = self.running(ctx), self.services.wall()
        if running is None:
            raise ToolError("couldn't read whether the scope runs", unit=self.unit.name)
        png = self._as_png(
            ctx.query_bytes(
                "screen.image", dict(self.picture), deadline_s=self.picture_within_s
            )
        )
        if not whole_png(png):
            raise ToolError(
                f"the picture came broken or cut off, in {len(png)} bytes",
                unit=self.unit.name,
                next_step="take it again",
            )
        return TimedScreenImage(png, {}, True, running, "unknown", taken)


class WithBodePlot(GeneratorScope, metaclass=ABCMeta):
    """A scope whose generator a Bode plot sweeps too, with a switch of its own. No guide
    says whether the output's OFF ends that, nor what the output's switch reads meanwhile.
    So each stop ends both, and off means that both read off. It comes before the family's
    ``RigolScope``."""

    _sweep_unread = False

    def _number(self, channel: str) -> int | None:
        """The output's number in a command, if there are two."""
        return int(channel[3:]) if len(self.switched) > 1 else None

    # untested: dho800-generator
    def read_output(self, ctx: SequenceContext, channel: str) -> OutputState:
        """DHO PG pp. 65 and 275, MSO PG pp. 2-7 and 2-160. The Bode plot
        first: one that ends between the two questions may have put the output on again."""
        both = {
            self._word(ctx, "bode.run", SWITCHED),
            self._word(ctx, "generator.output", SWITCHED, self._number(channel)),
        }
        self._sweep_unread = None in both
        if "on" in both:
            return "on"
        return "off" if both == {"off"} else "unknown"

    def unknown_because(self, channel: str) -> str | None:
        if not self._sweep_unread:
            return None
        return (
            "The scope gave no clear answer about its generator's output or its Bode plot,"
            " which uses it too. Look at both at the scope."
        )

    def send_off(self, ctx: SequenceContext, channel: str) -> None:
        """The output's comes last, in case the end of a Bode plot puts back what was
        before it, on either output."""
        ctx.send("bode.run", {"state": "OFF"})
        n = self._number(channel)
        ctx.send("generator.output", {"state": "OFF"} | ({"n": n} if n else {}))
