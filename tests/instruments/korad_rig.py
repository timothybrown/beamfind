"""The service with one simulated Korad on its serial line, and a person at the bench."""

import asyncio
import contextlib
import time
from collections import Counter
from contextlib import asynccontextmanager
from functools import cache
from types import SimpleNamespace

import supply_check
from korad_log import KoradLog

from beamfind import daemon
from beamfind.server import current_session
from beamfind.sim.korad_ka import SimKoradKA
from tests.conftest import FakeClock
from tests.test_benchfile import write_bench
from tests.test_server import connected, new_session, running, settle, text, wait_for

BENCH = """
[units.psu]
driver = "korad_ka"
usb_vid = "0416"
usb_pid = "5011"
usb_port = "1-2"
instrument_serial = "{serial}"
baud = 9600
data_bits = 8
parity = "none"
stop_bits = 1
flow_control = "none"
wiring_date = 2026-12-25
unconfirmed = true

[units.psu.limits]
CH1 = {{ volts = 14, amps = 2 }}

[units.psu.wiring]
CH1 = "nothing"
"""


def astray(log, received, clean, volts="05.2f", amps="05.3f"):
    """Where the log itself can't be right, by what it doesn't write: how many commands
    reached the supply, how many it took, and what it held as it gave each answer. Each
    question ends with an answer or with trouble, and on a ``clean`` line each answer
    arrives as it was given."""
    kinds, done = (
        Counter(e.kind for e in events) for events in (log.seen, log.sim.log)
    )
    taken = done["command"] + done["unknown"] + done["refused"]
    found = []
    if (kinds["wrote"], kinds["took"]) != (received, taken):
        found.append(f"{kinds} for {received} commands, of which it took {taken}")
    said, open_question = None, None
    for kind, detail in ((one.kind, one.detail) for one in log.seen):
        if kind in ("write", "end") and open_question:
            found.append(f"nothing says what became of {open_question!r}")
        if kind == "write":
            open_question = detail["text"] if "?" in detail["text"] else None
        elif kind in ("read", "broke", "unclear", "end"):
            open_question = None
        if kind == "took" and detail["reply"] is not None:
            asked, said = detail["command"].name, detail["reply"]
            held = detail["before"]["channels"]["CH1"]
            wanted = {
                "output?": "ON" if held["output"] else "OFF",
                "volts?": f"{held['volts']:{volts}}",
                "amps?": f"{held['amps']:{amps}}",
            }.get(asked, said)
            if said != wanted and said not in (
                "ff",
                "7;7",
                "5.00",
            ):  # after a trip, or garbled
                found.append(f"{asked} was answered {said}, and it held {wanted}")
        elif kind == "read" and clean and detail["data"].strip() != said:
            found.append(f"{detail['data']!r} was read, and it said {said!r}")
    return found


class Rig:
    def __init__(self, app, sim, clock, people, log):
        self.app, self.sim, self.clock, self.people = app, sim, clock, people
        self.log = log
        self.worker, self.driver = app.workers["psu"], app.drivers["psu"]
        self.sent, self.lose = [], []  # each message and its time, and what gets lost
        self.odd = []  # each question whose next answer gets a stray digit behind it
        # What to do once the last of these has gone out: right then, in the link's pause
        # behind it, or in the silence that the link waits for after a stray byte.
        self.behind, self.act, self.place = [], None, "at once"
        self.in_pause, self.in_silence = None, None  # what's due there
        self.sends, self.clean = 0, True  # and whether nothing spoils an answer
        self.loses = lambda: False  # whether the line loses this byte
        receive, output = sim.receive_bytes, sim.output

        def received(data, now):
            message = data.decode().rstrip("\n")
            self.sent.append((now, message))
            self.sends += 1
            if message in self.odd:
                self.odd.remove(message)
                sim._send(now + 0.1, b"7")
            if message in self.lose:
                self.lose.remove(message)
            else:
                receive(data, now)
            if self.behind and message == self.behind[0]:
                self.behind.pop(0)
                if not self.behind and self.place == "at once":
                    self.act()
                elif not self.behind:
                    self.in_pause = self.act

        def arrived(now, settings):
            """Two names in a row that lost a byte would cost a stop its OFF, which is known.
            And 0.5007, which a Tenma can say with the sixth byte of its name behind the
            amps, reads 0.507 without its fourth digit, which nobody can tell."""
            data, last = output(now, settings), [text for _, text in self.sent[-2:]]
            if data and self.in_silence is not None:
                act, self.in_silence = self.in_silence, None
                act()
            digit = last[-1:] == ["ISET1?"] and sim.name[5:6].isdigit()
            if digit or last == ["*IDN?", "*IDN?"]:
                return data
            return bytes(byte for byte in data if not self.loses())

        sim.receive_bytes, sim.output = received, arrived

    @property
    def texts(self):
        return [text for _, text in self.sent]

    async def call(self, name, /, *, who=0, **arguments):
        session, client = self.people[who]
        self.log.asking(session.token, name, arguments)
        before = current_session.set(session)
        began = self.clock.now
        try:
            result = await client.call_tool(name, arguments)
        finally:
            current_session.reset(before)
        took = self.clock.now - began
        said = result.structured_content
        self.log.answered(session.token, name, said, text(result))
        await settle(self.app)
        self.log.note("tick")
        return SimpleNamespace(
            error=result.is_error,
            text=text(result),
            data=result.structured_content or {},
            took=took,
        )

    def plug_in(self, name):
        """The supply of this name, in place of what was at the port, which then hangs up:
        a new one is opened, even if nobody asked anything meanwhile."""
        if (port := getattr(self.worker._transport, "_port", None)) is not None:
            port.hung_up = True
        self.sim.gone, self.sim.name, self.sim.gone = True, name, False

    def pausing(self, seconds):
        """The service waits this long, for longer than the port does for a byte."""
        if self.in_pause is not None and seconds > 0.05:
            act, self.in_pause = self.in_pause, None
            if self.place == "silence":
                self.sim._send(self.clock.now + seconds / 2, b"\0")
                self.in_silence = act
            else:
                act()

    def stop_behind(self, stop, *messages, place="at once"):
        """Have the other session ask for a stop once these have gone out, one after the
        other: "at once", in the link's "pause" behind the last, or in the "silence" that
        it waits for then. Returns a list that gets the time and the call's future."""
        loop, asked = asyncio.get_running_loop(), []

        def ask():
            call = asyncio.run_coroutine_threadsafe(self.call(stop, who=1), loop)
            asked.append((self.clock.now, asyncio.wrap_future(call, loop=loop)))
            before, until = self.worker.state.safe_epoch, time.monotonic() + 10
            while self.worker._turn_off_waiting() is None and not call.done():
                if self.worker.state.safe_epoch != before or time.monotonic() > until:
                    break
                time.sleep(0.001)

        self.behind, self.act, self.place = [*messages], ask, place
        return asked

    async def turn_on(self, timer_s=60.0):
        found = await self.call(
            "psu_preview_output_on", channels=["CH1"], timer_s=timer_s
        )
        given = found.data["arguments"]
        assert given, found.text
        return await self.call("psu_output_on", **given)

    async def wait(self, seconds):
        """Let this much time pass, and what comes due with it finish. Ten seconds at a
        time, or the timer couldn't try again as soon as a cable is back."""
        while seconds > 10:
            seconds -= 10
            await self.wait(10)
        book = self.driver.timer
        self.clock.sleep(seconds)
        self.log.note("chance")
        book._changed()

        def finished():
            wake = book.next_wake()
            with book._lock:
                claimed = any(channel.in_flight for channel in book._channels.values())
            return not claimed and (wake is None or wake > self.clock.now)

        await wait_for(finished)
        await settle(self.app)
        self.log.note("tick")


@asynccontextmanager
async def supply_served(tmp_path, monkeypatch, bench, sim, log, clock, *, model, rig):
    """The service with one simulated supply, which ``log`` watches, and two sessions. ``rig``
    makes what's yielded, of the app and those. The supply check judges what was done with its
    tables for ``model``."""
    for table, its_own in supply_check.TABLES[model].items():
        monkeypatch.setattr(supply_check, table, its_own)
    parsed = cache(supply_check._parsed.__wrapped__)
    monkeypatch.setattr(supply_check, "_parsed", parsed)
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
        rigs.append(rig(app, [*zip(sessions, clients, strict=True)]))
        yield rigs[0]


@asynccontextmanager
async def korad_rig(tmp_path, monkeypatch, *, bench=BENCH, serial="1234567", **how):
    clock = FakeClock()
    sim = SimKoradKA(clock=clock.monotonic, serial=serial, **how)
    named = "/".join(sim.name.replace("KORAD", "KORAD ").replace("PV", "P V").split())
    model = next(known for known in supply_check.TABLES if known in sim.name)
    log = KoradLog(sim, "psu", serial=serial or named, wall=clock.wall)
    bench = bench.format(serial=serial or named)

    def rig(app, people):
        return Rig(app, sim, clock, people, log)

    async with supply_served(
        tmp_path, monkeypatch, bench, sim, log, clock, model=model, rig=rig
    ) as r:
        sent_before = len([e for e in log.seen if e.kind == "wrote"])
        yield r
    findings = [*log.check(), *astray(log, sent_before + r.sends, r.clean)]
    assert not findings, "\n".join(findings)
