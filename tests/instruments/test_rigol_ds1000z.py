"""The Rigol DS1000Z family on the type of scope that doesn't count its records, over its
simulated scope, through the server."""

import pytest
from scope.conformance import CHECKS, run_conformance

from beamfind.instruments._rigol_ds1000z import RigolDS1000Z
from beamfind.sim.rigol_ds1000z import Answers, SimRigolDS1000Z

pytestmark = pytest.mark.anyio


def make_sim(*, clock, serial):
    """Its status is current: how the tools wait for a late one is tested below."""
    answers = Answers(stale_s=0.0, recovers_by="reopen")
    return SimRigolDS1000Z(serial=serial, clock=clock, answers=answers)


@pytest.mark.parametrize("check", list(CHECKS))
async def test_conformance(check, tmp_path):
    await run_conformance(
        RigolDS1000Z,
        make_sim,
        tmp_path=tmp_path,
        only=check,
        channel_off=lambda sim, ch: sim.panel_set(f"CHAN{ch[2:]}", on=False),
        error_read=(":SYSTem:ERRor?",),
        learn_add=lambda text, added: text + added,
    )
