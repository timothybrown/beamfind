"""``benchtop-mcp``: one tool, with which Claude puts something on the whiteboard.

Claude Code starts it, here or over ssh, as it starts Beamfind's bridge. It hands each call
to the page's server on a socket of benchtop's own, one line of JSON in and one out.
"""

import argparse
import asyncio
import json
import os
import sys
from importlib.metadata import version
from pathlib import Path
from typing import Annotated, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat

from benchtop.door import board_socket

ANSWER_S = 300.0  # eight channels, each read from a slow disk
INSTRUCTIONS = (
    "benchtop is the web page that the user has open beside the bench. Use board_show to put"
    " a plot or a picture there when they ask to see something, or when a picture says it"
    " better than words. It only shows things: it reads no instrument and stops nothing."
)
DESCRIPTION = """\
Put a sheet on the whiteboard of the bench's web page, for the user to look at. Give it a \
`title`, a `text` of a sentence or two on what it shows, and exactly one of these:
- `capture`: a recording that Beamfind saved: its `id`, its `channels` ("digital" for the \
digital lines) and, for a part of it, `start_s` and `stop_s`. The page draws it. You send no \
points.
- `screen`: a scope's name, for the last picture of its screen that you took with Beamfind.
- `upload`: "png", "jpeg" or "lines", for a picture or a plot that you made. The result has \
an address. Send the file there with one HTTP PUT within two minutes, 2 MB at most.

A file of lines is JSON: {"x_unit": "s", "y_unit": "V", "series": [{"name": "CH1", "x0": 0, \
"dx": 0.001, "y": [0.1, null, 0.3]}]}, with up to 8 series in base units. A null is a gap. In \
seconds, count `x0` from the start of the log.
The sheet keeps its own copy, so it stays when Beamfind deletes the recording. The page keeps \
the newest 50. Everybody who can open the page sees them. You can't see the page, and nothing \
on it comes back to you. The result says how many have it open."""
NOT_RUNNING = (
    "benchtop isn't running, so nothing was put up. Ask the user to start it on the lab"
    " machine: systemctl --user start benchtop"
)
ONE_OF = "Give exactly one of capture, screen and upload."


class Capture(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    channels: Annotated[list[str], Field(min_length=1, max_length=8)]
    start_s: FiniteFloat | None = None
    stop_s: FiniteFloat | None = None


async def ask(path: Path | None, asked: dict) -> str:
    """What the page's server says to it. A ToolError says why nothing went up."""
    try:
        if path is None:
            raise FileNotFoundError
        async with asyncio.timeout(ANSWER_S):
            reader, writer = await asyncio.open_unix_connection(str(path))
            try:
                writer.write(json.dumps(asked).encode() + b"\n")
                answer = json.loads(await reader.readuntil(b"\n"))
            finally:
                writer.close()
    except (FileNotFoundError, ConnectionRefusedError) as e:
        raise ToolError(NOT_RUNNING) from e
    except (TimeoutError, asyncio.IncompleteReadError, OSError, ValueError) as e:
        raise ToolError(
            "benchtop gave no whole answer, so the sheet may not be up."
        ) from e
    if "error" in answer:
        raise ToolError(answer["error"])
    return answer["said"]


def build(path: Path | None) -> MCPServer:
    server = MCPServer(
        "benchtop",
        instructions=INSTRUCTIONS,
        version=version("benchtop"),
        log_level="WARNING",
    )

    @server.tool(
        title="Show something on the bench's page",
        description=DESCRIPTION,
        annotations=ToolAnnotations(destructive_hint=False, open_world_hint=False),
        structured_output=False,
    )
    async def board_show(
        title: Annotated[str, Field(min_length=1, max_length=100)],
        text: Annotated[str, Field(max_length=600)],
        capture: Capture | None = None,
        screen: str | None = None,
        upload: Literal["png", "jpeg", "lines"] | None = None,
    ) -> str:
        given = {"screen": screen, "upload": upload}
        given["capture"] = capture and capture.model_dump(exclude_none=True)
        given = {key: value for key, value in given.items() if value}
        if len(given) != 1:
            raise ToolError(ONE_OF)
        # "client port server port", if Claude Code came over ssh.
        ssh = os.environ.get("SSH_CONNECTION", "").split()
        reached = {"reached_at": ssh[2]} if len(ssh) == 4 else {}
        return await ask(path, {"title": title, "text": text} | given | reached)

    return server


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="benchtop-mcp", description="Lets Claude use benchtop's whiteboard."
    )
    parser.add_argument(
        "--socket", type=Path, help="the page's socket (default: where it is)"
    )
    build(parser.parse_args().socket or board_socket()).run("stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
