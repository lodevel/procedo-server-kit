"""PNG files written chunk by chunk with the standard library alone, for the pins of the run's PNG
pictures stored compressed (``test_run_png``) and the storage conformance case, which the server
kit runs and ships: no Pillow (``png_screenshots`` draws with it, for ``test_run_png`` alone)."""

from __future__ import annotations

import struct
import zlib

from procedo.core.run_png import SIGNATURE


def chunk(kind: bytes, body: bytes) -> bytes:
    """One chunk of a PNG file: its length, *kind*, *body* and their CRC."""
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))


def raw_rgb(width: int, height: int, rows: bytes) -> bytes:
    """An 8-bit RGB picture written uncompressed (zlib's level 0), as some instruments write
    their screenshots: *rows*, its scanlines, each its filter byte first."""
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"".join(
        (
            SIGNATURE,
            chunk(b"IHDR", header),
            chunk(b"IDAT", zlib.compress(rows, 0)),
            chunk(b"IEND", b""),
        )
    )
