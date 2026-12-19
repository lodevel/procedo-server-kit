"""What identifies one item of a library: ``id@version`` and a content hash.

Six kinds of thing are kept in a library and moved between this PC and the
server — a bundle, an export template package, a report template package, a
wording set, a report tool and a configuration — and until now only a bundle could be compared
with its twin
somewhere else, because only a bundle carried a hash. This module is the ONE
place that says, for every kind:

* which file is its **manifest** (``bundle.json`` / ``schema.json`` /
  ``config.json``) and where the id and the version sit in it;
* for a kind kept as a ``schema.json``, which values of its ``kind`` it holds and the folder it
  is kept in — in a package, in Local, in a project's ``config/templates/`` and on a server of
  folders alike (:func:`of_schema`): every routing of a template kind reads its row here;
* how its **content hash** is computed — the tree digest the bundle builder
  signs a bundle with (``tools/generate_all.py:_compute_bundle_sha256``, the engine's
  own copy: the engine never imports the app), one implementation here and not four;
* where a **declared** hash is written, for a copy that travelled.

**Computed here, declared there.** A folder on THIS PC is compared by computing
the digest of its bytes: a configuration is edited in place, so a hash recorded
when it was written would answer for content it no longer has. A folder on the
SERVER is compared by the hash its manifest declares, because reading that one
file is a round trip and downloading the folder to hash it is many. The
publisher stamps the field on the way up (:func:`stamp`), which is why the two
sides can be compared at all.

The digest **leaves the manifest's file out**, so stamping a hash into a manifest
never changes the hash. A bundle's digest still counts its ``bundle.json`` (its packs,
its Python and its packages say what the bundle is): every value of it but the hash and the
size it declares and when it was built, in one canonical form (:func:`signed_manifest`), so
a hand edit of a value is seen while its layout (indent, key order) does not count.

**One rule, two copies.** The bundle builder (``tools/generate_all.py``:
``_signed_manifest``, ``_compute_bundle_sha256``) keeps its own copy, because the engine
never imports the app; ``tests/test_bundle_signature_agreement.py`` builds bundles with it
and checks them here, so a change to one copy fails until the other follows.

Qt-free, and it imports nothing of the app: the three library modules import
THIS one.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .paths import sha256_file

logger = logging.getLogger(__name__)

#: Shell droppings that are not content. A folder that has been opened in
#: Explorer or on a Mac must hash the same as the one that was published.
OS_SHELL_BASENAMES = frozenset({"desktop.ini", "Thumbs.db", ".DS_Store"})
#: A content hash as manifests and the server write it: 64 lower-case hex digits.
SHA_HEX = re.compile(r"[0-9a-f]{64}")

BUNDLE = "bundle"
EXPORT = "export"
REPORT = "report"
CONFIG = "config"
WORDING = "wording"
REPORT_TOOL = "report_tool"


@dataclass(frozen=True)
class Kind:
    """One library kind: its manifest, and where identity lives inside it."""

    name: str
    label: str
    manifest: str
    id_field: str
    version_field: str
    #: The manifest section the three fields sit in (``""`` = the top level). A
    #: configuration keeps its metadata under ``manifest``; the others are flat.
    section: str = ""
    #: The manifest key a travelled copy declares its content hash under. A
    #: bundle spells it ``bundle_sha256`` — its builder writes that name and a
    #: rename would make every built bundle unreadable.
    hash_field: str = "content_sha256"
    #: The manifest key it declares its total size under, so a picker can say
    #: what a download weighs without walking the folder file by file.
    size_field: str = "content_bytes"
    #: Whether the LOCAL library keeps a version level under the id. A
    #: configuration does not (one version per name on a bench,
    #: ``company_storage_design.md`` §5); its version is what its manifest says.
    local_versions: bool = True
    #: Where it lives on a server of folders: the store entry, then the
    #: folder under it that holds ``<id>/<version>/``.
    store: str = "packages"
    subpath: str = "bundles"
    #: Whether its content hash counts its manifest's values too (:func:`signed_manifest`):
    #: a bundle's ``bundle.json`` says what the bundle is (its packs, its Python).
    signs_manifest: bool = False
    #: The manifest's fields its content hash never counts besides the hash and the size it
    #: declares: a bundle's ``created_at`` (two builds of one content are one bundle).
    unsigned: tuple[str, ...] = ()
    #: The values of a ``schema.json``'s ``kind`` this kind holds (:func:`of_schema`); ``()``
    #: for a kind whose manifest is another file.
    schema_kinds: tuple[str, ...] = ()
    #: Its name in a list mixing kinds (the Report card's rows, the Library's KIND column).
    short: str = ""


KINDS: dict[str, Kind] = {
    BUNDLE: Kind(
        BUNDLE,
        "Bundle",
        "bundle.json",
        "id",
        "version",
        hash_field="bundle_sha256",
        signs_manifest=True,
        unsigned=("created_at",),
    ),
    EXPORT: Kind(
        EXPORT,
        "Export template",
        "schema.json",
        "package_id",
        "package_version",
        subpath="exports",
        schema_kinds=("docx", "markdown"),
    ),
    REPORT: Kind(
        REPORT,
        "Report template",
        "schema.json",
        "package_id",
        "package_version",
        subpath="reports",
        schema_kinds=("html",),
        short="HTML",
    ),
    WORDING: Kind(
        WORDING,
        "Wording set",
        "schema.json",
        "package_id",
        "package_version",
        subpath="wording",
        schema_kinds=("wording",),
    ),
    # A program Procedo runs: its schema.json says which file runs (``entry``), so the hash
    # counts it, and an edit of the manifest alone is another content.
    REPORT_TOOL: Kind(
        REPORT_TOOL,
        "Report tool",
        "schema.json",
        "package_id",
        "package_version",
        subpath="report_tools",
        signs_manifest=True,
        schema_kinds=("tool",),
        short="tool",
    ),
    CONFIG: Kind(
        CONFIG,
        "Configuration",
        "config.json",
        "name",
        "version",
        section="manifest",
        local_versions=False,
        store="configs",
        subpath="",
    ),
}


#: What a ``schema.json`` with no ``kind`` is: a Word template's.
DEFAULT_SCHEMA_KIND = "docx"


def of_schema(schema_kind: Any) -> str | None:
    """The library kind a ``schema.json`` whose ``kind`` is *schema_kind* (None: absent) is one
    of, or None when no kind holds that value."""
    value = DEFAULT_SCHEMA_KIND if schema_kind is None else schema_kind
    return next((name for name, spec in KINDS.items() if value in spec.schema_kinds), None)


@dataclass(frozen=True)
class Entry:
    """One library item, wherever it is: the identity and what it holds."""

    kind: str
    id: str
    version: str
    content_sha256: str
    size: int = 0
    #: The folder on this PC, or ``None`` for an item that is only on the server.
    root: Path | None = None

    @property
    def ref(self) -> str:
        return f"{self.id}@{self.version}"

    @property
    def short_sha(self) -> str:
        """The first 8 characters — what a refusal names, never the whole hash."""
        return self.content_sha256[:8]


def signed_manifest(kind: str, manifest: Any) -> bytes:
    """The manifest *manifest* (its parsed JSON) as its kind's content hash counts it:
    without the hash and the size it declares (written into it after the hash is computed:
    :func:`stamped_manifest` on publish, ``bundle_sha256`` by the builder) nor its
    :attr:`Kind.unsigned` fields (a bundle's ``created_at``), its keys sorted and no blank,
    UTF-8. Its layout does not count, every other value does.

    The engine's builder keeps a twin of this rule (``generate_all._signed_manifest``):
    ``tests/test_bundle_signature_agreement.py`` holds the two to one answer."""
    spec = KINDS[kind]
    if isinstance(manifest, dict):
        declared = (spec.hash_field, spec.size_field, *spec.unsigned)
        if spec.section:
            section = manifest.get(spec.section)
            if isinstance(section, dict):
                section = {k: v for k, v in section.items() if k not in declared}
                manifest = {**manifest, spec.section: section}
        else:
            manifest = {k: v for k, v in manifest.items() if k not in declared}
    return json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def _manifest_digest(kind: str, root: Path, manifest: Any) -> tuple[str, int] | None:
    """``(sha256, size)`` of the folder's manifest as its content hash counts it
    (:func:`signed_manifest`); *manifest*: its parsed JSON when the caller holds it (the
    builder, before it writes the file), else the file is read. A file that is not JSON counts
    as its bytes; None without one."""
    if manifest is None:
        try:
            raw = (Path(root) / KINDS[kind].manifest).read_bytes()
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            return None
        try:
            manifest = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return hashlib.sha256(raw).hexdigest(), len(raw)
    text = signed_manifest(kind, manifest)
    return hashlib.sha256(text).hexdigest(), len(text)


def file_digests(
    root: Path,
    kind: str,
    *,
    keep: Callable[[str], bool] | None = None,
    manifest: Any = None,
    loaded: Mapping[str, bytes] | None = None,
) -> dict[str, tuple[str, int]]:
    """The files of the folder *root* that the content hash of a *kind* counts, ``{relative
    POSIX path: (sha256, size)}``, in the byte-ordinal order of the path — the same order on
    every OS, which ``sorted(Path)`` is not (Windows collates path parts case-insensitively):
    every file but the root manifest and the OS shell droppings, and, with *keep* (a file's
    relative POSIX path -> whether it counts), only those it answers ``True`` for: a project's
    bundle without what never travels with it (``__pycache__``). A kind that signs its
    manifest (a bundle) counts it too, under its own path, as :func:`signed_manifest` writes
    it (*manifest*: its parsed JSON when the caller holds it, else the file).
    *loaded* supplies bytes read for the same check. Two folders
    compared file by file (``bundle_signature``) count exactly what :func:`tree_digest`
    hashes."""
    spec = KINDS[kind]
    found: dict[str, tuple[str, int]] = {}
    for path in Path(root).rglob("*"):
        if not path.is_file() or path.name in OS_SHELL_BASENAMES:
            continue
        rel = path.relative_to(root).as_posix()
        if rel == spec.manifest or (keep is not None and not keep(rel)):
            continue
        if loaded is not None and rel in loaded:
            data = loaded[rel]
            found[rel] = (hashlib.sha256(data).hexdigest(), len(data))
        else:
            found[rel] = (sha256_file(path), path.stat().st_size)
    if spec.signs_manifest and (keep is None or keep(spec.manifest)):
        signed = _manifest_digest(kind, Path(root), manifest)
        if signed is not None:
            found[spec.manifest] = signed
    return dict(sorted(found.items()))


def tree_digest(
    root: Path,
    kind: str,
    *,
    keep: Callable[[str], bool] | None = None,
    manifest: Any = None,
    loaded: Mapping[str, bytes] | None = None,
) -> tuple[str, int]:
    """``(content hash, total bytes)`` of the folder *root*, a *kind*.

    The rule the bundle builder set and every kind now shares: every file
    :func:`file_digests` counts, in its order, each contributing its path, a NUL, its own
    sha256 and a NUL (a bundle's manifest the sha256 of its :func:`signed_manifest`).

    The size counts the files that were hashed but the manifest, so recording the
    size INSIDE the manifest cannot change it either.
    """
    return digest_of(file_digests(root, kind, keep=keep, manifest=manifest, loaded=loaded), kind)


def digest_of(files: Mapping[str, tuple[str, int]], kind: str) -> tuple[str, int]:
    """:func:`tree_digest` of the folder whose :func:`file_digests` are *files*: a caller that
    holds them already reads nothing again."""
    h = hashlib.sha256()
    size = 0
    manifest_name = KINDS[kind].manifest
    for rel, (sha, nbytes) in files.items():
        if rel != manifest_name:
            size += nbytes
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(sha.encode("ascii"))
        h.update(b"\0")
    return h.hexdigest(), size


def content_sha256(
    kind: str,
    root: Path,
    keep: Callable[[str], bool] | None = None,
    manifest: Any = None,
    *,
    loaded: Mapping[str, bytes] | None = None,
) -> str:
    """The digest of what *root* holds RIGHT NOW — the local side of every
    comparison (*keep*, *manifest*: :func:`file_digests`). The bundle builder signs a bundle
    with it, passing the ``bundle.json`` it is about to write."""
    return tree_digest(Path(root), kind, keep=keep, manifest=manifest, loaded=loaded)[0]


def read_manifest(kind: str, root: Path) -> dict[str, Any]:
    """The manifest's identity section, or ``{}`` when *root* is not this kind.

    Never raises: a half-copied folder in a library is skipped, not a crash in
    the picker that listed it.
    """
    spec = KINDS[kind]
    try:
        data = json.loads((Path(root) / spec.manifest).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        logger.info("Not a %s at %s: %s", spec.name, root, exc)
        return {}
    return _identity(spec, data)


def _identity(spec: Kind, data: Any) -> dict[str, Any]:
    """The identity section of a parsed manifest *data*, or ``{}``."""
    if not isinstance(data, dict):
        return {}
    section = data.get(spec.section) if spec.section else data
    return section if isinstance(section, dict) else {}


def declared_sha256(kind: str, manifest: dict[str, Any]) -> str:
    """The hash a manifest DECLARES — what a copy on the server is compared by."""
    value = manifest.get(KINDS[kind].hash_field)
    return value if isinstance(value, str) else ""


def declared_size(kind: str, manifest: dict[str, Any]) -> int:
    """What a manifest says the folder weighs; ``0`` when it does not say."""
    value = manifest.get(KINDS[kind].size_field)
    return value if isinstance(value, int) and value >= 0 else 0


def read(
    kind: str,
    root: Path,
    *,
    manifest: dict[str, Any] | None = None,
    loaded: Mapping[str, bytes] | None = None,
) -> Entry | None:
    """The entry *root* holds, or ``None`` when it is not one of this kind: a ``schema.json``
    whose ``kind`` is another library kind's (a report tool in a template's library) is not.

    The hash is computed from the folder, never read off the manifest: this is
    the local side. *manifest* (its parsed JSON) and *loaded* (files read
    already, by path in the folder): what the caller's load of the folder read,
    neither read again (a loaded bundle's ``manifest`` and ``loaded_files()``).
    """
    spec = KINDS[kind]
    identity = read_manifest(kind, root) if manifest is None else _identity(spec, manifest)
    item_id = identity.get(spec.id_field)
    version = identity.get(spec.version_field)
    if not isinstance(item_id, str) or not item_id or not isinstance(version, str) or not version:
        return None
    if spec.schema_kinds and of_schema(identity.get("kind")) != kind:
        return None
    if manifest is None and spec.signs_manifest and not spec.section:
        manifest = identity  # the whole manifest, read once: its hash counts it
    sha, size = tree_digest(Path(root), kind, manifest=manifest, loaded=loaded)
    return Entry(kind, item_id, version, sha, size, Path(root))


def stamped_manifest(kind: str, root: Path) -> bytes:
    """This folder's manifest with the hash and the size it DECLARES, as bytes.

    What publishing sends up, so the copy that lands on the server states what
    it holds. Returned rather than written: publishing must not rewrite a file
    in this PC's library, least of all when the server is about to refuse it.
    Neither field can change the answer — the digest and the size both leave them
    out (:func:`signed_manifest`).
    """
    spec = KINDS[kind]
    data = json.loads((Path(root) / spec.manifest).read_text(encoding="utf-8"))
    sha, size = tree_digest(Path(root), kind)
    target = data.setdefault(spec.section, {}) if spec.section else data
    target[spec.hash_field] = sha
    target[spec.size_field] = size
    return (json.dumps(data, indent=2) + "\n").encode("utf-8")


def rename(kind: str, folder: Path, named: Mapping[str, str]) -> None:
    """A copy's manifest says what it is now: the values *named*, and no hash or size of the
    item it was copied from."""
    spec = KINDS[kind]
    path = folder / spec.manifest
    data = {**json.loads(path.read_text(encoding="utf-8")), **named}
    data.pop(spec.hash_field, None)
    data.pop(spec.size_field, None)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def version_key(version: str) -> tuple:
    """Sort key for a version: dotted numeric segments compare as ints (2.0.0 >
    1.0.10 > 1.0.2), anything else as a string. The ``isascii`` guard is load-
    bearing — ``isdigit()`` accepts digits ``int()`` refuses (superscripts), and
    sorting a library must never raise on a folder somebody named oddly."""
    return tuple(
        (1, int(seg)) if seg.isascii() and seg.isdigit() else (0, seg)
        for seg in re.split(r"[.+\-]", version or "")
    )
