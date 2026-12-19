"""Bundle library reader (Phase 1).

A *bundle* is an immutable, pregenerated artifact built by
``external/rules_packager/tools/generate_all.py --bundle-out``. It
collapses today's per-project ``selected_packs`` + wheel-build + rule-
collection dance into a single resolvable id+version.

Layout on disk::

    <library>/<bundle_id>/<bundle_version>/
        bundle.json     # manifest (id, version, packs, sha256)
        defaults.json   # pre-merged parsers + extractors + workflows
        rules/          # collected .md docs + manifest.json
        wheels/         # built wheels + requirements.txt

Projects opt in by adding a ``bundle`` key to their ``config.json``::

    {"bundle": {"id": "baseline", "version": "1.0.0"}}

When the key is absent the GUI falls back to today's manifest-walk
through ``drivers_registry.json`` (Phase 1 keeps both paths working;
later phases delete the fallback).
"""

from __future__ import annotations

import errno
import json
import logging
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from . import app_home, app_settings, library_entry, paths, venv_key
from .file_cache import FileCache

logger = logging.getLogger(__name__)

# Required files at the bundle root. A directory missing any of these
# is not a bundle and is skipped silently by ``enumerate_bundles``.
_REQUIRED_FILES = ("bundle.json", "defaults.json")


class BundleCollisionError(FileExistsError):
    """Raised on import when an ``<id>@<version>`` is already
    installed AND the incoming bundle has a different content hash.

    Distinct from a plain ``FileExistsError`` (re-import of the SAME
    bundle, which is now silent) so callers can present a clearer
    message: the user has TWO bundles claiming the same name, and
    using ``overwrite=True`` would clobber the installed one.

    Subclasses ``FileExistsError`` so older callers that catch the
    parent class keep working unchanged.
    """


def bundle_store_path() -> Path:
    """Return the writable bundle store shared by the library and Build Bundle."""
    return app_home.library_root() / "bundle"


def shipped_bundle_path() -> Path | None:
    """The bundles delivered with this installed version."""
    return app_home.root() / "bundle" if app_home.is_installed() else None


def shipped_bundle_slot(bundle_id: str, bundle_version: str) -> Path | None:
    """An installed image slot, including one whose bundle files are unreadable."""
    root = shipped_bundle_path()
    if root is None or not is_safe_component(bundle_id) or not is_safe_component(bundle_version):
        return None
    slot = root / bundle_id / bundle_version
    return slot if slot.exists() else None


def app_wheelhouse() -> Path | None:
    """The packages the setup brought with this installed version (``None``: it brought none)."""
    wheelhouse = app_home.root() / "wheelhouse"
    return wheelhouse if app_home.is_installed() and wheelhouse.is_dir() else None


def shipped_bundle_wheelhouse(bundle_dir: Path) -> Path | None:
    """The offline dependencies for an exact copy of a shipped bundle."""
    shipped = shipped_bundle_slot(*venv_key.bundle_ref(bundle_dir))
    if shipped is None:
        return None
    wheelhouse = app_wheelhouse()
    if wheelhouse is None:
        return None
    key = venv_key.venv_key(shipped)
    return wheelhouse if key is not None and key == venv_key.venv_key(bundle_dir) else None


def writable_bundle_slot(library: Path, bundle_id: str, bundle_version: str) -> Path:
    check_safe_component(bundle_id, "id")
    check_safe_component(bundle_version, "version")
    target = library / bundle_id / bundle_version
    if app_home.is_installed() and library.resolve() == bundle_store_path().resolve():
        if shipped_bundle_slot(bundle_id, bundle_version) is not None:
            raise PermissionError(f"Bundle {bundle_id}@{bundle_version} ships with Procedo.")
    app_home.check_writable_location(target)
    return target


@dataclass(frozen=True)
class Bundle:
    """A resolved bundle on disk.

    Immutable from the GUI's perspective. Carry the parsed manifest
    + lazy paths so callers don't re-read the JSON. ``defaults`` is
    eagerly loaded since every extractor lookup needs it.
    """

    id: str
    version: str
    root: Path
    manifest: dict[str, Any]
    defaults: dict[str, Any]
    _defaults_bytes: bytes | None = field(default=None, repr=False, compare=False)
    #: Its two files' (size, mtime) as ``os.stat`` gives them, of the files its load read.
    _stamps: dict[str, tuple[int, float]] = field(default_factory=dict, repr=False, compare=False)
    #: The reading its load read through: what else it holds of the bundle.
    _reading: FileCache | None = field(default=None, repr=False, compare=False)

    @property
    def read_stamps(self) -> dict[str, tuple[int, float]]:
        """Its files' (size, mtime) as ``os.stat`` gives them, of the files read — its two
        files, and its ``requirements.txt`` when its reading holds that too: whether the bundle
        there is still the one loaded (``bundle_signature.matches``)."""
        held = self._requirements()
        return self._stamps if held is None else {**self._stamps, _REQUIREMENTS_PATH: held[0]}

    def _requirements(self) -> tuple[tuple[int, float], bytes] | None:
        """Its ``requirements.txt``'s stamp and bytes as its reading holds them (a run's
        environment lookup read it): None when nothing read it, never read here."""
        if self._reading is None:
            return None
        held = venv_key.requirements_as_read(self.root, self._reading)
        if held is None:
            return None
        (size, mtime_ns), data = held
        return (size, _stat_time(mtime_ns)), data

    @property
    def rules_dir(self) -> Path:
        return self.root / "rules"

    @property
    def bundle_sha256(self) -> str:
        v = self.manifest.get("bundle_sha256")
        return v if isinstance(v, str) else ""

    def same_as(self, other: Bundle | None) -> bool:
        """Whether *other* is this version with this content, by the hash its build wrote."""
        return other is not None and (self.id, self.version, self.bundle_sha256) == (
            other.id,
            other.version,
            other.bundle_sha256,
        )

    @property
    def packs(self) -> list[dict[str, Any]]:
        v = self.manifest.get("packs")
        return v if isinstance(v, list) else []

    @property
    def packages(self) -> list[dict[str, Any]]:
        """The packages the bundle was built from (``[]`` when it records none)."""
        v = self.manifest.get("packages")
        return v if isinstance(v, list) else []

    @property
    def built_from(self) -> str:
        """The packages as one line: ``Procedo, labscpi 2.2.0 (3f2a9c1)`` (name, version
        when set, commit when set); ``""`` when none are recorded."""
        parts = []
        for p in self.packages:
            if not isinstance(p, dict):
                continue
            text = " ".join(str(x) for x in (p.get("name") or p.get("id"), p.get("version")) if x)
            if p.get("commit"):
                text += f" ({p['commit']})"
            if text:
                parts.append(text)
        return ", ".join(parts)

    def verify_integrity(self) -> bool:
        """Recompute the bundle's sha256 and compare to the stored
        value. Returns False when the manifest carries no sha or any
        tracked file has changed since build. Skipped during cheap
        enumeration; UI calls this before installing into a venv."""
        if not self.bundle_sha256:
            return False
        return self.signs(library_entry.file_digests(self.root, library_entry.BUNDLE))

    def signs(self, files: Mapping[str, tuple[str, int]]) -> bool:
        """Whether its signature names the folder whose ``library_entry.file_digests`` are
        *files*; never without a signature."""
        digest = library_entry.digest_of(files, library_entry.BUNDLE)[0]
        return bool(self.bundle_sha256) and digest == self.bundle_sha256

    def loaded_files(self) -> dict[str, bytes]:
        """The files read, by path in the bundle (``defaults.json``, and its requirements when its
        reading holds them): a hash of the bundle's files takes their bytes instead of reading
        them again."""
        files = {} if self._defaults_bytes is None else {"defaults.json": self._defaults_bytes}
        if (held := self._requirements()) is not None:
            files[_REQUIREMENTS_PATH] = held[1]
        return files


#: A bundle's requirements, by path in it.
_REQUIREMENTS_PATH = venv_key.requirements_file(Path()).as_posix()


def _stat_time(mtime_ns: int) -> float:
    """*mtime_ns* as ``os.stat``'s ``st_mtime`` gives it."""
    seconds, nanoseconds = divmod(mtime_ns, 1_000_000_000)
    return seconds + nanoseconds * 1e-9


def _compute_bundle_sha256(
    bundle_root: Path,
    keep: Callable[[str], bool] | None = None,
    manifest: Any = None,
    *,
    loaded: dict[str, bytes] | None = None,
) -> str:
    """The bundle's content hash — ``library_entry``'s tree digest: its files and its
    ``bundle.json``'s values but ``bundle_sha256``, ``content_bytes`` and ``created_at``
    (*manifest*: that ``bundle.json``, parsed, when it is not written yet). The builder signs
    with its own twin of the rule (``generate_all._compute_bundle_sha256``);
    ``tests/test_bundle_signature_agreement.py`` holds the two to one answer."""
    return library_entry.content_sha256(
        library_entry.BUNDLE, bundle_root, keep, manifest, loaded=loaded
    )


def _safe_read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        logger.debug("No %s", path)
        return None
    except (OSError, ValueError) as exc:
        logger.warning("Could not read %s: %s", path, exc)
        return None


def read_defaults(path: Path | None, files: FileCache | None = None) -> dict[str, Any] | None:
    """The bundle ``defaults.json`` at ``path`` (the one reader of it), or None when
    there is no path or file, it cannot be read, or it is not a JSON object. *files*: the
    caller's cache (read once, kept), else read from disk."""
    if path is None:
        return None
    data = (
        _safe_read_json(path)
        if files is None
        else files.get_or_compute(_DEFAULTS, path, _read_defaults_file)[1]
    )
    return data if isinstance(data, dict) else None


#: What a reading's cache keeps of a bundle's ``defaults.json`` (:func:`_read_defaults_file`).
_DEFAULTS = "bundle defaults"


def _read_defaults_file(path: Path) -> tuple[bytes | None, Any, tuple[int, float] | None]:
    """A ``defaults.json``'s bytes, its JSON and its (size, mtime) of the file read
    (``(None, None, None)`` when it cannot be read, its JSON None when it is no JSON): what
    :func:`load_bundle` keeps of it and :func:`read_defaults` gives, one read for both."""
    try:
        with path.open("rb") as file:
            info = os.fstat(file.fileno())
            data = file.read()
    except OSError as exc:
        if not isinstance(exc, FileNotFoundError):
            logger.warning("Could not read %s: %s", path, exc)
        return None, None, None
    stamp = (info.st_size, info.st_mtime)
    try:
        return data, json.loads(data.decode("utf-8")), stamp
    except ValueError as exc:
        logger.warning("Could not read %s: %s", path, exc)
        return data, None, stamp


def device_settings(defaults_file: Path | None, files: FileCache | None = None) -> dict[str, list]:
    """The settings each equipment type's pack declares for its devices ``{etype: [{name, type,
    label, keep, default, …}]}`` in the bundle at ``defaults_file`` (``pack_dispatch.
    device_settings``, from the ``devices`` declarations of the packs' rules_index.json): each a
    ``<EID>_<NAME>`` constant of a generated test.py. Empty when there is no bundle. *files*: as
    :func:`read_defaults`."""
    return _dispatch_map(defaults_file, "device_settings", files)


def device_connections(defaults_file: Path | None) -> dict[str, dict]:
    """The ``connection`` line each equipment type's pack declares for its devices ``{etype:
    {"type": "visa", "address": "$visa"}}`` in the bundle at ``defaults_file`` (``pack_dispatch.
    device_connections``): which of its settings is its address. A type with none (manual only)
    is absent; empty when there is no bundle."""
    return _dispatch_map(defaults_file, "device_connections")


def constant_names(fields: list, eid: str) -> list[str]:
    """The generated-code constant names of one equipment instance from one type's settings
    *fields* (a :func:`device_settings` list), e.g. ``["PSU1_VISA", "PSU1_TIMEOUT_MS", ...]``:
    ``<sanitized-upper eid>_<NAME.upper()>`` per setting, in that order."""
    prefix = re.sub(r"\W", "_", str(eid)).upper()
    return [
        f"{prefix}_{f['name'].upper()}"
        for f in fields
        if isinstance(f, dict) and isinstance(f.get("name"), str)
    ]


def op_namespace(
    etype: str, subtype: str, defaults_file: Path | None, *, dispatch: dict | None = None
) -> str | None:
    """The pack op namespace that serves a DECLARED equipment type and subtype in the bundle
    at ``defaults_file`` (``""`` is a single-variant type's subtype): its
    ``pack_dispatch.equipment_dispatch``, the map the engine's registry loads and resolves
    with ``get_namespace``. A pack's lifecycle (connect factory, cleanup) is keyed by it,
    and it need not be the type. None when no pack in the bundle claims the pair. *dispatch*:
    :func:`equipment_dispatch` read already (several devices resolved: the file read once)."""
    by_type = equipment_dispatch(defaults_file) if dispatch is None else dispatch
    subtypes = by_type.get(etype)
    namespace = subtypes.get(subtype) if isinstance(subtypes, dict) else None
    return namespace if isinstance(namespace, str) and namespace else None


def equipment_dispatch(defaults_file: Path | None) -> dict:
    """The bundle's ``{etype: {subtype: op namespace}}`` (``pack_dispatch.equipment_dispatch``),
    as :func:`op_namespace` reads it; empty when the bundle declares none."""
    return _dispatch_map(defaults_file, "equipment_dispatch")


def htf_plugs(defaults_file: Path | None) -> dict[str, dict]:
    """The OpenHTF plug a code test imports for each equipment type, ``{etype: {"module",
    "plug"}}`` (``{"psu": {"module": "labscpi_pack.htf", "plug": "Psu"}}``), as the bundle at
    ``defaults_file`` declares them (``pack_dispatch.htf_plugs``, from the packs'
    rules_index.json), in its packs' order. Empty when it declares none."""
    return _dispatch_map(defaults_file, "htf_plugs")


def _dispatch_map(defaults_file: Path | None, key: str, files: FileCache | None = None) -> dict:
    """The map *key* of the bundle's ``pack_dispatch`` (``device_settings``, ``htf_plugs``); empty
    when the bundle declares none. *files*: as :func:`read_defaults`."""
    dispatch = (read_defaults(defaults_file, files) or {}).get("pack_dispatch")
    found = dispatch.get(key) if isinstance(dispatch, dict) else None
    return found if isinstance(found, dict) else {}


def load_bundle(bundle_root: Path, files: FileCache | None = None) -> Bundle | None:
    """Load a single bundle dir into a Bundle, or None when malformed.

    Strict on required files (bundle.json + defaults.json) because a
    half-built directory shouldn't be silently usable. Returns None
    rather than raising so ``enumerate_bundles`` can skip-and-log
    instead of crashing the dialog. *files*: the caller's reading, its two files read through
    it (``venv_key.read_bundle_manifest``, :func:`read_defaults`: their other readers then read
    neither again), else a reading of its own.
    """
    files = FileCache() if files is None else files
    identity, manifest = venv_key.read_bundle_manifest_as_read(bundle_root, files)
    path = bundle_root / "defaults.json"
    defaults_bytes, defaults, defaults_stamp = files.get_or_compute(
        _DEFAULTS, path, _read_defaults_file
    )
    if not isinstance(manifest, dict) or not isinstance(defaults, dict):
        logger.info("Skipping bundle dir %s — no readable %s", bundle_root, _REQUIRED_FILES)
        return None
    read_stamps = {
        "bundle.json": (identity[2], _stat_time(identity[3])),
        "defaults.json": defaults_stamp,
    }
    bid = manifest.get("id")
    bver = manifest.get("version")
    if not isinstance(bid, str) or not isinstance(bver, str):
        logger.info("Skipping bundle %s — manifest missing id/version", bundle_root)
        return None
    return Bundle(
        id=bid,
        version=bver,
        root=bundle_root,
        manifest=manifest,
        defaults=defaults,
        _defaults_bytes=defaults_bytes,
        _stamps=read_stamps,
        _reading=files,
    )


def enumerate_bundles(library_path: Path | None = None) -> list[Bundle]:
    """Enumerate every bundle in the library.

    Layout assumption: ``<library>/<id>/<version>/``. Anything that
    doesn't look like a bundle dir is skipped (so the user can drop
    other folders in the library without breaking discovery).

    Order: by ``(id, version)`` ascending. The new-project dialog
    typically picks the newest by version per id.
    """
    if library_path is not None:
        return _enumerate_store(library_path)
    user = _enumerate_store(bundle_store_path())
    shipped = shipped_bundle_path()
    if shipped is None:
        return user
    bundles = {
        (os.path.normcase(b.id), os.path.normcase(b.version)): b
        for b in [*user, *_enumerate_store(shipped)]
    }
    return sorted(bundles.values(), key=lambda b: (b.id, library_entry.version_key(b.version)))


def _enumerate_store(library_path: Path) -> list[Bundle]:
    if not library_path.is_dir():
        return []
    out: list[Bundle] = []
    for id_dir in sorted(library_path.iterdir()):
        if not id_dir.is_dir():
            continue
        # Skip the import pipeline's internal staging / backup dirs.
        # A crash mid-import of a wrapped zip can leave .staging-<uuid>/
        # holding a real bundle layout; without this filter that
        # orphan shows up as a ghost row.
        if id_dir.name.startswith("."):
            continue
        for ver_dir in sorted(id_dir.iterdir(), key=lambda p: library_entry.version_key(p.name)):
            # A swap backup (``.<version>.old-<uuid>``) holds a whole bundle too.
            if not ver_dir.is_dir() or ver_dir.name.startswith("."):
                continue
            b = load_bundle(ver_dir)
            if b is not None:
                out.append(b)
    return out


def latest_bundle(bundles: list[Bundle]) -> Bundle | None:
    """The newest bundle by version (semver-aware), tie-broken by id — the
    default selection for any bundle picker. ``None`` for an empty list."""
    if not bundles:
        return None
    return max(bundles, key=lambda b: (library_entry.version_key(b.version), b.id))


def is_shipped(bundle: Bundle) -> bool:
    """Whether a bundle came from the installed image."""
    shipped = shipped_bundle_path()
    return shipped is not None and bundle.root.is_relative_to(shipped)


def preferred_bundle(bundles: list[Bundle]) -> Bundle | None:
    """Prefer the baseline delivered with the installed application."""
    shipped = [b for b in bundles if b.id == "baseline" and is_shipped(b)]
    return latest_bundle(shipped or bundles)


def find_bundle(
    bundle_id: str,
    bundle_version: str,
    library_path: Path | None = None,
) -> Bundle | None:
    """Look up a specific bundle by id+version (:func:`bundle_slot`, then loaded)."""
    slot = bundle_slot(bundle_id, bundle_version, library_path)
    return None if slot is None else load_bundle(slot)


def holds_bundle(folder: Path) -> bool:
    """*folder* holds the files every bundle has (not read)."""
    return all((folder / name).is_file() for name in _REQUIRED_FILES)


def bundle_slot(
    bundle_id: str, bundle_version: str, library_path: Path | None = None
) -> Path | None:
    """The folder of a specific bundle by id+version, not loaded; None when there is none.

    Returns None for any unsafe id/version (path traversal, leading
    dot, illegal characters) so callers don't accidentally resolve
    operator-supplied refs to a parent directory.
    """
    if not is_safe_component(bundle_id) or not is_safe_component(bundle_version):
        return None
    if library_path is None:
        shipped = shipped_bundle_slot(bundle_id, bundle_version)
        if shipped is not None:
            return shipped
        library_path = bundle_store_path()
    bundle_root = library_path / bundle_id / bundle_version
    return bundle_root if bundle_root.is_dir() else None


def require_bundle_sha(manifest: dict) -> str:
    """The incoming bundle's declared hash, or a refusal if it has no valid hash."""
    stored_sha = library_entry.declared_sha256(library_entry.BUNDLE, manifest)
    if not library_entry.SHA_HEX.fullmatch(stored_sha):
        raise ValueError(
            f"Bundle {manifest['id']}@{manifest['version']} is not signed "
            "(its bundle.json has no valid bundle_sha256): rebuild it with the Bundle Generator."
        )
    return stored_sha


def _check_import_integrity(
    root: Path, manifest: dict, stored_sha: str, loaded: dict[str, bytes] | None = None
) -> None:
    """Prove the declared hash against the files, reusing the bytes already in *loaded*."""
    computed = _compute_bundle_sha256(root, manifest=manifest, loaded=loaded)
    if computed != stored_sha:
        raise ValueError(
            f"Bundle integrity check failed (stored {stored_sha[:12]}…, computed {computed[:12]}…)"
        )


def install_bundle_from_dir(
    source_root: Path,
    *,
    overwrite: bool = False,
    library_path: Path | None = None,
    signed_sha: str = "",
) -> Bundle:
    """Install a bundle from an already-extracted directory.

    ``source_root`` contains ``bundle.json`` and ``defaults.json``. The
    helper copies content onto the library filesystem before the atomic swap.
    The ZIP and configuration-template importers delegate here after extraction.
    ``signed_sha``: the hash the caller just signed ``source_root`` with (the Bundle
    editor's branch), which skips rehashing the source when it matches the manifest;
    the staged copy is still proved before it is installed.

    Raises:
        ValueError: missing/malformed manifest or hash, integrity mismatch,
            unsafe id/version, missing required files.
        BundleCollisionError: same id+version installed with a
            different content hash; ``overwrite=False``.
        FileExistsError: same id+version installed without a hash;
            ``overwrite=False``.
    """
    import shutil
    import uuid

    if library_path is None:
        library_path = bundle_store_path()
    app_home.check_writable_location(library_path)

    manifest = _safe_read_json(source_root / "bundle.json")
    if not isinstance(manifest, dict):
        raise ValueError("bundle.json is not a JSON object")
    bid = manifest.get("id")
    bver = manifest.get("version")
    if not isinstance(bid, str) or not isinstance(bver, str):
        raise ValueError("bundle.json missing string id/version")
    check_safe_component(bid, "id")
    check_safe_component(bver, "version")
    incoming_sha = require_bundle_sha(manifest)
    for name in _REQUIRED_FILES:
        if not (source_root / name).exists():
            raise ValueError(f"Bundle missing required file: {name}")
    if app_home.is_installed() and library_path.resolve() == bundle_store_path().resolve():
        shipped = shipped_bundle_slot(bid, bver)
        if shipped is not None:
            installed = load_bundle(shipped)
            if signed_sha != incoming_sha:
                _check_import_integrity(source_root, manifest, incoming_sha)
            if installed is not None and installed.bundle_sha256 == incoming_sha:
                return installed
            raise PermissionError(f"Bundle {bid}@{bver} ships with Procedo.")

    target = writable_bundle_slot(library_path, bid, bver)
    library_path.mkdir(parents=True, exist_ok=True)
    if target.exists() and not overwrite:
        if signed_sha != incoming_sha:
            _check_import_integrity(source_root, manifest, incoming_sha)
        installed_sha = ""
        installed_manifest = _safe_read_json(target / "bundle.json")
        if isinstance(installed_manifest, dict):
            v = installed_manifest.get("bundle_sha256")
            if isinstance(v, str):
                installed_sha = v
        if installed_sha:
            if installed_sha == incoming_sha:
                bundle = load_bundle(target)
                if bundle is None:  # pragma: no cover
                    raise RuntimeError(f"Existing bundle at {target} failed to load")
                return bundle
            raise BundleCollisionError(
                f"Bundle {bid}@{bver} is already installed at "
                f"{target} with a DIFFERENT content hash "
                f"(installed {installed_sha[:12]}…, incoming "
                f"{incoming_sha[:12]}…). Bump the version or "
                f"delete the existing bundle before importing."
            )
        raise FileExistsError(f"Bundle {bid}@{bver} already installed at {target}")

    staging = library_path / f".staging-{uuid.uuid4().hex[:8]}"
    os.makedirs(staging, exist_ok=False)
    installed: Bundle

    def fill(staged: Path) -> None:
        nonlocal installed
        for child in source_root.iterdir():
            dst = staged / child.name
            if child.is_dir():
                shutil.copytree(child, dst)
            else:
                shutil.copy2(child, dst)
        candidate = load_bundle(staged)
        if candidate is None:
            raise ValueError(f"Could not load bundle.json or defaults.json from {source_root}")
        if candidate.manifest != manifest:
            raise ValueError(f"bundle.json changed while importing from {source_root}")
        _check_import_integrity(staged, candidate.manifest, incoming_sha, candidate.loaded_files())
        installed = replace(candidate, root=target)
        app_home.check_writable_location(target)
        target.parent.mkdir(parents=True, exist_ok=True)

    paths.replace_with(target, staging, fill)
    invalidate_caches()
    return installed


# Characters allowed in manifest id/version. Path separators, NUL,
# and control bytes would either punch out of the library tree or
# confuse downstream tools. Keep the alphabet conservative; users
# pick these names by hand.
SAFE_COMPONENT_RE = re.compile(r"[A-Za-z0-9._-]+")

# 64 chars is generous for a bundle id/version (semantic versions
# rarely exceed 32; bundle ids are short by convention) and well
# under any FS path limit, leaving room for the
# ``<library>/<id>/<version>/`` triple plus subdirs.
_MAX_COMPONENT_LEN = 64


def check_safe_component(value: str, field: str) -> None:
    """Reject id/version values that aren't safe filesystem components.

    Public because both the import path (manifest-derived) and the
    Bundle Generator path (user-typed) need the exact same constraint.
    Blocks path separators, ``..``/``.``, leading-dot (collides with
    the import pipeline's ``.staging-*`` dirs and the swap's
    ``.<version>.old-*`` backups),
    and any char outside ``[A-Za-z0-9._-]`` (NUL, control bytes,
    Windows-reserved punctuation).

    The bundle's library path is ``<library>/<id>/<version>/``; an
    unsafe component would either punch out (``../../etc``) or land
    on a Windows reserved name that the FS rejects.
    """
    if not is_safe_component(value):
        raise ValueError(f"Invalid bundle {field}: {value!r}")


def is_safe_component(value: object) -> bool:
    """Non-raising variant of :func:`check_safe_component`.

    Returns False for non-strings, empty strings, ``.``/``..``,
    leading or trailing dots, values outside ``[A-Za-z0-9._-]``, values longer
    than 64 chars, or Windows reserved device names (CON, NUL,
    COM1..9, LPT1..9 — case-insensitive, matched by stem so
    ``CON.json`` is also blocked). Used by classify + find_bundle
    to fail safely on operator-supplied refs without forcing every
    caller to try/except.
    """
    if not isinstance(value, str):
        return False
    if (
        not value
        or value in ("..", ".")
        or value.startswith(".")
        or value.endswith(".")
        or not SAFE_COMPONENT_RE.fullmatch(value)
        or len(value) > _MAX_COMPONENT_LEN
    ):
        return False
    # Windows reserved device names, matched by stem so ``CON.json``,
    # ``con.tar.gz`` etc. are all blocked.
    return not paths.is_windows_reserved(value, strict=True)


def delete_bundle(bundle: Bundle) -> None:
    """Remove a bundle from the library, given the already-resolved
    Bundle object.

    Operates on ``bundle.root`` directly — never reconstructs the
    path from manifest-derived ``id`` / ``version`` strings, which
    a hostile bundle could spoof to traverse outside the library.
    Empty parent id-dir is cleaned up afterwards so the library
    stays tidy.

    When the deleted bundle is the recorded self-test default, the
    setting is cleared so the Library UI / Self-Test window don't
    keep showing a stale ref.

    Raises ``OSError`` on file-system errors (permission denied,
    files locked on Windows, etc.) — callers display these to the
    user. Caches are invalidated on success.
    """
    import shutil

    if not bundle.root.is_dir():
        raise FileNotFoundError(f"Bundle not installed at {bundle.root}")
    app_home.check_writable_location(bundle.root)
    shutil.rmtree(bundle.root)
    # Drop the now-empty id dir too so the library stays tidy. Ignore
    # cleanup failures — they're harmless and rare.
    parent = bundle.root.parent
    try:
        app_home.check_writable_location(parent)
        parent.rmdir()
    except OSError as exc:
        # A nonempty id folder still holds other versions.
        if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
            logger.debug("Could not remove empty bundle id dir %s: %s", parent, exc)
    _clear_self_test_default_if_matches(bundle)
    invalidate_caches()


def _clear_self_test_default_if_matches(bundle: Bundle) -> None:
    """If the deleted bundle was the persisted self-test default,
    drop the setting. Otherwise the next UI render shows a stale
    "(self-test default)" tag against a now-missing bundle."""
    ref = get_self_test_default()
    if not ref:
        return
    if ref.get("id") == bundle.id and ref.get("version") == bundle.version:
        # Merge-safe and best-effort: re-reads another window's settings first, and a
        # preference that cannot be persisted still must not fail deleting a bundle.
        app_settings.queue_update(lambda settings: settings.pop("self_test_bundle", None))


def find_labscpi_wheel(bundle: Bundle) -> Path | None:
    """Return the ``labscpi-*.whl`` the bundle's requirements.txt names and it holds, or
    None (a leftover labscpi wheel it does not name is not the bundle's).

    Bundles built by the rules_packager always ship a labscpi wheel
    when the labscpi pack is enabled in the registry; otherwise the
    bundle can't drive equipment self-test. Callers use this to gate
    the "Set as Self-Test Default" action.
    """
    return next(
        (w for w in venv_key.wheel_files(bundle.root) if is_labscpi_wheel(w.name) and w.is_file()),
        None,
    )


def is_labscpi_wheel(name: str) -> bool:
    """Whether wheel file *name* is a labscpi wheel (:func:`find_labscpi_wheel`)."""
    return name.startswith("labscpi-")


def get_self_test_default() -> dict[str, Any] | None:
    """Read the self-test default bundle ref from app settings.

    Returns ``{"id", "version", "labscpi_version"}`` or None when no
    default is configured. The Self-Test window uses this to render
    the "labscpi X.Y from bundle id@ver" stamp and to fall back to
    a sensible default when no project is open.
    """
    return app_settings.typed("self_test_bundle", dict, None)


def set_self_test_default(bundle: Bundle, labscpi_version: str) -> None:
    """Record ``bundle`` as the self-test default in app settings.

    Caller is responsible for actually installing labscpi from the
    bundle's wheels dir into the running interpreter (see
    ``bundle_installer.configure_self_test_from_bundle``). This
    function only updates the persisted preference.
    """
    app_settings.queue_update(
        lambda settings: settings.update(
            {
                "self_test_bundle": {
                    "id": bundle.id,
                    "version": bundle.version,
                    "labscpi_version": labscpi_version,
                }
            }
        )
    )


def invalidate_caches() -> None:
    """Notify downstream consumers that the bundle library may have
    changed (add / delete / overwrite). Three module-global caches
    hang off the bundle: the extractor-defaults aggregate in
    ``pack_extractors``, plus the bundle pattern/profile layers in
    ``equipment_patterns`` / ``equipment_profiles`` (loaded at their
    set_project_path). All three are refreshed here.

    UI call sites (Bundle Library dialog actions) MUST call this
    after mutating the library; otherwise stale extractor lookups
    point at deleted bundles.
    """
    # Late imports: equipment_patterns / equipment_profiles import
    # bundle_registry in their load paths — top-level would cycle.
    from . import equipment_patterns, equipment_profiles, pack_extractors

    pack_extractors.invalidate_caches()
    bundle = equipment_patterns.reload_bundle_layer()  # read once, for both layers
    equipment_profiles.reload_bundle_layer(bundle)
