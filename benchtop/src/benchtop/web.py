"""The web server: the page, its events, and the Stop.

It can only do what Beamfind's door does: look, have the instruments read and stop. While somebody watches, it asks for
the view once a second, and sends each watcher the words for it (``words.rows``).

It also keeps the whiteboard (``board.py``). Claude's tool (``mcp_server.py``) asks for a sheet
on a socket of benchtop's own, which only this account can open.

**A Stop is sent again until a whole answer comes:** when there's no door, when the connection
closes, while the answer says ``again``, and once more if somebody presses it meanwhile. Until
then every output is shown as unknown. A restart of this server waits for it.

**Who gets in:** anybody who can reach the address. Two checks keep another web page in the
same browser out. The name that the page was opened by must be one that we know, and a POST
must come from this page. Only an upload to the whiteboard may come from elsewhere than a
browser, to an address that nobody can guess.
"""

import argparse
import asyncio
import base64
import ipaddress
import json
import logging
import math
import os
import socket
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn
from starlette.applications import Starlette
from starlette.requests import ClientDisconnect, Request
from starlette.responses import (
    FileResponse,
    JSONResponse,
    PlainTextResponse,
    Response,
    StreamingResponse,
)
from starlette.routing import Route

from benchtop import door
from benchtop.board import TOO_BIG, UPLOAD_MAX, Board, NotUp
from benchtop.settings import FILE, Settings, SettingsError, load
from benchtop.words import CANNOT_READ, NOT_READING, countdown, put_up, rows, source

log = logging.getLogger("benchtop")
PAGE = Path(__file__).parent / "page"
FILES = {
    "": "index.html",
    **{name: name for name in ("page.css", "page.js", "icon.svg")},
    **{f"fonts/{p.name}": f"fonts/{p.name}" for p in (PAGE / "fonts").iterdir()},
}
STATE = "~/.local/state/benchtop"
EVERY_S, AGAIN_S, GIVE_UP_S = 1.0, 0.5, 120.0
VIEW_S, STOP_S, START_S = 2.0, 90.0, 20.0
READ_S, READING_S = 5.0, 300.0  # how often, and how long, a press reads
SAID_S = 10.0  # how long the page says that a press began nothing
NOT_RUNNING = "Beamfind isn't running. Nothing here is known."
STRANGE = "Beamfind's answer can't be read. Nothing here is known."
ONLY_HERE = (
    " This address works only on the lab machine itself, since the page listens there alone."
    " From another computer, show a `capture` or a `screen`. Or the user can set `listen` in"
    " benchtop.toml, which opens the page to everybody on the lab machine's networks."
)
NO_VIEW = "Beamfind doesn't answer. Nothing here is known."
HEADERS = {
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-cache",
    # So the browser keeps no idle connection. After a network loss those are dead, and a Stop
    # or the next try for news could go out on one and wait for minutes.
    "Connection": "close",
}

LASTS = {"Cache-Control": "max-age=86400, immutable"}  # its address changes with it
NO_BOARD = "This page has no whiteboard."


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
        board: Board | None = None,
    ) -> None:
        self.path, self.settings, self._start = path, settings, start
        self.board = board
        self._pictures: dict[str, tuple[float, bytes]] = {}
        self.view: dict | None = None
        self.problem = ""
        self.stop: dict | None = None
        self.watching = 0
        self._news = asyncio.Condition()
        self._presses, self._sending = 0, False
        self._stopping: asyncio.Task[None] | None = None
        self._reading: asyncio.Task[None] | None = None
        self._until = 0.0  # when it ends by itself
        self._why: dict[str, str | None] = {}  # what the door didn't read
        self._not_reading, self._said = -math.inf, ""  # when a press last began nothing

    def rows(self) -> dict:
        looks, now = self.settings.looks, time.time()
        try:
            shown = rows(self.view, self.problem, self.stop, looks, now, self._why)
        except KeyError, TypeError, ValueError, AttributeError:
            log.exception("couldn't word what the door said")
            shown = rows(None, STRANGE, None, looks, now)
        clock, label = time.monotonic(), "Read now"
        if self._reading is not None:
            label = f"End reading, {countdown(self._until - clock)}"
        elif clock - self._not_reading < SAID_S:
            shown["bar"]["said"] = [self._said, *shown["bar"]["said"]]
        return shown | {
            "sheets": self.board.sheets if self.board else [],
            "read": label,
            "reading": self._reading is not None,
        }

    async def picture(self, name: str) -> bytes | None:
        """The last one of a scope's screen. The door is asked again only for a newer one."""
        units = (self.view or {}).get("instruments", ())
        taken = next((u["picture_at"] for u in units if u["name"] == name), None)
        if taken is None:
            return None
        if self._pictures.get(name, (None,))[0] != taken:
            shot = await door.ask(self.path, "picture", VIEW_S, instrument=name)
            self._pictures[name] = shot["taken_at"], base64.b64decode(shot["png"])
        return self._pictures[name][1]

    def address(self, reached_at: str | None) -> str:
        """How Claude's computer reaches the page: as the settings say, or by the address that
        its ssh came to."""
        if self.settings.address:
            return self.settings.address.rstrip("/")
        host = self.settings.listen
        if host in ("0.0.0.0", "::"):
            host = reached_at or "localhost"
            if ":" in host and self.settings.listen == "0.0.0.0":
                host = ipv4_beside(host)
        host = f"[{host}]" if ":" in host else host
        return f"http://{host}:{self.settings.port}"

    async def put_up(self, asked: dict) -> dict:
        """What Claude's tool hears of a sheet that it asked for."""
        address = self.address(asked.get("reached_at"))
        try:
            token = await self.board.show(asked)
        except NotUp as e:
            return {"error": str(e)}
        await self.tell()
        if token is None:
            return {"said": put_up(asked["title"], self.watching, address)}
        said = (
            f"Send the file within two minutes: curl -T FILE {address}/board/{token} The"
            " sheet appears when it has arrived."
        )
        alone = not self.settings.address and local(self.settings.listen)
        return {"said": said + (ONLY_HERE if alone else "")}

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
        await self.tell()

    async def tell(self) -> None:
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

    def press_read(self) -> None:
        """Two pages can press at once, so a press never ends what another began."""
        self._until = time.monotonic() + READING_S
        if self._reading is None:
            self._reading = asyncio.create_task(self._read())

    def end_reading(self) -> None:
        if self._reading is not None:
            self._reading.cancel()
            self._reading, self._why = None, {}

    async def _read(self) -> None:
        """Have everything read once, and then what may be read again and again."""
        more: dict = {}
        try:
            while time.monotonic() < self._until and (self.watching or not more):
                answer = await door.ask(self.path, "read_now", VIEW_S, **more)
                its = answer.get("instruments", {})
                self._why = {name: one.get("why") for name, one in its.items()}
                more = {"repeat": True}
                await asyncio.sleep(READ_S)
        except Exception as e:  # noqa: BLE001 - the button must come back
            log.warning("couldn't have the instruments read: %r", e)
            if not more:
                self._not_reading = time.monotonic()
                old = isinstance(e, door.Refused)
                self._said = CANNOT_READ if old else NOT_READING
        self._reading, self._why = None, {}

    def press_stop(self) -> None:
        """A press while one is on its way is sent after that one."""
        self.end_reading()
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
        await self.tell()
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


def ipv4_beside(address: str) -> str:
    """The IPv4 address of the network port that has this IPv6 one: an ssh over IPv6 came
    there, and the page may listen on IPv4 alone. This computer's name if there's none."""
    with suppress(OSError, subprocess.SubprocessError, ValueError):
        for port in json.loads(
            subprocess.check_output(["ip", "-j", "addr"], timeout=2)
        ):
            has = port.get("addr_info", [])
            if any(one.get("local") == address.partition("%")[0] for one in has):
                for one in has:
                    if one.get("family") == "inet":
                        return one["local"]
    return socket.gethostname()


def local(listen: str) -> bool:
    """Whether only this computer can open the page."""
    try:
        return ipaddress.ip_address(listen).is_loopback
    except ValueError:
        return listen == "localhost"


def known_names(settings: Settings) -> set[str]:
    own = socket.gethostname().lower()
    short = own.partition(".")[0]
    given = {*settings.names, urlsplit(settings.address).hostname or "localhost"}
    return {"localhost", own, short, f"{short}.local"} | {n.lower() for n in given}


def refusal(
    method: str, host: str, origin: str | None, names: set[str], path: str = "/"
) -> str | None:
    """Why a request isn't answered, or None. An upload comes from no page, so it has no
    ``Origin``. One that has another page's is refused there too."""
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
    if method == "PUT" and path.startswith("/board/") and origin is None:
        return None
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
                request.method,
                said.get("host", ""),
                said.get("origin"),
                self.names,
                request.url.path,
            )
            if why is not None:
                await PlainTextResponse(why, 403)(scope, receive, send)
                return
        await self.app(scope, receive, send)


async def listen_to_claude(bench: Bench, path: Path | None) -> asyncio.Server | None:
    """Answer ``benchtop-mcp``. Without it the page works all the same."""

    async def answer(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            said = await bench.put_up(json.loads(await reader.readuntil(b"\n")))
            writer.write(json.dumps(said).encode() + b"\n")
            await writer.drain()
        except asyncio.IncompleteReadError, OSError:
            pass  # gone
        except Exception:
            log.exception("couldn't answer Claude's tool")
        finally:
            writer.close()

    if bench.board is None or path is None:
        return None
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        server = await asyncio.start_unix_server(answer, str(path))
        path.chmod(0o600)
    except OSError:
        log.exception("Claude can't use the whiteboard")
        return None
    return server


def build(bench: Bench, claude: Path | None = None) -> Gate:
    """``claude``: the socket on which Claude's tool asks for sheets."""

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

    async def read(request: Request) -> Response:
        bench.end_reading() if "end" in request.query_params else bench.press_read()
        return JSONResponse({"pressed": True}, 202, headers=HEADERS)

    async def picture(request: Request) -> Response:
        try:
            png = await bench.picture(request.path_params["name"])
        except door.NoDoor, door.NoAnswer, door.OtherVersion:
            png = None
        if png is None:
            return PlainTextResponse("There's no such picture.", 404)
        return Response(png, media_type="image/png", headers=HEADERS | LASTS)

    async def sheet(request: Request) -> Response:
        board, name = bench.board, request.path_params["name"]
        if board is None or name not in [entry["id"] for entry in board.sheets]:
            return PlainTextResponse("There's no such sheet.", 404)
        try:
            its = await asyncio.to_thread(board.read, name)
        except OSError, ValueError:
            log.exception("couldn't read a sheet")
            return PlainTextResponse("The sheet can't be read.", 500)
        if request.url.path.endswith("/image"):
            if (kind := its.get("image")) is None:
                return PlainTextResponse("It has no picture.", 404)
            path = board.folder / f"{name}.{kind}"
            return FileResponse(
                path, media_type=f"image/{kind}", headers=HEADERS | LASTS
            )
        shown = {key: its.get(key) for key in ("title", "text", "plots", "notes")}
        shown["source"] = source(its["from"], its["put_up"])
        return JSONResponse(shown, headers=HEADERS)

    async def upload(request: Request) -> Response:
        token, body = request.path_params["name"], bytearray()
        try:
            if bench.board is None:
                raise NotUp(NO_BOARD, 404)
            bench.board.offered(token)
            if int(request.headers.get("content-length", 0)) > UPLOAD_MAX:
                raise NotUp(TOO_BIG, 413)
            async for part in request.stream():
                body += part
                if len(body) > UPLOAD_MAX:
                    raise NotUp(TOO_BIG, 413)
            await bench.board.take(token, bytes(body))
        except NotUp as e:
            return PlainTextResponse(f"{e}\n", e.status, headers=HEADERS)
        except ClientDisconnect:
            return Response(status_code=400)
        await bench.tell()
        return PlainTextResponse("On the whiteboard.\n", headers=HEADERS)

    @asynccontextmanager
    async def life(app: Starlette) -> AsyncIterator[None]:
        looking = asyncio.create_task(bench.keep_looking())
        listener = await listen_to_claude(bench, claude)
        yield
        looking.cancel()
        bench.end_reading()
        if listener is not None:
            listener.close()
        await bench.finish_stop()  # one that was taken goes out, also in a restart

    routes = [
        Route("/events", events),
        Route("/stop", stop, methods=["POST"]),
        Route("/read", read, methods=["POST"]),
        Route("/picture/{name}", picture),
        Route("/board/{name}/image", sheet),
        Route("/board/{name}", sheet),
        Route("/board/{name}", upload, methods=["PUT"]),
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
    parser.add_argument(
        "--state", type=Path, help="where the whiteboard's sheets are kept"
    )
    parser.add_argument(
        "--socket", type=Path, help="where Claude's tool asks (default: where it looks)"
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
        settings = replace(settings, port=args.port)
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
    state = args.state or Path(os.environ.get("STATE_DIRECTORY", STATE)).expanduser()
    board = Board(state, path)
    bench = Bench(path, settings, None if args.door else start_beamfind, board)
    uvicorn.run(
        build(bench, args.socket or door.board_socket()),
        host=settings.listen,
        port=settings.port,
        log_level="warning",
        timeout_graceful_shutdown=1,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
