"""The door: a second socket, on which a program of the user's can look at the bench and stop
it, and do nothing else. ``guide/door.md`` describes it.

One line of JSON comes in, one goes out, and the connection closes. ``{"ask": "view"}`` gives
``bench_view``, and ``{"ask": "stop"}`` stops everything as ``bench_safe`` does, for nobody's
session. Anything else is refused: a session's hello, a tool call and a control request too.
So nothing that comes through it can turn anything on or approve anything.

The service binds it beside its main socket, and answers on it until it has drained. Each
peer has a task of its own and ``PEER_S`` for its line and for taking the answer, so a slow
one holds up nobody. A door that fails stops nothing else.
"""

import asyncio
import json
import logging
import os
import socket
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from beamfind.app import App
from beamfind.bench_tools import BenchSafeResult, stop_everything
from beamfind.instruments.base import SafeReport
from beamfind.view import always_live, bench_view
from beamfind.workers import DOOR

log = logging.getLogger(__name__)

# Moves when a field is renamed or removed.
DOOR_VERSION = 1
PEER_S = 2.0
LINE_MAX = 4096
REFUSED = 'ask with one line, {"ask": "view"} or {"ask": "stop"}'


def door_path(environment: Mapping[str, str] = os.environ) -> Path | None:
    """Where the door is, for the service and for who looks through it."""
    runtime = environment.get("XDG_RUNTIME_DIR")
    return Path(runtime) / "beamfind-door" / "door.sock" if runtime else None


async def serve_door(listener: socket.socket, app: App, started: float) -> None:
    """Answer on ``listener`` until this is cancelled. ``app`` must have started."""

    async def peer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            async with asyncio.timeout(PEER_S):
                line = await reader.readuntil(b"\n")
            answer = {"door": DOOR_VERSION, **await _answer(app, line, started)}
            writer.write(json.dumps(answer, allow_nan=False).encode() + b"\n")
            async with asyncio.timeout(PEER_S):
                await writer.drain()
        except TimeoutError, asyncio.IncompleteReadError, OSError:
            pass  # gone, or too slow
        except asyncio.LimitOverrunError:
            log.warning("the door got a line that's too long")
        except Exception:
            log.exception("the door couldn't answer")
        finally:
            writer.close()

    try:
        server = await asyncio.start_unix_server(peer, sock=listener, limit=LINE_MAX)
        try:
            await server.serve_forever()
        finally:
            server.close()
            server.abort_clients()
    except OSError:
        log.exception("the door failed: nobody can look through it until a restart")


async def _answer(app: App, line: bytes, started: float) -> dict[str, Any]:
    try:
        asked = json.loads(line)
    except ValueError, RecursionError:
        asked = None
    if asked == {"ask": "view"}:
        return bench_view(app, started)
    if asked == {"ask": "stop"}:
        sent_at = app.wall()
        return {"sent_at": sent_at, **_report(app, await stop_everything(app, DOOR))}
    return {"error": REFUSED}


def _report(app: App, result: BenchSafeResult) -> dict[str, Any]:
    """What the stop read, without the texts of errors, which can quote a serial number.
    ``again`` says that the service was ending and not every output read off, so the stop may
    have been cut short."""

    def outputs(name: str, report: SafeReport) -> dict[str, str]:
        unused = app.drivers[name].unused_outputs(app.workers[name].state.snapshot)
        return {
            o: s for o, s in report.outputs.items() if s != "off" or o not in unused
        }

    return {
        "all_off": result.all_off,
        "again": any(
            (app.draining or app.workers[name].stopped)
            and set(report.outputs.values()) - {"off"}
            for name, report in result.units.items()
        ),
        "cannot_switch": [
            [name, *entry]
            for name in sorted(app.drivers)
            for entry in always_live(app.drivers[name])
        ],
        "instruments": {
            name: {
                "outputs": outputs(name, report),
                "panel_stop": app.drivers[name].panel_stop(),
            }
            for name, report in result.units.items()
            if report.outputs
        },
    }
