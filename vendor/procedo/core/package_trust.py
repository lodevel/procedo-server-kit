"""Which packages' programs this PC lets run: asked once for exactly what runs.

Bench runs a program a package brings (an export package's ``extract.py``) only after the
user said yes to it once on this PC (:mod:`procedo.ui.package_trust_dialog`). The yes is kept
for an **approval**: the package's kind, id and version and the fingerprint of the copy that
runs (:func:`procedo.core.package_run.fingerprint`), so a changed file, a changed
``schema.json`` or another version is asked about again. Approvals are kept in this PC's
settings, never in a project: project sync brings packages nobody here chose. None is ever
taken back.

The app's own builtin packages are never asked about: decided by where package discovery found
the package (its *origin*, :attr:`export_packages.ExportPackage.origin`, from
:attr:`package_store.Package.place`), never by the name it shows, so a Local package called like
a builtin one is asked about all the same. The copy that runs holds only files of the package's
own folder (:func:`package_run.snapshot` refuses a link out of it), so a builtin run runs only
builtin bytes.

Studio keeps its own rule: switching a package on trusts its author tools.
"""

from __future__ import annotations

from typing import Any

from . import app_settings

#: The settings key the approvals are kept under, a list of :func:`approval` texts.
_SETTING = "package_trust"


def approval(kind: str, package_id: str, version: str, fingerprint: str) -> str:
    """What a yes is kept as: ``kind:id@version:fingerprint``."""
    return f"{kind}:{package_id}@{version}:{fingerprint}"


def approved(key: str) -> bool:
    """Whether the user said yes to the approval *key* on this PC."""
    return key in (app_settings.strings(_SETTING) or [])


#: The origin of the app's own packages: never asked about.
BUILTIN = "builtin"


def must_ask(origin: str, key: str) -> bool:
    """Whether the program of a package found at *origin* (where discovery found it), as
    fingerprinted in *key*, needs the user's yes before it runs."""
    return origin != BUILTIN and not approved(key)


def approve(key: str) -> None:
    """Keep the user's yes to *key* on this PC."""

    def add(data: dict[str, Any]) -> Any:
        kept = data.get(_SETTING)
        if not isinstance(kept, list):
            kept = data[_SETTING] = []
        if key in kept:
            return False
        kept.append(key)

    app_settings.queue_update(add)
