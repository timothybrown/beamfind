"""Scope families that nobody has, on the simulated Tektronix."""

from dataclasses import replace

from beamfind.instruments.tek_mso2000 import TekMSO2000Family
from beamfind.scope.counting import CountingScope
from beamfind.scope.driver import RECORD_HOOKS, ScopeDriver
from beamfind.scope.types import SampleMeaning


def _shared(name):
    """Whether what the Tektronix calls ``name`` is for every scope, by itself."""
    return not (
        name.startswith(("__", "_abc"))
        or name in RECORD_HOOKS
        or name in ("check_wire", "check_limits")  # which call super()
        or (hasattr(CountingScope, name) and not hasattr(ScopeDriver, name))
    )


# A family of the base alone: no counter, no recordings, no setups.
Plain = type(
    "Plain",
    (ScopeDriver,),
    {n: v for n, v in vars(TekMSO2000Family).items() if _shared(n)}
    | {"__module__": __name__, "model": "plain_scope"},
)


class Clamp(TekMSO2000Family):
    """It counts its records, and nothing it says of them is the Tektronix's."""

    model = "clamp_scope"
    capabilities = replace(TekMSO2000Family.capabilities, record_divisions=12)

    def sample_meaning(self, raw):
        return SampleMeaning((-20, 30), "A", True)
