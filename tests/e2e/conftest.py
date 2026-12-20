"""Fixtures for the end-to-end tests (Task 25): real processes on every side of every
boundary, so a crash is a real crash.

- **The daemon** is ``python -m beamfind.daemon --simulate``, a process of its own,
  with ``--sim-state``: the simulated 2230 keeps its whole state in a file, so the
  instrument outlives the daemon, as the real one outlives a crash. The bench file is
  the tests' supply unit with its ``state_dir`` under ``tmp_path``, and ``HOME`` is inside
  ``tmp_path``, so nothing reaches the real ``~/.config`` or state directory.
  ``kill_after`` reaches the simulator as ``BEAMFIND_TEST_KILL_AFTER``: the daemon
  SIGKILLs itself once the simulator has handled that message.
- **The client** is the SDK's ``Client`` over ``StdioServerParameters``: the real
  bridge, ``python -I -m beamfind.bridge``, over real stdio. ``Client(server=
  params)`` runs ``stdio_client(params)``; ``bridged_client`` runs the same, giving
  it a file for the bridge's stderr so the tests can read its notes and check them
  for tokens.
- **Nothing is left running.** Every daemon still running at the end is stopped
  (SIGTERM, then SIGKILL) and reaped, and fails the test if its drain hung or it
  didn't exit 0; a bridge still running for the test's socket is killed and fails
  the test: ``stdio_client`` should have reaped it. The socket's folder is removed
  after both.
- **Session tokens** (ruling R43) are secrets that no output may hold. The tests
  never see a token: the bridge makes its own. ``assert_no_token`` checks every file
  the processes wrote (logs, journal, audit, leases, the simulator's state) and every
  tool result the clients received (``replies``) for any UUID whose public ID is a
  session's.
- Sockets live at ``short_socket_path`` (macOS limits a socket's path to 104 bytes).
"""

import asyncio
import json
import os
import re
import signal
import subprocess
import sys
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
from contextlib import suppress
from pathlib import Path
from typing import TextIO

import anyio
import pytest
from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client

from beamfind.benchfile import KILL_AFTER_RENAME_ENV, KILL_BEFORE_RENAME_ENV
from beamfind.connection import CONTROL_KEY
from beamfind.daemon import KILL_AFTER_ENV
from beamfind.journal import AUDIT, INTENTS, public_id
from beamfind.sim.keithley2230 import Sim2230

ROOT = Path(__file__).resolve().parents[2]
# The behavioural tests' bench file: the shipped example's supply, with a voltage
# cap asked for on every channel.
FIXTURE = ROOT / "tests" / "fixtures" / "bench.toml"
LIMITS_HEADER = "[units.supply.limits]"
# The shipped example's scope unit, wired to nothing but the line on CH4, for a
# bench with both units (``scope=True``). It is opt-in: the supply-only tests take
# the bench's one unit.
SCOPE_UNIT = """\
[units.scope]
driver = "tek_mso2000"
usb_serial = "C000000"
instrument_serial = "C000000"
fixture_revision = 1
wiring_date = 2026-12-13

[units.scope.wiring]
CH1 = "nothing"
CH2 = "nothing"
CH3 = "nothing"
CH4 = "mains transformer"
"""
# Real seconds: a process to start and answer, or to exit; a daemon told to stop at
# the end before it is killed; how often to look again.
PROCESS_S = 60.0
STOP_S = 30.0
POLL_S = 0.05
# The bridge's --reconnect-limit (the brief's value): long enough for a daemon to
# start again, short enough that a broken reconnection fails a test.
RECONNECT_LIMIT_S = 20
SIM_FILE = "supply.json"  # the bench file's unit is "supply"
# The bench's load on CH1, as the daemon's simulator has it (the 2230 driver's).
SIM_LOADS = {"CH1": 10.0}
# A UUID4 in canonical form: the shape of a session token.
UUID4 = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
)
LOGGED_SESSION = re.compile(r"\bsession ([0-9a-f]{12})\b")


# The daemon


def write_bench(
    directory: Path,
    state_dir: Path,
    limits: Mapping[str, str] | None = None,
    *,
    scope: bool = False,
    meter: bool = False,
) -> Path:
    """The tests' bench file, with its unit and wiring_date as they are and
    ``state_dir`` set, as ``directory/bench.toml``. ``limits``, if given, replaces
    the fixture's limits table: each channel's inline table as TOML text, such as
    ``{"CH1": "{ volts = 5.5, amps = 0.5 }", ...}``, naming every channel.
    The scope and meter are independently optional."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "bench.toml"
    bench = FIXTURE.read_text()
    if limits is not None:
        bench = _with_limits(bench, limits)
    if scope:
        bench = f"{bench.rstrip()}\n\n{SCOPE_UNIT}"
    if meter:
        bench += "\n" + FIXTURE.with_name("meter.toml").read_text()
    path.write_text(f"state_dir = {json.dumps(str(state_dir))}\n\n{bench}")
    return path


def _with_limits(bench: str, limits: Mapping[str, str]) -> str:
    """``bench`` with the lines of its limits table, up to the blank line that ends
    it, replaced by one line per channel of ``limits``."""
    lines = bench.splitlines(keepends=True)
    start = lines.index(f"{LIMITS_HEADER}\n") + 1
    end = lines.index("\n", start)
    table = [f"{channel} = {table}\n" for channel, table in limits.items()]
    table.extend(line for line in lines[start:end] if line.startswith('"'))
    return "".join([*lines[:start], *table, *lines[end:]])


class Daemon:
    """A beamfindd process; its stdout and stderr go to files."""

    def __init__(
        self,
        process: subprocess.Popen,
        out: Path,
        err: Path,
        bench: Path | None = None,
    ) -> None:
        self.process = process
        self.out = out
        self.err = err
        self.bench = bench  # the bench file it was started on
        # How the fixture's stop at the end went: the exit status, and whether
        # SIGTERM wasn't enough.
        self.stopped_with: int | None = None
        self.killed = False

    def stderr(self) -> str:
        return self.err.read_text(errors="replace")

    def signal(self, signum: int) -> None:
        self.process.send_signal(signum)

    async def exited(self) -> int:
        """Its exit status, once it has exited (fails after PROCESS_S)."""
        with anyio.fail_after(PROCESS_S):
            while self.process.poll() is None:
                await anyio.sleep(POLL_S)
        return self.process.returncode

    def stop(self) -> tuple[int, bool]:
        """SIGTERM, then SIGKILL after STOP_S; reaped either way. The exit status,
        and whether SIGKILL was needed (a drain that hung), also kept as
        ``stopped_with`` and ``killed``."""
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(STOP_S)
            except subprocess.TimeoutExpired:
                self.killed = True
                self.process.kill()
        self.stopped_with = self.process.wait()
        return self.stopped_with, self.killed


def _spawn(
    command: list[str],
    environment: dict[str, str],
    cwd: Path,
    out: Path,
    err: Path,
    bench: Path | None = None,
) -> Daemon:
    """Start the daemon's process, its output going to ``out`` and ``err``;
    ``bench`` is the bench file it is given."""
    with out.open("wb") as stdout, err.open("wb") as stderr:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            env=environment,
            cwd=cwd,
        )
    return Daemon(process, out, err, bench)


async def control(socket_path: Path, op: str) -> dict:
    """A control request's one-line answer."""
    reader, writer = await asyncio.open_unix_connection(str(socket_path))
    try:
        writer.write(json.dumps({CONTROL_KEY: {"op": op}}).encode() + b"\n")
        await writer.drain()
        line = await reader.readline()
    finally:
        writer.close()
        with suppress(OSError):
            await writer.wait_closed()
    return json.loads(line)


async def answering(socket_path: Path, started: Daemon) -> None:
    """Wait until the daemon answers on its socket; fail if it exits first."""
    with anyio.fail_after(PROCESS_S):
        while True:
            if started.process.poll() is not None:
                pytest.fail(
                    f"the daemon exited with {started.process.returncode}:\n"
                    f"{started.stderr()}"
                )
            try:
                answer = await control(socket_path, "version")
            except OSError, ValueError:
                await anyio.sleep(POLL_S)
                continue
            if "version" in answer:
                return
            await anyio.sleep(POLL_S)


@pytest.fixture
def daemon(tmp_path, short_socket_path) -> Iterator[Callable[..., Awaitable[Daemon]]]:
    """``await daemon(state_dir, sim_dir, socket_path, kill_after=None)`` starts
    ``python -m beamfind.daemon --simulate --sim-state <sim_dir> --socket
    <socket_path> --config <bench file>`` and returns once its socket answers. Every
    daemon still running at the end is stopped and reaped; one that needed SIGKILL
    (its drain hung) or didn't exit 0 fails the test. A daemon the test itself ended
    is left to the test. It depends on ``short_socket_path`` so that the socket's
    folder is removed only after every daemon has stopped.

    Keyword-only options, each off by default:

    - ``limits``: the bench file's limits table, as ``write_bench`` takes it.
    - ``keep_bench``: start on the bench file as an earlier daemon (or the test)
      left it, rather than writing it afresh: a restart on the same file.
    - ``kill_before_rename`` and ``kill_after_rename``: the daemon SIGKILLs itself
      just before, or just after, its bench-file writer's rename
      (``KILL_BEFORE_RENAME_ENV``, ``KILL_AFTER_RENAME_ENV``).
    - ``meter`` adds the simulated DMM4020, fresh on every start.
    - ``scope``: the bench has the simulated scope too (``write_bench``). The
      scope's simulator keeps no state across daemons: a new one finds it fresh."""
    started: list[Daemon] = []
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    folder = tmp_path / "config"

    async def start(
        state_dir: Path,
        sim_dir: Path,
        socket_path: Path,
        kill_after: str | None = None,
        *,
        limits: Mapping[str, str] | None = None,
        keep_bench: bool = False,
        kill_before_rename: bool = False,
        kill_after_rename: bool = False,
        scope: bool = False,
        meter: bool = False,
    ) -> Daemon:
        if keep_bench:
            assert limits is None, "a kept bench file keeps its limits"
            assert not scope and not meter, "a kept bench file keeps its units"
            config = folder / "bench.toml"
            assert config.is_file(), f"no bench file to keep at {config}"
        else:
            config = write_bench(folder, state_dir, limits, scope=scope, meter=meter)
        environment = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("LISTEN_", "BEAMFIND_"))
        }
        environment["HOME"] = str(home)
        if kill_after is not None:
            environment[KILL_AFTER_ENV] = kill_after
        if kill_before_rename:
            environment[KILL_BEFORE_RENAME_ENV] = "1"
        if kill_after_rename:
            environment[KILL_AFTER_RENAME_ENV] = "1"
        command = [
            sys.executable,
            "-m",
            "beamfind.daemon",
            "--simulate",
            "--sim-state",
            str(sim_dir),
            "--socket",
            str(socket_path),
            "--config",
            str(config),
        ]
        number = len(started)
        started.append(
            _spawn(
                command,
                environment,
                tmp_path,
                tmp_path / f"daemon{number}.out",
                tmp_path / f"daemon{number}.err",
                config,
            )
        )
        await answering(socket_path, started[-1])
        return started[-1]

    yield start
    problems = []
    for number, running in enumerate(started):
        if running.process.poll() is not None:
            continue  # the test ended it, and checked how
        code, killed = running.stop()
        if killed:
            problems.append(
                f"daemon {number} was still running {STOP_S:g} s after SIGTERM (its"
                f" drain hung) and was killed; its log is {running.err}"
            )
        elif code != 0:
            problems.append(
                f"daemon {number} exited {code} on SIGTERM; its log is {running.err}"
            )
    assert not problems, "\n".join(problems)


# The bridge and its client


def bridged_client(
    socket_path: Path, mode: str, errlog: TextIO | None = None
) -> Client:
    """The SDK's Client over the real bridge on real stdio: ``Client(server=
    StdioServerParameters(...), mode=mode)``, whose transport is ``stdio_client``;
    it is given here with ``errlog``, the bridge's stderr (default: this process's)."""
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-I",
            "-m",
            "beamfind.bridge",
            "--socket",
            str(socket_path),
            "--reconnect-limit",
            str(RECONNECT_LIMIT_S),
        ],
    )
    return Client(stdio_client(params, errlog=errlog or sys.stderr), mode=mode)


def bridge_pids(socket_path: Path) -> list[int]:
    """The bridge processes running for ``socket_path``."""
    listing = subprocess.run(
        ["ps", "-A", "-o", "pid=", "-o", "args="],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    pids = []
    for line in listing.splitlines():
        pid, _, args = line.strip().partition(" ")
        words = args.split()
        if "beamfind.bridge" in words and str(socket_path) in words:
            pids.append(int(pid))
    return pids


class Bridges:
    """Bridged clients on one socket, each with its stderr in a file."""

    def __init__(self, tmp_path: Path, socket_path: Path) -> None:
        self.socket_path = socket_path
        self._dir = tmp_path
        self._logs: list[TextIO] = []
        self.log_paths: list[Path] = []

    def client(self, mode: str) -> Client:
        path = self._dir / f"bridge{len(self.log_paths)}.err"
        log = path.open("w")
        self._logs.append(log)
        self.log_paths.append(path)
        return bridged_client(self.socket_path, mode, errlog=log)

    def stderr(self, number: int) -> str:
        return self.log_paths[number].read_text(errors="replace")

    def close(self) -> list[int]:
        """Kill any bridge still running for the socket and close the logs; the IDs
        of those killed."""
        left = bridge_pids(self.socket_path)
        for pid in left:
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        for log in self._logs:
            log.close()
        return left


@pytest.fixture
def bridges(tmp_path, short_socket_path) -> Iterator[Bridges]:
    """``bridges.client(mode)``: a bridged Client on ``short_socket_path`` whose
    bridge's stderr is kept. At the end a bridge still running is killed, and fails
    the test (an orphan)."""
    made = Bridges(tmp_path, short_socket_path)
    try:
        yield made
    finally:
        left = made.close()
    assert not left, f"bridge processes were left running: {left}"


@pytest.fixture
def replies(monkeypatch) -> list[str]:
    """Every tool result the test's clients receive, as JSON, for the token check."""
    seen: list[str] = []
    call_tool = Client.call_tool

    async def recording(self: Client, *args, **kwargs):
        result = await call_tool(self, *args, **kwargs)
        seen.append(result.model_dump_json())
        return result

    monkeypatch.setattr(Client, "call_tool", recording)
    return seen


# The simulator, the journal and the audit log


def sim_state(sim_dir: Path) -> dict:
    """The simulated 2230's saved state (``received`` included): what the instrument
    holds, whatever the daemon believes."""
    return json.loads((sim_dir / SIM_FILE).read_text())


def power_cycle(sim_dir: Path) -> None:
    """Switch the simulated 2230 off and on while no daemon has it open: its state
    file is loaded, power-cycled (every output off, a new USB connection) and saved."""
    Sim2230(loads=SIM_LOADS, state_file=sim_dir / SIM_FILE).power_cycle()


def _records(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line]


def intents(state_dir: Path) -> list[dict]:
    """The intent journal's records (intents and outcomes), oldest first."""
    return _records(state_dir / INTENTS)


def audit(state_dir: Path) -> list[dict]:
    """The audit log's records, oldest first."""
    return _records(state_dir / AUDIT)


# Tokens


def session_ids(tmp_path: Path) -> set[str]:
    """Every session's public ID that the processes wrote down: the daemons' logs,
    the journal and the audit log."""
    found: set[str] = set()
    for path in tmp_path.rglob("daemon*.err"):
        found |= set(LOGGED_SESSION.findall(path.read_text(errors="replace")))
    for path in tmp_path.rglob(INTENTS):
        found |= {r["session_id"] for r in _records(path) if r.get("session_id")}
    for path in tmp_path.rglob(AUDIT):
        found |= {r["session_id"] for r in _records(path) if r.get("session_id")}
    return found


def assert_no_token(
    tmp_path: Path, sessions: Iterable[str], extra: Iterable[str] = ()
) -> None:
    """No file under ``tmp_path``, and no text in ``extra`` (the ``replies``), holds
    the token of any of ``sessions`` (public IDs) or of any session the processes
    wrote down (ruling R43). A token is a UUID4 whose public ID is the session's."""
    known = set(sessions) | session_ids(tmp_path)
    assert known, "no session to check for"
    texts = [
        path.read_text(errors="replace")
        for path in sorted(tmp_path.rglob("*"))
        if path.is_file()
    ]
    for number, text in enumerate([*texts, *extra]):
        leaked = [u for u in UUID4.findall(text) if public_id(u) in known]
        # Never print what leaked: it is a secret even in a test's report.
        assert not leaked, f"text {number} holds {len(leaked)} session token(s)"
