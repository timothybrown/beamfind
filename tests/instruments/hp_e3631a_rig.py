"""The service with one simulated E3631A behind an adapter, and a person at the bench."""

from contextlib import asynccontextmanager

from hp_e3631a_log import E3631ALog

from beamfind import app as app_module
from beamfind.instruments._hp_e3631a import HPE3631A
from beamfind.instruments.loader import load_drivers
from beamfind.sim.hp_e3631a import NAMES, SimE3631A
from beamfind.sim.vxi11 import SimAnswerer, SimGateway
from tests.conftest import FakeClock
from tests.instruments.hp66xx_rig import ADAPTER, LINK, HPRig
from tests.instruments.korad_rig import supply_served

BENCH = f"""
[units.psu]
driver = "hp_e3631a"
address = "192.0.2.10"
link = "{LINK}"
gateway_serial = "{ADAPTER}"
wiring_date = 2026-12-29
unconfirmed = true

[units.psu.limits]
P6V = {{ volts = 6, amps = 2 }}
P25V = {{ volts = 15, amps = 0.8 }}
N25V = {{ volts = 15, amps = 0.8 }}

[units.psu.wiring]
P6V = "nothing"
P25V = "nothing"
N25V = "nothing"
"""


def astray(log):
    """Where the log itself can't be right, by what it doesn't write: which messages the supply
    took, that an ON or OFF went in for each output, and what it held at each answer."""
    kinds, found = ("write", "query"), []
    had = [e.detail for e in log.sim.log if e.origin == "server" and e.kind in kinds]
    took = [one.detail for one in log.seen if one.kind == "took"]
    messages = {}
    for detail in took:
        messages.setdefault(detail["message"], []).append(detail)
        name, channel = detail["command"].name, detail["command"].channel
        if name not in ("output?", "volts?", "amps?") or detail["reply"] is None:
            continue
        held = detail["before"]["channels"][channel][name[:-1]]
        switch = {True: "ON", False: "OFF"}.get(held if name == "output?" else None)
        if detail["reply"] != (wanted := switch or f"{held.normalize():f}"):
            found.append(
                f"{name} {channel} got {detail['reply']}, and it held {wanted}"
            )
    noted = [parts[0]["sent"] for parts in messages.values()]
    if noted != had:
        found.append(f"{len(noted)} messages noted of {len(had)}")
    for parts in messages.values():
        if parts[0]["sent"] in ("OUTPut ON", "OUTPut OFF") and len(parts) != len(NAMES):
            found.append(f"{parts[0]['sent']} went in {len(parts)} times")
    return found


class E3631ARig(HPRig):
    """``late`` has questions whose next answer comes just after Beamfind has stopped waiting."""

    def __init__(self, *given):
        super().__init__(*given)
        self.late, run = [], self.sim._command

        def command(text):
            usual = self.sim.reply_delay_s
            if text in self.late:
                self.late.remove(text)
                self.sim.reply_delay_s = 2.5
            run(text)
            self.sim.reply_delay_s = usual

        self.sim._command = command

    async def set_up(self, **levels):
        for name, (volts, amps) in levels.items():
            found = await self.call(
                "psu_configure", channel=name, volts=volts, amps=amps
            )
            assert not found.error, found.text

    async def turn_on(self, timer_s=60.0):
        found = await self.call(
            "psu_preview_output_on", channels=[*NAMES], timer_s=timer_s
        )
        assert found.data["arguments"], found.text
        return await self.call("psu_output_on", **found.data["arguments"])


@asynccontextmanager
async def hp_e3631a_rig(tmp_path, monkeypatch):
    drivers = load_drivers(None) | {HPE3631A.model: HPE3631A}
    monkeypatch.setattr(app_module, "load_drivers", lambda folder: drivers)
    clock = FakeClock()
    sim = SimE3631A(clock=clock.monotonic)
    says = SimAnswerer({b"*IDN?\n": f"ACME,GPIB adapter,{ADAPTER},1.0\n".encode()})
    server = SimGateway(
        {"inst0": says, LINK: sim}, clock=clock.monotonic, sleep=clock.sleep
    )
    log = E3631ALog(sim, "psu", server=server, link=LINK, wall=clock.wall)

    def rig(app, people):
        return E3631ARig(app, sim, clock, people, log, server)

    async with supply_served(
        tmp_path, monkeypatch, BENCH, server, log, clock, model="E3631A", rig=rig
    ) as r:
        yield r
    findings = [*log.check(), *astray(log)]
    assert not findings, "\n".join(findings)
