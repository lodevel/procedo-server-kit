"""The files of a project folder that hold a key and so never leave this PC with it: an AI
provider's configuration (``opencode.json``) and a private key file, whether a sign-in uses it or
not. The one rule (:func:`stays`) for the sync, its conflict answers, the renames it waits for, the
project zip, a move and a copy.

It is this app's own rule, beside the paths the server contract names
(:mod:`project_never_travels`): a server is not asked to refuse them. What is in ``bundle/`` is not
looked at: it is what its packs shipped, signed.

Qt-free, stdlib only.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from .project_never_travels import may_hold_key

#: Why a private key file stays behind.
PRIVATE_KEY = "it is a private key file, which stays on this PC"
#: Why a file nobody could look into stays behind too.
UNREADABLE = "it cannot be read now, so it may be a private key file; the next time looks again"
#: Why an ``opencode.json`` stays behind.
PROVIDER = "it may hold an AI provider's key"
#: No private key file is larger; a larger file is never opened to look.
LARGEST = 32 * 1024
#: The first line of an OpenSSH or PEM private key, and of a PuTTY one.
_FIRST_LINE = re.compile(rb"\s*(?:-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|PuTTY-User-Key-File-)")


def private_key(rel: str, path: Path, size: int) -> str:
    """Why the project's file *rel* (at *path*, *size* bytes) stays here by its first line:
    :data:`PRIVATE_KEY`, or :data:`UNREADABLE` (``""``: it may go). A ``.json`` is never opened:
    it is the app's own format. Off the GUI thread."""
    named = rel.casefold()
    if size > LARGEST or named.endswith(".json") or named.startswith("bundle/"):
        return ""
    try:
        with open(path, "rb") as file:
            return PRIVATE_KEY if _FIRST_LINE.match(file.read(64)) else ""
    except OSError:
        return UNREADABLE


def stays(rel: str, path: Path, size: int) -> str:
    """Why the project's file *rel* stays on this PC because it holds a key (``""``: it may go)."""
    return PROVIDER if may_hold_key(rel) else private_key(rel, path, size)


def holds_key(rel: str, first: bytes) -> bool:
    """Whether a file taken along beside the project, already open, holds a key: *first*, its
    beginning, tells whatever its name and its size."""
    return may_hold_key(rel) or bool(_FIRST_LINE.match(first))


def left_behind(private: tuple[str, ...], where: object) -> str:
    """What to tell of the files a move or a copy left in *where* because they hold a key
    (``""``: none)."""
    if not private:
        return ""
    return f"Left in {where}, because a key file never goes with a project: {', '.join(private)}"


def put_back(private: tuple[str, ...], doomed: Path, source: Path) -> str:
    """The key files of a project a move set aside in *doomed*, back at their place in *source*:
    a sign-in finds its key file there. What to tell when one could not be (``""``: all were)."""
    for rel in private:
        try:
            (source / rel).parent.mkdir(parents=True, exist_ok=True)
            os.replace(doomed / rel, source / rel)
        except OSError as exc:
            return f"{rel} could not be put back ({exc}): it is in {doomed}, with the old project"
    return ""
