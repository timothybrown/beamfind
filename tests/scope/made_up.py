"""Scope families that nobody has, on the simulated Tektronix."""

import json
from dataclasses import replace
from itertools import product

from pydantic import Field

from beamfind.effects import Effect
from beamfind.instruments._tek_scope import TekScope
from beamfind.instruments.base import (
    CallContext,
    IdentitySequence,
    ToolError,
    ToolInput,
    tool,
)
from beamfind.instruments.tek_mso2000 import TekMSO2000Family
from beamfind.scope.configure import ConfigureOut, _setting
from beamfind.scope.driver import DigitalScope
from beamfind.scope.types import ChannelChange, SampleMeaning
from beamfind.transports.open import Vxi11

# What a family of the base alone doesn't write, the counter first, and two hooks that
# call super().
LEFT_OUT = {
    "acquisition_counter",
    "arm_single",
    "force_trigger",
    "channel_on",
    "waveform_read",
    "to_waveform",
    "sample_meaning",
    "may_be_placeholder",
    "digital_read",
    "to_digital",
    "setup_text",
    "learn_check",
    "setup_send",
    "check_wire",
    "check_limits",
}


class Switches(ToolInput):
    channels: dict[str, bool] = Field(default_factory=dict)
    run: bool | None = None


@tool(name="configure", title="Configure the scope", effect=Effect.CONFIGURE)
async def configure(self, call: CallContext, args: Switches) -> ConfigureOut:
    """Turn channels on or off, run or stop."""

    def check(row):
        for ch in args.channels:
            if row is not None and row.source_number(ch) is None:
                raise ToolError(f"{row.idn_model} has no {ch}", unit=self.unit.name)

    def change(ctx):
        out = ConfigureOut()
        for ch, on in args.channels.items():
            read = self.channel_set(ctx, ch, ChannelChange(enabled=on))
            out.channels[ch] = {"enabled": _setting(on, read.enabled)}
        if args.run is not None:
            (self.run if args.run else self.stop)(ctx)
            out.run = _setting(args.run, self.running(ctx))
        return out

    return await self._configure(call, check, change, empty=args == Switches())


Plain = type(
    "Plain",
    (DigitalScope,),
    {
        name: value
        for name, value in {**vars(TekScope), **vars(TekMSO2000Family)}.items()
        if not name.startswith(("__", "_abc")) and name not in LEFT_OUT
    }
    | {"__module__": __name__, "model": "plain_scope", "configure": configure},
)


class Clamp(TekMSO2000Family):
    """It counts its records, and nothing it says of them is the Tektronix's."""

    model = "clamp_scope"
    capabilities = replace(TekMSO2000Family.capabilities, record_divisions=12)

    def sample_meaning(self, raw):
        return SampleMeaning((-20, 30), "A", True)


class Unsigned(Clamp):
    """Its samples run from 0 to 255, 128 above what a recording keeps. It takes that off
    everywhere, except from what it ``forgets``."""

    model = "unsigned_scope"
    forgets = None

    def waveform_read(self, ctx, ch, *, width):
        raw = super().waveform_read(ctx, ch, width=width)
        if self.forgets == "samples":
            return replace(raw, codes=bytes(code ^ 128 for code in raw.codes))
        if self.forgets == "offset":
            yoff = str(float(raw.preamble["YOFF"]) + 128)
            return replace(raw, preamble=raw.preamble | {"YOFF": yoff})
        return raw

    def to_waveform(self, raw):
        """The right numbers, whatever it forgot in what is kept."""
        if self.forgets == "samples":
            raw = replace(raw, codes=bytes(code ^ 128 for code in raw.codes))
        wf = super().to_waveform(raw)
        return replace(wf, y_off=wf.y_off - 128) if self.forgets == "offset" else wf

    def sample_meaning(self, raw):
        clipped = (0, 255) if self.forgets == "clipping" else (-128, 127)
        return SampleMeaning(clipped, "V", None)


class Zeroing(TekMSO2000Family):
    """Its count can read 1 at the first look after RUN, so it's set to 0 before."""

    model = "zeroing_scope"
    writes_position = True
    place = None

    def zero_count(self, ctx):
        here = self.channel_get(ctx, "CH1").position_div
        if self.writes_position:
            self.channel_set(ctx, "CH1", ChannelChange(position_div=here))

    def check_single(self, ctx, base, asked):
        on = {ch for ch in ("CH1", "CH2") if self.channel_on(ctx, ch)}
        if base.seconds_per_div < (20e-9 if len(on.union(asked)) == 1 else 100e-9):
            raise ToolError(
                "this would take many acquisitions here", unit=self.unit.name
            )

    def record_place(self, ctx, base, asked):
        return self.place


class OnABus(Zeroing):
    """The same behind a network adapter, whose bus it shares."""

    model = "bus_scope"
    reached_by = (Vxi11(behind_adapter=True),)
    vid = None
    models = tuple(replace(row, pid=None) for row in TekMSO2000Family.models)
    no_class_requests = None
    quarantine_exit = "safe"
    reauthorize_on_quarantine = False
    quarantine_next_step = None
    identity_sequence = IdentitySequence()


class Manual(TekMSO2000Family):
    """It counts its records too, on commands from its manual that nobody has confirmed.
    ``catalog_in`` writes its catalog first."""

    model = "manual_scope"
    models = tuple(
        replace(row, from_manual=True, profile="made_up", bench_checked=frozenset())
        for row in TekMSO2000Family.models
        if row.idn_model == "MSO2024B"
    )
    checked_text = None
    identity_sequence = IdentitySequence()
    reauthorize_on_quarantine = False

    @classmethod
    def catalog_in(cls, folder):
        """The Tektronix's catalog, with a page for each command. Once somebody has
        confirmed a firmware, each query has its bench record too."""
        catalog = json.loads(TekMSO2000Family.catalog_path().read_text())
        for entry in catalog["entries"]:
            infixes = entry.get("infixes", {})
            ends = [range(low, high + 1) for low, high in infixes.values()]
            for kind in ("set", "query"):
                form = entry.get(kind)
                if not form or form.get("raw"):
                    continue
                texts = []
                for at in product(*ends):
                    text = form["wire"]
                    for name, number in zip(infixes, at, strict=True):
                        text = text.replace(f"{{{name}}}", str(number))
                    texts.append(text)
                form["manual_by_profile"] = {"made_up": dict.fromkeys(texts, "PG p. 1")}
                form.pop("verified_on_bench", None)
                if cls.models[0].bench_checked:
                    record = {"made_up": dict.fromkeys(texts, "a report")}
                    form["verified_by_profile"] = record
        path = folder / "manual_scope.json"
        path.write_text(json.dumps(catalog))
        index = TekMSO2000Family.index_path().read_text()
        path.with_name("manual_scope.index.json").write_text(index)
        cls.catalog_path = classmethod(lambda cls: path)
        return cls


class Confirmed(Manual):
    """Somebody has confirmed it on the simulator's firmware, and on no other."""

    models = tuple(
        replace(row, bench_checked=frozenset({"v1.56"})) for row in Manual.models
    )
    checked_text = "an MSO2024B on firmware v1.56"
    identity_sequence = IdentitySequence()
