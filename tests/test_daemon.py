"""The daemon, beamfindd (Task 22): its command line, its socket, start-up, the
control operations and stopping on SIGTERM.

- **Subprocesses** run ``python -m beamfind.daemon`` as systemd would, with
  ``--simulate`` and a bench file under ``tmp_path`` (so its ``state_dir`` is there
  too), and with ``HOME`` inside ``tmp_path``, so nothing reaches the real
  ``~/.config``. An activated daemon is started through ``sh -c 'LISTEN_PID=$$
  LISTEN_FDS=1 exec "$@"'`` and a small shim that moves the passed socket to fd 3
  before it becomes the daemon: ``pass_fds`` keeps a descriptor's number, and ``sh``
  can't name a descriptor above 9 portably (dash can't).
- **In-process** tests serve the tests' supply-only bench, simulated on a fake clock
  (test_server's helpers), with ``serve_until_stopped``; the test sets its stop event
  where a SIGTERM would. Under the fake clock the drain passes in fake time, so tests
  let items finish before stopping.
- Sockets live at ``short_socket_path`` (macOS limits a socket's path to 104 bytes).
"""

import asyncio
import json
import logging
import os
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import tomllib
import uuid
from collections.abc import Callable, Iterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import anyio
import pytest
import test_server as srv
from conftest import LIMITS_2220, WIRING_2220, timed
from hello_fixture import bye_line, hello_line
from mcp import Client
from test_bench_tools import quarantine
from test_connection import new_token, ok, raw, request
from test_server import RESTARTING, settle, sim_on, text, wait_for

from beamfind import __version__, daemon
from beamfind.app import App
from beamfind.client import UnixSocketTransport
from beamfind.config import load_bench
from beamfind.connection import CONTROL_KEY
from beamfind.effects import Effect
from beamfind.journal import AUDIT, INTENTS, Journal, JournalError
from beamfind.words import UNTIL_SESSION_ENDS
from beamfind.workers import STOPPED_DURING_CALL, Health

pytestmark = pytest.mark.anyio

# test_server's fake clock fixture.
clock = srv.clock

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "deploy" / "bench.example.toml"
# The behavioural tests' bench file (the example's supply, a cap asked for on each
# channel); --check of the shipped example itself reads EXAMPLE.
FIXTURE = ROOT / "tests" / "fixtures" / "bench.toml"
DAEMON = [sys.executable, "-m", "beamfind.daemon"]
WAIT_S = srv.WAIT_S
PROCESS_S = 60.0  # real seconds to wait for a daemon process to start, answer or exit
ACTIVATED = "LISTEN_PID=$$ LISTEN_FDS=1"
# Run in the activated process: move the passed descriptor to fd 3 (unless it is there
# already, or none was passed: -1), then become the daemon. execv keeps the process,
# and with it LISTEN_PID.
SHIM = """\
import os, sys
fd = int(sys.argv[1])
if fd >= 0 and fd != 3:
    os.dup2(fd, 3)
    os.close(fd)
os.execv(sys.executable, [sys.executable, "-m", "beamfind.daemon", *sys.argv[2:]])
"""
CH1 = {"channels": {"CH1": {"volts": 5.0, "amps": 0.2, "enabled": True}}}
ON = timed(
    {
        "channels": ["CH1"],
        "expect": {"CH1": {"volts": 5.0, "amps": 0.2}},
        "timer_s": 600,
    }
)
RESERVE = {
    "instruments": ["supply"],
    "minutes": 60,
    "purpose": "a sweep",
    "label": "the bridge's sweep",
}
ARM = {
    "envelope": {"supply": {"CH1": {"volts": 5.0, "amps": 0.5}}},
    "minutes": 10,
    "label": "a grant for the tests",
}
DROP_IN = '''\
from beamfind.instruments.keithley2230 import Keithley2230


class Bench2230(Keithley2230):
    """The 2230's driver under another model name, as a drop-in file."""

    model = "dropin2230"
'''


# Bench files, processes and the socket


def write_bench(
    directory: Path, *, socket_path: Path | None = None, driver: str | None = None
) -> Path:
    """The tests' bench file as ``directory/config/bench.toml``, with its state_dir
    at ``directory/state`` (and ``socket_path``, if given). Drop-in drivers for it go
    in ``directory/config/instruments``."""
    head = [f"state_dir = {json.dumps(str(directory / 'state'))}"]
    if socket_path is not None:
        head.append(f"socket_path = {json.dumps(str(socket_path))}")
    body = FIXTURE.read_text()
    if driver is not None:
        assert 'driver = "keithley2230"' in body
        body = body.replace('driver = "keithley2230"', f"driver = {json.dumps(driver)}")
    config_dir = directory / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    path = config_dir / "bench.toml"
    path.write_text("\n".join(head) + "\n\n" + body)
    return path


def drop_in(config: Path, name: str, source: str) -> Path:
    """A drop-in driver file in the instruments folder beside ``config``."""
    folder = config.parent / "instruments"
    folder.mkdir(exist_ok=True)
    path = folder / name
    path.write_text(source)
    return path


def intents(state_dir: Path) -> list[dict]:
    """The intent journal's records, oldest first."""
    path = state_dir / INTENTS
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line]


def sent(state_dir: Path, command: str) -> bool:
    """Whether the audit log records ``command`` as sent to an instrument. A line
    the daemon is still writing is skipped."""
    path = state_dir / AUDIT
    if not path.exists():
        return False
    for line in path.read_text().splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if record.get("type") == "command" and record.get("command") == command:
            return True
    return False


class Daemon:
    """A beamfindd process; its output goes to files."""

    def __init__(self, process: subprocess.Popen, out: Path, err: Path) -> None:
        self.process = process
        self._out = out
        self._err = err

    def stdout(self) -> str:
        return self._out.read_text(errors="replace")

    def stderr(self) -> str:
        return self._err.read_text(errors="replace")

    def signal(self, signum: int) -> None:
        self.process.send_signal(signum)

    def wait(self) -> int:
        return self.process.wait(PROCESS_S)

    async def exited(self) -> int:
        with anyio.fail_after(PROCESS_S):
            while self.process.poll() is None:
                await anyio.sleep(0.02)
        return self.process.returncode


@pytest.fixture
def daemons(tmp_path) -> Iterator[Callable[..., Daemon]]:
    """Start beamfindd processes: ``start(*args, fd=None, activate=None, env=None,
    cwd=None)``. With ``activate`` (the shell's variable assignments, such as
    ``ACTIVATED``), it runs as an activated service with ``fd`` at fd 3. Each is
    killed at the end if it is still running."""
    started: list[Daemon] = []
    home = tmp_path / "home"
    home.mkdir()

    def start(
        *args: str,
        fd: int | None = None,
        activate: str | None = None,
        env: dict[str, str] | None = None,
        cwd: Path | None = None,
    ) -> Daemon:
        environment = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("LISTEN_", "BEAMFIND_TEST_"))
        }
        environment["HOME"] = str(home)
        environment.update(env or {})
        if activate is None:
            command = [*DAEMON, *args]
        else:
            command = [
                "/bin/sh",
                "-c",
                f'{activate} exec "$@"',
                "sh",
                sys.executable,
                "-c",
                SHIM,
                str(-1 if fd is None else fd),
                *args,
            ]
        out = tmp_path / f"daemon{len(started)}.out"
        err = tmp_path / f"daemon{len(started)}.err"
        with out.open("wb") as stdout, err.open("wb") as stderr:
            process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                env=environment,
                cwd=cwd or tmp_path,
                pass_fds=() if fd is None else (fd,),
            )
        started.append(Daemon(process, out, err))
        return started[-1]

    yield start
    for running in started:
        if running.process.poll() is None:
            running.process.kill()
            running.process.wait(PROCESS_S)


def listening(path: Path) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(str(path))
    sock.listen()
    return sock


def can_connect(path: Path) -> bool:
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(5.0)
    try:
        probe.connect(str(path))
    except OSError:
        return False
    finally:
        probe.close()
    return True


async def control(path: Path, request: dict | str) -> dict:
    """A control request's one-line answer; a string is ``{"op": <it>}``."""
    body = {"op": request} if isinstance(request, str) else request
    with anyio.fail_after(WAIT_S):
        reader, writer = await asyncio.open_unix_connection(str(path))
        try:
            writer.write(json.dumps({CONTROL_KEY: body}).encode() + b"\n")
            await writer.drain()
            line = await reader.readline()
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()
    return json.loads(line)


async def ready(path: Path, process: Daemon, *, idle: bool = True) -> None:
    """Wait until the daemon answers on ``path`` and, with ``idle``, until its
    start-up has ended and the bench is idle."""
    with anyio.fail_after(PROCESS_S):
        while True:
            if process.process.poll() is not None:
                pytest.fail(
                    f"the daemon exited with {process.process.returncode}:\n"
                    f"{process.stderr()}"
                )
            try:
                answer = await control(path, "idle")
            except OSError, ValueError:
                await anyio.sleep(0.05)
                continue
            if not idle or answer == {"idle": True}:
                return
            await anyio.sleep(0.05)


def client(path: Path, label: str) -> Client:
    """An MCP client on ``path``, in a session of its own named ``label``."""
    hello = {"session_token": str(uuid.uuid4()), "label": label}
    return Client(UnixSocketTransport(path, hello), mode="legacy")


# In-process serving


@pytest.fixture
def bench_app(tmp_path, clock) -> App:
    """The tests' supply-only bench (state under tmp_path), simulated on a fake
    clock; not started."""
    return App(
        srv.example(tmp_path),
        simulate=True,
        sims={"supply": sim_on(clock)},
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
    )


class Served:
    """An in-process daemon: ``stop`` stands for SIGTERM; ``code`` is its exit code
    once ``done`` is set."""

    def __init__(self) -> None:
        self.stop = anyio.Event()
        self.done = anyio.Event()
        self.code: int | None = None


def file_app(tmp_path: Path, clock) -> App:
    """The tests' supply-only bench as the daemon builds it, over its bench file
    (``write_bench``), simulated on a fake clock; not started."""
    path = write_bench(tmp_path)
    return daemon.build_app(
        path,
        drivers_dir=path.parent / daemon.DRIVERS_FOLDER,
        simulate=True,
        sims={"supply": sim_on(clock)},
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )


@asynccontextmanager
async def serving(
    app: App,
    path: Path,
    *,
    drain_s: float = srv.DRAIN_S,
    release: str = "dev",
    restartable: bool = False,
):
    """``serve_until_stopped`` over ``app`` on a socket at ``path`` until the block
    ends: then, unless the test stopped it, its items are let finish (fake time) and
    it is stopped as by SIGTERM."""
    listener = daemon.bind_socket(path)
    served = Served()

    async def run() -> None:
        try:
            served.code = await daemon.serve_until_stopped(
                app,
                listener,
                drain_s,
                served.stop,
                release=release,
                restartable=restartable,
            )
        finally:
            served.done.set()

    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(run)
            await wait_for(lambda: app.registry.frozen or served.done.is_set())
            try:
                yield served
            finally:
                if not served.stop.is_set():
                    with anyio.move_on_after(WAIT_S):
                        await settle(app)
                    served.stop.set()
    finally:
        listener.close()
        path.unlink(missing_ok=True)


# The command line


def test_check_mode(tmp_path, daemons):
    """--check builds the drivers, catalogs and registry and opens nothing: it prints
    the tool count and exits 0, from any working directory, creating no file. Here
    on the example bench file itself."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    process = daemons("--check", "--config", str(EXAMPLE), cwd=elsewhere)
    assert process.wait() == 0, process.stderr()
    example = load_bench(EXAMPLE).model_copy(update={"state_dir": tmp_path / "unused"})
    count = len(App(example).registry.specs())
    assert process.stdout().startswith(f"{count} tools")
    assert list(elsewhere.iterdir()) == []
    assert list((tmp_path / "home").iterdir()) == []
    assert not (tmp_path / "unused").exists()


@pytest.mark.parametrize(
    ("contents", "named"),
    [
        ("[units.supply\n", "line 1"),  # a syntax error: the file, then the line
        (
            'state_dir = "{state}"\n[units.supply]\ndriver = "keithley2230"\n',
            "units.supply.usb_serial",  # a content error: the field's path
        ),
        (None, "'nosuch'"),  # a unit naming a driver there isn't
    ],
)
def test_check_mode_bad_config_exits_2(tmp_path, capsys, contents, named):
    """A malformed bench file fails --check, naming the file and
    then the line or the field."""
    if contents is None:
        path = write_bench(tmp_path, driver="nosuch")
    else:
        path = tmp_path / "bench.toml"
        path.write_text(contents.replace("{state}", str(tmp_path / "state")))
    assert daemon.main(["--check", "--config", str(path)]) == 2
    err = capsys.readouterr().err
    assert str(path) in err
    assert named in err
    assert not (tmp_path / "state").exists()


def test_start_up_errors_keep_their_order_and_context(tmp_path, capsys, monkeypatch):
    """The bench file is read before the test-only variables are looked at, and a
    unit the App can't build is a start-up error naming the bench file."""
    monkeypatch.setenv(daemon.KILL_AFTER_ENV, "OUTPut:STATe")
    missing = tmp_path / "nowhere" / "bench.toml"
    assert daemon.main(["--check", "--config", str(missing)]) == 2
    err = capsys.readouterr().err
    assert f"{missing}: can't read it" in err
    assert "is ignored without --simulate" not in err

    path = write_bench(tmp_path, driver="nosuch")
    assert daemon.main(["--check", "--config", str(path)]) == 2
    err = capsys.readouterr().err
    ignored = err.index(f"{daemon.KILL_AFTER_ENV} is ignored without --simulate")
    assert ignored < err.index(f"can't start with {path}: instrument supply: ")


def limits_bench(tmp_path: Path, limits: dict[str, dict | None]) -> Path:
    """The tests' bench file with each channel in ``limits`` replacing its own
    limits table (None leaves the channel out), the wiring kept. A two-channel
    file's ``limits`` name CH1 and CH2 only."""

    def inline(table: dict) -> str:
        return (
            "{ " + ", ".join(f"{k} = {json.dumps(v)}" for k, v in table.items()) + " }"
        )

    head, _, rest = FIXTURE.read_text().partition("[units.supply.limits]\n")
    _, _, wiring = rest.partition("\n\n")
    lines = [f"{name} = {inline(table)}" for name, table in limits.items() if table]
    lines.extend(f'"{name}" = {{ volts = 0, amps = 0 }}' for name in ("V1+V2", "I1+I2"))
    if "CH3" not in limits:
        wiring = "\n".join(w for w in wiring.splitlines() if not w.startswith("CH3"))
    path = tmp_path / "bench.toml"
    path.write_text(
        f"state_dir = {json.dumps(str(tmp_path / 'state'))}\n{head}"
        "[units.supply.limits]\n" + "\n".join(lines) + f"\n\n{wiring}\n"
    )
    return path


# The fixture's limits on each layout (ids as the mutation check names them).
LIMITS_BY_LAYOUT = {
    "2230": {
        "CH1": {"volts": 12.0, "amps": 1.0, "supply_volts_cap": True},
        "CH2": {"volts": 6.0, "amps": 0.1, "supply_volts_cap": True},
        "CH3": {"volts": 0.0, "amps": 0.1, "supply_volts_cap": True},
    },
    "2220": {
        "CH1": {"volts": 12.0, "amps": 1.0, "supply_volts_cap": True},
        "CH2": {"volts": 6.0, "amps": 0.1, "supply_volts_cap": True},
    },
}
WHERE = "units.supply.limits.CH1"
# Each bad CH1, and what --check's refusal must name: the field, as its path in the
# file, or for a channel left out, that channel and both layouts' channel sets.
LIMIT_ERRORS = {
    "no-volts": ({"amps": 1.0}, [f"{WHERE}.volts"]),
    "no-amps": ({"volts": 12.0}, [f"{WHERE}.amps"]),
    "no-channel": (
        None,
        [
            "units.supply.limits:",
            "CH1 and CH2 (a 2220)",
            "CH1, CH2 and CH3 (a 2230)",
            "leaving out CH1",
        ],
    ),
    "None-spelled": ({"volts": "None", "amps": 1.0}, [f"{WHERE}.volts", '"none"']),
    "amps-cap": (
        {"volts": 12.0, "amps": 1.0, "supply_amps_cap": False},
        [f"{WHERE}.supply_amps_cap"],
    ),
    "cap-on-none": (
        {"volts": "none", "amps": 1.0, "supply_volts_cap": True},
        [f"{WHERE}.supply_volts_cap"],
    ),
    "above-rating": ({"volts": 12.0, "amps": 2.0}, [f"{WHERE}.amps", "1.5 A"]),
    "unknown-key": ({"volts": 12.0, "amps": 1.0, "volt": 5.0}, [f"{WHERE}.volt:"]),
}


@pytest.mark.parametrize("case", list(LIMIT_ERRORS))
@pytest.mark.parametrize("layout", ["2230", "2220"])
def test_limit_errors_name_the_field(tmp_path, capsys, layout, case):
    """§7.3: beamfindd --check refuses each mistake in a channel's limits, naming
    where it is: a missing volts, amps or channel is never taken as "none", so a
    typo can't drop protection; "none" has one spelling; the 2220/2230 has no
    current cap; a cap needs a number; a limit stays within the channel's rating;
    and an unknown key is refused. On both layouts."""
    table, named = LIMIT_ERRORS[case]
    path = limits_bench(tmp_path, LIMITS_BY_LAYOUT[layout] | {"CH1": table})
    code = daemon.main(["--check", "--config", str(path)])
    err = capsys.readouterr().err
    assert code == 2 and all(part in err for part in named), err
    assert str(path) in err


def test_check_lists_quantities_without_limits(tmp_path, capsys):
    """§7.3: --check lists the quantities whose limit is "none", which only the
    channel's rating bounds."""
    limits = LIMITS_BY_LAYOUT["2230"] | {"CH2": {"volts": "none", "amps": "none"}}
    path = limits_bench(tmp_path, limits)
    assert daemon.main(["--check", "--config", str(path)]) == 0
    out = capsys.readouterr().out
    first, *rest = out.splitlines()
    assert first.endswith(f"from {path}")
    assert rest == [
        "without limits (only their ratings bound them): supply CH2 volts, amps"
    ]
    limits |= {"CH3": {"volts": 0.0, "amps": "none"}}
    assert (
        daemon.main(["--check", "--config", str(limits_bench(tmp_path, limits))]) == 0
    )
    both = "supply CH2 volts, amps; supply CH3 amps"
    assert capsys.readouterr().out.splitlines()[1:] == [
        f"without limits (only their ratings bound them): {both}"
    ]
    # With every limit a number, only the count.
    path = limits_bench(tmp_path, LIMITS_BY_LAYOUT["2230"])
    assert daemon.main(["--check", "--config", str(path)]) == 0
    assert len(capsys.readouterr().out.splitlines()) == 1


@pytest.fixture
def never_serves(monkeypatch) -> None:
    """A start that should have been refused ends at once with exit 0, rather than
    serving for ever."""

    async def served(*args) -> int:
        return daemon.EXIT_OK

    monkeypatch.setattr(daemon, "_service", served)


@pytest.mark.parametrize("mode", [["--check"], ["--simulate"]])
@pytest.mark.usefixtures("never_serves")
def test_missing_config_exits_2(tmp_path, capsys, short_socket_path, mode):
    """A missing bench file is a ConfigError, "can't read it"; the
    daemon never falls back to the example, and binds nothing."""
    missing = tmp_path / "nowhere" / "bench.toml"
    args = [*mode, "--config", str(missing), "--socket", str(short_socket_path)]
    assert daemon.main(args) == 2
    err = capsys.readouterr().err
    assert f"{missing}: can't read it" in err
    assert "example" not in err
    assert not short_socket_path.exists()


@pytest.mark.parametrize("mode", ["--check", "--simulate"])
@pytest.mark.usefixtures("never_serves")
def test_the_default_config_is_in_the_home_folder(
    tmp_path, monkeypatch, capsys, short_socket_path, mode
):
    """It is never the shipped example instead, and the folder isn't made."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    assert daemon.main([mode, "--socket", str(short_socket_path)]) == 2
    err = capsys.readouterr().err
    assert f"{home / '.config' / 'beamfind' / 'bench.toml'}: can't read it" in err
    assert not home.exists() and not short_socket_path.exists()


def test_bad_options_exit_2(tmp_path, capsys):
    config = write_bench(tmp_path)
    for args in (
        ["--sim-state", str(tmp_path / "sim")],  # --sim-state needs --simulate
        ["--drain-s", "-1"],
        ["--drain-s", "nan"],
        ["--drain-s", "inf"],
    ):
        with pytest.raises(SystemExit) as exited:
            daemon.main([*args, "--check", "--config", str(config)])
        assert exited.value.code == 2
    assert not (tmp_path / "state").exists()


def test_print_permissions_lists_no_marked_tool(tmp_path, capsys):
    config = write_bench(tmp_path)
    assert daemon.main(["--print-permissions", "--config", str(config)]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert list(printed) == ["permissions"]
    assert list(printed["permissions"]) == ["allow"]
    allow = printed["permissions"]["allow"]
    specs = App(load_bench(config)).registry.specs()
    assert allow == [f"mcp__beamfind__{s.name}" for s in specs if not s.marked]
    marked = {f"mcp__beamfind__{s.name}" for s in specs if s.marked}
    assert {"mcp__beamfind__supply_output_on", "mcp__beamfind__bench_arm"} <= marked
    assert not marked & set(allow)
    assert "mcp__beamfind__*" not in allow
    assert not (tmp_path / "state").exists()  # it created nothing


def test_a_drop_in_driver_is_loaded(tmp_path, capsys):
    """Design 6: drivers dropped into the instruments folder beside the bench file
    (on the laptop ~/.config/beamfind/instruments/) are loaded."""
    config = write_bench(tmp_path, driver="dropin2230")
    assert daemon.main(["--check", "--config", str(config)]) == 2
    assert "'dropin2230'" in capsys.readouterr().err  # not without the file
    drop_in(config, "bench2230.py", DROP_IN)
    checked = daemon.main(["--check", "--config", str(config)])
    assert checked == 0, capsys.readouterr().err
    assert "1 instrument(s) (supply)" in capsys.readouterr().out
    assert daemon.main(["--print-permissions", "--config", str(config)]) == 0
    allow = json.loads(capsys.readouterr().out)["permissions"]["allow"]
    assert "mcp__beamfind__supply_status" in allow


@pytest.mark.usefixtures("never_serves")
def test_a_broken_drop_in_driver_fails_start_up(tmp_path, capsys, short_socket_path):
    config = write_bench(tmp_path)
    broken = drop_in(config, "broken.py", "raise RuntimeError('broken on purpose')\n")
    for mode in (["--check"], ["--simulate", "--socket", str(short_socket_path)]):
        assert daemon.main([*mode, "--config", str(config)]) == 2
        err = capsys.readouterr().err
        assert str(broken) in err
        assert "broken on purpose" in err
    assert not short_socket_path.exists()
    assert not (tmp_path / "state").exists()  # nothing was started


# The socket: activated


async def test_adopts_a_bound_listening_socket(tmp_path, daemons, short_socket_path):
    """Activated, it serves on systemd's socket at fd 3; once it has exited the
    socket file is still there and still listening: never unlinked or shut down."""
    config = write_bench(tmp_path)
    listener = listening(short_socket_path)
    try:
        process = daemons(
            "--simulate",
            "--config",
            str(config),
            fd=listener.fileno(),
            activate=ACTIVATED,
        )
        await ready(short_socket_path, process, idle=False)
        async with client(short_socket_path, "adoption") as c:
            names = {tool.name for tool in (await c.list_tools()).tools}
        assert {"bench_status", "bench_safe", "supply_status"} <= names
        process.signal(signal.SIGTERM)
        assert await process.exited() == 0, process.stderr()
        assert stat.S_ISSOCK(short_socket_path.lstat().st_mode)
        assert can_connect(short_socket_path)
    finally:
        listener.close()


def test_adoption_takes_fd_3_and_cleans_the_environment(short_socket_path):
    listener = listening(short_socket_path)
    fd = os.dup(listener.fileno())
    os.set_inheritable(fd, True)
    environ = {
        "LISTEN_PID": str(os.getpid()),
        "LISTEN_FDS": "1",
        "LISTEN_FDNAMES": "beamfind.socket",
        "PATH": "/usr/bin",
    }
    adopted = daemon.adopt_socket(environ, fd)
    try:
        assert adopted.fileno() == fd
        assert adopted.family == socket.AF_UNIX
        assert adopted.type == socket.SOCK_STREAM
        assert not os.get_inheritable(fd)  # close-on-exec
        assert environ == {"PATH": "/usr/bin"}
    finally:
        adopted.close()
        listener.close()


@pytest.mark.parametrize(
    ("pid", "fds", "named"),
    [
        ("1", "1", "LISTEN_PID"),  # another process's
        ("", "1", "LISTEN_PID"),
        ("{pid}", None, "LISTEN_FDS"),
        ("{pid}", "0", "LISTEN_FDS"),
        ("{pid}", "2", "LISTEN_FDS"),
        ("{pid}", " 1", "LISTEN_FDS"),
    ],
)
@pytest.mark.usefixtures("never_serves")
def test_activation_variables_are_checked(
    tmp_path, monkeypatch, capsys, short_socket_path, pid, fds, named
):
    """Checked before fd 3 is looked at: the exit is 2, naming the variable, and the
    daemon never binds a socket of its own."""
    monkeypatch.setenv("LISTEN_PID", pid.format(pid=os.getpid()))
    if fds is None:
        monkeypatch.delenv("LISTEN_FDS", raising=False)
    else:
        monkeypatch.setenv("LISTEN_FDS", fds)
    config = write_bench(tmp_path)
    args = ["--simulate", "--config", str(config), "--socket", str(short_socket_path)]
    assert daemon.main(args) == 2
    assert named in capsys.readouterr().err
    assert not short_socket_path.exists()
    assert not (tmp_path / "state").exists()


async def test_bad_activation_exits_2_without_binding(
    tmp_path, daemons, short_socket_path
):
    config = write_bench(tmp_path)
    listener = listening(short_socket_path)
    own = short_socket_path.with_name("own.sock")
    try:
        process = daemons(
            "--simulate",
            "--config",
            str(config),
            "--socket",
            str(own),
            fd=listener.fileno(),
            activate="LISTEN_PID=$$ LISTEN_FDS=2",
        )
        assert await process.exited() == 2
        assert "LISTEN_FDS" in process.stderr()
        assert not own.exists()
        assert can_connect(short_socket_path)  # systemd's socket is untouched
    finally:
        listener.close()


@pytest.mark.parametrize("kind", ["socketpair", "datagram", "file", "closed"])
async def test_socketpair_refused_as_activation_socket(
    tmp_path, daemons, short_socket_path, kind
):
    """fd 3 must be a listening AF_UNIX stream socket: a connected socketpair end, a
    datagram socket, a file or no descriptor at all is refused with exit 2."""
    config = write_bench(tmp_path)
    keep: list = []
    if kind == "socketpair":
        keep = list(socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM))
        fd = keep[0].fileno()
    elif kind == "datagram":
        keep = [socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)]
        keep[0].bind(str(short_socket_path.with_name("dgram.sock")))
        fd = keep[0].fileno()
    elif kind == "file":
        keep = [(tmp_path / "not-a-socket").open("w")]
        fd = keep[0].fileno()
    else:
        fd = None
    try:
        process = daemons(
            "--simulate",
            "--config",
            str(config),
            "--socket",
            str(short_socket_path),
            fd=fd,
            activate=ACTIVATED,
        )
        assert await process.exited() == 2
        assert "fd 3" in process.stderr()
        assert not short_socket_path.exists()
    finally:
        for item in keep:
            item.close()


# The socket: standalone


async def test_standalone_socket_is_0600(tmp_path, daemons, short_socket_path):
    """Its folder is made 0700 and the socket is 0600 (bound under umask 0o177);
    it is removed when the daemon stops."""
    path = short_socket_path.parent / "run" / "mcp.sock"
    config = write_bench(tmp_path)
    process = daemons("--simulate", "--config", str(config), "--socket", str(path))
    await ready(path, process, idle=False)
    assert stat.S_ISSOCK(path.lstat().st_mode)
    assert stat.S_IMODE(path.lstat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    process.signal(signal.SIGTERM)
    assert await process.exited() == 0, process.stderr()
    assert not path.exists()


async def test_standalone_socket_from_the_bench_file(
    tmp_path, daemons, short_socket_path
):
    path = short_socket_path.parent / "run" / "mcp.sock"  # its folder is made
    config = write_bench(tmp_path, socket_path=path)
    process = daemons("--simulate", "--config", str(config))
    await ready(path, process, idle=False)
    assert stat.S_IMODE(path.lstat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert (await control(path, "version"))["version"] == __version__
    process.signal(signal.SIGTERM)
    assert await process.exited() == 0, process.stderr()
    assert not path.exists()


@pytest.mark.usefixtures("never_serves")
def test_no_socket_named_anywhere_exits_2(tmp_path, capsys):
    config = write_bench(tmp_path)
    assert daemon.main(["--simulate", "--config", str(config)]) == 2
    err = capsys.readouterr().err
    assert "--socket" in err
    assert "socket_path" in err
    assert not (tmp_path / "state").exists()


def test_a_socket_in_use_fails_start_up(tmp_path, capsys, short_socket_path):
    """Another service listening on the path: exit 2, and its socket is left alone."""
    other = listening(short_socket_path)
    try:
        config = write_bench(tmp_path)
        args = [
            "--simulate",
            "--config",
            str(config),
            "--socket",
            str(short_socket_path),
        ]
        assert daemon.main(args) == 2
        err = capsys.readouterr().err
        assert str(short_socket_path) in err
        assert "in use" in err
        assert can_connect(short_socket_path)
        assert not (tmp_path / "state").exists()
    finally:
        other.close()


async def test_the_real_service_requires_boottime_even_without_a_generator(
    tmp_path, short_socket_path, monkeypatch, caplog, clock
):
    monkeypatch.delattr(time, "CLOCK_BOOTTIME", raising=False)

    def no_state(app):
        pytest.fail("the real service opened its state without CLOCK_BOOTTIME")

    path = write_bench(tmp_path)
    app = daemon.build_app(path, drivers_dir=path.parent / daemon.DRIVERS_FOLDER)
    assert not app.simulate and set(app.drivers) == {"supply"}
    assert app.monotonic is time.monotonic and app.boot is None
    assert "CLOCK_BOOTTIME" in caplog.text and "cannot start" in caplog.text
    caplog.clear()
    with monkeypatch.context() as patch:
        # The refusal comes before any state, scan or device is opened.
        patch.setattr(App, "_open_state", no_state)
        async with serving(app, short_socket_path) as served:
            pass
    assert served.code == daemon.EXIT_START
    assert "CLOCK_BOOTTIME" in caplog.text and "suspend" in caplog.text
    assert not app.workers and not app.config.state_dir.exists()

    # The App's own rule is unchanged: without the daemon's choice, a simulated
    # App on the system clocks still refuses.
    state = tmp_path / "without-clock"
    bare = App(srv.example(state), simulate=True)
    assert bare.boot is None
    with pytest.raises(RuntimeError, match="CLOCK_BOOTTIME"):
        await bare.start()
    assert not state.exists()

    # The injected test clock still works on hosts without CLOCK_BOOTTIME.
    fake = file_app(tmp_path, clock)
    async with serving(fake, short_socket_path) as simulated:
        await settle(fake)
        assert fake.boot == clock.monotonic
    assert simulated.code == daemon.EXIT_OK


async def test_a_simulated_daemon_without_boottime_starts_and_arms(
    tmp_path, short_socket_path, monkeypatch
):
    monkeypatch.delattr(time, "CLOCK_BOOTTIME", raising=False)
    path = write_bench(tmp_path)
    app = daemon.build_app(
        path, drivers_dir=path.parent / daemon.DRIVERS_FOLDER, simulate=True
    )
    # Nothing real is energized in simulation, so the monotonic clock serves.
    assert app.monotonic is time.monotonic and app.boot is time.monotonic
    async with serving(app, short_socket_path) as served:
        await settle(app)
        assert app.arming.counts_sleep
        async with client(short_socket_path, "arming") as c:
            armed = await c.call_tool("bench_arm", ARM)
            assert not armed.is_error, text(armed)
    assert served.code == daemon.EXIT_OK


async def test_a_custom_clock_can_start_without_boot_or_a_generator(
    tmp_path, clock, monkeypatch
):
    monkeypatch.delattr(time, "CLOCK_BOOTTIME", raising=False)
    app = App(
        srv.example(tmp_path),
        simulate=True,
        monotonic=clock.monotonic,
        boot=None,
        sleep=clock.sleep,
        wall=clock.wall,
    )
    async with srv.running(app):
        assert app.boot is None and not app.arming.counts_sleep


async def test_a_state_folder_it_cant_use_fails_start_up(
    tmp_path, daemons, short_socket_path
):
    """app.start() can't create the state folder (a file is in its place): exit 2,
    saying why, with the socket removed and nothing started."""
    config = write_bench(tmp_path)
    (tmp_path / "state").write_text("not a folder")
    process = daemons(
        "--simulate", "--config", str(config), "--socket", str(short_socket_path)
    )
    assert await process.exited() == 2
    err = process.stderr()
    assert "couldn't start" in err
    assert str(tmp_path / "state") in err
    assert not short_socket_path.exists()
    assert (tmp_path / "state").read_text() == "not a folder"


def test_a_stale_socket_file_is_replaced_and_nothing_else(short_socket_path):
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(short_socket_path))
    stale.close()  # its file stays, with nothing listening
    sock = daemon.bind_socket(short_socket_path)
    try:
        assert can_connect(short_socket_path)
        assert stat.S_IMODE(short_socket_path.lstat().st_mode) == 0o600
    finally:
        sock.close()
        short_socket_path.unlink()
    plain = short_socket_path.with_name("plain")
    plain.write_text("keep me")
    with pytest.raises(daemon.StartError, match="isn't a socket"):
        daemon.bind_socket(plain)
    assert plain.read_text() == "keep me"


# Stopping


async def test_sigterm_drains(tmp_path, daemons, short_socket_path):
    """SIGTERM with a committed supply_output_on in flight (ruling R50): the call
    finishes and its outcome is journaled done; during the drain a call is refused as
    restarting, and bench_safe still runs (ruling R36); then the daemon exits 0."""
    config = write_bench(tmp_path)
    sim_dir = tmp_path / "sim"
    path = short_socket_path
    process = daemons(
        "--simulate",
        "--sim-state",
        str(sim_dir),
        "--config",
        str(config),
        "--socket",
        str(path),
    )
    await ready(path, process)
    state = tmp_path / "state"
    results = {}
    async with (
        client(path, "turning on") as a,
        client(path, "bench_safe") as b,
        client(path, "during the drain") as c,
    ):
        configured = await a.call_tool("supply_configure", CH1)
        assert not configured.is_error, text(configured)

        async def turn_on() -> None:
            results["on"] = await a.call_tool("supply_output_on", ON)

        async def safe() -> None:
            results["safe"] = await b.call_tool("bench_safe", {})

        async with anyio.create_task_group() as tg:
            tg.start_soon(turn_on)
            # Past its point of no return: OUTPUT ON is sent only once the check
            # after the intent's sync has passed. A signal that lands during that
            # sync gets the commit refused instead, as it should; a slow disk made
            # waiting for the intent alone land there (a laptop, 2026-12-12). Its
            # readbacks (MEASURE, about 0.66 s each) keep it running after this.
            await wait_for(lambda: sent(state, "OUTPUT ON"), PROCESS_S)
            process.signal(signal.SIGTERM)
            await anyio.sleep(0.2)  # the daemon takes the signal
            tg.start_soon(safe)
            results["refused"] = await c.call_tool("bench_status", {})
    assert await process.exited() == 0, process.stderr()
    refused = results["refused"]
    assert refused.is_error and text(refused) == RESTARTING
    assert not results["on"].is_error, text(results["on"])
    assert not results["safe"].is_error, text(results["safe"])
    assert results["safe"].structured_content["all_off"] is True
    records = intents(state)
    [intent] = [r for r in records if r["type"] == "intent"]
    [outcome] = [r for r in records if r["type"] == "outcome"]
    assert outcome["op_id"] == intent["op_id"]
    assert outcome["status"] == "done"
    sim = json.loads((sim_dir / "supply.json").read_text())
    assert sim["received"].count("OUTPUT ON") == 1
    assert sim["master"] is False  # bench_safe turned it off during the drain
    assert "every committed sequence finished" in process.stderr()


async def test_sigterm_with_a_stuck_sequence_exits_1_and_journals_unknown(
    tmp_path, daemons, short_socket_path
):
    """The simulator stalls just after the commit's write; a 1 s drain ends with the
    sequence still running: its outcome is journaled as unknown, its caller is told,
    and the daemon says so and exits 1."""
    config = write_bench(tmp_path)
    path = short_socket_path
    process = daemons(
        "--simulate",
        "--drain-s",
        "1",
        "--config",
        str(config),
        "--socket",
        str(path),
        env={"BEAMFIND_TEST_STALL_AFTER": "OUTPUT ON"},
    )
    await ready(path, process)
    state = tmp_path / "state"
    results: dict = {}
    async with client(path, "stuck") as a:
        configured = await a.call_tool("supply_configure", CH1)
        assert not configured.is_error, text(configured)

        async def turn_on() -> None:
            results["on"] = await a.call_tool("supply_output_on", ON)

        async with anyio.create_task_group() as tg:
            tg.start_soon(turn_on)
            # Once OUTPUT ON is sent, the sequence is past its commit and stalls
            # in the simulator (see test_sigterm_drains on waiting for the intent).
            await wait_for(lambda: sent(state, "OUTPUT ON"), PROCESS_S)
            process.signal(signal.SIGTERM)
    assert await process.exited() == 1
    on = results["on"]
    assert on.is_error
    assert "unknown" in text(on)
    records = intents(state)
    [intent] = [r for r in records if r["type"] == "intent"]
    [outcome] = [r for r in records if r["type"] == "outcome"]
    assert outcome["op_id"] == intent["op_id"]
    assert outcome["status"] == "unknown"
    assert outcome["detail"] == {"reason": STOPPED_DURING_CALL}
    err = process.stderr()
    # The daemon's own line claims nothing of the journal. The worker's reason does.
    assert "stopped with work unfinished: supply: supply_output_on (" in err
    assert "journaled as unknown" in err
    assert intent["op_id"] in err


async def test_sigterm_during_start_up(tmp_path, daemons, short_socket_path):
    """A SIGTERM as soon as the socket is bound: exit 0, the socket removed, and
    nothing journaled."""
    config = write_bench(tmp_path)
    process = daemons(
        "--simulate", "--config", str(config), "--socket", str(short_socket_path)
    )
    with anyio.fail_after(PROCESS_S):
        while not short_socket_path.exists():
            assert process.process.poll() is None, process.stderr()
            await anyio.sleep(0.005)
    process.signal(signal.SIGTERM)
    assert await process.exited() == 0, process.stderr()
    assert not short_socket_path.exists()
    assert intents(tmp_path / "state") == []


async def test_a_call_in_flight_at_the_stop_gets_its_reply(
    bench_app, short_socket_path
):
    """Once drained, the daemon waits for the calls still in flight to be answered
    before it closes the connections, so a client hears how its call ended."""
    app = bench_app
    sim = app.sims["supply"]
    results = {}
    async with serving(app, short_socket_path) as served:
        await settle(app)
        mark = len(sim.received)
        held = sim.hold_next("MEASURE")
        try:
            async with client(short_socket_path, "reading") as c:

                async def status() -> None:
                    results["status"] = await c.call_tool("supply_status", {})

                async with anyio.create_task_group() as tg:
                    tg.start_soon(status)
                    # Held at the instrument. A call only registered, or queued, is
                    # refused by the drain as the service restarts.
                    await wait_for(
                        lambda: any(
                            m.startswith("MEASURE") for m in sim.received[mark:]
                        )
                    )
                    assert "supply_status" in app.calls  # the stop waits for these
                    served.stop.set()
                    await wait_for(lambda: app.draining)
                    # Longer than the 0.1 s every stop leaves for its replies, so
                    # only the wait for the calls in flight covers it.
                    await anyio.sleep(0.3)
                    held.set()
        finally:
            held.set()
        await served.done.wait()
    assert served.code == 0
    assert not results["status"].is_error, text(results["status"])


async def test_an_open_listen_request_holds_nothing_up(
    bench_app, short_socket_path, monkeypatch
):
    """A listen request never ends by itself. With one open the bench is still idle,
    a goodbye ends its connection and leaves no grant, bench_safe runs in the drain,
    and the stop doesn't wait."""
    monkeypatch.setenv(daemon.TOOL_LIST_NOTICE_ENV, "1")
    app, era = bench_app, "2026-07-28"
    kinds = {"notifications": {"toolsListChanged": True}}
    draining, stop = anyio.Event(), app.stop

    async def held_stop(drain_s: float) -> bool:
        app.draining = True
        await draining.wait()
        return await stop(drain_s)

    @asynccontextmanager
    async def listening(token: str):
        first = hello_line(token, "bridge")
        async with raw(short_socket_path, first=first, initialize=False) as r:
            await r.send(request("listen", "subscriptions/listen", kinds, era))
            acknowledged = json.loads(await r.line())
            assert acknowledged["method"].endswith("/acknowledged"), acknowledged
            yield r

    async def ended(r) -> None:
        with anyio.fail_after(daemon.REPLY_S / 2):  # a call in flight gets REPLY_S
            while await r.line() is not None:
                pass

    async with serving(app, short_socket_path) as served:
        await settle(app)
        token = new_token()
        async with listening(token) as r:
            assert await control(short_socket_path, "idle") == {"idle": True}
            await ok(r.call("bench_arm", ARM, era))
            assert app.arming.active(token) is not None
            await r.send(bye_line(token))
            await ended(r)
            assert app.arming.active(token) is None
        async with listening(new_token()) as r:
            monkeypatch.setattr(app, "stop", held_stop)
            served.stop.set()
            await wait_for(lambda: app.draining)
            try:
                stopped = await ok(r.call("bench_safe", era=era))
                assert stopped["structuredContent"]["all_off"] is True
            finally:
                draining.set()
            await ended(r)
        await served.done.wait()
    assert served.code == 0


async def test_an_item_that_couldnt_be_checked_isnt_called_journaled(
    bench_app, short_socket_path, monkeypatch, caplog
):
    """worker.stop is False for an item it couldn't check within the drain (its lock
    held by a commit whose authorize hangs; since F4 the intent's sync doesn't hold
    it): nothing was journaled for it, so the daemon exits 1 without claiming its
    outcome is journaled as unknown."""
    app = bench_app
    syncing, release = threading.Event(), threading.Event()
    results = {}
    caplog.set_level(logging.INFO)
    try:
        async with serving(app, short_socket_path, drain_s=0.5) as served:
            await settle(app)
            worker = app.workers["supply"]
            authorize = worker._authorize

            def hung_authorize(*args, **kwargs):
                syncing.set()
                release.wait(WAIT_S)
                return authorize(*args, **kwargs)

            monkeypatch.setattr(worker, "_authorize", hung_authorize)
            async with client(short_socket_path, "hung") as c:
                configured = await c.call_tool("supply_configure", CH1)
                assert not configured.is_error, text(configured)

                async def turn_on() -> None:
                    results["on"] = await c.call_tool("supply_output_on", ON)

                async with anyio.create_task_group() as tg:
                    tg.start_soon(turn_on)
                    await wait_for(syncing.is_set)
                    served.stop.set()
                    await served.done.wait()
    finally:
        release.set()
        await wait_for(lambda: app.workers["supply"]._exited.is_set())
    assert served.code == 1
    assert results["on"].is_error
    assert "couldn't check" in text(results["on"])
    assert "couldn't check" in app.unfinished["supply"]
    messages = [record.getMessage() for record in caplog.records]
    assert any("couldn't check" in m for m in messages)
    assert not any("journaled as unknown" in m for m in messages)


# Control operations


async def test_drain_if_idle(bench_app, short_socket_path):
    """Idle: it answers so and drains in one step; a later call is refused, but
    bench_safe still runs (ruling R36)."""
    app = bench_app
    async with serving(app, short_socket_path) as served:
        await settle(app)
        assert await control(short_socket_path, "drain_if_idle") == {"idle": True}
        assert app.draining
        async with client(short_socket_path, "after the drain") as c:
            refused = await c.call_tool("supply_status", {})
            safe = await c.call_tool("bench_safe", {})
        assert refused.is_error and text(refused) == RESTARTING
        assert not safe.is_error, text(safe)
        assert safe.structured_content["all_off"] is True
    assert served.code == 0


async def test_drain_if_idle_with_a_lease_held(bench_app, short_socket_path):
    app = bench_app
    async with serving(app, short_socket_path):
        await settle(app)
        async with client(short_socket_path, "the bridge") as c:
            reserved = await c.call_tool("bench_reserve", RESERVE)
            assert not reserved.is_error, text(reserved)
            answer = await control(short_socket_path, "drain_if_idle")
            assert answer["idle"] is False
            assert any(
                reason.startswith("supply:") and "the bridge's sweep" in reason
                for reason in answer["reasons"]
            ), answer
            assert not app.draining
            later = await c.call_tool("supply_status", {})
            assert not later.is_error, text(later)


async def test_an_earlier_instances_incomplete_intent_is_still_idle(
    bench_app, short_socket_path, tmp_path
):
    """An intent a previous instance left without an outcome doesn't keep the bench
    busy (no later instance writes it) once every output reads off; bench_status
    still reports it."""
    app = bench_app
    journal = Journal(tmp_path)
    op_id = journal.new_op_id()
    journal.intent(
        op_id,
        session=None,
        label="supply_output_on",
        unit="supply",
        generation=1,
        effect=Effect.ENERGIZE,
        route="prompt",
        grant_id=None,
        channels=["CH1"],
        values={"CH1": {"volts": 5.0, "amps": 0.2}},
        detail={},
    )
    async with serving(app, short_socket_path):
        await settle(app)
        async with client(short_socket_path, "looking") as c:
            status = await c.call_tool("bench_status", {})
        [incomplete] = status.structured_content["incomplete"]
        assert incomplete["op_id"] == op_id
        assert incomplete["from_earlier_run"] is True
        assert await control(short_socket_path, "drain_if_idle") == {"idle": True}


async def test_an_output_left_on_is_busy(tmp_path, clock, short_socket_path):
    """An output found on (left by an earlier instance, or the front panel) is the
    driver's busy reason."""
    sim = sim_on(clock)
    sim.panel_enable("CH1", True)
    sim.panel_press_output()
    app = App(
        srv.example(tmp_path),
        simulate=True,
        sims={"supply": sim},
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
    )
    async with serving(app, short_socket_path):
        await settle(app)
        answer = await control(short_socket_path, "drain_if_idle")
        assert answer["idle"] is False
        assert "supply: CH1 on" in answer["reasons"]
        assert not app.draining


async def test_an_earlier_runs_unfinished_turn_on_is_unknown_not_busy(
    bench_app, short_socket_path, tmp_path
):
    """An earlier instance's unfinished intent on a unit that can't be read (gone at
    start-up, so nothing has read its outputs): they are unknown and may be on, which
    the answer says, but the intent would keep the bench busy for good."""
    app = bench_app
    journal = Journal(tmp_path)
    journal.intent(
        journal.new_op_id(),
        session=None,
        label="supply_output_on",
        unit="supply",
        generation=1,
        effect=Effect.ENERGIZE,
        route="prompt",
        grant_id=None,
        channels=["CH1"],
        values={"CH1": {"volts": 5.0, "amps": 0.2}},
        detail={},
    )
    sim = app.sims["supply"]
    sim.gone = True
    async with serving(app, short_socket_path):
        await settle(app)
        assert app.workers["supply"].state.health is Health.ABSENT
        answer = await control(short_socket_path, "idle")
        assert answer["idle"] is True
        [line] = answer["unreached"]
        assert "supply: hasn't been reached since" in line and "may be on" in line
        sim.gone = False
        async with client(short_socket_path, "reading") as c:
            status = await c.call_tool("supply_status", {})  # reads them: all off
        assert not status.is_error, text(status)
        assert await control(short_socket_path, "idle") == {"idle": True}


def hold_warnings(caplog) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "beamfind.daemon" and record.levelno == logging.WARNING
    ]


async def test_undrain_after_drain_if_idle(
    bench_app, short_socket_path, monkeypatch, caplog
):
    """Ruling R51: undrain ends the drain drain_if_idle began (a restart that failed
    after "idle"); calls are taken again, and its hold is over."""
    app = bench_app
    monkeypatch.setattr(daemon, "DRAIN_HOLD_S", 0.3)
    caplog.set_level(logging.WARNING, logger="beamfind.daemon")
    async with serving(app, short_socket_path):
        await settle(app)
        assert await control(short_socket_path, "drain_if_idle") == {"idle": True}
        async with client(short_socket_path, "after the drain") as c:
            refused = await c.call_tool("supply_status", {})
            assert refused.is_error and text(refused) == RESTARTING
            assert await control(short_socket_path, "undrain") == {"undrained": True}
            assert not app.draining
            works = await c.call_tool("supply_status", {})
            assert not works.is_error, text(works)
        again = await control(short_socket_path, "undrain")
        assert again["undrained"] is False
        assert "isn't draining" in again["reason"]
        await anyio.sleep(0.5)  # past the hold: it ended with the undrain
        assert hold_warnings(caplog) == []
        assert not app.draining


async def test_undrain_with_nothing_to_undo(bench_app, short_socket_path):
    app = bench_app
    async with serving(app, short_socket_path):
        await settle(app)
        answer = await control(short_socket_path, "undrain")
        assert answer["undrained"] is False
        assert not app.draining


async def test_undrain_during_a_sigterm_drain_is_refused(
    bench_app, short_socket_path, monkeypatch, caplog
):
    """Ruling R51: SIGTERM's drain can't be undone, and a drain_if_idle hold that
    runs out during it clears nothing: the stop proceeds normally."""
    app = bench_app
    monkeypatch.setattr(daemon, "DRAIN_HOLD_S", 0.2)
    caplog.set_level(logging.WARNING, logger="beamfind.daemon")
    entered, release = anyio.Event(), anyio.Event()
    real_stop = app.stop

    async def slow_stop(drain_s: float) -> bool:
        entered.set()
        await release.wait()
        return await real_stop(drain_s)

    async with serving(app, short_socket_path) as served:
        await settle(app)
        assert await control(short_socket_path, "drain_if_idle") == {"idle": True}
        monkeypatch.setattr(app, "stop", slow_stop)
        served.stop.set()  # SIGTERM, within the hold
        await entered.wait()
        try:
            answer = await control(short_socket_path, "undrain")
            assert answer["undrained"] is False
            assert "stopping" in answer["reason"]
            assert app.draining
            await anyio.sleep(0.4)  # past the hold
            assert app.draining
            assert hold_warnings(caplog) == []
        finally:
            release.set()
        await served.done.wait()
    assert served.code == 0


async def test_a_drain_if_idle_drain_clears_itself(
    bench_app, short_socket_path, monkeypatch, caplog
):
    """Ruling R51: with no SIGTERM within DRAIN_HOLD_S, the drain drain_if_idle began
    clears itself, logged as a warning, and calls are taken again."""
    app = bench_app
    monkeypatch.setattr(daemon, "DRAIN_HOLD_S", 0.3)
    caplog.set_level(logging.WARNING, logger="beamfind.daemon")
    async with serving(app, short_socket_path):
        await settle(app)
        assert await control(short_socket_path, "drain_if_idle") == {"idle": True}
        assert app.draining
        await wait_for(lambda: not app.draining)
        [warning] = hold_warnings(caplog)
        assert "no SIGTERM" in warning
        async with client(short_socket_path, "after the hold") as c:
            works = await c.call_tool("supply_status", {})
        assert not works.is_error, text(works)
        assert (await control(short_socket_path, "undrain"))["undrained"] is False


async def test_idle_op_does_not_drain(bench_app, short_socket_path):
    app = bench_app
    async with serving(app, short_socket_path):
        await settle(app)
        assert await control(short_socket_path, "idle") == {"idle": True}
        assert not app.draining
        async with client(short_socket_path, "after the check") as c:
            later = await c.call_tool("supply_status", {})
        assert not later.is_error, text(later)


async def test_idle_sees_a_call_before_it_reaches_a_worker(
    bench_app, short_socket_path, monkeypatch
):
    """A call let past the server's draining check counts at once, before it waits
    on anything: so no call can slip in between drain_if_idle's check and its
    setting draining."""
    app = bench_app
    reached, release = threading.Event(), threading.Event()
    results = {}
    async with serving(app, short_socket_path):
        await settle(app)
        check_write = app.leases.check_write

        def slow_check(unit, session):
            reached.set()
            release.wait(WAIT_S)
            return check_write(unit, session)

        monkeypatch.setattr(app.leases, "check_write", slow_check)
        try:
            async with client(short_socket_path, "configuring") as c:

                async def configure() -> None:
                    results["configured"] = await c.call_tool("supply_configure", CH1)

                async with anyio.create_task_group() as tg:
                    tg.start_soon(configure)
                    await wait_for(reached.is_set)
                    answer = await control(short_socket_path, "drain_if_idle")
                    release.set()
        finally:
            release.set()
    assert answer["idle"] is False
    assert "a supply_configure call is in progress" in answer["reasons"]
    assert not app.workers["supply"].state.queued  # it hadn't reached the worker
    assert not results["configured"].is_error, text(results["configured"])


async def test_idle_sees_a_running_sequence(bench_app, short_socket_path):
    app = bench_app
    sim = app.sims["supply"]
    results = {}
    async with serving(app, short_socket_path):
        await settle(app)
        held = sim.hold_next("MEASURE")
        try:
            async with client(short_socket_path, "reading") as c:

                async def status() -> None:
                    results["status"] = await c.call_tool("supply_status", {})

                async with anyio.create_task_group() as tg:
                    tg.start_soon(status)
                    await wait_for(
                        lambda: app.workers["supply"].state.busy == "supply_status"
                    )
                    answer = await control(short_socket_path, "idle")
                    held.set()
        finally:
            held.set()
    assert answer["idle"] is False
    assert "supply: running supply_status" in answer["reasons"]
    assert "a supply_status call is in progress" in answer["reasons"]
    assert not results["status"].is_error


async def test_idle_sees_a_grant(bench_app, short_socket_path):
    app = bench_app
    async with serving(app, short_socket_path):
        await settle(app)
        async with client(short_socket_path, "arming") as c:
            forever = ARM | {"minutes": UNTIL_SESSION_ENDS}
            armed = await c.call_tool("bench_arm", forever)
            assert not armed.is_error, text(armed)
            answer = await control(short_socket_path, "drain_if_idle")
        assert not app.draining
    assert answer["idle"] is False
    assert any("a grant for the tests" in reason for reason in answer["reasons"])


async def test_tools_list_answers_while_a_unit_initializes(
    bench_app, short_socket_path
):
    """Start-up only queues each unit's initialization: the tool list answers while
    the unit is still being identified, and the bench isn't idle meanwhile."""
    app = bench_app
    held = app.sims["supply"].hold_next("*IDN?")
    try:
        async with serving(app, short_socket_path):
            async with client(short_socket_path, "early") as c:
                names = {tool.name for tool in (await c.list_tools()).tools}
            assert "supply_status" in names
            assert app.workers["supply"].state.health is Health.INITIALIZING
            answer = await control(short_socket_path, "drain_if_idle")
            assert answer["idle"] is False
            assert "supply: health initializing" in answer["reasons"]
            assert not app.draining
            held.set()
            await settle(app)
            assert await control(short_socket_path, "idle") == {"idle": True}
    finally:
        held.set()


async def test_only_a_held_panel_preserves_cached_off(tmp_path, clock):
    """Without a fresh idle read, only a continuous hold protects an off
    reading. No idle poll runs while the test sets the record."""
    app = App(
        srv.example(tmp_path),
        simulate=True,
        sims={"supply": sim_on(clock)},
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
        hand_back_poll_s=None,
    )
    async with srv.running(app):
        await settle(app)
        state = app.workers["supply"].state
        unknown = [
            f"supply: {name} unknown"
            for name in ("CH1", "CH2", "CH3", "V1+V2", "I1+I2")
        ]
        assert daemon.busy_reasons(app, []) == unknown
        app.on_taken_back("supply", "the user pressed Menu (the test)")
        assert app.leases.taken_back("supply") is not None
        assert app.leases.snapshot() == []
        assert daemon.busy_reasons(app, []) == unknown
        state.remote = "held"  # a takeover stands, whatever the worker last knew
        assert daemon.busy_reasons(app, []) == unknown
        assert app.leases.reclaim(["supply"]) == ["supply"]
        state.remote = "unknown"
        assert daemon.busy_reasons(app, []) == unknown
        state.remote = "held"
        assert daemon.busy_reasons(app, []) == []
        assert state.health is Health.OK
        outputs = {name: c["live"] for name, c in state.snapshot["channels"].items()}
        assert set(outputs.values()) == {"off"}, outputs


async def test_a_quarantined_unit_is_busy(bench_app, short_socket_path):
    app = bench_app
    async with serving(app, short_socket_path):
        await settle(app)
        async with client(short_socket_path, "quarantining") as c:
            await quarantine(app, c)
            assert app.workers["supply"].state.health is Health.QUARANTINED
            answer = await control(short_socket_path, "idle")
            assert answer["idle"] is False
            assert answer["reasons"].count("supply: health quarantined") == 1
            safe = await c.call_tool("bench_safe", {})
            assert not safe.is_error, text(safe)


async def test_a_driver_that_cant_say_is_busy(bench_app, short_socket_path, caplog):
    """A driver's busy_reasons that fails counts as busy (failing closed), and the
    service log has why."""
    app = bench_app

    def broken(state, *, trust_off):
        raise RuntimeError("no idea")

    async with serving(app, short_socket_path):
        await settle(app)
        app.drivers["supply"].busy_reasons = broken
        answer = await control(short_socket_path, "drain_if_idle")
        assert not app.draining
        del app.drivers["supply"].busy_reasons
    assert answer["idle"] is False
    assert any(
        reason.startswith("supply:") and "service log" in reason
        for reason in answer["reasons"]
    )
    assert "no idea" in caplog.text


async def test_the_idle_check_never_waits_on_the_leases_lock(
    bench_app, short_socket_path, monkeypatch
):
    """The lease manager's lock may be held by a thread saving the leases: the
    check tries it without waiting, sleeping between tries, and after LEASES_WAIT_S
    answers not idle. The event loop runs on meanwhile."""
    app = bench_app
    monkeypatch.setattr(daemon, "LEASES_WAIT_S", 0.3)
    ticks = 0
    async with serving(app, short_socket_path):
        await settle(app)
        held, done = threading.Event(), threading.Event()

        def hold() -> None:
            with app.leases._lock:
                held.set()
                done.wait(WAIT_S)

        holder = threading.Thread(target=hold)
        holder.start()
        try:
            assert held.wait(WAIT_S)

            async def tick() -> None:
                nonlocal ticks
                while True:
                    ticks += 1
                    await anyio.sleep(0.01)

            async with anyio.create_task_group() as tg:
                tg.start_soon(tick)
                answer = await control(short_socket_path, "drain_if_idle")
                tg.cancel_scope.cancel()
        finally:
            done.set()
            holder.join(WAIT_S)
        assert answer["idle"] is False
        assert any("leases" in reason for reason in answer["reasons"])
        assert not app.draining
        assert ticks >= 10
        assert await control(short_socket_path, "idle") == {"idle": True}


async def test_version_op(bench_app, short_socket_path):
    async with serving(bench_app, short_socket_path, release="0123abc"):
        await settle(bench_app)
        answer = await control(short_socket_path, "version")
    assert answer == {"version": __version__, "release": "0123abc"}


def test_the_release_is_read_beside_the_catalogs(tmp_path, monkeypatch):
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert daemon.__version__ == project["version"]
    assert daemon.RELEASE_FILE.parent == daemon.CATALOG_DIR.parent
    monkeypatch.setattr(daemon, "RELEASE_FILE", tmp_path / "RELEASE")
    assert daemon.read_release() == "dev"  # a working tree has none
    (tmp_path / "RELEASE").write_text("0123abc\n")
    assert daemon.read_release() == "0123abc"


@pytest.mark.parametrize(
    "request_body",
    [{"op": "reboot"}, {"op": 3}, {}, {"op": "idle", "drain": True}, {"opp": "idle"}],
)
async def test_unknown_control_requests_are_refused(
    bench_app, short_socket_path, request_body
):
    app = bench_app
    async with serving(app, short_socket_path):
        await settle(app)
        answer = await control(short_socket_path, request_body)
        assert list(answer) == ["error"]
        assert "idle" in answer["error"]  # it names the ops there are
        assert not app.draining


# Restarting by tool

SUPPLY2 = {
    "driver": "keithley2230",
    "usb_serial": "7654321",
    "instrument_serial": "7654321",
    "wiring_date": "2026-12-19",
    "limits": LIMITS_2220,
    "wiring": WIRING_2220,
}
ADD_SUPPLY2 = {"instrument": "supply2", "after": SUPPLY2, "reason": "a second supply"}


def audit_events(state_dir: Path, kind: str) -> list[dict]:
    path = state_dir / AUDIT
    if not path.exists():
        return []
    records = [json.loads(line) for line in path.read_text().splitlines() if line]
    return [r for r in records if r["type"] == kind]


async def test_restart_stops_cleanly(tmp_path, clock, short_socket_path):
    """Idle, with an edit waiting: bench_restart answers with the edits it loads,
    drains and stops in one step, the stop finishes with exit 0, and the audit log
    has one restart event naming the caller and the edits."""
    app = file_app(tmp_path, clock)
    async with serving(app, short_socket_path, restartable=True) as served:
        await settle(app)
        async with client(short_socket_path, "restarting") as c:
            added = await c.call_tool("bench_file_edit", ADD_SUPPLY2)
            assert not added.is_error, text(added)
            waiting = [f"supply2 added (op {added.structured_content['op_id']})"]
            assert app.waiting_for_restart == waiting
            restarted = await c.call_tool("bench_restart", {})
        assert not restarted.is_error, text(restarted)
        assert restarted.structured_content["applies"] == waiting
        assert "/mcp" in restarted.structured_content["next"]
        assert app.draining and served.stop.is_set()
        await served.done.wait()
    assert served.code == daemon.EXIT_OK
    [event] = audit_events(tmp_path / "state", "restart")
    assert event["detail"] == {"label": "restarting", "waiting_for_restart": waiting}
    assert event["session_id"] is not None


async def test_restart_audit_failure_still_stops(
    tmp_path, clock, short_socket_path, monkeypatch
):
    app = file_app(tmp_path, clock)
    async with serving(app, short_socket_path, restartable=True) as served:
        await settle(app)
        event = app.journal.event

        def failing(kind, *args, **kwargs):
            if kind == "restart":
                raise JournalError("the audit log's disk is full (the test)")
            return event(kind, *args, **kwargs)

        monkeypatch.setattr(app.journal, "event", failing)
        async with client(short_socket_path, "restarting") as c:
            restarted = await c.call_tool("bench_restart", {})
        assert not restarted.is_error, text(restarted)
        assert served.stop.is_set() and app.draining
        await served.done.wait()
    assert served.code == daemon.EXIT_OK
    assert audit_events(tmp_path / "state", "restart") == []
