"""beamfind: the user's command line on the lab machine (Design 5 and 14; plan Task 24).

**Commands.**
- ``status`` prints ``bench_status``: each unit's health, its outputs as last read,
  what it's running, its lease and notices, then the arming grants and unfinished
  operations. ``--json`` prints the whole result.
- ``status --idle`` says whether the bench is idle, and changes no setting. To read
  a load that nobody holds, it takes the load's panel for under a second, which can
  cancel an edit there. It exits 0 when there's no ``current`` link (a first install), or when nothing runs:
  ``beamfind.socket`` isn't enabled (not commissioned yet) and neither it nor
  ``beamfind.service`` is active, starting or stopping (``nothing_runs``; one
  started by hand is asked as usual). Otherwise it asks the service with the
  control request ``{"op": "idle"}``, which never drains: idle is 0, naming each
  instrument that couldn't be reached, busy is 3 with the service's reasons, and no
  answer within ``ANSWER_S`` (or a failed service) is 4, "outputs may be on". A failed
  service isn't idle, and the CLI never works out idleness itself.
- ``safe`` calls ``bench_safe`` and prints each instrument's readings. A drain,
  lease or quarantine never blocks it. Exit 0 requires at least one switchable
  output and an off reading for each. The report lists fixed outputs such as
  Trigger Out separately. They can stay live.
- ``log [-n N]`` prints the newest ``N`` audit records (``bench_log``), oldest
  first, one a line.
- ``restart [--force]`` promotes ``pending`` if it exists and differs from
  ``current``, otherwise restarts the current release:
  1. It takes ``deploy.lock`` (an exclusive ``flock``, the lock ``flock(1)`` takes,
     so it and the deployment's hook exclude each other), waiting up to
     ``LOCK_WAIT_S``.
  2. If there is no ``current`` yet, or nothing runs (as for ``status --idle``),
     it promotes a pending release by switching ``current`` and installing its
     units as in step 4 (ruling R56). There is nothing to drain or restart before
     commissioning. A release to promote must be complete (its ``COMPLETE``
     file) and name itself (its ``RELEASE`` file).
  3. It sends the control request ``drain_if_idle``; connecting may start the
     service through its socket, which then takes stock of the instruments. Not
     idle is exit 3 with the reasons; no answer is exit 4. An instrument that can't
     be reached doesn't by itself keep the bench busy, nor does an output that isn't
     Beamfind's: an idle answer names both.
     ``--force`` goes on regardless, and says so. If start-up is all that keeps the
     bench from idle (``starting_up``: the socket was started just before, so the
     service is taking stock of the instruments), it says so in one line and asks
     the ``idle`` check, which never drains, every ``STARTUP_POLL_S`` until start-up
     ends, for up to ``STARTUP_WAIT_S``; then it sends drain_if_idle again, judged as
     above. Any other reason refuses at once, and ``--force`` doesn't wait.
  4. It switches ``current`` atomically (a new link renamed over it). If the
     release's unit files differ from the installed ones, it copies them and runs
     ``systemctl --user daemon-reload``. Restarting the current release installs
     its changed unit files the same way, so running ``restart`` again puts a
     promotion left part way back in line (ruling R53).
  5. ``systemctl --user restart beamfind.service``, then it waits up to
     ``ACTIVATE_S`` for the version operation to report the release. If it doesn't,
     ``current`` and the unit files go back as they were, systemd's count of failed
     starts is cleared (a new release that kept crashing may have used it up), the
     service is restarted again, both outcomes are printed, and the exit is 5.

  From the moment drain_if_idle is sent, any failure or interruption asks the
  service to ``undrain``, so it doesn't refuse every call but bench_safe until the
  drain's hold clears it (rulings R51, R52); undrain is harmless where nothing
  drained. Only a busy answer, or no answer without ``--force``, ends that: the
  service didn't drain, or its drain clears itself. A failure or interruption after
  ``current`` is switched and before systemd is asked to restart the service puts
  ``current`` and the exact unit files back, so they match the release the service
  still runs. Once systemd has been asked, an interruption leaves ``current`` on the
  new release, which the service runs or is starting. SIGTERM and SIGHUP (a push's
  SSH session going away) take Ctrl-C's path, and from the first of them (or the
  first failure) the clean-up ignores all three until it's done (ruling R53). A
  restart or roll-back left part way says where things stand: what ``current``
  points at, whose unit files are installed, how the service was last restarted,
  and the next step, ``beamfind restart``. Each step is printed as it's done.

  Why this order: the service judges and stops taking calls in one step, before
  anything on disk changes, so nothing but a turn-off can begin between its "idle" and
  the restart, while that process lives and its hold (``DRAIN_HOLD_S``) lasts. It
  isn't asked again before the restart. No answer to that request can mean a busy
  service as well as a dead one, so without ``--force`` nothing is changed.

  Once a restart or promotion has worked (exit 0), a ``pending`` that names the
  current release is removed: nothing in it is left to promote. A failed one leaves
  ``pending`` as it was.
- ``doctor`` asks the running service (the control request ``access``) whether it can
  open what's plugged in, and prints a line for each thing checked, with what to paste
  for one to fix (``beamfind.doctor``). It exits 0 only if nothing is left to fix. It
  never runs ``sudo``.
- ``udev-rule [--out FILE] [--cable PORT ...] [--group NAME]`` prints or writes the udev
  rule that gives this account, or a group, the instruments. It asks no service and
  installs nothing.
- ``demo`` serves a simulated bench to the Claude Code that started it, over stdin
  and stdout (``beamfind.demo``). It asks no service, and in a terminal it only says
  how to start it.

**Exit codes.** 0 done; 1 failed otherwise (bench_safe didn't confirm all
switchable outputs off, doctor found something to fix, no udev rule was written, the
deploy lock wasn't free in time, nothing to promote, an incomplete release); 2 usage; 3 the bench is busy; 4 the service couldn't be asked (no socket
named, none there, no answer, the connection closed, or the service refused or
failed the call); 5 activation failed; 128 + the signal's number when stopped by
one (130 Ctrl-C, 143 SIGTERM, 129 SIGHUP). Every failure is a message, never a
traceback.

**Connecting.** The socket is ``--socket``, else ``$BEAMFIND_SOCKET``, else
``$XDG_RUNTIME_DIR/beamfind/mcp.sock``, as the bridge finds it (Task 23); with none
of them, the service can't be asked (exit 4, as Task 28's hook expects). A control
request goes on a connection of its own and opens no session. ``status``, ``safe``
and ``log`` open an MCP session through ``UnixSocketTransport``: its hello is
labelled ``"cli"`` with a fresh UUID4 token, and its last line is the goodbye, so
the session ends at once. The token goes nowhere else: it is never printed or
logged (ruling R43). A refused hello reaches the client only as a closed
connection, which is reported as the service closing it.

**The deployment** (Task 27) is ``~/.local/share/beamfind``: ``releases/<commit>/``
(complete only with a ``COMPLETE`` file; its ``RELEASE`` file holds the name the
version operation reports), the links ``current`` and ``pending`` beside it, and
``deploy.lock``. The units are installed in ``~/.config/systemd/user``.
"""

import argparse
import fcntl
import io
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

import anyio
from mcp import Client
from mcp.shared.exceptions import MCPError
from mcp_types import CONNECTION_CLOSED

from beamfind import doctor
from beamfind.bench_tools import LOG_DEFAULT, LOG_MAX
from beamfind.bridge import socket_path
from beamfind.client import UnixSocketTransport
from beamfind.config import ConfigError
from beamfind.connection import CONTROL_KEY, MAX_LINE
from beamfind.daemon import ACCESS, DEFAULT_CONFIG, DRAIN_HOLD_S, DRIVERS_FOLDER
from beamfind.door import door_path
from beamfind.words import clock_or_date, time_left

PROG = "beamfind"
# The label of the CLI's sessions, as other sessions and the service's log see them.
LABEL = "cli"

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_BUSY = 3
EXIT_NO_ANSWER = 4
EXIT_ACTIVATION = 5
EXIT_INTERRUPTED = 130  # 128 + SIGINT; SIGTERM and SIGHUP give 128 + theirs
# The signals that stop a command. From the first of them, or the first failure,
# the clean-up holds them all until it's done (hold_signals).
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)

# Builder's numbers. How long a control request, or status's and log's call, may go
# unanswered (the plan's 30 s). bench_safe's answer, which may wait for a running
# sequence and a unit's start-up before its own 30 s on each unit. How long a
# restarted release has to report itself (Global Constraints: 30 s). The deploy
# lock's wait (the plan's 10 minutes), and how often it is tried; how often the
# version is asked for. A systemctl call's limit, and a restart's: it waits for the
# stop (TimeoutStopSec=90) and the start. How long restart waits for start-up when
# that is all that keeps the bench from idle: the start-up SAFE_ANSWER_S already
# allows for (a unit's PREPARE_S and OWN_ITEM_S, 30 s each, and any wait for an
# earlier run's operation); and how often it asks meanwhile.
ANSWER_S = 30.0
SAFE_ANSWER_S = 120.0
ACTIVATE_S = 30.0
LOCK_WAIT_S = 600.0
LOCK_POLL_S = 0.1
VERSION_POLL_S = 0.25
SYSTEMCTL_S = 30.0
RESTART_S = 180.0
STARTUP_WAIT_S = SAFE_ANSWER_S
STARTUP_POLL_S = 0.5

SERVICE = "beamfind.service"
SOCKET_UNIT = "beamfind.socket"
UNIT_FILES = (SOCKET_UNIT, SERVICE)
RELEASE_UNITS = ("deploy", "systemd")  # where a release carries its unit files
# What ``systemctl is-enabled`` says of a socket that hasn't been enabled yet, and
# the ``is-active`` states of a unit that isn't running (nor starting or stopping).
NOT_ENABLED = frozenset({"disabled", "not-found"})
NOT_RUNNING = frozenset({"inactive", "failed"})
# What the idle check says of a unit whose start-up hasn't ended (daemon's
# _unit_reasons and a driver's busy_reasons, each "<unit>: <reason>"): its start-up
# item running, and the health only start-up sets. Its outputs read "<name> unknown"
# until start-up reads them.
STARTUP_REASONS = frozenset({"running start-up", "health initializing"})
UNREAD = " unknown"

NO_ANSWER_HINT = "outputs may be on: check the bench, then use --force"
SAFE_HINT = "outputs may be on: check the bench"
BUSY_HINT = (
    "Run `beamfind restart` again once that's over. An output that you turned on and an"
    " instrument that's switched off don't keep it waiting by themselves. If a reason"
    " stays, and you've checked at the bench that nothing is on that shouldn't be,"
    " `beamfind restart --force` skips this check."
)
CLOSED = (
    "the service closed the connection before answering (it closes a connection"
    " whose hello it refuses, and every connection as it stops): see"
    " `journalctl --user -u beamfind.service`"
)
CHECK_SERVICE = (
    "check `systemctl --user status beamfind.service` and"
    " `journalctl --user -u beamfind.service`"
)


class Failed(Exception):
    """The command can't go on: the message says why; ``code`` is the exit code."""

    def __init__(self, message: str, code: int) -> None:
        super().__init__(message)
        self.code = code


class NoAnswer(Exception):
    """The service couldn't be asked; the message says why."""


class UnknownRequest(NoAnswer):
    """The service is older than the control request it was sent."""


class Refusal(Exception):
    """The service answered a tool call with a failure: its text."""


class SystemctlFailed(Exception):
    """A systemctl call failed; the message says which and how."""


class Signalled(KeyboardInterrupt):
    """SIGTERM or SIGHUP, raised wherever the CLI is, so it takes Ctrl-C's path: a
    KeyboardInterrupt, which asyncio also lets through at once."""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


# The command line


def main(argv: list[str] | None = None) -> int:
    """Run ``beamfind`` (module docstring); the exit code."""
    for stream in (sys.stdout, sys.stderr):
        # Nothing it prints can fail to encode, whatever the locale.
        with suppress(AttributeError, ValueError, io.UnsupportedOperation):
            stream.reconfigure(errors="backslashreplace")
    parser = _parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:  # --help, or a usage error argparse has printed
        return e.code if isinstance(e.code, int) else EXIT_USAGE
    previous = _take_signals()
    try:
        return args.run(args)
    except Failed as e:
        _error(str(e))
        return e.code
    except KeyboardInterrupt as e:
        signum = getattr(e, "signum", None)
        if signum is None:
            _error("interrupted")
            return EXIT_INTERRUPTED
        _error(f"stopped by {signal.Signals(signum).name}")
        return 128 + signum
    except Exception as e:  # noqa: BLE001 - a message, never a traceback
        _error(f"unexpected failure: {type(e).__name__}: {e}")
        return EXIT_FAILED
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, signal.SIG_DFL if handler is None else handler)


def _take_signals() -> dict[int, object]:
    """While a command runs, Ctrl-C raises KeyboardInterrupt and SIGTERM and SIGHUP
    raise Signalled (a KeyboardInterrupt), so all three take one path. Each first
    holds all three (``hold_signals``): the clean-up the first one starts (undrain,
    putting current and the unit files back) can't be cut short by another (ruling
    R53). A signal already ignored (nohup, a background job) stays ignored. Only the
    main thread takes signals: called elsewhere (a test), nothing changes. Returns
    the handlers to put back."""
    if threading.current_thread() is not threading.main_thread():
        return {}

    def stop(signum: int, frame: object) -> None:
        hold_signals()
        if signum == signal.SIGINT:
            raise KeyboardInterrupt
        raise Signalled(signum)

    previous = {}
    for signum in STOP_SIGNALS:
        if signal.getsignal(signum) is not signal.SIG_IGN:
            previous[signum] = signal.signal(signum, stop)
    return previous


def hold_signals() -> None:
    """Ignore Ctrl-C, SIGTERM and SIGHUP from now until ``main`` returns (which puts
    the handlers back): a clean-up has begun, and leaving it half done is what it
    exists to prevent. It is short (an undrain, putting current and the unit files
    back); ``kill -KILL`` still stops the CLI. Main thread only."""
    if threading.current_thread() is threading.main_thread():
        for signum in STOP_SIGNALS:
            signal.signal(signum, signal.SIG_IGN)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description="Check bench status, request a stop on switchable outputs,"
        " read the audit log, check that Beamfind can open the instruments, restart"
        " Beamfind or promote a release.",
    )
    where = (
        "the service's socket (default: $BEAMFIND_SOCKET, else"
        " $XDG_RUNTIME_DIR/beamfind/mcp.sock)"
    )
    parser.add_argument("--socket", metavar="PATH", help=where)
    # Each command takes --socket too; given there, it wins.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--socket", metavar="PATH", default=argparse.SUPPRESS, help=where
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    status = commands.add_parser(
        "status",
        parents=[common],
        help="print the bench's status",
        description="Print bench_status: each instrument, its outputs as last read, leases,"
        " arming grants and unfinished operations. With --idle, say whether the"
        " bench is idle instead, changing no setting: 0 idle, 3 busy, 4 no answer."
        " It takes the panel of a load that nobody holds for under a second, which"
        " can cancel an edit there.",
    )
    shown = status.add_mutually_exclusive_group()
    shown.add_argument(
        "--idle",
        action="store_true",
        help="exit 0 if the bench is idle, 3 if it's busy (printing why), 4 if the"
        " service doesn't answer",
    )
    shown.add_argument("--json", action="store_true", help="print the whole result")
    status.set_defaults(run=_status)

    view = commands.add_parser(
        "view",
        help="print the bench as other programs see it through the door",
        description="Print what the service gives through its door, as JSON: each output"
        " as last read, and each instrument's last readings. It asks no instrument anything and"
        " never starts the service.",
    )
    view.add_argument(
        "--door",
        metavar="PATH",
        help="the door's socket (default: $XDG_RUNTIME_DIR/beamfind-door/door.sock)",
    )
    view.set_defaults(run=_view)

    safe = commands.add_parser(
        "safe",
        parents=[common],
        help="request a stop on switchable outputs (bench_safe)",
        description="Request a stop on all switchable outputs at once (bench_safe)."
        " Check each reading. This skips the meter, and leaves a relay"
        " switch's relays as they are. Treat Trigger Out as live."
        " Exits 0 only if at least one switchable output was checked and all"
        " switchable outputs read off.",
    )
    safe.add_argument("--json", action="store_true", help="print the whole result")
    safe.set_defaults(run=_safe)

    log = commands.add_parser(
        "log",
        parents=[common],
        help="print the newest audit records",
        description="Print the newest audit records (bench_log), oldest first.",
    )
    log.add_argument(
        "-n",
        type=_count,
        default=LOG_DEFAULT,
        metavar="N",
        help=f"how many records, 1 to {LOG_MAX} (default {LOG_DEFAULT})",
    )
    log.add_argument("--json", action="store_true", help="print the whole result")
    log.set_defaults(run=_log)

    restart = commands.add_parser(
        "restart",
        parents=[common],
        help="promote the pending release, or restart the current one",
        description="Promote the pending release if there is a new one, otherwise"
        " restart the current release; only when the bench is idle, draining the"
        " service first. Exits 3 if the bench is busy, 4 if the service doesn't"
        " answer, 5 if the release doesn't come up (current then goes back).",
    )
    restart.add_argument(
        "--force",
        action="store_true",
        help="go on even if the bench isn't idle or the service doesn't answer",
    )
    restart.set_defaults(run=_restart)

    check = commands.add_parser(
        "doctor",
        parents=[common],
        help="check that the service can open what's plugged in",
        description="Ask the service whether it can open what's plugged in, and say"
        " what to paste for each thing to fix. Opens and changes nothing. Exits 0 only"
        " if nothing is left to fix.",
    )
    check.set_defaults(run=_doctor)

    rule = commands.add_parser(
        "udev-rule",
        help="print the udev rule that lets your account open the instruments",
        description="Print the udev rule that gives your account the USB instruments"
        " Beamfind's drivers know. Installs nothing: beamfind doctor has the lines for"
        " that.",
    )
    rule.add_argument(
        "--out", type=Path, metavar="FILE", help="write it to FILE instead"
    )
    rule.add_argument(
        "--cable",
        action="extend",
        nargs="+",
        default=[],
        metavar="PORT",
        help="also cover the serial cable at PORT, such as ttyUSB0",
    )
    rule.add_argument(
        "--group",
        metavar="NAME",
        help="give the instruments to a group, for a computer that accounts share",
    )
    rule.set_defaults(run=_udev_rule)

    demo = commands.add_parser(
        "demo",
        help="a simulated bench, which Claude Code starts from the demo folder",
        description="Serve a simulated bench of five instruments to Claude Code over"
        " stdin and stdout. Claude Code starts it: run claude in the demo folder.",
    )
    demo.set_defaults(run=_demo)
    return parser


def _count(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a whole number: {text!r}") from None
    if not 1 <= value <= LOG_MAX:
        raise argparse.ArgumentTypeError(f"must be 1 to {LOG_MAX}, not {value}")
    return value


def _socket(args: argparse.Namespace) -> str:
    path = socket_path(args.socket, os.environ)
    if path is None:
        raise Failed(
            "no socket: give --socket, or set BEAMFIND_SOCKET or XDG_RUNTIME_DIR",
            EXIT_NO_ANSWER,
        )
    return path


def deploy_dir() -> Path:
    """Where the releases, ``current``, ``pending`` and ``deploy.lock`` are."""
    return Path.home() / ".local" / "share" / "beamfind"


def units_dir() -> Path:
    """Where the units are installed."""
    return Path.home() / ".config" / "systemd" / "user"


def _demo(args: argparse.Namespace) -> int:
    from beamfind import demo  # only this command needs the simulators

    return demo.run()


def _udev_rule(args: argparse.Namespace) -> int:
    drivers_dir = DEFAULT_CONFIG.expanduser().parent / DRIVERS_FOLDER
    try:
        doctor.write_rule(drivers_dir, args.out, args.cable, args.group)
    except (doctor.Refused, ConfigError) as e:
        raise Failed(str(e), EXIT_FAILED) from None
    if args.out is not None:
        _note(f"wrote {args.out}. It isn't installed yet")
    return EXIT_OK


def _doctor(args: argparse.Namespace) -> int:
    if os.geteuid() == 0:
        raise Failed(
            "run this as the account Beamfind runs as, without sudo", EXIT_FAILED
        )
    report = doctor.Report()
    answer = None
    try:
        answer = control(_socket(args), ACCESS, ANSWER_S)
    except UnknownRequest:
        report.fix(
            "The service that's running is older than this check. This line restarts it:",
            f"{doctor.command()} restart",
        )
    except (NoAnswer, Failed) as e:
        report.fix(*_not_answering(str(e)))
    doctor.host_lines(report, answer is not None)
    if answer is not None:
        try:
            doctor.access_lines(report, answer, deploy_dir())
        except doctor.Refused as e:
            raise Failed(str(e), EXIT_FAILED) from None
    _out(report.text())
    return EXIT_FAILED if report.fixes else EXIT_OK


def _not_answering(why: str) -> tuple[str, ...]:
    """What to do about a service that didn't answer: a sentence, then what to paste."""
    done = _systemctl_query("is-enabled", SOCKET_UNIT)
    said = done if isinstance(done, str) else done.stdout.strip()
    if isinstance(done, str) or (not said and "unit file state" not in done.stderr):
        text = (
            "This shell can't ask systemd about your account's services"
            f" ({said or _detail(done)}). Log in as the account Beamfind runs as, not"
            " through su or sudo."
        )
        return (text,)
    if said in ("", "not-found"):
        return (
            "The service isn't installed. Run this in the beamfind folder:",
            "sh deploy/install.sh",
        )
    if said == "disabled":
        return (
            f"The service's socket, {SOCKET_UNIT}, isn't enabled. This line starts it:",
            f"systemctl --user enable --now {SOCKET_UNIT}",
        )
    log = f"journalctl --user -u {SERVICE} -n 20 --no-pager"
    start = f"systemctl --user start {SOCKET_UNIT}"
    done = _systemctl_query("is-active", SOCKET_UNIT)
    active = done if isinstance(done, str) else done.stdout.strip()
    if active == "failed":  # as systemd leaves it when the service kept failing
        text = (
            "The service can't start. The first line shows why. Once that's fixed, the"
            " others start it:"
        )
        reset = f"systemctl --user reset-failed {SOCKET_UNIT} {SERVICE}"
        return text, log, reset, start
    if active != "active":
        text = (
            f"The service's socket, {SOCKET_UNIT}, isn't running. This line starts it:"
        )
        return text, start
    return f"The service doesn't answer: {why}. Its log may say why:", log


# Printing


def _out(text: str) -> None:
    """A report's text, on stdout."""
    _print(text, sys.stdout)


def _note(text: str) -> None:
    """What a command did, on stdout."""
    _print(f"{PROG}: {text}", sys.stdout)


def _error(text: str) -> None:
    _print(f"{PROG}: {text}", sys.stderr)


def _print(text: str, stream: TextIO) -> None:
    """Print, flushed, so the order holds when both streams go to one pipe. A reader
    that has gone away stops nothing: a restart must finish what it began."""
    try:
        print(text, file=stream, flush=True)
    except BrokenPipeError:
        # Point the stream at /dev/null, so nothing fails at exit either.
        with suppress(OSError, ValueError, io.UnsupportedOperation):
            null = os.open(os.devnull, os.O_WRONLY)
            os.dup2(null, stream.fileno())
            os.close(null)
    except OSError, ValueError:
        pass


# status, safe and log


def _status(args: argparse.Namespace) -> int:
    if args.idle:
        return _idle(args)
    result = _ask(args, "bench_status", {"details": True}, ANSWER_S)
    _out(_shown(result, args.json, render_status))
    return EXIT_OK


def _view(args: argparse.Namespace) -> int:
    path = args.door or door_path()
    if path is None:
        raise Failed("no door: give --door, or set XDG_RUNTIME_DIR", EXIT_NO_ANSWER)
    if not os.path.lexists(path):
        raise Failed(
            f"Beamfind isn't running, or has no door: there's nothing at {path}",
            EXIT_NO_ANSWER,
        )
    try:
        view = ask_line(str(path), {"ask": "view"}, ANSWER_S)
    except NoAnswer as e:
        raise Failed(f"couldn't look at the bench: {e}", EXIT_NO_ANSWER) from None
    if "error" in view:
        raise Failed(f"the door refused: {view['error']}", EXIT_NO_ANSWER)
    _out(json.dumps(view, indent=2, ensure_ascii=False))
    return EXIT_OK


def _idle(args: argparse.Namespace) -> int:
    if not os.path.lexists(deploy_dir() / "current"):
        _note("idle: no release is current yet (a first install), so nothing runs")
        return EXIT_OK
    idle, why = nothing_runs()
    if idle is True:
        _note(f"idle: {why}, so nothing runs")
        return EXIT_OK
    if idle is None:
        _error(f"couldn't tell whether the service runs ({why}); asking it")
    path = _socket(args)
    try:
        answer = control(path, "idle", ANSWER_S)
        reasons = idle_reasons(answer)
    except NoAnswer as e:
        raise Failed(
            f"couldn't ask the service whether the bench is idle: {e}\n{NO_ANSWER_HINT}",
            EXIT_NO_ANSWER,
        ) from None
    if not reasons:
        _note("idle")
        _note_unreached(answer)
        return EXIT_OK
    _note(f"the bench isn't idle:\n{_listed(reasons)}")
    return EXIT_BUSY


def _safe(args: argparse.Namespace) -> int:
    result = _ask(args, "bench_safe", {}, SAFE_ANSWER_S, hint=SAFE_HINT)
    _out(_shown(result, args.json, render_safe))
    if result.get("all_off") is True:
        if not args.json:
            _out("every switchable output read off")
        return EXIT_OK
    units = result.get("units")
    if units is not None and not any(unit["outputs"] for unit in units.values()):
        _error("no outputs were checked")
    else:
        _error(
            "not every switchable output read off. Check the bench for outputs"
            " marked on or unknown."
        )
    return EXIT_FAILED


def _log(args: argparse.Namespace) -> int:
    result = _ask(args, "bench_log", {"limit": args.n}, ANSWER_S)
    if args.json:
        _out(_shown(result, True, render_log))
        return EXIT_OK
    _out(_shown(result, False, render_log))
    for note in result.get("notes") or []:
        _error(f"note: {note}")
    return EXIT_OK


def _ask(
    args: argparse.Namespace,
    tool: str,
    arguments: dict,
    timeout: float,
    *,
    hint: str | None = None,
) -> dict:
    """The tool's structured result, from a session of the CLI's own; Failed (exit
    4) if the service couldn't be asked or the call failed."""
    path = _socket(args)
    try:
        return call_tool(path, tool, arguments, timeout)
    except NoAnswer as e:
        message = f"couldn't ask the service ({tool}): {e}"
    except Refusal as e:
        message = f"{tool} failed: {e}"
    if hint is not None:
        message += f"\n{hint}"
    raise Failed(message, EXIT_NO_ANSWER)


def _shown(result: dict, as_json: bool, render) -> str:
    """The result as JSON, or rendered; a result the renderer can't read is shown as
    JSON rather than lost."""
    if not as_json:
        try:
            return render(result)
        except AttributeError, KeyError, TypeError, ValueError:
            pass
    return json.dumps(result, indent=2, ensure_ascii=False)


# The service: MCP


def new_token() -> str:
    """A fresh session token: a UUID4 in canonical form."""
    return str(uuid.uuid4())


def hello(token: str) -> dict:
    """The CLI's hello, as UnixSocketTransport takes it (the body of the line)."""
    return {"session_token": token, "label": LABEL}


def call_tool(path: str, name: str, arguments: dict, timeout: float) -> dict:
    """Call ``name`` in a session of the CLI's own and return its structured result.
    Raises NoAnswer if the service couldn't be asked within ``timeout``, and Refusal
    with the service's text if the call failed."""
    try:
        result = anyio.run(_call_tool, path, name, arguments, timeout)
    except Exception as e:  # noqa: BLE001 - every failure becomes a message
        raise NoAnswer(_why(e, path, timeout)) from None
    if result.is_error:
        text = "\n".join(
            block.text for block in result.content if getattr(block, "text", None)
        )
        raise Refusal(text or "the service gave no reason")
    content = result.structured_content
    if not isinstance(content, dict):
        raise NoAnswer(f"{name}'s answer carries no structured result")
    return content


async def _call_tool(path: str, name: str, arguments: dict, timeout: float):
    transport = UnixSocketTransport(Path(path), hello(new_token()), goodbye=True)
    with anyio.fail_after(timeout):
        async with Client(transport, mode="legacy") as client:
            return await client.call_tool(name, arguments)


def _leaves(error: BaseException) -> list[BaseException]:
    if isinstance(error, BaseExceptionGroup):
        return [leaf for inner in error.exceptions for leaf in _leaves(inner)]
    return [error]


def _why(error: BaseException, path: str, timeout: float) -> str:
    """What went wrong asking the service, from what the call raised."""
    leaves = _leaves(error)
    for leaf in leaves:
        if isinstance(leaf, TimeoutError):
            return f"no answer within {timeout:.3g} s"
    for leaf in leaves:
        if isinstance(leaf, MCPError):
            if leaf.code == CONNECTION_CLOSED:
                return CLOSED
            return f"the service answered with an error: {leaf.message}"
        if isinstance(leaf, OSError):
            return _unreachable(path, leaf)
    first = leaves[0]
    return f"{type(first).__name__}: {first}"


def _unreachable(path: str, error: OSError) -> str:
    if isinstance(error, FileNotFoundError):
        return f"there's no socket at {path} (is {SOCKET_UNIT} running?)"
    if isinstance(error, ConnectionRefusedError):
        return f"nothing is listening on {path}"
    if isinstance(error, PermissionError):
        return f"no permission to use {path}"
    return f"couldn't reach the service at {path}: {error.strerror or error}"


# The service: control requests


def control(path: str, op: str, timeout: float) -> dict:
    """One control request (Task 22) on a connection of its own, and its one-line
    answer, a JSON object. Raises NoAnswer if there's none within ``timeout``, and
    for an answer that refuses the request."""
    answer = ask_line(path, {CONTROL_KEY: {"op": op}}, timeout)
    if set(answer) == {"error"}:
        error = str(answer["error"])
        kind = UnknownRequest if "where <op> is one of" in error else NoAnswer
        raise kind(f"the service refused the request: {error}")
    return answer


def ask_line(path: str, asked: dict, timeout: float) -> dict:
    """One line out and one back, a JSON object, on a connection of its own."""
    line = json.dumps(asked).encode() + b"\n"
    deadline = time.monotonic() + timeout
    data = bytearray()
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect(path)
        sock.sendall(line)
        while b"\n" not in data:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            sock.settimeout(remaining)
            chunk = sock.recv(64 * 1024)
            if not chunk:
                raise NoAnswer("the service closed the connection without answering")
            data += chunk
            if len(data) > MAX_LINE:
                raise NoAnswer("the service's answer is over the line limit")
    except TimeoutError:
        raise NoAnswer(f"no answer within {timeout:.3g} s") from None
    except OSError as e:
        raise NoAnswer(_unreachable(path, e)) from None
    finally:
        sock.close()
    try:
        answer = json.loads(bytes(data[: data.index(b"\n")]))
    except ValueError, RecursionError:
        raise NoAnswer("the service's answer isn't JSON") from None
    if not isinstance(answer, dict):
        raise NoAnswer("the service's answer isn't a JSON object")
    return answer


def idle_reasons(answer: dict) -> list[str]:
    """Why the bench isn't idle, from the idle check's answer; empty when it is.
    Anything but the service's two answers is NoAnswer: never taken as idle."""
    if answer.get("idle") is True and set(answer) <= {"idle", "unreached", "left"}:
        return []
    reasons = answer.get("reasons")
    if (
        answer.get("idle") is False
        and set(answer) == {"idle", "reasons"}
        and isinstance(reasons, list)
        and all(isinstance(reason, str) for reason in reasons)
    ):
        return reasons or ["the service gave no reason"]
    raise NoAnswer("the service's answer isn't an idle check's")


def _note_unreached(answer: dict) -> None:
    """What an idle answer says of each instrument that couldn't be reached, and of each
    output that the restart leaves on."""
    for line in answer.get("unreached", []) + answer.get("left", []):
        _note(line)


def starting_up(reasons: list[str]) -> list[str]:
    """The units still starting up, if start-up is all that keeps the bench from
    idle: every reason is about a unit whose start-up runs or whose health is still
    initializing, and is one of those two or an output nothing has read yet
    (``STARTUP_REASONS``, ``UNREAD``). Otherwise empty: a call, lease, grant, queued
    item, output on or other health isn't start-up's."""
    parsed = [reason.partition(": ") for reason in reasons]
    units = {unit for unit, _, what in parsed if what in STARTUP_REASONS}
    for unit, colon, what in parsed:
        if not (
            colon
            and unit in units
            and (what in STARTUP_REASONS or what.endswith(UNREAD))
        ):
            return []
    return sorted(units)


def nothing_runs() -> tuple[bool | None, str]:
    """Whether the service certainly doesn't run: True only when beamfind.socket
    isn't enabled (systemctl says disabled or not found: not commissioned yet) and
    neither it nor beamfind.service is active, activating or stopping. False when it
    may run; None when systemctl can't say. With why, for a message."""
    done = _systemctl_query("is-enabled", SOCKET_UNIT)
    if isinstance(done, str):
        return None, done
    state = (done.stdout.strip().splitlines() or [""])[0]
    if done.returncode == 0:
        return False, f"{SOCKET_UNIT} is {state}"
    if state not in NOT_ENABLED:
        return None, f"systemctl is-enabled: {_detail(done)}"
    done = _systemctl_query("is-active", SOCKET_UNIT, SERVICE)
    if isinstance(done, str):
        return None, done
    states = done.stdout.split()
    if len(states) != 2:
        return None, f"systemctl is-active: {_detail(done)}"
    if all(state in NOT_RUNNING for state in states):
        return True, (
            f"{SOCKET_UNIT} isn't enabled (not commissioned yet) and neither it nor"
            f" {SERVICE} is active"
        )
    return False, f"{SOCKET_UNIT} is {states[0]}, {SERVICE} is {states[1]}"


def _systemctl_query(*args: str) -> subprocess.CompletedProcess | str:
    """``systemctl --user <args>``'s outcome, whatever its exit code; why not, if it
    couldn't be run."""
    try:
        return subprocess.run(
            ["systemctl", "--user", *args],
            capture_output=True,
            text=True,
            timeout=SYSTEMCTL_S,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return f"systemctl didn't answer within {SYSTEMCTL_S:g} s"
    except OSError as e:
        return f"systemctl: {e.strerror or e}"


def _detail(done: subprocess.CompletedProcess) -> str:
    return (done.stderr or done.stdout).strip() or f"exit {done.returncode}"


# Rendering


def _clock(epoch: object) -> str:
    try:
        return time.strftime("%H:%M:%S", time.localtime(epoch))  # type: ignore[arg-type]
    except TypeError, ValueError, OverflowError, OSError:
        return "an unknown time"


def _stamp(epoch: object) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(epoch))  # type: ignore[arg-type]
    except TypeError, ValueError, OverflowError, OSError:
        return "????-??-?? ??:??:??"


def _listed(items: list[str]) -> str:
    return "\n".join(f"  - {item}" for item in items)


def _labelled(label: str, value: object) -> list[str]:
    """``label: value``, a value of several lines indented under it."""
    lines = str(value).splitlines() or [""]
    return [f"{label}: {lines[0]}", *(f"      {line}" for line in lines[1:])]


def render_status(status: dict) -> str:
    """bench_status for a person; ``--json`` has every field."""
    lines: list[str] = []
    names = set()
    for unit in status["units"]:
        names.add(unit["name"])
        lines += _unit_lines(unit)
    if status.get("not_set_up"):
        lines.append(status["not_set_up"])
    others = [
        lease for lease in status.get("leases") or [] if lease["unit"] not in names
    ]
    for lease in others:
        lines.append(f"{lease['unit']}: {_lease(lease)}")
    grants = status.get("grants") or []
    lines.append("arming grants:" if grants else "arming grants: none")
    for grant in grants:
        lines.append(
            f"  {grant['id']}: {grant['label']} (session {grant['session_id']}),"
            f" {time_left(grant['seconds_left'])}, up to"
            f" {_envelope(grant['envelope'], grant.get('shown') or {})}"
        )
    incomplete = status.get("incomplete") or []
    if incomplete:
        lines.append(
            "unfinished operations (an intent with no outcome: its effect is unknown;"
            " nothing is replayed):"
        )
        for op in incomplete:
            earlier = " (left by an earlier run)" if op.get("from_earlier_run") else ""
            lines.append(f"  {_operation(op)}{earlier}")
    recent = status.get("recent_operations") or []
    if recent:
        lines.append("recent operations:")
        lines += [f"  {_operation(op)}" for op in recent]
    for tool, op in sorted((status.get("last_approvals") or {}).items()):
        lines.append(f"last approved {tool} ({op['route']}): {_operation(op)}")
    for title, key in (
        ("journal", "journal_diagnostics"),
        ("service notices", "notices"),
        ("notes", "notes"),
    ):
        items = status.get(key) or []
        if items:
            lines.append(f"{title}:")
            lines += [f"  {item}" for item in items]
    return "\n".join(lines)


def _unit_lines(unit: dict) -> list[str]:
    health = f"health {unit['health']}"
    if unit.get("health_reason"):
        health += f" ({unit['health_reason']})"
    connected = "connected" if unit.get("connected") else "not connected"
    lines = [f"{unit['name']} ({unit['driver']}): {health}; {connected}"]
    if unit.get("said"):
        lines.append(f"  {unit['said']}")
    outputs = unit.get("outputs") or {}
    if outputs:
        read = unit.get("observed_at")
        when = f"as read at {clock_or_date(read)}" if read is not None else "never read"
        history = unit.get("last_read") or {}
        states = [
            f"{name} {state}"
            for name, state in outputs.items()
            if not state.startswith("last_read_") and name not in history
        ]
        said = [f"{', '.join(states)} ({when})"] if states else []
        for live in ("on", "off"):
            if old := [n for n, s in outputs.items() if s == f"last_read_{live}"]:
                said.append(
                    f"{', '.join(old)} last read {live} at {clock_or_date(read)}"
                )
        said += [f"{name} unknown (last read {was})" for name, was in history.items()]
        lines.append(f"  outputs: {'; '.join(said)}")
    lines += [f"  {line}" for line in (unit.get("voltages") or {}).values()]
    for name in unit.get("no_timer") or []:
        lines.append(f"  {name} on, no timer: it stays on until it is turned off")
    for line in unit.get("limit_lines") or []:
        lines.append(f"  limits: {line}")
    if unit.get("found_on"):
        lines.append(
            "  found on, not turned on by this service: " + ", ".join(unit["found_on"])
        )
    if unit.get("busy"):
        lines.append(f"  running {unit['busy']} since {_clock(unit.get('busy_since'))}")
    if unit.get("queued"):
        lines.append(f"  {unit['queued']} queued")
    if unit.get("lease"):
        lines.append(f"  {_lease(unit['lease'])}")
    lines += [f"  notice: {notice}" for notice in unit.get("notices") or []]
    return lines


def _lease(lease: dict) -> str:
    holder = f"{lease['label']} ({lease['holder_id']})"
    if lease.get("until_epoch") is None:
        return f"held by a call by {holder}"
    text = f"held by {holder} until {_clock(lease['until_epoch'])}: {lease['purpose']}"
    if lease.get("running"):
        text += " (its call is running)"
    return text


def _envelope(envelope: dict, shown: dict) -> str:
    """A grant's envelope: a supply's channels as volts and amps, and an
    instrument's signed range as the lines the server wrote (``shown``), never as
    volts and amps."""
    parts: list[str] = []
    for unit, channels in envelope.items():
        if unit in shown:
            parts += shown[unit]
            continue
        parts += [
            f"{unit} {channel} {limit['volts']:g} V {limit['amps']:g} A"
            if "volts" in limit
            else f"{unit} {channel} {limit.get('low')} V to {limit.get('high')} V"
            for channel, limit in channels.items()
        ]
    return "; ".join(parts)


def _operation(op: dict) -> str:
    channels = ", ".join(op.get("channels") or []) or "no channel"
    return (
        f"{clock_or_date(op['wall_time'])} {op['label']} on {op['unit']} {channels}"
        f" ({op['effect']}, approved by {op['route']}): {op['status']}"
        f" [op {op['op_id']}, session {op.get('session_id') or '-'}]"
    )


def render_safe(result: dict) -> str:
    """bench_safe's report on each instrument's switchable and fixed outputs, then
    what else it found. What it comes to goes first."""
    lines: list[str] = [result["said"]] if result.get("said") else []
    for name, report in sorted(result["units"].items()):
        lines.append(f"{name}:")
        details = dict(report.get("details") or {})
        for channel, state in report["outputs"].items():
            detail = details.pop(channel, None)
            lines.append(f"  {channel} {state}" + (f": {detail}" if detail else ""))
        if report.get("cannot_switch"):
            lines.append(
                "  can't be switched off: " + ", ".join(report["cannot_switch"])
            )
        for key, value in details.items():
            lines += _labelled(f"  {key}", value)
        lines += [
            f"  instrument error: {error}" for error in report.get("errors") or []
        ]
        lines += [f"  note: {note}" for note in report.get("notes") or []]
    lines += [f"note: {note}" for note in result.get("notes") or []]
    return "\n".join(lines)


def render_log(result: dict) -> str:
    """bench_log's records, oldest first, one a line."""
    return "\n".join(_log_line(record) for record in result["records"])


def _log_line(record: dict) -> str:
    kind = record.get("type", "?")
    if kind == "command":
        text = str(record.get("command"))
        if record.get("reply") is not None:
            text += " -> " + json.dumps(record["reply"], ensure_ascii=False)
        elif "reply_len" in record:
            digest = str(record.get("reply_sha256", ""))[:16]
            text += f" -> {record['reply_len']} bytes (sha256 {digest}...)"
        if record.get("errors"):
            text += " errors: " + json.dumps(record["errors"], ensure_ascii=False)
    else:
        text = json.dumps(record.get("detail", {}), ensure_ascii=False)
    parts = [_stamp(record.get("wall_time")), record.get("unit") or "-", kind, text]
    if record.get("op_id"):
        parts.append(f"op {record['op_id']}")
    parts.append(f"session {record.get('session_id') or '-'}")
    return "  ".join(str(part) for part in parts)


# restart


def _restart(args: argparse.Namespace) -> int:
    base = deploy_dir()
    if not base.is_dir():
        raise Failed(
            f"nothing is installed: there's no {base} (run deploy/install.sh)",
            EXIT_FAILED,
        )
    with deploy_lock(base / "deploy.lock"):
        return _Promotion(base, args).run()


@contextmanager
def deploy_lock(path: Path) -> Iterator[None]:
    """Hold an exclusive flock on ``path`` (created if missing), waiting up to
    LOCK_WAIT_S for it; Failed (exit 1) if it doesn't come free in time."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    except OSError as e:
        raise Failed(
            f"can't open the deploy lock {path}: {e.strerror or e}", EXIT_FAILED
        ) from None
    try:
        deadline = time.monotonic() + LOCK_WAIT_S
        waiting = False
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                pass
            except OSError as e:
                raise Failed(
                    f"can't lock {path}: {e.strerror or e}", EXIT_FAILED
                ) from None
            if time.monotonic() >= deadline:
                raise Failed(
                    f"another deployment still holds the deploy lock ({path}) after"
                    f" {_duration(LOCK_WAIT_S)}; nothing was changed",
                    EXIT_FAILED,
                )
            if not waiting:
                _note(
                    f"waiting for the deploy lock: another deployment holds {path}"
                    f" (for up to {_duration(LOCK_WAIT_S)})"
                )
                waiting = True
            time.sleep(LOCK_POLL_S)
        if waiting:
            _note("took the deploy lock")
        yield
    finally:
        os.close(fd)  # which releases the lock


def _duration(seconds: float) -> str:
    return f"{seconds / 60:g} minutes" if seconds >= 60 else f"{seconds:g} s"


@dataclass(frozen=True)
class _Release:
    """What ``current`` or ``pending`` names: the link's text, the folder it reaches,
    the name its RELEASE file gives (the version operation reports it; None if it
    can't be read), and why it can't be promoted (None if it can)."""

    link: str
    folder: Path
    name: str | None
    problem: str | None

    @property
    def shown(self) -> str:
        return self.link if self.name is None else f"{self.link} ({self.name})"


def _release(base: Path, which: str) -> _Release:
    try:
        link = os.readlink(base / which)
    except OSError as e:
        raise Failed(
            f"{base / which} isn't a link to a release ({e.strerror or e})", EXIT_FAILED
        ) from None
    folder = Path(os.path.realpath(base / which))
    name = None
    try:
        name = (folder / "RELEASE").read_text(encoding="utf-8").strip() or None
    except OSError, UnicodeDecodeError:
        pass
    problem = None
    if not folder.is_dir():
        problem = f"{which} points at {link}, which isn't there"
    elif not (folder / "COMPLETE").is_file():
        problem = f"{which} points at {link}, which isn't complete (no COMPLETE file)"
    elif name is None:
        problem = f"{which} points at {link}, whose RELEASE file doesn't name it"
    return _Release(link, folder, name, problem)


def switch_link(link: Path, target: str) -> None:
    """Point ``link`` at ``target`` atomically: a new link beside it, renamed over it
    (``ln -s <target> <link>.new && mv -T <link>.new <link>``)."""
    new = link.with_name(link.name + ".new")
    with suppress(FileNotFoundError):
        new.unlink()  # left by a run that was interrupted
    os.symlink(target, new)
    os.replace(new, link)


def systemctl(*args: str, timeout: float = SYSTEMCTL_S) -> None:
    """``systemctl --user <args>``; SystemctlFailed if it fails."""
    command = ["systemctl", "--user", *args]
    shown = " ".join(command)
    try:
        done = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        raise SystemctlFailed(f"{shown} didn't finish within {timeout:g} s") from None
    except OSError as e:
        raise SystemctlFailed(f"{shown}: {e.strerror or e}") from None
    if done.returncode != 0:
        detail = (done.stderr or done.stdout).strip()
        raise SystemctlFailed(
            f"{shown} exited with {done.returncode}" + (f": {detail}" if detail else "")
        )


def install_units(
    release: Path, units: Path, replaced: dict[str, bytes | None]
) -> None:
    """Copy the release's unit files that differ from the installed ones. Before
    writing each, records in ``replaced`` what it held (None: nothing was
    installed), so the caller can put back exactly what changed (``restore_units``)
    however this stops."""
    for name in UNIT_FILES:
        try:
            wanted = release.joinpath(*RELEASE_UNITS, name).read_bytes()
        except FileNotFoundError:
            continue  # the release doesn't carry it: the installed one stays
        target = units / name
        try:
            had: bytes | None = target.read_bytes()
        except FileNotFoundError:
            had = None
        if had == wanted:
            continue
        replaced[name] = had
        _write_file(target, wanted)


def restore_units(
    replaced: dict[str, bytes | None], units: Path
) -> tuple[list[str], list[str]]:
    """Put back what ``install_units`` replaced. Returns the files it put back, and
    what couldn't be; a file that already holds what it had (its write never
    happened) is left alone."""
    restored: list[str] = []
    problems: list[str] = []
    for name, content in replaced.items():
        path = units / name
        try:
            now: object = path.read_bytes()
        except FileNotFoundError:
            now = None
        except OSError:
            now = _UNREADABLE
        if now == content:
            continue
        try:
            if content is None:
                path.unlink(missing_ok=True)
            else:
                _write_file(path, content)
        except OSError as e:
            problems.append(f"{path}: {e.strerror or e}")
        else:
            restored.append(name)
    return restored, problems


_UNREADABLE = object()  # a file restore_units couldn't read: it's written anyway


def _read(path: Path) -> bytes | None:
    """A file's bytes, or None if it can't be read."""
    try:
        return path.read_bytes()
    except OSError:
        return None


def _write_file(path: Path, data: bytes) -> None:
    """Replace ``path`` with ``data`` atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    new = path.with_name(f".{path.name}.new")
    new.write_bytes(data)
    os.replace(new, path)


RECONNECT = (
    "now reconnect every Claude Code session that was open: type /mcp there, pick beamfind"
    " and choose Reconnect. Until then Beamfind's tools can give it errors in place of"
    " results"
)


class _Promotion:
    """restart's steps 2 to 5 (module docstring), under the deploy lock."""

    def __init__(self, base: Path, args: argparse.Namespace) -> None:
        self.base = base
        self.args = args
        self.current = base / "current"
        self.pending = base / "pending"
        self.path: str | None = None  # the socket, once needed
        # From drain_if_idle's sending until a busy answer, or no answer without
        # --force: a failure or interruption undrains (rulings R51, R52).
        self.may_be_draining = False
        # Where things stand, for a message if they're left part way (ruling R53):
        # the releases, whether systemd was asked to restart the service, and how
        # its last restart went.
        self.old: _Release | None = None
        self.new: _Release | None = None
        self.restart_asked = False
        self.service_state = (
            "the service wasn't restarted (it still runs the release it started with)"
        )
        self.said_holding = False

    def run(self) -> int:
        code = self._run()
        if code == EXIT_OK:
            self._drop_pending()
        return code

    def _run(self) -> int:
        if not os.path.lexists(self.current):
            return self._first_install()
        old = _release(self.base, "current")
        promote = os.path.lexists(self.pending) and os.path.realpath(
            self.pending
        ) != os.path.realpath(self.current)
        new = _release(self.base, "pending") if promote else old
        if new.problem is not None and promote:
            raise Failed(
                f"not promoting: {new.problem}; nothing was changed", EXIT_FAILED
            )
        idle, why = nothing_runs()
        if idle is True:
            return self._uncommissioned(old, new, promote, why)
        if idle is None:
            _error(f"couldn't tell whether the service runs ({why}); asking it")
        self.path = _socket(self.args)
        if promote:
            _note(f"promoting {new.shown}; current is {old.shown}")
        else:
            _note(f"restarting the current release, {old.shown}")
        try:
            self._drain()
            code = self._activate(old, new, promote)
        except BaseException as e:
            self._begin_clean_up(e)
            self._undrain()
            raise
        if code != EXIT_OK:
            self._undrain()
        elif promote:
            _note(RECONNECT)
        return code

    def _drop_pending(self) -> None:
        """Remove pending if it names the current release (L577, L630): after a
        promotion, or left so by one before this rule. Failing to is only said: it
        changes nothing, as restart treats such a pending as no new release."""
        if not os.path.lexists(self.pending) or os.path.realpath(
            self.pending
        ) != os.path.realpath(self.current):
            return
        try:
            self.pending.unlink()
        except OSError as e:
            _error(
                f"couldn't remove pending, which names the current release:"
                f" {e.strerror or e}"
            )
            return
        _note("removed pending: it named the current release")

    def _first_install(self) -> int:
        """Step 2: no current yet."""
        if not os.path.lexists(self.pending):
            raise Failed(
                f"nothing to promote: {self.base} has neither current nor pending (run"
                " deploy/install.sh)",
                EXIT_FAILED,
            )
        new = _release(self.base, "pending")
        if new.problem is not None:
            raise Failed(
                f"not promoting: {new.problem}; nothing was changed", EXIT_FAILED
            )
        code = self._activate(None, new, promote=True, restart_service=False)
        if code != EXIT_OK:
            return code
        _note(
            f"first install: current now points at {new.shown}; nothing was restarted"
            f" ({SOCKET_UNIT} isn't enabled before commissioning)"
        )
        return EXIT_OK

    def _uncommissioned(
        self, old: _Release, new: _Release, promote: bool, why: str
    ) -> int:
        """Nothing runs (``nothing_runs``): nothing to drain or restart, and
        restarting would start the service before commissioning."""
        if not promote:
            _note(f"{why}: nothing runs, so nothing was restarted")
            return EXIT_OK
        code = self._activate(old, new, promote=True, restart_service=False)
        if code != EXIT_OK:
            return code
        _note(
            f"{why}: current now points at {new.shown} (it was {old.shown}); nothing"
            " was drained or restarted"
        )
        return EXIT_OK

    def _drain(self) -> None:
        """Step 3: drain_if_idle. Failed (3 or 4) unless idle or --force. Start-up
        alone keeping the bench from idle is waited out first (without --force)."""
        force = self.args.force
        reasons = self._drain_if_idle()
        if reasons and not force:
            units = starting_up(reasons)
            if units:
                self._await_startup(units)
                reasons = self._drain_if_idle()
        if reasons is None:
            return  # --force, and the service didn't answer
        if not reasons:
            _note(
                "the bench is idle: the service is draining (refusing every call but"
                " bench_safe) until it restarts"
            )
            return
        if not force:
            raise Failed(
                "the bench isn't idle, so nothing was switched or restarted:\n"
                f"{_listed(reasons)}\n{BUSY_HINT}",
                EXIT_BUSY,
            )
        _note(f"--force: going on although the bench isn't idle:\n{_listed(reasons)}")

    def _drain_if_idle(self) -> list[str] | None:
        """Send drain_if_idle: why the bench is busy, empty if it's idle (and now
        draining); None for no answer under --force. Failed (4) for no answer
        without it."""
        # Before the request may reach the service (ruling R52): an interrupt from
        # here on ends with undrain, which is harmless if nothing drained.
        self.may_be_draining = True
        try:
            answer = control(self.path, "drain_if_idle", ANSWER_S)
            reasons = idle_reasons(answer)
        except NoAnswer as e:
            if not self.args.force:
                # No undrain on this exit: a drain whose answer went astray ends by
                # itself within DRAIN_HOLD_S.
                self.may_be_draining = False
                raise Failed(
                    "couldn't ask the service whether the bench is idle, so nothing"
                    f" was switched or restarted: {e}\n{NO_ANSWER_HINT}",
                    EXIT_NO_ANSWER,
                ) from None
            _note(f"--force: going on without an answer from the service ({e})")
            return None
        if reasons:
            self.may_be_draining = False  # busy: the service didn't drain
        _note_unreached(answer)
        return reasons

    def _await_startup(self, units: list[str]) -> None:
        """Wait up to STARTUP_WAIT_S while start-up is all that keeps the bench from
        idle, asking the idle check, which never drains. It ends early once that
        changes or the service doesn't answer: the drain_if_idle after it judges."""
        _note(
            f"{', '.join(units)} {'is' if len(units) == 1 else 'are'} still starting"
            " up (the service is taking stock of the instruments): waiting up to"
            f" {_duration(STARTUP_WAIT_S)} for"
            " start-up to finish, then asking again whether the bench is idle"
        )
        deadline = time.monotonic() + STARTUP_WAIT_S
        while (remaining := deadline - time.monotonic()) > 0:
            time.sleep(min(STARTUP_POLL_S, remaining))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            try:
                answer = control(self.path, "idle", min(ANSWER_S, remaining))
                if not starting_up(idle_reasons(answer)):
                    return
            except NoAnswer:
                return

    def _begin_clean_up(self, error: BaseException) -> None:
        """A failure or an interruption has begun the clean-up: hold the stop signals
        until it's done, and say so once, for an interruption."""
        hold_signals()
        if isinstance(error, KeyboardInterrupt) and not self.said_holding:
            self.said_holding = True
            _error(
                "stopping: finishing the clean-up first (Ctrl-C, SIGTERM and SIGHUP"
                " are ignored until it's done)"
            )

    def _activate(
        self,
        old: _Release | None,
        new: _Release,
        promote: bool,
        *,
        restart_service: bool = True,
    ) -> int:
        """Install the units during promotion or restart. Before commissioning
        promotion ends after step 4 (ruling R56)."""
        self.old, self.new = old, new
        if not restart_service:
            self.service_state = "the service wasn't restarted"
        # What the unit files it installs replaced, filled in as it goes, so a
        # roll-back puts back exactly what changed, however it stopped.
        replaced: dict[str, bytes | None] = {}
        try:
            if promote:
                if not self._switch_and_install(old, new, replaced):
                    return EXIT_ACTIVATION
            elif self._install_units_of(new, replaced) is not None:
                self._put_back_units(replaced)
                _error("nothing was restarted")
                return EXIT_ACTIVATION
            if not restart_service:
                return EXIT_OK
            _note(f"restarting {SERVICE}")
            outcome = self._restart_on(new)
        except BaseException as e:
            self._begin_clean_up(e)
            if self.restart_asked:
                # systemd may already be restarting it on the new release: current
                # stays as the service has it.
                _error(
                    f"stopped after asking systemd to restart {SERVICE}:"
                    f" {self._where_things_stand()}"
                )
            elif promote:
                # Restore the deployment state from before the promotion (ruling R52).
                when = "before the restart" if restart_service else "during promotion"
                _error(f"stopped {when}: putting current and the unit files back")
                self._roll_back(replaced, restart=False)
            else:
                _error(f"stopped before the restart: {self._where_things_stand()}")
            raise
        if outcome is None:
            _note(f"release {new.name or new.link} answers: done")
            return EXIT_OK
        if not promote:
            _error(f"{outcome}\n{CHECK_SERVICE}")
            return EXIT_ACTIVATION
        _error(f"the new release {new.shown} didn't come up: {outcome}")
        self._roll_back(replaced, restart=True)
        return EXIT_ACTIVATION

    def _switch_and_install(
        self, old: _Release | None, new: _Release, replaced: dict[str, bytes | None]
    ) -> bool:
        """Step 4: switch current, then install the changed unit files. False after
        a failure, which it has rolled back."""
        try:
            switch_link(self.current, new.link)
        except OSError as e:
            unchanged = (
                f"it still points at {old.link}" if old else "current is missing"
            )
            _error(
                f"couldn't point current at {new.link}: {e.strerror or e}; {unchanged}"
            )
            return False
        previous = f"it was {old.link}" if old else "there was no current release"
        _note(f"current now points at {new.link} ({previous})")
        if self._install_units_of(new, replaced) is not None:
            self._roll_back(replaced, restart=False)
            return False
        return True

    def _install_units_of(
        self, release: _Release, replaced: dict[str, bytes | None]
    ) -> str | None:
        """Install the release's changed unit files and reload systemd; None if that
        worked (or nothing changed), else why not, already said. What it replaced is
        in ``replaced`` either way."""
        try:
            install_units(release.folder, units_dir(), replaced)
        except OSError as e:
            why = f"couldn't install {release.link}'s unit files: {e.strerror or e}"
            _error(why)
            return why
        if not replaced:
            return None
        _note(
            f"installed {release.link}'s changed unit files ("
            + ", ".join(sorted(replaced))
            + "); reloading systemd"
        )
        try:
            systemctl("daemon-reload")
        except SystemctlFailed as e:
            _error(str(e))
            return str(e)
        return None

    def _restart_on(self, release: _Release) -> str | None:
        """Restart the service and wait for ``release`` to report itself: None once
        it does, else why not. Records how it went, for ``_where_things_stand``."""
        self.restart_asked = True
        self.service_state = (
            f"systemd was asked to restart the service on {release.link}"
        )
        try:
            systemctl("restart", SERVICE, timeout=RESTART_S)
        except SystemctlFailed as e:
            self.service_state = (
                f"restarting the service on {release.link} failed (it may be stopped)"
            )
            return str(e)
        outcome = self._await_release(release)
        answered = "answers" if outcome is None else "didn't report itself"
        self.service_state = (
            f"the service was restarted on {release.link}, which {answered}"
        )
        return outcome

    def _where_things_stand(self) -> str:
        """What current points at, whose unit files are installed, how the service
        was last restarted, and the next step: for a restart left part way."""
        try:
            current = os.readlink(self.current)
        except OSError:
            current = "nothing (the link is missing)"
        return (
            f"current points at {current}; the installed unit files are"
            f" {self._units_owner()}; {self.service_state}. Next: run `beamfind"
            " restart`, which puts them in line (it promotes pending if that differs"
            " from current, else restarts current's release with its unit files)"
        )

    def _units_owner(self) -> str:
        """Which release's unit files are installed, from what's on disk."""
        installed = {name: _read(units_dir() / name) for name in UNIT_FILES}
        owners = []
        for release in dict.fromkeys(r for r in (self.old, self.new) if r is not None):
            carried = {
                name: _read(release.folder.joinpath(*RELEASE_UNITS, name))
                for name in UNIT_FILES
            }
            if all(
                carried[name] is None or carried[name] == installed[name]
                for name in UNIT_FILES
            ):
                owners.append(f"{release.link}'s")
        if not owners:
            return "neither release's (a mix of them, or edited by hand)"
        return " and ".join(owners) + (" (the same files)" if len(owners) > 1 else "")

    def _await_release(self, release: _Release) -> str | None:
        """Wait up to ACTIVATE_S for the version operation to report ``release``
        (any release, if its name can't be read): None once it does, else why not."""
        deadline = time.monotonic() + ACTIVATE_S
        last = "no answer"
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return (
                    f"release {release.name or release.link} didn't report itself"
                    f" within {ACTIVATE_S:g} s (last: {last})"
                )
            try:
                answer = control(self.path, "version", remaining)
            except NoAnswer as e:
                last = str(e)
            else:
                reported = answer.get("release")
                if isinstance(reported, str) and release.name in (None, reported):
                    return None
                last = f"the service reports release {reported!r}"
            time.sleep(min(VERSION_POLL_S, max(deadline - time.monotonic(), 0)))

    def _roll_back(self, replaced: dict[str, bytes | None], *, restart: bool) -> None:
        """Put current and the unit files back as they were and, if the service was
        restarted, restart it again and say whether the old release answers. Stopped
        part way (a first signal during a long roll-back), it says where things
        stand (ruling R53)."""
        try:
            self._roll_back_steps(replaced, restart)
        except BaseException:
            _error(f"stopped while rolling back: {self._where_things_stand()}")
            raise

    def _roll_back_steps(
        self, replaced: dict[str, bytes | None], restart: bool
    ) -> None:
        old = self.old
        try:
            if old is None:
                self.current.unlink(missing_ok=True)
            else:
                switch_link(self.current, old.link)
        except OSError as e:
            restore = f"point current back at {old.link}" if old else "remove current"
            _error(
                f"couldn't {restore} ({e.strerror or e}), so"
                f" nothing was put back or restarted again: {self._where_things_stand()}"
            )
            return
        _note(f"current points back at {old.link}" if old else "removed current")
        self._put_back_units(replaced)
        if not restart:
            return
        assert old is not None
        # The new release may have crashed until systemd stopped starting the service.
        with suppress(SystemctlFailed):
            systemctl("reset-failed", SERVICE, SOCKET_UNIT)
        _note(f"restarting {SERVICE} again, on {old.link}")
        outcome = self._restart_on(old)
        if outcome is None:
            _note(f"release {old.name or old.link} answers again")
        else:
            _error(
                f"the old release didn't come back either: {outcome}\n{CHECK_SERVICE}"
            )

    def _put_back_units(self, replaced: dict[str, bytes | None]) -> None:
        """Put back the unit files ``replaced`` records, reloading systemd if any
        changed."""
        restored, problems = restore_units(replaced, units_dir())
        if problems:
            _error("couldn't put back the unit files: " + "; ".join(problems))
        if not restored:
            return
        try:
            systemctl("daemon-reload")
        except SystemctlFailed as e:
            _error(f"after putting back the unit files: {e}")
        else:
            _note(f"put back the unit files it had replaced ({', '.join(restored)})")

    def _undrain(self) -> None:
        """Ruling R51: end the drain drain_if_idle began, if it may have."""
        if not self.may_be_draining:
            return
        hold_signals()  # the last step of every clean-up: it must finish
        self.may_be_draining = False
        try:
            answer = control(self.path, "undrain", ANSWER_S)
        except NoAnswer as e:
            _error(
                f"couldn't ask the service to end its drain ({e}); a drain that"
                f" drain_if_idle began ends by itself within {DRAIN_HOLD_S:g} s"
            )
            return
        if answer.get("undrained") is True:
            _note("ended the service's drain: it takes calls again")
        else:
            reason = answer.get("reason") or "it gave no reason"
            _note(f"the service had no drain to end ({reason})")


if __name__ == "__main__":
    sys.exit(main())
