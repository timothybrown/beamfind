"""A recording and a picture through the door (``recording.py``)."""

import json
import threading

import anyio
import numpy as np
import pytest

from tests.door import test_door
from tests.test_capture_tools import save, save_digital

pytestmark = pytest.mark.anyio
door, rack = test_door.door, test_door.rack


def saved(rack, case):
    """A recording of each form that the door gives, and the channel to ask for."""
    store, clock = rack.app.capture_store, rack.clock
    if case == "changes":
        words = np.arange(5000) % 2 * 8 + 1  # D3 changes each time, D0 isn't asked for
        return save_digital((rack.app, clock, None), words), "digital"
    if case == "points":
        said = {"unit": "A", "inverted": True, "doubts": ["The scale is in doubt."]}
        codes = np.array([2, 127, 6], dtype=np.int8)  # the second is cut off
        return save(store, clock, codes, settings=said, label="reused"), "CH1"
    codes = np.zeros(5000, dtype=np.int8)
    codes[3333], codes[100:200] = 100, -127  # one spike, and nothing recorded
    codes[4001] = codes[-5:] = -127  # a gap inside a column, and the end
    return save(store, clock, codes, label="triggered"), "CH1"


async def asked(rack, door, case):
    """The question for a recording, the door's answer, and what Claude gets of it."""
    record, channel = saved(rack, case)
    ask = {"ask": "capture", "id": record.id, "channel": channel}
    answer = await door(ask)
    text = json.dumps(answer)
    for private in (str(rack.app.capture_store.root), record.session_public_id):
        assert private not in text
    window = {"capture_id": record.id, "channel": channel, "max_points": 2000}
    claude = await rack.call("capture", "window", start_s=-1e6, stop_s=1e6, **window)
    return record, ask, answer, claude


@pytest.mark.parametrize("case", ["points", "columns"])
async def test_a_recording_is_what_claude_gets_without_what_is_nobody_elses(
    rack, door, case
):
    record, ask, answer, claude = await asked(rack, door, case)
    assert (answer["instrument"], answer["taken_at"]) == ("scope", record.taken_wall)
    assert answer["may_be_older"] is (case == "points")
    assert answer["trigger"] == record.label
    between = list(record.bracket) if case == "columns" else None
    assert answer["triggered_between"] == between
    assert answer["recording_notes"] == [*record.warnings, *record.notes] != []
    outside = "Part of the window"
    assert answer["notes"] == [n for n in claude["notes"] if outside not in n] != []
    if case == "points":
        assert answer["unit"] == "A" and answer["values"][1] is None
        assert answer["values"] == claude["values"]
        assert answer["times_s"] == claude["times_s"]
        return
    buckets = claude["buckets"]
    assert answer["unit"] == "V" and len(answer["low"]) == 1000
    assert None in answer["low"] and max(v for v in answer["high"] if v) == 49.25
    for ours, its in (("low", "min"), ("high", "max")):
        assert answer[ours] == buckets[its]
        assert answer[f"{ours}_times_s"] == buckets[f"{its}_times_s"]
    gaps = [i for i, gap in enumerate(answer["gaps"]) if gap]
    assert gaps == [*range(20, 40), 800, 999] and answer["low"][800] is not None
    assert (answer["from_s"], answer["to_s"]) == (-0.5, 1249.25)
    part = await door(ask | {"start_s": 0.0, "stop_s": 9999})
    assert part["low_times_s"][0] == 0.0 and part["to_s"] == 1249.25


async def test_digital_lines_say_how_far_their_changes_go(rack, door):
    _, ask, answer, claude = await asked(rack, door, "changes")
    changes = claude["digital"]
    assert answer["lines"] == changes["lines"]
    assert answer["times_s"] == changes["time_s"] and len(answer["words"]) == 2001
    assert answer["words"] == [int(word, 16) for word in changes["word"]]
    assert answer["shown_to_s"] == answer["times_s"][-1] and answer["notes"] == []
    assert answer["cut"] is True
    few = await door(ask | {"start_s": 0, "stop_s": 0.95})
    assert few["shown_to_s"] == 0.95 and len(few["words"]) == 10
    assert few["cut"] is False
    between = await door(ask | {"start_s": 0.02, "stop_s": 0.05})
    assert (between["times_s"], between["words"]) == ([0.0], [0])
    assert (between["from_s"], between["to_s"]) == (0.02, 0.05)


async def test_what_is_not_there_is_refused_in_words_without_a_path(rack, door):
    store = rack.app.capture_store
    codes = np.zeros(3, dtype=np.int8)
    record = save_digital((rack.app, rack.clock, None), [8, 0, 8], analog=codes)
    broken = save(store, rack.clock, codes)
    (store.root / broken.id / "CH1.bin").write_bytes(b"other")
    capture = {"ask": "capture", "id": record.id, "channel": "CH1"}
    picture = {"ask": "picture", "instrument": "scope"}
    for line, words in (
        (capture | {"id": "c-20270101-000000-0000"}, "any more, or there never was"),
        (capture | {"id": "../../x"}, "any more, or there never was"),
        (capture | {"id": broken.id}, "can't be read"),
        (capture | {"channel": "CH3"}, "has no channel 'CH3'. It has CH1 and digital"),
        (capture | {"channel": "digital", "start_s": 9}, "goes from -0.2 s to 0 s"),
        (capture | {"start_s": 1, "stop_s": 0}, "stop_s must be at or after start_s"),
        (capture | {"start_s": 9}, "nothing there. It goes from -0.5 s to 0 s"),
        (capture | {"start_s": -0.4, "stop_s": -0.3}, "has nothing there"),
        (picture, "no picture of scope's screen since Beamfind started"),
        (picture | {"instrument": "scope2"}, "no instrument 'scope2'"),
    ):
        answer = await door(line)
        assert answer.keys() == {"door", "error"} and words in answer["error"], line
        assert str(store.root) not in answer["error"]


async def test_a_stalled_disk_holds_up_neither_a_look_nor_a_stop_nor_claude(
    rack, door, monkeypatch
):
    record, _ = saved(rack, "points")
    stalled, go_on, read = threading.Event(), threading.Event(), threading.Event()
    reader = rack.app.capture_store.reader

    def stall(capture_id):
        stalled.set()
        assert go_on.wait(10)
        read.set()
        return reader(capture_id)

    monkeypatch.setattr(rack.app.capture_store, "reader", stall)
    threads = anyio.to_thread.current_default_thread_limiter()
    monkeypatch.setattr(threads, "total_tokens", 1)
    ask = {"ask": "capture", "id": record.id, "channel": "CH1"}
    try:
        async with anyio.create_task_group() as asking:
            for _ in range(5):  # more than Claude's own readers
                asking.start_soon(door, ask)
            try:
                with anyio.fail_after(8):
                    while not stalled.is_set():
                        await anyio.sleep(0.01)
                    assert (await door({"ask": "view"}))["bench"]
                    assert (await door({"ask": "stop"}))["all_off"] is not None
                    assert (await rack.call("capture", "list"))["captures"]
                assert not read.is_set()
            finally:
                go_on.set()
    finally:
        go_on.set()
