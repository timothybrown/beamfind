"""Run a supply family's contract through the service: its tools, a real worker and a
simulated supply on the family's own link.

The adapter supplies the simulator and what goes over the wire. The bench file names the
supply psu, with outputs CH1 (30 V, "none"), CH2 (12.005 V) and CH3 (5 V, 9 V), by what
they're rated for and allowed. The simulated ones start off, at 0 V."""

import asyncio
import itertools
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from types import SimpleNamespace

from beamfind import app as app_module
from beamfind import daemon, setup_tools
from beamfind.instruments.loader import load_drivers
from beamfind.server import current_session
from beamfind.supply.driver import SupplyDriver
from beamfind.workers import Authority, Health
from tests.conftest import FakeClock
from tests.scope.conformance import DeviceTap
from tests.test_benchfile import write_bench
from tests.test_server import (
    connected,
    idle,
    new_session,
    running,
    settle,
    text,
    wait_for,
)

OUTPUTS = ("CH1", "CH2", "CH3")
# Limits for the checks that turn an output on: CH1 and CH2 with both of their own
# shutoffs, and CH3 without.
CAPS = "supply_volts_cap = true, supply_amps_cap = true"
CAPPED = {
    "CH1": f"volts = 5.5, amps = 1, {CAPS}",
    "CH2": f"volts = 12.5, amps = 1, {CAPS}",
    "CH3": 'volts = "none", amps = "none"',
}


def with_limits(bench, limits):
    """This bench file with other limits, a table's text for each output."""
    start, end = bench.index("CH1 = {"), bench.index("\n\n[units.psu.wiring]")
    tables = "\n".join(f"{output} = {{ {text} }}" for output, text in limits.items())
    return bench[:start] + tables + bench[end:]


@dataclass(frozen=True)
class Adapter:
    family: type[SupplyDriver]
    make_sim: Callable  # takes the clock, and what the family's own tests add
    another_model: Callable  # the same, for one whose outputs aren't the bench file's
    not_supported: Callable  # one that the family only knows by name
    bench: str
    identify: str
    connected: tuple[str, ...]  # what is read once per connection, before the outputs
    comes_back: Callable  # has the settings come back at power-on
    said_of_that: str
    state: str  # each with {ch} for the output, or {n} for its number
    off: str
    volts: str
    amps: str
    measure: str
    regulation: str
    errors: str
    local: str
    key: Callable  # press an output's own key
    load: Callable  # has CH1 give 5 V, 0.5 A and 2.5 W once it's on
    leave_volts: Callable  # what stays on an output's terminals while it's off
    maker_says: str  # how a figure for a shutoff begins
    cannot_switch: str  # what a stop says of the outputs that it can't turn off
    # What can move an output by itself: how it's named, a function that turns it on or
    # off at the panel, and the query that reads it. The first is tracking.
    movers: dict[str, tuple[Callable, str]]
    pair_only: tuple[str, ...]  # those of them that can't reach CH3
    spoiled: str  # a damaged answer to the first of ``connected``
    nothing_fitted: str  # the shortest that says that nothing is
    # What turns CH1 on again after an OFF: its name, how to start and end it, and
    # whether CH1 is on right after the stop.
    restarts: tuple[tuple[str, Callable, Callable, bool], ...]
    ends_on: Callable  # has CH1 come on by itself in a second, and then stay on
    slow: str  # a query in the middle of the movers' reads
    set: Callable  # set an output's volts and amps at the panel
    shutoff: Callable  # set one of its own shutoffs at the panel: on or off, and where
    trip: Callable  # have CH1's over-voltage shutoff trip, with 5 V on it
    late: tuple[str, ...]  # what a stop asks after its outputs, but for the measurement
    not_asked: str  # what a stop says if it is the first on its connection
    is_remote: Callable


def fill(text: str, output: str = "CH1") -> str:
    return text.format(ch=output, n=output[2:])


class Rig:
    def __init__(self, adapter, app, sim, tap, clock, people):
        self.adapter, self.app, self.sim, self.tap = adapter, app, sim, tap
        self.clock, self.people = clock, people  # each a session and its client
        self.worker, self.driver = app.workers["psu"], app.drivers["psu"]
        self.state = self.worker.state

    @property
    def sent(self):
        return self.tap.received

    def all(self, text):
        return [fill(text, output) for output in OUTPUTS]

    async def call(self, name, /, *, who=0, **arguments):
        """A tool call by one of the two sessions, with what went over the wire until
        everything it led to was over."""
        mark = len(self.sent)
        session, client = self.people[who]
        before = current_session.set(session)
        try:
            result = await client.call_tool(name, arguments)
        finally:
            current_session.reset(before)
        await settle(self.app)
        return SimpleNamespace(
            error=result.is_error,
            text=text(result),
            data=result.structured_content or {},
            sent=self.sent[mark:],
        )

    async def stop(self, *channels, **how):
        given = {"channels": list(channels)} if channels else {}
        found = await self.call("psu_output_off", **given, **how)
        assert not found.error, found.text
        return found

    async def bench(self):
        """What bench_status says of the supply."""
        [psu] = (await self.call("bench_status")).data["units"]
        return psu

    def on(self, *outputs):
        """Turn these on at the panel."""
        for output in outputs:
            self.adapter.key(self.sim, output)
        assert self.live() == {o: o in outputs for o in OUTPUTS}

    def live(self):
        return {output: self.sim.channel(output).output for output in OUTPUTS}

    def arm(self, seconds, *outputs):
        """Give these a timer, as an approved turn-on that's done leaves it."""
        book = self.driver.timer
        op_id = f"op-{seconds}-{outputs}"
        book.begin(op_id, book.plan(outputs, seconds))
        book.settle(op_id, "done")

    def timed(self):
        return [o for o in OUTPUTS if self.driver.timer.pending_op(o) is not None]

    async def wait(self, seconds):
        """Let this much time pass, and what comes due with it finish. Returns what went
        over the wire."""
        mark, book = len(self.sent), self.driver.timer
        self.clock.sleep(seconds)
        book._changed()  # the timer's loop looks at the clock again
        now = self.clock.now
        await wait_for(
            lambda: idle(self.app) and not (book.next_wake() or now + 1) <= now
        )
        return self.sent[mark:]

    def answer(self, query, reply):
        """Answer this query with other text, or with its own for None."""
        changed = None if reply is None else lambda _: reply.encode("ascii") + b"\n"
        self.tap.rewrite = lambda text: changed if text == query else None

    def lose_link_after(self, message):
        """Pull the cable as soon as this has gone out."""

        def pull(text):
            self.sim.gone = self.sim.gone or text == message

        self.tap.after = pull

    def stop_after(self, query, tool="psu_output_off", **arguments):
        """Ask for a stop as soon as this query has gone out. Returns a list that gets
        the call's task."""
        loop, asked = asyncio.get_running_loop(), []

        def ask(text):
            if text != query or asked:
                return
            call = self.call(tool, who=1, **arguments)
            loop.call_soon_threadsafe(lambda: asked.append(loop.create_task(call)))
            until = time.monotonic() + 10
            while self.worker._turn_off_waiting() is None:
                assert time.monotonic() < until
                time.sleep(0.001)

        self.tap.after = ask
        return asked


@asynccontextmanager
async def supply_rig(adapter, tmp_path, monkeypatch, make=None, **how):
    """The service with one simulated supply. The driver is handed to it, since the
    loader doesn't offer one whose name starts with an underscore."""
    drivers = load_drivers(None) | {adapter.family.model: adapter.family}
    for module in (app_module, setup_tools):
        monkeypatch.setattr(module, "load_drivers", lambda drivers_dir: drivers)
    clock = FakeClock()
    sim = (make or adapter.make_sim)(clock=clock.monotonic, **how)
    tap = DeviceTap(sim)
    app = daemon.build_app(
        write_bench(tmp_path, adapter.bench),
        drivers_dir=tmp_path / "drivers",
        simulate=True,
        sims={"psu": tap},
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )
    sessions = new_session(), new_session("session B")
    async with (
        running(app, *sessions),
        connected(app, "legacy", sessions[0]) as first,
        connected(app, "legacy", sessions[1]) as second,
    ):
        await settle(app)
        people = [*zip(sessions, (first, second), strict=True)]
        yield Rig(adapter, app, sim, tap, clock, people)


CHECKS = {}


def check(function=None, **how):
    """A check, run on the adapter's own simulated supply unless ``how`` says."""

    def add(function):
        CHECKS[function.__name__] = function, how
        return function

    return add if function is None else add(function)


async def run_conformance(adapter, *, tmp_path, monkeypatch, only):
    function, how = CHECKS[only]
    if "limits" in how:
        adapter = replace(adapter, bench=with_limits(adapter.bench, how["limits"]))
    make = getattr(adapter, how.get("make", "make_sim"))
    async with supply_rig(adapter, tmp_path, monkeypatch, make) as rig:
        await function(rig)


# Connecting


async def nothing_but_the_identity_goes_to_another_model(r):
    for tool, arguments in (
        ("psu_status", {}),
        ("psu_output_off", {}),
        ("bench_safe", {}),
    ):
        found = await r.call(tool, **arguments)
        assert r.sim.model in f"{found.text}{found.data}", found.text
        assert set(found.sent) == {r.adapter.identify}
    assert set(r.sent) == {r.adapter.identify}


check(make="another_model")(nothing_but_the_identity_goes_to_another_model)
CHECKS["nothing_but_the_identity_goes_to_a_model_it_only_knows"] = (
    nothing_but_the_identity_goes_to_another_model,
    {"make": "not_supported"},
)


@check
async def connecting_reads_no_more_than_it_needs(r):
    a, outputs = r.adapter, r.all(r.adapter.state)
    assert r.sent == [a.identify, *outputs]  # with nobody there
    a.comes_back(r.sim)
    first = await r.call("psu_status")
    assert a.said_of_that in first.text
    second = await r.call("psu_status")
    assert first.sent == [*a.connected, *outputs, *second.sent]
    assert not set(a.connected) & set(second.sent) and a.said_of_that not in second.text
    assert set(a.connected) <= set((await r.call("psu_status", full=True)).sent)
    mark = len(r.sent)
    answer = await daemon.idle_answer(r.app, drain=False)
    assert answer["idle"], answer
    await settle(r.app)
    assert r.sent[mark:] == [*outputs, a.local]
    # Without such a reading an off isn't trusted, since a key may have been pressed.
    busy = r.driver.busy_reasons(r.state, trust_off=False)
    assert [b.split(", but")[0] for b in busy] == [
        f"psu {o} last read off" for o in OUTPUTS
    ]
    assert "above CH3's rating, 5 V, so 5 V holds" in str(second.data["notices"])
    r.on("CH1")
    # Setup asks this before it takes the supply out of the bench file.
    authority = Authority(r.people[0][0].token, "test", "none")
    left = await r.worker.submit(
        r.driver.outputs_not_off,
        label="t",
        authority=authority,
        writes=False,
        deadline_s=9,
    )
    assert left == ["CH1 reads on"]
    await settle(r.app)  # the worker gives the panel back after that
    assert not a.is_remote(r.sim)


# Reading


@check
async def a_reading_that_is_not_one_is_never_a_value(r):
    a = r.adapter
    a.load(r.sim)
    r.on("CH1")
    measured = (await r.call("psu_status")).data["outputs"]["CH1"]
    assert [measured[name] for name in ("volts", "amps", "watts")] == [5.0, 0.5, 2.5]
    for query, fields in (
        (a.state, ["output"]),
        (a.volts + "?", ["volts_set"]),
        (a.amps + "?", ["amps_set"]),
        (a.measure, ["volts", "amps", "watts"]),
        (a.regulation, ["regulation"]),
    ):
        status = await r.call("psu_status")
        assert "another question" not in status.text
        whole = status.data["outputs"]["CH1"]
        assert whole["output"] == "on" and None not in whole.values()
        r.answer(fill(query), "?!")
        status = await r.call("psu_status")
        assert f"answered {fill(query)} with '?!'" in status.text, status.text
        assert "Any value here may belong to another question" in status.text
        found = status.data["outputs"]
        lost = {name: "unknown" if name == "output" else None for name in fields}
        if "output" in fields:
            lost["regulation"] = None  # asked only of one that's on
        assert found["CH1"] == whole | lost
        assert found["CH2"]["output"] == "off"
        live = (await r.bench())["outputs"]
        assert live["CH1"] == found["CH1"]["output"]
        r.answer(None, None)
    # What read on still counts if the link goes before the last output is read.
    await r.stop()
    r.on("CH1")
    r.lose_link_after(fill(a.volts) + "?")
    assert (await r.call("psu_status")).error
    answer = await daemon.idle_answer(r.app, drain=False)
    assert "CH1 last read on" in str(answer), answer


@check
async def the_panel_is_given_back_last(r):
    """Also while a session holds the supply, as it does after a write. Until then
    bench_status calls every output unknown."""
    a = r.adapter
    calls = (
        ("psu_status", {}),
        ("command_query", {"instrument": "psu", "command": fill(a.state)}),
        ("psu_output_off", {}),
        ("bench_safe", {}),
    )
    write = "psu_configure", {"channel": "CH1", "volts": 1.0}
    for name, arguments in (*calls, write, *calls):
        found = await r.call(name, **arguments)
        assert not found.error, found.text
        assert found.sent[-1] == a.local and found.sent.count(a.local) == 1
        assert not a.is_remote(r.sim), name
        assert (await r.bench())["outputs"] == dict.fromkeys(OUTPUTS, "off"), name


# Writing


@check
async def a_write_waits_until_nothing_can_move_an_output(r):
    a = r.adapter
    # A full status asks again what's fitted, and a write goes by that. If the answer is
    # damaged, it isn't known any more, and so nor is what could move an output.
    r.answer(a.connected[0], a.nothing_fitted)
    await r.call("psu_status", full=True)
    found = await r.call("psu_configure", channel="CH3", volts=1.0)
    assert not found.error, found.text
    r.answer(a.connected[0], a.spoiled)
    status = await r.call("psu_status", full=True)
    assert repr(a.spoiled) in str(status.data["setup"])
    found = await r.call("psu_configure", channel="CH3", volts=1.0)
    assert found.error and a.not_asked in found.text, found.text
    assert "psu_status with full" in found.text and "at the panel" not in found.text
    r.answer(None, None)
    await r.call("psu_status", full=True)

    for name, (switch, query) in a.movers.items():
        for how in ("on", "unread"):
            if how == "on":
                switch(r.sim, True)
            else:
                r.answer(query, "?!")
            # CH1's volts can go to CH2 as well. That never reaches CH3.
            for output in ("CH1",) if name in a.pair_only else ("CH1", "CH3"):
                found = await r.call("psu_configure", channel=output, volts=1.0)
                assert found.error and name in found.text, (name, how, found.text)
                assert ("at the panel" in found.text) is (how == "on"), found.text
                assert not any(text.startswith(":SOUR") for text in found.sent)
            switch(r.sim, False)
            r.answer(None, None)
    found = await r.call("psu_configure", channel="CH3", volts=1.0)
    assert not found.error, found.text

    # Tracking is read last, since somebody can switch it on while the rest is read.
    track, _ = next(iter(a.movers.values()))
    r.tap.after = lambda text: text == a.late[-1] and track(r.sim, True)
    found = await r.call("psu_configure", channel="CH1", volts=1.0)
    assert found.error and next(iter(a.movers)) in found.text, found.text
    r.tap.after = None
    track(r.sim, False)


@check
async def only_an_output_that_reads_off_is_set(r):
    a = r.adapter
    r.on("CH1")
    for state in ("on", "unknown"):
        if state == "unknown":
            r.answer(fill(a.state), "?!")
        found = await r.call("psu_configure", channel="CH1", volts=1.0, amps=1.0)
        assert found.error and "psu_output_off" in found.text, found.text
        assert ("psu_set_live" in found.text) is (state == "on"), found.text
        assert not any(text.startswith(":SOUR") for text in found.sent)
        assert (await r.bench())["outputs"]["CH1"] == state
    # One that's on doesn't matter to another.
    found = await r.call("psu_configure", channel="ch2", volts=1.0, amps=1.0)
    assert not found.error, found.text
    assert found.data | {"notes": 0} == {
        "channel": "CH2",
        "volts": 1.0,
        "amps": 1.0,
        "notes": 0,
    }


@check
async def no_value_gets_past_a_limit(r):
    a = r.adapter
    for output, quantity, asked, sent in (
        ("CH1", "volts", 30.0, "30"),  # "none" is the rating, though 32 V can be set
        ("CH1", "volts", 30.0004, None),
        ("CH1", "volts", 31.0, None),
        ("CH1", "volts", 1e30, None),
        ("CH2", "volts", 12.005, "12.005"),
        ("CH2", "volts", 12.0059, None),  # rounded down it would pass
        ("CH3", "volts", 1.2349, "1.234"),
        ("CH3", "volts", 5.001, None),  # above its rating, though 9 V is allowed
        ("CH3", "volts", -1.0, None),
        ("CH1", "amps", 2.0, "2"),
        ("CH1", "amps", 2.5, None),  # within its rating
    ):
        command = fill({"volts": a.volts, "amps": a.amps}[quantity], output)
        found = await r.call("psu_configure", channel=output, **{quantity: asked})
        assert found.error is (sent is None), (asked, found.text)
        assert "internal error" not in found.text, asked
        assert [t for t in found.sent if t.startswith(":SOUR") and "?" not in t] == (
            [] if sent is None else [f"{command} {sent}"]
        )
        if sent is not None:
            assert found.data[quantity] == float(sent)
            assert ("from 1.2349 to 1.234" in found.text) == (asked == 1.2349)


@check
async def a_setting_that_did_not_take_is_an_error(r):
    a = r.adapter
    for what, quantity, value in ((a.volts, "volts", 1.5), (a.amps, "amps", 1.2)):
        r.tap.drop = lambda text, what=what: text.startswith(fill(what) + " ")
        found = await r.call("psu_configure", channel="CH1", volts=value, amps=value)
        assert found.error and f"CH1's {quantity} read back" in found.text, found.text
        r.tap.drop = None
        r.answer(fill(what) + "?", "1.0004")  # less than half a step off
        found = await r.call("psu_configure", channel="CH1", **{quantity: 1.0})
        assert found.error and "read back as 1.0004" in found.text, found.text
        r.answer(fill(what) + "?", "?!")
        found = await r.call("psu_configure", channel="CH1", **{quantity: 1.0})
        assert found.error and "nothing that can be read" in found.text, found.text
        r.answer(None, None)


# Turning off


@check
async def off_is_only_what_read_off_after_the_last_off(r):
    a = r.adapter
    await r.call("psu_status")
    for on in (["CH2"], ["CH1", "CH3"], ["CH1", "CH2", "CH3"]):
        r.on(*on)
        found = await r.stop(*on)
        assert found.sent[: len(on)] == [fill(a.off, output) for output in on]
        assert found.data["outputs"] == dict.fromkeys(OUTPUTS, "off")
        assert not any(r.live().values())
    # However many errors wait, a stop takes one, and says it.
    r.answer(a.errors, '-113,"Undefined header"')
    found = await r.stop()
    assert found.sent.count(a.errors) == 1 and "Undefined header" in found.text
    assert a.cannot_switch in str(found.data["cannot_switch"])
    r.answer(None, None)
    # Voltage left on an output doesn't make it on, and it's said.
    for tool, volts in (("psu_output_off", 3.7), ("psu_status", -3.7)):
        a.leave_volts(r.sim, "CH3", volts)
        found = await r.call(tool)
        assert f"CH3 is off, but {volts} V is still on its terminals" in found.text
        psu = await r.bench()
        assert psu["outputs"]["CH3"] == "off" and f"{volts} V" in psu["voltages"]["CH3"]
    a.leave_volts(r.sim, "CH3", 0.0)
    for lost in (1, 2):  # how many of its OFFs CH1 doesn't take
        r.on("CH1", "CH2")
        dropped = [0]

        def drop(text, lost=lost, dropped=dropped):
            dropped[0] += text == fill(a.off)
            return text == fill(a.off) and dropped[0] <= lost

        r.tap.drop = drop
        found = await r.stop("CH1")
        r.tap.drop = None
        live = {o: "on" if on else "off" for o, on in r.live().items()}
        assert found.data["outputs"] == live, found.text
        assert live["CH1"] == ("off" if lost == 1 else "on")
        assert (await r.bench())["outputs"] == live
        # It says that it went further than asked, and what to do if that didn't help.
        assert "CH1 didn't read off after the first OFF" in found.text
        assert "CH2 and CH3 too" in found.text
        assert ("CH1 reads on" in found.text) == (lost == 2)
        await r.stop()

    # If the link goes in a second round of OFFs, what read off in the first doesn't count.
    r.on("CH1", "CH2")
    await r.call("psu_status")
    a.key(r.sim, "CH2")
    r.tap.drop = lambda text: text == fill(a.off)
    r.lose_link_after(fill(a.off, "CH3"))
    assert (await r.call("psu_output_off", channels=["CH1"])).error
    assert r.state.maybe_on == {"CH1", "CH2"}


@check
async def every_stop_goes_past_a_hold_a_drain_and_a_fault(r):
    a = r.adapter
    for stop in ("psu_output_off", "bench_safe"):
        held = await r.call(
            "bench_reserve",
            instruments=["psu"],
            minutes=5.0,
            purpose="a test",
            label="A",
        )
        assert not held.error, held.text
        r.on("CH1")
        assert not (await r.call(stop, who=1)).error
        assert not any(r.live().values())

        # A reply that never comes: nothing but a stop opens it again.
        r.tap.drop = lambda text: text == fill(a.state)
        assert (await r.call("psu_status")).error
        r.tap.drop = None
        assert r.state.health is Health.QUARANTINED
        r.on("CH2")
        assert (await r.call("psu_status")).error
        found = await r.call(stop, who=1)
        assert not found.error and not any(r.live().values())
        assert a.identify in found.sent and r.state.health is Health.OK
        assert fill(a.measure) not in found.sent  # it does no more than it must
        # Nothing gives the panel back on that connection yet, so it says how.
        assert "Press" in found.text and a.is_remote(r.sim)
        await r.call("bench_release", instruments=["psu"])
        assert not (await r.call("psu_status")).error and not a.is_remote(r.sim)
        assert not any("remote" in n for n in (await r.bench())["notices"])
    r.on("CH3")
    r.worker.drain()
    await r.stop()
    assert not any(r.live().values())


@check
async def nothing_goes_out_before_a_stop(r):
    """Not what a connection asks, however much is on that can move an output, and not
    the next query of a call that runs already."""
    a = r.adapter
    for switch, _ in a.movers.values():
        switch(r.sim, True)
    first = await r.stop()
    assert r.sent[4:10] == [*r.all(a.off), *r.all(a.state)]
    assert not set(a.connected) & set(r.sent)
    assert f"{a.not_asked}. If it's on, it can turn an output on" in first.text
    for switch, _ in a.movers.values():
        switch(r.sim, False)

    configure = {"channel": "CH2", "volts": 1.0}
    for tool, arguments, query in (
        ("psu_status", {}, a.volts.format(n=2) + "?"),
        ("psu_status", {"full": True}, a.slow),
        ("psu_configure", configure, a.slow),
        ("psu_configure", configure, a.volts.format(n=2) + "?"),
        ("psu_output_off", {}, fill(a.measure)),
        ("psu_output_off", {}, a.errors),
    ):
        r.on("CH1")
        mark, asked = len(r.sent), r.stop_after(query)
        found = await r.call(tool, **arguments)
        stops = tool == "psu_output_off"
        said = "psu_status with full does" if stops else "turn-off went first"
        assert found.error is not stops and said in found.text, found.text
        r.tap.after = None
        stop = await asked[0]
        assert stop.data["outputs"] == dict.fromkeys(OUTPUTS, "off"), stop.text
        at = r.sent.index(query, mark)
        assert r.sent[at + 1 : at + 4] == r.all(a.off), (tool, r.sent[mark:])
    # A stop that gives way after an odd answer doesn't leave the next one to ask again.
    r.answer(fill(a.measure), "?!")
    mark, asked = len(r.sent), r.stop_after(fill(a.measure))
    await r.call("psu_output_off")
    r.tap.after = None
    assert (await asked[0]).data["outputs"] == dict.fromkeys(OUTPUTS, "off")
    assert r.sent[mark:].count(fill(a.measure)) == 1


@check
async def a_stop_names_what_can_turn_an_output_on_again(r):
    a = r.adapter
    await r.call("psu_status")
    for name, hold, release, stays_on in a.restarts:
        hold(r.sim)
        for tool in ("psu_output_off", "bench_safe"):
            found = await r.call(tool)
            said = f"{found.text}{found.data}"
            assert f"{name} is on and can turn an output on again" in said, said
            live = {o: "on" if on else "off" for o, on in r.live().items()}
            report = found.data if "outputs" in found.data else {}
            report = found.data.get("units", {}).get("psu", report)
            assert report["outputs"] == live, said
            assert live["CH1"] == ("on" if stays_on else "off")
        release(r.sim)
        assert "again" not in (await r.stop()).text
    # Somebody switches CH2 on as CH1 is stopped. That's theirs, and CH3 isn't touched.
    r.on("CH1", "CH3")
    a.leave_volts(r.sim, "CH2", 3.7)
    r.tap.after = lambda text: text == a.errors and a.key(r.sim, "CH2")
    found = await r.stop("CH1")
    assert "CH2 is off" not in found.text, found.text
    assert found.data["outputs"] == {"CH1": "off", "CH2": "on", "CH3": "on"}
    assert r.live() == {"CH1": False, "CH2": True, "CH3": True}
    assert "again" not in found.text, found.text
    r.tap.after = None
    await r.stop()
    # CH1 is stopped only because CH2 doesn't take its first OFF, and comes on again.
    r.on("CH2")
    first = [fill(a.off, "CH2")]
    r.tap.drop = lambda text: text in first and first.pop() == text
    a.ends_on(r.sim)
    found = await r.stop("CH2")
    assert "CH1 came on again" in found.text and not any(r.live().values())
    a.leave_volts(r.sim, "CH3", 3.7)
    for tool in ("psu_output_off", "bench_safe"):  # it comes on as the stop still reads
        a.ends_on(r.sim)
        found = await r.call(tool)
        said = f"{found.text}{found.data}"
        assert "CH1 came on again after its OFF" in said, said
        # Its voltage was read before that. What was left on another one still holds.
        assert "CH1 is off. Its voltage wasn't read." in said, said
        assert "CH3 is off, but 3.7 V is still on its terminals" in said, said
        report = found.data.get("units", {}).get("psu", found.data)
        assert report["outputs"] == dict.fromkeys(OUTPUTS, "off"), said
        assert not any(r.live().values())


@check
async def a_query_that_is_never_answered_costs_one_stop_its_link(r):
    a = r.adapter
    full = "psu_status", {"full": True}
    configure = "psu_configure", {"channel": "CH1", "volts": 1.0}
    reads_all = itertools.cycle([full, configure])
    for lost in (a.measure, *a.late, a.errors):
        lost = fill(lost)
        for again in (False, True):
            # Set the connection up, so that only the earlier loss is a reason not to ask.
            r.tap.drop = None
            assert not (await r.call("psu_status")).error
            first = [fill(a.off)]  # nor does CH1 take its first OFF

            def drop(text, lost=lost, first=first):
                return text == lost or (text in first and first.pop() == text)

            r.tap.drop = drop
            r.on("CH1", "CH3")
            found = await r.stop()
            assert found.data["outputs"] == dict.fromkeys(OUTPUTS, "off"), found.text
            assert r.state.health is Health.OK and not any(r.live().values())
            assert "didn't read" in found.text
            assert (lost in found.sent) is (not again), lost
        r.tap.drop = None
        # A full status or a write reads all that again, and then so does a stop.
        tool, arguments = next(reads_all)
        assert not (await r.call(tool, **arguments)).error
        assert lost in (await r.stop()).sent
        await r.call("bench_release", instruments=["psu"])


# The timer


@check
async def a_timer_turns_its_output_off_and_stays_until_it_reads_off(r):
    a = r.adapter
    r.on(*OUTPUTS)
    await r.call("psu_status")
    r.arm(60, "CH1", "CH2")
    assert (await r.bench())["no_timer"] == ["CH3"]
    assert await r.wait(59) == []
    assert [*(await r.call("psu_status")).data["timers"]] == ["CH1", "CH2"]
    psu = await r.bench()
    assert psu["no_timer"] == psu["found_on"] == ["CH3"]
    # Two that came on together go off together, with nothing asked but the outputs.
    rest = *r.all(a.state), a.local
    assert await r.wait(1) == [fill(a.off), *rest, fill(a.off, "CH2"), *rest]
    assert r.live() == {"CH1": False, "CH2": False, "CH3": True} and not r.timed()

    a.key(r.sim, "CH3")
    r.on("CH1")
    r.arm(60, "CH1")
    r.tap.drop = lambda text: text == fill(a.off)
    await r.wait(60)
    assert r.live()["CH1"] and r.timed() == ["CH1"]
    psu = await r.bench()
    assert "psu CH1 was due to turn off" in str(psu["notices"]), psu
    assert "psu CH1's timer was due" in str(
        await daemon.idle_answer(r.app, drain=False)
    )
    r.tap.drop = None
    await r.wait(10)
    assert not r.live()["CH1"] and not r.timed()


@check
async def a_stop_of_the_service_turns_off_what_has_a_timer(r):
    a = r.adapter
    await r.call("psu_status")
    r.on("CH1", "CH2")
    r.arm(600, "CH1")
    r.arm("none", "CH2")
    stopped = await r.app.stop(30)
    assert stopped, r.app.unfinished
    assert r.live() == {"CH1": False, "CH2": True, "CH3": False} and not r.timed()
    a.key(r.sim, "CH2")


@check
async def a_stop_ends_the_timer_of_what_reads_off_and_no_other(r):
    a = r.adapter
    await r.call("psu_status")
    off = fill(a.off)
    for lost in (0, 1, 9):  # how many of its OFFs CH1 doesn't take
        r.on("CH1", "CH2")
        r.arm(600, "CH1", "CH2")
        left = [off] * lost
        r.tap.drop = lambda text, left=left: text in left and bool(left.pop())
        found = await r.stop(*(["CH1"] if lost else []))
        on = [output for output, live in r.live().items() if live]
        assert r.timed() == on == (["CH1"] if lost == 9 else []), (lost, found.text)
        r.tap.drop = None
        await r.stop()
        assert not r.timed()
    # It read off at first and then came on again, and takes no OFF after that.
    r.on("CH1")
    r.arm(600, "CH1")
    a.ends_on(r.sim)
    seen = []
    r.tap.drop = lambda text: text == off and bool(seen.append(1) or len(seen) > 1)
    found = await r.stop("CH1")
    assert found.data["outputs"]["CH1"] == "on" and r.timed() == ["CH1"], found.text
    r.tap.drop = None
    await r.stop()


@check
async def a_stop_writes_to_disk_only_after_its_last_off(r):
    """Also if it has to start again on a new connection."""
    a, book = r.adapter, r.driver.timer
    written, write = [], book._write
    book._write = lambda *what: written.append(len(r.sent)) or write(*what)
    for again in (False, True):
        await r.call("psu_status")
        r.on("CH1", "CH2")
        r.arm(600, "CH1", "CH2")
        # CH2 doesn't take its first OFF, or somebody pulls the cable and puts it back.
        lost, pulled = [fill(a.off, "CH2")] * (not again), [fill(a.measure)] * again
        r.tap.drop = lambda text, lost=lost: text in lost and bool(lost.pop())

        def pull(text, pulled=pulled):
            if text in pulled:
                r.sim.gone = bool(pulled.pop())
                r.sim.gone = False

        r.tap.after = pull
        written.clear()
        found = await r.stop()
        assert ("on a new connection" in found.text) is again, found.text
        assert not r.timed() and not any(r.live().values())
        last = max(i for i, text in enumerate(r.sent) if text.endswith(",OFF"))
        assert found.sent.count(fill(a.off)) == 2
        assert len(written) == 1 and written[0] > last + len(OUTPUTS), (again, written)


# Turning on


@check(limits=CAPPED)
async def the_prompt_says_what_a_turn_on_does_and_ends_with_it(r):
    a = r.adapter
    a.set(r.sim, "CH1", 5, 0.5)
    a.shutoff(r.sim, "CH1", "volts", on=False, level=3)
    a.set(r.sim, "CH2", 11, 0.2)
    a.shutoff(r.sim, "CH2", "volts", on=True, level=11.2)
    a.shutoff(r.sim, "CH2", "amps", on=True, level=0.1)
    found = await r.call("psu_preview_output_on", channels=["CH1", "CH2"], timer_s=60.0)
    given = found.data["arguments"]
    assert [*given][-1] == "notes" and "high_voltage" not in given, found.text
    assert given["expect"] == {
        "CH1": {"volts": 5.0, "amps": 0.5},
        "CH2": {"volts": 11.0, "amps": 0.2},
    }
    start = [
        "Beamfind is untested on this supply. Stay within reach of its keys.",
        "Power comes on a few seconds after your Yes, not at once.",
    ]
    panels = "shutoff stays at {}, set at the supply."
    ends = "CH1 comes on at 5 V, limited to 0.5 A."
    assert given["notes"] == [
        *start,
        (
            "Beamfind tries to turn CH1 and CH2 off 60 s after your Yes. CH1 and CH2 stay"
            " on if Beamfind, the computer or USB fails."
        ),
        f"CH1's over-voltage shutoff goes from off to 5.5 V. {a.maker_says} ±0.53 V.",
        f"CH1's over-current shutoff goes from off to 1 A. {a.maker_says} ±0.51 A.",
        f"CH2's over-voltage {panels.format('11.2 V')} {a.maker_says} ±0.56 V.",
        f"CH2's over-current {panels.format('0.1 A')} {a.maker_says} ±0.5 A.",
        "CH1 is set to 5 V, so it may shut off at once.",
        "CH2 is set to 11 V, so it may shut off at once.",
        f"{ends} CH2 follows at once, at 11 V, limited to 0.2 A.",
    ]
    assert found.data["shutoffs"][0] == (
        "CH1's over-voltage shutoff may act anywhere from 4.9725 to 6.0275 V."
    )

    a.set(r.sim, "CH1", 4.9, 0.5)
    a.shutoff(r.sim, "CH1", "volts", on=True, level=5.5)
    a.shutoff(r.sim, "CH1", "amps", on=True, level=3)
    found = await r.call("psu_preview_output_on", channels=["ch1"], timer_s="none")
    assert found.data["arguments"]["notes"] == [
        *start,
        "No timer. CH1 can stay on for good.",
        f"CH1's over-voltage shutoff stays at 5.5 V. {a.maker_says} ±0.53 V.",
        f"CH1's over-current shutoff goes from 3 A to 1 A. {a.maker_says} ±0.51 A.",
        ends.replace("5 V", "4.9 V"),
    ]

    a.trip(r.sim)
    found = await r.call("psu_preview_output_on", channels=["CH1"])
    notes = found.data["arguments"]["notes"]
    assert notes[-2:] == [
        (
            "CH1's over-voltage shutoff has tripped. Yes clears it. Do you know why it"
            " tripped?"
        ),
        ends,
    ]
    assert " 3600 s after your Yes" in notes[2]  # the bench file's own
    # The bench file asks for none here, but one that's on is said all the same.
    a.set(r.sim, "CH3", 1, 0.5)
    a.shutoff(r.sim, "CH3", "volts", on=True, level=5.2)
    found = await r.call("psu_preview_output_on", channels=["CH3"], timer_s="none")
    assert found.data["arguments"]["notes"][3:] == [
        f"CH3's over-voltage {panels.format('5.2 V')} {a.maker_says} ±0.53 V.",
        "CH3 comes on at 1 V, limited to 0.5 A.",
    ]


@check(limits=CAPPED)
async def nothing_goes_on_at_its_own_shutoff(r):
    a = r.adapter
    for output, volts, amps, shutoff, why in (
        ("CH1", 5.499, 0.999, None, None),
        ("CH1", 5.5, 0.5, None, "isn't a step below 5.5 V"),
        ("CH1", 5, 1, None, "isn't a step below 1 A"),
        ("CH1", 5.6, 0.5, None, "above its limit of 5.5 V"),
        ("CH1", 5, 1.1, None, "above its limit of 1 A"),
        # Set at the panel. Amps may lie above theirs, as with any fuse.
        (
            "CH1",
            5,
            0.5,
            ("volts", 3.6),
            "over-voltage shutoff is at 3.6 V, below its 5",
        ),
        ("CH1", 5, 0.5, ("volts", 5), "over-voltage shutoff is at 5 V, too close to"),
        ("CH1", 5, 0.5, ("volts", 5.001), None),
        ("CH1", 5, 0.5, ("amps", 0.2), None),
        ("CH3", 5, 0.5, ("volts", 5), "Press Back, then OVP, and raise it"),
        ("CH3", 5, 0.5, ("volts", 5.1), None),
        ("CH3", 5, 0.5, ("volts", 3, False), None),
    ):
        a.set(r.sim, output, volts, amps)
        if shutoff:
            quantity, level, *off = shutoff
            a.shutoff(r.sim, output, quantity, on=not off, level=level)
        found = await r.call("psu_preview_output_on", channels=[output])
        assert (found.data["arguments"] is None) is bool(why), found.text
        assert why is None or why in found.data["blocked"], found.text
        for quantity in ("volts", "amps"):
            a.shutoff(r.sim, output, quantity, on=False)
