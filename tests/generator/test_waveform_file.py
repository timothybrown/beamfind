"""Load one cycle from a file through the generator's waveform tool."""

import socket
import threading

import pytest

from beamfind.instruments.base import ToolError
from tests.generator.conformance import generator_rig
from tests.instruments.test_tek_afg import ADAPTER

pytestmark = pytest.mark.anyio


async def test_load_full_waveform(tmp_path):
    path = tmp_path / "cycle.txt"
    points = tuple(i % 16383 for i in range(131072))
    path.write_text("\n".join(map(str, points)))
    async with generator_rig(ADAPTER, tmp_path) as r:
        loaded = await r.tool("arb_load", file=str(path))
        assert loaded.points == len(points)
        assert r.sim.edit == points


async def test_utf8_bom_preserves_first_sample(tmp_path):
    path = tmp_path / "cycle.txt"
    path.write_text("100\n200\n300\n", encoding="utf-8-sig")
    async with generator_rig(ADAPTER, tmp_path) as r:
        loaded = await r.tool("arb_load", file=str(path))
        assert loaded.points == 3
        assert r.sim.edit == (100, 200, 300)


async def test_long_zero_padding_preserves_sample_values(tmp_path):
    path = tmp_path / "cycle.csv"
    zeros = "0" * 5000
    path.write_text(f"{zeros}7,{zeros},+{zeros}16382\n")
    async with generator_rig(ADAPTER, tmp_path) as r:
        await r.tool("arb_load", file=str(path))
        assert r.sim.edit == (7, 0, 16382)


async def test_load_header_blank_lines_and_mixed_separators(tmp_path):
    path = tmp_path / "cycle.csv"
    data = b" \t\r\nprivate,header\r\n 0\t, \t0007 \r\n\r\n35\t42  16382\r\n"
    path.write_bytes(data.ljust(4 * 1024**2))
    async with generator_rig(ADAPTER, tmp_path) as r:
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
    async with generator_rig(ADAPTER, tmp_path) as r:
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
    async with generator_rig(ADAPTER, tmp_path) as r:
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
    path.write_text(f"\nprivate,header\n8844\n\n9273,{bad}\n")
    async with generator_rig(ADAPTER, tmp_path) as r:
        with pytest.raises(ToolError) as error:
            await r.tool("arb_load", file=str(path))
        assert (
            str(error.value)
            == "Each point on line 5 must be a whole number from 0 to 16382."
        )
        assert not r.tap.received


async def test_first_line_with_any_number_is_data(tmp_path):
    path = tmp_path / "cycle.csv"
    path.write_text("\nprivate,4321\n8844,9273")
    async with generator_rig(ADAPTER, tmp_path) as r:
        with pytest.raises(ToolError) as error:
            await r.tool("arb_load", file=str(path))
        assert (
            str(error.value)
            == "Each point on line 2 must be a whole number from 0 to 16382."
        )
        assert not r.tap.received


@pytest.mark.parametrize(
    "data,reason",
    [
        (b"", "The file has 0 points. Give 2 to 131072 points."),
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
    ids=["empty", "short", "long", "oversize", "binary", "nul"],
)
async def test_file_limits_and_encoding(tmp_path, data, reason):
    path = tmp_path / "cycle.txt"
    path.write_bytes(data)
    async with generator_rig(ADAPTER, tmp_path) as r:
        with pytest.raises(ToolError) as error:
            await r.tool("arb_load", file=str(path))
        assert str(error.value) == reason
        assert not r.tap.received


async def test_choose_one_source_and_use_an_absolute_path(tmp_path):
    async with generator_rig(ADAPTER, tmp_path) as r:
        for points in ([], [1, 2]):
            with pytest.raises(ToolError, match="Give either file or points"):
                await r.tool("arb_load", file=str(tmp_path / "missing"), points=points)
        with pytest.raises(ToolError, match="absolute path"):
            await r.tool("arb_load", file="cycle.csv")
        with pytest.raises(ToolError, match="Give 2 to 131072 waveform points"):
            await r.tool("arb_load")
        assert not r.tap.received


async def test_unreadable_file_names_host_and_explains_copy(tmp_path):
    async with generator_rig(ADAPTER, tmp_path) as r:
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
    path.write_text("8844 9273")
    loop_thread = threading.current_thread()
    original = open

    def denied(name, *args, **kwargs):
        if name == str(path):
            assert threading.current_thread() is not loop_thread
            raise PermissionError
        return original(name, *args, **kwargs)

    async with generator_rig(ADAPTER, tmp_path) as r:
        monkeypatch.setattr("builtins.open", denied)
        monkeypatch.setattr(socket, "gethostname", lambda: "example.invalid")
        with pytest.raises(ToolError) as error:
            await r.tool("arb_load", file=str(path))
        message = str(error.value)
        assert "example.invalid" in message and str(path) in message
        assert "copy the file" in message and "scp" in message
        assert not r.tap.received
