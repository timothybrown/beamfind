"""The web server: the page, its events, and the Stop.

It can only do what Beamfind's door does: look and stop. While somebody watches, it asks for
the view once a second, and sends each watcher the words for it (``words.rows``).

**A Stop is sent again until a whole answer comes:** when there's no door, when the connection
closes, while the answer says ``again``, and once more if somebody presses it meanwhile. Until
then every output is shown as unknown. A restart of this server waits for it.

**Who gets in:** anybody who can reach the address. Two checks keep another web page in the
same browser out. The name that the page was opened by must be one that we know, and a POST
must come from this page.
"""

import argparse
import asyncio
import ipaddress
import json
import logging
import socket
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import (
    FileResponse,
    JSONResponse,
    PlainTextResponse,
    Response,
    StreamingResponse,
)
from starlette.routing import Route

from benchtop import door
from benchtop.settings import FILE, Settings, SettingsError, load
from benchtop.words import rows

log = logging.getLogger("benchtop")
PAGE = Path(__file__).parent / "page"
FILES = {
    "": "index.html",
    **{name: name for name in ("page.css", "page.js", "icon.svg")},
    **{f"fonts/{p.name}": f"fonts/{p.name}" for p in (PAGE / "fonts").iterdir()},
}
EVERY_S, AGAIN_S, GIVE_UP_S = 1.0, 0.5, 120.0
VIEW_S, STOP_S, START_S = 2.0, 90.0, 20.0
NOT_RUNNING = "Beamfind isn't running. Nothing here is known."
STRANGE = "Beamfind's answer can't be read. Nothing here is known."
NO_VIEW = "Beamfind doesn't answer. Nothing here is known."
HEADERS = {
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-cache",
    # So the browser keeps no idle connection. After a network loss those are dead, and a Stop
    # or the next try for news could go out on one and wait for minutes.
    "Connection": "close",
}


async def start_beamfind() -> None:
    """For a Stop that finds nobody."""
    command = ("systemctl", "--user", "start", "beamfind.service")
    with suppress(OSError):
        await (await asyncio.create_subprocess_exec(*command)).wait()


class Bench:
    """What the door last said, and the Stop that's under way."""

    def __init__(
        self,
        path: Path,
        settings: Settings,
        start: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.path, self.settings, self._start = path, settings, start
        self.view: dict | None = None
        self.problem = ""
        self.stop: dict | None = None
        self.watching = 0
        self._news = asyncio.Condition()
        self._presses, self._sending = 0, False
        self._stopping: asyncio.Task[None] | None = None

    def rows(self) -> dict:
        looks, now = self.settings.looks, time.time()
        try:
            return rows(self.view, self.problem, self.stop, looks, now)
        except KeyError, TypeError, ValueError, AttributeError:
            log.exception("couldn't word what the door said")
            return rows(None, STRANGE, None, looks, now)

    async def look(self) -> None:
        try:
            self.view, self.problem = await door.ask(self.path, "view", VIEW_S), ""
        except door.NoDoor:
            self.problem = NOT_RUNNING
        except door.OtherVersion as e:
            self.problem = (
                f"Beamfind's door has version {e}, and this page knows {door.VERSION}."
                " Update both. Nothing here is known."
            )
        except door.NoAnswer:
            self.problem = NO_VIEW
        await self._tell()

    async def _tell(self) -> None:
        async with self._news:
            self._news.notify_all()

    async def keep_looking(self) -> None:
        while True:
            if self.watching:
                await self.look()
            await asyncio.sleep(EVERY_S)

    async def watch(self) -> AsyncIterator[str]:
        self.watching += 1
        try:
            await self.look()
            while True:
                yield f"data: {json.dumps(self.rows())}\n\n"
                async with self._news:
                    await self._news.wait()
        finally:
            self.watching -= 1

    def press_stop(self) -> None:
        """A press while one is on its way is sent after that one."""
        self._presses += 1
        self.stop = {"state": "waiting", "sent_at": time.time()}
        if not self._sending:
            self._sending = True
            self._stopping = asyncio.create_task(self._stop())

    async def finish_stop(self) -> None:
        if self._stopping is not None:
            await self._stopping

    async def _stop(self) -> None:
        end = time.monotonic() + GIVE_UP_S
        await self._tell()
        try:
            while (left := end - time.monotonic()) > 0:
                presses = self._presses
                if (report := await self._ask_to_stop(left)) and (
                    presses == self._presses
                ):
                    self.stop |= {"state": "done", "report": report}
                    break
                await asyncio.sleep(AGAIN_S)
            else:
                self.stop["state"] = "failed"
        finally:
            self._sending = False
        await self.look()

    async def _ask_to_stop(self, left: float) -> dict | None:
        """One try: the door's report, if it's whole and nothing was cut short."""
        try:
            answer = await door.ask(self.path, "stop", min(STOP_S, left))
        except door.NoDoor:
            if self._start is not None:
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._start(), min(START_S, left))
            return None
        except (door.NoAnswer, door.OtherVersion) as e:
            log.warning("the stop got no whole answer: %s", e)
            return None
        whole = isinstance(answer.get("instruments"), dict)
        return answer if whole and answer.get("again") is False else None


def known_names(settings: Settings) -> set[str]:
    own = socket.gethostname().lower()
    short = own.partition(".")[0]
    return {"localhost", own, short, f"{short}.local"} | {
        name.lower() for name in settings.names
    }


def refusal(method: str, host: str, origin: str | None, names: set[str]) -> str | None:
    """Why a request isn't answered, or None."""
    try:
        name = (urlsplit(f"//{host}").hostname or "").rstrip(".")
        sent_by = "" if origin is None else urlsplit(origin).netloc.lower()
    except ValueError:
        return "That isn't an address."
    try:
        ipaddress.ip_address(name)
    except ValueError:
        if name not in names:
            return (
                f"This page was opened as {name!r}. Add that name to `names` in"
                " benchtop.toml, or open it by its address."
            )
    if method not in ("GET", "HEAD") and sent_by != host.lower():
        return "That didn't come from this page."
    return None


class Gate:
    """``refusal`` in front of every request."""

    def __init__(self, app, names: set[str]) -> None:
        self.app, self.names = app, names

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http":
            request = Request(scope)
            said = request.headers
            why = refusal(
                request.method, said.get("host", ""), said.get("origin"), self.names
            )
            if why is not None:
                await PlainTextResponse(why, 403)(scope, receive, send)
                return
        await self.app(scope, receive, send)


def build(bench: Bench) -> Gate:
    async def page(request: Request) -> Response:
        name = FILES.get(request.path_params["name"])
        if name is None:
            return PlainTextResponse("There's no such page.", 404)
        return FileResponse(PAGE / name, headers=HEADERS)

    async def events(request: Request) -> Response:
        return StreamingResponse(
            bench.watch(), media_type="text/event-stream", headers=HEADERS
        )

    async def stop(request: Request) -> Response:
        bench.press_stop()
        return JSONResponse({"sent": True}, 202, headers=HEADERS)

    @asynccontextmanager
    async def life(app: Starlette) -> AsyncIterator[None]:
        looking = asyncio.create_task(bench.keep_looking())
        yield
        looking.cancel()
        await bench.finish_stop()  # one that was taken goes out, also in a restart

    routes = [
        Route("/events", events),
        Route("/stop", stop, methods=["POST"]),
        Route("/{name:path}", page),
    ]
    return Gate(Starlette(routes=routes, lifespan=life), known_names(bench.settings))


async def check(path: Path, settings: Settings) -> int:
    """What ``--check`` says."""
    print(f"page: http://{settings.listen}:{settings.port}")
    print(f"names: {', '.join(sorted(known_names(settings)))}, and any plain address")
    try:
        view = await door.ask(path, "view", VIEW_S)
    except door.NoDoor:
        print(f"door: nobody at {path}. Is Beamfind running?")
    except door.OtherVersion as e:
        print(f"door: version {e}, and this page knows {door.VERSION}. Update both")
    except door.NoAnswer as e:
        print(f"door: no whole answer at {path} ({e})")
    else:
        print(f"door: found, Beamfind {view['version']}")
        return 0
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="benchtop", description="The bench's web page."
    )
    parser.add_argument(
        "--config", type=Path, default=FILE, help="default: %(default)s"
    )
    parser.add_argument(
        "--door", type=Path, help="Beamfind's door (default: where it is)"
    )
    parser.add_argument("--port", type=int, help="in place of the one in the settings")
    parser.add_argument(
        "--check", action="store_true", help="say what it finds, and end"
    )
    args = parser.parse_args()
    try:
        settings = load(args.config.expanduser())
    except SettingsError as e:
        print(f"benchtop: {e}", file=sys.stderr)
        return 2
    if args.port is not None:
        settings = Settings(settings.listen, args.port, settings.names, settings.looks)
    path = args.door or door.door_path()
    if path is None:
        print("benchtop: no door: give --door, or set XDG_RUNTIME_DIR", file=sys.stderr)
        return 2
    if args.check:
        return asyncio.run(check(path, settings))
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s"
    )
    # A door that was named is a test's or a demo's: nothing is started for it.
    bench = Bench(path, settings, None if args.door else start_beamfind)
    uvicorn.run(
        build(bench),
        host=settings.listen,
        port=settings.port,
        log_level="warning",
        timeout_graceful_shutdown=1,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
