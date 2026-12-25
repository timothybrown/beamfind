"""Scope families that nobody has, on the simulated Tektronix."""

from beamfind.instruments.tek_mso2000 import TekMSO2000Family
from beamfind.scope.counting import CountingScope
from beamfind.scope.driver import RECORD_HOOKS, ScopeDriver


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
