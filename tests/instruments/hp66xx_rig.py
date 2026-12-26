"""The service with one simulated HP 66xx behind an adapter, and a person at the bench."""

import contextlib
from collections import Counter
from contextlib import asynccontextmanager

import supply_check
from hp66xx_log import HPLog

from beamfind import app as app_module
from beamfind import daemon
from beamfind.instruments._hp66xx import HP66xx
from beamfind.instruments.loader import load_drivers
from beamfind.sim.hp66xx import SimHP66xx
from beamfind.sim.vxi11 import SimAnswerer, SimGateway
from tests.conftest import FakeClock
from tests.instruments.korad_rig import Rig
from tests.test_benchfile import write_bench
from tests.test_server import connected, new_session, running, settle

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

    @property
    def texts(self):
        return [text for _, text in self.sent]


@asynccontextmanager
async def hp66xx_rig(tmp_path, monkeypatch, *, bench=BENCH, **how):
    drivers = load_drivers(None) | {HP66xx.model: HP66xx}
    monkeypatch.setattr(app_module, "load_drivers", lambda folder: drivers)
    clock = FakeClock()
    sim = SimHP66xx(clock=clock.monotonic, **how)
    # The supply check judges what was done as this ends, with its tables for this model.
    tables = supply_check.TABLES[sim.model.removesuffix("A")]
    for table, its_own in tables.items():
        monkeypatch.setattr(supply_check, table, its_own)
    says = SimAnswerer({b"*IDN?\n": f"ACME,GPIB adapter,{ADAPTER},1.0\n".encode()})
    server = SimGateway(
        {"inst0": says, LINK: sim}, clock=clock.monotonic, sleep=clock.sleep
    )
    log = HPLog(sim, "psu", server=server, link=LINK, wall=clock.wall)
    app = daemon.build_app(
        write_bench(tmp_path, bench),
        drivers_dir=tmp_path / "drivers",
        simulate=True,
        sims={"psu": server},
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )
    attach = app._attach_drivers
    monkeypatch.setattr(app, "_attach_drivers", lambda: (attach(), log.watch(app)))
    sessions = new_session(), new_session("session B")
    async with contextlib.AsyncExitStack() as stack:
        await stack.enter_async_context(running(app, *sessions))
        clients = [
            await stack.enter_async_context(connected(app, "legacy", one))
            for one in sessions
        ]
        await settle(app)
        people = [*zip(sessions, clients, strict=True)]
        yield HPRig(app, sim, clock, people, log, server)
    findings = [*log.check(), *astray(log)]
    if sim.harmed:
        findings.append("a battery was shorted by the over-voltage shutoff")
    assert not findings, "\n".join(findings)
