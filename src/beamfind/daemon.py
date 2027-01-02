"""The service, ``beamfindd`` (Design 5.1 and 14): it builds the App, takes its
socket, serves every connection, answers the control requests, and drains on
SIGTERM.

**The command line** (``main``):
- ``--config PATH`` is the bench file (default ``~/.config/beamfind/bench.toml``).
  A missing or bad one is a ``ConfigError``: its message is printed and the exit code
  is 2; the daemon never falls back to the example. Drop-in drivers come from the
  ``instruments`` folder beside it (Design 6; by default
  ``~/.config/beamfind/instruments/``).
- ``--check`` builds the App (drivers, catalogs and registry), which opens no device
  and creates no file, prints the tool count and exits 0, from any working directory.
  ``check_bench`` is that check on any path, with the drivers folder given: the
  bench-file writer checks a changed file with it before writing it.
- ``--print-permissions`` prints Claude Code's permission rules: every unmarked tool
  allowed by name, ``mcp__beamfind__<name>`` (Design 7.1), never a wildcard.
- ``--simulate`` runs every unit on its simulator; ``--sim-state DIR`` (with it only)
  keeps the simulators' state there, so a simulated instrument outlives the process.
  With ``--simulate`` the test-only variables ``BEAMFIND_TEST_KILL_AFTER`` and
  ``BEAMFIND_TEST_STALL_AFTER`` reach the simulators; without it they're ignored.
- ``--drain-s SECONDS`` (default 60) bounds a stop's wait for running sequences.

**New tools in open sessions.** With ``BEAMFIND_TOOL_LIST_NOTICE=1`` in its
environment, and only then, the service lets each open session know that the tools may
have changed whenever it has restarted, so Claude Code lists them again by itself
(``build_server``). It isn't in the bench file, where an older release would refuse it.
A session needs Reconnect in ``/mcp`` once if it was open before the switch was turned
on, or if Claude Code has stopped listening, which it can do without a word after
several restarts close together.

**Exit codes:** 0, stopped with every committed sequence finished; 1, a unit's work
didn't finish within the drain (``App.unfinished`` says what, and whether its outcome
is journaled), or the socket failed while serving; 2, it couldn't start (a bad
option or bench file, a broken driver, a bad activation, a socket in use, a state
directory it can't use), with a message saying why and nothing left started.

**The socket.**
- *Activated* (``LISTEN_PID`` set; systemd's ``Accept=no`` socket): ``LISTEN_PID``
  must be this process's ID, ``LISTEN_FDS`` must be ``"1"``, and fd 3 must be a
  listening ``AF_UNIX`` stream socket (``SO_ACCEPTCONN``; on macOS, which doesn't
  answer that for this family, bound and with no peer); otherwise it exits 2 naming
  the problem, and never binds a socket of its own. It is checked first, before
  anything else could open a descriptor. Then fd 3 is made close-on-exec and ``LISTEN_PID``,
  ``LISTEN_FDS`` and ``LISTEN_FDNAMES`` leave the environment. The socket is systemd's:
  never unlinked or shut down, only this process's descriptor closed at exit.
- *Standalone*: ``--socket``, else the bench file's ``socket_path``, else exit 2. Its
  folder is created with mode 0700 if missing, and it is bound under umask 0o177, so
  it is 0600 from its first moment. A stale socket file (nothing listening) is
  replaced; a live one, or a path that isn't a socket, is refused. It is unlinked at
  exit, if it is still the one this process bound.

**Start-up.** The App is built (and the bench file read) before a standalone socket is
bound, so a bad bench file or driver binds nothing. ``app.start()`` queues each
unit's initialization in its worker thread, so ``tools/list`` never waits for a
device. A SIGTERM (or SIGINT) before the event loop takes signals is remembered: the
daemon then exits 0 without starting.

**Control requests** (Task 21's control line, one answer each):
- ``{"op": "idle"}``: ``{"idle": true}``, or ``{"idle": false, "reasons": [...]}``.
  Idle has ``unreached`` too if there are instruments that can't be reached, and
  ``left`` if an output is on or unknown that isn't Beamfind's.
  It never sets ``draining``; ``beamfind status --idle`` uses it (Task 24).
- ``{"op": "drain_if_idle"}``: the same check, through the same function; if idle it
  sets ``app.draining`` in the same step on the event loop, so no call can begin
  between the check and the drain (Task 24's ``restart``, then SIGTERM). Such a drain
  is held only ``DRAIN_HOLD_S``: with no SIGTERM by then it clears itself, logged as
  a warning, so a restart that failed after "idle" can't leave the service refusing
  every call (ruling R51). Asking again starts the hold again.
- ``{"op": "undrain"}``: ends a drain that drain_if_idle began, ``{"undrained":
  true}``; ``{"undrained": false, "reason": ...}`` if there is none, or if SIGTERM's
  drain has begun, which can't be undone (ruling R51). Task 24's ``restart`` asks for
  it when the restart fails after "idle".
- ``{"op": "access"}``: what this service can open of what's plugged in, for
  ``beamfind doctor`` (``doctor.access``, in a thread). It opens nothing, and it
  answers while the service drains too.
- ``{"op": "version"}``: ``{"version": __version__, "release": <name>}``, the release
  from the ``RELEASE`` file beside the catalogs (written by the deployment), or
  ``"dev"`` in a working tree.

**Idle** (Design 14: no leases, grants, outputs on or sequences in flight): no
call in flight (``app.calls``), no lease or claim, no grant, no sequence queued or
running, every unit ``OK`` or ``ABSENT`` (none initializing, quarantined or wedged),
no output that Beamfind itself turned on or changed live in this run and hasn't read off
since (``UnitState.own_on``), and no ``busy_reasons`` from any driver, such as a service
timer that stands, or a stop that it goes on with. An output that's on or unknown and
isn't Beamfind's doesn't count: the answer names it under ``left``, and the restart leaves
it as it is. An intent a previous instance left without an outcome
doesn't count: no later instance writes it, so it would keep the bench busy for good;
``bench_status`` keeps reporting it.
A unit that can't be reached, or that was set aside only because it fell silent
(``UnitState.gone``), is as good as switched off. It doesn't keep the bench busy, even if
Beamfind turned an output of it on: the answer says so under ``unreached``, and the next
run is told (``Journal.left_on``). Only a timer or a stop that stands there does.
Before the final check, a free instrument whose driver has an ``idle_read`` (a supply's,
a generator's and a load's do) and whose panel isn't held in remote is read through its
worker. The final check reads memory only.
The lock is tried without blocking (a thread may hold it saving the leases), again
every ``POLL_S``, and after ``LEASES_WAIT_S`` the answer is not idle.

**Restarting by tool** (``bench_restart``, and ``bench_file_edit`` with ``restart``).
Only when systemd's socket activation passed the socket, so that systemd starts the
service again, does ``main`` serve with ``restartable``: ``app.restart`` is then
``restart_if_idle`` bound to this service's stop event; otherwise it stays None and
nothing restarts. ``restart_if_idle`` first
checks, in the setup tools' thread, that the bench file on disk is still the one the
service loaded or last wrote: a hand edit goes through ``beamfind restart``, and a
file that fails ``check_bench`` says why. Then it runs the idle check with ``drain``,
leaving out one call of the asking tool itself (``own_call``): ``bench_restart``, or
``bench_file_edit`` with ``restart``, once its entry is saved. If the bench is idle
it sets ``stop`` in the same step as the drain, with no hold, and the stop below
follows. Last, the audit log records a ``restart`` event, best effort: a failure is
logged and the stop stands.

**Stopping** (rulings R36 and R50). On SIGTERM or SIGINT, ``app.stop(drain_s)`` sets
``draining``, so every new call but a stop (``bench_safe`` or an instrument's own)
is refused as the service restarting, and drains the workers, while ``serve`` keeps accepting and serving
connections: a reconnecting bridge still reaches those, and is refused
anything else. A drain_if_idle hold ends there: this drain is for good. Once drained it waits up to ``REPLY_S`` for the calls still in flight
to be answered, so a client hears how its call ended; only then is ``serve``
cancelled, which closes every connection. A second signal while draining is logged
and changes nothing.

**Logs** go to stderr (the journal under systemd). No session token is ever logged:
sessions appear by their public IDs.
"""

import argparse
import errno
import json
import logging
import math
import os
import signal
import socket
import stat
import sys
import time
import traceback
from collections import Counter
from collections.abc import Callable, MutableMapping
from functools import partial
from pathlib import Path
from types import FrameType

import anyio
import anyio.abc
import anyio.to_thread

from beamfind import __version__, doctor
from beamfind.app import App, SessionInfo
from beamfind.bench_tools import outputs_of
from beamfind.benchfile import RESTART, BenchFile, describe_error
from beamfind.config import BenchConfig, ConfigError, load_bench_bytes
from beamfind.connection import serve
from beamfind.door import door_path, serve_door
from beamfind.instruments.base import CATALOG_DIR
from beamfind.limits import NONE
from beamfind.output.readings import ours, timed_out
from beamfind.server import SERVER_NAME, build_server
from beamfind.words import clock_or_date, listed, time_left
from beamfind.workers import LOOK, OWN_ITEM_S, Authority, Health

# Named, not __name__: run as ``python -m beamfind.daemon`` it is __main__.
log = logging.getLogger("beamfind.daemon")

PROG = "beamfindd"
DEFAULT_CONFIG = Path("~/.config/beamfind/bench.toml")
# Drop-in drivers' folder, beside the bench file (Design 6).
DRIVERS_FOLDER = "instruments"
# Builder's number (Global Constraints): the drain on stop.
DRAIN_S = 60.0
RELEASE_FILE = CATALOG_DIR.parent / "RELEASE"
KILL_AFTER_ENV = "BEAMFIND_TEST_KILL_AFTER"
STALL_AFTER_ENV = "BEAMFIND_TEST_STALL_AFTER"
# The switch for the notice after a restart (module docstring).
TOOL_LIST_NOTICE_ENV = "BEAMFIND_TOOL_LIST_NOTICE"
# systemd's first passed descriptor (SD_LISTEN_FDS_START), and its variables.
LISTEN_FD = 3
ACTIVATION_VARIABLES = ("LISTEN_PID", "LISTEN_FDS", "LISTEN_FDNAMES")
SOCKET_UMASK = 0o177
SOCKET_DIR_MODE = 0o700
BACKLOG = 64

EXIT_OK = 0
EXIT_UNFINISHED = 1
EXIT_START = 2

# Builder's numbers. How long the idle check waits for a put-back that its own reads
# started, well within the 30 s that the command line gives the whole check; how long it
# keeps trying the lease manager's lock before it answers not idle; how often it tries,
# and how often the stop looks for calls still in flight; how long, once drained, the
# calls in flight get to be answered, and their replies to be written, before every
# connection is closed.
PUT_BACK_WAIT_S = 10.0
LEASES_WAIT_S = 5.0
POLL_S = 0.01
REPLY_S = 2.0
REPLY_WRITE_S = 0.1
# Builder's number (ruling R51): how long a drain begun by drain_if_idle lasts
# without a SIGTERM before it clears itself, so a restart that failed after "idle"
# can't leave the service refusing every call. Read when each drain begins.
DRAIN_HOLD_S = 120.0

# The ways out for a unit that can't be reached and still keeps the bench busy.
WAYS_OUT = (
    "A call reads it again once it's plugged in and switched on. If it has to stay off,"
    " make sure at the instrument that its outputs are off. If it's gone for good, Claude"
    " can remove it with bench_file_edit. Otherwise the user can then run beamfind"
    " restart --force on the lab machine"
)

_SET_ASIDE = (Health.QUARANTINED, Health.WEDGED)
# What to do about an output of Beamfind's own that's in the way.
MAY_IT = "Ask the user whether it may go off"

IDLE = "idle"
DRAIN_IF_IDLE = "drain_if_idle"
UNDRAIN = "undrain"
VERSION = "version"
ACCESS = "access"
OPS = (IDLE, DRAIN_IF_IDLE, UNDRAIN, VERSION, ACCESS)
DEV_RELEASE = "dev"


class StartError(Exception):
    """The daemon can't start; the message says why."""


# The command line


def main(argv: list[str] | None = None) -> int:
    """Run ``beamfindd`` (module docstring); the exit code."""
    parser = _parser()
    args = parser.parse_args(argv)
    if args.sim_state is not None and not args.simulate:
        parser.error("--sim-state is for --simulate only")
    if not (math.isfinite(args.drain_s) and args.drain_s >= 0):
        parser.error("--drain-s must be a finite number of seconds, at least 0")
    if args.check or args.print_permissions:
        return _offline(args)

    caught: list[int] = []
    previous = _remember_signals(caught)
    adopted: socket.socket | None = None
    try:
        try:
            if "LISTEN_PID" in os.environ:
                # First, before anything else could open a descriptor.
                adopted = adopt_socket(os.environ)
            config_path, config, app = _build(args)
        except StartError as e:
            return _cannot_start(str(e))
        except _BuildFailed as e:
            return _cannot_start(str(e), e.show_traceback)
        if caught:
            return EXIT_OK  # stopped before it started
        owned: tuple[Path, int, int] | None = None
        if adopted is not None:
            listener, where = adopted, "systemd's socket"
            if args.socket is not None:
                print(
                    f"{PROG}: --socket is ignored: systemd passed the socket",
                    file=sys.stderr,
                )
        else:
            try:
                path = _socket_path(args.socket, config)
                listener = bind_socket(path)
            except StartError as e:
                return _cannot_start(str(e))
            try:
                st = path.lstat()  # to remove it at exit only if it is still ours
            except OSError as e:
                listener.close()
                return _cannot_start(
                    f"{path}: the socket vanished as it was bound: {e}"
                )
            owned = (path, st.st_dev, st.st_ino)
            where = str(path)
        door = None
        try:
            _configure_logging()
            release = read_release()
            log.info(
                "%s %s (release %s), bench file %s: %d instrument(s), %d tools%s, on %s",
                PROG,
                __version__,
                release,
                config_path,
                len(config.units),
                len(app.registry.specs()),
                ", simulated" if args.simulate else "",
                where,
            )
            door = _bind_door(args)
            return anyio.run(
                _service,
                app,
                listener,
                args.drain_s,
                caught,
                release,
                adopted is not None,  # systemd starts it again: restartable
                door and door[0],
            )
        finally:
            # Nothing stops the clean-up now.
            for signum in previous:
                signal.signal(signum, signal.SIG_IGN)
            if door is not None:
                door[0].close()
                _remove_socket(*door[1])
            listener.close()  # this process's descriptor only: never a shutdown
            if owned is not None:
                _remove_socket(*owned)
    finally:
        if adopted is not None:
            adopted.close()
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description="The Beamfind service: it owns the bench instruments and serves"
        " MCP on a Unix socket.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG,
        help="the bench file (default: %(default)s)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="load the bench file, drivers and catalogs, print the tool count and"
        " exit, opening nothing",
    )
    parser.add_argument(
        "--print-permissions",
        action="store_true",
        help="print Claude Code's permission rules for every unmarked tool and exit",
    )
    parser.add_argument(
        "--simulate", action="store_true", help="run every instrument on its simulator"
    )
    parser.add_argument(
        "--sim-state",
        type=Path,
        metavar="DIR",
        help="with --simulate: keep the simulators' state in DIR",
    )
    parser.add_argument(
        "--socket",
        type=Path,
        metavar="PATH",
        help="without socket activation: listen at PATH (default: the bench file's"
        " socket_path)",
    )
    parser.add_argument(
        "--door",
        type=Path,
        metavar="PATH",
        help="where programs look at the bench and stop it (default:"
        " $XDG_RUNTIME_DIR/beamfind-door/door.sock, and none for a simulated bench)",
    )
    parser.add_argument(
        "--drain-s",
        type=float,
        default=DRAIN_S,
        metavar="SECONDS",
        help="on stopping, wait this long for running sequences (default: %(default)g)",
    )
    return parser


def _offline(args: argparse.Namespace) -> int:
    """--check and --print-permissions: build the App, which opens nothing."""
    try:
        config_path, config, app = _build(args)
    except _BuildFailed as e:
        return _cannot_start(str(e), e.show_traceback)
    if args.print_permissions:
        print(json.dumps(permissions(app), indent=2))
    else:
        units = ", ".join(sorted(config.units)) or "none"
        print(
            f"{len(app.registry.specs())} tools, {len(config.units)} instrument(s) ({units}),"
            f" from {config_path}"
        )
        unbounded = _without_limits(app)
        if unbounded:
            print(
                "without limits (only their ratings bound them): "
                + "; ".join(unbounded)
            )
    return EXIT_OK


def _without_limits(app: App) -> list[str]:
    """Each channel with a quantity whose limit is "none" (§7.3), as "<unit>
    <channel> <quantities>", by unit name, each unit's channels as the bench file
    orders them."""
    found = []
    for name, driver in sorted(app.drivers.items()):
        if driver.limits_model is None:
            continue
        for channel in driver.unit.limits:
            fields = [f for f, value in driver.policy(channel).items() if value == NONE]
            if fields:
                found.append(f"{name} {channel} {', '.join(fields)}")
    return found


class _BuildFailed(Exception):
    def __init__(self, message: str, show_traceback: bool = False) -> None:
        super().__init__(message)
        self.show_traceback = show_traceback


def _build(args: argparse.Namespace) -> tuple[Path, BenchConfig, App]:
    """The bench file, read and checked, and the App built over it (no file is
    created, no device opened): what ``check_bench`` runs, with the App's other
    options. Raises _BuildFailed with the message to print."""
    try:
        config_path = _absolute(args.config)
    except ConfigError as e:
        raise _BuildFailed(str(e)) from e
    try:
        app = build_app(
            config_path,
            drivers_dir=config_path.parent / DRIVERS_FOLDER,
            simulate=args.simulate,
            sim_state_dir=None if args.sim_state is None else _absolute(args.sim_state),
        )
    except ConfigError as e:
        raise _BuildFailed(str(e)) from e
    except Exception as e:
        # A bug in a driver, say: loud, with its traceback.
        raise _BuildFailed(
            f"can't start with {config_path}: {type(e).__name__}: {e}",
            show_traceback=True,
        ) from e
    return config_path, app.config, app


def check_bench(path: Path, *, drivers_dir: Path | None) -> BenchConfig:
    """What ``--check`` runs on the bench file at ``path``: its schema, then the App
    built over it, which creates no file and opens no device: the drivers, each
    checking its unit (``validate_unit``), the catalogs and the tool names. Drop-in
    drivers come from ``drivers_dir``, the service's own folder, never one derived
    from ``path``, which may be a temporary file beside a symbolic link's target.
    Raises ConfigError naming the file; a driver's own bug raises as it is."""
    return _checked(path, drivers_dir=drivers_dir).config


def build_app(
    path: Path,
    *,
    drivers_dir: Path,
    simulate: bool = False,
    wall: Callable[[], float] = time.time,
    on_rename: Callable[[str], None] = lambda op_id: None,
    **app_options,
) -> App:
    """Build the service over one read of its bench file, without starting it.

    A simulated service given a ``monotonic`` clock of its own and no ``boot``, or on
    the system clocks of a host without ``CLOCK_BOOTTIME`` (a Mac, say), counts
    grants and service timers on its monotonic clock, which may stop while the
    computer sleeps: nothing real is energized in simulation. The real service still
    refuses to start there."""
    if (
        simulate
        and "boot" not in app_options
        and ("monotonic" in app_options or not hasattr(time, "CLOCK_BOOTTIME"))
    ):
        app_options["boot"] = app_options.get("monotonic", time.monotonic)
    return _checked(
        path,
        drivers_dir=drivers_dir,
        writable=True,
        simulate=simulate,
        wall=wall,
        on_rename=on_rename,
        **app_options,
    )


def _checked(
    path: Path,
    *,
    drivers_dir: Path,
    writable: bool = False,
    simulate: bool = False,
    wall: Callable[[], float] = time.time,
    on_rename: Callable[[str], None] = lambda op_id: None,
    **app_options,
) -> App:
    """The schema, driver and registry checks shared by startup and the writer."""
    config, raw = load_bench_bytes(path)
    writer = None
    if writable:
        if simulate:
            app_options.update(
                sim_kill_after=os.environ.get(KILL_AFTER_ENV) or None,
                sim_stall_after=os.environ.get(STALL_AFTER_ENV) or None,
            )
        else:
            for name in (KILL_AFTER_ENV, STALL_AFTER_ENV):
                if os.environ.get(name):
                    print(
                        f"{PROG}: {name} is ignored without --simulate", file=sys.stderr
                    )
        writer = BenchFile(
            path,
            config.state_dir,
            check=partial(check_bench, drivers_dir=drivers_dir),
            wall=wall,
            on_rename=on_rename,
        )
        writer.loaded(raw)
    try:
        return App(
            config,
            simulate=simulate,
            wall=wall,
            bench_file=writer,
            drivers_dir=drivers_dir,
            **app_options,
        )
    except ConfigError as e:
        where = f"can't start with {path}" if writable else str(path)
        raise ConfigError(f"{where}: {e}") from e


def _absolute(path: Path) -> Path:
    try:
        return Path(path).expanduser().absolute()
    except RuntimeError as e:  # ~user for an unknown user, or no home folder
        raise ConfigError(f"{path}: can't expand it: {e}") from e


def _cannot_start(message: str, show_traceback: bool = False) -> int:
    print(f"{PROG}: {message}", file=sys.stderr)
    if show_traceback:
        traceback.print_exc(file=sys.stderr)
    return EXIT_START


def permissions(app: App) -> dict:
    """Claude Code's permission rules allowing every unmarked tool by name. A marked
    tool asks the user every time anyway; a wildcard would cover future ones."""
    allow = [
        f"mcp__{SERVER_NAME}__{spec.name}"
        for spec in app.registry.specs()
        if not spec.marked
    ]
    return {"permissions": {"allow": allow}}


def read_release() -> str:
    """The release's name: the ``RELEASE`` file beside the catalogs (the deployment
    writes the commit there, Task 27), or ``"dev"`` without one (a working tree)."""
    try:
        text = RELEASE_FILE.read_text(encoding="utf-8", errors="replace").strip()
    except FileNotFoundError:
        return DEV_RELEASE
    except OSError as e:
        log.warning("can't read %s: %s", RELEASE_FILE, e)
        return "unknown"
    return text or "unknown"


def _configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(levelname)s %(name)s: %(message)s",
    )
    # The SDK logs every request at INFO: too much for the journal.
    logging.getLogger("mcp").setLevel(logging.WARNING)


# Signals


def _remember_signals(caught: list[int]) -> dict[int, object]:
    """Until the event loop takes them, SIGTERM and SIGINT are remembered in
    ``caught`` instead of ending the process; the previous handlers are returned."""

    def remember(signum: int, frame: FrameType | None) -> None:
        caught.append(signum)

    return {
        signum: signal.signal(signum, remember)
        for signum in (signal.SIGTERM, signal.SIGINT)
    }


def _signal_name(signum: int) -> str:
    try:
        return signal.Signals(signum).name
    except ValueError:
        return f"signal {signum}"


async def _watch_signals(signals, stop: anyio.Event) -> None:
    async for signum in signals:
        name = _signal_name(signum)
        if stop.is_set():
            log.warning("%s again: still draining; it ends within the drain time", name)
        else:
            log.info("%s: stopping", name)
            stop.set()


async def _service(
    app: App,
    listener: socket.socket,
    drain_s: float,
    caught: list[int],
    release: str,
    restartable: bool = False,
    door: socket.socket | None = None,
) -> int:
    """The event loop's part: signals, then ``serve_until_stopped``."""
    with anyio.open_signal_receiver(signal.SIGTERM, signal.SIGINT) as signals:
        if caught:  # a signal came before this loop took them
            log.info("%s before start-up: not starting", _signal_name(caught[0]))
            return EXIT_OK
        stop = anyio.Event()
        async with anyio.create_task_group() as tg:
            tg.start_soon(_watch_signals, signals, stop)
            code = await serve_until_stopped(
                app,
                listener,
                drain_s,
                stop,
                release=release,
                restartable=restartable,
                door=door,
            )
            tg.cancel_scope.cancel()
    return code


# Serving


async def serve_until_stopped(
    app: App,
    listener: socket.socket,
    drain_s: float,
    stop: anyio.Event,
    *,
    release: str | None = None,
    restartable: bool = False,
    door: socket.socket | None = None,
) -> int:
    """Start ``app``, serve connections on ``listener`` until ``stop`` is set (the
    daemon sets it on SIGTERM), then stop as the module docstring says. The exit
    code. ``release`` is the version operation's (default: ``read_release()``).
    With ``restartable`` (systemd starts the service again), ``app.restart`` is
    ``restart_if_idle`` bound to ``stop``, for the tools that restart it."""
    if release is None:
        release = await anyio.to_thread.run_sync(read_release)
    if restartable:
        file = app.bench_file
        app.restart = partial(
            restart_if_idle,
            app,
            stop,
            None if file is None else file.path,
            app.drivers_dir,
        )
    try:
        await app.start()
    except Exception as e:
        # start() has stopped every worker it started: nothing is left half-started.
        reason = f"{type(e).__name__}: {e}"
        log.exception("couldn't start: %s", reason)
        return EXIT_START
    server = build_server(
        app, tool_list_notice=os.environ.get(TOOL_LIST_NOTICE_ENV) == "1"
    )
    failed = finished = False

    async def serving(control: Control) -> None:
        nonlocal failed
        try:
            await serve(listener, app, server, control.answer)
        except Exception:
            log.exception("the socket failed: the service stops")
            failed = True
            stop.set()

    async with anyio.create_task_group() as tg:
        control = Control(app, release, stop, tg)
        tg.start_soon(serving, control)
        if door is not None:
            tg.start_soon(serve_door, door, app, app.wall())
        log.info("started: instruments initializing; serving connections")
        await stop.wait()
        control.stopping()  # a drain_if_idle hold ends: this drain is for good
        with anyio.CancelScope(shield=True):
            log.info(
                "draining for up to %g s: new calls are refused, stops still run",
                drain_s,
            )
            # serve goes on meanwhile (ruling R50): a reconnecting bridge still
            # reaches the stops, and is told the service is restarting.
            finished = await app.stop(drain_s)
            await _answer_calls_in_flight(app)
        tg.cancel_scope.cancel()  # closes every connection
    if not finished:
        log.error(
            "stopped with work unfinished: %s",
            "; ".join(f"{unit}: {why}" for unit, why in sorted(app.unfinished.items()))
            or "an instrument didn't finish (the service log has which)",
        )
        return EXIT_UNFINISHED
    if failed:
        log.error("stopped after the socket failed; every committed sequence finished")
        return EXIT_UNFINISHED
    log.info("stopped: every committed sequence finished")
    return EXIT_OK


async def _answer_calls_in_flight(app: App) -> None:
    """Once drained, every call still in flight has been answered or refused by its
    worker, or soon will be: give them up to ``REPLY_S`` to send their replies, so a
    client hears how its call ended rather than a closed connection."""
    with anyio.move_on_after(REPLY_S):
        while app.calls:
            await anyio.sleep(POLL_S)
        await anyio.sleep(REPLY_WRITE_S)


# Control requests


class Control:
    """The control requests (module docstring), for ``serve``. ``stop`` is the
    SIGTERM drain's event, and the hold timer of a drain_if_idle drain runs in
    ``task_group`` (serve_until_stopped's)."""

    def __init__(
        self,
        app: App,
        release: str,
        stop: anyio.Event,
        task_group: anyio.abc.TaskGroup,
    ) -> None:
        self._app = app
        self._release = release
        self._stop = stop
        self._tg = task_group
        # The hold of the drain drain_if_idle began, while it lasts (ruling R51).
        self._hold: anyio.CancelScope | None = None

    async def answer(self, request: dict) -> dict:
        op = request.get("op") if set(request) == {"op"} else None
        if op == IDLE:
            return await idle_answer(self._app, drain=False)
        if op == DRAIN_IF_IDLE:
            answer = await idle_answer(self._app, drain=True)
            # Nothing awaits between the check and here: a drain it began always
            # has its hold, unless the service is already stopping for good.
            if answer["idle"]:
                if not self._stop.is_set():
                    self._begin_hold()
                log.info(
                    "drain_if_idle: the bench is idle; draining%s",
                    "".join(
                        f". {line}"
                        for key in ("unreached", "left")
                        for line in answer.get(key, [])
                    ),
                )
            else:
                log.info(
                    "drain_if_idle: the bench isn't idle: %s",
                    "; ".join(answer["reasons"]),
                )
            return answer
        if op == UNDRAIN:
            return self._undrain()
        if op == VERSION:
            return {"version": __version__, "release": self._release}
        if op == ACCESS:
            return await anyio.to_thread.run_sync(
                doctor.access, self._app, abandon_on_cancel=True
            )
        return {
            "error": 'a control request is {"op": <op>}, where <op> is one of '
            + ", ".join(OPS)
        }

    def stopping(self) -> None:
        """SIGTERM's drain has begun: a drain_if_idle hold ends without clearing
        anything, and undrain refuses from now on."""
        self._end_hold()

    def _undrain(self) -> dict:
        """Clear the drain drain_if_idle began (ruling R51): Task 24's restart asks
        for it when the restart fails after "idle". SIGTERM's drain can't be undone."""
        if self._stop.is_set():
            return {
                "undrained": False,
                "reason": "the service is stopping: its drain can't be undone",
            }
        if self._hold is None:
            return {
                "undrained": False,
                "reason": "the service isn't draining for drain_if_idle",
            }
        self._end_hold()
        self._app.draining = False
        log.info(
            "undrain: the drain drain_if_idle began is over; calls are taken again"
        )
        return {"undrained": True}

    def _begin_hold(self) -> None:
        """Start (or start again) the hold: after DRAIN_HOLD_S without a SIGTERM,
        the drain clears itself."""
        self._end_hold()
        hold = anyio.CancelScope()
        self._hold = hold
        self._tg.start_soon(self._expire, hold, DRAIN_HOLD_S)

    def _end_hold(self) -> None:
        if self._hold is not None:
            self._hold.cancel()
            self._hold = None

    async def _expire(self, hold: anyio.CancelScope, hold_s: float) -> None:
        with hold:
            await anyio.sleep(hold_s)
            if self._hold is not hold or self._stop.is_set():
                return  # ended, replaced, or the service is stopping for good
            self._hold = None
            self._app.draining = False
            log.warning(
                "the drain drain_if_idle began %g s ago had no SIGTERM after it, so it"
                " ends: calls are taken again (did a restart fail?)",
                hold_s,
            )


async def _idle_reads(app: App) -> dict[str, dict]:
    """Read free panels, where the driver has an ``idle_read``, without waiting
    behind a running call or taking a panel back from its owner. Only a successful
    read counts for this check."""
    fresh = {}
    for name, worker in app.workers.items():
        driver = app.drivers[name]
        state = worker.state
        if (
            state.remote == "held"
            or state.health is not Health.OK
            or state.busy is not None
            or state.queued
            or app.try_hold(name) != "free"
        ):
            continue
        try:
            read = driver.idle_read()
            if read is None:
                continue
            snapshot = await worker.submit(
                read,
                label="idle",
                authority=Authority(None, "idle", "none"),
                writes=False,
                deadline_s=OWN_ITEM_S,
                only_reads_outputs=True,
            )
            if snapshot is not None:
                fresh[name] = snapshot
        except Exception:
            log.exception("%s: couldn't read the outputs for the idle check", name)
    return fresh


async def idle_answer(app: App, *, drain: bool, own_call: str | None = None) -> dict:
    """The idle check (module docstring), shared by ``idle``, ``drain_if_idle`` and
    ``restart_if_idle``: ``{"idle": True}`` or ``{"idle": False, "reasons": [...]}``.
    An idle bench's answer has a line under ``unreached`` for each unit that can't be
    reached (``_absence``), and one under ``left`` for each whose outputs the restart
    leaves as they are (``_left``), if there are any.
    With ``drain``, an idle bench starts draining in the same step as the check.
    ``own_call`` is the asking tool's name: one call of it isn't counted
    (``busy_reasons``)."""
    if app.leases is None:
        return {"idle": False, "reasons": ["the service hasn't started"]}
    fresh = await _idle_reads(app)
    # A read that first finds an output off has its timer or limits put back right behind it.
    with anyio.move_on_after(PUT_BACK_WAIT_S):
        while any(
            app.workers[n].state.busy or app.workers[n].state.queued for n in fresh
        ):
            await anyio.sleep(POLL_S)
    for book in filter(None, map(app.timer_book, app.workers)):  # one more try, if due
        await anyio.to_thread.run_sync(book.write_end_record)
    deadline = anyio.current_time() + LEASES_WAIT_S
    while True:
        leases = app.leases.try_snapshot()
        if leases is not None:
            # From the lease read to setting draining nothing awaits: one step on
            # the event loop, so no call can begin in between.
            reasons = busy_reasons(app, leases, fresh, own_call=own_call)
            if not reasons:
                lines = [
                    f"{name}: {_absence(app, name)}"
                    for name in sorted(app.workers)
                    if app.workers[name].state.gone
                    or (name in app.removed and _not_off(app, name, fresh.get(name)))
                ]
                if drain:
                    app.draining = True
                left = [
                    line for n in sorted(app.workers) for line in _left(app, n, fresh)
                ]
                named = {"unreached": lines, "left": left}
                return {"idle": True} | {k: said for k, said in named.items() if said}
            return {"idle": False, "reasons": reasons}
        if anyio.current_time() >= deadline:
            return {
                "idle": False,
                "reasons": [
                    (
                        f"the leases couldn't be read within {LEASES_WAIT_S:g} s (the"
                        " lease file is being written); try again"
                    )
                ],
            }
        await anyio.sleep(POLL_S)


def busy_reasons(
    app: App,
    leases: list[dict],
    fresh: dict[str, dict] | None = None,
    *,
    own_call: str | None = None,
) -> list[str]:
    """Why the bench isn't idle, from memory alone (module docstring); empty when it
    is. ``leases`` is the lease manager's snapshot. Each reason names the unit, call,
    holder or grant it is about; holders by label and public ID, never a token.
    ``own_call`` takes one call of that tool out of ``app.calls``: the asking call
    itself, so a second call of it still counts."""
    calls = Counter(app.calls)
    if own_call is not None:
        calls[own_call] -= 1
    reasons: list[str] = []
    for name, count in sorted(calls.items()):
        if count <= 0:
            continue
        reasons.append(
            f"a {name} call is in progress"
            if count == 1
            else f"{count} {name} calls are in progress"
        )
    reasons.extend(_lease_reason(entry) for entry in leases)
    for grant in app.arming.snapshot():
        reasons.append(
            f"arming grant {grant['id']} for {grant['label']} ({grant['session_id']}),"
            f" {time_left(grant['seconds_left'])}"
        )
    for name in sorted(app.workers):
        snapshot = fresh.get(name) if fresh else None
        reasons.extend(
            f"{name}: {reason}" for reason in _unit_reasons(app, name, snapshot)
        )
    return list(dict.fromkeys(reasons))


def _not_off(app: App, name: str, fresh: dict | None) -> bool:
    """Whether an output of a removed unit doesn't read off."""
    outputs = outputs_of(app, name, fresh) if app.drivers[name].output_bearing else {}
    return any(live != "off" for live in outputs.values())


def _absence(app: App, name: str) -> str:
    """What the answer says of a unit that can't be reached, whether or not it keeps the
    bench busy: never that an output is off, whatever it last read."""
    state = app.workers[name].state
    if name in app.removed and app.drivers[name].output_bearing:
        return (
            "was removed, and Beamfind can't read its outputs off now. They may be on, so"
            " look at the instrument."
        )
    found = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(state.health_since))
    last = []
    for output in sorted({*state.maybe_on, *state.own_on, *state.left_on}):
        known, read = ours(state, output), ""
        if at := state.on_at.get(output):
            read = f" last read on at {clock_or_date(at)}."
        if known:
            last.append(known + (read and f" It{read}"))
        else:
            last.append(f"{output}{read} Beamfind hadn't turned it on.")
    why = " ".join((state.health_reason or "no reason was recorded").split())
    line = f"hasn't been reached since {found} ({why}). This check doesn't try again."
    if not app.drivers[name].output_bearing:
        return f"{line} It has no outputs to turn off."
    known = "".join(f" {said}" for said in last)
    return f"{line}{known} Its outputs are unknown and may be on, so look at the instrument."


def _left(app: App, name: str, fresh: dict[str, dict]) -> list[str]:
    """What's on or unknown on a unit that answers, and isn't Beamfind's."""
    state, driver = app.workers[name].state, app.drivers[name]
    if state.gone or name in app.removed or not driver.output_bearing:
        return []
    unused = driver.unused_outputs(fresh.get(name) or state.snapshot)
    said: dict[str, list[str]] = {"on": [], "unknown": []}
    lines, stale = [], name not in fresh and driver.idle_read() is not None
    for output, live in outputs_of(app, name, fresh.get(name)).items():
        if live == "off" and stale:  # a key may have been pressed since
            live = "unknown"
        if live == "off" or output in unused:
            continue
        if known := ours(state, output):
            lines.append(f"{name}: {known} The restart leaves it as it is.")
        else:
            said["on" if live == "on" else "unknown"].append(output)
    for live, outputs in said.items():
        one = len(outputs) == 1
        verb, rest = ("is", "it as it is") if one else ("are", "them as they are")
        if outputs:
            lines.append(
                f"{name}: {listed(outputs)} {verb} {live} and {verb}n't Beamfind's. The"
                f" restart leaves {rest}."
            )
    return lines


def _lease_reason(entry: dict) -> str:
    holder = f"{entry['label']} ({entry['holder_id']})"
    if entry.get("running"):
        return f"{entry['unit']}: a call by {holder} holds it"
    return (
        f"{entry['unit']}: held by {holder} until"
        f" {_clock_time(entry.get('until_epoch'))} ({entry['purpose']})"
    )


def _clock_time(epoch: object) -> str:
    try:
        return time.strftime("%H:%M:%S", time.localtime(epoch))  # type: ignore[arg-type]
    except TypeError, ValueError, OverflowError, OSError:
        return "an unknown time"


def _unit_reasons(app: App, name: str, fresh: dict | None) -> list[str]:
    """One unit's reasons: a sequence queued or running, an output that Beamfind turned
    on, and its driver's ``busy_reasons``. A driver that can't say is busy. One that
    was removed holds nothing up otherwise: the user let it go. Only an output of
    Beamfind's that has read on since does, since that one can be turned off."""
    state = app.workers[name].state
    reasons: list[str] = []
    if state.busy not in (None, LOOK.label):  # a page's reading is over soon
        reasons.append(f"running {state.busy}")
    if state.queued:
        reasons.append(f"{state.queued} queued")
    if name in app.removed:
        outputs = outputs_of(app, name, fresh)
        since = fresh is not None or state.snapshot_at != state.left_at
        on = [o for o in state.own_on if outputs.get(o) == "on" and since]
        return [*reasons, *(f"{ours(state, output)} {MAY_IT}" for output in on)]
    driver = app.drivers[name]
    if not state.gone:
        # A pair's name ends with the pair. Its channel has an entry of its own.
        split = driver.unused_outputs(fresh or state.snapshot)
        reasons += [
            f"{ours(state, output)} {MAY_IT}"
            for output in state.own_on
            if (output not in split or len(driver.driven_with(output)) == 1)
            and not timed_out(state, output, app.wall())
        ]
    try:
        found = driver.busy_reasons(state)
        if not isinstance(found, list) or not all(isinstance(r, str) for r in found):
            raise TypeError(
                f"busy_reasons gave {type(found).__name__}, not a list[str]"
            )
    except Exception:
        log.exception("%s: its driver couldn't say whether it is idle", name)
        reasons.append(
            "its driver couldn't say whether it is idle (see the service log)"
        )
    else:
        set_aside = f"health {state.health}"
        if state.gone:
            found = [reason for reason in found if reason != set_aside]
            if found:
                found = [*found, f"{_absence(app, name)} {WAYS_OUT}"]
        elif driver.output_bearing and state.health in _SET_ASIDE:
            found = [
                *found,
                (
                    f"{name}_{driver.turn_off_suffix} or bench_safe ends that, and turns"
                    " off what's on there. Ask the user first"
                ),
            ]
        reasons.extend(found)
    return reasons


# Restarting by tool


RESTART_TOOL = "bench_restart"


async def restart_if_idle(
    app: App,
    stop: anyio.Event,
    bench_path: Path | None,
    drivers_dir: Path | None,
    *,
    session: SessionInfo | None = None,
    own_call: str = RESTART_TOOL,
) -> dict:
    """Stop the service for systemd to start again, if the bench file is as the
    service loaded or last wrote it and the bench is idle (module docstring):
    ``{"restarting": True, "unreached": [...], "left": [...]}`` with ``idle_answer``'s
    lines, or ``{"restarting": False, "reasons": [...]}``. ``session`` is the caller, named in
    the audit event, and ``own_call`` the asking tool, one call of which isn't
    counted."""
    if app.bench_file is None or bench_path is None:
        return {
            "restarting": False,
            "reasons": ["this service has no bench file to check before a restart"],
        }
    reasons = await anyio.to_thread.run_sync(
        _file_reasons, app, bench_path, drivers_dir, limiter=app.setup_limiter
    )
    if reasons:
        return {"restarting": False, "reasons": reasons}
    answer = await idle_answer(app, drain=True, own_call=own_call)
    if not answer["idle"]:
        return {"restarting": False, "reasons": answer["reasons"]}
    # Draining began in idle_answer's last step, and nothing has awaited since: the
    # stop follows in the same step, so no call begins in between and no hold is
    # needed.
    stop.set()
    waiting = list(app.waiting_for_restart)
    unreached, left = answer.get("unreached", []), answer.get("left", [])
    log.info(
        "%s: the bench is idle; stopping for systemd to start the service again (%s)%s",
        own_call,
        "; ".join(waiting) or "no bench file edit waits",
        "".join(f". {line}" for line in unreached + left),
    )
    try:
        await anyio.to_thread.run_sync(
            partial(_record_restart, app, session, waiting),
            limiter=app.setup_limiter,
            abandon_on_cancel=True,  # never holds up the stop
        )
    except Exception:
        log.exception("the audit log couldn't record the restart; it goes ahead")
    return {"restarting": True, "unreached": unreached, "left": left}


def _file_reasons(app: App, bench_path: Path, drivers_dir: Path | None) -> list[str]:
    """The reason the bench file on disk stops a restart, or none: it has changed
    since the service loaded or last wrote it (a hand edit, which ``beamfind
    restart`` loads), with the check's message if it fails ``check_bench``. Reads
    the disk with no lock held (``BenchFile.read_status``)."""
    assert app.bench_file is not None
    _, changed = app.bench_file.read_status(lambda: app.file_config)
    if not changed:
        return []
    reason = (
        "the bench file has changed on disk since Beamfind loaded or wrote it:"
        f" {RESTART} on the lab machine"
    )
    try:
        check_bench(bench_path, drivers_dir=drivers_dir)
    except ConfigError as e:
        reason += f". It fails the check: {e}"
    except Exception as e:  # noqa: BLE001 - a driver's bug: said, and refused
        reason += f". Its check failed: {describe_error(e)}"
    return [reason]


def _record_restart(app: App, session: SessionInfo | None, waiting: list[str]) -> None:
    """The audit event ``restart``, naming the caller and the edits it loads."""
    if app.journal is None:
        return
    app.journal.event(
        "restart",
        None,
        {
            "label": None if session is None else session.label,
            "waiting_for_restart": waiting,
        },
        session=None if session is None else session.token,
    )


# The socket


def adopt_socket(
    environ: MutableMapping[str, str], fd: int = LISTEN_FD
) -> socket.socket:
    """systemd's listening socket at ``fd``, checked as the module docstring says;
    ``environ`` loses the activation variables. Raises StartError naming the
    problem, leaving the descriptor as it was."""
    pid = environ.get("LISTEN_PID")
    if pid != str(os.getpid()):
        raise StartError(
            f"LISTEN_PID is {pid!r}, not this process's ID ({os.getpid()}): the"
            " passed socket isn't this process's"
        )
    fds = environ.get("LISTEN_FDS")
    if fds != "1":
        raise StartError(
            f"LISTEN_FDS is {fds!r}: {PROG} takes exactly one socket, so it must be '1'"
        )
    try:
        mode = os.fstat(fd).st_mode
    except OSError as e:
        raise StartError(
            f"fd {fd} isn't open ({e.strerror}): systemd passes the socket there"
        ) from e
    if not stat.S_ISSOCK(mode):
        raise StartError(f"fd {fd} isn't a socket")
    try:
        sock = socket.socket(fileno=fd)
    except OSError as e:
        raise StartError(f"fd {fd} can't be used as a socket: {e.strerror or e}") from e
    problem = _listening_problem(sock)
    if problem is not None:
        sock.detach()  # leave the descriptor as it was
        raise StartError(f"fd {fd} {problem}")
    os.set_inheritable(fd, False)
    for name in ACTIVATION_VARIABLES:
        environ.pop(name, None)
    return sock


def _listening_problem(sock: socket.socket) -> str | None:
    """Why ``sock`` isn't a listening AF_UNIX stream socket, or None."""
    if sock.family != socket.AF_UNIX:
        return f"is a {getattr(sock.family, 'name', sock.family)} socket, not AF_UNIX"
    if sock.type != socket.SOCK_STREAM:
        return f"is a {getattr(sock.type, 'name', sock.type)} socket, not SOCK_STREAM"
    try:
        listening = bool(sock.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN))
    except OSError as e:
        if e.errno != errno.ENOPROTOOPT:
            return f"can't be checked: {e.strerror or e}"
        # macOS answers SO_ACCEPTCONN only for some families: there a listening
        # socket is one that is bound and has no peer (Linux, where the service
        # runs, always answers).
        listening = _bound_without_peer(sock)
    if not listening:
        return "isn't listening: it is a connected or unbound socket"
    return None


def _bound_without_peer(sock: socket.socket) -> bool:
    try:
        if not sock.getsockname():
            return False
    except OSError:
        return False
    try:
        sock.getpeername()
    except OSError as e:
        return e.errno == errno.ENOTCONN
    return False


def _socket_path(given: Path | None, config: BenchConfig) -> Path:
    if given is not None:
        try:
            return _absolute(given)
        except ConfigError as e:
            raise StartError(str(e)) from e
    if config.socket_path is not None:
        return config.socket_path
    raise StartError(
        "no socket to listen on: give --socket PATH, or set socket_path in the bench"
        " file (or start it through its systemd socket)"
    )


def bind_socket(path: Path) -> socket.socket:
    """A listening socket at ``path`` (module docstring: standalone). Raises
    StartError, binding nothing, for a live socket or something else at ``path``."""
    path = Path(path)
    try:
        path.parent.mkdir(mode=SOCKET_DIR_MODE, parents=True, exist_ok=True)
    except OSError as e:
        raise StartError(
            f"{path.parent}: can't create the socket's folder: {e.strerror or e}"
        ) from e
    _clear_stale(path)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    bound = False
    try:
        mask = os.umask(SOCKET_UMASK)
        try:
            sock.bind(str(path))
            bound = True
        finally:
            os.umask(mask)
        sock.listen(BACKLOG)
    except OSError as e:
        sock.close()
        if bound:
            path.unlink(missing_ok=True)
        in_use = " (in use)" if e.errno == errno.EADDRINUSE else ""
        raise StartError(
            f"{path}: can't listen there{in_use}: {e.strerror or e}"
        ) from e
    return sock


def _bind_door(
    args: argparse.Namespace,
) -> tuple[socket.socket, tuple[Path, int, int]] | None:
    """The door's socket (``door.py``), and what ``_remove_socket`` takes. One that can't
    be bound is logged: the service runs without it."""
    path = args.door or (None if args.simulate else door_path())
    if path is None:
        return None
    try:
        path = _absolute(path)
        listener = bind_socket(path)
        st = path.lstat()
    except (StartError, ConfigError, OSError) as e:
        log.warning("nobody can look through the door: %s", e)
        return None
    return listener, (path, st.st_dev, st.st_ino)


def _clear_stale(path: Path) -> None:
    """Remove a socket file nothing listens on; refuse a live one, and anything that
    isn't a socket."""
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    except OSError as e:
        raise StartError(f"{path}: can't check it: {e.strerror or e}") from e
    if not stat.S_ISSOCK(mode):
        raise StartError(f"{path} exists and isn't a socket; {PROG} won't replace it")
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(1.0)
    try:
        probe.connect(str(path))
    except ConnectionRefusedError:
        pass  # nothing listening: a stale file, from a process that died
    except OSError as e:
        raise StartError(
            f"{path}: can't tell whether another service listens there:"
            f" {e.strerror or e}"
        ) from e
    else:
        raise StartError(f"{path} is in use: another service is listening there")
    finally:
        probe.close()
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError as e:
        raise StartError(
            f"{path}: can't remove the stale socket: {e.strerror or e}"
        ) from e


def _remove_socket(path: Path, device: int, inode: int) -> None:
    """Unlink the socket this process bound, unless something else replaced it."""
    try:
        st = path.lstat()
        if (st.st_dev, st.st_ino) == (device, inode):
            path.unlink()
    except OSError as e:
        if e.errno != errno.ENOENT:
            log.warning("couldn't remove %s: %s", path, e)


if __name__ == "__main__":
    sys.exit(main())
