"""Asks Beamfind's door (``guide/door.md`` in Beamfind): one line out and one back."""

import asyncio
import json
import os
from pathlib import Path

VERSION = 1


class NoDoor(Exception):
    """There's nobody at the door: Beamfind isn't running, or not yet."""


class NoAnswer(Exception):
    """The door didn't give a whole answer."""


class Refused(NoAnswer):
    """The door says why not."""


class OtherVersion(Exception):
    """The door is of a version that this page doesn't know."""


def door_path() -> Path | None:
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    return Path(runtime) / "beamfind-door" / "door.sock" if runtime else None


def board_socket() -> Path | None:
    """Benchtop's own socket, where Claude's tool asks for a sheet."""
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    return Path(runtime) / "benchtop" / "board.sock" if runtime else None


async def ask(path: Path, what: str, timeout: float, **more) -> dict:
    try:
        async with asyncio.timeout(timeout):
            try:
                reader, writer = await asyncio.open_unix_connection(
                    str(path), limit=2**24
                )
            except (FileNotFoundError, ConnectionRefusedError) as e:
                raise NoDoor from e
            try:
                writer.write(json.dumps({"ask": what} | more).encode() + b"\n")
                await writer.drain()
                line = await reader.readuntil(b"\n")
            finally:
                writer.close()
        answer = json.loads(line)
    except (TimeoutError, asyncio.IncompleteReadError, OSError, ValueError) as e:
        raise NoAnswer(type(e).__name__) from e
    if not isinstance(answer, dict):
        raise NoAnswer("it isn't an object")
    if answer.get("door") != VERSION:
        raise OtherVersion(str(answer.get("door")))
    if "error" in answer:
        raise Refused(str(answer["error"]))
    return answer
