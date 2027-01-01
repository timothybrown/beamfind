"""The newest results that Beamfind keeps, and when one still counts (``kept.py``)."""

from types import SimpleNamespace

import pytest

from beamfind.app import App
from beamfind.config import load_bench
from beamfind.instruments.base import ToolResult
from beamfind.kept import Kept
from beamfind.sim.tek_mso2000 import SimMSO2000
from beamfind.sim.vxi11 import SimAnswerer, SimGateway
from beamfind.transports.base import AmbiguousIO
from beamfind.workers import Priority
from tests.conftest import FakeClock, every_family
from tests.instruments import test_hp3456a as hp3456a
from tests.instruments import test_hp3488a as hp3488a
from tests.instruments import test_hp5335a as hp5335a
from tests.instruments import test_tek_2400 as tek_2400
from tests.test_benchfile import write_bench
from tests.test_server import (
    connected,
    new_session,
    running,
    settle,
    sim_on,
    text,
)
from tests.test_workers import (
    READER,
    SAFE,
    make_bench,
    send_volts,
    wait_for,
)

__all__ = ["make_bench"]
pytestmark = pytest.mark.anyio


def read(ctx) -> ToolResult:
    """What a status does: ask, and replace what was last read of the outputs."""
    ctx.query("source.voltage")
    ctx.unit.snapshot = {"channels": {"CH1": {"live": "on"}}}
    return ToolResult()


class Book:
    """A worker's results, offered to ``Kept`` as a tool's handler does."""

    def __init__(self, bench):
        self.bench, self.kept = bench, Kept()

    async def read(self, fn=read):
        result = await self.bench.run(fn, writes=False, authority=READER)
        self.offer(result)
        return result

    def offer(self, result):
        self.kept.offer("supply", "status", result, reads=True)

    @property
    def current(self):
        return self.kept.current("supply", self.bench.worker.state).get("status")


async def test_a_reading_from_before_a_stop_is_not_current(make_bench):
    """Also one that only arrives after it."""
    book = Book(bench := make_bench())
    result = await bench.run(read, writes=False, authority=READER)
    await bench.run(send_volts(0), authority=SAFE, priority=Priority.SAFE)
    book.offer(result)
    assert book.current is None
    assert await book.read() is book.current


@pytest.mark.parametrize("by", ["a call", "a put-back", "a hand-back", "set-up"])
async def test_a_value_goes_as_a_setting_is_sent_but_not_as_the_panel_goes_back(
    make_bench, by
):
    book = Book(bench := make_bench())
    kept = await book.read()
    worker, hooks = bench.worker, bench.driver.hooks
    if by == "a call":
        hold = bench.transport.hold("VOLTAGE 1")
        bench.start(send_volts(1))
    elif by == "a put-back":
        hold = bench.transport.hold("VOLTAGE 1")
        hooks["put_back"] = send_volts(1)
        worker._queue_own(worker._put_back_item())
    elif by == "set-up":  # as after bench_reclaim, where a supply installs its caps
        hold = bench.transport.hold("VOLTAGE 1")
        hooks["on_connect"] = send_volts(1)
        worker._on_connect_done = False
        bench.start(read, writes=False, authority=READER)
    else:
        hold = bench.transport.hold("SYSTEM:LOCAL")
        worker._record_remote("held")
        worker.request_hand_back()
    await wait_for(hold.reached)
    assert book.current is (kept if by == "a hand-back" else None)
    hooks.pop("put_back", None)
    hold.release.set()


def look(ctx) -> None:
    """A direct question, or a preview that keeps the snapshot, whatever it found."""
    ctx.query("source.voltage")


@pytest.mark.parametrize("newer", [read, look])
async def test_a_later_call_on_an_instrument_with_outputs_puts_a_value_out(
    make_bench, newer
):
    book = Book(bench := make_bench())
    assert await book.read() is book.current
    await bench.run(newer, writes=False, authority=READER)
    assert book.current is None


@pytest.mark.parametrize("fault", ["power cycle", "lost reply"])
async def test_a_result_whose_call_met_a_fault_is_not_kept(make_bench, fault):
    book = Book(bench := make_bench())
    # The first reading on a connection is kept, though its own call opened it.
    assert await book.read() is book.current

    def faulty(ctx):
        result = read(ctx)
        if fault == "power cycle":
            ctx.identity_stale("it was switched off and on")
        else:
            bench.transport.fail_next("VOLTAGE?", AmbiguousIO("read", "", "no reply"))
            with pytest.raises(AmbiguousIO):
                ctx.query("source.voltage")
        return result

    await book.read(faulty)
    assert book.current is None
    assert await book.read() is book.current


async def test_an_older_reading_never_replaces_a_newer_one(make_bench):
    book = Book(bench := make_bench())

    def ask(ctx):  # a meter's: it has no outputs to read again
        ctx.query("source.voltage")
        return ToolResult()

    first = await bench.run(ask, writes=False, authority=READER)
    second = await book.read(ask)
    book.offer(first)
    assert book.current is second


@pytest.fixture
async def rack(tmp_path):
    """The service with an instrument of every class, and a call of a tool."""
    clock, session = FakeClock(), new_session()
    time = {"clock": clock.monotonic, "sleep": clock.sleep}
    behind, sims = {}, {}
    for name, its in {"dvm": hp3456a, "counter": hp5335a, "switch": hp3488a}.items():
        behind |= load_bench(write_bench(tmp_path, its.ENTRY)).units
        sims[name] = its.sim_adapter(its.LINK, its.SERIAL, **time)
    crt = behind["dvm"].model_copy(
        update={"name": "crt", "driver": "tek_2400", "link": "gpib0,4", "wiring": {}}
    )
    scope = tek_2400.Sim2400(clock.monotonic)
    scope.signals["CH1"] = tek_2400.Signal(999e3, 0.2465, 0.0)
    says = {b"*IDN?\n": f"ACME,Adapter,{crt.gateway_serial},1.0\n".encode()}
    there = {"inst0": SimAnswerer(says), crt.link: scope}
    sims["crt"] = SimGateway(there, **time)
    config = every_family(tmp_path)
    supply = config.units["supply"]  # with a pair that may be used
    pair = {"V1+V2": dict.fromkeys(("volts", "amps"), 1) | {"volts": 10}}
    supply = supply.model_copy(update={"limits": supply.limits | pair})
    config = config.model_copy(update={"units": config.units | {"supply": supply}})
    # Those two take time over their answers.
    serial = config.units["scope"].instrument_serial
    sims["scope"] = SimMSO2000(serial=serial, clock=clock.monotonic)
    sims["supply"] = sim_on(clock)
    app = App(
        config.model_copy(update={"units": config.units | behind | {"crt": crt}}),
        simulate=True,
        sims=sims,
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)

        async def call(unit, tool, /, **arguments):
            result = await client.call_tool(f"{unit}_{tool}", arguments)
            assert not result.is_error, text(result)
            await settle(app)
            return result.structured_content

        def current(unit):
            return app.kept.current(unit, app.workers[unit].state)

        yield SimpleNamespace(
            app=app, call=call, current=current, clock=clock, client=client
        )


async def test_what_every_class_reads_is_kept(rack):
    """And a scope's picture, with the time it was taken."""
    for unit in rack.app.drivers:
        said = await rack.call(unit, "status")
        kept = rack.current(unit)
        assert kept.keys() == {"status"}, unit
        assert kept["status"].model_dump(mode="json") == said
        if unit == "scope":
            assert rack.app.kept.picture(unit) is None
            shot = await rack.call(unit, "screenshot")
            picture = rack.app.kept.picture(unit)
            assert picture.png.startswith(b"\x89PNG")
            assert picture.taken == shot["taken_wall"]


@pytest.mark.parametrize(
    ("unit", "arguments", "setting"),
    [
        ("meter", {"function": "dc_volts"}, "rate"),
        # These two send something after the reading as well.
        ("dvm", {"function": "dc_volts"}, "code.t1"),
        ("crt", {"what": "frequency"}, "measure.slowest"),
    ],
)
async def test_what_measure_read_is_current_until_the_next_setting(
    rack, unit, arguments, setting
):
    said = await rack.call(unit, "measure", **arguments)
    assert rack.current(unit)["measure"].model_dump(mode="json") == said
    values = {"rate": {"speed": "F"}, "measure.slowest": {"lowest": "HZ50"}}
    await rack.app.workers[unit].submit(
        lambda ctx: ctx.send(setting, values.get(setting)),
        label="a setting",
        authority=READER,
        writes=False,
        deadline_s=30,
    )
    assert rack.current(unit) == {}


PAIR = {"volts": 3.3, "amps": 0.5}
SET = {"volts_set": 3.3, "amps_set": 0.5}
LIVE = {"channel": "CH1", "expect_before": PAIR, "volts": 3.0}
ON = {"channels": ["CH1"], "timer_s": 600}
SIGNAL = {"frequency": 1000.0, "amplitude": 0.5, "offset": 0.1}
FASTER = {"channel": "CH1", "change": {"frequency": 2000.0}}
# Each call, what it takes (or its preview), and what the output is set to after it.
CHANGES = {
    "load": [
        ("configure", {"mode": "cc", "setpoint": 0.5}, {"set": 0.5}),
        ("input_on", {"setpoint": 1, "change_to": 1.5, "timer_s": 60}, {"set": 1.0}),
        ("configure", {"setpoint": 1.5}, {"set": 1.5}),
    ],
    "supply": [
        ("configure", {"channels": {"CH1": PAIR}}, SET),
        ("output_on", ON, SET),
        ("set_live", LIVE, SET | {"volts_set": 3.0}),
    ],
    "psu": [
        ("configure", {"channel": "CH1"} | PAIR, SET),
        ("output_on", ON, SET),
        ("set_live", LIVE, SET | {"volts_set": 3.0}),
    ],
    "afg": [
        (
            "configure",
            {"channel": "CH1", "shape": "dc", "offset": 0.2},
            {"offset": 0.2},
        ),
        ("configure", {"channel": "CH1", "shape": "sine"} | SIGNAL, SIGNAL),
        ("output_on", {"timer_s": 60}, SIGNAL),
        ("set_live", FASTER, SIGNAL | {"frequency": 2000.0}),
    ],
}


@pytest.mark.parametrize("unit", CHANGES)
async def test_what_a_change_set_is_kept_until_the_next_and_nothing_measured(
    rack, unit
):
    """The load's turn-on is under a grant."""
    call, output = rack.call, "INPUT" if unit == "load" else "CH1"
    rack.app.sims["load"].source_volts = 5.0
    if unit == "load":
        grant = {"INPUT": {"volts": 30, "amps": 2}}
        said = await call("load", "preview_input_on", grant=grant)
        about = {"notes": said["grant_notes"], "label": "steps", "minutes": 9}
        await call("bench", "arm", envelope={"load": grant}, **about)
    for tool, takes, wanted in CHANGES[unit]:
        if tool.endswith("_on") or (unit, tool) == ("afg", "set_live"):
            said = await call(unit, f"preview_{tool}", **takes)
            takes = said.get("arguments") or takes | {
                "expect": said["expect"],
                "notes": said["approval_notes"],
            }
        if tool == "input_on":
            takes = {"tool": "load_input_on", "arguments": takes}
            said = await call("bench", "armed_call", **takes)
        else:
            said = await call(unit, tool, **takes)
        assert "may_be_older" not in str(said)  # what only the page is told
        [result] = rack.current(unit).values()
        shown = [one for one in result.to_show() if one.name != "shape"]
        assert {one.name for one in shown} == wanted.keys()
        assert {one.name: one.value for one in shown if one.output == output} == wanted
    # The load is asked for its input before its panel goes back, and nothing is new.
    state = rack.app.workers[unit].state
    assert (state.remote == "held") is (unit in ("load", "supply"))
    await call("bench", "release", instruments=[unit])
    assert state.remote == "local" and [*rack.current(unit).values()] == [result]
    await call(unit, "input_off" if unit == "load" else "output_off")
    assert rack.current(unit) == {}


@pytest.mark.parametrize("found", ["local", "another input", "no answer"])
async def test_what_a_load_was_set_to_ends_if_its_hand_back_finds(rack, found):
    sim = rack.app.sims["load"]
    await rack.call("load", "configure", mode="cc", setpoint=0.5)
    assert rack.current("load")
    happens = {
        "local": sim.panel_shift_on_off,
        "another input": lambda: sim._input(True, sim.clock(), "a test"),
        "no answer": sim.lose_next_reply,
    }
    happens[found]()
    await rack.call("bench", "release", instruments=["load"])
    assert rack.current("load") == {}
