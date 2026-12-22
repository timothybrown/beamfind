"""Load one cycle from a file through the generator's waveform tool."""

import os
import socket
import threading
from contextlib import asynccontextmanager

import anyio.to_thread
import pytest

from beamfind.instruments.base import ToolError
from tests.generator.conformance import generator_rig
from tests.instruments.test_tek_afg import ADAPTER

pytestmark = pytest.mark.anyio


@asynccontextmanager
async def waveform_rig(tmp_path):
    async with generator_rig(ADAPTER, tmp_path) as r:
        r.call.app.disk_read_limiter = anyio.CapacityLimiter(1)
        yield r


async def test_arb_load_describes_the_waveform_it_replaces(tmp_path):
    async with waveform_rig(tmp_path) as r:
        description = " ".join(r.tools["wave_arb_load"].description.split())
        opening = description.split(".", 1)[0] + "."
        assert len(opening) <= 100
        assert "Replace the waveform in the generator's editing area" in opening
        assert "points inline or use a file on the Beamfind host" in description
        assert "one sample code per line" in description
        assert "index or time column" in description
        assert "A header must contain a word. Numbers alone are data." in description
        assert "pandas labels an unnamed column 0" in description
        assert "name the column or pass header=False" in description
        assert (
            "turn off any channel that may play the waveform in the editing area"
            in description
        )


async def test_load_full_waveform(tmp_path):
    path = tmp_path / "cycle.txt"
    points = tuple(i % 16383 for i in range(131072))
    path.write_text("\n".join(map(str, points)))
    async with waveform_rig(tmp_path) as r:
        loaded = await r.tool("arb_load", file=str(path))
        assert loaded.points == len(points)
        assert r.sim.edit == points


@pytest.mark.parametrize(
    "prefix,expected",
    [
        ("private\n", "Line 1 was skipped as a header. 2 points loaded."),
        ("0\n", "Line 1 was read as a sample. 3 points loaded."),
        ("\nprivate\n", "Line 2 was skipped as a header. 2 points loaded."),
    ],
)
async def test_file_note_reports_header_and_count_only(tmp_path, prefix, expected):
    path = tmp_path / "cycle.csv"
    path.write_text(f"{prefix}8844\n9273\n")
    async with waveform_rig(tmp_path) as r:
        loaded = await r.tool("arb_load", file=str(path))
        assert expected in loaded.notes
        assert "private" not in str(loaded.notes)
        assert "8844" not in str(loaded.notes)
        assert "9273" not in str(loaded.notes)


async def test_inline_points_have_no_file_note(tmp_path):
    async with waveform_rig(tmp_path) as r:
        loaded = await r.tool("arb_load", points=[8844, 9273])
        assert not any(
            "Line 1" in note or "points loaded" in note for note in loaded.notes
        )


async def test_utf8_bom_preserves_first_sample(tmp_path):
    path = tmp_path / "cycle.txt"
    path.write_text("100\n200\n300\n", encoding="utf-8-sig")
    async with waveform_rig(tmp_path) as r:
        loaded = await r.tool("arb_load", file=str(path))
        assert loaded.points == 3
        assert r.sim.edit == (100, 200, 300)


async def test_long_zero_padding_preserves_sample_values(tmp_path):
    path = tmp_path / "cycle.csv"
    zeros = "0" * 5000
    path.write_text(f"{zeros}7\n{zeros}\n+{zeros}16382\n")
    async with waveform_rig(tmp_path) as r:
        await r.tool("arb_load", file=str(path))
        assert r.sim.edit == (7, 0, 16382)


async def test_load_header_blank_lines_and_mixed_separators(tmp_path):
    path = tmp_path / "cycle.csv"
    data = (
        b" \t\r\nprivate,header\r\n 0\t, 0\r\n 1\t, \t0007 \r\n\r\n"
        b"2\t35\r\n3  42\r\n4,16382\r\n"
    )
    path.write_bytes(data.ljust(4 * 1024**2))
    async with waveform_rig(tmp_path) as r:
        loaded = await r.tool("arb_load", file=str(path))
        assert r.sim.edit == (0, 7, 35, 42, 16382)
        assert "private" not in str(loaded)
        assert "private" not in repr(r.journal.recent_audit(100))

        await r.tool("configure", shape="edit")
        ADAPTER.turn_on(r.sim)
        before = r.writes
        with pytest.raises(ToolError, match="play.*edit"):
            await r.tool("arb_load", file=str(path))
        assert r.writes == before


@pytest.mark.parametrize(
    "row", ["0,,16382", "0, \t,16382", ",0,16382", "0,16382,", ","]
)
async def test_empty_csv_field_refuses_the_line(tmp_path, row):
    path = tmp_path / "cycle.csv"
    path.write_bytes(f"\r\n{row}\r\n8844,9273\r\n".encode())
    async with waveform_rig(tmp_path) as r:
        with pytest.raises(ToolError) as error:
            await r.tool("arb_load", file=str(path))
        assert str(error.value) == "A value is missing on line 2."
        assert not r.tap.received


@pytest.mark.parametrize(
    "separator", ["\v", "\f", "\r", "\x1c", "\u00a0", "\u2028", "\ufeff"]
)
async def test_invalid_separator_cannot_turn_data_into_a_header(tmp_path, separator):
    path = tmp_path / "cycle.txt"
    path.write_bytes(f"\n8844{separator}9273\n12 34\n".encode())
    async with waveform_rig(tmp_path) as r:
        with pytest.raises(ToolError) as error:
            await r.tool("arb_load", file=str(path))
        assert str(error.value) == "Line 2 contains an invalid separator."
        assert not r.tap.received


@pytest.mark.parametrize(
    "bad",
    ["private", "-57", "123.5", "16383", "1_000", "9" * 5000, "42 57"],
    ids=["word", "negative", "fraction", "high", "underscore", "long", "two-in-one"],
)
async def test_bad_point_names_only_the_line_and_rule(tmp_path, bad):
    path = tmp_path / "cycle.csv"
    path.write_text(f"\nprivate,header\n0,8844\n\n9273,{bad}\n")
    async with waveform_rig(tmp_path) as r:
        with pytest.raises(ToolError) as error:
            await r.tool("arb_load", file=str(path))
        assert (
            str(error.value)
            == "Each point on line 5 must be a whole number from 0 to 16382."
        )
        assert not r.tap.received


@pytest.mark.parametrize(
    "header", ["", "index,code\n", ",0\n", "private,4321\n", "0,private\n"]
)
async def test_index_and_header_are_not_samples(tmp_path, header):
    path = tmp_path / "cycle.csv"
    path.write_text(f"\n{header}0,8191\n1,8200\n2,8300\n")
    async with waveform_rig(tmp_path) as r:
        loaded = await r.tool("arb_load", file=str(path))
        assert loaded.points == 3
        assert r.sim.edit == (8191, 8200, 8300)


@pytest.mark.parametrize("header", ["", "time,value\n"])
async def test_decimal_times_are_not_samples(tmp_path, header):
    path = tmp_path / "cycle.csv"
    path.write_text(f"{header}-0.25,17\n1.5e-06,18\n+2E3,19\n")
    async with waveform_rig(tmp_path) as r:
        loaded = await r.tool("arb_load", file=str(path))
        assert loaded.points == 3
        assert r.sim.edit == (17, 18, 19)


async def test_one_column_ramp_keeps_every_sample(tmp_path):
    path = tmp_path / "cycle.txt"
    path.write_text("0\n1\n2\n3\n4\n")
    async with waveform_rig(tmp_path) as r:
        await r.tool("arb_load", file=str(path))
        assert r.sim.edit == (0, 1, 2, 3, 4)


@pytest.mark.parametrize(
    "data,reason",
    [
        (
            "0,1,2",
            "Line 1 has 3 fields. Give one column of sample codes, or an index or time column and then the codes.",
        ),
        (
            "time,value\n1 2\n3 4 5",
            "Line 3 has 3 fields. Give one column of sample codes, or an index or time column and then the codes.",
        ),
        ("17\n\n1,18", "Line 3 must have 1 field like the first data line."),
        ("0,17\n18", "Line 2 must have 2 fields like the first data line."),
        ("0,17\n,18", "A value is missing on line 2."),
        ("0,17\n1,", "A value is missing on line 2."),
        ("0,17\nprivate,4321", "The index or time on line 2 must be a number."),
        ("index,code\nNaN,17\n1,18", "The index or time on line 2 must be a number."),
        (
            "0,1.5\n1,17\n2,18",
            "Each point on line 1 must be a whole number from 0 to 16382.",
        ),
    ],
)
async def test_bad_waveform_columns_refuse_before_io(tmp_path, data, reason):
    path = tmp_path / "cycle.csv"
    path.write_text(data)
    async with waveform_rig(tmp_path) as r:
        with pytest.raises(ToolError) as error:
            await r.tool("arb_load", file=str(path))
        assert str(error.value) == reason
        assert not r.tap.received


@pytest.mark.parametrize(
    "data,reason",
    [
        (b"", "The file has 0 points. Give 2 to 131072 points."),
        (b"0,8191", "The file has 1 point through line 1. Give 2 to 131072 points."),
        (
            b"private\n\n8844",
            "The file has 1 point through line 3. Give 2 to 131072 points.",
        ),
        (
            b"8844\n" * 131074,
            "The file has 131074 points through line 131074. Give 2 to 131072 points.",
        ),
        (b"private\n" + b" " * (4 * 1024**2 - 7), "The file exceeds 4 MiB on line 2."),
        (b"private\r\n8844\r\n9273,\xff", "Line 3 must be UTF-8 text."),
        (b"private\x00\n8844,9273", "Line 1 must be UTF-8 text."),
    ],
    ids=["empty", "one-row", "short", "long", "oversize", "binary", "nul"],
)
async def test_file_limits_and_encoding(tmp_path, data, reason):
    path = tmp_path / "cycle.txt"
    path.write_bytes(data)
    async with waveform_rig(tmp_path) as r:
        with pytest.raises(ToolError) as error:
            await r.tool("arb_load", file=str(path))
        assert str(error.value) == reason
        assert not r.tap.received


async def test_choose_one_source_and_use_an_absolute_path(tmp_path):
    async with waveform_rig(tmp_path) as r:
        for points in ([], [1, 2]):
            with pytest.raises(ToolError, match="Give either file or points"):
                await r.tool("arb_load", file=str(tmp_path / "missing"), points=points)
        with pytest.raises(ToolError, match="absolute path"):
            await r.tool("arb_load", file="cycle.csv")
        with pytest.raises(ToolError, match="Give 2 to 131072 waveform points"):
            await r.tool("arb_load")
        assert not r.tap.received


async def test_unreadable_file_names_host_and_explains_copy(tmp_path):
    async with waveform_rig(tmp_path) as r:
        for path in (tmp_path / "missing.csv", tmp_path):
            with pytest.raises(ToolError) as error:
                await r.tool("arb_load", file=str(path))
            message = str(error.value)
            assert socket.gethostname() in message and str(path) in message
            assert "Claude Code" in message and "copy the file" in message
            assert "scp over the same ssh connection" in message
        assert not r.tap.received


async def test_permission_failure_off_the_event_loop(tmp_path, monkeypatch):
    path = tmp_path / "cycle.txt"
    path.write_text("8844\n9273")
    loop_thread = threading.current_thread()
    original = os.open

    def denied(name, *args, **kwargs):
        if name == str(path):
            assert threading.current_thread() is not loop_thread
            raise PermissionError
        return original(name, *args, **kwargs)

    async with waveform_rig(tmp_path) as r:
        monkeypatch.setattr(os, "open", denied)
        monkeypatch.setattr(socket, "gethostname", lambda: "example.invalid")
        with pytest.raises(ToolError) as error:
            await r.tool("arb_load", file=str(path))
        message = str(error.value)
        assert "example.invalid" in message and str(path) in message
        assert "copy the file" in message and "scp" in message
        assert not r.tap.received


async def test_waveform_read_uses_the_disk_limiter_and_allows_cancellation(
    tmp_path, monkeypatch
):
    path = tmp_path / "cycle.txt"
    path.write_text("8844\n9273")
    original = anyio.to_thread.run_sync
    reads = []

    async def observe(fn, *args, **kwargs):
        if args and args[0] == str(path):
            reads.append((kwargs.get("limiter"), kwargs.get("abandon_on_cancel")))
        return await original(fn, *args, **kwargs)

    async with waveform_rig(tmp_path) as r:
        monkeypatch.setattr(anyio.to_thread, "run_sync", observe)
        await r.tool("arb_load", file=str(path))
        assert reads == [(r.call.app.disk_read_limiter, True)]
        assert r.sim.edit == (8844, 9273)


@pytest.mark.parametrize("swap", [False, True])
async def test_fifo_is_refused_before_open_or_after_a_swap(tmp_path, monkeypatch, swap):
    path = tmp_path / "cycle.pipe"
    if swap:
        path.write_text("8844\n9273")
    else:
        os.mkfifo(path)
    original = os.open
    opened = []

    def checked(name, flags, *args, **kwargs):
        if name == str(path):
            assert swap, "a known FIFO must never be opened"
            assert flags & os.O_NONBLOCK
            assert flags & os.O_NOCTTY
            path.unlink()
            os.mkfifo(path)
            opened.append(name)
        return original(name, flags, *args, **kwargs)

    async with waveform_rig(tmp_path) as r:
        monkeypatch.setattr(os, "open", checked)
        with pytest.raises(ToolError) as error:
            await r.tool("arb_load", file=str(path))
        assert opened == ([str(path)] if swap else [])
        message = str(error.value)
        assert socket.gethostname() in message and str(path) in message
        assert "copy the file" in message and "scp" in message
        assert not r.tap.received
