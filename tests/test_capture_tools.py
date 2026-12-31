"""Read saved scope captures through the in-process MCP server."""

import builtins
import csv
import errno
import importlib
import json
import shutil
import sys
import threading
import time
from pathlib import Path

import anyio
import numpy as np
import pytest
from conftest import FakeClock
from mcp import Client
from test_bench_tools import turn_on_ch1
from test_server import (
    DRAIN_S,
    WAIT_S,
    connected,
    example,
    new_session,
    open_connection,
    running,
    settle,
    sim_on,
    text,
    wait_for,
)

from beamfind import stores
from beamfind.app import App, SessionInfo
from beamfind.config import BenchConfig
from beamfind.scope.captures import CaptureStore
from beamfind.server import build_server, current_session

pytestmark = pytest.mark.anyio


@pytest.fixture
async def bench(tmp_path):
    clock = FakeClock()
    app = App(
        BenchConfig(units={}, state_dir=tmp_path),
        wall=clock.wall,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    await app.start()
    token = current_session.set(SessionInfo("test-token", "test", "test", None))
    try:
        async with Client(build_server(app), mode="legacy") as client:
            yield app, clock, client
    finally:
        current_session.reset(token)
        assert await app.stop(10)


def save(
    store,
    clock,
    codes,
    channels=1,
    *,
    t0="-0.5",
    dt="0.25",
    preamble=None,
    digital=None,
    settings=None,
    label="forced",
):
    with store.stage() as stage:
        for i in range(1, channels + 1):
            stage.add_channel(
                f"CH{i}",
                codes.tobytes(),
                dtype="int8",
                preamble={
                    "XZERO": t0,
                    "XINCR": dt,
                    "YMULT": "0.5",
                    "YOFF": "2.0",
                    "YZERO": "0.25",
                }
                | (preamble or {}),
                points=len(codes),
                filter_hz=20e6,
                settings={"volts_per_div": 0.5, "sentinel_codes": [-127]}
                | (settings or {}),
            )
        if digital is not None:
            stage.add_digital(**digital)
        return stage.publish(
            unit="scope",
            model="MSO2024B",
            firmware="1.0",
            taken_wall=clock.wall(),
            session_public_id="session-a",
            label=label,
            bracket=(clock.wall() - 1, clock.wall()),
            stimulus=None,
            numacq=1,
            averages=None,
            settings={"acquisition": "sample"},
            warnings=["forced trigger"],
            notes=["test capture"],
        )


@pytest.mark.parametrize(
    "said,line,tail",
    [
        ({"unit": "A"}, " (in A)", ", in A"),
        ({"inverted": True}, " (inverted)", ", inverted"),
        (
            {"unit": "unknown", "inverted": True},
            " (in an unknown unit, inverted)",
            ", in an unknown unit, inverted",
        ),
        ({"inverted": False, "points": "screen"}, "", ""),
        ({"inverted": False, "points": "screen", "label": "reused"}, "", ""),
    ],
)
async def test_a_channel_that_isnt_plain_volts_says_so(bench, said, line, tail):
    """What a program takes for volts is volts, and nothing says raw of the screen."""
    app, clock, client = bench
    codes = np.array([0, 1, 2, 3, 4, 5, 6, 127], dtype=np.int8)  # the last is cut off
    label = said.get("label", "forced")
    record = save(app.capture_store, clock, codes, settings=said, label=label)
    unit, inverted = said.get("unit"), said.get("inverted", False)
    screen = "points" in said
    info, data = await read_capture(client, "capture_info", capture_id=record.id)
    assert text(info).endswith(f"  CH1{line}")
    channel = data["channels"]["CH1"]
    assert (channel.get("unit"), channel.get("inverted", False)) == (unit, inverted)
    args = {"capture_id": record.id, "channel": "CH1", "start_s": -1, "stop_s": 5}
    for most, mode in ((8, "screen" if screen else "raw"), (4, "buckets")):
        args["max_points"] = most
        out, data = await read_capture(client, "capture_window", **args)
        line = " ".join([f"  8 points ({mode}){tail}", *data["notes"]])
        assert text(out).endswith(line)
        assert data["clipped"] == 1 and "1 point was at the edge" in data["notes"][0]
        assert (data["mode"], data.get("unit")) == (mode, unit)
        assert ("volts" in data) is (unit is None)
        if mode != "buckets":
            assert data["values" if unit else "volts"][:3] == [-0.75, -0.25, 0.25]
        notes = " ".join(data["notes"])
        assert ("opposite sign" in notes) is inverted
        assert ("not its own samples" in notes) is screen
        for word in ("age and trigger", "older recording", "counted as clipped"):
            assert (word in notes) is (screen and label == "reused")


# A sentinel code, and the lowest and the highest code, where the scope's range ends.
@pytest.mark.parametrize("code,clipped", [(-127, 0), (-128, 1), (127, 1)])
async def test_window_raw_or_buckets_by_max_points(bench, code, clipped):
    app, clock, client = bench
    record = save(
        app.capture_store, clock, np.array([2, 4, code, 8, 10, 6, 0, 12], dtype=np.int8)
    )
    note = (
        "1 point was at the edge of the scope's range."
        " The signal may go further than these numbers."
    )
    empty = "The scope has nothing recorded for 1 of these points."
    notes = [note if clipped else empty]
    args = {"capture_id": record.id, "channel": "CH1", "start_s": -0.25, "stop_s": 1.0}
    raw = await client.call_tool("capture_window", args | {"max_points": 6})
    assert not raw.is_error, raw.content
    assert raw.structured_content["mode"] == "raw"
    assert raw.structured_content["times_s"] == [-0.25, 0.0, 0.25, 0.5, 0.75, 1.0]
    assert raw.structured_content["volts"] == [1.25, None, 3.25, 4.25, 2.25, -0.75]
    bucketed = await client.call_tool("capture_window", args | {"max_points": 4})
    assert not bucketed.is_error, bucketed.content
    assert bucketed.structured_content["mode"] == "buckets"
    buckets = bucketed.structured_content["buckets"]
    assert buckets["min"] == [1.25, -0.75]
    assert buckets["max"] == [3.25, 4.25]
    assert buckets["min_times_s"] == [-0.25, 1.0]
    assert buckets["max_times_s"] == [0.25, 0.5]
    for found in (raw, bucketed):
        assert found.structured_content.get("clipped", 0) == clipped
        assert ("clipped" in found.structured_content) is bool(clipped)
        assert found.structured_content["notes"] == notes
        assert all(note in text(found) for note in notes)
    # Only the points of the window count.
    after = await client.call_tool("capture_window", args | {"start_s": 0.25})
    assert "clipped" not in after.structured_content and not after.is_error
    for changes in ({"max_points": 2001}, {"start_s": 2.0}, {"channel": "CH9"}):
        error = await client.call_tool("capture_window", args | changes)
        assert error.is_error
        assert "internal error" not in error.content[0].text


async def test_window_includes_the_sample_at_trigger_zero(bench):
    app, clock, client = bench
    codes = np.array([2, 4, 6, 8], dtype=np.int8)
    record = save(app.capture_store, clock, codes, t0="-0.3", dt="0.1")
    args = {"capture_id": record.id, "channel": "CH1", "start_s": 0, "stop_s": 0}
    for bound in (0.0, 1e-9):
        result = await client.call_tool(
            "capture_window", args | {"start_s": bound, "stop_s": bound}
        )
        assert not result.is_error, text(result)
        assert result.structured_content["volts"] == [3.25]
        assert result.structured_content["times_s"] == [0.0]

    result = await client.call_tool(
        "capture_window", args | {"start_s": -0.3, "max_points": 2}
    )
    assert not result.is_error, text(result)
    assert result.structured_content["points"] == 4
    assert result.structured_content["buckets"]["max_times_s"] == [0.0]


async def test_returned_timestamp_selects_its_sample_as_both_endpoints(bench):
    app, clock, client = bench
    codes = np.array([2, 4, 6, 8], dtype=np.int8)
    record = save(app.capture_store, clock, codes, t0="50", dt="1.234567E-9")
    args = {"capture_id": record.id, "channel": "CH1"}
    whole = await client.call_tool(
        "capture_window", args | {"start_s": 49, "stop_s": 51}
    )
    assert not whole.is_error, text(whole)
    time_s = whole.structured_content["times_s"][1]
    one = await client.call_tool(
        "capture_window", args | {"start_s": time_s, "stop_s": time_s}
    )
    assert not one.is_error, text(one)
    assert one.structured_content["volts"] == [1.25]
    assert one.structured_content["times_s"] == [time_s]


@pytest.mark.parametrize(
    ("pair", "t0", "calibration"),
    [
        pytest.param(
            [-92, 121],
            "-0.005123456789",
            {"YMULT": "0.001234567891", "YOFF": "1.11223344", "YZERO": "0.027891234"},
            id="varied-calibration",
        ),
        pytest.param(
            [2, 3],
            "-0.00257123456789",
            {"YMULT": "0.0000625", "YOFF": "3.2345678", "YZERO": "0"},
            id="small-voltages",
        ),
    ],
)
async def test_default_window_on_full_length_channel_stays_under_30000_characters(
    bench, pair, t0, calibration
):
    app, clock, client = bench
    codes = np.tile(np.array(pair, dtype=np.int8), 625_000)
    record = save(
        app.capture_store,
        clock,
        codes,
        t0=t0,
        dt="4.123456789E-9",
        preamble=calibration,
    )
    args = {"capture_id": record.id, "channel": "CH1"}
    result = await client.call_tool(
        "capture_window", args | {"start_s": -1, "stop_s": 1}
    )
    assert not result.is_error, text(result)
    assert result.structured_content["mode"] == "buckets"
    assert result.structured_content["points"] == len(codes)
    size = len(result.model_dump_json())
    assert size < 30_000
    y_mult, y_off, y_zero = (
        float(calibration[key]) for key in ("YMULT", "YOFF", "YZERO")
    )
    expected_min = float(f"{(pair[0] - y_off) * y_mult + y_zero:.6g}")
    assert result.structured_content["buckets"]["min"][0] == expected_min
    time_s = result.structured_content["buckets"]["min_times_s"][1]
    raw = await client.call_tool(
        "capture_window", args | {"start_s": time_s, "stop_s": time_s}
    )
    assert not raw.is_error, text(raw)
    assert raw.structured_content["volts"] == [expected_min]
    assert raw.structured_content["times_s"] == [time_s]


async def test_app_start_keeps_expired_captures_and_leftovers(tmp_path):
    clock = FakeClock()
    root = tmp_path / "captures"
    store = CaptureStore(root, clock=clock.wall)
    expired = save(store, clock, np.array([2, 4], dtype=np.int8))
    # Past both the default age and the default budget. A sparse file keeps the
    # saved waveform readable.
    with (root / expired.id / "padding").open("wb") as file:
        file.truncate(2 * 1024**3 + 1)
    clock.sleep(8 * 86400)
    abandoned = root / ".staging" / "c-20261214-000000-abcd"
    abandoned.mkdir()
    (abandoned / "CH1.bin").write_bytes(b"\x01")
    retired = root / ".trash" / "interrupted"
    retired.mkdir(parents=True)
    (retired / "CH1.bin").write_bytes(b"\x01")

    app = App(
        BenchConfig(units={}, state_dir=tmp_path), wall=clock.wall, boot=time.monotonic
    )
    async with running(app):
        # Opening the store writes nothing: the first stage clears the stages
        # and the next prune the trash.
        assert abandoned.is_dir()
        assert retired.is_dir()
        # Give a prune running beside start-up, if there were one, time to act.
        await anyio.sleep(0.2)
        assert [record.id for record in app.capture_store.list()] == [expired.id]
    assert (root / expired.id).is_dir()
    assert abandoned.is_dir()
    assert retired.is_dir()


async def test_app_start_creates_no_capture_folder(tmp_path):
    app = App(
        BenchConfig(units={}, state_dir=tmp_path),
        wall=FakeClock().wall,
        boot=time.monotonic,
    )
    async with running(app):
        assert app.capture_store is not None
        assert app.capture_store.list() == []
    assert not (tmp_path / "captures").exists()


async def test_stalled_store_writes_do_not_hold_up_start_or_bench_safe(
    tmp_path, monkeypatch
):
    clock = FakeClock()
    sim = sim_on(clock)
    root = tmp_path / "captures"
    published = save(
        CaptureStore(root, clock=clock.wall), clock, np.array([2, 4], dtype=np.int8)
    )
    abandoned = root / ".staging" / "c-20261214-000000-abcd"
    abandoned.mkdir()
    (abandoned / "CH1.bin").write_bytes(b"\x01")
    retired = root / ".trash" / "interrupted"
    retired.mkdir(parents=True)
    (retired / "CH1.bin").write_bytes(b"\x01")

    # A disk that serves reads but stalls writes, under the capture folder only:
    # the journal and the leases share the module-level functions patched here.
    release = threading.Event()
    stalled = []

    def stalling(name, real, applies=lambda *args: True):
        def blocked(*args, **kwargs):
            if applies(*args):
                stalled.append(name)
                if not release.wait(2):
                    raise OSError(errno.EIO, f"stalled {name}")
            return real(*args, **kwargs)

        return blocked

    def under_root(path, *_):
        path = Path(path)
        return path == root or root in path.parents

    monkeypatch.setattr(
        Path, "mkdir", stalling("mkdir", Path.mkdir, applies=under_root)
    )
    monkeypatch.setattr(
        shutil, "rmtree", stalling("rmtree", shutil.rmtree, applies=under_root)
    )
    monkeypatch.setattr(
        stores, "_sync_directory", stalling("sync", stores._sync_directory)
    )
    app = App(
        example(tmp_path),
        simulate=True,
        sims={"supply": sim},
        monotonic=clock.monotonic,
        wall=clock.wall,
        sleep=clock.sleep,
    )
    session = new_session()
    try:
        with anyio.fail_after(1.5):
            await app.start()
        await open_connection(app, session)
        async with connected(app, "legacy", session) as client:
            await turn_on_ch1(client)
            assert sim.live() == {"CH1"}
            safe = await client.call_tool("bench_safe", {})
            assert not safe.is_error, text(safe)
            assert safe.structured_content["all_off"] is True
            assert not sim.live()
            listed = await client.call_tool("capture_list", {})
            assert not listed.is_error, text(listed)
            ids = [entry["id"] for entry in listed.structured_content["captures"]]
            assert ids == [published.id]
        assert stalled == []
        assert abandoned.is_dir()
        assert retired.is_dir()
    finally:
        release.set()
        with anyio.move_on_after(WAIT_S):
            await settle(app)
        await anyio.to_thread.run_sync(
            app.leases.connection_closed, session.token, session.connection_id
        )
        assert await app.stop(DRAIN_S)


async def test_capture_store_startup_failure_leaves_bench_safe_available(tmp_path):
    clock = FakeClock()
    sim = sim_on(clock)
    (tmp_path / "captures").touch()
    app = App(
        example(tmp_path),
        simulate=True,
        sims={"supply": sim},
        monotonic=clock.monotonic,
        wall=clock.wall,
        sleep=clock.sleep,
    )
    session = new_session()
    async with running(app, session), connected(app, "legacy", session) as client:
        status = await client.call_tool("bench_status", {})
        assert not status.is_error, text(status)
        notices = status.structured_content["notices"]
        assert any("couldn't open the capture store" in notice for notice in notices)
        listed = await client.call_tool("capture_list", {})
        assert listed.is_error
        assert "unavailable" in text(listed)

        await turn_on_ch1(client)
        assert sim.live() == {"CH1"}
        safe = await client.call_tool("bench_safe", {})
        assert not safe.is_error, text(safe)
        assert safe.structured_content["all_off"] is True
        assert not sim.live()


async def test_stalled_capture_read_does_not_delay_bench_safe(tmp_path, monkeypatch):
    clock = FakeClock()
    sim = sim_on(clock)
    app = App(
        example(tmp_path),
        simulate=True,
        sims={"supply": sim},
        monotonic=clock.monotonic,
        wall=clock.wall,
        sleep=clock.sleep,
    )
    session = new_session()
    capture_started = threading.Event()
    release_capture = threading.Event()
    safe_done = anyio.Event()

    def stalled_list():
        capture_started.set()
        assert release_capture.wait(5)
        return []

    async with running(app, session), connected(app, "legacy", session) as client:
        await turn_on_ch1(client)
        assert sim.live() == {"CH1"}
        monkeypatch.setattr(app.capture_store, "list", stalled_list)

        async def safe_call():
            safe = await client.call_tool("bench_safe", {})
            assert not safe.is_error, text(safe)
            assert safe.structured_content["all_off"] is True
            safe_done.set()

        limiter = anyio.to_thread.current_default_thread_limiter()
        original_tokens = limiter.total_tokens
        limiter.total_tokens = 1
        try:
            async with anyio.create_task_group() as group:
                group.start_soon(client.call_tool, "capture_list", {})
                try:
                    await wait_for(capture_started.is_set)
                    group.start_soon(safe_call)
                    await wait_for(lambda: not sim.live())
                    with anyio.move_on_after(0.5):
                        await safe_done.wait()
                    finished_while_stalled = safe_done.is_set()
                finally:
                    release_capture.set()
        finally:
            limiter.total_tokens = original_tokens
    assert finished_while_stalled, "bench_safe waited for the stalled capture read"


@pytest.mark.parametrize("damage", ["malformed JSON", "missing file", "invalid time"])
async def test_list_keeps_healthy_captures_when_one_manifest_is_unreadable(
    bench, caplog, damage
):
    app, clock, client = bench
    codes = np.array([2, 4], dtype=np.int8)
    good = save(app.capture_store, clock, codes)
    bad = save(app.capture_store, clock, codes)
    manifest = app.capture_store.root / bad.id / "manifest.json"
    if damage == "missing file":
        manifest.unlink()
    elif damage == "invalid time":
        fields = json.loads(manifest.read_text())
        manifest.write_text(json.dumps(fields | {"taken_wall": "invalid"}))
    else:
        manifest.write_text("{")

    result = await client.call_tool("capture_list", {})
    assert not result.is_error, text(result)
    assert [entry["id"] for entry in result.structured_content["captures"]] == [good.id]
    assert any(bad.id in entry.message for entry in caplog.records)

    args = {"capture_id": bad.id}
    for tool, extra in (
        ("capture_info", {}),
        ("capture_window", {"channel": "CH1", "start_s": -1, "stop_s": 1}),
    ):
        result = await client.call_tool(tool, args | extra)
        assert result.is_error
        assert f"cannot read the manifest for capture {bad.id}" in text(result)


@pytest.mark.parametrize("root_is_file", [False, True], ids=["missing", "unreadable"])
async def test_list_reports_unavailable_capture_root(bench, root_is_file):
    app, _, client = bench
    root = app.capture_store.root
    assert not root.exists()
    if root_is_file:
        root.touch()
    result = await client.call_tool("capture_list", {})
    if root_is_file:
        assert result.is_error
        assert "cannot list captures" in text(result)
    else:
        assert not result.is_error, text(result)
        assert result.structured_content["captures"] == []


async def test_four_channel_default_result_under_25000_tokens(bench):
    app, clock, client = bench
    codes = np.tile(np.array([2, 4, 2, 0], dtype=np.int8), 31_250)
    older = save(app.capture_store, clock, codes)
    clock.sleep(1)
    record = save(app.capture_store, clock, codes, channels=4)
    listed = await client.call_tool("capture_list", {})
    assert not listed.is_error, listed.content
    assert [entry["id"] for entry in listed.structured_content["captures"]] == [
        record.id,
        older.id,
    ]
    assert len(listed.content[0].text.splitlines()) == 2
    result = await client.call_tool("capture_info", {"capture_id": record.id})
    assert not result.is_error, result.content
    info = result.structured_content
    assert len(result.model_dump_json()) < 100_000
    assert info["notes"] == record.notes
    assert info["warnings"] == record.warnings
    assert info["bracket"] == list(record.bracket)
    assert info["settings"] == record.settings
    assert list(info["channels"]) == ["CH1", "CH2", "CH3", "CH4"]
    for channel in info["channels"].values():
        assert "codes" not in channel
        assert channel["summary"]["points"] == len(codes)
        assert channel["summary"]["min"] == -0.75
        assert "preview" not in channel
    asked = {"capture_id": record.id, "preview": True}
    result = await client.call_tool("capture_info", asked)
    for channel in result.structured_content["channels"].values():
        assert channel["preview"] == {"min": [-0.75] * 100, "max": [1.25] * 100}
    tools = {item.name: item for item in (await client.list_tools()).tools}
    for name in ("capture_list", "capture_info", "capture_window"):
        assert tools[name].annotations.read_only_hint is True
        assert not tools[name].meta


def test_numpy_not_imported_by_app(monkeypatch):
    # A fresh import of Beamfind in this process also catches a numpy import when
    # another test has already cached numpy. Restore the original package objects.
    original = {
        name: module
        for name, module in sys.modules.copy().items()
        if name == "beamfind" or name.startswith("beamfind.")
    }
    real_import = builtins.__import__

    def guard(name, *args, **kwargs):
        assert name.split(".", 1)[0] != "numpy", f"startup imported {name}"
        return real_import(name, *args, **kwargs)

    for name in original:
        del sys.modules[name]
    monkeypatch.setattr(builtins, "__import__", guard)
    try:
        importlib.import_module("beamfind.app")
    finally:
        for name in sys.modules.copy():
            if name == "beamfind" or name.startswith("beamfind."):
                del sys.modules[name]
        sys.modules.update(original)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("XINCR", "0.5\x85"),
        ("XZERO", "\xa00.5"),
        ("YMULT", "0.5\x85"),
        ("YOFF", "9.9100E+37"),
        ("YZERO", "1e-999"),
    ],
)
@pytest.mark.parametrize(
    ("name", "options"),
    [
        ("capture_info", {}),
        ("capture_window", {"channel": "CH1", "start_s": -1, "stop_s": 1}),
    ],
)
async def test_saved_tek_calibration_must_be_a_reading(
    bench, field, value, name, options
):
    app, clock, client = bench
    record = save(
        app.capture_store,
        clock,
        np.array([1, 2], dtype=np.int8),
        preamble={field: value},
    )
    result = await client.call_tool(name, {"capture_id": record.id, **options})
    assert result.is_error and "invalid calibration" in text(result)


def save_digital(bench, words, *, t0=-0.2, dt=0.1, analog=None, asked=("D15", "D3")):
    app, clock, _ = bench
    digital = {
        "data": np.asarray(words, dtype="<u2").tobytes(),
        "asked": asked,
        "on": [f"D{i}" for i in range(16)],
        "labels": {"D3": "data", "D15": "clock"},
        "thresholds_v": {"D0-D7": 1.4, "D8-D15": 2.0},
        "t0_s": t0,
        "dt_s": dt,
        "points": len(words),
        "record_length": len(words),
        "trigger": {"type": "edge", "source": "D15"},
        "raw": {"XZERO": str(t0), "XINCR": str(dt)},
    }
    return save(
        app.capture_store,
        clock,
        analog,
        channels=int(analog is not None),
        digital=digital,
    )


async def read_capture(client, tool, **args):
    result = await client.call_tool(tool, args)
    assert not result.is_error, text(result)
    return result, result.structured_content


async def test_mixed_capture_has_independent_records(bench):
    app, clock, client = bench
    codes = np.array([2, 4, 6], dtype=np.int8)
    pure = save(app.capture_store, clock, codes)
    record = save_digital(bench, [0x7008, 8, 0x8000, 0, 8], analog=codes)
    folder = app.capture_store.root / record.id
    listed, data = await read_capture(client, "capture_list")
    entry = next(c for c in data["captures"] if c["id"] == record.id)
    assert entry["channels"] == {"CH1": 3, "digital": 5}
    assert "digital (5 points)" in text(listed)

    _, analog = await read_capture(client, "capture_info", capture_id=pure.id)
    assert "digital" not in analog
    info, digital = await digital_info(client, record, folder, has_csv=True)
    assert info.structured_content["channels"] == analog["channels"]
    summary = digital["summary"]
    assert (summary["points"], summary["dt_s"], summary["rate_hz"]) == (5, 0.1, 10)
    assert [line["line"] for line in summary["lines"]] == ["D15", "D3"]
    assert summary["lines"][0]["first_edge"] == {"direction": "rising", "time_s": 0}
    assert summary["first_changes"][0] == {
        "index": 2,
        "time_s": 0,
        "word": "0x8000",
        "changed": "0x8008",
    }

    args = {"channel": "CH1", "start_s": -0.25, "stop_s": 0}
    for key in (pure.id, record.id):
        _, raw = await read_capture(client, "capture_window", capture_id=key, **args)
        assert raw == {
            "notes": [],
            "capture_id": key,
            "channel": "CH1",
            "points": 2,
            "mode": "raw",
            "times_s": [-0.25, 0.0],
            "volts": [1.25, 2.25],
            "buckets": None,
        }
    _, window = await digital_window(client, record, -0.25, 0)
    assert window_rows(window) == [
        (0, -0.2, "0x0008", "0x0000"),
        (2, 0, "0x8000", "0x8008"),
    ]
    assert window["change_count"] == 1


async def digital_info(client, record, folder, *, has_csv):
    info, data = await read_capture(client, "capture_info", capture_id=record.id)
    digital = data["digital"]
    manifest = json.loads((folder / "manifest.json").read_text())
    assert digital["record"] == manifest["digital"]
    changes = folder / "digital-changes.csv"
    assert digital["paths_on_beamfind"] == {
        "samples": str(folder / "digital.bin"),
        "changes": str(changes) if has_csv else None,
    }
    assert "Beamfind" in text(info) and "digital" in text(info)
    assert "volts" not in json.dumps(digital) and "preview" not in digital
    return info, digital


async def digital_window(client, record, start, stop, **options):
    result, data = await read_capture(
        client,
        "capture_window",
        capture_id=record.id,
        channel="digital",
        start_s=start,
        stop_s=stop,
        **options,
    )
    assert data["mode"] == "digital"
    assert not {"volts", "times_s", "buckets", "preview"} & data.keys()
    return result, data["digital"]


def window_rows(window):
    columns = (window["index"], window["time_s"], window["word"], window["changed"])
    return list(zip(*columns, strict=True))


async def test_digital_reads_verify_the_sample_checksum_even_with_a_change_list(bench):
    app, _, client = bench
    record = save_digital(bench, [0, 8])
    _, data = await read_capture(client, "capture_info", capture_id=record.id)
    assert data["digital"]["summary"]["first_changes"][0]["word"] == "0x0008"
    _, window = await digital_window(client, record, -1, 1)
    assert window["word"] == ["0x0000", "0x0008"]

    (app.capture_store.root / record.id / "digital.bin").write_bytes(bytes(4))
    for tool, extra in [
        ("capture_info", {}),
        ("capture_window", {"channel": "digital", "start_s": -1, "stop_s": 1}),
    ]:
        result = await client.call_tool(tool, {"capture_id": record.id, **extra})
        assert result.is_error and "SHA-256 mismatch" in text(result)


async def test_digital_reads_hold_the_record_off_the_event_loop(bench, monkeypatch):
    app, clock, client = bench
    store = app.capture_store
    record = save_digital(bench, [8])
    clock.sleep(8 * 86400)
    loop_thread = threading.current_thread()
    load = store.load
    reads = []

    def load_while_pruning(capture_id, channel):
        assert threading.current_thread() is not loop_thread
        assert store.prune() == []
        reads.append(channel)
        return load(capture_id, channel)

    monkeypatch.setattr(store, "load", load_while_pruning)
    await read_capture(client, "capture_info", capture_id=record.id)
    _, window = await digital_window(client, record, -1, 1)
    assert window["word"] == ["0x0008"]
    assert reads == ["digital", "digital"]
    assert store.prune() == [record.id]


async def test_analog_window_schema_keeps_null_defaults(bench):
    _, _, client = bench
    tools = {item.name: item for item in (await client.list_tools()).tools}
    fields = tools["capture_window"].output_schema["properties"]
    for field in ("times_s", "volts", "buckets"):
        assert fields[field]["default"] is None
    record = save_digital(bench, [0, 8])
    await digital_window(client, record, -0.2, -0.1)


@pytest.mark.parametrize(
    "line", [pytest.param("D3", id="saved"), pytest.param("D11", id="unsaved")]
)
async def test_digital_window_refuses_individual_lines(bench, line):
    _, _, client = bench
    record = save_digital(bench, [0xFFFF, 0])
    result = await client.call_tool(
        "capture_window",
        {"capture_id": record.id, "channel": line, "start_s": -1, "stop_s": 1},
    )
    assert result.is_error and 'channel="digital"' in text(result)
    if line == "D11":
        assert "D11 was not saved" in text(result)
        assert "D15, D3" in text(result)


# Expected rows for the two requested lines. A word held from before the
# window has the same index and value as the edge, with a zero change mask.
INITIAL = (0, -0.2, "0x0000", "0x0000")
RISE = (1, -0.1, "0x8008", "0x8008")
HELD_BOTH = (1, -0.1, "0x8008", "0x0000")
CLOCK_FALL = (2, 0.0, "0x0008", "0x8000")
HELD_DATA = (2, 0.0, "0x0008", "0x0000")
DATA_FALL = (4, 0.2, "0x0000", "0x0008")


@pytest.mark.parametrize(
    ("start", "stop", "points", "rows"),
    [
        pytest.param(
            -0.01, 0.1, 2, [HELD_BOTH, CLOCK_FALL], id="masked-held-word-then-edge"
        ),
        pytest.param(-0.09, -0.01, 0, [HELD_BOTH], id="between-samples"),
        pytest.param(0.01, 0.03, 0, [HELD_DATA], id="held-after-falling-edge"),
        pytest.param(0.01, 0.1, 1, [HELD_DATA], id="only-unrequested-line-moves"),
        pytest.param(-1, 0, 3, [INITIAL, RISE, CLOCK_FALL], id="starts-before-record"),
        pytest.param(0, 1, 3, [CLOCK_FALL, DATA_FALL], id="ends-after-record"),
        pytest.param(
            -1, 1, 5, [INITIAL, RISE, CLOCK_FALL, DATA_FALL], id="extends-both-ends"
        ),
        pytest.param(
            -0.2, 0.2, 5, [INITIAL, RISE, CLOCK_FALL, DATA_FALL], id="exact-record"
        ),
        pytest.param(-1, -0.21, 0, [], id="wholly-before"),
        pytest.param(0.21, 1, 0, [], id="wholly-after"),
        pytest.param(1e-9, 1e-9, 1, [CLOCK_FALL], id="trigger-tolerance"),
    ],
)
async def test_digital_window_contents(bench, start, stop, points, rows):
    _, _, client = bench
    record = save_digital(bench, [0, 0xFFFF, 0x1008, 0x0008, 0x1000])
    result, window = await digital_window(client, record, start, stop)
    assert window["lines"] == ["D15", "D3"]
    assert result.structured_content["points"] == points
    assert window_rows(window) == rows
    assert window["change_count"] == sum(row[3] != "0x0000" for row in rows)
    notes = result.structured_content["notes"]
    if start < -0.2 or stop > 0.2:
        assert "outside" in text(result)
        assert "-0.2 s to 0.2 s" in " ".join(notes)
    else:
        assert notes == []
    if not rows:
        assert "no word" in text(result)


@pytest.mark.parametrize(
    ("t0", "dt", "edge"),
    [
        pytest.param(-0.2, 0.1, None, id="listed-around-trigger"),
        pytest.param(50.0, 1.25e-9, None, id="listed-after-delay"),
        pytest.param(49.99999, 1.25e-9, 5, id="listed-start-computed-stop"),
        pytest.param(49.95, 1.25e-9, 3, id="computed-start-listed-stop"),
    ],
)
async def test_digital_window_matches_listed_edges(bench, t0, dt, edge):
    app, _, client = bench
    if edge is None:
        record = save_digital(bench, [0, 8, 0x8000, 0, 8], t0=t0, dt=dt)
    else:
        record = save_digital(bench, [0] * edge + [8, 0], t0=t0, dt=dt, asked=["D3"])
    with (app.capture_store.root / record.id / "digital-changes.csv").open() as file:
        rows = list(csv.DictReader(file))

    spans = [(1, 3), (1, 1), (3, 3), (2, 4)] if edge is None else [(1, 1)]
    for first, last in spans:
        start, stop = float(rows[first]["time_s"]), float(rows[last]["time_s"])
        if edge is not None:
            assert len(rows) == 3
            computed = t0 + edge * dt
            assert start != computed
            start, stop = sorted((start, computed))
        result, window = await digital_window(client, record, start, stop)
        expected = rows[first : last + 1]
        assert window["change_count"] == len(expected)
        assert window["index"] == [int(r["index"]) for r in expected]
        assert window["time_s"] == [float(r["time_s"]) for r in expected]
        assert window["word"] == [r["word"] for r in expected]
        assert window["changed"] == [r["changed"] for r in expected]
        if edge is not None:
            assert result.structured_content["points"] == 1
            assert window["index"] == [edge]
            assert window["word"] == window["changed"] == ["0x0008"]
    if t0 == 50.0:
        # Between the rounded list time and the true time of sample 1.
        _, before = await digital_window(client, record, t0, 50.00000000122)
        assert before["index"] == [0] and before["change_count"] == 0


@pytest.mark.parametrize(
    ("state", "start", "indices", "count"),
    [
        pytest.param("written", -0.2, [0, 1, 2], 4, id="csv-initial-word"),
        pytest.param("written", -0.1, [1, 2], 4, id="csv-initial-edge"),
        pytest.param("missing", -0.2, [0, 1, 2], 4, id="missing-csv-initial-word"),
        pytest.param("missing", -0.1, [1, 2], 4, id="missing-csv-initial-edge"),
        # Halfway to the next change, so the initial word costs an extra row.
        pytest.param(
            "too busy",
            -1.234557891225e-100,
            range(1_000_000, 1_000_558),
            249_999,
            id="busy-default-limit",
        ),
    ],
)
async def test_digital_window_change_limit(bench, state, start, indices, count):
    app, _, client = bench
    if state == "too busy":
        words = np.tile(np.array([0xFFFF, 0], dtype="<u2"), 625_000)
        record = save_digital(
            bench,
            words,
            t0=-1.23456789123e-100,
            dt=1e-111,
            asked=[f"D{i}" for i in range(16)],
        )
        stop, options = 0, {}
    else:
        # Unrequested activity in the omitted tail, then an edge past the stop.
        record = save_digital(bench, [0, 8, 0, 8, 0x108, 0, 8])
        stop, options = 0.3, {"max_points": 2}
    folder = app.capture_store.root / record.id
    csv_path = folder / "digital-changes.csv"
    if state == "missing":
        csv_path.unlink()
    if state != "written":
        assert not csv_path.exists()
        info, digital = await digital_info(client, record, folder, has_csv=False)
        assert state in text(info) and "digital.bin" in text(info)
        if state == "too busy":
            assert digital["record"]["changes"] == {
                "state": "too busy",
                "rows": 1_250_000,
            }

    result, window = await digital_window(client, record, start, stop, **options)
    path = csv_path if state == "written" else folder / "digital.bin"
    assert window["index"] == list(indices)
    assert window["change_count"] == count
    assert window["path_on_beamfind"] == str(path)
    assert "not shown" in text(result) and "Beamfind" in text(result)
    if state == "too busy":
        assert window["lines"] == [f"D{i}" for i in range(16)]
        assert window["changed"] == ["0x0000"] + ["0xffff"] * 557
        assert window["word"][:2] == ["0xffff", "0x0000"]
        assert len(result.model_dump_json()) < 30_000
