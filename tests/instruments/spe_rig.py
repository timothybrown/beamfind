"""The service with one simulated OWON SPE on its USB cable, and a person at the bench."""

from contextlib import asynccontextmanager

from spe_log import SPELog

from beamfind import app as app_module
from beamfind.instruments._owon_spe import OwonSPE
from beamfind.instruments.loader import load_drivers
from beamfind.sim.owon_spe import SimOwonSPE
from tests.conftest import FakeClock
from tests.instruments.korad_rig import Rig, astray, supply_served

BENCH = """
[units.psu]
driver = "owon_spe"
usb_vid = "1a86"
usb_pid = "7523"
usb_port = "1-2"
instrument_serial = "1234567"
baud = 115200
data_bits = 8
parity = "none"
stop_bits = 1
flow_control = "none"
wiring_date = 2026-12-28
unconfirmed = true

[units.psu.limits]
CH1 = { volts = 14, amps = 2 }

[units.psu.wiring]
CH1 = "nothing"
"""
CAPS = BENCH.replace(
    "amps = 2 }", "amps = 2, supply_volts_cap = true, supply_amps_cap = true }"
)


class SPERig(Rig):
    """``odd`` has questions whose next answer comes garbled."""

    def __init__(self, app, sim, clock, people, log):
        super().__init__(app, sim, clock, people, log)
        self.garbled, self.garble = [], b"7;7\r\n"
        self.spoils = lambda asked: None  # by chance: "lost" or "garbled"

        def spoil(asked, answer):
            """Two names in a row that are lost would cost a stop its OFF, which is known."""
            how = None if self.texts[-2:] == ["*IDN?"] * 2 else self.spoils(asked)
            if asked in self.garbled:
                self.garbled.remove(asked)
                how = "garbled"
            return {None: answer, "lost": None, "garbled": self.garble}[how]

        sim.spoil = spoil


@asynccontextmanager
async def spe_rig(tmp_path, monkeypatch, *, bench=BENCH, judged=True, **how):
    """Not ``judged`` if a test puts answers in the supply's mouth."""
    clock = FakeClock()
    sim = SimOwonSPE(clock=clock.monotonic, **how)
    log = SPELog(sim, "psu", serial="1234567", wall=clock.wall)
    drivers = load_drivers(None) | {OwonSPE.model: OwonSPE}
    monkeypatch.setattr(app_module, "load_drivers", lambda folder: drivers)

    def rig(app, people):
        return SPERig(app, sim, clock, people, log)

    model = sim.name.split(",")[1]
    async with supply_served(
        tmp_path, monkeypatch, bench, sim, log, clock, model=model, rig=rig
    ) as r:
        sent_before = len([e for e in log.seen if e.kind == "wrote"])
        yield r
    findings = [
        *log.check(),
        *astray(log, sent_before + r.sends, r.clean, ".3f", ".3f"),
    ]
    assert not (judged and findings), "\n".join(findings)
