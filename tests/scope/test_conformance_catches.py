"""The conformance suite itself (``tests/scope/conformance.py``): it runs every
check past a staged skip, and each of its checks fails a family that breaks the
contract it checks. The broken families are the Tek family with one hook broken
on purpose, each driving the simulated MSO2024B."""

import pytest
from scope.conformance import CHECKS, run_conformance

from beamfind.instruments.tek_mso2000 import TekMSO2000Family
from beamfind.sim.tek_mso2000 import SimMSO2000

pytestmark = pytest.mark.anyio


def make_sim(*, clock, serial, **options):
    """The simulated MSO2024B, with headers off, as on_connect leaves it."""
    sim = SimMSO2000(
        model="MSO2024B",
        firmware="v1.56",
        serial=serial,
        channels=4,
        clock=clock,
        **options,
    )
    sim.header = False
    return sim


async def test_a_staged_skip_ends_only_its_own_check(tmp_path, monkeypatch):
    # Run without only=, a check that skips (a staged hook) mustn't keep the
    # checks after it from running; the skip is reported once all have run.
    ran = []

    def stand_in(name):
        async def check(family, make_sim, tmp_path):
            ran.append(name)
            if name == "setups":
                pytest.skip("staged")

        return check

    for name in list(CHECKS):
        monkeypatch.setitem(CHECKS, name, stand_in(name))
    with pytest.raises(pytest.skip.Exception, match="setups: staged"):
        await run_conformance(TekMSO2000Family, make_sim, tmp_path=tmp_path)
    assert ran == list(CHECKS)
