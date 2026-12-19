"""A project in a zip: the layout, the manifest, and what never goes in one
(``docs/plans/project_zip.md``).

**The layout.** One zip holds:

* :data:`MANIFEST` (``procedo-project.json``): what this zip is (:func:`manifest`);
* :data:`PROJECT` ``/``: the project folder as *Copy as a new project* takes it
  (``project_relocate.walk_project``);
* :data:`RESULTS` ``/``: only with results, the evidence common form (:mod:`evidence_form`), each
  file as the source store's form hands it over;
* :data:`TEMPLATES` ``/<source>/<package id>/<version>/``: the packages' report templates the
  reports name, from where each says it came (``export_packages.source_of``), at exactly that
  version, for the report rebuild's template cache on the PC that imports it (never the
  library's).

**The manifest** says ``"kind": "procedo-project"``, the project's ``name`` and ``project_id``,
``exported_at`` (UTC), ``results``, the counts an import window shows (:func:`counts`), and every
member with its size and sha256. A zip without it, or with any other shape, is not a project
exported by Procedo (:class:`NotAProjectZip`). It carries no format version.

**The rule: what never goes in a zip** (:func:`check`), one check the export and the import both
call. A member is refused when its path is not the project's (``project_never_travels.exclusion``,
the one list the sync and Copy already obey: evidence kept in the folder, build output,
transfers in progress, one bench's working state, this machine's state), when it is a file of the
evidence folder rather than of the project's evidence (``evidence_form.travels``), or when it is
outside the layout.

**Secrets are kept out by where they live**: every sign-in, password and key this PC keeps
(``app_settings.json``: the evidence credentials, the servers, the database and its login; the
per-PC folder) is outside the project folder, so no walk of the project ever meets one
(``tests/test_project_zip_format.py`` pins it). The one place a project could carry one by
mistake is a storage entry it names, so that is the one place the content is read
(:func:`secret_key`): in the project's ``config/*.json``, every storage entry (an object with a
``backend``: the evidence storage, its Files place, a server or database location), a key whose
case-folded name contains :data:`SECRET_WORDS` (``db_password`` too). Results, bundles and test
data are never read for it, and a member read for it is :data:`MAX_CHECKED` at most.

Qt-free, stdlib only (and the app's own lists), no I/O.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any

from .evidence_board import split_path
from .evidence_form import BOARD, DRAFT, EXPORT, MARK, REPORT, RUN, travels, unit_of
from .paths import file_name_part, is_safe_name
from .project_identity import is_minted
from .project_never_travels import bench_state, exclusion
from .project_store import RELEASES_DIR, TESTS_DIR
from .test_format import TEST_JSON
from .web_address import ADDRESSES, address_only

#: The manifest's member name, at the zip's root.
MANIFEST = "procedo-project.json"
#: What the manifest says this zip is.
KIND = "procedo-project"
#: The three folders of the zip: the project, its results, the library templates its reports name.
PROJECT, RESULTS, TEMPLATES = "project", "results", "templates"
#: What a key of a storage entry may never contain, its name case folded (``db_password`` too).
SECRET_WORDS = ("password", "passwd", "passphrase", "secret", "private_key", "token")
#: The most the content check reads of a member: a project's configuration is a few KB.
MAX_CHECKED = 2 << 20
#: Why a configuration member larger than that never goes in a zip.
TOO_LARGE = "it is larger than a project's configuration ever is"
#: The counts the manifest carries, in the order an import window shows them.
COUNTED = ("tests", "releases", "runs", "boards", "reports", "exports", "bytes")
#: The words of a zip that is no project export.
NOT_A_PROJECT = "This file is not a project exported by Procedo."

_RELEASE = re.compile(r"v\d+\.json")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_KEYS = frozenset({"kind", "name", "project_id", "exported_at", "results", "counts", "members"})


class NotAProjectZip(ValueError):
    """The file is no zip, or holds no manifest of this module's shape."""

    def __init__(self, detail: str = "") -> None:
        super().__init__(NOT_A_PROJECT)
        self.detail = detail


class NeverInAZip(ValueError):
    """A member the rule refuses (:func:`check`): its path, and why."""

    def __init__(self, path: str, why: str) -> None:
        super().__init__(f"{path}: {why}")
        self.path = path
        self.why = why


@dataclass(frozen=True)
class Member:
    """One member the manifest lists: its size and sha256."""

    size: int
    sha256: str


@dataclass(frozen=True)
class Manifest:
    """``procedo-project.json`` as read (:func:`parse`)."""

    name: str
    project_id: str
    exported_at: str
    results: bool
    counts: Mapping[str, int]
    members: Mapping[str, Member]


def default_file_name(project_name: str, day: date) -> str:
    """``<project name>_<YYYY-MM-DD>.zip``, the name *Save as* offers, no blank in it
    (:func:`~procedo.core.paths.file_name_part`): ``Demo_Board_2026-12-09.zip``."""
    return f"{file_name_part(project_name)}_{day.isoformat()}.zip"


# ---------------------------------------------------------------------------
# The rule
# ---------------------------------------------------------------------------


def is_folder(path: str) -> bool:
    """Whether the member *path* is a folder entry (``project/<folder>/``): the export writes
    one for each empty folder of the project, which Copy carries too."""
    return path.endswith("/")


def refusal(path: str) -> str:
    """Why the member *path* never goes in a project zip (``""``: it may), by its path alone."""
    folder = is_folder(path)
    parts = path[:-1].split("/") if folder else path.split("/")
    if not all(parts) or not all(is_safe_name(part) for part in parts):
        return "it is not a plain relative path"
    if path == MANIFEST:
        return ""
    top, rest = parts[0], parts[1:]
    if not rest:
        return "it is outside the zip's folders"
    if folder and top != PROJECT:
        return "only the project's own folders are kept empty"
    if top == PROJECT:
        return exclusion("/".join(rest))
    if top == RESULTS:
        return "" if travels(tuple(rest)) else "it is the evidence folder's own, not the project's"
    if top == TEMPLATES:
        if len(rest) < 4:
            return "a template is filed as templates/<source>/<package id>/<version>/…"
        taken = next((name for name in rest if bench_state(name)), "")
        return f"{taken} belongs to this PC, not to a template" if taken else ""
    return "it is outside the zip's folders"


def is_checked(path: str) -> bool:
    """Whether the member *path* is one whose content the secret check reads: a JSON file of
    the project's ``config/`` folder itself (``project/config/<name>.json``), in any case."""
    parts = path.split("/")
    return (
        len(parts) == 3
        and parts[0] == PROJECT
        and parts[1].casefold() == "config"
        and parts[2].casefold().endswith(".json")
    )


def secret_key(found: Any) -> str:
    """The first key of a storage entry (an object with a ``backend``) whose case-folded name
    contains one of :data:`SECRET_WORDS`, at any depth of the parsed JSON *found* (``""``:
    none)."""
    stack: list[tuple[Any, bool]] = [(found, False)]
    while stack:
        node, in_entry = stack.pop()
        if isinstance(node, dict):
            in_entry = in_entry or isinstance(node.get("backend"), str)
            for key, value in node.items():
                folded = str(key).casefold()
                if in_entry and any(word in folded for word in SECRET_WORDS):
                    return str(key)
                stack.append((value, in_entry))
        elif isinstance(node, list):
            stack.extend((item, in_entry) for item in node)
    return ""


def _address_params(found: Any) -> Iterator[tuple[dict[str, Any], str]]:
    """The web and proxy addresses of every storage entry in *found* (a parsed JSON) holding more
    than an address (``web_address.address_only``): each entry's params, and the setting."""
    stack: list[Any] = [found]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
        if not isinstance(node, dict):
            continue
        stack.extend(node.values())
        params = node.get("params")
        if isinstance(node.get("backend"), str) and isinstance(params, dict):
            for key in ADDRESSES:
                typed = params.get(key)
                if isinstance(typed, str) and address_only(typed) != typed:
                    yield params, key


def without_address_secrets(data: bytes) -> bytes:
    """A configuration member's content as it goes in a zip: a user, a password or a token typed
    inside a web or proxy address is left out; the bytes as they are when there is none, or when
    they are no configuration to read."""
    try:
        found = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return data
    unclean = list(_address_params(found))
    for params, key in unclean:
        params[key] = address_only(params[key])
    return json.dumps(found, indent=2, ensure_ascii=False).encode("utf-8") if unclean else data


def read_config(data: bytes) -> tuple[Any, str]:
    """A configuration member's content parsed ONCE, and why it never goes in a zip: ``(the
    parsed JSON or None when it is none, "" when it may go in)``. One larger than
    :data:`MAX_CHECKED` is refused unparsed; one nested past what Python parses is refused."""
    if len(data) > MAX_CHECKED:
        return None, TOO_LARGE
    try:
        found = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, ""  # not JSON: it names no storage entry
    except RecursionError:
        return None, "it is nested deeper than a project's configuration ever is"
    key = secret_key(found)
    return found, f"it holds {key!r}, a secret's name, in a storage entry" if key else ""


def address_problem(found: Any) -> str:
    """Why an import does not take the configuration *found*: the setting of a storage entry whose
    address holds more than an address (``""``: none), what it holds never repeated."""
    key = next((key for _params, key in _address_params(found)), "")
    return f"{key!r} holds more than an address (an '@', a '?' or a '#')" if key else ""


def check(path: str, data: bytes | None = None) -> None:
    """Raise :class:`NeverInAZip` unless the member *path* may be in a project zip; with
    *data*, the content of a member :func:`is_checked` names is read for a secret too
    (:func:`read_config`). The export calls it before a member is written."""
    why = refusal(path)
    if not why and data is not None and is_checked(path):
        why = read_config(data)[1]
    if why:
        raise NeverInAZip(path, why)


# ---------------------------------------------------------------------------
# The manifest
# ---------------------------------------------------------------------------


def counts(members: Mapping[str, Member]) -> dict[str, int]:
    """What the members hold, in the import window's terms (:data:`COUNTED`): the tests and
    releases of the project, the runs, boards, reports and exports of its results, and the
    bytes of every member."""
    tests = releases = 0
    boards: set[str] = set()
    units: dict[str, set] = {RUN: set(), REPORT: set(), EXPORT: set()}
    for path in members:
        parts = tuple(path.split("/"))
        top, rest = parts[0], parts[1:]
        if top == PROJECT and len(rest) == 3 and rest[0] == TESTS_DIR and rest[2] == TEST_JSON:
            tests += 1
        elif top == PROJECT and len(rest) == 3 and rest[0] == RELEASES_DIR:
            releases += bool(_RELEASE.fullmatch(rest[2]))
        elif top == RESULTS and rest:
            unit = unit_of(rest)
            if unit.kind in units:
                units[unit.kind].add(unit.key)
            if unit.kind in (RUN, MARK, BOARD, REPORT, DRAFT):
                boards.add(split_path(unit.key)[0])
    return {
        "tests": tests,
        "releases": releases,
        "runs": len(units[RUN]),
        "boards": len(boards),
        "reports": len(units[REPORT]),
        "exports": len(units[EXPORT]),
        "bytes": sum(member.size for member in members.values()),
    }


def manifest(
    *,
    name: str,
    project_id: str,
    exported_at: str,
    results: bool,
    members: Mapping[str, Member],
) -> bytes:
    """``procedo-project.json`` for these members, as the export writes it."""
    data = {
        "kind": KIND,
        "name": name,
        "project_id": project_id,
        "exported_at": exported_at,
        "results": results,
        "counts": counts(members),
        "members": {
            path: {"size": member.size, "sha256": member.sha256}
            for path, member in sorted(members.items())
        },
    }
    return json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8")


def parse(data: bytes) -> Manifest:
    """``procedo-project.json`` read back, or :class:`NotAProjectZip` for any other shape."""
    try:
        found = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise NotAProjectZip(f"{MANIFEST} is not JSON ({exc!r})") from None
    if not isinstance(found, dict) or set(found) != _KEYS or found["kind"] != KIND:
        raise NotAProjectZip(f"{MANIFEST} is not a project export's")
    texts = ("name", "project_id", "exported_at")
    if not all(isinstance(found[key], str) and found[key] for key in texts):
        raise NotAProjectZip(f"{MANIFEST} names no project")
    if not is_minted(found["project_id"]):
        raise NotAProjectZip(f"{MANIFEST} names no project id of Procedo's shape")
    if not is_safe_name(found["name"]):
        raise NotAProjectZip(f"{MANIFEST} names the project {found['name']!r}, no folder's name")
    if not isinstance(found["results"], bool):
        raise NotAProjectZip(f"{MANIFEST} does not say whether it holds results")
    members = _members(found["members"])
    shown = found["counts"]
    if not isinstance(shown, dict) or shown != counts(members):
        raise NotAProjectZip(f"{MANIFEST} counts other members than it lists")
    return Manifest(
        found["name"],
        found["project_id"],
        found["exported_at"],
        found["results"],
        shown,
        members,
    )


def _members(found: Any) -> dict[str, Member]:
    if not isinstance(found, dict):
        raise NotAProjectZip(f"{MANIFEST} lists no members")
    members = {}
    for path, entry in found.items():
        ok = (
            isinstance(entry, dict)
            and set(entry) == {"size", "sha256"}
            and type(entry["size"]) is int
            and entry["size"] >= 0
            and isinstance(entry["sha256"], str)
            and _SHA256.fullmatch(entry["sha256"])
        )
        if not ok or path == MANIFEST:
            raise NotAProjectZip(f"{MANIFEST} lists {path!r} in another shape")
        members[path] = Member(entry["size"], entry["sha256"])
    return members
