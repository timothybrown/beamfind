"""The page with a real Beamfind behind it, whose one supply is simulated."""

import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[3]
BEAMFINDD = Path(os.environ.get("BEAMFINDD", ROOT / ".venv" / "bin" / "beamfindd"))


def until(what, seconds=30):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if (found := what()) is not None:
            return found
        time.sleep(0.1)
    raise AssertionError("it never came")


def test_the_page_shows_a_simulated_bench_and_stops_it(short_path):
    if not BEAMFINDD.exists():
        pytest.fail(f"no Beamfind at {BEAMFINDD}: run `uv sync` in the folder above")
    bench = (ROOT / "deploy" / "examples" / "supply.toml").read_text()
    (short_path / "bench.toml").write_text(f'state_dir = "{short_path}/state"\n{bench}')
    door, log = short_path / "door.sock", (short_path / "log").open("w")
    beamfind = [BEAMFINDD, "--simulate", "--config", short_path / "bench.toml"]
    beamfind += ["--socket", short_path / "mcp.sock", "--door", door, "--drain-s", "5"]
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    page = [sys.executable, "-m", "benchtop.web", "--door", door, "--port", str(port)]
    page += ["--config", short_path / "none.toml"]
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
        assert [cell["label"][:3] for cell in page["tiles"][0]["cells"]] == [
            "CH1",
            "CH2",
            "CH3",
        ]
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
