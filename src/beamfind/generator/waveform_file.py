"""Read one cycle of sample codes without quoting file contents in errors."""

import os
import re
import socket
import stat
from codecs import BOM_UTF8
from io import BytesIO

from beamfind.generator.hooks import WaveformHooks
from beamfind.instruments.base import ToolError

_MAX_BYTES = 4 * 1024**2
_INTEGER = re.compile(r"([+-]?)([0-9]+)")
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def _open_nonblocking(path: str, _flags: int) -> int:
    return os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)


def _read(path: str) -> bytes:
    if not os.path.isabs(path):
        raise ToolError("Give an absolute path on the machine where Beamfind runs.")
    try:
        # Opening a serial device can change its control lines. Check before
        # opening, then check the descriptor in case the path changed.
        if not stat.S_ISREG(os.stat(path).st_mode):
            raise OSError
        with open(path, "rb", opener=_open_nonblocking) as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise OSError
            # Keep only the prefix needed to locate the limit, even if the file grows.
            data = source.read(_MAX_BYTES)
            if info.st_size > _MAX_BYTES or source.read(1):
                line = data.count(b"\n") + 1
                raise ToolError(f"The file exceeds 4 MiB on line {line}.")
            return data
    except OSError, ValueError:
        host = socket.gethostname()
        raise ToolError(
            f"Beamfind can't read {path} on {host}.",
            next_step=f"If Claude Code runs on another machine, copy the file to {host}"
            " first, for example with scp over the same ssh connection.",
        ) from None


def _fields(raw: bytes, line: int) -> list[str]:
    try:
        if b"\x00" in raw:
            raise ValueError
        text = raw.decode("utf-8").removesuffix("\r\n").removesuffix("\n")
    except ValueError:
        raise ToolError(f"Line {line} must be UTF-8 text.") from None
    text = text.replace("\t", " ")
    if not text.isprintable():
        raise ToolError(f"Line {line} contains an invalid separator.")
    if "," not in text:
        return text.split()
    return [field.strip(" ") for field in text.split(",")]


def read_waveform(path: str, memory: WaveformHooks) -> tuple[list[int], str]:
    low, high = memory.waveform_codes
    max_digits = len(str(max(abs(low), abs(high))))
    minimum, maximum = memory.waveform_length
    points = []
    first = True
    columns = None
    count = 0
    line = 0
    data = _read(path).removeprefix(BOM_UTF8)
    for line, raw in enumerate(BytesIO(data), 1):
        fields = _fields(raw, line)
        if not fields:
            continue
        # A CSV header may leave the index unnamed, as in pandas' ",0".
        if "" in fields and not (
            first and len(fields) == 2 and not fields[0] and fields[1]
        ):
            raise ToolError(f"A value is missing on line {line}.")
        if first:
            first = False
            if not all(_NUMBER.fullmatch(field) for field in fields):
                first_line = f"Line {line} was skipped as a header."
                continue
            first_line = f"Line {line} was read as a sample."
        if len(fields) > 2:
            raise ToolError(
                f"Line {line} has {len(fields)} fields. Give one column of sample codes,"
                " or an index or time column and then the codes."
            )
        if columns is None:
            columns = len(fields)
        elif len(fields) != columns:
            noun = "field" if columns == 1 else "fields"
            raise ToolError(
                f"Line {line} must have {columns} {noun} like the first data line."
            )
        if columns == 2 and not _NUMBER.fullmatch(fields[0]):
            raise ToolError(f"The index or time on line {line} must be a number.")
        try:
            match = _INTEGER.fullmatch(fields[-1])
            if not match:
                raise ValueError
            sign, digits = match.groups()
            digits = digits.lstrip("0") or "0"
            if len(digits) > max_digits:
                raise ValueError
            code = int(sign + digits)
            if not low <= code <= high:
                raise ValueError
        except ValueError:
            raise ToolError(
                f"Each point on line {line} must be a whole number from {low} to {high}."
            ) from None
        count += 1
        if count <= maximum:
            points.append(code)

    if not minimum <= count <= maximum:
        noun = "point" if count == 1 else "points"
        where = f" through line {line}" if line else ""
        raise ToolError(
            f"The file has {count} {noun}{where}. Give {minimum} to {maximum} points."
        )
    return points, first_line
