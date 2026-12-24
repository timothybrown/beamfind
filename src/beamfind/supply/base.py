"""What every supply is held to, in no more than a contract.

    SupplyDriver                 the eight tools, the limits, what a stop needs
    ├─ MainSwitchSupply          one switch lights every enabled output (``main_switch``)
    └─ SeparateSwitchSupply      a switch for each output (``driver``)

The two types differ in what a switch means: what is on, what an ON lights, what is sent
for it and what an OFF reaches. Each has sequences of its own, and shares what
``DRIVERS.md`` lists under "Supply families"."""

from typing import ClassVar, Final, Literal

from beamfind.effects import Effect
from beamfind.instruments.base import Driver, equipment_class, tool_effects
from beamfind.supply.limits import SUPPLY_LIMITS

TOOLS: Final = {
    "status": Effect.PASSIVE,
    "configure": Effect.CONFIGURE,
    "preview_output_on": Effect.PASSIVE,
    "output_on": Effect.ENERGIZE,
    "set_live": Effect.ENERGIZE,
    "output_off": Effect.CONFIGURE,
    "limits_lower": Effect.CONFIGURE,
    "limits_raise": Effect.ENERGIZE,
}


@equipment_class
class SupplyDriver(Driver):
    """The base of both types. It has no sequence and does no I/O."""

    output_bearing = True
    quarantine_exit = "safe"
    # How the outputs are switched, which each type says.
    switches: ClassVar[Literal["main", "separate"] | None] = None

    @classmethod
    def check_class(cls) -> None:
        name = cls.__qualname__
        if cls.switches is None:
            raise TypeError(
                f"{name} must say how its outputs are switched: subclass"
                " MainSwitchSupply or SeparateSwitchSupply"
            )
        if not cls.output_bearing or cls.quarantine_exit != "safe":
            raise TypeError(
                f'{name} is a supply: output_bearing is True, quarantine_exit "safe"'
            )
        found = tool_effects(cls)
        if wrong := [t for t, effect in TOOLS.items() if found.get(t) is not effect]:
            raise TypeError(
                f"{name} lacks a tool that every supply has, or gives it another"
                f" effect: {', '.join(wrong)}"
            )
        model = cls.limits_model
        if (
            model is None
            or model.fields != SUPPLY_LIMITS.fields
            or not model.caps <= SUPPLY_LIMITS.caps
        ):
            raise TypeError(
                f"{name}.limits_model must have the fields of SUPPLY_LIMITS, and no cap"
                " beyond its caps"
            )
