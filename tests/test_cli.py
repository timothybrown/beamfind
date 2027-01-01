"""The command-line tool, beamfind (Task 24): status, safe, log and restart, as the
owner runs them on the laptop.

- **The real service** answers where a test is about what it says: test_daemon's
  ``serving`` runs it in-process over the example bench, simulated on a fake clock,
  at ``short_socket_path``, and the CLI's ``main`` runs in a worker thread
  (``run_async``), so ``capsys`` sees what it prints. One test runs both as processes:
  ``beamfindd --simulate`` and ``python -m beamfind.cli``.
- **FakeService** stands in where a test is about what the CLI asks. It answers
  control requests as the daemon does (Task 22) and records each, with where
  ``current`` pointed when it came. ``reasons`` makes the bench busy, and
  ``answers`` gives busy reasons for the first idle checks, one each; ``silent``
  names operations it never answers, ``errors`` operations it refuses,
  ``silent_releases`` releases whose version it never reports, and
  ``drain_silently`` drains on drain_if_idle without answering. It refuses a hello
  (``refuse_hello``) as the connection layer does, or holds an MCP connection
  without answering (``hang``).
- **The laptop** (``Laptop``): ``HOME`` under ``tmp_path``, with releases,
  ``current`` and ``pending`` in ``~/.local/share/beamfind`` and the installed
  units in ``~/.config/systemd/user``, and a stub ``systemctl`` first on ``PATH``
  that logs each call and answers ``is-enabled`` and ``is-active`` as configured.
  Its restart records the release ``current`` names as the one running, which is
  what FakeService's ``version`` reports: as systemd starts the service from
  ``current``. Nothing reaches the real ``~/.config``, systemd or ``/run``.
- Waits for something that never comes are shortened through the CLI's builder's
  numbers.
"""

import fcntl
import json
import logging
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path

import anyio
import pytest
import test_daemon
import test_server as srv
from test_bench_tools import panel_on, quarantine
from test_daemon import (
    ARM,
    PROCESS_S,
    RESERVE,
    control,
    ready,
    serving,
    write_bench,
)
from test_daemon import client as mcp_client
from test_server import RESTARTING, settle

from beamfind import __version__, cli, connection
from beamfind.journal import public_id
from beamfind.workers import NEXT_STEPS, Health

pytestmark = pytest.mark.anyio

# Fixtures: test_server's fake clock, test_daemon's simulated bench and its daemon
# processes.
clock = srv.clock
bench_app = test_daemon.bench_app
daemons = test_daemon.daemons

ROOT = Path(__file__).resolve().parents[1]
CLI = [sys.executable, "-m", "beamfind.cli"]
WAIT_S = 10.0  # real seconds a test waits for the CLI or the fake service
QUICK_S = 0.3  # a shortened wait, for an answer that never comes
# The service's line for an instrument that can't be reached.
UNREACHED = "supply: couldn't be reached. Its outputs are unknown and may be on"
LEFT = "supply: CH1 is on and isn't Beamfind's. The restart leaves it as it is."
SERVICE_UNIT = (
    "[Service]\nExecStart=%h/.local/share/beamfind/current/.venv/bin/beamfindd\n"
)
SOCKET_UNIT = "[Socket]\nListenStream=%t/beamfind/mcp.sock\n"
NO_ANSWER_HINT = "outputs may be on: check the bench, then use --force"
REFUSAL = {
    "jsonrpc": "2.0",
    "id": None,
    "error": {"code": -32600, "message": "Invalid hello: its label must be ..."},
}

# The stub systemctl: it logs each call, answers is-enabled and is-active from its
# config, fails a verb as its config says (each listed exit code once, in order),
# and on a restart records the release current names as the one running.
STUB = """\
import json, os, sys
from pathlib import Path

stub = Path(os.environ["BEAMFIND_STUB_DIR"])
args = sys.argv[1:]
with open(stub / "systemctl.log", "a") as log:
    log.write(json.dumps(args) + "\\n")
config_path = stub / "config.json"
config = json.loads(config_path.read_text())
verb = args[1] if args[:1] == ["--user"] and len(args) > 1 else None
if verb == "is-enabled":
    state = config["is_enabled"]
    if state is None:
        print("Failed to connect to bus: No medium found", file=sys.stderr)
        sys.exit(1)
    print(state)
    sys.exit(0 if state == "enabled" else 1)
if verb == "is-active":
    active = config["active"]
    if active is None:
        print("Failed to connect to bus: No medium found", file=sys.stderr)
        sys.exit(1)
    states = [active.get(unit, "inactive") for unit in args[2:]]
    for state in states:
        print(state)
    sys.exit(0 if "active" in states else 3)
codes = config["exits"].get(verb, [])
code = codes.pop(0) if codes else 0
config_path.write_text(json.dumps(config))
if code:
    print(f"Job for beamfind.service failed ({verb})", file=sys.stderr)
    sys.exit(code)
if verb == "restart":
    current = Path(os.environ["HOME"]) / ".local/share/beamfind/current"
    try:
        running = (current / "RELEASE").read_text().strip()
    except OSError:
        running = "none"
    (stub / "running").write_text(running)
"""


# The laptop


class Laptop:
    """HOME, the deployment's folders and the stub systemctl (module docstring)."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.home = root / "home"
        self.share = self.home / ".local" / "share" / "beamfind"
        self.releases = self.share / "releases"
        self.units = self.home / ".config" / "systemd" / "user"
        self.stub = root / "stub"
        for folder in (self.releases, self.units, self.stub / "bin"):
            folder.mkdir(parents=True)
        (self.stub / "systemctl.py").write_text(STUB)
        wrapper = self.stub / "bin" / "systemctl"
        script = shlex.quote(str(self.stub / "systemctl.py"))
        wrapper.write_text(
            f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {script} "$@"\n'
        )
        wrapper.chmod(0o755)
        self.configure()
        (self.units / "beamfind.service").write_text(SERVICE_UNIT)
        (self.units / "beamfind.socket").write_text(SOCKET_UNIT)
        monkeypatch.setenv("HOME", str(self.home))
        monkeypatch.setenv(
            "PATH", f"{self.stub / 'bin'}{os.pathsep}{os.environ['PATH']}"
        )
        monkeypatch.setenv("BEAMFIND_STUB_DIR", str(self.stub))
        for name in ("BEAMFIND_SOCKET", "XDG_RUNTIME_DIR"):
            monkeypatch.delenv(name, raising=False)

    def configure(
        self,
        *,
        is_enabled: str | None = "enabled",
        exits: dict | None = None,
        active: dict | None = None,
        active_fails: bool = False,
    ) -> None:
        """The stub's answers: is-enabled's state (None: it can't tell); is-active's
        state for each unit (inactive unless named; ``active_fails``: it can't
        tell); and the exit codes each verb gives, once each, before it succeeds."""
        config = {
            "is_enabled": is_enabled,
            "exits": exits or {},
            "active": None if active_fails else (active or {}),
        }
        (self.stub / "config.json").write_text(json.dumps(config))

    def release(
        self,
        name: str,
        *,
        complete: bool = True,
        named: bool = True,
        service: str = SERVICE_UNIT,
        socket: str = SOCKET_UNIT,
    ) -> Path:
        """A built release, as Task 27 builds one: its RELEASE file names it, its
        COMPLETE file says it's whole, and it carries the unit files."""
        folder = self.releases / name
        units = folder / "deploy" / "systemd"
        units.mkdir(parents=True)
        (units / "beamfind.service").write_text(service)
        (units / "beamfind.socket").write_text(socket)
        if named:
            (folder / "RELEASE").write_text(f"{name}\n")
        if complete:
            (folder / "COMPLETE").touch()
        return folder

    def link(self, which: str, name: str) -> None:
        """Point ``current`` or ``pending`` at a release, relative, as install.sh's
        links are read."""
        (self.share / which).symlink_to(f"releases/{name}")

    def target(self, which: str) -> str | None:
        try:
            return os.readlink(self.share / which)
        except FileNotFoundError:
            return None

    def run_as(self, name: str) -> None:
        """The service now runs release ``name``."""
        (self.stub / "running").write_text(name)

    def running(self) -> str | None:
        try:
            return (self.stub / "running").read_text()
        except FileNotFoundError:
            return None

    def calls(self) -> list[list[str]]:
        """Every systemctl call, without its ``--user``."""
        log = self.stub / "systemctl.log"
        if not log.exists():
            return []
        calls = [json.loads(line) for line in log.read_text().splitlines()]
        assert all(call[:1] == ["--user"] for call in calls), calls
        return [call[1:] for call in calls]

    def installed(self, unit: str) -> str:
        return (self.units / unit).read_text()


@pytest.fixture
def laptop(tmp_path, monkeypatch) -> Laptop:
    return Laptop(tmp_path / "laptop", monkeypatch)


def promoting(
    laptop: Laptop, *, new_service: str = SERVICE_UNIT, new_socket: str = SOCKET_UNIT
) -> None:
    """Release ``old`` current and running, and ``new`` pending."""
    laptop.release("old")
    laptop.release("new", service=new_service, socket=new_socket)
    laptop.link("current", "old")
    laptop.link("pending", "new")
    laptop.run_as("old")


# The fake service


class FakeService:
    """A service that answers control requests (module docstring)."""

    def __init__(self, path: Path, laptop: Laptop | None = None) -> None:
        self.path = path
        self.laptop = laptop
        self.requests: list[dict] = []
        self.current_at: list[str | None] = []
        self.reasons: list[str] = []
        self.unreached: list[str] = []
        self.answers: list[list[str]] = []
        self.silent: set[str] = set()
        self.errors: set[str] = set()
        self.silent_releases: set[str] = set()
        self.drain_silently = False
        self.refuse_hello = False
        self.hang = False
        self.draining = False
        self._closed = threading.Event()
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._listener.bind(str(path))
        self._listener.listen(16)
        self._thread = threading.Thread(target=self._accept, daemon=True)
        self._thread.start()

    def ops(self) -> list[str]:
        return [request.get("op") for request in self.requests]

    def close(self) -> None:
        self._closed.set()
        # Closing a listening socket wakes a thread blocked in accept() on macOS
        # but not on Linux, where join() would wait out WAIT_S on every test.
        # Shutting it down first wakes accept() on both.
        try:
            self._listener.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._listener.close()
        self._thread.join(WAIT_S)
        self.path.unlink(missing_ok=True)

    def _accept(self) -> None:
        while True:
            try:
                conn, _ = self._listener.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(WAIT_S)
            try:
                line = conn.makefile("rb").readline()
            except OSError:
                return
            if not line:
                return
            message = json.loads(line)
            if connection.CONTROL_KEY not in message:  # a hello, then MCP
                if self.refuse_hello:
                    conn.sendall(json.dumps(REFUSAL).encode() + b"\n")
                elif self.hang:
                    self._closed.wait(WAIT_S)
                return
            request = message[connection.CONTROL_KEY]
            self.requests.append(request)
            self.current_at.append(
                None if self.laptop is None else self.laptop.target("current")
            )
            answer = self._answer(request)
            if answer is None:
                self._closed.wait(WAIT_S)  # never answers
                return
            with suppress(BrokenPipeError):  # the command had stopped waiting
                conn.sendall(json.dumps(answer).encode() + b"\n")

    def _answer(self, request: dict) -> dict | None:
        op = request.get("op")
        if op in self.silent:
            return None
        if op in self.errors:
            return {"error": "internal error (see the service log)"}
        if op in ("idle", "drain_if_idle"):
            reasons = self.answers.pop(0) if self.answers else self.reasons
            if reasons:
                return {"idle": False, "reasons": list(reasons)}
            if op == "drain_if_idle":
                self.draining = True
                if self.drain_silently:
                    return None
            if self.unreached:
                return {"idle": True, "unreached": self.unreached, "left": [LEFT]}
            return {"idle": True}
        if op == "undrain":
            if not self.draining:
                return {
                    "undrained": False,
                    "reason": "the service isn't draining for drain_if_idle",
                }
            self.draining = False
            return {"undrained": True}
        if op == "version":
            release = None if self.laptop is None else self.laptop.running()
            if release in self.silent_releases:
                return None
            return {"version": __version__, "release": release}
        return {"error": "unknown op"}


@pytest.fixture
def fake(short_socket_path, laptop) -> Iterator[FakeService]:
    service = FakeService(short_socket_path, laptop)
    try:
        yield service
    finally:
        service.close()


# Running the CLI


def run(capsys, *argv: str) -> tuple[int, str, str]:
    """``main(argv)``: its exit code, and what it printed to stdout and stderr."""
    code = cli.main(list(argv))
    out, err = capsys.readouterr()
    assert "Traceback" not in out + err
    return code, out, err


async def run_async(capsys, *argv: str) -> tuple[int, str, str]:
    """``run`` in a worker thread, so a service in this event loop can answer."""
    code = await anyio.to_thread.run_sync(cli.main, list(argv))
    out, err = capsys.readouterr()
    assert "Traceback" not in out + err
    return code, out, err


def restart(capsys, fake: FakeService, *options: str) -> tuple[int, str]:
    code, out, err = run(capsys, "restart", *options, "--socket", str(fake.path))
    return code, out + err


# The command line


def test_console_script_runs(tmp_path):
    """``uv run beamfind --help`` exits 0 and names every command."""
    run = subprocess.run(
        ["uv", "run", "--frozen", "beamfind", "--help"],
        check=False,
        capture_output=True,
        text=True,
        cwd=ROOT,
        timeout=PROCESS_S,
    )
    assert run.returncode == 0, run.stderr
    for command in ("status", "safe", "log", "restart", "demo"):
        assert command in run.stdout


def test_runs_as_a_module(tmp_path):
    run = subprocess.run(
        [*CLI, "restart", "--help"],
        check=False,
        capture_output=True,
        text=True,
        cwd=tmp_path,
        timeout=PROCESS_S,
    )
    assert run.returncode == 0, run.stderr
    assert "--force" in run.stdout


@pytest.mark.parametrize(
    "argv",
    [[], ["reboot"], ["log", "-n", "0"], ["log", "-n", "501"], ["log", "-n", "x"]],
)
def test_usage_errors_exit_2(capsys, argv):
    code, _, err = run(capsys, *argv)
    assert code == 2
    assert "usage" in err


def test_the_cli_label_is_one_the_service_takes():
    """The CLI's sessions are labelled "cli": a label the connection layer takes."""
    token = str(uuid.uuid4())
    line = json.dumps({connection.HELLO_KEY: cli.hello(token)}).encode()
    assert connection._opening(line) == connection._Hello(token, "cli")
    assert cli.LABEL == "cli"
    assert uuid.UUID(cli.new_token()).version == 4


def test_socket_resolution(laptop, short_socket_path, capsys, monkeypatch):
    """--socket wins over $BEAMFIND_SOCKET, which wins over
    $XDG_RUNTIME_DIR/beamfind/mcp.sock; with none of them, the service can't be
    asked: exit 4 (Task 28's hook branches on 3 and 4)."""
    laptop.release("r1")
    laptop.link("current", "r1")
    base = short_socket_path.parent
    (base / "beamfind").mkdir()
    by_option = FakeService(base / "option.sock", laptop)
    by_variable = FakeService(base / "variable.sock", laptop)
    by_runtime = FakeService(base / "beamfind" / "mcp.sock", laptop)
    try:
        monkeypatch.setenv("BEAMFIND_SOCKET", str(by_variable.path))
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(base))
        assert run(capsys, "status", "--idle", "--socket", str(by_option.path))[0] == 0
        assert run(capsys, "--socket", str(by_option.path), "status", "--idle")[0] == 0
        assert run(capsys, "status", "--idle")[0] == 0
        code, _, err = run(capsys, "safe", "--socket", str(base / "none.sock"))
        assert code == 4 and "none.sock" in err
        monkeypatch.delenv("BEAMFIND_SOCKET")
        assert run(capsys, "status", "--idle")[0] == 0
        asked = [len(s.requests) for s in (by_option, by_variable, by_runtime)]
        assert asked == [2, 1, 1]
        monkeypatch.delenv("XDG_RUNTIME_DIR")
        code, _, err = run(capsys, "status", "--idle")
        assert code == 4
        assert "BEAMFIND_SOCKET" in err and "XDG_RUNTIME_DIR" in err
    finally:
        for service in (by_option, by_variable, by_runtime):
            service.close()


# status --idle


def test_first_install_is_idle(laptop, fake, capsys):
    """No current link: nothing has ever run, so the bench is idle; nothing is
    asked."""
    laptop.release("r1")
    laptop.link("pending", "r1")
    code, out, _ = run(capsys, "status", "--idle", "--socket", str(fake.path))
    assert code == 0
    assert "first install" in out
    assert fake.requests == []
    assert laptop.calls() == []


@pytest.mark.parametrize("state", ["disabled", "not-found"])
def test_an_uncommissioned_bench_is_idle(laptop, fake, capsys, state):
    """beamfind.socket isn't enabled and neither it nor the service is active: not
    commissioned yet, and nothing runs, so idle without asking."""
    laptop.release("r1")
    laptop.link("current", "r1")
    laptop.configure(is_enabled=state, active={"beamfind.service": "failed"})
    code, out, _ = run(capsys, "status", "--idle", "--socket", str(fake.path))
    assert code == 0
    assert "not commissioned" in out
    assert fake.requests == []
    assert laptop.calls() == [
        ["is-enabled", "beamfind.socket"],
        ["is-active", "beamfind.socket", "beamfind.service"],
    ]


@pytest.mark.parametrize(
    "active",
    [
        {"beamfind.socket": "active"},
        {"beamfind.service": "active"},
        {"beamfind.service": "deactivating"},
        {"beamfind.service": "activating"},
        None,  # is-active can't tell
    ],
)
def test_a_service_that_may_run_is_asked_even_when_not_enabled(
    laptop, fake, capsys, active
):
    """Not enabled isn't "nothing runs": a socket or service started by hand, or
    stopping, or one systemctl can't report on, is asked as usual. An idle answer
    names each instrument that can't be reached."""
    laptop.release("r1")
    laptop.link("current", "r1")
    laptop.configure(is_enabled="disabled", active=active, active_fails=active is None)
    fake.unreached = [UNREACHED]
    code, out, _ = run(capsys, "status", "--idle", "--socket", str(fake.path))
    assert code == 0 and UNREACHED in out
    fake.reasons = ["supply: CH1 on"]
    code, out, _ = run(capsys, "status", "--idle", "--socket", str(fake.path))
    assert code == 3
    assert "supply: CH1 on" in out
    assert fake.requests == [{"op": "idle"}] * 2
    asked = [
        ["is-enabled", "beamfind.socket"],
        ["is-active", "beamfind.socket", "beamfind.service"],
    ]
    assert laptop.calls() == asked * 2


def test_idle_uses_the_non_draining_op(laptop, fake, capsys):
    """status --idle asks {"op": "idle"}, never drain_if_idle: calls go on. Idle names
    each instrument that can't be reached. Busy is exit 3, with the service's
    reasons."""
    laptop.release("r1")
    laptop.link("current", "r1")
    fake.unreached = [UNREACHED]
    code, out, err = run(capsys, "status", "--idle", "--socket", str(fake.path))
    assert code == 0
    assert "idle" in out and UNREACHED in out and LEFT in out
    fake.reasons = [
        "supply: CH1 on",
        "supply: a call by bridge (0123abcd4567) holds it",
    ]
    code, out, err = run(capsys, "status", "--idle", "--socket", str(fake.path))
    assert code == 3
    for reason in fake.reasons:
        assert reason in out + err
    assert fake.requests == [{"op": "idle"}, {"op": "idle"}]
    assert not fake.draining


@pytest.mark.parametrize(
    "failure",
    ["no socket", "never answers", "refuses", "unknown op", "systemctl can't tell"],
)
def test_failed_service_is_not_idle(
    laptop, short_socket_path, capsys, monkeypatch, failure
):
    """current exists and the socket is enabled (or systemctl can't say), but the
    service doesn't answer: exit 4, saying outputs may be on."""
    monkeypatch.setattr(cli, "ANSWER_S", QUICK_S)
    laptop.release("r1")
    laptop.link("current", "r1")
    service = None
    if failure == "systemctl can't tell":
        laptop.configure(is_enabled=None)
    elif failure != "no socket":
        service = FakeService(short_socket_path, laptop)
        if failure == "never answers":
            service.silent = {"idle"}
        elif failure == "refuses":
            service.errors = {"idle"}
        else:
            service._answer = lambda request: {"error": "unknown op"}
    try:
        start = time.monotonic()
        code, out, err = run(
            capsys, "status", "--idle", "--socket", str(short_socket_path)
        )
        took = time.monotonic() - start
    finally:
        if service is not None:
            service.close()
    assert code == 4
    assert NO_ANSWER_HINT in out + err
    assert took < WAIT_S


async def test_idle_exit_codes(bench_app, short_socket_path, laptop, capsys):
    """Against the service: 0 when idle; 3 with a lease held, printing the holder's
    label; and status --idle never drains."""
    laptop.release("r1")
    laptop.link("current", "r1")
    path = str(short_socket_path)
    async with serving(bench_app, short_socket_path):
        await settle(bench_app)
        code, out, err = await run_async(capsys, "status", "--idle", "--socket", path)
        assert code == 0, out + err
        async with mcp_client(short_socket_path, "the bridge") as c:
            reserved = await c.call_tool("bench_reserve", RESERVE)
            assert not reserved.is_error
            code, out, err = await run_async(
                capsys, "status", "--idle", "--socket", path
            )
        assert code == 3
        assert RESERVE["label"] in out + err
        assert not bench_app.draining


# status, safe and log against the service


async def test_status_prints_bench_status(bench_app, short_socket_path, capsys):
    path = str(short_socket_path)
    async with serving(bench_app, short_socket_path):
        await settle(bench_app)
        async with mcp_client(short_socket_path, "the bridge") as c:
            reserved = await c.call_tool("bench_reserve", RESERVE)
            assert not reserved.is_error
        code, out, err = await run_async(capsys, "status", "--socket", path)
        assert code == 0, err
        assert "supply" in out
        assert "health ok" in out
        names = "CH1, CH2, CH3, I1+I2, V1+V2"
        assert re.search(rf"outputs: {re.escape(names)} last read off at \d", out), out
        assert re.search(r"^  Answered \d+ s ago\.$", out, re.MULTILINE), out
        assert RESERVE["label"] in out and RESERVE["purpose"] in out
        code, out, err = await run_async(capsys, "status", "--json", "--socket", path)
        assert code == 0, err
    status = json.loads(out)
    [unit] = status["units"]
    assert unit["name"] == "supply"
    assert unit["outputs"] == dict.fromkeys(
        ("CH1", "CH2", "CH3", "V1+V2", "I1+I2"), "last_read_off"
    )
    assert [lease["label"] for lease in status["leases"]] == [RESERVE["label"]]


def test_status_says_a_live_channel_has_no_timer():
    """bench_status's no_timer, plainly."""
    unit = {
        "name": "supply",
        "driver": "keithley2230",
        "health": "ok",
        "connected": True,
        "outputs": {"CH1": "on", "CH2": "off", "CH3": "off"},
        "no_timer": ["CH1"],
        "observed_at": time.time(),
    }
    text = cli.render_status({"units": [unit]})
    assert "  CH1 on, no timer: it stays on until it is turned off" in text


def test_status_dates_an_operation_from_another_day():
    """Bench 2026-12-12: a 2026-12-11 operation read like today's, its time of day
    alone. One from another day shows its date; today's, its time alone."""
    now = time.time()
    earlier = now - 36 * 3600

    def operation(op_id: str, wall_time: float) -> dict:
        return {
            "op_id": op_id,
            "unit": "supply",
            "effect": "ENERGIZE",
            "route": "prompt",
            "label": "supply_output_on",
            "session_id": "s1",
            "channels": ["CH1"],
            "wall_time": wall_time,
            "status": "done",
        }

    status = {
        "units": [],
        "recent_operations": [operation("op-1", earlier), operation("op-2", now)],
    }
    lines = cli.render_status(status).splitlines()
    [old] = [line for line in lines if "op-1" in line]
    [new] = [line for line in lines if "op-2" in line]
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(earlier))
    assert old.strip().startswith(f"{stamp} supply_output_on"), old
    clock = time.strftime("%H:%M:%S", time.localtime(now))
    assert new.strip().startswith(f"{clock} supply_output_on"), new


async def test_status_while_draining_says_so(bench_app, short_socket_path, capsys):
    """A refusal is the service's answer, shown as it is: exit 4."""
    async with serving(bench_app, short_socket_path):
        await settle(bench_app)
        assert await control(short_socket_path, "drain_if_idle") == {"idle": True}
        code, _, err = await run_async(
            capsys, "status", "--socket", str(short_socket_path)
        )
    assert code == 4
    assert RESTARTING in err


@pytest.mark.parametrize(
    "condition", ["on", "draining", "quarantined", "absent", "lease", "grant"]
)
async def test_safe_prints_report(bench_app, short_socket_path, capsys, condition):
    """beamfind safe calls bench_safe and prints each instrument's report. bench_safe
    is never blocked: it runs while the service drains, on a quarantined instrument,
    past another session's lease and while another session holds a grant (which it
    ends). An absent instrument is reported unknown, never off (exit 1)."""
    app = bench_app
    sim = app.sims["supply"]
    if condition == "absent":
        sim.gone = True
    try:
        async with (
            serving(app, short_socket_path),
            mcp_client(short_socket_path, "the bridge") as c,
        ):
            await settle(app)
            if condition == "lease":
                assert not (await c.call_tool("bench_reserve", RESERVE)).is_error
            if condition == "grant":
                assert not (await c.call_tool("bench_arm", ARM)).is_error
                assert app.arming.snapshot()
            if condition == "draining":
                assert await control(short_socket_path, "drain_if_idle") == {
                    "idle": True
                }
            else:
                panel_on(sim, "CH1")
            if condition == "quarantined":
                await quarantine(app, c)
            code, out, err = await run_async(
                capsys, "safe", "--socket", str(short_socket_path)
            )
            if condition == "grant":
                assert app.arming.snapshot() == []
            if condition == "lease":
                [lease] = app.leases.snapshot()
                assert lease["label"] == RESERVE["label"]  # bench_safe leaves it
    finally:
        sim.gone = False
    assert "supply" in out
    if condition == "absent":
        assert code == 1
        for channel in ("CH1", "CH2", "CH3"):
            assert f"{channel} unknown" in out
        assert NEXT_STEPS[Health.ABSENT] in out
        assert "not every switchable output read off" in out + err
    else:
        assert code == 0, out + err
        for channel in ("CH1", "CH2", "CH3"):
            assert f"{channel} off" in out
        assert "every switchable output read off" in out
        assert sim.master is False and sim.live() == set()


def test_safe_with_no_outputs_reports_nothing_checked(monkeypatch, capsys):
    report = {"all_off": False, "units": {}, "notes": []}
    monkeypatch.setattr(cli, "_ask", lambda *args, **kwargs: report)
    for options in ([], ["--json"]):
        code, out, err = run(capsys, "safe", *options)
        assert code == 1
        assert "no outputs were checked" in err
        assert "on or unknown" not in err
        if options:
            assert json.loads(out) == report


@pytest.mark.parametrize("state", ["on", "unknown"])
def test_safe_fails_with_one_output_not_off(monkeypatch, capsys, state):
    """Neither another output nor another instrument that read off makes up for it."""
    units = {
        "afg": {"outputs": {"CH1": "off"}},
        "supply": {"outputs": {"CH1": "off", "CH2": state, "CH3": "off"}},
    }
    report = {"all_off": False, "units": units, "notes": []}
    monkeypatch.setattr(cli, "_ask", lambda *args, **kwargs: report)
    code, out, err = run(capsys, "safe")
    assert code == 1
    assert f"CH2 {state}" in out and "every switchable output read off" not in out
    assert "not every switchable output read off" in err


async def test_safe_json(bench_app, short_socket_path, capsys):
    async with serving(bench_app, short_socket_path):
        await settle(bench_app)
        code, out, err = await run_async(
            capsys, "safe", "--json", "--socket", str(short_socket_path)
        )
    assert code == 0, err
    report = json.loads(out)
    assert report["all_off"] is True
    assert report["units"]["supply"]["outputs"] == {
        "CH1": "off",
        "CH2": "off",
        "CH3": "off",
        "V1+V2": "off",
        "I1+I2": "off",
    }


async def test_log_prints_the_audit_log(bench_app, short_socket_path, capsys):
    path = str(short_socket_path)
    async with serving(bench_app, short_socket_path):
        await settle(bench_app)
        async with mcp_client(short_socket_path, "reading") as c:
            assert not (await c.call_tool("supply_status", {})).is_error
        code, out, err = await run_async(capsys, "log", "-n", "3", "--socket", path)
        assert code == 0, err
        lines = out.splitlines()
        assert len(lines) == 3
        assert all("supply" in line and "command" in line for line in lines), out
        code, out, err = await run_async(
            capsys, "log", "-n", "4", "--json", "--socket", path
        )
        assert code == 0, err
        assert await control(short_socket_path, "drain_if_idle") == {"idle": True}
        refused, _, says = await run_async(capsys, "log", "--socket", path)
    records = json.loads(out)["records"]
    assert len(records) == 4
    assert all(record["unit"] == "supply" for record in records)
    assert (refused, RESTARTING in says) == (4, True)  # shown as it is


async def test_sessions_are_labelled_cli_say_goodbye_and_never_show_the_token(
    bench_app, short_socket_path, capsys, caplog, monkeypatch
):
    """Each command's session is labelled "cli", with a fresh token it never shows
    (ruling R43), and says goodbye before it closes, so its session ends at once."""
    token = str(uuid.uuid4())
    monkeypatch.setattr(cli, "new_token", lambda: token)
    caplog.set_level(logging.INFO)
    path = str(short_socket_path)
    async with serving(bench_app, short_socket_path):
        await settle(bench_app)
        for command in (["status"], ["safe"], ["log"], ["status", "--json"]):
            code, out, err = await run_async(capsys, *command, "--socket", path)
            assert code == 0, err
            assert token not in out + err
        # The CLI drains its last line before returning. The server logs each
        # goodbye only after it has ended the session.
        session = public_id(token)
        goodbye = f"session {session} said goodbye"
        await srv.wait_for(lambda: sum(goodbye in m for m in caplog.messages) >= 4)
        assert not bench_app.leases.has_open_connection(token)
    messages = [record.getMessage() for record in caplog.records]
    assert sum(f"session {session}, 'cli'" in m for m in messages) == 4
    assert sum(f"session {session} said goodbye" in m for m in messages) == 4
    assert token not in caplog.text


@pytest.mark.parametrize("command", [["status"], ["safe"], ["log"]])
def test_a_refused_hello_is_a_clear_message(fake, capsys, command):
    """The connection layer refuses a hello with an error the client can't route,
    then closes: the CLI says the service closed the connection, never a
    traceback."""
    fake.refuse_hello = True
    code, _, err = run(capsys, *command, "--socket", str(fake.path))
    assert code == 4
    assert "closed the connection" in err
    if command == ["safe"]:
        assert "outputs may be on" in err


@pytest.mark.parametrize("command", [["status"], ["safe"], ["log"]])
@pytest.mark.parametrize("failure", ["no socket", "no answer"])
def test_an_unreachable_service_is_a_clear_message(
    laptop, short_socket_path, capsys, monkeypatch, command, failure
):
    monkeypatch.setattr(cli, "ANSWER_S", QUICK_S)
    monkeypatch.setattr(cli, "SAFE_ANSWER_S", QUICK_S)
    service = None
    if failure == "no answer":
        service = FakeService(short_socket_path, laptop)
        service.hang = True
    try:
        code, _, err = run(capsys, *command, "--socket", str(short_socket_path))
    finally:
        if service is not None:
            service.close()
    assert code == 4
    assert str(short_socket_path) in err or "no answer" in err
    if command == ["safe"]:
        assert "outputs may be on" in err


# restart


@pytest.mark.parametrize("busy", [False, True])
def test_restart_switches_only_after_drain(laptop, fake, capsys, busy):
    """Idle: drain_if_idle first, then current is switched and the service
    restarted, and the new release answers. Busy: nothing is switched or restarted,
    exit 3, with the reasons and what --force does. An instrument that can't be
    reached is named."""
    promoting(laptop)
    if busy:
        fake.reasons = ["supply: CH1 last read on"]
    fake.unreached = [UNREACHED]
    code, text = restart(capsys, fake)
    if busy:
        assert code == 3
        assert fake.ops() == ["drain_if_idle"]
        assert laptop.target("current") == "releases/old"
        assert laptop.target("pending") == "releases/new"
        assert laptop.calls() == [["is-enabled", "beamfind.socket"]]
        for reason in fake.reasons:
            assert reason in text
        assert "An output that you turned on" in text
        assert "--force" in text
    else:
        assert code == 0, text
        assert fake.ops() == ["drain_if_idle", "version"]
        assert fake.current_at == ["releases/old", "releases/new"]
        assert laptop.target("current") == "releases/new"
        assert laptop.calls() == [
            ["is-enabled", "beamfind.socket"],
            ["restart", "beamfind.service"],
        ]
        assert laptop.running() == "new"
        assert "new" in text
        assert UNREACHED in text
        # L577, L630: the promoted release is current; pending no longer names it.
        assert laptop.target("pending") is None
        assert "removed pending" in text
        assert "every Claude Code session that was open" in text


def test_busy_without_a_reason_is_still_busy(laptop, fake, capsys, monkeypatch):
    monkeypatch.setattr(cli, "ACTIVATE_S", QUICK_S)
    promoting(laptop)
    answer = {"idle": False, "reasons": []}
    monkeypatch.setattr(fake, "_answer", lambda request: answer)
    code, text = restart(capsys, fake)
    assert code == 3 and "gave no reason" in text
    assert laptop.target("current") == "releases/old"


@pytest.mark.parametrize("pending", [None, "old"])
def test_restart_without_a_new_release_restarts_the_current_one(
    laptop, fake, capsys, pending
):
    laptop.release("old")
    laptop.link("current", "old")
    laptop.run_as("old")
    if pending is not None:
        laptop.link("pending", pending)
    code, text = restart(capsys, fake)
    assert code == 0, text
    assert fake.ops() == ["drain_if_idle", "version"]
    assert laptop.target("current") == "releases/old"
    assert laptop.calls() == [
        ["is-enabled", "beamfind.socket"],
        ["restart", "beamfind.service"],
    ]
    # A pending naming current (left by an earlier promotion) goes too.
    assert laptop.target("pending") is None
    assert ("removed pending" in text) is (pending is not None)


@pytest.mark.parametrize("why", ["busy", "no answer"])
def test_restart_with_force_goes_on_and_says_so(laptop, fake, capsys, monkeypatch, why):
    monkeypatch.setattr(cli, "ANSWER_S", QUICK_S)
    promoting(laptop)
    if why == "busy":
        fake.reasons = ["supply: CH1 on"]
    else:
        fake.silent = {"drain_if_idle"}
    code, text = restart(capsys, fake, "--force")
    assert code == 0, text
    assert "--force" in text
    if why == "busy":
        assert "supply: CH1 on" in text
    assert laptop.target("current") == "releases/new"
    assert laptop.running() == "new"


# What the idle check says while a unit's start-up runs (test_daemon's
# test_tools_list_answers_while_a_unit_initializes; the 2230's busy_reasons).
STARTING = [
    "supply: running start-up",
    "supply: health initializing",
    "supply: CH1 unknown",
    "supply: CH2 unknown",
    "supply: CH3 unknown",
]
WAITING = "still starting up"


@pytest.mark.parametrize("after", ["idle", "busy"])
def test_restart_waits_out_start_up(laptop, fake, capsys, monkeypatch, after):
    """L692: start-up is all that keeps the bench from idle (the socket was started
    just before). Restart says so in one line and asks the idle check, which never
    drains, until start-up has ended; then drain_if_idle judges the bench as usual:
    idle goes on, busy refuses."""
    monkeypatch.setattr(cli, "STARTUP_POLL_S", 0.01)
    promoting(laptop)
    fake.answers = [STARTING, STARTING[:2]]
    if after == "busy":
        fake.reasons = ["supply: CH1 on"]
    code, text = restart(capsys, fake)
    assert text.count(WAITING) == 1
    assert f"up to {cli._duration(cli.STARTUP_WAIT_S)}" in text
    checks = ["drain_if_idle", "idle", "idle", "drain_if_idle"]
    if after == "idle":
        assert code == 0, text
        assert fake.ops() == [*checks, "version"]
        assert laptop.target("current") == "releases/new"
        assert laptop.running() == "new"
    else:
        assert code == 3
        assert fake.ops() == checks
        assert "supply: CH1 on" in text
        assert laptop.target("current") == "releases/old"
        assert not fake.draining


def test_restart_refuses_as_before_when_start_up_outlasts_the_wait(
    laptop, fake, capsys, monkeypatch
):
    """Start-up still runs when the wait is over: the usual check refuses, with the
    reasons and what --force does, and nothing is switched or restarted."""
    monkeypatch.setattr(cli, "STARTUP_WAIT_S", QUICK_S)
    monkeypatch.setattr(cli, "STARTUP_POLL_S", 0.05)
    promoting(laptop)
    fake.reasons = STARTING
    began = time.monotonic()
    code, text = restart(capsys, fake)
    assert time.monotonic() - began < WAIT_S
    assert code == 3
    ops = fake.ops()
    assert ops[0] == ops[-1] == "drain_if_idle"
    assert ops[1:-1] and set(ops[1:-1]) == {"idle"}
    assert text.count(WAITING) == 1
    assert "the bench isn't idle" in text
    assert "supply: running start-up" in text
    assert "--force" in text
    assert laptop.target("current") == "releases/old"
    assert ["restart", "beamfind.service"] not in laptop.calls()
    assert not fake.draining


@pytest.mark.parametrize(
    "other",
    [
        "supply: held by the bridge (s-1) until 12:00:00 (testing)",
        "supply: a call by the bridge (s-1) holds it",
        "supply: 1 queued",
        "supply: CH1 on",
        "supply: health quarantined",
        "a supply_status call is in progress",
        "arming grant g-1 for the bridge (s-1), 60 s left",
        "psu: CH1 unknown",  # a unit that isn't starting up
    ],
)
def test_restart_refuses_at_once_for_anything_but_start_up(laptop, fake, capsys, other):
    """Any reason but start-up's own refuses at once, as before: no wait."""
    promoting(laptop)
    fake.reasons = [*STARTING, other]
    code, text = restart(capsys, fake)
    assert code == 3
    assert fake.ops() == ["drain_if_idle"]
    assert WAITING not in text
    for reason in fake.reasons:
        assert reason in text
    assert laptop.target("current") == "releases/old"


def test_restart_with_force_does_not_wait_for_start_up(laptop, fake, capsys):
    promoting(laptop)
    fake.reasons = STARTING
    code, text = restart(capsys, fake, "--force")
    assert code == 0, text
    assert fake.ops() == ["drain_if_idle", "version"]
    assert WAITING not in text
    assert "--force: going on although the bench isn't idle" in text


def test_an_interrupt_while_waiting_for_start_up_needs_no_undrain(
    laptop, fake, capsys, monkeypatch
):
    """The busy answer that began the wait means nothing drained: an interrupt
    during the wait sends no undrain and changes nothing."""
    promoting(laptop)
    fake.reasons = STARTING
    real_note = cli._note

    def note(text: str) -> None:
        real_note(text)
        if WAITING in text:
            raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_note", note)
    code, _ = restart(capsys, fake)
    assert code == 130
    assert fake.ops() == ["drain_if_idle"]
    assert laptop.target("current") == "releases/old"


async def test_restart_waits_out_the_service_s_own_start_up(
    bench_app, short_socket_path, laptop, capsys, monkeypatch
):
    """Against the service, with its start-up held at *IDN?: the reasons restart
    waits on are the service's own, and it goes on once start-up ends."""
    monkeypatch.setattr(cli, "STARTUP_POLL_S", 0.05)
    promoting(laptop)
    waiting = threading.Event()
    real_note = cli._note

    def note(text: str) -> None:
        real_note(text)
        if WAITING in text:
            waiting.set()

    monkeypatch.setattr(cli, "_note", note)
    held = bench_app.sims["supply"].hold_next("*IDN?")
    path = str(short_socket_path)
    result = {}
    try:
        async with serving(bench_app, short_socket_path, release="new"):

            async def restarting() -> None:
                result["run"] = await run_async(capsys, "restart", "--socket", path)

            async with anyio.create_task_group() as tg:
                tg.start_soon(restarting)
                assert await anyio.to_thread.run_sync(waiting.wait, WAIT_S)
                assert bench_app.workers["supply"].state.busy == "start-up"
                held.set()
            code, out, err = result["run"]
            assert code == 0, out + err
            assert (out + err).count(WAITING) == 1
            assert laptop.target("current") == "releases/new"
            assert bench_app.draining
    finally:
        held.set()


def test_restart_without_an_answer_exits_4(laptop, fake, capsys, monkeypatch):
    monkeypatch.setattr(cli, "ANSWER_S", QUICK_S)
    promoting(laptop)
    fake.silent = {"drain_if_idle"}
    code, text = restart(capsys, fake)
    assert code == 4
    assert NO_ANSWER_HINT in text
    assert laptop.target("current") == "releases/old"
    assert ["restart", "beamfind.service"] not in laptop.calls()
    assert fake.ops() == ["drain_if_idle"]  # no answer, no --force: no undrain


@pytest.mark.parametrize(
    ("answers", "reset_fails"),
    [("nothing", False), ("nothing", True), ("the old release", False)],
)
def test_restart_rolls_back_when_the_new_release_does_not_answer(
    laptop, fake, capsys, monkeypatch, answers, reset_fails
):
    """The new release doesn't report itself within the wait: current goes back,
    with the unit files the new release changed, the service is restarted again,
    both outcomes are printed, the drain is ended (ruling R51), and the exit is 5.
    systemd's count of failed starts is cleared before that, since a new release that
    kept crashing may have used it up. Failing to clear it stops nothing."""
    monkeypatch.setattr(cli, "ACTIVATE_S", 1.0)
    changed = SERVICE_UNIT + "TimeoutStopSec=90\n"
    promoting(laptop, new_service=changed)
    if answers == "nothing":
        fake.silent_releases = {"new"}
    else:  # the old service, still there
        monkeypatch.setattr(laptop, "running", lambda: "old")
    if reset_fails:
        laptop.configure(exits={"reset-failed": [1]})
    code, text = restart(capsys, fake)
    assert code == 5
    assert laptop.target("current") == "releases/old"
    assert laptop.installed("beamfind.service") == SERVICE_UNIT
    assert laptop.calls() == [
        ["is-enabled", "beamfind.socket"],
        ["daemon-reload"],
        ["restart", "beamfind.service"],
        ["daemon-reload"],
        ["reset-failed", "beamfind.service", "beamfind.socket"],
        ["restart", "beamfind.service"],
    ]
    assert laptop.running() == "old"
    assert laptop.target("pending") == "releases/new"
    assert fake.ops()[0] == "drain_if_idle"
    assert fake.ops()[-1] == "undrain"
    assert "didn't report itself" in text  # the new release's outcome
    assert "old answers" in text  # the rollback's


@pytest.mark.parametrize("failure", ["switch", "copy", "daemon-reload", "restart"])
def test_restart_undrains_on_any_failure_after_idle(
    laptop, fake, capsys, monkeypatch, failure
):
    """Ruling R51: once drain_if_idle has answered idle, any failure ends the drain
    with undrain, so the service doesn't refuse calls until its hold clears it; and
    current is as it was."""
    monkeypatch.setattr(cli, "ACTIVATE_S", 1.0)
    if failure in ("copy", "daemon-reload"):
        promoting(laptop, new_service=SERVICE_UNIT + "# changed\n")
    else:
        promoting(laptop)
    if failure == "switch":
        blocker = laptop.share / "current.new"
        blocker.mkdir()
        (blocker / "keep").touch()
    if failure == "copy":
        laptop.units.chmod(0o500)  # the changed unit file can't be written
    if failure == "daemon-reload":
        laptop.configure(exits={"daemon-reload": [1]})
    if failure == "restart":
        laptop.configure(exits={"restart": [1]})
    try:
        code, text = restart(capsys, fake)
    finally:
        laptop.units.chmod(0o700)
    assert code == 5
    said = {
        "switch": "couldn't point current at releases/new",
        "copy": "couldn't install releases/new's unit files",
        "daemon-reload": "daemon-reload exited with 1",
        "restart": "restart beamfind.service exited with 1",
    }
    assert said[failure] in text
    if failure == "copy":  # the unit file was never written: nothing to put back
        assert "couldn't put back" not in text
        assert ["daemon-reload"] not in laptop.calls()
    assert laptop.target("current") == "releases/old"
    assert laptop.target("pending") == "releases/new"
    assert laptop.installed("beamfind.service") == SERVICE_UNIT
    assert fake.ops()[0] == "drain_if_idle"
    assert fake.ops()[-1] == "undrain"
    assert not fake.draining
    assert "ended the service's drain" in text


def test_an_unexpected_failure_is_a_message(laptop, capsys, monkeypatch):
    def no_home() -> Path:
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(cli, "deploy_dir", no_home)
    code, _, err = run(capsys, "status", "--idle")
    assert code == 1
    assert "Could not determine home directory." in err


def test_an_interrupted_restart_undrains(laptop, fake, capsys, monkeypatch):
    promoting(laptop)

    def interrupted(link: Path, target: str) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "switch_link", interrupted)
    code, _ = restart(capsys, fake)
    assert code == 130
    assert fake.ops() == ["drain_if_idle", "undrain"]
    assert laptop.target("current") == "releases/old"


@pytest.mark.parametrize("where", ["sending", "reading the answer", "saying so"])
def test_an_interrupt_once_drain_if_idle_may_have_drained_undrains(
    laptop, fake, capsys, monkeypatch, where
):
    """Ruling R52: from the moment drain_if_idle may reach the service, an interrupt
    ends with undrain: as it's sent, after the service drained but before its answer
    is read, and while the CLI says the bench is idle. Undrain is harmless when
    nothing drained."""
    promoting(laptop)
    if where == "sending":
        real_control = cli.control

        def control_(path: str, op: str, timeout: float) -> dict:
            if op == "drain_if_idle":
                raise KeyboardInterrupt
            return real_control(path, op, timeout)

        monkeypatch.setattr(cli, "control", control_)
    elif where == "reading the answer":

        def reasons(answer: dict) -> list[str]:
            raise KeyboardInterrupt

        monkeypatch.setattr(cli, "idle_reasons", reasons)
    else:
        real_note = cli._note

        def note(text: str) -> None:
            if text.startswith("the bench is idle"):
                raise KeyboardInterrupt
            real_note(text)

        monkeypatch.setattr(cli, "_note", note)
    code, _ = restart(capsys, fake)
    assert code == 130
    expected = ["undrain"] if where == "sending" else ["drain_if_idle", "undrain"]
    assert fake.ops() == expected
    assert not fake.draining
    assert laptop.target("current") == "releases/old"
    assert ["restart", "beamfind.service"] not in laptop.calls()


def test_a_busy_answer_needs_no_undrain(laptop, fake, capsys, monkeypatch):
    """A busy answer means the service didn't drain: an interrupt after it, under
    --force, sends no undrain."""
    promoting(laptop)
    fake.reasons = ["supply: CH1 on"]

    def interrupted(link: Path, target: str) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "switch_link", interrupted)
    code, _ = restart(capsys, fake, "--force")
    assert code == 130
    assert fake.ops() == ["drain_if_idle"]


@pytest.mark.parametrize("where", ["copying the unit files", "daemon-reload"])
def test_an_interrupt_after_the_switch_rolls_back(
    laptop, fake, capsys, monkeypatch, where
):
    """Escalated Minor 1 (R52): interrupted after current was switched but before
    the restart was asked for, the service still runs the old release, so current
    and the exact unit files go back, then the drain ends."""
    promoting(
        laptop,
        new_service=SERVICE_UNIT + "# changed\n",
        new_socket=SOCKET_UNIT + "# changed\n",
    )
    if where == "copying the unit files":
        real_write = cli._write_file
        writes = []

        def write(path: Path, data: bytes) -> None:
            writes.append(path.name)
            if len(writes) == 2:  # the first file is in, the second not yet
                raise KeyboardInterrupt
            real_write(path, data)

        monkeypatch.setattr(cli, "_write_file", write)
    else:
        real_systemctl = cli.systemctl
        reloads = []

        def systemctl_(*args: str, timeout: float = cli.SYSTEMCTL_S) -> None:
            if args == ("daemon-reload",) and not reloads:
                reloads.append(args)
                raise KeyboardInterrupt
            real_systemctl(*args, timeout=timeout)

        monkeypatch.setattr(cli, "systemctl", systemctl_)
    code, text = restart(capsys, fake)
    assert code == 130
    assert laptop.target("current") == "releases/old"
    assert laptop.installed("beamfind.service") == SERVICE_UNIT
    assert laptop.installed("beamfind.socket") == SOCKET_UNIT
    assert ["restart", "beamfind.service"] not in laptop.calls()
    assert ["daemon-reload"] in laptop.calls()  # after putting the units back
    assert fake.ops() == ["drain_if_idle", "undrain"]
    assert "putting current and the unit files back" in text


def test_an_interrupt_after_the_restart_keeps_current(
    laptop, fake, capsys, monkeypatch
):
    """Once systemd was asked to restart the service on the new release, current
    stays on it (the service runs it, or is starting it); the drain is ended and the
    message says where things stand."""
    promoting(laptop)
    real_control = cli.control

    def control_(path: str, op: str, timeout: float) -> dict:
        if op == "version":
            raise KeyboardInterrupt
        return real_control(path, op, timeout)

    monkeypatch.setattr(cli, "control", control_)
    code, text = restart(capsys, fake)
    assert code == 130
    assert laptop.target("current") == "releases/new"
    assert laptop.running() == "new"
    assert fake.ops() == ["drain_if_idle", "undrain"]
    assert "current points at releases/new" in text


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_sigterm_and_sighup_end_the_drain(laptop, fake, signum):
    """Escalated Minor 2 (R52): SIGTERM or SIGHUP (the SSH session of a push going
    away) takes the same path as Ctrl-C: the drain ends, nothing is switched, and
    the exit is 128 + the signal's number. The CLI runs as a process here, stopped
    while it waits for drain_if_idle's answer after the service drained."""
    promoting(laptop)
    fake.drain_silently = True
    process = subprocess.Popen(
        [*CLI, "restart", "--socket", str(fake.path)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + PROCESS_S
        # The fake records the request before it starts draining.
        while not fake.draining:
            assert time.monotonic() < deadline, "the service never started draining"
            assert process.poll() is None, process.communicate()
            time.sleep(0.02)
        assert fake.ops() == ["drain_if_idle"]
        process.send_signal(signum)
        out, err = process.communicate(timeout=PROCESS_S)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(PROCESS_S)
    assert process.returncode == 128 + signum, out + err
    assert f"stopped by {signal.Signals(signum).name}" in err
    assert "Traceback" not in out + err
    assert fake.ops() == ["drain_if_idle", "undrain"]
    assert not fake.draining
    assert laptop.target("current") == "releases/old"


def test_signal_handlers_are_put_back(laptop, fake, capsys, monkeypatch):
    """main takes SIGTERM and SIGHUP only while it runs, and leaves an ignored
    SIGHUP (nohup) ignored."""
    laptop.release("r1")
    laptop.link("current", "r1")
    before = signal.getsignal(signal.SIGTERM)
    previous_hup = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    seen = {}
    real_control = cli.control

    def control_(path: str, op: str, timeout: float) -> dict:
        seen["term"] = signal.getsignal(signal.SIGTERM)
        seen["hup"] = signal.getsignal(signal.SIGHUP)
        return real_control(path, op, timeout)

    monkeypatch.setattr(cli, "control", control_)
    try:
        code, _, _ = run(capsys, "status", "--idle", "--socket", str(fake.path))
        after_hup = signal.getsignal(signal.SIGHUP)
    finally:
        signal.signal(signal.SIGHUP, previous_hup)
    assert code == 0
    assert seen["term"] not in (before, signal.SIG_DFL, signal.SIG_IGN)
    assert seen["hup"] == signal.SIG_IGN
    assert signal.getsignal(signal.SIGTERM) == before
    assert after_hup == signal.SIG_IGN


CHANGED_SERVICE = SERVICE_UNIT + "# changed\n"
CHANGED_SOCKET = SOCKET_UNIT + "# changed\n"


@pytest.mark.parametrize("promote", [True, False])
def test_an_interrupt_just_before_the_restart_is_asked_for(
    laptop, fake, capsys, monkeypatch, promote
):
    """Ruling R53: as it says it's restarting, systemd hasn't been asked yet, so the
    service still runs what it ran. Promoting, current and the unit files go back;
    restarting current, its unit files stay installed (they're current's) and the
    message says where things stand."""
    if promote:
        promoting(laptop, new_service=CHANGED_SERVICE, new_socket=CHANGED_SOCKET)
    else:
        laptop.release("new", service=CHANGED_SERVICE, socket=CHANGED_SOCKET)
        laptop.link("current", "new")
        laptop.run_as("old")  # an interrupted promotion: units and service behind
    real_note = cli._note

    def note(text: str) -> None:
        if text == f"restarting {cli.SERVICE}":
            raise KeyboardInterrupt
        real_note(text)

    monkeypatch.setattr(cli, "_note", note)
    code, text = restart(capsys, fake)
    assert code == 130
    assert ["restart", "beamfind.service"] not in laptop.calls()
    assert laptop.running() == "old"
    assert fake.ops() == ["drain_if_idle", "undrain"]
    if promote:
        assert laptop.target("current") == "releases/old"
        assert laptop.installed("beamfind.service") == SERVICE_UNIT
        assert laptop.installed("beamfind.socket") == SOCKET_UNIT
        assert laptop.calls().count(["daemon-reload"]) == 2  # installed, put back
    else:
        assert laptop.target("current") == "releases/new"
        assert laptop.installed("beamfind.service") == CHANGED_SERVICE
        assert "the service wasn't restarted" in text
        assert "beamfind restart" in text


@pytest.mark.parametrize("pending", [None, "new"])
def test_a_plain_restart_installs_current_s_unit_files(laptop, fake, capsys, pending):
    """Ruling R53: restarting the current release installs its changed unit files
    first, so running beamfind restart again puts an interrupted promotion back in
    line: here current points at new, but new's unit files never got installed and
    the service still runs old."""
    laptop.release("old")
    laptop.release("new", service=CHANGED_SERVICE, socket=CHANGED_SOCKET)
    laptop.link("current", "new")
    if pending is not None:
        laptop.link("pending", pending)
    laptop.run_as("old")
    code, text = restart(capsys, fake)
    assert code == 0, text
    assert laptop.installed("beamfind.service") == CHANGED_SERVICE
    assert laptop.installed("beamfind.socket") == CHANGED_SOCKET
    assert laptop.calls() == [
        ["is-enabled", "beamfind.socket"],
        ["daemon-reload"],
        ["restart", "beamfind.service"],
    ]
    assert fake.ops() == ["drain_if_idle", "version"]
    assert laptop.running() == "new"
    assert laptop.target("pending") is None


def test_a_plain_restart_that_cant_install_the_units_puts_them_back(
    laptop, fake, capsys
):
    laptop.release("new", service=CHANGED_SERVICE, socket=CHANGED_SOCKET)
    laptop.link("current", "new")
    laptop.run_as("new")
    laptop.configure(exits={"daemon-reload": [1]})
    code, text = restart(capsys, fake)
    assert code == 5
    assert laptop.installed("beamfind.service") == SERVICE_UNIT
    assert laptop.installed("beamfind.socket") == SOCKET_UNIT
    assert ["restart", "beamfind.service"] not in laptop.calls()
    assert fake.ops() == ["drain_if_idle", "undrain"]
    assert "daemon-reload exited with 1" in text


@pytest.fixture
def stop_signals_at_default() -> Iterator[None]:
    """Ctrl-C, SIGTERM and SIGHUP as a terminal session has them, for the tests that
    send them: the CLI leaves a signal it finds ignored as it is (nohup, a background
    job), so they need them not ignored. pytest started as a background job of a
    non-interactive shell (``pytest &``, as when run beside another) inherits SIGINT
    ignored: Ctrl-C then did nothing and the restart ran to its end (exit 0). The
    dispositions it found are put back after."""
    defaults = {
        signal.SIGINT: signal.default_int_handler,
        signal.SIGTERM: signal.SIG_DFL,
        signal.SIGHUP: signal.SIG_DFL,
    }
    found = {
        signum: signal.signal(signum, handler) for signum, handler in defaults.items()
    }
    try:
        yield
    finally:
        for signum, handler in found.items():
            signal.signal(signum, signal.SIG_DFL if handler is None else handler)


def signal_self(name: str) -> None:
    """Send this process the signal ``name``, so that its handler has run (or, if the
    signal is ignored, it was discarded) before this returns. os.kill(os.getpid(),
    ...) is process-directed, and the kernel may hand it to any thread not blocking
    it (FakeService runs threads of its own); its handler then runs in the main
    thread a little later. Directed at the main thread from the main thread, it is
    taken as the call returns: CPython checks for signals right after pthread_kill."""
    assert threading.current_thread() is threading.main_thread()
    signal.pthread_kill(threading.main_thread().ident, getattr(signal, name))


def interrupt_once(monkeypatch, name: str, where: str, kind: str) -> list[str]:
    """Make ``cli.<name>`` deliver ``kind`` (a signal's name, or "raise" for a plain
    KeyboardInterrupt) once, before (``where="before"``) or after its real work."""
    real = getattr(cli, name)
    fired = []

    def deliver() -> None:
        fired.append(kind)
        if kind == "raise":
            raise KeyboardInterrupt
        signal_self(kind)

    def wrapper(*args, **kwargs):
        if not fired and where == "before":
            deliver()
        result = real(*args, **kwargs)
        if not fired and where == "after":
            deliver()
        return result

    monkeypatch.setattr(cli, name, wrapper)
    return fired


@pytest.mark.usefixtures("stop_signals_at_default")
@pytest.mark.parametrize(
    ("first", "second"),
    [("raise", "SIGHUP"), ("SIGINT", "SIGTERM"), ("SIGTERM", "SIGINT")],
)
def test_a_second_signal_cant_cut_the_undrain_short(
    laptop, fake, capsys, monkeypatch, first, second
):
    """Ruling R53: once Ctrl-C, SIGTERM or SIGHUP (or a failure) has started the
    clean-up, further ones are ignored until it's done, a second Ctrl-C too: the
    clean-up is short (an undrain, putting current and the unit files back), and
    leaving it half done is what the clean-up exists to prevent."""
    promoting(laptop)
    real_control = cli.control

    def control_(path: str, op: str, timeout: float) -> dict:
        answer = real_control(path, op, timeout)
        if op == "drain_if_idle":  # the service has drained
            if first == "raise":
                raise KeyboardInterrupt
            signal_self(first)
        if op == "undrain":
            signal_self(second)
        return answer

    monkeypatch.setattr(cli, "control", control_)
    code, text = restart(capsys, fake)
    signum = signal.SIGINT if first in ("raise", "SIGINT") else signal.SIGTERM
    assert code == 128 + signum
    assert fake.ops() == ["drain_if_idle", "undrain"]
    assert not fake.draining
    assert "ignored until it's done" in text
    assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL  # put back after


@pytest.mark.usefixtures("stop_signals_at_default")
def test_a_second_signal_cant_cut_the_roll_back_short(
    laptop, fake, capsys, monkeypatch
):
    """Ctrl-C in daemon-reload, then SIGTERM while the unit files are put back: the
    roll-back still finishes."""
    promoting(laptop, new_service=CHANGED_SERVICE, new_socket=CHANGED_SOCKET)
    real_systemctl = cli.systemctl
    reloads = []

    def systemctl_(*args: str, timeout: float = cli.SYSTEMCTL_S) -> None:
        if args == ("daemon-reload",) and not reloads:
            reloads.append(args)
            raise KeyboardInterrupt
        real_systemctl(*args, timeout=timeout)

    monkeypatch.setattr(cli, "systemctl", systemctl_)
    interrupt_once(monkeypatch, "restore_units", "before", "SIGTERM")
    code, _ = restart(capsys, fake)
    assert code == 130
    assert laptop.target("current") == "releases/old"
    assert laptop.installed("beamfind.service") == SERVICE_UNIT
    assert laptop.installed("beamfind.socket") == SOCKET_UNIT
    assert laptop.calls()[-1] == ["daemon-reload"]  # after putting them back
    assert fake.ops() == ["drain_if_idle", "undrain"]


@pytest.mark.usefixtures("stop_signals_at_default")
def test_an_interrupted_roll_back_says_where_things_stand(
    laptop, fake, capsys, monkeypatch
):
    """Ruling R53: the new release didn't come up, and a first SIGTERM lands while
    the roll-back puts the unit files back. It says what current points at, whose
    unit files are installed, how the service was last restarted, and the next
    step, beamfind restart, which then puts everything in line."""
    monkeypatch.setattr(cli, "ACTIVATE_S", 0.5)
    promoting(laptop, new_service=CHANGED_SERVICE, new_socket=CHANGED_SOCKET)
    fake.silent_releases = {"new"}
    interrupt_once(monkeypatch, "restore_units", "before", "SIGTERM")
    code, text = restart(capsys, fake)
    assert code == 143
    assert laptop.target("current") == "releases/old"
    assert laptop.installed("beamfind.service") == CHANGED_SERVICE
    assert laptop.running() == "new"
    assert fake.ops()[-1] == "undrain"
    assert "stopped while rolling back" in text
    assert "current points at releases/old" in text
    assert "the installed unit files are releases/new's" in text
    assert "restarted on releases/new, which didn't report itself" in text
    assert "run `beamfind restart`" in text
    # The next step: beamfind restart promotes pending again, now that it answers
    # (the SIGTERM came once only).
    fake.silent_releases = set()
    code, text = restart(capsys, fake)
    assert code == 0, text
    assert laptop.target("current") == "releases/new"
    assert laptop.installed("beamfind.service") == CHANGED_SERVICE
    assert laptop.running() == "new"


def test_restart_installs_changed_unit_files(laptop, fake, capsys):
    changed = SERVICE_UNIT + "TimeoutStopSec=90\n"
    promoting(laptop, new_service=changed)
    code, text = restart(capsys, fake)
    assert code == 0, text
    assert laptop.installed("beamfind.service") == changed
    assert laptop.installed("beamfind.socket") == SOCKET_UNIT
    assert laptop.calls() == [
        ["is-enabled", "beamfind.socket"],
        ["daemon-reload"],
        ["restart", "beamfind.service"],
    ]


def test_restart_on_a_first_install_promotes_and_installs_units(laptop, fake, capsys):
    laptop.release("r1", service=CHANGED_SERVICE, socket=CHANGED_SOCKET)
    laptop.link("pending", "r1")
    code, text = restart(capsys, fake)
    assert code == 0, text
    assert laptop.target("current") == "releases/r1"
    assert laptop.target("pending") is None
    assert laptop.installed("beamfind.service") == CHANGED_SERVICE
    assert laptop.installed("beamfind.socket") == CHANGED_SOCKET
    assert fake.requests == []
    assert laptop.calls() == [["daemon-reload"]]


def test_restart_before_commissioning_promotes_and_installs_units(laptop, fake, capsys):
    """current exists but beamfind.socket isn't enabled and nothing is active:
    nothing runs to drain or restart (and restarting would start it before
    commissioning)."""
    promoting(laptop, new_service=CHANGED_SERVICE, new_socket=CHANGED_SOCKET)
    laptop.configure(is_enabled="disabled")
    code, text = restart(capsys, fake)
    assert code == 0, text
    assert laptop.target("current") == "releases/new"
    assert laptop.target("pending") is None
    assert laptop.installed("beamfind.service") == CHANGED_SERVICE
    assert laptop.installed("beamfind.socket") == CHANGED_SOCKET
    assert fake.requests == []
    assert laptop.calls() == [
        ["is-enabled", "beamfind.socket"],
        ["is-active", "beamfind.socket", "beamfind.service"],
        ["daemon-reload"],
    ]
    assert "not commissioned" in text


@pytest.mark.parametrize("pending", [None, "old"])
def test_restart_before_commissioning_without_a_new_release(
    laptop, fake, capsys, pending
):
    """Nothing runs and there's nothing to promote: nothing is restarted, and a
    pending that names current goes."""
    laptop.release("old")
    laptop.link("current", "old")
    if pending is not None:
        laptop.link("pending", pending)
    laptop.configure(is_enabled="disabled")
    code, text = restart(capsys, fake)
    assert code == 0, text
    assert "nothing was restarted" in text
    assert laptop.target("current") == "releases/old"
    assert laptop.target("pending") is None
    assert fake.requests == []


def test_a_pending_that_cant_be_removed_is_only_reported(
    laptop, fake, capsys, monkeypatch
):
    """The promotion worked: failing to remove pending (which now names current,
    and so changes nothing) is said, and the exit is still 0."""
    promoting(laptop)
    real_unlink = os.unlink

    def unlink(path, *args, **kwargs):
        if os.path.basename(path) == "pending":
            raise PermissionError(13, "Permission denied")
        real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", unlink)
    code, text = restart(capsys, fake)
    assert code == 0, text
    assert laptop.target("current") == "releases/new"
    assert laptop.target("pending") == "releases/new"
    assert "couldn't remove pending" in text
    assert "Permission denied" in text


@pytest.mark.parametrize("first_install", [True, False])
@pytest.mark.parametrize("failure", ["copy", "daemon-reload"])
def test_restart_without_a_running_service_rolls_back_failed_unit_install(
    laptop, fake, capsys, monkeypatch, first_install, failure
):
    laptop.release("new", service=CHANGED_SERVICE, socket=CHANGED_SOCKET)
    laptop.link("pending", "new")
    if first_install:
        for name in cli.UNIT_FILES:
            (laptop.units / name).unlink()
    else:
        laptop.release("old")
        laptop.link("current", "old")
    laptop.configure(
        is_enabled="disabled", exits={"daemon-reload": [1]} if failure != "copy" else {}
    )
    if failure == "copy":
        write = cli._write_file

        def fail_second_unit(path, content):
            if path.name == "beamfind.service" and content == CHANGED_SERVICE.encode():
                raise OSError("simulated unit copy failure")
            write(path, content)

        monkeypatch.setattr(cli, "_write_file", fail_second_unit)

    code, text = restart(capsys, fake)
    assert code == 5, text
    assert laptop.target("current") == (None if first_install else "releases/old")
    assert laptop.target("pending") == "releases/new"
    if first_install:
        assert not any((laptop.units / name).exists() for name in cli.UNIT_FILES)
    else:
        assert laptop.installed("beamfind.service") == SERVICE_UNIT
        assert laptop.installed("beamfind.socket") == SOCKET_UNIT
    assert fake.requests == []
    expected_queries = (
        []
        if first_install
        else [
            ["is-enabled", "beamfind.socket"],
            ["is-active", "beamfind.socket", "beamfind.service"],
        ]
    )
    reloads = 1 if failure == "copy" else 2
    assert laptop.calls() == [*expected_queries, *([["daemon-reload"]] * reloads)]
    expected_error = (
        "simulated unit copy failure" if failure == "copy" else "daemon-reload exited"
    )
    assert expected_error in text


def test_restart_of_a_service_running_unenabled_drains_and_restarts(
    laptop, fake, capsys
):
    """The socket isn't enabled but the service runs (started by hand): the usual
    drain, switch and restart."""
    promoting(laptop)
    laptop.configure(is_enabled="disabled", active={"beamfind.service": "active"})
    code, text = restart(capsys, fake)
    assert code == 0, text
    assert fake.ops() == ["drain_if_idle", "version"]
    assert laptop.target("current") == "releases/new"
    assert laptop.calls() == [
        ["is-enabled", "beamfind.socket"],
        ["is-active", "beamfind.socket", "beamfind.service"],
        ["restart", "beamfind.service"],
    ]


def test_restart_without_a_socket_exits_4(laptop, capsys):
    """No --socket, BEAMFIND_SOCKET or XDG_RUNTIME_DIR: the service can't be asked
    (exit 4, as Task 28's hook expects), and nothing is changed."""
    promoting(laptop)
    code, _, err = run(capsys, "restart")
    assert code == 4
    assert "BEAMFIND_SOCKET" in err
    assert laptop.target("current") == "releases/old"
    assert laptop.calls() == [["is-enabled", "beamfind.socket"]]


@pytest.mark.parametrize("installed", ["nothing", "no folder"])
def test_restart_with_nothing_installed(laptop, fake, capsys, installed):
    if installed == "no folder":
        for path in sorted(laptop.share.rglob("*"), reverse=True):
            path.rmdir()
        laptop.share.rmdir()
    code, text = restart(capsys, fake)
    assert code == 1
    assert "install.sh" in text
    assert fake.requests == []
    assert laptop.calls() == []


@pytest.mark.parametrize("problem", ["no COMPLETE", "no RELEASE", "missing"])
def test_restart_refuses_an_incomplete_release(laptop, fake, capsys, problem):
    laptop.release("old")
    laptop.link("current", "old")
    if problem != "missing":
        laptop.release(
            "new", complete=problem != "no COMPLETE", named=problem != "no RELEASE"
        )
    laptop.link("pending", "new")
    code, text = restart(capsys, fake)
    assert code == 1
    assert "releases/new" in text
    assert fake.requests == []
    assert laptop.target("current") == "releases/old"


def test_restart_waits_for_the_deploy_lock(laptop, fake, capsys):
    """Another deployment holds deploy.lock: restart waits, asking nothing and
    switching nothing, and goes on once it is released."""
    promoting(laptop)
    held = (laptop.share / "deploy.lock").open("a+b")
    fcntl.flock(held, fcntl.LOCK_EX)
    result: dict[str, int] = {}

    def restarting() -> None:
        result["code"] = cli.main(["restart", "--socket", str(fake.path)])

    thread = threading.Thread(target=restarting)
    try:
        thread.start()
        time.sleep(0.5)
        assert thread.is_alive()
        assert fake.requests == []
        assert laptop.target("current") == "releases/old"
    finally:
        fcntl.flock(held, fcntl.LOCK_UN)
        held.close()
        thread.join(WAIT_S)
    out, err = capsys.readouterr()
    assert result["code"] == 0, out + err
    assert "waiting for the deploy lock" in out + err
    assert laptop.target("current") == "releases/new"


def test_restart_gives_up_on_the_deploy_lock(laptop, fake, capsys, monkeypatch):
    monkeypatch.setattr(cli, "LOCK_WAIT_S", QUICK_S)
    promoting(laptop)
    with (laptop.share / "deploy.lock").open("a+b") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        code, text = restart(capsys, fake)
    assert code == 1
    assert "deploy lock" in text
    assert fake.requests == []
    assert laptop.target("current") == "releases/old"


# Both as processes


async def test_against_a_real_daemon(
    tmp_path, daemons, short_socket_path, laptop, monkeypatch
):
    """beamfindd --simulate and the CLI as processes: status, status --idle, safe
    and log all answer; each session is "cli" and says goodbye. The CLI is told no
    socket: it uses the one systemd makes."""
    config = write_bench(tmp_path)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(short_socket_path.parent))
    path = short_socket_path.parent / "beamfind" / "mcp.sock"
    process = daemons(
        "--simulate",
        "--sim-state",
        str(tmp_path / "sim"),
        "--config",
        str(config),
        "--socket",
        str(path),
    )
    await ready(path, process)
    laptop.release("r1")
    laptop.link("current", "r1")

    def beamfind(args: list[str]) -> subprocess.CompletedProcess:
        return subprocess.run(
            [*CLI, *args],
            check=False,
            capture_output=True,
            text=True,
            cwd=tmp_path,
            timeout=PROCESS_S,
        )

    for args in (["status"], ["status", "--idle"], ["safe"], ["log", "-n", "5"]):
        done = await anyio.to_thread.run_sync(beamfind, args)
        assert done.returncode == 0, (args, done.stdout, done.stderr)
        assert "Traceback" not in done.stdout + done.stderr
    done = await anyio.to_thread.run_sync(beamfind, ["safe", "--json"])
    assert json.loads(done.stdout)["all_off"] is True  # and nothing else is printed
    log = process.stderr()
    assert log.count("'cli', peer uid") == 4  # status --idle opens no session
    assert log.count("said goodbye") == 4
