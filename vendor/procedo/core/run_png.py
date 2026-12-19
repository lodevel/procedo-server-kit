"""A run's PNG pictures stored compressed, without loss (owner 2026-11-26): some instruments write
their screenshots uncompressed (~1.8 MB for a 1024x600 scope capture, a few tens of KB once
compressed).

When a run is stored — the commit every storage goes through
(``evidence_store_fs_shared._local_manifest``), on the worker that stores it, before anything
hashes its files — each PNG is saved again under its own name, as :func:`compressed` makes it:
the same chunks in the same order, each one byte for byte but the image data, which is deflated
again into one chunk that inflates to the very same bytes. So the pixels are the same whatever
the picture (its colour type, bit depth, palette, interlacing) and nothing else of it changes but
Apple's ``iDOT`` (the byte offsets of the image data it no longer describes). A PNG that would not
get at least a quarter smaller (:data:`SMALLER`), or that cannot be read as one, is stored as it
is: a run is never refused for a picture. Nothing keeps the file as it was. Qt-free.
"""

from __future__ import annotations

import struct
import zlib

SIGNATURE = b"\x89PNG\r\n\x1a\n"
_IMAGE = b"IDAT"
_END = b"IEND"
#: Apple's private chunk: where the image data's halves start, wrong once it is deflated again.
_OFFSETS = b"iDOT"
#: A picture is saved again only when that leaves at most this share of its bytes: an uncompressed
#: one shrinks by 90 % or more, while a PNG some encoder compressed already gains under a fifth when
#: deflated again (a scope picture written at zlib's level 1: 101 KB -> 86 KB at level 6, 15 %), not
#: worth a rewrite and a new hash.
SMALLER = 0.75


def compressed(data: bytes) -> bytes:
    """*data*, a PNG file's bytes, with its image data deflated again when that leaves at most
    :data:`SMALLER` of its bytes; *data* itself when it does not, or when it is no PNG read whole
    here (no signature, a chunk cut short or whose CRC is wrong, bytes after its end, image data
    split by another chunk or that does not inflate)."""
    chunks = _chunks(data)
    image = [i for i, (kind, _raw) in enumerate(chunks) if kind == _IMAGE]
    if not image or image != list(range(image[0], image[-1] + 1)):
        return data
    try:
        pixels = zlib.decompress(b"".join(chunks[i][1][8:-4] for i in image))
    except zlib.error:
        return data
    body = zlib.compress(pixels)
    crc = zlib.crc32(_IMAGE + body)
    one = struct.pack(">I", len(body)) + _IMAGE + body + struct.pack(">I", crc)
    before, after = chunks[: image[0]], chunks[image[-1] + 1 :]
    out = b"".join(
        (
            SIGNATURE,
            *(raw for kind, raw in before if kind != _OFFSETS),
            one,
            *(raw for kind, raw in after if kind != _OFFSETS),
        )
    )
    return out if len(out) <= len(data) * SMALLER else data


def _chunks(data: bytes) -> list[tuple[bytes, bytes]]:
    """The PNG *data*'s chunks in order, each ``(kind, its bytes whole)``, up to and with its
    end; ``[]`` when *data* is not a PNG that ends there, every chunk's CRC right."""
    if not data.startswith(SIGNATURE):
        return []
    found, at = [], len(SIGNATURE)
    while at + 12 <= len(data):
        (size,) = struct.unpack_from(">I", data, at)
        end = at + 12 + size
        if end > len(data):
            return []
        if zlib.crc32(data[at + 4 : end - 4]) != struct.unpack_from(">I", data, end - 4)[0]:
            return []
        found.append((data[at + 4 : at + 8], data[at:end]))
        at = end
        if found[-1][0] == _END:
            return found if at == len(data) else []
    return []
