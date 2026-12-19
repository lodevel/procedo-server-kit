"""Pack-extractor client: the procedure's domain data, extracted by the
PROJECT's engine — the app process has no engine of its own (a fresh
install's app venv has no ``rules_packager_base``).

Also hosts :func:`load_procedure_file` — the ONE place GUI code
touches the on-disk procedure serialization (Contract A envelope
seam); everything below consumes the opaque document it returns.

The bundle's pre-merged ``defaults.json:extractors`` block maps domain
keys (``"meta"``, ``"equipment"``, ``"equipment_validate"``, …) to the
pack-side ``{module, function}`` that extracts them. The pack owns the
JSON shape; the GUI owns the domain field names. Each key is served:
  1. from the display snapshot (:mod:`display_snapshot`) when it holds a
     fresh entry for the document (the display keys only);
  2. else by the ``extract`` op of the project's TOOLS engine
     (``procedo.engine_client.engine``), which resolves and runs the declared extractor
     in the project venv;
  3. else empty (``[]`` / None): no project, no venv, or a key the bundle
     does not declare — the GUI degrades, it never crashes.

Stability contract: see
``rules_packager_base/rules/v2_0_2/extractors.py`` docstring. The
values are duck-typed namespaces carrying the wheel dataclasses' fields
(``.id``, ``.type``, ``.channels``, ``.channel``, ``.max_voltage``,
``.max_current``, ``.max_power``, ``.subtype``, ``.code``,
``.message``, ``.location``).
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from dataclasses import dataclass as _dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from .file_cache import FileCache, read

if TYPE_CHECKING:
    from .export_wording import Wording

logger = logging.getLogger(__name__)

#: Unreadable procedure.json files already warned about, keyed by
#: (path, a digest of what was read) so an unchanged corrupt file logs once, not per read.
_load_warned: set[tuple[str, str]] = set()


# --------------------------------------------------------------------------- #
# Public entry points                                                         #
# --------------------------------------------------------------------------- #


class _TaggedDoc(dict):
    """The opaque document handle with its source path attached.

    Consumers are contract-bound to treat the document opaquely (never
    key-read it), so a dict subclass is behaviorally identical — the
    tag lets the display extractors correlate the doc back to its
    ``tests/<folder>/procedure.json`` and serve the project-venv
    display SNAPSHOT (task #29) instead of asking the engine. Copies
    that lose the tag are asked of the engine.
    """

    _tpg_source_path: Path | None = None
    #: The snapshot entry its file was found fresh for (``display_snapshot.fresh_entry``): each of
    #: its domains served from it without looking at the file again.
    _tpg_entry: dict | None = None


def load_procedure_file(procedure_path: Path, files: FileCache | None = None) -> Any | None:
    """Load a procedure document from disk — the ONE place the GUI
    touches the on-disk serialization (Contract A envelope seam).

    The return value is an OPAQUE handle: GUI code must never
    subscript or key-read it — every content access goes through an
    extractor in this module (or the pack_parsers bridge), so the
    format and key layout stay wheel/pack-owned. Returns ``None``
    when the file is missing or unparseable; a syntactically valid
    but wrongly-shaped document is returned as-is so the pack
    validators can report it (``PROC_NOT_OBJECT`` etc.).

    *files*: the open project's cache — the file's text is read once
    until it changes; every call still parses a fresh document.
    """
    text = read(Path(procedure_path), files)
    error = None if isinstance(text, str) else text  # why it could not be read...
    if error is None:
        try:
            doc = json.loads(text)
        except json.JSONDecodeError as exc:
            error = exc  # ... or parsed
    if error is not None:
        # The GUI re-reads the same file many times per refresh — warn ONCE per (path,
        # content); a changed file warns again (task #40). The text read keys it: never a stat.
        key = (str(procedure_path), hashlib.sha256(str(text).encode()).hexdigest())
        if key not in _load_warned:
            _load_warned.add(key)
            logger.warning("Could not load procedure document %s: %s", procedure_path, error)
        return None
    if isinstance(doc, dict):
        tagged = _TaggedDoc(doc)
        tagged._tpg_source_path = Path(procedure_path)
        return tagged
    return doc


def procedure_from_bytes(data: bytes | None) -> Any | None:
    """A procedure document from *data*, a ``procedure.json``'s bytes held elsewhere than its
    test's folder (a release's: ``run_choice``) — never tagged with a path, so every extractor
    asks the engine of it, never the project's display snapshot of the test's files. None when
    there are none or they do not parse (logged)."""
    if data is None:
        return None
    try:
        return json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.warning("Could not load a procedure document: %s", exc)
        return None


def canonical_text_is_newer(procedure_json_path: Path) -> bool:
    """Return True when the canonical ``procedure_text.md`` has been
    edited after ``procedure.json`` was last compiled from it.

    ``procedure.json`` is a DERIVED artifact: the operator authors
    ``procedure_text.md`` in the Workflow Editor, which regenerates the
    JSON (and ``test.py``). When the text is saved but not regenerated,
    every JSON consumer (the Test Details description, codegen, the
    runner) silently reads a stale procedure. This is a PASSIVE staleness
    probe — it only compares mtimes, it never triggers a recompile.

    Stale ⇔ ``procedure_text.md`` exists next to ``procedure_json_path``
    AND its mtime is strictly newer than the JSON's. If the canonical
    text is absent there is nothing to compare → not stale. Any
    ``OSError`` while stat-ing either path is treated as not-stale so a
    transient filesystem hiccup never blocks the dialog.
    """
    json_path = Path(procedure_json_path)
    text_path = json_path.parent / "procedure_text.md"
    try:
        text_mtime = text_path.stat().st_mtime
    except OSError:
        # Canonical text absent (or unreadable) → nothing to compare.
        return False
    try:
        json_mtime = json_path.stat().st_mtime
    except OSError:
        return False
    return text_mtime > json_mtime


def _project_root(procedure_doc: Any, project_path: Path | None) -> Path | None:
    """The project whose engine extracts ``procedure_doc``: the caller's
    ``project_path`` or, failing that, the root the Contract-A tag names
    (``<project>/tests/<folder>/procedure.json``)."""
    if project_path is not None:
        return Path(project_path)
    source_path = getattr(procedure_doc, "_tpg_source_path", None)
    try:
        if source_path is not None and source_path.parents[1].name == "tests":
            return source_path.parents[2]
    except IndexError:
        pass
    return None


def _snapshot_domain(procedure_doc: Any, root: Path | None, key: str) -> Any:
    """Serve ``key`` from the project-venv display snapshot when the doc
    is correlatable and the entry is fresh; :data:`display_snapshot.MISS`
    otherwise (the caller then asks the project's engine).

    Correlation rides the Contract-A tag stamped by
    :func:`load_procedure_file`.
    """
    from . import display_snapshot

    source_path = getattr(procedure_doc, "_tpg_source_path", None)
    if source_path is None or root is None:
        return display_snapshot.MISS
    try:
        # Containment guard (cross-project safety): the tagged doc must be
        # <root>/tests/<folder>/procedure.json of THIS project, or we fall
        # back rather than risk serving another project's entry. Paths written
        # alike resolve alike: the filesystem is asked only when they differ.
        source = Path(source_path)
        if (len(source.parents) < 3 or source.parents[2] != Path(root)) and (
            source.resolve().parents[2] != Path(root).resolve()
        ):
            return display_snapshot.MISS
    except (IndexError, OSError):
        return display_snapshot.MISS
    entry = display_snapshot.fresh_entry(root, source_path, procedure_doc._tpg_entry)
    procedure_doc._tpg_entry = entry
    value = display_snapshot.entry_value(entry, key)
    if value is not display_snapshot.MISS:
        logger.debug("display %s for %s served from snapshot", key, source_path.parent.name)
    return value


def _on_gui_thread() -> bool:
    """True on the GUI (main) thread, where nothing asks the engine: an ask there
    would wait behind the display-snapshot sweep (the TOOLS engine takes one frame
    at a time) — a miss shows empty until the sweep fills it in."""
    return threading.current_thread() is threading.main_thread()


_skipped = threading.local()


def skipped_asks() -> int:
    """How many asks this thread skipped (the GUI thread's misses) so far: a value
    computed while it moved holds an empty that is no answer — never keep it."""
    return getattr(_skipped, "count", 0)


def may_ask_engine() -> bool:
    """Whether a worker may resolve an uncached procedure value on this thread."""
    if _on_gui_thread():
        _skipped.count = skipped_asks() + 1
        return False
    return True


def _ask_engine(
    root: Path | None, procedure_docs: list, keys: tuple[str, ...]
) -> list[dict[str, Any]]:
    """For each of ``procedure_docs``, ``{key: value}`` the project's TOOLS engine
    extracted (ONE ``extract`` op, with the extractors the bundle declares) — the
    app has no engine of its own. A key the engine could not run is absent; so is
    every key without a project, a reachable engine, or on the GUI thread. A validator
    the engine could not run, or ran without the bundle's packs, adds a finding saying
    why (one for all when they share the reason): a test it could not check is never
    shown clean."""
    from . import display_snapshot

    nothing: list[dict[str, Any]] = [{} for _ in procedure_docs]
    if root is None or not procedure_docs:
        return nothing
    if not may_ask_engine():
        return nothing
    spec = {
        "op": "extract",
        "project": str(root),
        "procedures": list(procedure_docs),
        "keys": list(keys),
    }
    out = display_snapshot.tools_answer(root, spec, logging.DEBUG)
    if not out.get("ok"):  # nothing extracted
        why = str(out.get("error") or "the project's engine did not answer")
        return [_unanswered(keys, why) for _ in procedure_docs]
    results = out.get("results")
    if not isinstance(results, list) or len(results) != len(procedure_docs):
        logger.debug("extract %s answered no result per document for %s", keys, root)
        why = "the project's engine answered no result for each test"
        return [_unanswered(keys, why) for _ in procedure_docs]
    answers = []
    for result in results:
        values = {
            key: display_snapshot.rehydrated(key, raw)
            for key, raw in (result.get("data") or {}).items()
        }
        answer = {key: value for key, value in values.items() if value is not display_snapshot.MISS}
        errors = result.get("errors") or {}
        for key, why in errors.items():
            if key not in VALIDATORS:
                logger.debug(
                    "extractor %r not run for %s: %s", key, root, why
                )  # e.g. one the bundle does not declare
                answer.setdefault(ENGINE_ERROR, f"{key}: {why}")
        _not_run(answer, {key: errors[key] for key in VALIDATORS if key in errors})
        answers.append(answer)
    return answers


#: In an answer of :func:`extract_batch`, why keys are absent: the engine's error (it failed, it
#: is not there), or an extractor's (``key: why``). Absent when it did not run at all.
ENGINE_ERROR = "engine error"


def _unanswered(keys: tuple[str, ...], why: str) -> dict[str, Any]:
    """One document's answer when the engine answered none: *why*, and a finding for its
    validators asked (a test it could not check is never shown clean)."""
    answer: dict[str, Any] = {ENGINE_ERROR: why}
    _not_run(answer, {key: why for key in VALIDATORS if key in keys})
    return answer


def _not_run(answer: dict[str, Any], failed: dict[str, str]) -> None:
    """A ``VALIDATOR_NOT_RUN`` finding in *answer* for the validators *failed* (``{key: why}``):
    one for all when they share the reason (the packs did not load)."""
    reasons = set(failed.values())
    groups = (
        [(list(failed), reasons.pop())]
        if len(reasons) == 1
        else [([k], w) for k, w in failed.items()]
    )
    for keys, why in groups:
        answer[keys[0]] = [
            *answer.get(keys[0], []),
            SimpleNamespace(
                code="VALIDATOR_NOT_RUN", message=f"{', '.join(keys)}: {why}", location=""
            ),
        ]


def _empty(key: str) -> Any:
    return None if key == "meta" else []


def _domain(procedure_doc: Any, project_path: Path | None, key: str) -> Any:
    """``key`` of ``procedure_doc``: from the display snapshot when it holds a
    fresh entry, else from the project's engine (off the GUI thread), else empty."""
    from . import display_snapshot

    root = _project_root(procedure_doc, project_path)
    value = _snapshot_domain(procedure_doc, root, key)
    if value is display_snapshot.MISS:
        value = _ask_engine(root, [procedure_doc], (key,))[0].get(key, _empty(key))
    return value


def extract_batch(
    procedure_docs: list, keys: tuple[str, ...], *, project_path: Path
) -> list[dict[str, Any]]:
    """``keys`` of every document, by ONE ask of the project's engine (never on the
    GUI thread): one ``{key: value}`` per document, a key not answered absent (no engine, a
    failed ask: the caller says so, never an empty list taken for "none"; :data:`ENGINE_ERROR`
    says why when the engine failed). The keys are the
    bundle's: a display key or one of :data:`VALIDATORS` (findings: ``.code``, ``.message``,
    ``.location``)."""
    return _ask_engine(Path(project_path), list(procedure_docs), tuple(keys))


def extract_equipment_requirements(
    procedure_doc: Any,
    *,
    project_path: Path | None = None,
) -> list[Any]:
    """Return one ``EquipmentRequirement`` per equipment entry (domain
    fields ``.id``, ``.type``, ``.subtype``, ``.channels``); ``[]`` when
    neither the snapshot nor the project's engine can answer."""
    return _domain(procedure_doc, project_path, "equipment")


#: The procedure validators a bundle declares, in the order findings are listed.
VALIDATORS = ("equipment_validate", "steps_validate", "expected_validate")


def extract_meta(
    procedure_doc: Any,
    *,
    project_path: Path | None = None,
) -> Any | None:
    """Return the procedure's meta summary as a duck-typed namespace carrying
    the PINNED wheel's fields (incl. the wheel-computed ``display_name``), or
    None when neither the snapshot nor the project's engine can answer.

    Domain fields (stable, duck-typed access): ``.id``,
    ``.description``, ``.board``, ``.requirement``, ``.format_version``,
    ``.rules_pack``, ``.pack_pins`` (each pack's ``<name>@<version>`` pin by its
    Meta key). Missing fields surface as empty strings, never None — keeps
    caller code free of None-handling.
    """
    return _domain(procedure_doc, project_path, "meta")


#: What :func:`kept_document` and :func:`kept_meta` keep a procedure's document and meta under,
#: in a ``FileCache``.
KEPT_DOCUMENT = "procedure document"
KEPT_META = "procedure meta"


def kept_document(procedure_path: Path, files: FileCache) -> Any | None:
    """:func:`load_procedure_file` through *files*, parsed once while *files* keeps it (one
    reading's, or the open project's: a change of its folder forgets it) — the opaque handle
    nobody changes, so every reader of that reading can share it."""
    return files.get_or_compute(
        KEPT_DOCUMENT, procedure_path, lambda path: load_procedure_file(path, files)
    )


def kept_meta(procedure_path: Path, files: FileCache, project_path: Path | None) -> Any | None:
    """:func:`extract_meta` of the procedure file at *procedure_path*, read through *files* and
    extracted once while *files* keeps it (:func:`kept_document`) — never kept when the
    extraction rode a skipped ask (the GUI thread's)."""
    skipped = skipped_asks()
    return files.get_or_compute(
        KEPT_META,
        procedure_path,
        lambda path: extract_meta(kept_document(path, files), project_path=project_path),
        keep=lambda: skipped_asks() == skipped,
    )


def extract_steps(
    procedure_doc: Any,
    *,
    project_path: Path | None = None,
) -> list[Any]:
    """Return one ``StepSummary`` per procedure step.

    Domain fields per item: ``.n`` (1-based), ``.text``, ``.op``,
    ``.is_block``, ``.media`` (tuple[MediaRef]), ``.source``. Block
    branches (for/if/alloc/table) become flat entries with
    ``is_block=True``; their nested body is NOT recursed.
    Empty list when neither the snapshot nor the project's engine can answer.
    """
    return _domain(procedure_doc, project_path, "steps")


def extract_expected(
    procedure_doc: Any,
    *,
    project_path: Path | None = None,
) -> list[Any]:
    """Return one ``ExpectedCriterion`` per expected[] entry.

    Domain fields per item: ``.text``, ``.media`` (tuple[MediaRef]).
    """
    return _domain(procedure_doc, project_path, "expected")


def extract_steps_as_dicts(
    procedure_doc: Any,
    *,
    project_path: Path | None = None,
) -> list[dict[str, Any]]:
    """JSON-friendly variant of :func:`extract_steps`.

    Report builders serialize ``test_data`` to JSON, so they can't
    hold the namespaces the engine's answers rehydrate into: this helper
    turns them back into the dicts the wheel emitted.
    """
    return [
        _domain_item_as_dict(s) for s in extract_steps(procedure_doc, project_path=project_path)
    ]


def extract_expected_as_dicts(
    procedure_doc: Any,
    *,
    project_path: Path | None = None,
) -> list[dict[str, Any]]:
    """JSON-friendly variant of :func:`extract_expected`. See
    :func:`extract_steps_as_dicts`."""
    return [
        _domain_item_as_dict(e) for e in extract_expected(procedure_doc, project_path=project_path)
    ]


def _domain_item_as_dict(item: Any) -> dict[str, Any]:
    """Domain object → JSON-friendly dict, for BOTH sources: wheel
    dataclasses (``asdict``) and snapshot-rehydrated SimpleNamespace
    duck-types (recursive ``vars``/tuple walk yielding the same shape)."""
    from dataclasses import asdict, is_dataclass

    if is_dataclass(item) and not isinstance(item, type):
        return asdict(item)
    return _plainify(item)


def _plainify(value: Any) -> Any:
    """SimpleNamespace → dict, tuple/list → list, scalars unchanged —
    the exact inverse of the snapshot store's rehydration."""
    if hasattr(value, "__dict__") and not isinstance(value, type):
        return {k: _plainify(v) for k, v in vars(value).items()}
    if isinstance(value, (list, tuple)):
        return [_plainify(v) for v in value]
    return value


def invalidate_caches() -> None:
    """Drop the cached export rows and every display snapshot.

    Called by ``bundle_registry.invalidate_caches`` after any library
    mutation (delete, import, re-install): a bundle mutation means the
    snapshot may have been swept with the WRONG pinned wheel (task #29).
    """
    _export_rows_cache.clear()
    from . import display_snapshot

    display_snapshot.invalidate_all()


@_dataclass(frozen=True)
class _ExportRowFallback:
    """Flat fallback rows for wheels predating extract_export_steps."""

    idx: str
    text: str
    media: tuple = ()
    depth: int = 0  # 0 at the top, +1 inside a block
    own: str | None = None  # readable text asked for: the test's own line
    #: Readable text: where the loop variables are in ``text`` (start, end), stars included.
    variables: tuple = ()


@_dataclass(frozen=True)
class ExportRows:
    """A procedure's export rows; with readable text, how many lines had no sentence and the
    person's sentences that did not fit their step (``{"from", "name", "set"}``); *refused*:
    why the engine took none of the person's sentences (the packs' alone were used)."""

    steps: list
    expected: list
    no_sentence: int = 0
    passed_over: tuple = ()
    refused: str = ""


@_dataclass(frozen=True)
class _ExportMediaView:
    """Media ref deserialized from the project-venv export_rows op."""

    component: Any
    pin: Any
    caption: str
    is_tp: bool = False
    type: str = "image"


def _rows_from_dicts(rows: list) -> list[_ExportRowFallback]:
    out: list[_ExportRowFallback] = []
    for r in rows or []:
        media = tuple(
            _ExportMediaView(
                component=m.get("component"),
                pin=m.get("pin"),
                caption=m.get("caption", ""),
                is_tp=bool(m.get("is_tp")),
                type=m.get("type", "image"),
            )
            for m in (r.get("media") or [])
        )
        out.append(
            _ExportRowFallback(
                idx=r.get("idx", ""),
                text=r.get("text", ""),
                media=media,
                depth=r.get("depth", 0),
                own=r.get("own"),
                variables=tuple(r.get("variables") or ()),
            )
        )
    return out


def _export_rows(answer: dict, refused: str) -> ExportRows:
    """The engine's answer for one procedure."""
    return ExportRows(
        _rows_from_dicts(answer.get("steps")),
        _rows_from_dicts(answer.get("expected")),
        answer.get("no_sentence", 0),
        tuple(answer.get("passed_over") or ()),
        refused,
    )


# Export rows are computed in the PROJECT VENV (the only environment
# guaranteed to have every bundle pack importable — in the GUI process
# every pack's ops (psu/eload/scope, ...) render blank when the pack packages are
# absent). One batched subprocess spawn per export run via
# prime_export_rows(), which drops what an earlier export kept: a document is never
# written with rows it did not ask for. Per-procedure calls hit the cache.
# A value of None records a failed ask (old wheel without export_rows), so it is
# not re-spawned per row; invalidate_caches() clears successes and failures alike.
_export_rows_cache: dict[tuple, ExportRows | None] = {}


def _export_cache_key(
    procedure_doc: Any, project_path: Path | None, wording: Wording | None
) -> tuple:
    try:
        digest = hashlib.sha1(
            json.dumps(procedure_doc, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
    except Exception:
        digest = str(id(procedure_doc))
    from . import display_snapshot

    bundle = project_path and display_snapshot.kept_bundle_key(project_path)
    return (str(project_path), bundle, digest, wording and wording.key)


def _ask_export_rows(
    project_path: Path, wording: Wording | None, **asked: Any
) -> tuple[dict[str, Any], str]:
    """The project engine's ``export_rows`` for *asked*, in *wording* (None: the tests' own
    lines). A set of the person's the engine refuses never costs the document: asked again
    with the packs' sentences alone, and why it was refused is the second answer."""
    from . import display_snapshot

    def ask(sets: tuple) -> dict[str, Any]:
        spec = {"op": "export_rows", **asked}
        if wording is not None:
            spec["wording"] = {"language": wording.language, "sets": list(sets)}
        return display_snapshot.tools_answer(
            project_path,
            spec,
            logging.INFO,
            fresh=True,  # an exported document: never from a superseded engine
        )

    sets = wording.sets if wording is not None else ()
    out = ask(sets)
    for given in sets:  # the engine names the set it refuses, then the file and the step
        _, named, why = str(out.get("error") or "").partition(f"{given['name']}, wording.")
        if named:
            return ask(()), f"wording.{why}"
    return out, ""


def prime_export_rows(
    procedures: list,
    *,
    project_path: Path | None = None,
    wording: Wording | None = None,
) -> bool:
    """One batched project-venv call filling the export-row cache for *procedures*, their lines
    in the sentences of *wording* (None: their own text); rows kept from before go, answered or
    not. Returns True when primed; False means callers will resolve per-procedure (the engine,
    then flat)."""
    if project_path is None or not procedures:
        return False
    out, refused = _ask_export_rows(project_path, wording, procedures=list(procedures))
    # After the ask, which looked at the bundle again: its keys are the ones read from now on.
    keys = [_export_cache_key(proc, project_path, wording) for proc in procedures]
    for key in keys:
        _export_rows_cache.pop(key, None)
    results = out.get("results", []) if out.get("ok") else []
    if len(results) != len(procedures):
        return False
    for key, res in zip(keys, results):
        _export_rows_cache[key] = _export_rows(res, refused)
    return True


def _export_rows_for(
    procedure_doc: Any,
    project_path: Path | None,
    wording: Wording | None = None,
) -> ExportRows | None:
    key = _export_cache_key(procedure_doc, project_path, wording)
    if key in _export_rows_cache:
        return _export_rows_cache[key]
    if project_path is None:
        return None
    out, refused = _ask_export_rows(project_path, wording, procedure_json=procedure_doc)
    result = _export_rows(out, refused) if out.get("ok") else None
    _export_rows_cache[key] = result
    return result


#: Why a document would not hold every line of a procedure (:func:`export_gap`), as the user
#: reads it.
ENGINE_SILENT = "The project's engine did not give the steps"
LINE_NOT_WRITTEN = "A step or an Expected line cannot be written"


def export_gap(
    procedure_doc: Any, *, project_path: Path | None = None, wording: Wording | None = None
) -> str:
    """Why the export rows of *procedure_doc* would leave something out of a document, "" when
    they hold every line: the engine did not answer (the flat view of
    :func:`extract_export_steps` has no step inside a block), or it gave an empty row (its
    answer for a line it cannot write, a whole block included). With *wording*, the test's own
    line is looked at: a line with no sentence is written all the same."""
    rows = _export_rows_for(procedure_doc, project_path, wording)
    if rows is None:
        return ENGINE_SILENT
    texts = (row.text if row.own is None else row.own for row in (*rows.steps, *rows.expected))
    return "" if all(text.strip() for text in texts) else LINE_NOT_WRITTEN


def wording_gaps(
    procedures: list, *, project_path: Path | None, wording: Wording
) -> tuple[int, tuple[dict, ...], str]:
    """How many lines of *procedures* had no sentence in *wording* (written as their own text),
    the person's sentences that did not fit their step, each once, and why the engine took none
    of the person's sentences ("" when it did)."""
    found = [_export_rows_for(doc, project_path, wording) for doc in procedures]
    rows = [r for r in found if r is not None]
    passed: list[dict] = []
    for sentence in (s for r in rows for s in r.passed_over):
        if sentence not in passed:
            passed.append(sentence)
    refused = next((r.refused for r in rows if r.refused), "")
    return sum(r.no_sentence for r in rows), tuple(passed), refused


def extract_export_steps(
    procedure_doc: Any,
    *,
    project_path: Path | None = None,
    wording: Wording | None = None,
) -> list[Any]:
    """Full-fidelity step rows for document export: blocks (for/table/
    alloc) expanded to every canonical line, macro preamble included; written in the
    sentences of *wording* (None: the test's own lines).

    Resolution order: the project's engine (all packs importable → every
    op renders), then the flat :func:`extract_steps` view (lossy)."""
    venv_rows = _export_rows_for(procedure_doc, project_path, wording)
    if venv_rows is not None:
        return venv_rows.steps
    return [
        _ExportRowFallback(idx=str(s.n), text=s.text, media=s.media)
        for s in extract_steps(procedure_doc, project_path=project_path)
    ]


def extract_export_expected(
    procedure_doc: Any,
    *,
    project_path: Path | None = None,
    wording: Wording | None = None,
) -> list[Any]:
    """Full-fidelity expected rows for document export (criterion
    blocks expanded). Same resolution order as
    :func:`extract_export_steps`."""
    venv_rows = _export_rows_for(procedure_doc, project_path, wording)
    if venv_rows is not None:
        return venv_rows.expected
    return [
        _ExportRowFallback(idx="", text=c.text, media=c.media)
        for c in extract_expected(procedure_doc, project_path=project_path)
    ]
