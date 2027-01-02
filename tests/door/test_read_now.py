"""Read now: what a press at a page reads, and what it leaves alone (``read_now.py``)."""

import asyncio

import pytest

from beamfind.bench_tools import stop_everything
from beamfind.daemon import _unit_reasons
from beamfind.instruments.base import ToolError
from beamfind.read_now import ReadNow
from beamfind.sim import fluke45
from beamfind.workers import DOOR, LOOK, Health, InstrumentWorker
from tests.test_kept import rack
from tests.test_server import wait_for

__all__ = ["rack"]
pytestmark = pytest.mark.anyio


OUT_OF_RANGE = '-222, "Data out of range"'
# What each one's own list of errors has, and how Claude hears of it.
ERRORS = {
    "afg": ((-222, "Data out of range"), '-222,"Data out of range"'),
    "psu": (-222, "-222"),
    "supply": (OUT_OF_RANGE, OUT_OF_RANGE),
    "meter": (None, "showed a device-dependent error"),
    "load": (None, ""),
}


@pytest.mark.parametrize("unit", ERRORS)
async def test_what_is_meant_for_claude_waits_for_its_next_call(rack, unit):
    """The notes on a new connection, and what the instrument's own list has."""
    app, worker, sim = rack.app, rack.app.workers[unit], rack.app.sims[unit]
    await rack.call(unit, "status")
    worker.state.connection_notes.append("a note for Claude")
    error, heard = ERRORS[unit]
    if unit == "meter":
        sim.state.esr |= fluke45.DDE
    elif error:
        sim.errors.append(error)
    for _ in range(2):
        read = app.drivers[unit].watch_read(app)
        result = await worker.submit(
            read, label="read now", authority=LOOK, writes=False, deadline_s=60
        )
        assert result.to_show() and result._mark
    said = await rack.call(unit, "status")
    notes = " ".join([*said["notes"], *said.get("errors", ())])
    assert "a note for Claude" in notes and notes.count(heard) >= 1
    assert unit == "load" or notes.count(heard) == 1


@pytest.fixture
def press(rack, monkeypatch):
    """A press: why each isn't read, and which ones were sent anything, in turn."""
    reader, asked = ReadNow(rack.app), []
    submit = InstrumentWorker.submit

    async def watched(worker, fn, **how):
        if how["authority"] is LOOK:
            asked.append(worker.unit.name)
            for happens in press.then.pop(worker.unit.name, ()):
                happens()
        return await submit(worker, fn, **how)

    async def press(*, repeat=False) -> tuple[dict, list]:
        asked.clear()
        said = reader.ask(repeat=repeat)
        await asyncio.gather(*reader._tasks)
        return {name: its["why"] for name, its in said.items()}, [*asked]

    press.then, press.reader = {}, reader
    monkeypatch.setattr(InstrumentWorker, "submit", watched)
    return press


BUS = ["counter", "crt", "dvm", "switch"]


async def test_a_press_reads_what_is_free_and_a_repeat_disturbs_nobody(rack, press):
    never = {"crt": "never", "scope": "never", "switch": "never", "psu": "never"}
    why, asked = await press()
    assert {name: reason for name, reason in why.items() if reason} == never
    assert sorted(asked) == ["afg", "counter", "dvm", "load", "meter", "supply"]
    assert all("read_now" in rack.current(name) for name in asked)
    for name in ("counter", "dvm"):  # either may have kept it since long ago
        [shown] = rack.current(name)["read_now"].to_show()
        assert shown.may_be_older
    why, asked = await press(repeat=True)
    panel = dict.fromkeys(("load", "supply"), "takes_panel")
    bus = dict.fromkeys(("counter", "dvm"), "shares_bus")
    assert {n: reason for n, reason in why.items() if reason} == never | panel | bus
    assert sorted(asked) == ["afg", "meter"]


@pytest.mark.parametrize(
    ("case", "units", "reason"),
    [
        ("held", ["supply"], "in_use"),
        ("taken back", ["supply"], "panel"),
        ("set aside", ["load"], "fault"),
        ("a log", BUS, "bus"),
        ("a restart", ["meter", "dvm"], "in_use"),
        ("an output is on", ["counter", "dvm"], "bus"),
    ],
)
async def test_claude_and_the_user_come_first(rack, press, case, units, reason):
    """A session that logs a meter every second doesn't hold it. A counter without a signal
    would keep their bus for 15 s."""
    if case == "held":
        await rack.call("supply", "configure", channels={"CH1": {"volts": 1}})
    elif case == "a log":
        await rack.call("dvm", "read", mode="burst", count=150)  # takes a minute
        rack.clock.sleep(30)
    elif case == "an output is on":  # behind that adapter, and a stop may come
        rack.app.workers["switch"].state.maybe_on = frozenset({"CH1"})
    elif case == "a restart":
        rack.app.draining = True
    elif case == "taken back":
        rack.app.leases.take_back("supply", "a test")
    else:
        rack.app.workers["load"].state.health = Health.QUARANTINED
    for repeat in (False, True):
        why, asked = await press(repeat=repeat)
        assert {why[name] for name in units} == {reason}
        assert not {*units} & {*asked}
    rack.app.draining = False
    if case == "a log":
        rack.clock.sleep(31)
        assert "counter" in (await press())[1]


@pytest.mark.parametrize("comes", ["a stop", "a call"])
async def test_the_rest_of_the_bus_waits_if_something_comes_between(rack, press, comes):
    worker = rack.app.workers["switch"]
    between = {
        "a stop": rack.app.begin_safe,
        "a call": lambda: setattr(worker, "_called_at", rack.clock.monotonic()),
    }
    press.then["counter"] = [between[comes]]
    why, asked = await press()
    assert why["dvm"] is None and "counter" in asked and "dvm" not in asked
    # Nor does a second page begin another round on that bus.
    rack.clock.sleep(61)
    press.then["dvm"] = [lambda: press.reader.ask(repeat=False)]
    assert (await press())[1].count("counter") == 1


async def test_only_a_press_tries_what_was_off(rack, press):
    """And what its new connection has for Claude waits for Claude."""
    sim, state = rack.app.sims["load"], rack.app.workers["load"].state
    sim.switch_off()
    await press()
    why, asked = await press(repeat=True)
    assert why["load"] == "off" and "load" not in asked
    sim.switch_on()
    rack.clock.sleep(5)
    assert (await press(repeat=True))[0]["load"] == "off"
    press.then["load"] = [lambda: setattr(rack.app, "draining", True)]
    await press()  # a restart begins while it's asked who it is
    rack.app.draining = False
    assert state.health is Health.OK and not rack.current("load")
    await press()
    assert "read_now" in rack.current("load")


async def test_one_that_only_claude_reads_is_asked_who_it_is_and_no_more(rack, press):
    """A scope's panel stays locked, and what its connection needs waits for a call."""

    def sent():
        log = rack.app.journal.recent_audit(1000)
        return [r["command"] for r in log if r.get("unit") == "scope" and "reply" in r]

    sim, state = rack.app.sims["scope"], rack.app.workers["scope"].state
    sim.gone = True
    with pytest.raises(AssertionError):
        await rack.call("scope", "status")
    sim.gone, before = False, len(sent())
    await press()
    assert state.health is Health.OK and sent()[before:] == ["*IDN?"]


async def test_one_that_was_still_starting_up_is_asked_again(rack, press, monkeypatch):
    """On a bus, one that took a session's first question and said nothing isn't."""
    worker = rack.app.workers["switch"]
    its = rack.app.sims["switch"].devices[worker.unit.link]
    worker._close()
    worker.state.ever_identified = False  # off since Beamfind started
    worker._set_health(Health.ABSENT, "off")
    with monkeypatch.context() as silent:
        silent.setattr(its, "hear", lambda data, end: 0)
        silent.setattr(its, "say", lambda size, wait: None)
        await press()
    assert worker.state.health is Health.ABSENT
    await press()
    assert worker.state.health is Health.OK


async def test_a_stop_goes_before_the_next_question(rack, press):
    """And an error that was read by then still reaches Claude."""
    sim = rack.app.sims["supply"]
    sim.errors.append(OUT_OF_RANGE)
    sim.received.clear()
    held = sim.hold_next("INSTRUMENT:SELECT CH2")
    reading = asyncio.create_task(press())
    await wait_for(lambda: any("SELECT CH2" in line for line in sim.received))
    stop = asyncio.create_task(stop_everything(rack.app, DOOR))
    await wait_for(lambda: rack.app.workers["supply"].state.queued == 1)
    asked = len(sim.received)
    assert "running" not in str(
        _unit_reasons(rack.app, "supply", None)
    )  # for a restart
    held.set()
    assert (await stop).all_off
    await reading
    assert (await press(repeat=True))[0]["supply"] is None
    # Only the selection and the panel go back before it.
    assert sim.received[asked:].index("SYSTEM:REMOTE") == 3
    assert OUT_OF_RANGE in str((await rack.call("supply", "status"))["notes"])


async def test_a_repeat_says_which_reading_did_not_come(rack, press):
    def fails():
        raise ToolError("a test", unit="afg")

    rack.app.sims["dvm"].devices["gpib0,1"].panel(running=False)  # in Hold
    for setting in ({"trigger": 2}, {"function": "ohms"}):  # its display stays empty
        await rack.call("meter", "configure", **setting)
    await rack.call("bench", "release", instruments=["meter"])
    await press()  # one was waiting
    press.then["afg"] = [fails]
    await press()
    why, asked = await press(repeat=True)
    assert (why["dvm"], why["afg"]) == ("no_reading", "failed")
    assert why["meter"] == "no_reading" and not {"dvm", "afg", "meter"} & {*asked}
    await press()
    assert (await press(repeat=True))[0]["afg"] is None
