"""What generators have in common that are asked for each value by itself, in SCPI.

An answer doesn't name its question, so each one counts only if it has the whole form that the
maker's guide gives. A family says that form (``number``), which word stands for what
(``switch``, ``sources`` of a sweep's start and of FM, ``spacings`` and ``fm_shapes``), and
whose guide it is (``guide``), for a note on an answer that it hasn't got.

A mode comes on as it was last used, which nobody has approved. ``as_new`` says for each one
what's read then, and set back while the output is still off: a part's name, its entry, what
goes out against it if it reads as none of the next, and by which words that is, or None for a
number."""

import re
from collections.abc import Mapping
from decimal import Decimal
from functools import partial
from typing import Final

from beamfind.catalog.scpi import render
from beamfind.generator.levels import Setting, Settings
from beamfind.generator.types import InstrumentError
from beamfind.instruments._two_channels import PARTS, SWING, TwoChannelGenerator
from beamfind.instruments.base import ToolError
from beamfind.workers import SequenceContext

_MOST_ERRORS = 64  # no guide says how long the list is, or it's shorter
# Settings by their catalog entries, and the argument's name there, as far as families have
# the same. So with the words that go out.
SETTINGS: Final = {
    "shape": ("source.function", "shape"),
    "polarity": ("output.polarity", "polarity"),
    "ramp_symmetry": ("source.ramp.symmetry", "symmetry"),
    "pulse_width": ("source.pulse.width", "width"),
    "pulse_duty": ("source.pulse.duty", "duty"),
    **{
        name: (f"source.{name}", name)
        for name in ("frequency", "amplitude", "offset", "high", "low")
    },
    "sweep": ("source.sweep", "state"),
    **{
        f"sweep_{x}": (f"source.sweep.{x}", x)
        for x in ("start", "stop", "time", "spacing")
    },
    "burst": ("source.burst", "state"),
    "burst_mode": ("source.burst.mode", "mode"),
    "burst_cycles": ("source.burst.cycles", "cycles"),
    "trigger_timer": ("source.burst.period", "period"),
    **{name: (name.replace("fm_", "source.fm."), name[3:]) for name in PARTS["fm"]},
}
WORDS: Final = {
    "shape": {"sine": "SINUSOID", "square": "SQUARE", "ramp": "RAMP"}
    | {"pulse": "PULSE", "dc": "DC"},
    "polarity": {"normal": "NORMAL", "inverted": "INVERTED"},
    "sweep_spacing": {"linear": "LINEAR", "logarithmic": "LOGARITHMIC"},
    "burst_mode": {"triggered": "TRIGGERED"},
    "fm_source": {"internal": "INTERNAL"},
    "fm_shape": {"sine": "SINUSOID", "square": "SQUARE", "triangle": "TRIANGLE"}
    | {"ramp": "RAMP", "negative_ramp": "NRAMP"},
}


class ScpiGenerator(TwoChannelGenerator):
    sweep_source = "source.sweep.source"  # the entry for what starts a sweep
    new_wave_s = (
        0.0  # how long a new waveform or a mode's switch keeps it from answering
    )

    # Answers

    def _ask(
        self, ctx: SequenceContext, entry: str, form: str, channel: str | None = None
    ) -> re.Match[str] | None:
        """The answer, or None if it hasn't this form."""
        args = {} if channel is None else self.at(channel)
        reply = ctx.query(entry, args)
        if (found := re.fullmatch(form, reply)) is None:
            asked = render(ctx._form(entry, "query"), args)
            ctx.note(
                f"{self.unit.name} answered {asked} with {reply!r}. {self.guide} has no"
                " such answer, so nothing in it counts."
            )
        return found

    def _word[T](
        self,
        ctx: SequenceContext,
        entry: str,
        words: Mapping[str, T],
        channel: str | None = None,
    ) -> T | None:
        found = self._ask(ctx, entry, "|".join(words), channel)
        return None if found is None else words[found[0]]

    def _number(
        self, ctx: SequenceContext, entry: str, channel: str, form: str | None = None
    ) -> float | None:
        found = self._ask(ctx, entry, form or self.number, channel)
        return None if found is None else float(found[0])

    def _sweep(self, ctx: SequenceContext, channel: str) -> Settings:
        """Whether it's on, and only then its parts. Without its source or its ends, which the
        levels hang on, it counts as unread."""
        if not (on := self._word(ctx, "source.sweep", self.switch, channel)):
            return {"sweep": on}
        start, stop, time_s = (
            self._number(ctx, f"source.sweep.{part}", channel)
            for part in ("start", "stop", "time")
        )
        spacing = self._word(ctx, "source.sweep.spacing", self.spacings, channel)
        source = self._word(ctx, self.sweep_source, self.sources, channel)
        if None in (start, stop, source):
            return {"sweep": None}
        return {
            "sweep": True,
            "sweep_start": start,
            "sweep_stop": stop,
            "sweep_time": time_s,
            "sweep_spacing": spacing,
            "sweep_direction": "down" if start > stop else "up",
            "sweep_source": source,
            "sweep_mode": {"internal": "auto", "manual": "manual"}.get(source),
        }

    def _fm(self, ctx: SequenceContext, channel: str) -> Settings:
        """The parts of FM that's on. Without its inner source and the deviation that the levels
        hang on it counts as unread. Its rate and its shape can be None by themselves."""
        source = self._word(ctx, "source.fm.source", self.sources, channel)
        settings: Settings = {"modulation": "fm", "modulation_source": source}
        up = None
        if source == "internal":
            up = self._number(ctx, "source.fm.deviation", channel)
        if up is None:
            return settings | {"fm": None}
        settings |= {"fm": True, "fm_source": source, "fm_deviation": up}
        settings["fm_frequency"] = self._number(ctx, "source.fm.frequency", channel)
        shape = self._word(ctx, "source.fm.shape", self.fm_shapes, channel)
        return settings | {"fm_shape": shape}

    def read_errors(
        self, ctx: SequenceContext, connecting: bool
    ) -> list[InstrumentError]:
        """SCPI's -500 only says that it was switched on."""
        errors = []
        for _ in range(_MOST_ERRORS):
            reply = ctx.query("system.error")
            found = re.fullmatch(r'\s*([+-]?\d+)\s*,\s*"(.*)"\s*', reply)
            if found is None:
                said = f"{self.unit.name} answered with {reply!r} in place of an error"
                return [*errors, InstrumentError("fault", said)]
            if (code := int(found[1])) == 0:
                return errors
            if code != -500:
                kind = "refusal" if -300 < code < -99 else "fault"
                errors.append(InstrumentError(kind, reply))
        said = f"{self.unit.name}'s list of errors didn't end"
        return [*errors, InstrumentError("fault", said)]

    # What none of them has

    def panel_locked(self, ctx: SequenceContext) -> bool | None:
        return None

    def read_limits(
        self, ctx: SequenceContext, channel: str
    ) -> dict[str, float | None]:
        return {}

    release_panel = TwoChannelGenerator._never  # it's never locked

    # What goes out

    def enter_write(self, ctx: SequenceContext, turning_off: bool) -> None:
        """No command here ends the remote mode, only a key."""
        ctx.record_remote("unknown")

    def leave_write(self, ctx: SequenceContext) -> None:
        ctx.record_remote("unknown")

    def set_vpp(self, ctx: SequenceContext, channel: str) -> None:
        ctx.send("source.unit", {**self.at(channel), "unit": "VPP"})

    def write_setting(
        self,
        ctx: SequenceContext,
        channel: str,
        name: str,
        value: Setting,
        current: Settings,
    ) -> set[str]:
        """No guide says that every new waveform ends a mode, so Beamfind does."""
        for mode in [m for m in self.modes if name == "shape" and current[m]]:
            entry, args = self._argument(mode, False)
            ctx.send(entry, {**self.at(channel), **args})
            self._new_wave()
            now = self._word(ctx, entry, self.switch, channel)
            if now is not False:
                raise self._astray(mode, False, now)
        moved = super().write_setting(ctx, channel, name, value, current)
        if name == "shape" or name in self.modes:
            self._new_wave()
        for what, entry, args, fits, words in (
            self.as_new[name] if value is True else ()
        ):
            # What the status shows may stay.
            if current[name] and current.get(what) is not None:
                continue
            read = partial(self._number, ctx, entry)
            if words is not None:
                read = partial(self._word, ctx, entry, words)
            if read(channel) not in fits:
                ctx.send(entry, {**self.at(channel), **args})
                if (now := read(channel)) not in fits:
                    raise self._astray(what, *args.values(), now)
        return moved

    def _new_wave(self) -> None:
        if self.new_wave_s:
            self.sleep(self.new_wave_s)

    def _astray(self, name: str, sent: Setting, read: Setting | None) -> ToolError:
        """For what no call asked for, in the class's words."""
        return ToolError(
            f"{name} did not read back as requested. Sent {sent!r}, read {read!r}."
            f" Check {self.unit.name}_status."
        )

    # untested: dg1000z-level-steps
    def setting_matches(self, name: str, value: Setting, after: Settings) -> bool:
        """An amplitude has steps of 0.1 mVpp or four digits, whichever is more. No guide says
        whether a program's is rounded to them, or another level."""
        if name not in SWING or None in (after[name], after["amplitude"]):
            return super().setting_matches(name, value, after)
        most = Decimal(str(max(abs(value), after["amplitude"])))
        step = max(1e-4, 10.0 ** (most.adjusted() - 3))
        return abs(after[name] - value) <= step * 1.001
