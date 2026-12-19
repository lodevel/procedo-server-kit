"""Resolve the selected procedure's instruments and apply this PC's bench settings.

A text test's rows come from its procedure.json; a code test's from the instruments its loaded
test plugs (:mod:`code_instruments`), each a row as a text test's: its pack's defaults, the
test's shared ``equipment.json`` and this PC's values over them. A code test's instrument has
the Manual | Remote switch only when its driver asks the operator itself in Manual
(``device_declarations.has_switch``)."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from . import (
    bench_values,
    code_instruments,
    device_declarations,
    equipment_settings,
    file_cache,
    pack_extractors,
    python_ast,
    run_provenance,
    test_format,
)
from .display_snapshot import kept_bundle_key, tools_answer

_FIELDS = ("pack", "type", "subtype")
_CACHE_KEY = "resolved equipment"
_CODE_FILES = "code test files"
_NOT_RESOLVED = "The engine did not resolve the equipment."
_GENERATION_MARKER = re.compile(r"^PROCEDURE_SHA256 = ['\"]([a-f0-9]{64})['\"]\r?$", re.MULTILINE)


def generated_sha256(source: str) -> str:
    """The procedure identity stamped by structured codegen."""
    if marker := _GENERATION_MARKER.search(source):
        return marker[1]
    raise OSError("test.py has no procedure fingerprint. Regenerate the test.")


def settings_from_documents(docs: Mapping[str, bytes]) -> dict | None:
    """Selected overrides, or None for a definition produced before structured generation."""
    data = docs.get(equipment_settings.FILE)
    if data is not None:
        return equipment_settings.decode(data)
    _require_sidecar(docs.get("test.py", b"").decode("utf-8", errors="replace"))
    return None


def _require_sidecar(source: str) -> None:
    if _GENERATION_MARKER.search(source):
        raise OSError("equipment.json is missing. Restore it or regenerate the test.")


def for_documents(
    project_root: Path,
    test_dir: Path,
    procedure: Any,
    settings: dict,
    *,
    procedure_sha256: str | None = None,
) -> dict[str, dict]:
    """Resolve the selected definition on a worker; its compatible local bindings follow it."""
    answer = _answer(project_root, procedure, settings, procedure_sha256)
    return _bind(project_root, test_dir, answer)


def resolved(project_root: Path, procedure: Any, settings: dict | None = None) -> dict[str, dict]:
    """The rows of *procedure* as its packs and *settings* give them, their declarations read,
    with no test's values over them: a draft that is no test (the Bench Sandbox's). On a
    worker."""
    return _declared(project_root, _resolved(_answer(project_root, procedure, settings, None)))


def for_code_documents(project_root: Path, test: str, docs: Mapping[str, bytes]) -> dict[str, dict]:
    """The rows of the code test *test* for its files *docs* (``run_provenance.code_documents``:
    those that run, a release's too): the instruments they plug, its shared settings their
    ``equipment.json``; on a worker."""
    request = _code_request(project_root, docs, kept_bundle_key(project_root))
    answer = tools_answer(project_root, {"op": "bench_inventory", **request})
    return _bind(project_root, Path(project_root, "tests", test), answer, code=True)


def _code_request(project_root: Path, docs: Mapping[str, bytes], bundle: tuple) -> dict:
    data = docs.get(equipment_settings.FILE)  # its shared settings are optional
    return {
        "instruments": code_instruments.of(project_root, docs, bundle),
        "settings": None if data is None else equipment_settings.decode(data),
    }


def check_generation(project_root: Path, procedure: Any, settings: dict, source: str) -> None:
    """Refuse publishing generated Python with a different procedure or invalid settings."""
    rows = _resolved(_answer(project_root, procedure, settings, generated_sha256(source)))
    if rows and (error := device_declarations.resolve(project_root, rows.values())):
        raise OSError(error)
    verify_rendered(project_root, source, rows)
    bench_values.apply_constants(source, constants(rows, project_root=project_root), strict=True)


def verify_rendered(project_root: Path, source: str, rows: Mapping) -> None:
    """Keep the rendered device topology and safe-off coverage aligned with the selected rows."""
    try:
        generated = dict(python_ast.inventory(source))
    except (SyntaxError, ValueError) as exc:
        raise OSError("the generated test.py's equipment could not be read; regenerate it") from exc
    if {eid: identity(row) for eid, row in generated.items()} != {
        eid: identity(row) for eid, row in rows.items()
    }:
        raise OSError("the generated test.py's equipment differs from the procedure; regenerate it")
    for eid, row in rows.items():
        decl = device_declarations.declaration(project_root, row)
        name = device_declarations.off_channels_setting(decl)
        if name and not set(generated[eid].get(name) or ()) <= set(row.get(name) or ()):
            raise OSError(f"{eid}'s safe-off channels changed; regenerate the test.")


def _answer(project_root, procedure, settings, procedure_sha256):
    spec = {"op": "bench_inventory", "procedure": procedure, "settings": settings}
    if procedure_sha256 is not None:
        spec["with_procedure_sha256"] = True
    answer = tools_answer(project_root, spec)
    if (
        answer.get("ok")
        and procedure_sha256 is not None
        and answer.get("procedure_sha256") != procedure_sha256
    ):
        raise OSError("test.py was generated from a different procedure.json. Regenerate the test.")
    return answer


def _resolved(answer: Mapping) -> dict[str, dict]:
    if not answer.get("ok"):
        raise OSError(answer.get("error") or _NOT_RESOLVED)
    return answer["inventory"]


def _bind(
    project_root: Path, test_dir: Path, answer: Mapping, *, code: bool = False
) -> dict[str, dict]:
    rows = _declared(project_root, _resolved(answer))
    if not rows:
        return rows
    kept = bench_values.project_values(project_root).get(test_dir.name)
    return _overlay(project_root, rows, kept if isinstance(kept, dict) else {}, code=code)


def _declared(project_root: Path, rows: dict[str, dict]) -> dict[str, dict]:
    """*rows* once their devices' declarations are read (OSError: they could not be)."""
    if rows and (error := device_declarations.resolve(project_root, rows.values())):
        raise OSError(error)
    return rows


def _overlay(
    project_root: Path, rows: dict[str, dict], kept: Mapping, *, code: bool = False
) -> dict:
    bindings = kept.get(bench_values.BINDINGS)
    if not isinstance(bindings, dict):
        return rows
    for eid, bench in rows.items():
        bind = identity(bench)
        decl = device_declarations.declaration(project_root, bench)
        prefix = bench_values.constant_prefix(eid)
        for field in _names(decl, local_only=True, code=code):
            name = f"{prefix}_{field.upper()}"
            if (
                bindings.get(name) == list(bind)
                and name in kept
                and (field != "remote" or isinstance(kept[name], bool))
            ):
                bench[field] = kept[name]
    return rows


def identity(row: Mapping) -> tuple[str, str, str]:
    return tuple(row.get(field) or "" for field in _FIELDS)


def _names(decl: Mapping | None, *, local_only: bool, code: bool = False) -> list[str]:
    names = [
        setting["name"]
        for setting in (decl or {}).get("settings", ())
        if not local_only or setting.get("keep") == "pc"
    ]
    if device_declarations.has_switch(decl, code=code):
        names.append("remote")
    return names


def constants(
    rows: Mapping, *, project_root: Path, local_only: bool = False, code: bool = False
) -> dict[str, Any]:
    """The named fields used by the executable copy and by the equipment editor (*code*: a code
    test's rows)."""
    return {
        constant: value
        for constant, _eid, value in named_fields(
            rows, project_root=project_root, local_only=local_only, code=code
        )
    }


def named_fields(
    rows: Mapping, *, project_root: Path, local_only: bool = False, code: bool = False
):
    """The constant name, equipment ID and value of each declared setting in the inventory
    (*code*: a code test's rows)."""
    for eid, row in rows.items():
        decl = device_declarations.declaration(project_root, row)
        prefix = bench_values.constant_prefix(eid)
        for name in _names(decl, local_only=local_only, code=code):
            if name in row:
                yield f"{prefix}_{name.upper()}", eid, row[name]


def for_script(script: Path, files: file_cache.FileCache | None = None) -> dict[str, dict] | None:
    """The structured inventory for a draft — a text test's ``test.py``, a code test's
    ``openhtf/test.py``. None identifies unmigrated tests."""
    if not (_is_text_script(script) or is_code_script(script)):
        return None
    if files is not None and (cached := files.get((_CACHE_KEY, script), ...)) is not ...:
        return _rows(cached)
    if not pack_extractors.may_ask_engine():
        return None
    answered: dict = {}  # what the sweep would keep, kept the same (an edit's read: no sweep)
    again: dict = {}  # what it asks again: its reason raised, kept nowhere

    def compute(missing: list[Path]) -> dict:
        root = test_format.test_dir_of(script).parents[1]
        answered.update(_resolve(root, missing, files, again))
        return answered

    if files is None:
        compute([script])
    else:
        files.compute_missing(_CACHE_KEY, [script], compute)
        if (kept := files.get((_CACHE_KEY, script), ...)) is not ...:
            return _rows(kept)
    return _rows(answered[script] if script in answered else again[script])


def _rows(kept: Any) -> dict[str, dict] | None:
    """A kept answer: its rows, or the OSError kept in their place raised (an engine that did
    not answer: asked again by the sweep; a load that failed: until its files change)."""
    if isinstance(kept, OSError):
        raise kept
    return kept


def unknown(script: Path, files: file_cache.FileCache) -> str | None:
    """Why the code test *script*'s instruments are not known: what its load said, "" while it
    was not read yet; None when they are. Never reads: what *files* keeps (the GUI thread)."""
    rows = files.get((_CACHE_KEY, script), ...)
    if rows is ...:
        return ""
    return str(rows) if isinstance(rows, OSError) else None


def _unanswered(value: Any) -> bool:
    """A kept answer that is the engine not answering a code test's load: asked again by the
    sweep (a load that failed is the test's, kept until its files change)."""
    return isinstance(value, code_instruments.Unanswered)


def _is_text_script(path: Path) -> bool:
    return path.name == "test.py" and path.parent.parent.name == "tests"


def is_code_script(path: Path) -> bool:
    """Whether *path* is a code test's ``openhtf/test.py``."""
    folder = path.parent
    return (
        path.name == "test.py"
        and folder.name == test_format.CODE_DIR
        and folder.parent.parent.name == "tests"
    )


def _request(path: Path, files: file_cache.FileCache | None) -> dict | None:
    """What the engine is asked of the text test of *path*."""
    test_dir = test_format.test_dir_of(path)
    content = file_cache.read(test_dir / equipment_settings.FILE, files)
    if isinstance(content, FileNotFoundError):
        source = file_cache.read(path, files)
        if isinstance(source, str):
            _require_sidecar(source)
        return None
    document = pack_extractors.load_procedure_file(path.with_name("procedure.json"), files)
    if document is None:
        raise OSError("The procedure.json could not be read.")
    return {"procedure": document, "settings": _settings(content)}


def _code_documents(
    test_dir: Path,
    files: file_cache.FileCache | None,
    reading: run_provenance.Reading | None = None,
) -> dict[str, bytes]:
    """A code test's files as its run reads them, read once while *files* keeps them (its
    folder's change forgets them, as a change of ``functions/`` does: ``files_changed``);
    *reading*: the one the display's sweep reads every code test through (a ``functions/`` file
    they share read once)."""

    def read(folder: Path) -> dict[str, bytes]:
        return run_provenance.code_documents(folder.parent.parent, folder.name, reading)

    return read(test_dir) if files is None else files.get_or_compute(_CODE_FILES, test_dir, read)


def read_code_test(script: Path, reading: run_provenance.Reading) -> file_cache.FileCache:
    """*reading*'s cache (``Reading.files``) after the files of the code test whose script is
    *script* were read through it, kept there as a load of its instruments takes them: neither
    that load nor a later use of *reading* (Test details' release state) reads them again. One
    that cannot be read is read again by that load, which says why."""
    test_dir = test_format.test_dir_of(script)
    try:
        documents = _code_documents(test_dir, None, reading)
    except OSError:
        documents = None
    files = reading.files()
    if documents is not None:
        files.get_or_compute(_CODE_FILES, test_dir, lambda _dir: documents)
    return files


def _settings(content: str | OSError | ValueError) -> dict:
    """A test's ``equipment.json`` as read (``file_cache.read``), decoded; OSError when it
    cannot be read."""
    if not isinstance(content, str):
        raise OSError(f"{equipment_settings.FILE} cannot be read: {content}")
    return equipment_settings.decode(content.encode("utf-8"))


def _resolve(
    root: Path, missing: list[Path], files: file_cache.FileCache | None, again: dict | None = None
) -> dict:
    """The structured rows of each of *missing* (scripts of the project *root*) in one engine
    request: what a read keeps, the sweep's (:func:`prefetch`) and a worker's (:func:`for_script`)
    alike — its rows; or an OSError its test gave (a code test's load, a file that cannot be
    read, an item the engine refused), kept until its files change; a path the engine did not
    answer, or whose declarations it could not resolve, left out: asked again (its reason, an
    OSError, put in *again*)."""
    found, requests, documents = {}, {}, {}
    code = [path for path in missing if is_code_script(path)]
    # the bundle's key read once for every code test, their files through one reading (a
    # functions/ file they share read once), before their loads, in parallel
    bundle = kept_bundle_key(root) if code else None
    reading = run_provenance.Reading()
    for path in code:
        try:
            documents[path] = _code_documents(test_format.test_dir_of(path), files, reading)
        except OSError as exc:
            found[path] = exc
    missing = [path for path in missing if path not in found]

    def read(path: Path) -> None:
        try:
            if path in documents:
                request = _code_request(root, documents[path], bundle)
            else:
                request = _request(path, files)
            if request is not None:
                requests[path] = request
            else:
                found[path] = None
        except OSError as exc:
            found[path] = exc

    file_cache.in_parallel(read, missing)
    if not requests:
        return found
    answer = tools_answer(root, {"op": "bench_inventory", "items": list(requests.values())})
    reason = None if answer.get("ok") else answer.get("error") or _NOT_RESOLVED
    if reason is None:
        answers = dict(zip(requests, answer["inventories"], strict=True))
        inventories = {p: item["inventory"] for p, item in answers.items() if item.get("ok")}
        reason = device_declarations.resolve(
            root, (row for rows in inventories.values() for row in rows.values())
        )
    if reason:
        if again is not None:
            again.update((path, OSError(reason)) for path in requests)
        return found
    overrides = bench_values.project_values(root)
    for path, item in answers.items():
        if item.get("ok"):
            rows = inventories[path]
            kept = overrides.get(test_format.test_dir_of(path).name)
            kept = kept if isinstance(kept, dict) else {}
            found[path] = _overlay(root, rows, kept, code=is_code_script(path))
        else:
            found[path] = OSError(item.get("error") or _NOT_RESOLVED)
    return found


def prefetch(root: Path, paths: Iterable[Path], files: file_cache.FileCache) -> None:
    """Resolve the project's structured rows in one engine request during the display sweep. A
    code test's load the engine did not answer is kept (the window shows it) and asked again."""
    files.compute_missing(
        _CACHE_KEY,
        (path for path in paths if _is_text_script(path) or is_code_script(path)),
        lambda missing: _resolve(root, missing, files),
        again=_unanswered,
    )
