"""A project's board archive (ODB++ ``.tgz``): which file it is, and its checksum.

Both are file reads on the project folder — on a share, slow — so the project open asks them
off the GUI thread and hands the answers to the media panel.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path, PureWindowsPath
from typing import Any

log = logging.getLogger(__name__)
_checksums: dict[Path, tuple[tuple, str]] = {}  # archive -> (its size and time when read, its MD5)
_warned_ambiguous: set[Path] = set()  # folders already warned about: find() runs on every refresh


def configured(project_dir: Path) -> str:
    """The archive ``config.json:odb_archive`` names inside the project, as a relative POSIX
    path, whether or not it is there yet (a working copy downloads it after the open);
    ``""`` when it names none, or one outside the project."""
    try:
        data = json.loads((project_dir / "config" / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    raw = data.get("odb_archive") if isinstance(data, dict) else None
    if not isinstance(raw, str) or not raw:
        return ""
    named = Path(raw)
    if not named.is_absolute():
        return named.as_posix()
    try:
        return named.relative_to(project_dir).as_posix()
    except ValueError:
        return ""


def look(archive: Path) -> os.stat_result | OSError:
    """*archive*'s size and time, or why it cannot be read."""
    try:
        return archive.stat()
    except OSError as exc:
        return exc


def find(
    project_dir: Path, data: Any = None
) -> tuple[Path | None, os.stat_result | OSError | None]:
    """The project's archive: the one its ``config.json:odb_archive`` names (relative to the
    project root, or absolute), else the first ``*.tgz`` in the project root; None when there
    is none. With it, what :func:`look` says of it. *data*: the ``config.json`` if already read.

    A named archive that is not there is never another board: whoever opens it says which file is
    missing. But an absolute path (the Imaging page's Browse writes one) may be the project's own
    archive as another PC, or a folder moved since, names it: then it is the file of its name in
    the project root, when there is one."""
    if data is None:
        try:
            data = json.loads((project_dir / "config" / "config.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
    raw = data.get("odb_archive") if isinstance(data, dict) else None
    if isinstance(raw, str) and raw:
        named, here = project_dir / raw, project_dir / PureWindowsPath(raw).name
        found = look(named)
        if isinstance(found, FileNotFoundError) and PureWindowsPath(raw).anchor:
            found_here = look(here)
            if not isinstance(found_here, OSError):
                return here, found_here
        return named, found
    tgz_files = sorted(project_dir.glob("*.tgz"))
    if len(tgz_files) > 1 and project_dir not in _warned_ambiguous:
        _warned_ambiguous.add(project_dir)
        log.warning(
            "Ambiguous ODB archive: %d .tgz files in %s and no config.json odb_archive "
            "override — picking %s",
            len(tgz_files),
            project_dir,
            tgz_files[0].name,
        )
    return (tgz_files[0], look(tgz_files[0])) if tgz_files else (None, None)


def version(stat: os.stat_result) -> tuple[int, int]:
    """What tells one version of the file from the next: its size and time."""
    return stat.st_size, stat.st_mtime_ns


def checksum(archive: Path, version: tuple[int, int]) -> str:
    """MD5 of *archive*, whose size and time are *version*. Reads the whole file, once per
    version of it."""
    known = _checksums.get(archive)
    if known is not None and known[0] == version:
        return known[1]
    md5 = hashlib.md5()
    with open(archive, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            md5.update(chunk)
    _checksums[archive] = version, md5.hexdigest()
    return _checksums[archive][1]
