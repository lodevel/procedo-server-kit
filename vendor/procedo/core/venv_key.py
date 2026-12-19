"""What a bundle's environment is CALLED: the key, and what it costs to ask.

An environment holds exactly what its bundle installs, so two bundles with the same
content need the same environment and any difference in that content needs another
one. This module is the whole of that judgement — :mod:`venv_pool` owns the folders,
the build protocol and the limit, and never decides what anything is called.

**The key** is a sha256 over the interpreter that will create the venv
(:func:`bundle_python`: implementation, ``major.minor`` and platform), the bundle's id
and version, every wheel's *name and sha256*, and the bytes of ``requirements.txt``. A bundle rebuilt under the same
version has other wheel bytes and is therefore another environment — the trap an
``id@version`` install record fell into, silently, for as long as it existed.

**Asking must be cheap.** Hashing every wheel on every project open, over a share,
is not affordable, so the answer is cached MACHINE-LOCALLY — never beside the bundle,
which may itself be on a share or a synced folder — against a stat fingerprint of the
same files, and the per-project answer is memoized against a smaller one. A share
that has gone away serves the memo rather than answering "no environment" for an
interpreter sitting on the local disk.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, Any

from . import atomic_write, project_local_state
from .bundle_platform import platform_tag
from .paths import plain_file, sha256_file

if TYPE_CHECKING:
    from .file_cache import FileCache

logger = logging.getLogger(__name__)

#: Bundle dir -> key, against a stat fingerprint. Machine-local, beside the pool.
_KEY_CACHE_NAME = "key_cache.json"

#: Why a project can have no environment of its own, in the words a user reads.
NO_BUNDLE = (
    "This project has no bundle at <project>/bundle/ (or it carries no "
    "wheels/requirements.txt, or its requirements.txt names a wheel it does not hold). "
    "A Python environment is built from a bundle's wheels, "
    "so there is nothing to build one from. Add one with Packages › Library… › Import into "
    "this project."
)


def builder_tag() -> str:
    """The current app/build interpreter's tag, recorded by the Bundle Generator."""
    impl = "cp" if sys.implementation.name == "cpython" else sys.implementation.name
    return f"{impl}{sys.version_info[0]}{sys.version_info[1]}-{platform_tag()}"


def wheels_dir(bundle_dir: Path) -> Path:
    return bundle_dir / "wheels"


def requirements_file(bundle_dir: Path) -> Path:
    return wheels_dir(bundle_dir) / "requirements.txt"


def read_bundle_manifest(bundle_dir: Path, files: FileCache | None = None) -> dict | None:
    """The bundle's manifest, or ``None`` when it is absent or not an object.

    Read here rather than through ``bundle_registry``: the key must exist for any
    bundle pip can be pointed at, and loading a Bundle also parses ``defaults.json``,
    which has nothing to do with what lands in site-packages. *files*: the caller's
    reading (the key's read of it, :func:`venv_key`, is the same), else read from disk.
    """
    if files is not None:
        data = files.get_or_compute(_MANIFEST, bundle_dir / "bundle.json", _read_manifest)[1]
        return data if isinstance(data, dict) else None
    try:
        data = json.loads((bundle_dir / "bundle.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


#: What a reading's cache keeps of a ``bundle.json`` (:func:`_read_manifest`).
_MANIFEST = "bundle manifest"


def read_bundle_manifest_as_read(bundle_dir: Path, files: FileCache) -> tuple[tuple | None, Any]:
    """The bundle's ``bundle.json`` through *files*: its file identity and its JSON as
    :func:`_read_manifest` gives them (``(None, None)``: no file, or not readable)."""
    return files.get_or_compute(_MANIFEST, bundle_dir / "bundle.json", _read_manifest)


def _read_manifest(path: Path) -> tuple[tuple | None, Any]:
    """A ``bundle.json``'s file identity (``os.fstat``'s inode, ctime, size and mtime, of the
    file read) and its JSON; ``(None, None)`` when it cannot be read or is no JSON."""
    try:
        with path.open(encoding="utf-8") as manifest:
            st = os.fstat(manifest.fileno())
            return (st.st_ino, st.st_ctime_ns, st.st_size, st.st_mtime_ns), json.load(manifest)
    except (OSError, ValueError):
        return None, None


def bundle_ref(bundle_dir: Path) -> tuple[str, str]:
    """``(id, version)`` as the bundle declares them — ``("", "")`` when it does not."""
    return _declared_ref(read_bundle_manifest(bundle_dir) or {})


#: Key -> the ``(id, version)`` of the manifest it was made from (:func:`venv_key`): a key is
#: a hash of them, so they are its for good.
_REFS: dict[str, tuple[str, str]] = {}


def known_ref(key: str) -> tuple[str, str] | None:
    """The ``(id, version)`` the bundle declared when *key* was made in this process (None:
    not made here), read with it: never read again."""
    return _REFS.get(key)


def _declared_ref(manifest: dict) -> tuple[str, str]:
    ref = (manifest.get("id"), manifest.get("version"))
    return (ref[0] if isinstance(ref[0], str) else "", ref[1] if isinstance(ref[1], str) else "")


def bundle_python(bundle_dir: Path) -> str:
    """The interpreter tag the bundle was built for, or ``""`` when it names none.

    Every bundle built now records it (its pins were resolved for that Python);
    only a bundle built before pinning names none.
    """
    return declared_python(read_bundle_manifest(bundle_dir) or {})


def declared_python(manifest: dict) -> str:
    tag = manifest.get("python")
    return tag if isinstance(tag, str) else ""


def _wheel_names(bundle_dir: Path, files: FileCache | None = None) -> list[str]:
    contents = _requirements(bundle_dir, files)[1]
    return _listed_wheels(contents) if contents is not None else []


#: What a reading's cache keeps of a ``requirements.txt`` (:func:`_read_requirements`).
_REQUIREMENTS = "bundle requirements"


def _requirements(bundle_dir: Path, files: FileCache | None) -> tuple[tuple | None, bytes | None]:
    """The bundle's ``requirements.txt`` (:func:`_read_requirements`), through *files* when
    given (a caller asking twice reads it once)."""
    path = requirements_file(bundle_dir)
    if files is None:
        return _read_requirements(path)
    return files.get_or_compute(_REQUIREMENTS, path, _read_requirements)


def requirements_as_read(bundle_dir: Path, files: FileCache) -> tuple[tuple, bytes] | None:
    """The bundle's ``requirements.txt`` as *files* holds it — its (size, mtime_ns) and bytes —
    when a reader took it through *files* already (a run's environment lookup); None otherwise:
    never read here."""
    held = files.get((_REQUIREMENTS, requirements_file(bundle_dir)))
    return held if held is not None and held[1] is not None else None


def _read_requirements(path: Path) -> tuple[tuple | None, bytes | None]:
    """A ``requirements.txt``'s size and mtime (of the file read) and its bytes; ``(None,
    None)`` when it cannot be read."""
    try:
        with path.open("rb") as requirements:
            st = os.fstat(requirements.fileno())
            return (st.st_size, st.st_mtime_ns), requirements.read()
    except OSError:
        return None, None


def _listed_wheels(contents: bytes) -> list[str]:
    return sorted(
        name
        for name in map(str.strip, contents.decode("utf-8").splitlines())
        if name.endswith(".whl")
    )


def wheel_files(bundle_dir: Path) -> list[Path]:
    """The bundle's own wheels: the ``.whl`` lines of its requirements.txt. A wheel file
    it does not name (left by copying a newer project over an older one) is not the
    bundle's, and is never hashed or installed. A named wheel may be missing; callers
    that need it present check."""
    return sorted(wheels_dir(bundle_dir) / name for name in _wheel_names(bundle_dir))


def _relative_wheel(name: str) -> bool:
    """Only paths relative to wheels/ can keep working when a copy takes its final name."""
    relative = PureWindowsPath(name)
    return not relative.anchor and ".." not in relative.parts


def missing_wheels(bundle_dir: Path, files: FileCache | None = None) -> list[str]:
    """The wheel files the bundle's requirements.txt names and it does not hold (*files*: as
    :func:`read_bundle_manifest`)."""
    return [
        name
        for name in _wheel_names(bundle_dir, files)
        if not _relative_wheel(name)
        or plain_file(bundle_dir, f"wheels/{Path(name).as_posix()}") is None
    ]


def fingerprint(bundle_dir: Path) -> tuple | None:
    """A signature of the files the key is computed from, or None for an incomplete bundle."""
    inputs = _bundle_inputs(bundle_dir)
    return inputs[0] if inputs is not None else None


def _bundle_inputs(
    bundle_dir: Path, files: FileCache | None = None
) -> tuple[tuple, dict, bytes, list[Path]] | None:
    """Read the manifest and requirements once for both the fingerprint and the key
    (*files*: as :func:`read_bundle_manifest`)."""
    path = bundle_dir / "bundle.json"
    if files is not None:
        identity, declared = files.get_or_compute(_MANIFEST, path, _read_manifest)
    else:
        identity, declared = _read_manifest(path)
    if identity is None:
        return None
    req_stat, contents = _requirements(bundle_dir, files)
    if req_stat is None:
        return None
    if not isinstance(declared, dict):
        return None
    names = _listed_wheels(contents)
    if not all(_relative_wheel(name) for name in names):
        return None
    wheel_paths = [wheels_dir(bundle_dir) / name for name in names]
    wheels = []
    for wheel in wheel_paths:
        try:
            st = wheel.stat()
        except OSError:
            return None
        wheels.append((wheel.name, st.st_size, st.st_mtime_ns))
    signature = (
        declared.get("python") if isinstance(declared.get("python"), str) else "",
        identity,
        req_stat,
        tuple(wheels),
    )
    return signature, declared, contents, wheel_paths


def _compute_key(tag: str, manifest: dict, requirements: bytes, wheels: list[Path]) -> str:
    """Hash the interpreter, the bundle ref, every wheel's bytes and requirements.txt."""
    bundle_id, version = _declared_ref(manifest)
    lines = [
        "venv-key-v1",
        f"python={tag}",
        f"bundle={bundle_id}@{version}",
    ]
    for wheel in wheels:
        lines.append(f"wheel={wheel.name}={sha256_file(wheel)}")
    lines.append(f"requirements={hashlib.sha256(requirements).hexdigest()}")
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


#: The key cache as this process last read or wrote it: ``{bundle realpath: [fp, key]}``.
_KEY_CACHE: dict[str, tuple[list, str]] | None = None


def _cache_root() -> Path:
    """Where the cache file sits: beside the environments it names, asked for from the
    one module allowed to compose anything under the app-data root."""
    return project_local_state.venvs_root()


def _key_cache_path() -> Path:
    return _cache_root() / _KEY_CACHE_NAME


def _load_key_cache() -> dict[str, tuple[list, str]]:
    global _KEY_CACHE
    if _KEY_CACHE is not None:
        return _KEY_CACHE
    cache: dict[str, tuple[list, str]] = {}
    try:
        data = json.loads(_key_cache_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if isinstance(data, dict):
        for where, entry in data.items():
            if isinstance(entry, list) and len(entry) == 2 and isinstance(entry[1], str):
                cache[where] = (entry[0], entry[1])
    _KEY_CACHE = cache
    return cache


def _save_key_cache(cache: dict[str, tuple[list, str]]) -> None:
    try:
        _cache_root().mkdir(parents=True, exist_ok=True)
        atomic_write.write_json(_key_cache_path(), {k: [v[0], v[1]] for k, v in cache.items()})
    except OSError:
        logger.debug("Could not write the venv key cache", exc_info=True)


def venv_key(
    bundle_dir: Path | str, *, cache_as: Path | None = None, files: FileCache | None = None
) -> str | None:
    """This bundle's environment key, or ``None`` when it is not an installable bundle.

    Answered from the machine-local cache whenever the stat fingerprint is unchanged,
    so opening a project costs a handful of stats rather than a sha256 of every wheel
    on a share. A staged replacement uses its final path as its cache slot. The
    manifest's file identity distinguishes the two copies even when copytree has
    preserved all their sizes and mtimes, and follows the staged copy's rename. *files*: as
    :func:`read_bundle_manifest`.
    """
    bundle_dir = Path(bundle_dir)
    inputs = _bundle_inputs(bundle_dir, files)
    if inputs is None:
        return None
    fp, manifest, requirements, wheels = inputs
    where = os.path.normcase(os.path.realpath(cache_as or bundle_dir))
    cache = _load_key_cache()
    cached = cache.get(where)
    # JSON has no tuples: the cached fingerprint comes back as nested lists.
    if cached is not None and json.loads(json.dumps(fp)) == cached[0]:
        key = cached[1]
    else:
        key = _compute_key(fp[0], manifest, requirements, wheels)
        cache[where] = (json.loads(json.dumps(fp)), key)
        _save_key_cache(cache)
    _REFS[key] = _declared_ref(manifest)
    return key


def forget_key_cache() -> None:
    """Drop this process's copy of the key cache. For tests that move the pool root."""
    global _KEY_CACHE
    _KEY_CACHE = None


# --------------------------------------------------------------------------- #
# Project -> key -> folder                                                    #
# --------------------------------------------------------------------------- #


def project_bundle_dir(project_path: Path | str) -> Path:
    """``<project>/bundle/`` — the one thing a project's environment depends on."""
    return Path(project_path) / "bundle"


#: Per-project memo: project root -> (cheap fingerprint, key). The share is read to
#: resolve a venv that sits on the LOCAL disk, and ``project_identity`` already taught
#: this codebase what a dropped SMB packet does to a lookup that re-reads it.
_KEYS: dict[str, tuple[tuple, str]] = {}


def _cheap_fingerprint(bundle_dir: Path) -> tuple:
    """Three stats that move whenever what the key is made of CHANGES. Raises on an
    unreachable share.

    The manifest's file identity catches a whole-bundle swap (``import_bundle_to_project``
    renames a staged copy into place: another file); the bundle directory's own mtime is not
    asked, as a file added beside the wheels (rules, ``defaults.json``) moves it and the key
    not. Neither catches a sync pull, which replaces individual wheels *inside*
    ``bundle/wheels/`` and leaves ``bundle/`` untouched — measured: the bench then ran a
    whole session in the environment built from the wheels the pull had just replaced. The wheels directory's mtime moves
    whenever a file in it is created, renamed or removed (the pull writes ``.part``
    and renames), and ``requirements.txt`` moves when what to install changes.
    """
    manifest_stat = (bundle_dir / "bundle.json").stat()
    wheels_stat = wheels_dir(bundle_dir).stat()
    requirements_stat = requirements_file(bundle_dir).stat()
    return (
        manifest_stat.st_ino,
        manifest_stat.st_ctime_ns,
        manifest_stat.st_size,
        manifest_stat.st_mtime_ns,
        wheels_stat.st_mtime_ns,
        requirements_stat.st_size,
        requirements_stat.st_mtime_ns,
    )


def key_for_project(project_path: Path | str, files: FileCache | None = None) -> str | None:
    """The environment key for this project's bundle, memoized for the process.

    The memo is checked against a two-stat fingerprint, so a bundle imported into the
    open project is followed without anyone having to remember to invalidate — and a
    share that has gone away serves the memo rather than answering "no venv" for an
    interpreter sitting on the local disk. *files*: as :func:`read_bundle_manifest`.
    """
    where, fp, remembered = _memo(project_path)
    if remembered is not None:
        return remembered
    if fp is None:
        return None
    bundle_dir = project_bundle_dir(project_path)
    if files is not None and _read_identities(bundle_dir, files) != (fp[:4], fp[5:]):
        files = None  # the bundle changed since the reading took its files: read them now
    key = venv_key(bundle_dir, files=files)
    if key is not None:
        _KEYS[where] = (fp, key)
    return key


def _read_identities(bundle_dir: Path, files: FileCache) -> tuple:
    """The identities of the ``bundle.json`` and ``requirements.txt`` *files* holds
    (:func:`_read_manifest`, :func:`_read_requirements`), as :func:`_cheap_fingerprint` stats
    them."""
    manifest = files.get_or_compute(_MANIFEST, bundle_dir / "bundle.json", _read_manifest)[0]
    return manifest, _requirements(bundle_dir, files)[0]


def asks_the_bundle(project_path: Path | str) -> bool:
    """Whether :func:`key_for_project` would ask :func:`venv_key`, which hashes every wheel of
    a bundle it has not seen (one that another PC just swapped in, over a share: seconds):
    the bundle answers and the memo no longer holds. False for a project with no bundle, a
    share that does not answer, and an unchanged bundle — each answered by a few stats."""
    _where, fp, remembered = _memo(project_path)
    return fp is not None and remembered is None


def _memo(project_path: Path | str) -> tuple[str, tuple | None, str | None]:
    """(memo key, the bundle's cheap fingerprint — None when it does not answer, the memoized
    environment key when it still holds — also for a bundle that does not answer)."""
    where = os.path.normcase(os.path.abspath(Path(project_path)))
    remembered = _KEYS.get(where)
    try:
        fp = _cheap_fingerprint(project_bundle_dir(project_path))
    except OSError:
        return where, None, remembered[1] if remembered is not None else None
    held = remembered is not None and remembered[0] == fp
    return where, fp, remembered[1] if held else None


def forget_resolved(project_path: Path | str | None = None) -> None:
    """Forget the memoized key for *project_path* (all of them when ``None``).

    Called by every path that replaces a project's bundle: the fingerprint catches a
    swap on its own, but a bundle rebuilt in place under the same name and second is
    exactly the case a stat cannot see.
    """
    if project_path is None:
        _KEYS.clear()
        return
    _KEYS.pop(os.path.normcase(os.path.abspath(Path(project_path))), None)
