"""The Python module a storage type signs in with, imported at its first use. One that is not
there, one this PC refuses to load (an antivirus) and one that does not work are three failures,
worded the same way for every storage type and saying what to do (:mod:`extra_modules`)."""

from __future__ import annotations

import importlib
from typing import Any

from .evidence_store import StorageFailure

#: :attr:`StorageFailure.reason` of the three failures.
MISSING, BLOCKED, BROKEN = "module_missing", "module_blocked", "module_broken"


def load_driver(module: str, backend: str) -> Any:
    """*module* of the storage type *backend*, imported. One that the other app installed since
    this one started is found here. A :class:`StorageFailure` when it cannot be loaded, of the
    kind that keeps what waits to be sent: installing the module is all it takes."""
    from . import extra_modules  # here: the server kit runs this client and installs nothing

    try:
        try:
            return importlib.import_module(module)
        except ModuleNotFoundError:
            if not extra_modules.look():
                raise
            return importlib.import_module(module)
    except ModuleNotFoundError as exc:
        raise StorageFailure(
            "unreachable",
            MISSING,
            extra_modules.missing_text(backend),
            f"the Python module {exc.name or module} was not found",
        ) from exc
    except Exception as exc:  # a file cut short, or of another version, raises any of them
        if not _refused(exc):
            raise StorageFailure(
                "unreachable",
                BROKEN,
                extra_modules.unloadable_text(backend),
                f"{module}: {type(exc).__name__}: {exc}",
            ) from exc
        raise StorageFailure(
            "unreachable",
            BLOCKED,
            extra_modules.blocked_text(backend),
            f"{module}: {exc}",
        ) from exc


def _refused(exc: Exception) -> bool:
    """The PC kept a file of the module from being read, or a compiled part of it from loading."""
    native = str(getattr(exc, "path", None) or "").endswith((".pyd", ".dll", ".so"))
    return isinstance(exc, PermissionError) or (isinstance(exc, ImportError) and native)
