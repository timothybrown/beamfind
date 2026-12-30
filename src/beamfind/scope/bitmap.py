"""A scope's bitmap of its screen, as a PNG."""

import struct
import zlib

from beamfind.scope.types import PNG_SIGNATURE


def png_of(bitmap: bytes) -> bytes:
    """A PNG of a bitmap with a table of colors, such as BMPCOLOR's 256, or with 16, 24 or
    32 bits a point. ValueError for any other, or one that isn't whole."""
    import numpy as np

    if len(bitmap) < 54 or bitmap[:2] != b"BM":
        raise ValueError("it isn't a bitmap")
    start, _, wide, high, _, bits, packed = struct.unpack_from("<IIiiHHI", bitmap, 10)
    known = (
        packed == 0 if bits in (1, 4, 8, 24, 32) else bits == 16 and packed in (0, 3)
    )
    if not known or not (0 < wide <= 4096 and 0 < high <= 4096):
        raise ValueError(f"it has {bits} bits a point and is {wide} by {high}")
    table = 4 << bits if bits < 16 else 12 if packed else 0
    if start < 54 + table:
        raise ValueError(f"its points start at {start}, too early for its colors")
    # Both formats pack a row alike, but here each ends at a multiple of four bytes.
    used = (wide * bits + 7) // 8
    row = (used + 3) // 4 * 4
    points = np.frombuffer(bitmap, np.uint8, row * high, start).reshape(high, row)
    points = points[::-1, :used]
    parts = [(b"IHDR", struct.pack(">IIBBBBB", wide, high, 8, 2, 0, 0, 0))]
    if bits >= 24:  # blue, green and red, and in 32 bits one more
        points = points.reshape(high, wide, bits // 8)[:, :, 2::-1]
        points = points.reshape(high, 3 * wide)
    elif bits == 16:  # each color has some of the bits, by its mask
        masks = struct.unpack_from("<3I", bitmap, 54) if packed else (0x7C00, 0x3E0, 31)
        if not all(0 < mask < 1 << 16 for mask in masks):
            raise ValueError("its colors have no bits")
        both = np.frombuffer(points.tobytes(), "<u2").reshape(high, wide).astype(int)
        colors = [(both & mask) * 255 // mask for mask in masks]
        points = np.stack(colors, axis=2).astype(np.uint8).reshape(high, 3 * wide)
    else:
        colors = np.frombuffer(bitmap, np.uint8, table, start - table).reshape(-1, 4)
        parts = [
            (b"IHDR", struct.pack(">IIBBBBB", wide, high, bits, 3, 0, 0, 0)),
            (b"PLTE", colors[:, 2::-1].tobytes()),
        ]
    lines = np.zeros((high, points.shape[1] + 1), np.uint8)
    lines[:, 1:] = points  # each line begins with its filter, none
    parts += [(b"IDAT", zlib.compress(lines.tobytes())), (b"IEND", b"")]
    return PNG_SIGNATURE + b"".join(
        len(data).to_bytes(4) + kind + data + zlib.crc32(kind + data).to_bytes(4)
        for kind, data in parts
    )
