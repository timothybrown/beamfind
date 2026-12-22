"""What the check before a restart makes of an instrument that can't be reached."""

import re
import time
from contextlib import asynccontextmanager
from functools import partial

import anyio
import pytest

from beamfind import daemon
from beamfind.effects import Effect
from beamfind.journal import Journal
from beamfind.workers import Health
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
from tests.test_setup_tools import ARM, RESERVE, turn_on_ch1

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
OUTPUT = {"supply": "CH1", "afg": "CH1", "load": "INPUT"}
OUTPUTS = {
    "supply": "CH1, CH2, CH3, I1+I2 and V1+V2",
    "afg": "CH1",
    "load": "INPUT",
}
TURN_ON = {"supply": b"OUTPUT ON\n", "afg": b"OUTPut1 ON\n", "load": "INP 1"}


def stamp(at):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(at))


class Bench:
    """A supply, a generator, a load and a scope, their outputs off."""

    def __init__(self, tmp_path, monkeypatch):
        self.state_dir = tmp_path / "state"
        self.patch = monkeypatch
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
        self.session = new_session()
        self.stop = anyio.Event()

    @asynccontextmanager
    async def serving(self):
        async with (
            running(self.app, self.session),
            connected(self.app, "legacy", self.session) as self.client,
        ):
            await settle(self.app)
            self.app.restart = partial(
                daemon.restart_if_idle,
                self.app,
                self.stop,
                self.app.bench_file.path,
                self.app.drivers_dir,
            )
            yield self
            for sim in self.sims.values():
                sim.gone = False
            LOAD.switch_on(self.sims["load"])
            await self.client.call_tool("bench_safe")  # nothing is left to a stop
            await settle(self.app)

    async def call(self, tool, **arguments):
        result = await self.client.call_tool(tool, arguments)
        await settle(self.app)
        return result

    async def unplug(self, name):
        self.sims[name].gone = True
        assert (await self.call(f"{name}_status")).is_error

    def state(self, name):
        return self.app.workers[name].state

    def live(self, name):
        return self.state(name).snapshot["channels"][OUTPUT[name]]["live"]

    def switch(self, name):
        """Turn the output on or off at the panel."""
        if name == "supply":
            self.sims[name].panel_enable("CH1", True)
            self.sims[name].panel_press_output()
        elif name == "afg":
            self.sims[name].panel_channel_on_off()
        else:
            LOAD.on_off(self.sims[name])

    async def turn_on(self, name):
        """Beamfind's own turn-on, with no timer to stand for it."""
        if name == "supply":
            return await turn_on_ch1(self.client)
        asked = {"timer_s": "none"}
        if name == "load":
            asked |= {"mode": "cc", "setpoint": 0.1}
        else:
            await self.call("afg_configure", amplitude=1, offset=0)
        tool = {"afg": "output_on", "load": "input_on"}[name]
        preview = await self.call(f"{name}_preview_{tool}", **asked)
        arguments = preview.structured_content["arguments"]
        result = await self.call(f"{name}_{tool}", **arguments)
        assert not result.is_error, text(result)


@pytest.fixture
def bench(tmp_path, monkeypatch):
    return Bench(tmp_path, monkeypatch)


# What keeps the bench busy


async def a_call(b, name):
    b.app.calls[f"{name}_status"] += 1


async def a_lease(b, name):
    held = await b.call("bench_reserve", **RESERVE | {"instruments": [name]})
    assert not held.is_error, text(held)


async def a_grant(b, name):
    """On the supply: an instrument that can't be reached has none."""
    armed = await b.call("bench_arm", **ARM)
    assert not armed.is_error, text(armed)


async def a_timer(b, name):
    start_timer(b.app.drivers[name].timer, "start", 600, channels=[OUTPUT[name]])


async def read_on(b, name):
    b.switch(name)
    assert not (await b.call(f"{name}_status")).is_error
    assert b.live(name) == "on"


async def an_off_in_doubt(b, name):
    """The load reads on. Then its answer is off, with a line behind it that nobody
    asked for, so that off can't be believed."""
    await read_on(b, name)
    b.tap.answers[LOAD.input] = [LOAD.off_reply * 2]
    await b.call(f"{name}_status")
    assert b.live(name) == "unknown"


async def a_lost_turn_on(b, name):
    """The instrument goes away as Beamfind's turn-on arrives, before any reading."""
    sim, command = b.sims[name], TURN_ON[name]
    if name == "load":
        b.tap.after[command] = lambda sim: setattr(sim, "gone", True)
    else:
        handle = sim.handle

        def then_gone(message):
            handle(message)
            sim.gone = sim.gone or message == command

        b.patch.setattr(sim, "handle", then_gone)
    with pytest.raises(AssertionError):  # the call says it failed
        await b.turn_on(name)
    assert sim.gone and b.state(name).health is Health.ABSENT


async def set_aside(b, name):
    b.app.workers[name]._set_health(Health.QUARANTINED, "a fault (the test)")


ASKED_FOR = (a_call, a_lease, a_grant)
HOLDS = [
    ("supply", a_call, "a supply_status call is in progress"),
    ("supply", a_lease, "supply: held by the tests' sweep"),
    ("afg", a_grant, "for a grant for the tests"),
    ("supply", set_aside, "supply: health quarantined"),
    ("afg", a_timer, "afg: afg CH1's timer is pending until"),
    ("load", a_timer, "load: load INPUT's timer is pending until"),
]
LAST_ON = "{}: {} last read on at [0-9]{{4}}-"
SENT = "{}: a turn-on or live change of {} began at [0-9]{{4}}-.* no reading"


@pytest.mark.parametrize(
    ("name", "holds", "reason", "absent"),
    [
        *((*case, absent) for case in HOLDS for absent in (False, True)),
        *((name, read_on, f"{name}: .*{OUTPUT[name]} .*on", False) for name in OUTPUT),
        *((n, read_on, LAST_ON.format(n, OUTPUT[n]), True) for n in OUTPUT),
        *((n, a_lost_turn_on, SENT.format(n, OUTPUT[n]), True) for n in OUTPUT),
        ("load", an_off_in_doubt, LAST_ON.format("load", "INPUT"), True),
    ],
)
async def test_what_keeps_the_bench_from_a_restart(bench, name, holds, reason, absent):
    async with bench.serving() as b:
        if absent and holds in ASKED_FOR:
            await b.unplug(name)
        await holds(b, name)
        if absent and holds not in ASKED_FOR:
            await b.unplug(name)
        if absent and holds is not set_aside:
            assert b.state(name).health is Health.ABSENT
        answer = await daemon.idle_answer(b.app, drain=True)
        b.app.calls.clear()
        said = "\n".join(answer["reasons"])
        assert answer["idle"] is False and not b.app.draining
        assert re.search(reason, said), said
        if absent and holds not in (*ASKED_FOR, set_aside):
            assert "can't be reached now" in said and "--force" in said, said


# What doesn't


async def never_read(b, name):
    return "Beamfind has no on or off reading of them since it started."


async def read_off(b, name):
    assert not (await b.call(f"{name}_status")).is_error
    at = stamp(b.state(name).snapshot_at)
    return f"{OUTPUTS[name]} last read off at {at}."


async def turned_on_and_off(b, name):
    await b.turn_on(name)
    assert b.live(name) == "on"
    tool = "input_off" if name == "load" else "output_off"
    assert not (await b.call(f"{name}_{tool}")).is_error
    said = await read_off(b, name)
    await b.call("bench_release", instruments=[name])
    return said


async def no_outputs(b, name):
    return "It has no outputs to turn off."


def journal_turn_on(b, status):
    """What a run before this one left of a turn-on of the supply's CH1."""
    b.state_dir.mkdir(exist_ok=True)
    journal = Journal(b.state_dir)
    op_id = journal.new_op_id()
    journal.intent(
        op_id,
        session=None,
        label="supply_output_on",
        unit="supply",
        generation=1,
        effect=Effect.ENERGIZE,
        route="prompt",
        grant_id=None,
        channels=["CH1"],
        values={"CH1": {"volts": 5.0, "amps": 0.2}},
        detail={},
    )
    if status is not None:
        journal.outcome(op_id, status, {})


@pytest.mark.parametrize(
    ("name", "arrange"),
    [
        *((name, never_read) for name in OUTPUT),
        *((name, read_off) for name in OUTPUT),
        *((name, turned_on_and_off) for name in OUTPUT),
        ("scope", no_outputs),
    ],
)
async def test_an_instrument_that_cannot_be_reached_is_let_through_and_named(
    bench, name, arrange
):
    sim = bench.sims[name]
    if arrange in (never_read, no_outputs):
        sim.gone = True
        # A turn-on that never finished says nothing once a later one has.
        journal_turn_on(bench, None)
        journal_turn_on(bench, "done")
    async with bench.serving() as b:
        known = await arrange(b, name)
        if name == "load" and arrange is read_off:
            LOAD.switch_off(sim)  # its cable stays in, and it stops answering
        else:
            sim.gone = True
        if name == "afg":
            await b.call("afg_status")  # only its own calls read it
        restarted = await b.call("bench_restart")
        assert not restarted.is_error, text(restarted)
        assert b.app.draining and b.stop.is_set()
        state = b.state(name)
        assert state.health is Health.ABSENT
        lost = f"{name} couldn't be reached at {stamp(state.health_since)}"
        unknown = ", so its outputs are unknown" if name in OUTPUT else ""
        line = f"{lost} and hasn't been since{unknown}. {known}"
        assert restarted.structured_content["unreached"] == [line]
        [event] = [r for r in b.app.journal.recent_audit(50) if r["type"] == "restart"]
        assert event["detail"]["unreached"] == [line]
