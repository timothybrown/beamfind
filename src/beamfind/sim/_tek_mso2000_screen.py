"""The simulated MSO2000's screenshot: a graticule and the record's own traces.

It is a plain drawing in Beamfind's own layout, not a copy of the scope's screen, and
says that it's simulated. ``draw`` takes what is on screen and returns a PNG.
"""

import struct
import zlib
from collections.abc import Mapping

import numpy as np

SIZE = (480, 234)  # the display's resolution (bench 2026-12-13 13:33Z)
LEFT, TOP, WIDE, HIGH = 20, 18, 440, 192  # the graticule: 10 by 8 divisions
DIVISION = HIGH // 8
BACKGROUND, GRID = (12, 14, 20), (52, 56, 66)
AXIS, TEXT = (92, 98, 112), (170, 176, 190)
COLOURS = {
    "CH1": (255, 214, 64),
    "CH2": (72, 200, 255),
    "CH3": (255, 104, 196),
    "CH4": (104, 226, 128),
}
# Each character, then its seven rows of five dots in base 32, the leftmost dot the
# high bit.
GLYPHS = (
    "0ehjlphe 14c4444e 2eh1248v 3v2421he 426aiv22 5vgu11he 668guhhe 7v124888 "
    "8ehhehhe 9ehhf12c .00000cc /01248g0 Aehhvhhh Cehggghe Dshhhhhs Evgguggv "
    "Hhhhvhhh Ie44444e Lggggggv Mhrllhhh Sfgge11u Tv444444 Uhhhhhhe Vhhhhha4 "
    "d11djhhf i40c444e m00qllhh n00mphhh s00fge1u u00hhhjd v00hhha4"
)
FONT = {g[0]: [int(row, 32) for row in g[1:]] for g in GLYPHS.split()} | {" ": []}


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


def _trace(pixels: np.ndarray, codes: np.ndarray, levels: int, colour: tuple) -> None:
    """Each column from its lowest code to its highest, ``levels`` a division up from
    the centre. The code it shares with the next column joins the two."""
    edges = np.arange(WIDE + 1) * (codes.size - 1) // WIDE
    zero, scale = TOP + HIGH / 2, DIVISION / levels
    for x in range(WIDE):
        part = codes[edges[x] : edges[x + 1] + 1]
        top, bottom = round(zero - part.max() * scale), round(zero - part.min() * scale)
        if bottom >= TOP and top <= TOP + HIGH:  # else it is off the screen
            pixels[max(top, TOP) : min(bottom, TOP + HIGH) + 1, LEFT + x] = colour


def draw(
    traces: Mapping[str, tuple[np.ndarray, str]], time_text: str, levels: int
) -> bytes:
    """``traces``: each channel's codes, ``levels`` a division, and its scale."""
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
    _write(pixels, right - 6 * len(time_text), 5, time_text, TEXT)
    x = LEFT
    for name, (codes, scale) in traces.items():
        _trace(pixels, codes, levels, COLOURS[name])
        x = _write(pixels, x, bottom + 10, f"{name} {scale}/div", COLOURS[name]) + 12
    return png(width, height, pixels.tobytes())
