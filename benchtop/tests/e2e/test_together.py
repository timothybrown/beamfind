"""The page with a real Beamfind behind it, whose one supply is simulated."""

import asyncio
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest
from mcp import Client, StdioServerParameters

ROOT = Path(__file__).parents[3]
BEAMFINDD = Path(os.environ.get("BEAMFINDD", ROOT / ".venv" / "bin" / "beamfindd"))


def until(what, seconds=30):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if (found := what()) is not None:
            return found
        time.sleep(0.1)
    raise AssertionError("it never came")


async def call(command: list, tool: str, **arguments) -> str:
    """What a tool says to Claude Code, which starts its server like this."""
    there = {"XDG_RUNTIME_DIR": "/nowhere"}
    server = StdioServerParameters(
        command=str(command[0]), args=[*map(str, command[1:])], env=there
    )
    async with Client(server) as client:
        result = await client.call_tool(tool, arguments)
    assert not result.is_error, result.content
    return result.content[0].text


def test_the_page_shows_a_simulated_bench_and_stops_it(short_path):
    if not BEAMFINDD.exists():
        pytest.fail(f"no Beamfind at {BEAMFINDD}: run `uv sync` in the folder above")
    examples = ROOT / "deploy" / "examples"
    bench = "".join((examples / f"{n}.toml").read_text() for n in ("supply", "scope"))
    (short_path / "bench.toml").write_text(f'state_dir = "{short_path}/state"\n{bench}')
    door, log = short_path / "door.sock", (short_path / "log").open("w")
    beamfind = [BEAMFINDD, "--simulate", "--config", short_path / "bench.toml"]
    beamfind += ["--socket", short_path / "mcp.sock", "--door", door, "--drain-s", "5"]
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    page = [sys.executable, "-m", "benchtop.web", "--door", door, "--port", str(port)]
    page += ["--config", short_path / "none.toml", "--state", short_path / "sheets"]
    page += ["--socket", short_path / "board.sock"]
    running = [subprocess.Popen(c, stdout=log, stderr=log) for c in (beamfind, page)]
    address = f"http://127.0.0.1:{port}"

    def rows():
        try:
            with urllib.request.urlopen(f"{address}/events", timeout=5) as events:
                return json.loads(events.readline().removeprefix(b"data: "))
        except OSError:
            return None

    def once(headline):
        def look():
            page = rows()
            return page if page and headline in page["bar"]["headline"] else None

        return until(look)

    try:
        page = once("Nothing reads on")
        assert [cell["label"][:3] for cell in page["tiles"][-1]["cells"]] == [
            "CH1",
            "CH2",
            "CH3",
        ]
        python = BEAMFINDD.with_name("python")
        bridge = [
            python,
            "-I",
            "-m",
            "beamfind.bridge",
            "--socket",
            short_path / "mcp.sock",
        ]
        taken = {"channels": ["CH1"], "timeout_s": 0, "if_no_trigger": "force"}
        said = asyncio.run(call(bridge, "scope_capture", **taken))
        [capture] = {*re.findall(r"c-\d{8}-\d{6}-[0-9a-f]{4}", said)}
        tool = [
            Path(sys.executable).with_name("benchtop-mcp"),  # as it's installed
            "--socket",
            short_path / "board.sock",
        ]
        sheet = {
            "title": "A spike",
            "text": "",
            "capture": {"id": capture, "channels": ["CH1"]},
        }
        said = asyncio.run(call(tool, "board_show", **sheet))
        assert (
            said
            == f'On the whiteboard: "A spike". Nobody has the page open. It\'s at {address}/#board.'
        )
        [entry] = rows()["sheets"]
        with urllib.request.urlopen(
            f"{address}/board/{entry['id']}", timeout=5
        ) as answer:
            shown = json.loads(answer.read())
        assert shown["plots"][0]["lines"][0]["runs"] and shown["source"].startswith(
            "scope CH1, saved"
        )
        stop = urllib.request.Request(
            f"{address}/stop", method="POST", headers={"Origin": address}
        )
        assert urllib.request.urlopen(stop, timeout=5).status == 202
        assert "Not read off" not in " ".join(once("A stop was sent at")["bar"]["said"])
        running[0].send_signal(signal.SIGTERM)
        running[0].wait(20)
        assert once("A stop")["room"]["headline"] == "Unknown"
    finally:
        for process in running:
            process.kill()
            process.wait()
        log.close()
