"""What the check before a restart makes of an instrument that can't be reached, and of
a generator, which it reads again."""

import math
import time
from contextlib import asynccontextmanager
from functools import partial

import anyio
import pytest

from beamfind import daemon
from tests.conftest import FakeClock
from tests.generator.test_timer import turn_on as start_timer
from tests.instruments.test_owon_oel import ADAPTER as LOAD
from tests.load.conformance import Tap
from tests.test_benchfile import FIXTURE, write_bench
from tests.test_server import (
    connected,
    new_session,
    running,
    settle,
    sim_on,
    text,
)
from tests.test_setup_tools import turn_on_ch1

pytestmark = pytest.mark.anyio

REST = """
[units.afg]
driver = "tek_afg"
usb_serial = "1234567"
instrument_serial = "1234567"
wiring_date = 2026-12-20

[units.afg.limits]
CH1 = { high = 1.0, low = -0.5, load = "high_z" }

[units.afg.wiring]
CH1 = "scope CH1"
TRIGGER_OUT = "scope CH3"

[units.scope]
driver = "tek_mso2000"
usb_serial = "1234567"
instrument_serial = "1234567"
wiring_date = 2026-12-13

[units.scope.wiring]
CH1 = "AFG output"
CH2 = "supply CH2"
CH3 = "AFG trigger output"
CH4 = "nothing"

"""


class Bench:
    """A supply, a generator, a load and a scope, their outputs off."""

    def __init__(self, tmp_path):
        self.clock = clock = FakeClock()
        self.tap = Tap(LOAD.make_sim(clock=clock.monotonic, serial="1234567"))
        path = write_bench(tmp_path, FIXTURE.read_text() + REST + LOAD.bench)
        self.app = daemon.build_app(
            path,
            drivers_dir=path.parent / daemon.DRIVERS_FOLDER,
            simulate=True,
            sims={"supply": sim_on(clock), "load": self.tap},
            monotonic=clock.monotonic,
            boot=clock.monotonic,
            sleep=clock.sleep,
            wall=clock.wall,
            hand_back_poll_s=None,
        )
        self.sims = self.app.sims | {"load": self.tap.sim}
        self.stop = anyio.Event()

    @asynccontextmanager
    async def serving(self):
        session, file = new_session(), self.app.bench_file
        async with (
            running(self.app, session),
            connected(self.app, "legacy", session) as self.client,
        ):
            await settle(self.app)
            self.app.restart = partial(
                daemon.restart_if_idle,
                self.app,
                self.stop,
                file.path,
                self.app.drivers_dir,
            )
            yield self
            for sim in self.sims.values():
                sim.gone = False
            LOAD.switch_on(self.sims["load"])
            await self.call("bench_safe")  # no timer is left to the stop

    async def call(self, tool, **arguments):
        result = await self.client.call_tool(tool, arguments)
        await settle(self.app)
        return result

    async def lose(self, name):
        """The instrument goes, and a call finds that out."""
        if name == "load":
            LOAD.switch_off(self.sims[name])  # its cable stays in
        else:
            self.sims[name].gone = True
        assert (await self.call(f"{name}_status")).is_error
        assert self.app.workers[name].state.unreachable

    def press_on(self, name):
        """Turn the output on at the panel."""
        if name == "supply":
            self.sims[name].panel_enable("CH1", True)
            self.sims[name].panel_press_output()
        elif name == "afg":
            self.sims[name].panel_channel_on_off()
        else:
            LOAD.on_off(self.sims[name])


@pytest.fixture
def bench(tmp_path):
    return Bench(tmp_path)


async def read_on(b, name):
    b.press_on(name)
    assert not (await b.call(f"{name}_status")).is_error


async def read_on_by_a_direct_query(b, name):
    b.press_on(name)
    result = await b.call("command_query", instrument=name, command="CHANNEL:OUTPUT?")
    assert result.structured_content["reply"].strip() == "1", text(result)


async def read_off_by_a_direct_query(b, name):
    await read_on_by_a_direct_query(b, name)
    b.sims[name].panel_enable("CH1", False)
    result = await b.call("command_query", instrument=name, command="CHANNEL:OUTPUT?")
    assert result.structured_content["reply"].strip() == "0", text(result)


async def turned_off(b, name):
    await read_on(b, name)
    off = "input_off" if name == "load" else "output_off"
    assert not (await b.call(f"{name}_{off}")).is_error


async def read_on_by_a_refused_turn_on(b, name):
    """The panel turns CH1 on just before the turn-on puts its missing cap back."""
    b.sims[name].panel_set_vlimit("CH1", 12.0, False)
    driver = b.app.drivers[name]
    prepare = driver._prepare_cap

    def pressed_first(*args):
        b.press_on(name)
        prepare(*args)

    driver._prepare_cap = pressed_first
    with pytest.raises(AssertionError, match="because the channel reads on"):
        await turn_on_ch1(b.client)


async def an_off_in_doubt(b, name):
    """The load reads on. Then its answer is off, with a line behind it that nobody
    asked for, so that off can't be believed."""
    await read_on(b, name)
    b.tap.answers[LOAD.input] = [LOAD.off_reply * 2]
    await b.call(f"{name}_status")


async def a_lost_turn_on(b, name):
    """The supply goes as Beamfind's turn-on arrives, before any reading of it."""
    sim = b.sims[name]
    handle = sim.handle

    def then_gone(message):
        handle(message)
        sim.gone = sim.gone or message == b"OUTPUT ON\n"

    sim.handle = then_gone
    with pytest.raises(AssertionError, match="unplugged"):
        await turn_on_ch1(b.client)


async def a_timer(b, name):
    start_timer(b.app.drivers[name].timer, "start", 600)


MAYBE_ON = "{} last read on, or was being turned on or changed with no reading since"


@pytest.mark.parametrize(
    ("name", "holds", "reason"),
    [
        ("supply", read_on, MAYBE_ON.format("CH1")),
        ("supply", read_on_by_a_direct_query, MAYBE_ON.format("CH1")),
        ("supply", read_on_by_a_refused_turn_on, MAYBE_ON.format("CH1")),
        ("supply", a_lost_turn_on, MAYBE_ON.format("CH1")),
        ("afg", read_on, MAYBE_ON.format("CH1")),
        ("afg", a_timer, "afg CH1's timer is pending until"),
        ("load", an_off_in_doubt, MAYBE_ON.format("INPUT")),
    ],
)
async def test_what_an_instrument_that_cannot_be_reached_still_refuses_for(
    bench, name, holds, reason
):
    async with bench.serving() as b:
        await holds(b, name)
        await b.lose(name)
        answer = await daemon.idle_answer(b.app, drain=True)
        said = "\n".join(answer["reasons"])
        assert answer["idle"] is False and not b.app.draining
        assert f"{name}: {reason}" in said, said
        assert f"{name}: hasn't been reached since" in said and "--force" in said, said


@pytest.mark.parametrize(
    ("name", "read_off"),
    [
        ("supply", turned_off),
        ("supply", read_off_by_a_direct_query),
        ("afg", turned_off),
        ("load", turned_off),
        ("scope", None),
    ],
)
async def test_an_instrument_that_cannot_be_reached_is_let_through_and_named(
    bench, name, read_off
):
    bench.sims["scope"].gone = name == "scope"
    async with bench.serving() as b:
        if read_off is not None:
            await read_off(b, name)
            await b.call("bench_release", instruments=[name])
            await b.lose(name)
        restarted = await b.call("bench_restart")
        assert not restarted.is_error, text(restarted)
        assert b.app.draining and b.stop.is_set()
        # Whatever it last read, its outputs are unknown now.
        state = b.app.workers[name].state
        found = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(state.health_since))
        why = " ".join(state.health_reason.split())
        outputs = (
            "It has no outputs to turn off."
            if name == "scope"
            else "Its outputs are unknown and may be on, so look at the instrument."
        )
        line = f"{name}: hasn't been reached since {found} ({why}). This check doesn't"
        line += f" try again. {outputs}"
        assert restarted.structured_content["unreached"] == [line]


@pytest.mark.parametrize(
    ("happens", "sent", "said"),
    [
        ("turned on", ["OUTPut1?"], "afg CH1 last read on: afg_status"),
        ("one reply lost", ["OUTPut1?", "*IDN?"], "afg CH1 unknown, since it could"),
        (
            "no replies",
            ["OUTPut1?", "*IDN?"],
            "afg_output_off or bench_safe turns it off",
        ),
        ("a stop waits", [], "afg CH1 unknown, since it could"),
        ("unplugged", [], "afg: hasn't been reached since"),
    ],
)
async def test_a_generator_that_last_read_off_is_read_again(
    bench, monkeypatch, happens, sent, said
):
    async with bench.serving() as b:
        sim, worker = b.sims["afg"], b.app.workers["afg"]
        assert worker.state.snapshot["channels"]["CH1"]["live"] == "off"
        received, handle = [], sim.handle
        unheard = {"one reply lost": 1, "no replies": math.inf}.get(happens, 0)

        def hear(message):
            received.append(message.decode().strip())
            if len(received) > unheard:
                handle(message)

        monkeypatch.setattr(sim, "handle", hear)
        if happens == "turned on":
            b.press_on("afg")
        elif happens == "a stop waits":
            monkeypatch.setattr(worker, "_turn_off_waiting", lambda: True)
        elif happens == "unplugged":
            sim.gone = True
        answer = await daemon.idle_answer(b.app, drain=True)
        monkeypatch.undo()
        # Nothing was written, and only an unplugged generator is let through.
        assert received[:2] == sent and all(m.endswith("?") for m in received)
        assert answer["idle"] is b.app.draining is (happens == "unplugged")
        lines = answer["unreached"] if answer["idle"] else answer["reasons"]
        assert said in "\n".join(lines), lines
