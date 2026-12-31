"""An instrument's own stop always goes through: ``supply_output_off``,
``afg_output_off`` and ``load_input_off``, each on the route bench_safe takes."""

import asyncio
import threading
import time
from contextlib import asynccontextmanager

import anyio
import pytest
from conftest import timed

from beamfind.transports.base import DeviceGone
from beamfind.workers import Authority, Health
from tests.test_restart_absent import Bench
from tests.test_server import (
    WAIT_S,
    new_session,
    open_connection,
    settle,
    text,
    wait_for,
)
from tests.test_setup_tools import edit, edited, table

pytestmark = pytest.mark.anyio

STOPS = {
    "supply": "supply_output_off",
    "afg": "afg_output_off",
    "load": "load_input_off",
}
OFF = {"supply": "OUTPUT OFF", "afg": "OUTPut1 OFF", "load": "INP 0"}
OFF_CH1 = "CHANNEL:OUTPUT OFF"  # the supply's, with CH1 selected
each_class = pytest.mark.parametrize("name", STOPS)


@pytest.fixture
async def bench(tmp_path):
    async with Bench(tmp_path).serving() as b:
        yield b


def on(b, name):
    sim = b.sims[name]
    if name == "supply":
        return bool(sim.live())
    return sim.output_on if name == "afg" else sim.input_on


async def turn_on_at_the_panel(b, name):
    b.press_on(name)
    assert not (await b.call(f"{name}_status")).is_error
    assert on(b, name)


def outputs(result):
    assert not result.is_error, text(result)
    return set(result.structured_content["outputs"].values())


def still_allowed(result):
    """The lines saying that the instrument can be turned on again."""
    notes = result.structured_content["notes"]
    return [note for note in notes if "can be turned on again" in note]


@each_class
async def test_a_stop_goes_past_another_sessions_lease_and_leaves_it(bench, name):
    await turn_on_at_the_panel(bench, name)
    other, leases = new_session("session B"), bench.app.leases
    await open_connection(bench.app, other)
    held = (other.token, other.label, 10.0, "a sweep")
    await bench.app.lease_call(leases.reserve, [name], *held)
    before = leases.snapshot()
    result = await bench.call(STOPS[name])
    assert outputs(result) == {"off"} and not on(bench, name)
    assert leases.snapshot() == before
    assert still_allowed(result) == [
        f"{name} can be turned on again: session B ({other.public_id}) holds it."
    ]
    # Nobody holds it now, and no grant covers it, so nothing says so.
    await bench.app.lease_call(leases.release, [name], other.token)
    assert still_allowed(await bench.call(STOPS[name])) == []


@each_class
async def test_a_stop_works_on_a_removed_instrument_while_the_service_restarts(
    bench, name
):
    """A removed instrument runs on until the restart, which the edit itself asks
    for here, so the service drains."""
    whole = await table(bench.client, name)
    edited(await edit(bench.client, name, before=whole, restart=True))
    assert bench.app.draining and name in bench.app.retiring
    bench.press_on(name)
    assert on(bench, name)
    assert (await bench.call(f"{name}_configure")).is_error
    assert outputs(await bench.call(STOPS[name])) == {"off"}
    assert not on(bench, name)


@each_class
async def test_a_stop_recovers_a_set_aside_instrument(bench, name):
    """It clears the link, checks who it is, turns every output off, and the
    instrument is in use again."""
    await turn_on_at_the_panel(bench, name)
    asked = {}
    if name == "supply":
        bench.sims[name].panel_enable("CH2", True)
        assert bench.sims[name].live() == {"CH1", "CH2"}
        asked = {"channels": ["CH1"]}
    worker = bench.app.workers[name]
    worker._set_health(Health.QUARANTINED, "a test")
    worker._transport.poison("a test")
    transport, sent = worker._transport, []
    clear, send = transport.clear, transport.send

    def clearing(deadline):
        sent.append("clear")
        return clear(deadline)

    def sending(message, deadline):
        sent.append(message)
        return send(message, deadline)

    transport.clear, transport.send = clearing, sending
    assert (await bench.call(f"{name}_configure")).is_error and sent == []
    result = await bench.call(STOPS[name], **asked)
    assert outputs(result) == {"off"} and not on(bench, name)
    assert sent[:2] == ["clear", "*IDN?"] and sent.index(OFF[name]) > 1
    assert worker.state.health is Health.OK
    assert ("covered every output, not only CH1" in text(result)) == bool(asked)


@asynccontextmanager
async def busy(b, name):
    """The instrument's worker is busy with a long read until the event is set."""
    worker, done = b.app.workers[name], threading.Event()
    read = asyncio.create_task(
        worker.submit(
            lambda ctx: done.wait(WAIT_S),
            label="a long read",
            authority=Authority(None, "a test", "none"),
            writes=False,
            deadline_s=60,
        )
    )
    await wait_for(lambda: worker.state.busy == "a long read")
    try:
        yield done
    finally:
        done.set()
        await read


async def queue(b, tool, name=None, **arguments):
    """Make the call, and wait until it is queued on its instrument's worker."""
    state = b.app.workers[name or tool.split("_")[0]].state
    before = state.queued
    call = asyncio.create_task(b.client.call_tool(tool, arguments))
    await wait_for(lambda: state.queued == before + 1 or call.done())
    return call


ON = timed(
    {
        "channels": ["CH1"],
        "expect": {"CH1": {"volts": 1.0, "amps": 0.1}},
        "timer_s": 60,
    }
)


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("supply_output_on", ON),
        ("supply_configure", {"channels": {"CH1": {"volts": 2.0, "enabled": True}}}),
        ("command_set", {"instrument": "supply", "command": "VOLTAGE 2"}),
    ],
    ids=["supply_output_on", "supply_configure", "command_set"],
)
async def test_an_older_write_that_a_stop_overtakes_sends_nothing(
    bench, tool, arguments
):
    set_up = {"channels": {"CH1": ON["expect"]["CH1"]}}
    assert not (await bench.call("supply_configure", **set_up)).is_error
    sim = bench.sims["supply"]
    async with busy(bench, "supply") as done:
        mark = len(sim.received)
        older = await queue(bench, tool, "supply", **arguments)
        stop = await queue(bench, "supply_output_off", channels=["CH2"])
        done.set()
        assert outputs(await stop) and sim.received[mark:]
        mark = len(sim.received)
        said = text(await older)
    assert said == "a stop ran after this call was made, so nothing was sent"
    assert sim.received[mark:] == []
    # The same call made after the stop is a new one.
    assert not (await bench.call(tool, **arguments)).is_error


async def test_a_stop_leaves_everything_else_alone(bench):
    """A grant, and calls made before it: another instrument's write, a read, a limits
    lower, another stop and a configure that only disables."""
    bounds = {"supply": {"CH1": {"volts": 5, "amps": 0.5}}}
    armed = {"envelope": bounds, "minutes": 10, "label": "a test"}
    assert not (await bench.call("bench_arm", **armed)).is_error
    grants = bench.app.arming.snapshot()
    sim = bench.sims["supply"]
    for channel in ("CH1", "CH2", "CH3"):
        sim.panel_enable(channel, True)
    sim.panel_press_output()
    async with busy(bench, "supply") as done, busy(bench, "afg") as afg_done:
        older = [
            await queue(bench, "afg_configure", frequency=2000),
            await queue(bench, "supply_status"),
            await queue(
                bench,
                "supply_limits_lower",
                limits={"CH2": {"volts": 5}},
                reason="a test",
            ),
            await queue(bench, "supply_output_off", channels=["CH2"]),
            await queue(
                bench, "supply_configure", channels={"CH3": {"enabled": False}}
            ),
        ]
        stop = await queue(bench, "supply_output_off", channels=["CH1"])
        done.set()
        result = await stop
        afg_done.set()
        for call in older:
            assert not (await call).is_error, text(await call)
    assert not sim.live()
    assert [g["id"] for g in bench.app.arming.snapshot()] == [g["id"] for g in grants]
    assert still_allowed(result) == [
        "supply can be turned on again: this session has a grant for it. "
        + "bench_safe ends every grant."
    ]


@each_class
async def test_a_stop_tries_once_more_when_the_link_comes_back(bench, name):
    await turn_on_at_the_panel(bench, name)
    worker, sim = bench.app.workers[name], bench.sims[name]
    sim.gone = True
    assert (await bench.call(f"{name}_status")).is_error
    opener, tries = worker._open_transport, []

    def open_transport():
        tries.append(name)
        if len(tries) == 1:  # its cable goes back in just after this try
            sim.gone = False
            raise DeviceGone("not there yet")
        return opener()

    worker._open_transport = open_transport
    assert on(bench, name)
    if name == "supply":
        sim.panel_enable("CH2", True)  # the second try covers every output
    asked = {"channels": ["CH1"]} if name == "supply" else {}
    result = await bench.call(STOPS[name], **asked)
    assert outputs(result) == {"off"} and not on(bench, name)
    assert len(tries) == 2 and "started again on a new connection" in text(result)
    assert "Every grant for it has ended" in text(result)
    if name == "load":  # its serial link doesn't show a cable that was out
        return
    # Plugged back in before the stop, which then gets there at its first try.
    sim.gone = True
    sim.gone = False
    result = await bench.call(STOPS[name], **asked)
    assert outputs(result) == {"off"} and len(tries) == 3
    assert "on a new connection, so every grant for it has ended" in text(result)


@pytest.mark.parametrize(
    ("last", "covers_all"), [(None, False), ("SYSTEM:REMOTE", True), (OFF_CH1, True)]
)
async def test_a_stop_of_one_output_that_loses_its_link_covers_them_all(
    bench, last, covers_all
):
    """The link goes after ``last``, the stop's latest command by then, and is back at
    once, so the worker opens it again within the call. If nothing of the stop had
    gone out, the cable may have been out long before, and it stays as asked."""
    sim = bench.sims["supply"]
    sim.panel_enable("CH2", True)
    await turn_on_at_the_panel(bench, "supply")
    assert sim.live() == {"CH1", "CH2"}
    transport = bench.app.workers["supply"]._transport
    send = transport.send

    def replug():
        sim.gone = True
        sim.gone = False

    def sending(message, deadline):
        send(message, deadline)
        if message.strip() == last:
            replug()

    transport.send = sending  # the next connection's is its own
    if last is None:
        replug()
    result = await bench.call("supply_output_off", channels=["CH1"])
    assert not result.is_error, text(result)
    assert sim.live() == (set() if covers_all else {"CH2"})
    said = text(result) + str(result.structured_content["notes"])
    assert ("covered every output, not only CH1" in said) is covers_all, said
    assert "Every grant for it has ended" in said or not covers_all
    assert ("CH2 is still on" in said) is not covers_all, said


async def test_a_stop_goes_on_if_its_caller_leaves(bench):
    await turn_on_at_the_panel(bench, "supply")
    async with busy(bench, "supply") as done:
        stop = await queue(bench, "supply_output_off")
        stop.cancel()
        # Time for the server to hear of it, before the worker gets to the stop.
        with anyio.move_on_after(0.5):
            while bench.app.calls:
                await anyio.sleep(0.01)
        done.set()
    await settle(bench.app)
    assert not on(bench, "supply")


@pytest.mark.parametrize(
    ("channels", "stopped"),
    [
        ([], {"CH1", "CH2"}),
        ("CH1", {"CH1"}),
        (["ch1", "CH1 "], {"CH1"}),
        (["CH1", "CH9"], {"CH1"}),
        (["v1+v2"], {"CH1", "CH2"}),
        (["CH9"], set()),
    ],
)
async def test_a_stop_is_never_refused_for_its_shape(bench, channels, stopped):
    sim = bench.sims["supply"]
    sim.panel_enable("CH1", True)
    sim.panel_enable("CH2", True)
    sim.panel_press_output()
    mark = len(sim.received)
    result = await bench.call("supply_output_off", channels=channels)
    assert sim.live() == {"CH1", "CH2"} - stopped
    assert result.is_error is not bool(stopped)
    known = "CH1, CH2, CH3, V1+V2 and I1+I2"
    assert (f"has only {known}" in text(result)) == ("CH9" in channels) or not stopped
    if not stopped:
        assert sim.received[mark:] == []
        assert f"supply has no output CH9. It has only {known}" in text(result)
        assert "Try bench_safe" in text(result)


@pytest.mark.parametrize("why", ["invalid arguments", "unreachable"])
@each_class
async def test_a_failed_stop_names_bench_safe_then_the_panel(bench, name, why):
    asked = {"channels": [1]} if why == "invalid arguments" else {}
    if why == "unreachable":
        await bench.lose(name)
    result = await bench.call(STOPS[name], **asked)
    assert result.is_error and (why in text(result)) == bool(asked)
    panel = bench.app.drivers[name].panel_stop() or "stop at the panel."
    said = (
        "Try bench_safe to stop all switchable outputs. Check that they read off. If"
        f" it can't confirm off: {panel}"
    )
    assert text(result).count(said) == 1
    assert ("Trigger Out" in text(result)) == (name == "afg")


BASIS = {"afg": {"amplitude": 0.2}, "load": {"mode": "cc"}}


async def turn_on_call(b, name):
    """The turn-on that the preview proposes, with a 60 s timer."""
    way, asked = "output_on", {}
    if name == "load":
        way = "input_on"
        asked = {"mode": "cc", "setpoint": 0.1, "max_volts": 5, "max_amps": 1}
    assert not (await b.call(f"{name}_configure", **BASIS[name])).is_error
    proposed = await b.call(f"{name}_preview_{way}", timer_s=60, **asked)
    assert not proposed.structured_content["blocked"], text(proposed)
    return f"{name}_{way}", proposed.structured_content["arguments"]


FREQUENCY, VOLTS = "SOURce1:FREQuency 5000", "SOURce1:VOLTage 0.21"
DIRECT = {"instrument": "afg", "command": FREQUENCY}
BOTH = {"frequency": 5000.0, "amplitude": 0.21}
MODE = {"mode": "cv", "setpoint": 5}


@pytest.mark.parametrize(
    ("name", "tool", "arguments", "sent_first", "refused"),
    [
        ("afg", "afg_configure", BOTH, [FREQUENCY], VOLTS),
        ("afg", "command_set", DIRECT, [], FREQUENCY),
        ("afg", "afg_output_on", None, [], "OUTPut1 ON"),
        ("load", "load_configure", MODE, ["FUNC VOLT"], "VOLT 5"),
    ],
    ids=["configure", "direct", "turn_on", "load"],
)
async def test_a_running_call_gives_way_to_the_timers_turn_off(
    bench, name, tool, arguments, sent_first, refused
):
    """It makes no call stale: a write that waits behind its turn-off still runs."""
    turn_on, proposed = await turn_on_call(bench, name)
    assert not (await bench.call(turn_on, **proposed)).is_error
    due = bench.clock.now + 60  # or up to 2 s sooner
    assert not (await bench.call("bench_release", instruments=[name])).is_error
    bench.press_on(name)  # off at the panel, so its timer still stands
    assert not on(bench, name)
    if arguments is None:
        _, arguments = await turn_on_call(bench, name)
    worker, sent = bench.app.workers[name], []
    transport = worker._transport
    send = transport.send

    def sending(message, deadline):
        sent.append(message)
        if message in sent_first:
            send(message, deadline)
        if message in sent_first or (not sent_first and len(sent) == 1):
            bench.clock.sleep(6)
            until = time.monotonic() + WAIT_S
            while worker.state.queued < 2 and time.monotonic() < until:
                time.sleep(0.001)
        if message not in sent_first:
            send(message, deadline)

    transport.send = sending
    bench.clock.now = due - 6
    call = bench.client.call_tool
    running = asyncio.create_task(call(tool, arguments))
    await wait_for(lambda: sent)
    behind = asyncio.create_task(call(f"{name}_configure", BASIS[name]))
    said = text(await running)
    assert not (await behind).is_error, text(await behind)
    assert f"a turn-off was waiting (service timer), so {refused} wasn't sent" in said
    assert all(said.count(first) == 1 for first in sent_first)  # named once
    assert refused not in sent and OFF[name] in sent and not on(bench, name)
    if tool == "afg_output_on":  # nothing of it went out after its commit
        assert bench.app.journal.operations()[-1]["status"] == "failed"
    transport.send = send
    again = await bench.call(tool, **arguments)
    assert not again.is_error, text(again)


@pytest.mark.parametrize(
    ("last", "said"),
    [
        ("SYSTEM:REMOTE", None),
        ("CURRENT 0.3", "Sent before that: VOLTAGE 4, CURRENT 0.3"),
        ("CURRENT 0.05", "Sent before that: 5 settings"),
    ],
)
async def test_a_call_that_a_stop_cuts_short_says_what_it_had_sent(bench, last, said):
    worker = bench.app.workers["supply"]
    transport = worker._transport
    send = transport.send

    def sending(message, deadline):
        if message == last:
            worker.begin_safe()
        return send(message, deadline)

    transport.send = sending
    settings = {
        "CH1": {"volts": 4.0, "amps": 0.3, "enabled": True},
        "CH2": {"volts": 3.0, "amps": 0.05, "enabled": True},
    }
    refused = text(await bench.call("supply_configure", channels=settings))
    assert "a stop ran after this call was made, so " in refused
    assert (said in refused.splitlines()) if said else ("Sent before" not in refused)
