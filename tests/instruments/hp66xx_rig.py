"""The service with one simulated HP 66xx behind an adapter, and a person at the bench."""

from collections import Counter
from contextlib import asynccontextmanager

from hp66xx_log import HPLog

from beamfind import app as app_module
from beamfind.instruments.hp66xx import HP66xx
from beamfind.instruments.loader import load_drivers
from beamfind.sim.hp66xx import SimHP66xx
from beamfind.sim.vxi11 import SimAnswerer, SimGateway
from tests.conftest import FakeClock
from tests.instruments.korad_rig import Rig, supply_served

LINK, ADAPTER = "gpib0,5", "0123456789ABCDEF"
BENCH = f"""
[units.psu]
driver = "hp66xx"
address = "192.0.2.10"
link = "{LINK}"
gateway_serial = "{ADAPTER}"
wiring_date = 2026-12-26
unconfirmed = true

[units.psu.limits]
CH1 = {{ volts = 14, amps = 2, supply_volts_cap = true }}

[units.psu.wiring]
CH1 = "nothing"
"""


def astray(log):
    """Where the log itself can't be right, by what it doesn't write: how many commands the
    supply took, and what it held as it gave each answer."""
    done = Counter(e.kind for e in log.sim.log)
    took = [one.detail for one in log.seen if one.kind == "took"]
    found = []
    if len(took) != done["write"] + done["query"]:
        found.append(f"{len(took)} noted of {done}")
    for detail in took:
        held = detail["before"]["channels"]["CH1"]
        wanted = {
            "output?": "ON" if held["output"] else "OFF",
            "volts?": f"{held['volts'].normalize():f}",
            "amps?": f"{held['amps'].normalize():f}",
        }.get(detail["command"].name, detail["reply"])
        if not log.sim.rounds and detail["reply"] != wanted:
            said = detail["command"].name, detail["reply"]
            found.append(f"{said} was the answer, and it held {wanted}")
    return found


class HPRig(Rig):
    """``lose`` has questions whose next answer nobody gets, and ``odd`` those whose next
    one is garbled."""

    def __init__(self, app, sim, clock, people, log, server):
        self.app, self.sim, self.clock, self.people = app, sim, clock, people
        self.log, self.server = log, server
        self.worker, self.driver = app.workers["psu"], app.drivers["psu"]
        self.sent, self.lose, self.odd = [], [], []
        self.behind, self.act, self.place = [], None, "at once"
        self.in_pause = self.in_silence = None
        run = sim._command

        def command(text):
            self.sent.append((clock.now, text))
            run(text)
            if text in self.lose:
                self.lose.remove(text)
                sim._replies.clear()
            elif text in self.odd:
                self.odd.remove(text)
                sim._replies[-1] = sim._replies[-1][0], b"7;7\n"
            if self.behind and text == self.behind[0]:
                self.behind.pop(0)
                if not self.behind:
                    self.act()

        sim._command = command


@asynccontextmanager
async def hp66xx_rig(tmp_path, monkeypatch, *, bench=BENCH, **how):
    drivers = load_drivers(None) | {HP66xx.model: HP66xx}
    monkeypatch.setattr(app_module, "load_drivers", lambda folder: drivers)
    clock = FakeClock()
    sim = SimHP66xx(clock=clock.monotonic, **how)
    says = SimAnswerer({b"*IDN?\n": f"ACME,GPIB adapter,{ADAPTER},1.0\n".encode()})
    server = SimGateway(
        {"inst0": says, LINK: sim}, clock=clock.monotonic, sleep=clock.sleep
    )
    log = HPLog(sim, "psu", server=server, link=LINK, wall=clock.wall)
    model = sim.model.removesuffix("A")

    def rig(app, people):
        return HPRig(app, sim, clock, people, log, server)

    async with supply_served(
        tmp_path, monkeypatch, bench, server, log, clock, model=model, rig=rig
    ) as r:
        yield r
    findings = [*log.check(), *astray(log)]
    if sim.harmed:
        findings.append("a battery was shorted by the over-voltage shutoff")
    assert not findings, "\n".join(findings)
