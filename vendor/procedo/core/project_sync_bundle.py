"""The project's bundle as ONE unit on a storage listed as a tree (a folder or share, FTPS,
SFTP), as it is on the web server, which replaces it whole (``project_sync_api_steps``).

A tree carries ``bundle/`` file by file, so a bundle installed here reaches the server as
uploads plus, for every file the old bundle had and the new one has not (an old skill, rules
under old names, an old engine wheel), a server-side delete. Those deletes are not files that
disappeared for somebody to explain: the app is the only writer of ``bundle/``, and held behind
the question they left the server's ``bundle/`` a mix of versions that another PC then pulled
(duplicate rules, two engine wheels). So the working copy's bundle is the truth for the server's:

* **intact** (:func:`intact`: it matches its signature, ``bundle_signature``) — every
  server-side delete planned under ``bundle/`` goes without a question, to the server's
  ``.trash`` as every delete, once the whole local bundle is on the server (each of its files
  has its manifest row at its present stamp) and the pass met no conflict in the unit: the
  uploads come first, so the server never holds less than the whole new bundle;
* **not intact** (a file of it missing or damaged here: an accident) — nothing under
  ``bundle/`` leaves the server without a person's answer (the missing-files question), not
  even what a bundle import noted (``project_intents``).

Which side changed is the planner's (``project_sync_plan.unit_of``): a bundle changed only on
the server is pulled (downloads and removals from the working copy; no server-side delete is
planned), changed on both sides is a conflict in every file. So only a bundle changed here
alone ever has a server-side delete for this module to answer.

Qt-free, stdlib only.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path

from . import bundle_signature
from .evidence_tree import name_key
from .project_never_travels import exclusion
from .project_origin import Conflict, Row, Stamp
from .project_sync_plan import unit_of

BUNDLE = "bundle"


def is_bundle(path: str) -> bool:
    """Whether *path* (relative, POSIX) is a file of the project's bundle."""
    return unit_of(path) == BUNDLE


def _ours(local: Mapping[str, Stamp]) -> dict[str, Stamp]:
    return {rel: stamp for rel, stamp in local.items() if is_bundle(rel) and not exclusion(rel)}


def intact(working_copy: Path, local: Mapping[str, Stamp]) -> bool:
    """Whether the working copy's bundle matches its signature (``bundle_signature.matches``:
    whole and as built). *local* is the working copy's scan; the answer is kept for as long as
    the bundle's stamps in it do not move — a status poll asks again and again."""
    return bundle_signature.matches(working_copy, _ours(local))


def _arrived(local: Mapping[str, Stamp], rows: Mapping[str, Row], met: Iterable[Conflict]) -> bool:
    """Whether the whole local bundle is on the server: no conflict met in the unit, and each of
    its files has its row at the stamp it has here."""
    if any(is_bundle(conflict.path) for conflict in met):
        return False
    synced = {name_key(path): row.local for path, row in rows.items()}
    return all(synced.get(name_key(rel)) == stamp for rel, stamp in _ours(local).items())


def explained(
    working_copy: Path, deletes: Iterable[str], noted: frozenset[str], local: Mapping[str, Stamp]
) -> frozenset[str]:
    """Of the server-side *deletes*, those that are no question (the offline count): *noted*
    (``project_intents.explained``) and, the bundle intact, every one under ``bundle/``; the
    bundle not intact, none under it."""
    ours = frozenset(path for path in deletes if is_bundle(path))
    if not ours:
        return noted
    return noted | ours if intact(working_copy, local) else noted - ours


def approved(
    working_copy: Path,
    deletes: Iterable[str],
    noted: frozenset[str],
    local: Mapping[str, Stamp],
    rows: Mapping[str, Row],
    met: Iterable[Conflict],
) -> frozenset[str]:
    """Of the server-side *deletes* a pass planned, those it makes with no question: *noted*
    (``project_intents.approved``) and, the bundle intact and on the server whole
    (:func:`_arrived`; *rows* the manifest, *met* the conflicts the pass met), every one under
    ``bundle/``. Otherwise none under ``bundle/``: one not on the server whole yet goes at a
    later pass, and one not intact waits for a person's answer."""
    ours = frozenset(path for path in deletes if is_bundle(path))
    if not ours:
        return noted
    if intact(working_copy, local) and _arrived(local, rows, met):
        return noted | ours
    return noted - ours
