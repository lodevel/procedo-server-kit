"""A project's own bundle: where it lives (``<project>/bundle/``), how to read it, and how to copy a
library bundle into it and make sure this machine has the venv it asks for."""

from __future__ import annotations

import logging
import os
import stat
import uuid
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import bundle_registry, paths, project_intents, venv_key
from .project_never_travels import exclusion

if TYPE_CHECKING:
    from .file_cache import FileCache

log = logging.getLogger(__name__)

#: A project runs only in its bundle's environment: without ``bundle/`` it is refused (Run,
#: the setup at open, the runner itself), never run with the app's own Python.
BUNDLE_MISSING = (
    "This project's bundle/ folder is missing: restore it, or apply the project's template again."
)


#: A project's bundle not read yet (a callee's default): the callee reads it. A caller that read
#: it already (one action, several readers) hands it on instead, None for no bundle.
UNREAD = object()


def project_bundle_path(project_path: Path) -> Path:
    """The bundle directory inside a project: ``<project>/bundle/``. The build output lives in
    the repo-local bundle store (:func:`bundle_registry.bundle_store_path`) and is copied here
    by :func:`import_bundle_to_project`."""
    return project_path / "bundle"


def defaults_path(project_path: Path) -> Path:
    """Where a project's bundle keeps its ``defaults.json``."""
    return project_bundle_path(project_path) / "defaults.json"


def read_active_bundle(
    project_path: Path, files: FileCache | None = None
) -> bundle_registry.Bundle | None:
    """The project's bundle at ``<project>/bundle/``, or None when absent or malformed.
    Bundles are per-project: there is no library fallback. *files*: as
    ``bundle_registry.load_bundle``."""
    return read_bundle_at(project_bundle_path(project_path), files)


def read_bundle_at(root: Path, files: FileCache | None = None) -> bundle_registry.Bundle | None:
    """The bundle in folder *root* (a project's ``bundle/``), or None when absent or malformed:
    a folder that is not there has none of its files (``bundle_registry.load_bundle`` looks for
    them), so the folder itself is never asked first — on a share each ask is a round trip, and
    a caller that checked it already asked it once. *files*: as ``bundle_registry.load_bundle``."""
    return bundle_registry.load_bundle(root, files)


@dataclass(frozen=True)
class BundleUsed:
    """The bundle a run runs on, read once: its ref and its ``python_packages``."""

    ref: dict | None  # {"id", "version"} (+ "modified", :func:`signed`), or None with no bundle
    python_packages: tuple = ()  # bundle.json's entries as they are


def bundle_used(bundle_dir: Path) -> BundleUsed:
    """The bundle in *bundle_dir* (a project's ``bundle/``) as it is now. An unreadable folder
    raises OSError."""
    return used_of(read_bundle_at(Path(bundle_dir)))


def used_of(bundle: Any) -> BundleUsed:
    """*bundle* (``bundle_registry.Bundle``, as read; None: no bundle) as a run records it."""
    if bundle is None:
        return BundleUsed(None)
    packages = bundle.manifest.get("python_packages")
    return BundleUsed(
        {"id": bundle.id, "version": bundle.version},
        tuple(packages) if isinstance(packages, list) else (),
    )


def active_rules_dir(project_path: Path, bundle: Any = UNREAD) -> Path | None:
    """The rules folder of the project's active bundle, or None when the project
    has no loadable bundle or its bundle has no ``rules/``. Studio's rules for
    every project it opens. *bundle*: the project's bundle when the caller read it already."""
    if bundle is UNREAD:
        bundle = read_active_bundle(project_path)
    return bundle.rules_dir if bundle is not None and bundle.rules_dir.is_dir() else None


def travels(rel: str) -> bool:
    """Whether a file of a project's bundle (*rel*: its POSIX path in ``bundle/``) is part of
    it: ``__pycache__`` and the like never travel with a project, nor count in its signature."""
    return not exclusion(f"bundle/{rel}")


def travelling(root: Path) -> list[tuple[str, Path]]:
    """The files of the bundle folder *root* that travel with a project, as (POSIX path in it,
    path), never through a link — what a sync's scan of the project counts of it."""
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath).relative_to(root).as_posix()
        prefix = "" if here == "." else f"{here}/"
        dirnames[:] = [
            d for d in dirnames if travels(f"{prefix}{d}") and not paths.is_link(Path(dirpath, d))
        ]
        found += [
            (f"{prefix}{name}", Path(dirpath, name))
            for name in filenames
            if travels(f"{prefix}{name}") and not paths.is_link(Path(dirpath, name))
        ]
    return found


def _directory_id(path: Path) -> tuple[int, int] | None:
    """The actual directory at this name, refusing a file, link or Windows junction."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode) or paths.is_link_stat(info):
        raise OSError(f"Cannot replace the bundle because {path} is not a plain directory.")
    return info.st_dev, info.st_ino


class _BundleStage:
    """The project, active bundle and exclusive sibling directory selected for this copy."""

    def __init__(self, target: Path):
        self.target = target
        target.parent.mkdir(parents=True, exist_ok=True)
        self.project_root = target.parent.resolve(strict=True)
        self.project_id = _directory_id(self.project_root)
        self.previous = _directory_id(target)
        self.staging = target.parent / f".bundle-{uuid.uuid4().hex}.copying"
        self.staging.mkdir()
        self.created = _directory_id(self.staging)

    def owns_staging(self) -> bool:
        try:
            return (
                self.target.parent.resolve(strict=True) == self.project_root
                and _directory_id(self.project_root) == self.project_id
                and self.created is not None
                and _directory_id(self.staging) == self.created
            )
        except (OSError, RuntimeError):
            return False

    def check(self) -> None:
        if not self.owns_staging() or _directory_id(self.target) != self.previous:
            raise OSError("The project or its bundle folders changed during import. Try again.")


def import_bundle_to_project(
    project_path: Path,
    source: bundle_registry.Bundle,
) -> bundle_registry.Bundle:
    """Prepare a copy of the library bundle and its environment, then activate it
    with an atomic swap. Return the validated bundle at its new project path.

    Staging dir is created as a sibling of the target so the final
    rename is on the same filesystem (atomicity guarantee from
    :func:`paths.swap_into_place`). On any failure, partial staging is
    cleaned up and the previous bundle (if any) is restored.

    The files of the bundle in place that the new one does not have are noted as the
    app's own removal first (:func:`_note_leaving`): on a working copy of a share, the
    next sync removes them there too, with no question.

    Resolving the venv is integral to import: a project with copied
    bundle files and no environment holding their wheels is broken and
    silent about it. The environment is keyed by bundle content, so this
    is free when another project on this machine already uses the same
    bundle. Raises :class:`bundle_installer.InstallError` if the build
    fails.
    """
    import shutil

    from . import bundle_installer, pack_extractors, project_local_state

    target = project_bundle_path(project_path)
    stage = _BundleStage(target)
    leaving: dict[str, tuple[project_intents.Intent | None, project_intents.Intent]] = {}
    activated: bundle_registry.Bundle

    def prepare(staged: Path) -> None:
        nonlocal activated, leaving
        stage.check()
        shutil.copytree(source.root, staged, dirs_exist_ok=True)
        stage.check()
        candidate = bundle_registry.load_bundle(staged)
        if candidate is None:
            raise RuntimeError(f"Could not load bundle.json or defaults.json from {source.root}.")
        missing = venv_key.missing_wheels(staged)
        if missing:
            raise RuntimeError(
                "Bundle integrity: requirements.txt lists wheel(s) missing "
                f"from the bundle: {', '.join(missing)}. Rebuild the bundle "
                "(the build now verifies this) before importing."
            )
        bundle_installer.install_bundle_into_project(project_path, candidate)
        stage.check()
        activated = replace(candidate, root=target)
        leaving = _note_leaving(project_path, target, staged)
        bundle_installer.end_bundle_session(project_path)
        stage.check()

    with bundle_installer.activating_bundle():
        try:
            paths.replace_with(target, stage.staging, prepare, owns_staging=stage.owns_staging)
        except BaseException:
            if leaving:
                with suppress(OSError, TimeoutError):
                    project_intents.rollback_removals(project_path, leaving)
            raise
        pack_extractors.invalidate_caches()
        project_local_state.forget_resolved(project_path)
    return activated


def _files(root: Path) -> dict[str, str]:
    """The files under *root* that travel with a project (:func:`travelling`), case folded ->
    as written, relative to *root* in POSIX form."""
    return {rel.casefold(): rel for rel, _path in travelling(root)}


def _note_leaving(
    project_path: Path, target: Path, new_root: Path
) -> dict[str, tuple[project_intents.Intent | None, project_intents.Intent]]:
    """Note, before the swap, the files of the bundle at *target* that the bundle at
    *new_root* does not have, as the app's own removal (``project_intents``): on a working copy
    of a share, the next sync then removes them there too instead of asking about files the
    user never touched. A project that is no such copy notes nothing; a note that cannot be
    written only means the sync asks, so it never fails the import. Returns what was noted."""
    old = _files(target) if target.is_dir() else {}
    new = _files(new_root)
    leaving = sorted(f"bundle/{rel}" for key, rel in old.items() if key not in new)
    if not leaving:
        return {}
    try:
        return project_intents.record_removals(project_path, leaving)
    except (OSError, TimeoutError):
        log.warning("could not note the bundle files the import removes; the sync will ask")
    return {}
