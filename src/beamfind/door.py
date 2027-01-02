"""The door: a second socket, on which a program of the user's can look at the bench, have it
read and stop it, and do nothing else. ``guide/door.md`` describes it.

One line of JSON comes in, one goes out, and the connection closes. ``{"ask": "view"}`` gives
``bench_view``, and ``{"ask": "stop"}`` stops everything as ``bench_safe`` does, for nobody's
session. ``read_now`` has every free instrument read (``read_now.py``). ``capture`` gives a
saved recording (``recording.py``), and ``picture`` a scope's last screen picture. Anything
else is refused: a session's hello, a tool call and a control request too. So nothing that
comes through it can turn anything on or approve anything.

The service binds it beside its main socket, and answers on it until it has drained. Each
peer has a task of its own and ``PEER_S`` for its line and for taking the answer, so a slow
one holds up nobody. Recordings are read one at a time in a thread of the door's own, so a
slow disk holds up neither a stop nor Claude's reads. A door that fails stops nothing else.
"""

import asyncio
import base64
import json
import logging
import os
import socket
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any, Literal

import anyio.to_thread
from pydantic import Field, FiniteFloat, TypeAdapter, ValidationError

from beamfind.app import App
from beamfind.bench_tools import BenchSafeResult, stop_everything
from beamfind.instruments.base import SafeReport, ToolInput
from beamfind.read_now import OnUsb, ReadNow
from beamfind.recording import Unanswered, recording
from beamfind.view import always_live, bench_view
from beamfind.workers import DOOR

log = logging.getLogger(__name__)

# Moves when a field is renamed or removed.
DOOR_VERSION = 1
PEER_S = 2.0
LINE_MAX = 4096
REFUSED = (
    'ask with one line: {"ask": "view"}, {"ask": "stop"}, {"ask": "read_now"},'
    ' {"ask": "capture", "id": …, "channel": …} or {"ask": "picture", "instrument": …}'
)


class Simple(ToolInput):
    ask: Literal["view", "stop"]


class ReadNowAsk(ToolInput):
    ask: Literal["read_now"]
    repeat: bool = False


class CaptureAsk(ToolInput):
    ask: Literal["capture"]
    id: str
    channel: str
    start_s: FiniteFloat | None = None
    stop_s: FiniteFloat | None = None


class PictureAsk(ToolInput):
    ask: Literal["picture"]
    instrument: str


_ASKED = TypeAdapter(
    Annotated[Simple | ReadNowAsk | CaptureAsk | PictureAsk, Field(discriminator="ask")]
)


def door_path(environment: Mapping[str, str] = os.environ) -> Path | None:
    """Where the door is, for the service and for who looks through it."""
    runtime = environment.get("XDG_RUNTIME_DIR")
    return Path(runtime) / "beamfind-door" / "door.sock" if runtime else None


async def serve_door(listener: socket.socket, app: App, started: float) -> None:
    """Answer on ``listener`` until this is cancelled. ``app`` must have started."""
    reading, read_now = anyio.CapacityLimiter(1), ReadNow(app)
    usb = OnUsb(app)

    async def peer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            async with asyncio.timeout(PEER_S):
                line = await reader.readuntil(b"\n")
            answer = {
                "door": DOOR_VERSION,
                **await _answer(app, line, started, reading, read_now, usb),
            }
            writer.write(json.dumps(answer, allow_nan=False).encode() + b"\n")
            async with asyncio.timeout(PEER_S):
                await writer.drain()
        except TimeoutError:
            writer.transport.abort()  # else what it didn't take keeps the connection open
        except asyncio.IncompleteReadError, OSError:
            pass  # gone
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
            read_now.stop()
    except OSError:
        log.exception("the door failed: nobody can look through it until a restart")


async def _answer(
    app: App,
    line: bytes,
    started: float,
    reading: anyio.CapacityLimiter,
    read_now: ReadNow,
    usb: OnUsb,
) -> dict[str, Any]:
    try:
        asked = _ASKED.validate_json(line)
    except ValidationError:
        return {"error": REFUSED}
    try:
        if isinstance(asked, CaptureAsk):
            return await anyio.to_thread.run_sync(
                recording,
                app.capture_store,
                asked.id,
                asked.channel,
                asked.start_s,
                asked.stop_s,
                limiter=reading,
                abandon_on_cancel=True,  # the service can end while a disk hangs
            )
        if isinstance(asked, PictureAsk):
            return _picture(app, asked.instrument)
    except Unanswered as e:
        return {"error": str(e)}
    if isinstance(asked, ReadNowAsk):
        return {"instruments": read_now.ask(repeat=asked.repeat)}
    if asked.ask == "view":
        return bench_view(app, started, usb.names())
    sent_at = app.wall()
    return {"sent_at": sent_at, **_report(app, await stop_everything(app, DOOR))}


def _picture(app: App, name: str) -> dict[str, Any]:
    if name not in app.drivers:
        raise Unanswered(f"there's no instrument {name!r} in the bench file")
    if (picture := app.kept.picture(name)) is None:
        raise Unanswered(
            f"there's no picture of {name}'s screen since Beamfind started"
        )
    png = base64.b64encode(picture.png).decode()
    return {"instrument": name, "taken_at": picture.taken, "png": png}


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
