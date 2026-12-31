"""The demo, started as Claude Code starts it: demo/.mcp.json's own command."""

import fcntl
import json
import os
import shutil
import socket
import time

import anyio
import pytest
from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client

from beamfind import demo
from beamfind.registry import REQUIRES_USER_INTERACTION

from .conftest import ROOT
from .test_restart import MODERN, TEST_S, ok

FOLDER = ROOT / "demo"


def _tree(folder):
    return {p: p.stat().st_mtime_ns for p in folder.rglob("*")}


@pytest.mark.anyio
async def test_two_demos_beside_a_real_installation(tmp_path, short_socket_path):
    """Each demo is a bench of its own, leaves nothing behind and never touches the
    account's bench file, state folder or service."""
    [(name, entry)] = json.loads((FOLDER / ".mcp.json").read_text())[
        "mcpServers"
    ].items()
    assert name == "beamfind-demo"
    home, temporary = tmp_path / "home", short_socket_path.parent / "tmp"
    for folder in (home / ".config/beamfind", home / ".local/state/beamfind"):
        folder.mkdir(parents=True)
    (home / ".config/beamfind/bench.toml").write_text("not a demo's to read")
    temporary.mkdir()
    before = _tree(home)
    environment = os.environ | {
        "HOME": str(home),
        "TMPDIR": str(temporary),
        "BEAMFIND_SOCKET": str(short_socket_path),
        "UV_CACHE_DIR": str(tmp_path / "uv"),
    }
    server = StdioServerParameters(**entry, env=environment, cwd=FOLDER)

    def client():
        return Client(stdio_client(server), mode=MODERN)

    with socket.socket(socket.AF_UNIX) as real, anyio.fail_after(TEST_S):
        real.bind(str(short_socket_path))
        real.listen()
        real.setblocking(False)
        async with client() as one, client() as two:
            tools = {t.name: t.meta or {} for t in (await one.list_tools()).tools}
            assert tools["demosupply_output_on"][REQUIRES_USER_INTERACTION] is True
            expect = {"CH1": {"volts": 3.3, "amps": 0.5}}
            await ok(one, "demosupply_configure", {"channels": expect})
            preview = await ok(
                one,
                "demosupply_preview_output_on",
                {"channels": ["CH1"], "timer_s": 600},
            )
            turn_on = {
                "channels": preview["will_go_live"],
                "expect": preview["expect"],
                "timer_s": 600,
                "notes": preview["approval_notes"],
            }
            assert turn_on["channels"] == ["CH1", "CH2", "CH3"]
            on = await ok(one, "demosupply_output_on", turn_on)
            assert on["measured"]["CH1"]["amps"] == pytest.approx(0.33)
            read = await ok(one, "demometer_read", {})
            assert "3.3" in json.dumps(read)
            other = await ok(two, "demosupply_status", {})
            assert other["channels"]["CH1"]["live"] == "off"
        with pytest.raises(BlockingIOError):
            real.accept()
    assert _tree(home) == before
    assert list(temporary.glob(f"{demo.PREFIX}*")) == []


def test_a_new_demo_clears_only_what_a_crash_left(tmp_path):
    """A running demo's folder, one just made, a person's own and anything else stay."""
    crashed, running, new, person, other, link = (
        tmp_path / name
        for name in (*(demo.PREFIX + end for end in "abcd"), "other", demo.PREFIX + "e")
    )
    for folder in (crashed, running, new, person, other):
        (folder / "state").mkdir(parents=True)
        if folder != person:
            (folder / demo.MARKER).touch()
    link.symlink_to(other)
    past = time.time() - 60
    for folder in (crashed, running, person, other):
        os.utime(folder, (past, past))
    holder = os.open(running, os.O_RDONLY)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX)
        demo.clear_leftovers(tmp_path)
    finally:
        os.close(holder)
    assert set(tmp_path.iterdir()) == {running, new, person, other, link}
    assert (other / "state").is_dir()
    shutil.rmtree(running)
