"""The simulated MSO2000's screenshot: a graticule and the record's own traces.

It is a plain drawing in Beamfind's own layout, not a copy of the scope's screen, and
says that it's simulated. ``draw`` takes what is on screen and returns a PNG.
"""

import struct
import zlib
from collections.abc import Mapping

import numpy as np

SIZE = (480, 234)  # the display's resolution (bench 2026-12-13 13:33Z)
LEFT, TOP, WIDE, HIGH = 26, 18, 440, 192  # the graticule: 10 by 8 divisions
DIVISION = HIGH // 8
BACKGROUND, GRID = (12, 14, 20), (52, 56, 66)
AXIS, TEXT = (92, 98, 112), (170, 176, 190)
COLOURS = {
    "CH1": (255, 214, 64),
    "CH2": (72, 200, 255),
    "CH3": (255, 104, 196),
    "CH4": (104, 226, 128),
}
LINE = (168, 148, 255)
# Each character's seven rows of five dots, the leftmost dot the high bit.
FONT = {
    key: tuple(int(row, 32) for row in rows)
    for key, rows in {
        "0": "ehjlphe",
        "1": "4c4444e",
        "2": "eh1248v",
        "3": "v2421he",
        "4": "26aiv22",
        "5": "vgu11he",
        "6": "68guhhe",
        "7": "v124888",
        "8": "ehhehhe",
        "9": "ehhf12c",
        ".": "00000cc",
        "/": "01248g0",
        "A": "ehhvhhh",
        "C": "ehggghe",
        "D": "shhhhhs",
        "E": "vgguggv",
        "H": "hhhvhhh",
        "I": "e44444e",
        "L": "ggggggv",
        "M": "hrllhhh",
        "S": "fgge11u",
        "T": "v444444",
        "U": "hhhhhhe",
        "V": "hhhhha4",
        "d": "11djhhf",
        "i": "40c444e",
        "m": "00qllhh",
        "n": "00mphhh",
        "s": "00fge1u",
        "u": "00hhhjd",
        "v": "00hhha4",
        " ": "0000000",
    }.items()
}


def png(width: int, height: int, rgb: bytes) -> bytes:
    """8-bit RGB pixels, row by row, as a PNG."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(kind + data)
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)

    step = 3 * width
    rows = b"".join(b"\x00" + rgb[y * step : (y + 1) * step] for y in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows, 6))
        + chunk(b"IEND", b"")
    )


def _write(pixels: np.ndarray, x: int, y: int, text: str, colour: tuple) -> int:
    """``text`` with its top left at ``x``, ``y``. Return where the next goes."""
    for character in text:
        for down, row in enumerate(FONT[character]):
            for across in range(5):
                if row >> (4 - across) & 1:
                    pixels[y + down, x + across] = colour
        x += 6
    return x


def _trace(
    pixels: np.ndarray, samples: np.ndarray, zero: float, scale: float, colour: tuple
) -> None:
    """Each column from the lowest to the highest of its samples, joined to the one
    before. ``zero`` is the row of a sample of 0, and ``scale`` rows a unit."""
    starts = np.arange(WIDE) * samples.size // WIDE
    lows = np.minimum.reduceat(samples, starts).astype(float)
    highs = np.maximum.reduceat(samples, starts).astype(float)
    before = slice(None, -1)
    joined_low = np.minimum(lows[1:], highs[before])
    joined_high = np.maximum(highs[1:], lows[before])
    lows[1:], highs[1:] = joined_low, joined_high
    for x, (low, high) in enumerate(zip(lows, highs, strict=True), LEFT):
        top, bottom = round(zero - high * scale), round(zero - low * scale)
        if bottom >= TOP and top <= TOP + HIGH:  # else it is off the screen
            pixels[max(top, TOP) : min(bottom, TOP + HIGH) + 1, x] = colour


def draw(
    traces: Mapping[str, tuple[np.ndarray, str]],
    lines: Mapping[str, np.ndarray],
    time_text: str,
    levels: int,
) -> bytes:
    """``traces``: each channel's codes, ``levels`` a division up from the centre, and
    its scale. ``lines``: each digital line's 0s and 1s. An empty screen has neither."""
    width, height = SIZE
    pixels = np.empty((height, width, 3), dtype=np.uint8)
    pixels[:] = BACKGROUND
    right, bottom = LEFT + WIDE, TOP + HIGH
    for row in range(9):
        pixels[TOP + row * DIVISION, LEFT : right + 1 : 4] = GRID
    for column in range(11):
        pixels[TOP : bottom + 1 : 4, LEFT + column * WIDE // 10] = GRID
    pixels[TOP + HIGH // 2, LEFT : right + 1 : 2] = AXIS
    pixels[TOP : bottom + 1 : 2, LEFT + WIDE // 2] = AXIS
    _write(pixels, LEFT, 5, "SIMULATED", TEXT)
    x = LEFT
    for name, (codes, scale) in traces.items():
        _trace(pixels, codes, TOP + HIGH / 2, DIVISION / levels, COLOURS[name])
        x = _write(pixels, x, bottom + 10, f"{name} {scale}/div", COLOURS[name]) + 12
    for i, (name, bits) in enumerate(reversed(lines.items())):
        zero = bottom - 3 - 12 * i
        _trace(pixels, bits, zero, 7, LINE)
        _write(pixels, 4, zero - 7, name, LINE)
    _write(pixels, right - 6 * len(time_text), 5, time_text, TEXT)
    return png(width, height, pixels.tobytes())
