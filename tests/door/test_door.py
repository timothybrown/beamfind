"""The door (``door.py``) and what it shows (``view.py``), over its own socket, on a simulated
bench with an instrument of every class."""

import asyncio
import base64
import json
import os
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from beamfind import bench_tools, daemon
from beamfind.door import serve_door
from beamfind.generator.types import GeneratorStatus
from beamfind.instruments.base import SafeReport
from beamfind.meter.types import Reading, ReadResult
from beamfind.scope.analog import ReadingOut, Value
from beamfind.service_timer import TimerBook
from beamfind.view import timer_of
from beamfind.workers import Health, Ours
from tests import test_kept

pytestmark = pytest.mark.anyio
rack = test_kept.rack
SAMPLES = Path(__file__).parent / "samples"


@pytest.fixture
async def door(rack, short_socket_path):
    """One line through the door, and its answer."""
    path = short_socket_path.with_name("door.sock")
    listener = daemon.bind_socket(path)
    serving = asyncio.create_task(serve_door(listener, rack.app, rack.app.wall()))

    async def ask(line: dict) -> dict:
        async with asyncio.timeout(10):
            reader, writer = await asyncio.open_unix_connection(str(path), limit=2**20)
            writer.write(json.dumps(line).encode() + b"\n")
            answer = json.loads(await reader.readline())
            assert await reader.read() == b""  # and the connection closes
            writer.close()
        return answer

    yield ask
    serving.cancel()
    with pytest.raises(asyncio.CancelledError):
        await serving
    listener.close()


def one(view: dict, name: str) -> dict:
    return next(each for each in view["instruments"] if each["name"] == name)


async def supply_on(rack, output="CH1") -> None:
    await rack.call(
        "supply", "configure", channels={output: {"volts": 3.3, "amps": 0.5}}
    )
    shown = await rack.call(
        "supply", "preview_output_on", channels=[output], timer_s=600
    )
    approved = {name: shown[name] for name in ("expect", "timer_s")}
    notes = shown["approval_notes"]
    await rack.call("supply", "output_on", channels=[output], notes=notes, **approved)


async def read_all(rack) -> None:
    for unit in rack.app.drivers:
        await rack.call(unit, "status")


QUIET = {
    "was on": ("load", {"maybe_on": frozenset({"INPUT"})}, "unknown", []),
    "left on by the last run": ("load", {"left_on": {"INPUT": Ours(0)}}, "unknown", []),
    "not tried": ("load", {"health_since": None}, "unknown", []),
    "switched off": ("load", {}, "answering_off", ["load"]),
    "stopped while off": ("load", {}, "answering_off", ["load"]),
    "without outputs": ("meter", {}, "last_read_off", ["meter"]),
}


@pytest.mark.parametrize("case", QUIET)
async def test_an_output_that_cannot_be_read_is_never_given_as_off(
    rack, door, case, monkeypatch
):
    """Nor does the bench's one word say "off" then. One that's most likely just switched off
    doesn't make the bench unknown for good: it's named."""
    unit, how, word, named = QUIET[case]
    await read_all(rack)
    state = rack.app.workers[unit].state
    state.health, state.snapshot, state.maybe_on = Health.ABSENT, None, frozenset()
    for field, value in how.items():
        setattr(state, field, value)
    stops = ["INPUT"] if case == "stopped while off" else []  # Beamfind goes on with it
    with monkeypatch.context() as patched:
        patched.setattr(TimerBook, "stopping", lambda book: stops)
        view = await door({"ask": "view"})
    assert {o["state"] for o in one(view, unit)["outputs"]} <= {"unknown"}
    assert view["bench"]["word"] == word
    assert view["bench"]["not_reached"] == named


async def test_what_the_one_word_does_not_count_is_named(rack, door):
    """And it's never plain "off", nor is an output, even while a session holds the panel:
    somebody may have pressed its Local key."""
    await read_all(rack)
    await supply_on(rack)
    bench = (await door({"ask": "view"}))["bench"]
    assert (bench["word"], bench["on"]) == ("on", [["supply", "CH1"]])
    assert bench["unknown"] == []  # CH1 and CH2 aren't combined, so no pair is there
    await rack.call("supply", "output_off")
    assert rack.app.workers["supply"].state.remote == "held"
    view = await door({"ask": "view"})
    assert view["bench"]["word"] == "last_read_off"
    states = {o["state"] for unit in view["instruments"] for o in unit["outputs"]}
    assert states == {"last_read_off"}
    for answer in (view["bench"], await door({"ask": "stop"})):
        always = answer["cannot_switch"]
        assert ["afg", "TRIGGER_OUT"] in [entry[:2] for entry in always]
        assert ["scope", None] in [entry[:2] for entry in always]


async def test_a_reading_is_never_shown_as_newer_than_it_is(rack, door):
    clock = rack.clock
    before = clock.wall()
    await rack.call("supply", "status")
    await rack.call("meter", "read", mode="latest")
    after = clock.wall()
    clock.sleep(60)
    view = await door({"ask": "view"})
    volts = [r for r in one(view, "supply")["readings"] if r["name"] == "volts"]
    assert volts and all(r["read_at"] == before for r in volts)
    [shown] = one(view, "meter")["readings"]
    assert shown["read_at"] <= after
    assert not any(r["may_be_older"] for r in volts)
    await supply_on(rack)
    left = one(await door({"ask": "view"}), "supply")["readings"]
    assert {r["name"] for r in left} == {"volts_set", "amps_set"}  # nothing measured


@pytest.mark.parametrize(
    "case", ["its timer", "a restart since", "a pair", "a takeover"]
)
async def test_what_may_have_gone_off_or_changed_is_unknown_without_a_reading(
    rack, door, case, monkeypatch
):
    """The supply's own timer turns it off, and nobody tells Beamfind, also if it was turned
    on before a restart. Somebody with the panel back may set anything. bench_status says
    the same, and a restart asks nobody whether it may go off."""
    monkeypatch.setattr("time.time", rack.clock.wall)  # the drivers' own
    worker, output = rack.app.workers["supply"], "V1+V2" if case == "a pair" else "CH1"
    if case == "a pair":
        rack.app.sims["supply"].combine = "SERIES"
    await supply_on(rack, output)
    await rack.call("supply", "status")
    view = one(await door({"ask": "view"}), "supply")
    assert output in {r["output"] for r in view["readings"]}
    assert [o["timer"]["by"] for o in view["outputs"] if o["name"] == output] == [
        "instrument"
    ]
    if case == "a restart since":
        worker.state.turned_on_by = {}
    if case == "a takeover":
        rack.app.leases.take_back("supply", "a test")
    else:
        rack.clock.sleep(601)
    view = one(await door({"ask": "view"}), "supply")
    assert {o["name"]: o["state"] for o in view["outputs"]}[output] == "unknown"
    left = {o["name"] for o in view["outputs"] if o["state"] != "unknown"}
    assert {r["output"] for r in view["readings"]} <= left
    status = (await rack.client.call_tool("bench_status", {})).structured_content
    unit = next(unit for unit in status["units"] if unit["name"] == "supply")
    assert unit["outputs"][output] == "unknown"
    assert unit["snapshot"]["channels"][output]["live"] == "unknown"
    assert case == "a takeover" or unit["last_read"][output].startswith("on at ")
    answer = await daemon.idle_answer(rack.app, drain=False)
    assert ("whether it may go off" in str(answer)) is (case == "a takeover"), answer
    if case == "its timer":  # and somebody turns it on again at the panel
        await rack.call("bench", "release", instruments=["supply"])
        rack.app.sims["supply"].panel_press_output()
        await rack.call("supply", "status")
        bench = (await door({"ask": "view"}))["bench"]
        assert bench["on"] == [["supply", "CH1"]]


TIMES = (
    "last_answered",
    "time",
    "started",
    "version",
    "until",
    "at",
    "triggered_between",
)


def masked(value, key=""):
    """Without what differs from run to run: times, and the version."""
    if key in TIMES or key.endswith("_at"):
        return value is not None
    if isinstance(value, dict):
        return {k: masked(v, k) for k, v in value.items()}
    return [masked(v) for v in value] if isinstance(value, list) else value


async def test_the_samples_are_what_it_answers_and_have_no_serial_number(
    rack, door, monkeypatch
):
    """Other programs are tested with these. BEAMFIND_WRITE_SAMPLES=1 writes them anew."""
    monkeypatch.setattr("time.time", rack.clock.wall)  # the drivers' own
    await rack.call("afg", "status")
    await supply_on(rack)
    await read_all(rack)
    await rack.call("meter", "measure", function="dc_volts")
    await rack.call("dvm", "measure", function="dc_volts")
    await rack.call("scope", "screenshot")
    answers = {"view": await door({"ask": "view"}), "stop": await door({"ask": "stop"})}
    answers["refused"] = await door({"ask": "turn on"})
    answers["read_now"] = await door({"ask": "read_now"})
    await test_kept.settle(rack.app)
    answers["picture"] = await door({"ask": "picture", "instrument": "scope"})
    png = base64.b64decode(answers["picture"]["png"])
    assert png == rack.app.kept.picture("scope").png
    taken = await rack.call(
        "scope", "capture", channels=["CH1"], timeout_s=0, if_no_trigger="force"
    )
    ask = {"ask": "capture", "id": taken["capture_id"], "channel": "CH1"}
    answers["capture"] = await door(ask | {"start_s": 0, "stop_s": 2e-5})
    units = rack.app.config.units.values()
    numbers = ("instrument_serial", "usb_serial", "gateway_serial")
    serials = {getattr(unit, number) for unit in units for number in numbers} - {
        None,
        "",
    }
    for name, answer in answers.items():
        text = json.dumps(answer, indent=1)
        assert not [serial for serial in serials if serial in text], name
        if os.environ.get("BEAMFIND_WRITE_SAMPLES"):
            (SAMPLES / f"{name}.json").write_text(text + "\n")
        sample = json.loads((SAMPLES / f"{name}.json").read_text())
        assert masked(sample) == masked(answer), name


async def test_looking_sends_nothing_and_leaves_the_notes_for_claude(rack, door):
    await rack.call("supply", "status")
    notes = rack.app.workers["supply"].state.connection_notes
    notes.append("a note")

    def sent():
        return [
            r for r in rack.app.journal.recent_audit(1000) if r["type"] == "command"
        ]

    before = sent()
    await door({"ask": "view"})
    assert notes == ["a note"] and sent() == before


@pytest.mark.parametrize(
    "line",
    [
        {"beamfind_hello": {"session_token": "x", "label": "x"}},
        {"beamfind_control": {"op": "drain_if_idle"}},
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "x"}},
        {"ask": "stop", "tool": "supply_output_on"},
        {"ask": "capture", "id": "c-20270101-000000-0000"},
        {"ask": "picture", "instrument": "scope", "path": "/tmp/x"},
        ["view"],
    ],
)
async def test_the_door_refuses_everything_but_its_own_questions(rack, door, line):
    assert (await door(line)).keys() == {"door", "error"}
    assert not rack.app.draining


async def test_looking_never_waits_for_the_leases(rack, door):
    """Their lock is held while they're written to the disk. Without the takeover records
    no output is given as off."""
    await rack.call("afg", "status")
    done = threading.Event()

    def save():
        with rack.app.leases._lock:
            done.wait(5)

    saving = threading.Thread(target=save)
    saving.start()
    try:
        view = await door({"ask": "view"})
        assert saving.is_alive()
    finally:
        done.set()
        saving.join()
    assert view["holders_known"] is False
    assert one(view, "afg")["outputs"][0]["state"] != "off"


async def test_a_stop_through_the_door_is_every_sessions_stimulus(
    rack, door, monkeypatch
):
    """So an armed scope knows of it. One that the ending service didn't take is asked for
    again."""
    await supply_on(rack)
    answer = await door({"ask": "stop"})
    # The pairs aren't combined, so they're no outputs of their own.
    off = dict.fromkeys(("CH1", "CH2", "CH3"), "off")
    assert answer["instruments"]["supply"]["outputs"] == off
    assert (answer["all_off"], answer["again"]) == (True, False)
    _, sent = rack.app.stimulus_snapshot("any session", "scope", 0.0)
    assert [label for _, _, label in sent] == ["bench_safe"]  # the newest

    async def cut_off(app, name, authority):  # the drain's time ran out first
        return SafeReport(unit=name, outputs={"CH1": "unknown"})

    monkeypatch.setattr(bench_tools, "_turn_off", cut_off)
    for draining in (False, True):
        rack.app.draining = draining
        assert (await door({"ask": "stop"}))["again"] is draining
    rack.app.draining = False


def reading(**more) -> Reading:
    said = {"display": "primary", "function": "dc_volts", "unit": "V", "value": 0.0}
    said |= {
        "validity": "ok",
        "read_at": 1.0,
        "acquisition": "fresh",
        "sample_index": 1,
    }
    said |= {"may_be_arbitrarily_old": False} | more
    return Reading(**said)


def test_a_number_that_would_mislead_is_not_shown():
    """A meter's with REL on, a generator's amplitude in another unit than Vpp, a scope's raw
    answer, and a time at which another output's timer has long come first."""
    fields = dict.fromkeys(ReadResult.model_fields)
    for why, value in ((None, 0.0), ("REL is on", None)):
        given = fields | {"readings": [reading(not_the_input=why)], "notes": []}
        [shown] = ReadResult.model_construct(**given).to_show()
        assert shown.value == value and (shown.text is None) == (why is None)
    given = fields | {"readings": [reading(may_be_arbitrarily_old=True)], "notes": []}
    assert ReadResult.model_construct(**given).to_show()[0].may_be_older is True
    for unit, names in (("Vpp", ["amplitude"]), ("Vrms", []), (None, [])):
        channel = SimpleNamespace(settings={"amplitude": 1.0, "unit": unit})
        status = GeneratorStatus.model_construct(channels={"CH1": channel})
        assert [one.name for one in status.to_show()] == names
    value = Value(name="frequency", value=None, unit="Hz", problem="it read 'X1234567'")
    [shown] = ReadingOut(counter=value).to_show()
    assert shown.value is None and shown.text == "no reading"
    # A channel on one switch with another goes off with the first timer that's due.
    due = {"CH1": {"seconds_left": 60}, "CH2": {"seconds_left": 300}}
    for one_switch, left in ((False, 300), (True, 60)):
        book = SimpleNamespace(channels=[*due], one_switch=one_switch, view=due.get)
        assert timer_of(book, "CH2")["seconds_left"] == left
