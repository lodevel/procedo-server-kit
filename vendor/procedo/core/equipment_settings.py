"""The shared equipment overrides stored with a text test and its releases."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Any

from . import atomic_write, file_cache, paths, project_identity

FILE = "equipment.json"

Value = str | int | float | bool | list[int] | None
Settings = dict[str, dict[str, Value]]
Revision = tuple[int, int]


def decode(data: bytes | None) -> Settings:
    """Read the selected version's overrides. An absent file means pack defaults."""
    if data is None:
        return {}
    try:
        return _validated(json.loads(data))
    except (ValueError, UnicodeError) as exc:
        raise OSError(f"{FILE} is invalid: {exc}") from exc


def _validated(settings: Any) -> Settings:
    if not isinstance(settings, dict):
        raise ValueError("expected an object keyed by equipment name")
    for eid, row in settings.items():
        if not isinstance(eid, str) or not eid or not isinstance(row, dict):
            raise ValueError(f"{eid!r} must name an equipment settings object")
        for name, value in row.items():
            if not isinstance(name, str) or not name or not _is_value(value):
                raise ValueError(f"invalid equipment setting {eid}.{name}")
    return settings


def _is_value(value: Any) -> bool:
    if value is None or type(value) in (str, bool, int):
        return True
    if type(value) is float:
        return math.isfinite(value)
    return isinstance(value, list) and all(type(item) is int for item in value)


def read_optional(test_dir: Path) -> Settings | None:
    """Read the current draft. An explicit empty object has already been initialized."""
    return read_snapshot(test_dir)[0]


def read_snapshot(test_dir: Path) -> tuple[Settings | None, Revision | None, bytes | None]:
    """Read the draft's overrides, the revision and the exact bytes that produced them."""
    try:
        with (Path(test_dir) / FILE).open("rb") as source:
            data = source.read()
            info = os.fstat(source.fileno())
    except FileNotFoundError:
        return None, None, None
    return decode(data), (info.st_size, info.st_mtime_ns), data


def revision(test_dir: Path) -> Revision | None:
    """Check that the settings still belong to the generation that read them."""
    try:
        info = (Path(test_dir) / FILE).stat()
    except FileNotFoundError:
        return None
    return info.st_size, info.st_mtime_ns


def read(test_dir: Path) -> Settings:
    """Read the draft's overrides, or an empty mapping for pack defaults."""
    return read_optional(test_dir) or {}


def encode(settings: Settings) -> bytes:
    """Canonical bytes of initialized settings."""
    return json.dumps(_validated(settings), ensure_ascii=False, indent=2).encode("utf-8")


def create(test_dir: Path, settings: Settings) -> Revision | None:
    """Initialize a draft's settings once, preserving any concurrent edit."""
    directory = Path(test_dir)
    with project_identity.project_config_lock(_project_for(directory), strict=True):
        path = _write_path(directory)
        try:
            info = atomic_write.create_bytes(path, encode(settings))
        except FileExistsError:
            return None
        file_cache.written(path)
        return info.st_size, info.st_mtime_ns


def set_value(test_dir: Path, eid: str, name: str, value: Value) -> bool:
    """Atomically set one validated project setting while preserving the other rows."""
    directory = Path(test_dir)
    with project_identity.project_config_lock(_project_for(directory), strict=True):
        path = _write_path(directory)
        settings = read(directory)
        settings.setdefault(eid, {})[name] = value
        atomic_write.write_json(path, _validated(settings))
        file_cache.written(path)
        return True


def _project_for(test_dir: Path) -> Path:
    if test_dir.parent.name != "tests" or any(
        paths.is_link(p) for p in (test_dir.parent, test_dir)
    ):
        raise OSError(f"{test_dir} is outside the project's test files or is linked")
    return test_dir.parent.parent


def _write_path(test_dir: Path) -> Path:
    _project_for(test_dir)
    path = test_dir / FILE
    if paths.is_link(path):
        raise OSError(f"{path} is linked")
    return path
