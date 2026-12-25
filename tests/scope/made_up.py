"""Scope families that nobody has, on the simulated Tektronix."""

import json
from dataclasses import replace
from itertools import product

from pydantic import Field

from beamfind.effects import Effect
from beamfind.instruments.base import (
    CallContext,
    IdentitySequence,
    ToolError,
    ToolInput,
    tool,
)
from beamfind.instruments.tek_mso2000 import TekMSO2000Family
from beamfind.scope.configure import ConfigureOut, Setting
from beamfind.scope.driver import ScopeDriver
from beamfind.scope.types import ChannelChange, SampleMeaning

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
        out._generation = ctx.unit.generation
        for ch, on in args.channels.items():
            read = self.channel_set(ctx, ch, ChannelChange(enabled=on))
            out.channels[ch] = {"enabled": Setting(requested=on, accepted=read.enabled)}
        if args.run is not None:
            (self.run if args.run else self.stop)(ctx)
            out.run = Setting(requested=args.run, accepted=self.running(ctx))
        return out

    return await self._configure(call, check, change, empty=args == Switches())


Plain = type(
    "Plain",
    (ScopeDriver,),
    {
        name: value
        for name, value in vars(TekMSO2000Family).items()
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
