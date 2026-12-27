"""The generator class's own checks on Siglent's SDG driver, as if it had one channel, since
they were written for one."""

from dataclasses import replace

import pytest

from beamfind import app as app_module
from beamfind.instruments._siglent_sdg import SiglentSDG
from beamfind.instruments.base import IdentitySequence
from beamfind.instruments.loader import load_drivers
from beamfind.sim.siglent_sdg import SimSiglentSDG
from beamfind.transports.usbtmc import UsbtmcTransport
from tests.generator.conformance import CHECKS, run_conformance
from tests.instruments.test_tek_afg import ADAPTER

# What they take for granted that it hasn't got: waveform memory, a panel lock, an error list,
# a trigger, an external source, other units, a level with a question of its own, an answer
# of 256 bytes, a grant (``tests/test_from_manual.py``) and a link that a clear helps. The
# approval's own words, and stops after a lost answer, are in the SDG's other tests.
NOT_HERE = ("arb_", "waveform_routes", "panel_lock", "not_checked", "lost_a", "trigger")
NOT_HERE += ("external", "display_basis", "could_not_read", "on_or_unknown", "orders_w")
NOT_HERE += ("naming_the_way", "failed_output_read", "grant", "quarantine", "clear")
NOT_HERE += ("jammed", "envelope_expect")


class OneChannel(SiglentSDG):
    models = tuple(replace(row, channels=("CH1",)) for row in SiglentSDG.models)
    identity_sequence = IdentitySequence()


class Sim(SimSiglentSDG):
    def _defaults(self):
        super()._defaults()
        self.panel_set("CH1", load=50, amplitude=2.0, frequency=2e6)

    def power_cycle(self):
        self.mains(False)
        self.mains(True)

    def panel_set_amplitude(self, volts):
        self.panel_set("CH1", amplitude=volts)
        return True


@pytest.mark.anyio
@pytest.mark.parametrize(
    "check", [c for c in CHECKS if not any(n in c for n in NOT_HERE)]
)
async def test_conformance(check, tmp_path, monkeypatch):
    drivers = load_drivers(None) | {OneChannel.model: OneChannel}
    monkeypatch.setattr(app_module, "load_drivers", lambda folder: drivers)
    adapter = replace(
        ADAPTER, family=OneChannel, make_sim=Sim, transport=UsbtmcTransport,
        output="C1:OUTP?", off="C1:OUTP OFF", on="C1:OUTP ON", errors="",
        frequency_after=1e6, entry={"unconfirmed": True}, lock=lambda sim: None,
        turn_on=lambda sim: sim.panel_output("CH1"),
        is_on=lambda sim: sim.channels["CH1"].on,
        jam_link=lambda rig: setattr(rig.sim, "gone", True),
    )  # fmt: skip
    await run_conformance(adapter, tmp_path=tmp_path, only=check)
