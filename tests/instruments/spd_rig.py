"""The service with one simulated Siglent SPD3303X on USB, and a person at the bench."""

import contextlib
import time
from collections import Counter
from contextlib import asynccontextmanager
from functools import cache

import supply_check
from spd_log import SPDLog

from beamfind import app as app_module
from beamfind import daemon
from beamfind.instruments._siglent_spd import SiglentSPD
from beamfind.instruments.loader import load_drivers
from beamfind.sim.siglent_spd import SimSiglentSPD
from tests.conftest import FakeClock
from tests.instruments.korad_rig import Rig
from tests.test_benchfile import write_bench
from tests.test_server import connected, new_session, running, settle

BENCH = """
[units.psu]
driver = "siglent_spd"
usb_serial = "1234567"
instrument_serial = "1234567"
wiring_date = 2026-12-27
unconfirmed = true

[units.psu.limits]
CH1 = { volts = 14, amps = 2 }
CH2 = { volts = 14, amps = 2 }

[units.psu.wiring]
CH1 = "nothing"
CH2 = "nothing"
"""


def astray(log):
    """Where the log itself can't be right, by what it doesn't write: how many messages the
    supply had, and what it held as it gave each answer. It says that an output is off that
    still gives power only after an OFF that came too soon."""
    kinds = Counter(event.kind for event in log.sim.log)
    had = sum(kinds[kind] for kind in ("set", "ask", "half", "ignored", "unknown"))
    # A status word is in the log as each question that it answers.
    took = [e.detail for e in log.seen if e.kind == "took"]
    found = [] if len(took) >= had else [f"{len(took)} noted of {kinds}"]
    for detail in took:
        channel = detail["command"].channel
        held = detail["before"]["channels"].get(channel, {})
        wanted = {
            "volts?": lambda held: f"{held['volts']:.3f}",
            "amps?": lambda held: f"{held['amps']:.3f}",
            "track?": lambda held: "ON" if held["track"] else "OFF",
            "timer?": lambda held: "ON" if held["timer"] else "OFF",
        }.get(detail["command"].name)
        reply = detail["reply"]
        if wanted and reply not in (None, "7;7") and reply != wanted(held):
            asked = detail["command"].text
            found.append(f"{asked} was answered {reply}, and it held {held}")
        if detail["command"].name == "output?" and reply == "OFF" and held["output"]:
            found += [] if kinds["half"] else [f"{channel} was called off, and it's on"]
    return found


class SPDRig(Rig):
    """``lose`` has messages of which nothing comes back, or that are lost themselves if they
    aren't questions, and ``odd`` questions whose next answer is garbled."""

    def __init__(self, app, sim, clock, people, log):
        self.app, self.sim, self.clock, self.people = app, sim, clock, people
        self.log = log
        self.worker, self.driver = app.workers["psu"], app.drivers["psu"]
        self.sent, self.lose, self.odd = [], [], []
        # What to do once the last of these has gone out: right then, or in the "pause"
        # that the link makes behind it.
        self.behind, self.act, self.place = [], None, "at once"
        self.in_pause, self.in_silence = None, None
        self.spoils = lambda text: None  # by chance: "lose" or "odd"
        handle = sim.handle

        def handled(message):
            text = message.decode().strip()
            self.sent.append((clock.now, text))
            chance = self.spoils(text)
            if text in self.lose and "?" not in text:
                self.lose.remove(text)
            else:
                handle(message)
            if text in self.lose or chance == "lose":
                self.lose = [each for each in self.lose if each != text]
                sim._answer = None
            elif text in self.odd or chance == "odd":
                self.odd = [each for each in self.odd if each != text]
                sim._answer = sim._answer and (sim._answer[0], b"7;7\n")
            if self.behind and text == self.behind[0]:
                self.behind.pop(0)
                if not self.behind and self.place == "at once":
                    self.act()
                elif not self.behind:
                    self.in_pause = self.act

        sim.handle = handled

    @property
    def texts(self):
        return [text for _, text in self.sent]

    def queued(self):
        """Wait until the other session's stop is in the queue, where the driver looks for it.
        ``stop_behind`` goes on once it's accepted, which is a little sooner."""
        until = time.monotonic() + 10
        while self.worker._turn_off_waiting() is None and time.monotonic() < until:
            time.sleep(0.001)

    async def turn_on(self, *channels, timer_s=60.0):
        found = await self.call(
            "psu_preview_output_on", channels=[*channels], timer_s=timer_s
        )
        given = found.data["arguments"]
        assert given, found.text
        return await self.call("psu_output_on", **given)


@asynccontextmanager
async def spd_rig(tmp_path, monkeypatch, *, bench=BENCH, **how):
    drivers = load_drivers(None) | {SiglentSPD.model: SiglentSPD}
    monkeypatch.setattr(app_module, "load_drivers", lambda folder: drivers)
    clock = FakeClock()
    sim = SimSiglentSPD(clock=clock.monotonic, **how)
    # The supply check judges what was done as this ends, with its tables for this supply.
    for table, its_own in supply_check.TABLES[sim.model].items():
        monkeypatch.setattr(supply_check, table, its_own)
    parsed = cache(supply_check._parsed.__wrapped__)
    monkeypatch.setattr(supply_check, "_parsed", parsed)
    monkeypatch.setattr("spd_log._parsed", parsed)
    log = SPDLog(sim, "psu", serial="1234567", wall=clock.wall)
    app = daemon.build_app(
        write_bench(tmp_path, bench),
        drivers_dir=tmp_path / "drivers",
        simulate=True,
        sims={"psu": sim},
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=lambda seconds: (rigs and rigs[0].pausing(seconds), clock.sleep(seconds)),
        wall=clock.wall,
        hand_back_poll_s=None,
    )
    rigs, attach = [], app._attach_drivers
    monkeypatch.setattr(app, "_attach_drivers", lambda: (attach(), log.watch(app)))
    sessions = new_session(), new_session("session B")
    async with contextlib.AsyncExitStack() as stack:
        await stack.enter_async_context(running(app, *sessions))
        clients = [
            await stack.enter_async_context(connected(app, "legacy", one))
            for one in sessions
        ]
        await settle(app)
        rig = SPDRig(app, sim, clock, [*zip(sessions, clients, strict=True)], log)
        rigs.append(rig)
        yield rig
    findings = [*log.check(), *astray(log)]
    assert not findings, "\n".join(findings)
