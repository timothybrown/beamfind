"""What every supply is held to, whichever way its outputs are switched."""

import pytest

from beamfind.effects import Effect
from beamfind.instruments.base import (
    CallContext,
    IdentitySequence,
    ToolResult,
    check_driver,
    tool,
)
from beamfind.instruments.keithley2230 import Keithley2230
from beamfind.instruments.rigol_dp800 import RigolDP800
from beamfind.limits import FieldKind, LimitField, LimitsModel
from beamfind.supply.base import SupplyDriver
from beamfind.supply.limits import SUPPLY_FIELDS
from beamfind.supply.types import StatusArgs


def _tool(name, effect):
    async def run(self, call: CallContext, args: StatusArgs) -> ToolResult: ...

    return tool(name=name, title="A tool", effect=effect)(run)


MORE_FIELDS = (*SUPPLY_FIELDS, LimitField("watts", FieldKind.CEILING, minimum=0))


@pytest.mark.parametrize("family", [Keithley2230, RigolDP800])
def test_every_supply_keeps_the_contract(family):
    check_driver(family)
    assert issubclass(family, SupplyDriver)

    own = {"__module__": __name__, "identity_sequence": IdentitySequence()}

    def check(**attributes):
        check_driver(type("Variant", (family,), own | attributes))

    check()
    for attributes, wanted in (
        ({"configure": _tool("configure", Effect.ENERGIZE)}, "effect: configure"),
        ({"switches": None}, "how its outputs are switched"),
        ({"output_bearing": False}, "output_bearing is True"),
        ({"limits_model": LimitsModel(MORE_FIELDS, caps=frozenset())}, "SUPPLY_LIMITS"),
    ):
        with pytest.raises(TypeError, match=wanted):
            check(**attributes)
