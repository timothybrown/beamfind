"""What the check before a restart makes of an instrument that can't be reached, and of
a generator, which it reads again."""

import math
import time
from contextlib import asynccontextmanager
from functools import partial

import anyio
import pytest

from beamfind import daemon
from beamfind.journal import MARKS
from beamfind.transports.vxi11 import InUse
from beamfind.words import clock_or_date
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
from tests.test_setup_tools import ON_ARGS, turn_on_ch1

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
def bench(tmp_path, monkeypatch):
    b = Bench(tmp_path)
    monkeypatch.setattr(time, "time", b.clock.wall)  # the drivers' own
    return b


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


async def a_stop_under_way(b, name):
    await read_on(b, name)
    b.app.drivers[name].timer.stop_asked(["CH1"])(["CH1"])


@pytest.mark.parametrize(
    ("holds", "reason"),
    [
        (a_timer, "afg CH1's timer is pending until"),
        (a_stop_under_way, "still trying to turn off afg CH1"),
    ],
)
async def test_what_an_instrument_that_cannot_be_reached_still_refuses_for(
    bench, holds, reason
):
    async with bench.serving() as b:
        await holds(b, "afg")
        await b.lose("afg")
        answer = await daemon.idle_answer(b.app, drain=True)
        said = "\n".join(answer["reasons"])
        assert answer["idle"] is False and not b.app.draining
        assert reason in said, said
        assert "afg: hasn't been reached since" in said and "--force" in said, said


READ_ON = "{0} last read on at {1}. Beamfind hadn't turned it on. "
TURNED_ON = "Beamfind turned {0} on at {1}. "


@pytest.mark.parametrize(
    ("name", "before", "known"),
    [
        ("supply", turned_off, ""),
        ("supply", read_off_by_a_direct_query, ""),
        ("afg", turned_off, ""),
        ("load", turned_off, ""),
        ("scope", None, ""),
        ("supply", read_on, READ_ON),
        ("supply", read_on_by_a_direct_query, READ_ON),
        ("supply", read_on_by_a_refused_turn_on, READ_ON),
        ("supply", a_lost_turn_on, TURNED_ON),
        ("afg", read_on, READ_ON),
        ("load", an_off_in_doubt, READ_ON),
    ],
)
async def test_an_instrument_that_cannot_be_reached_is_let_through_and_named(
    bench, name, before, known
):
    bench.sims["scope"].gone = name == "scope"
    async with bench.serving() as b:
        if before is not None:
            await before(b, name)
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
        at = [*state.on_at.values(), *(own.at for own in state.own_on.values())]
        output = "INPUT" if name == "load" else "CH1"
        known = known.format(output, clock_or_date(at[0])) if known else ""
        line += f" try again. {known}{outputs}"
        assert restarted.structured_content["unreached"] == [line]


async def turned_on(b):
    """It was last read on by the user's hand, and nobody has asked since."""
    settings = {"CH1": {"volts": 5.0, "amps": 0.2}}
    assert not (await b.call("supply_configure", channels=settings)).is_error
    await read_on(b, "supply")
    b.sims["supply"].panel_press_output()
    on = await b.call("supply_output_on", **ON_ARGS)
    assert not on.is_error, text(on)
    return "supply", "Beamfind turned CH1 on at", "supply_output_off"


async def changed_live(b):
    """The user's own, until then."""
    assert not (await b.call("afg_configure", amplitude=0.5)).is_error
    await read_on(b, "afg")
    asked = {"change": {"offset": 0.1}, "timer_s": "none"}
    found = (await b.call("afg_preview_set_live", **asked)).structured_content
    done = await b.call("afg_set_live", **found["arguments"])
    assert not done.is_error, text(done)
    return (
        "afg",
        "CH1 was on already when Beamfind changed it live at",
        "afg_output_off",
    )


@pytest.mark.parametrize("way", [turned_on, changed_live])
async def test_an_output_of_beamfinds_own_holds_a_restart_until_it_reads_off(
    bench, way
):
    """Also over a new connection, and then bench_status doesn't call it the user's."""
    async with bench.serving() as b:
        name, said, off = await way(b)
        await b.call("bench_release", instruments=[name])
        await b.lose(name)
        b.sims[name].gone = False
        assert not (await b.call(f"{name}_status")).is_error
        answer = await daemon.idle_answer(b.app, drain=True)
        assert not answer["idle"] and not b.app.draining
        assert f"{name}: {said}" in str(answer) and "Ask the user" in str(answer)
        units = (await b.call("bench_status")).structured_content["units"]
        [unit] = [unit for unit in units if unit["name"] == name]
        notices = " ".join(unit["notices"])
        assert unit["found_on"] == ["CH1"] and said in notices
        assert "the user's own" not in notices
        assert not (await b.call(off)).is_error
        assert (await daemon.idle_answer(b.app, drain=False))["idle"]


async def test_a_restart_waits_for_the_put_back_that_its_own_check_starts(bench):
    """The supply's timer has turned CH1 off, and the check is the first to read that."""
    async with bench.serving() as b:
        await turn_on_ch1(b.client)
        await b.call("bench_release", instruments=["supply"])
        b.clock.sleep(601)
        sim = b.sims["supply"]
        handle = sim.handle

        def slowly(message):
            if b"?" not in message:
                time.sleep(0.05)
            handle(message)

        sim.handle = slowly
        answer = await daemon.idle_answer(b.app, drain=False)
        assert answer["idle"], answer


async def test_a_live_change_that_never_went_out_leaves_the_output_the_users(
    bench, monkeypatch
):
    async with bench.serving() as b:
        worker = b.app.workers["afg"]
        link = type(worker._transport)
        send = link.send

        def refused(self, command, deadline):
            if worker._current.op_id and "?" not in command:
                raise InUse("another program has the bus")
            send(self, command, deadline)

        monkeypatch.setattr(link, "send", refused)
        with pytest.raises(AssertionError, match="another program has the bus"):
            await changed_live(b)
        monkeypatch.undo()
        await b.call("bench_release", instruments=["afg"])
        answer = await daemon.idle_answer(b.app, drain=False)
        assert answer["idle"] and "isn't Beamfind's" in str(answer), answer


async def test_the_next_run_knows_what_beamfind_left_on(tmp_path):
    """Also after a power cut, which leaves the marks as they were before any stop."""
    first = Bench(tmp_path)
    async with first.serving() as b:
        await a_lost_turn_on(b, "supply")
        await b.call("bench_release", instruments=["supply"])
        marks = b.app.config.state_dir / MARKS
        before = marks.read_bytes()
    marks.write_bytes(before)
    for left in (True, False):  # the second run has switched it off as it ends
        again = Bench(tmp_path)
        if left:
            again.press_on("supply")
        else:
            again.sims["supply"].gone = True
        async with again.serving() as b:
            status = (await b.call("bench_status")).structured_content
            notices = str([unit["notices"] for unit in status["units"]])
            assert ("before its last restart, and it hasn't read" in notices) is left
            assert "the user's own" not in notices
            assert (await daemon.idle_answer(b.app, drain=False))["idle"]


@pytest.mark.parametrize(
    ("happens", "sent", "said"),
    [
        ("turned on", ["OUTPut1?"], "CH1 is on and isn't Beamfind's"),
        (
            "one reply lost",
            ["OUTPut1?", "*IDN?"],
            "CH1 is unknown and isn't Beamfind's",
        ),
        (
            "no replies",
            ["OUTPut1?", "*IDN?"],
            "afg_output_off or bench_safe ends that",
        ),
        ("a stop waits", [], "CH1 is unknown and isn't Beamfind's"),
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
        # Nothing was written, and only one that's set aside holds it up.
        assert received[:2] == sent and all(m.endswith("?") for m in received)
        assert answer["idle"] is b.app.draining is (happens != "no replies")
        assert said in str(answer), answer
