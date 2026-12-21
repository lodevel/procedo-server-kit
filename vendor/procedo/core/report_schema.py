"""Data-driven report field schema — load + validate + materialize defaults.

A ``schema.json`` of kind ``"tool"`` is a **report tool's** manifest instead (:data:`TOOL`): a
program Procedo runs to write a report in a format of its own, with the arguments the user fills
in before it runs. It has no template and no fields; :func:`validate_schema` checks it against
:data:`TOOL_KEYS` and :data:`ARGUMENT_OPTIONS`, the tables its help describes key by key
(``ai_kit/reference/report_tools.md``).

A **report package** is a Word template plus a ``schema.json`` sitting beside it.
The schema declares the editable doc-metadata fields (scalars, records, lists) and
the package identity (``package_id`` / ``package_version`` / ``template`` — the
template file name it belongs to). The built-in package lives in
``packages/builtin/procedo/exports/word_export/`` and reproduces the historical hardcoded
``word_export.create_default_sidecar`` field set exactly (golden-tested).

Resolution: :func:`load_schema_for_template` looks for ``<stem>.schema.json`` then
``schema.json`` next to the template; a sibling that names a different template is
ignored (warning) and the built-in schema is used. Field VALUES stay per-output in
the export sidecar (the "manifest"), which is stamped with ``report_package``
(:func:`package_ref`) so a later load can detect a package mismatch.
"""

from __future__ import annotations

import json
import logging
import math
import re
from datetime import date
from pathlib import Path, PurePath
from typing import Any

from . import library_entry

log = logging.getLogger(__name__)

SCALAR, RECORD, LIST = "scalar", "record", "list"

# The manifest format version. A schema may declare it under "$schema"; absent
# means v1 (compatibility with pre-versioning packages). Any other value is
# rejected so a future v2 manifest fails loudly instead of half-rendering.
SCHEMA_VERSION = "report-schema-v1"

#: The names the render contexts write over the fields: ``report_export``'s Word and Markdown
#: contexts, and the Markdown export's ``scenario`` (a test pins them to the contexts).
RENDERED_KEYS = frozenset(
    {"tests", "sections", "steps_as_sentences", "total_equipment", "scenario"}
)
#: The export settings kept beside the fields in the sidecar.
SETTINGS_KEYS = frozenset(
    {"report_package", "jpeg_images", "include_images", "alphabetical_order", "show_titles"}
)
# Engine-owned keys a user schema may NOT declare (execution payload + plumbing).
RESERVED_KEYS = RENDERED_KEYS | SETTINGS_KEYS

# What the validator accepts, each set once: the form uses the same sets, and the help describes
# each value (tests/test_template_authoring_help.py reads these).
FIELD_TYPES = (SCALAR, RECORD, LIST)
ITEM_TYPES = (SCALAR, RECORD)  # a list's item
KINDS = ("docx", "markdown", "html")
CARDINALITY_MODES = ("growable", "fixed")
STRETCH_VALUES = (0, 1)  # bool is an int: False/True pass as 0/1
# Presentation hints that must be strings when present.
TEXT_HINTS = ("label", "group", "placeholder", "default")
#: A default that is today's date (DD/MM/YYYY) when the value is made; any other is the text.
TODAY = "today"

#: The options a field may have, and the places of a manifest where the form uses each: one
#: given anywhere else is refused, never ignored in silence (the form tests each one).
OPTIONS = ("label", "group", "placeholder", "default", "stretch", "width")
OPTIONS_USED = {
    "text": {"label", "group", "placeholder", "default"},
    "record": {"label", "group"},
    "list of texts": {"label", "group", "placeholder"},  # placeholder: the boxes' hint
    "list of records": {"label", "group"},
    "sub-field": {"label", "placeholder", "default"},  # of a record, of a fixed list's rows
    "column": {"label", "default", "stretch", "width"},  # of a growable list of records
}

#: What a template reads as ``{{ key }}`` (``{{ field.key }}``): a name, not one of Jinja's words
#: and, for a sub-field, not one of a dict's own (``{{ owner.items }}`` is the dict's method).
_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*")  # "_..." is Python's own (``__class__``)
_JINJA_WORDS = frozenset(
    {"and", "or", "not", "in", "is", "if", "else", "for", "true", "false", "none",
     "True", "False", "None"}
)  # fmt: skip
_DICT_NAMES = frozenset(name for name in dir(dict) if not name.startswith("_"))


_TOOL_SPEC = library_entry.KINDS[library_entry.REPORT_TOOL]
#: A report tool's ``kind``: a program Procedo runs, not a template it draws.
(TOOL,) = _TOOL_SPEC.schema_kinds
#: Every key a report tool's ``schema.json`` may have, and whether it is required; any other is
#: refused (a note of the author's starts with ``$``). Publishing writes the last two
#: (:mod:`library_entry`).
TOOL_KEYS = {
    "$schema": False, "kind": True, "package_id": True, "package_version": True, "title": False,
    "description": False, "entry": True, "output": True, "arguments": True,
    _TOOL_SPEC.hash_field: False, _TOOL_SPEC.size_field: False,
}  # fmt: skip
#: Entries refused: cmd and PowerShell read the arguments again, so a value would not arrive
#: as it was typed.
REFUSED_ENTRIES = (".bat", ".cmd", ".ps1")
#: A tool's ``output``: the extension of the file it writes, a dot and no path.
_OUTPUT = re.compile(r"\.[A-Za-z0-9]+(?:\.[A-Za-z0-9]+)*")
#: The types of a tool's arguments, each with the keys it takes besides
#: :data:`ARGUMENT_COMMON`: a key given to another type is refused, never ignored. ``required``
#: is a text's or a file's only: the other types always have a value.
ARGUMENT_OPTIONS = {
    "text": ("default", "required", "placeholder"),
    "number": ("default", "min", "max", "decimals"),
    "choice": ("default", "choices"),
    "yes_no": ("default",),
    "file": ("required", "filter"),
}
ARGUMENT_TYPES = tuple(ARGUMENT_OPTIONS)
#: The keys every argument has (``help`` optional).
ARGUMENT_COMMON = ("key", "label", "type", "help")
#: An argument's ``key``: what the tool reads after ``--``.
_ARGUMENT_KEY = re.compile(r"[A-Za-z][A-Za-z0-9_-]*")


class SchemaError(ValueError):
    """A report schema is structurally malformed."""


def builtin_package_dir() -> Path:
    """The built-in Word report package: the app package's ``exports/word_export/``
    holding the Word template and its ``schema.json`` side by side. Served
    directly from the app tier by ``export_packages`` discovery — never copied
    into projects."""
    from .package_store import app_package_root

    return app_package_root() / "exports" / "word_export"


def builtin_schema_path() -> Path:
    """Built-in report schema location (inside :func:`builtin_package_dir`)."""
    return builtin_package_dir() / "schema.json"


def builtin_template_path() -> Path:
    """The built-in package's Word template, named by its schema's ``template`` key."""
    return builtin_package_dir() / load_builtin_schema()["template"]


def load_schema(path: Path) -> dict:
    return schema_of(Path(path).read_bytes())


def schema_of(data: bytes) -> dict:
    """The package schema a ``schema.json`` holding *data* declares, validated."""
    schema = json.loads(data.decode("utf-8"))
    validate_schema(schema)
    return schema


def schema_candidates_for_template(template_path: Path) -> list[Path]:
    """Where a template's package schema may sit, most specific first:
    ``<stem>.schema.json`` (several packages can share one folder, e.g. a
    project's ``config/templates/exports/``) then the plain ``schema.json``."""
    tp = Path(template_path)
    return [tp.with_name(f"{tp.stem}.schema.json"), tp.with_name("schema.json")]


def schema_path_for_template(template_path: Path) -> Path | None:
    """The schema file that belongs to *template_path*, or None when the
    template ships without one (legacy) or its sibling names another template."""
    name = Path(template_path).name
    for cand in schema_candidates_for_template(template_path):
        if not cand.is_file():
            continue
        try:
            declared = json.loads(cand.read_text(encoding="utf-8")).get("template")
        except (OSError, ValueError, AttributeError) as exc:
            log.warning("Ignoring unreadable report schema %s: %s", cand, exc)
            continue
        if declared == name:
            return cand
        log.warning("Ignoring report schema %s: it belongs to %r, not %r", cand, declared, name)
    return None


def load_schema_for_template(template_path: Path, fallback: Path | None = None) -> dict:
    """Load the package schema for *template_path*; legacy templates (no matching
    sibling schema) use *fallback* or the built-in schema. Raises ``SchemaError``
    only for a sibling that is present, matching, and malformed."""
    sibling = schema_path_for_template(template_path)
    if sibling is not None:
        return load_schema(sibling)
    if fallback is not None:
        return load_schema(fallback)
    return load_builtin_schema()


def load_builtin_schema() -> dict:
    return load_schema(builtin_schema_path())


def package_ref(schema: dict, source: str = "") -> dict:
    """``{"id", "version"}`` identity of a schema's report package, and ``source`` when
    known (where it comes from: ``export_packages.source_of``) — what the export sidecar
    (manifest) records under ``report_package`` so a later load can spot a mismatch against
    the template's current package (``export_packages.stamped_by_another``)."""
    ref = {"id": schema["package_id"], "version": schema["package_version"]}
    return {**ref, "source": source} if source else ref


# ---------------------------------------------------------------------------
#  Validation (the built-in must be perfect; package schemas validate fail-soft
#  at a higher layer — the caller drops a bad field and warns, never blanks the form)
# ---------------------------------------------------------------------------


def validate_schema(schema: dict) -> None:
    if not isinstance(schema, dict):
        raise SchemaError(f"schema must be a JSON object, got {type(schema).__name__}")
    _refuse_null(schema, ("$schema", "title", "kind"), "schema")
    version = schema.get("$schema")
    if version is not None and version != SCHEMA_VERSION:
        raise SchemaError(
            f"unsupported schema version {version!r} (expected {SCHEMA_VERSION!r}; absent means v1)"
        )
    if schema.get("kind") == TOOL:
        _validate_tool(schema)
        return
    for key in ("package_id", "package_version", "template"):
        value = schema.get(key)
        if not isinstance(value, str) or not value.strip():
            raise SchemaError(f"schema.{key} must be a non-empty string")
    # Optional export-package keys (see export_packages): display title + render kind.
    title = schema.get("title")
    if title is not None and (not isinstance(title, str) or not title.strip()):
        raise SchemaError("schema.title must be a non-empty string when present")
    kind = schema.get("kind")
    if kind is not None and kind not in KINDS:
        raise SchemaError(f"schema.kind must be 'docx', 'markdown' or 'html', got {kind!r}")
    fields = schema.get("fields")
    if not isinstance(fields, list):
        raise SchemaError("schema.fields must be a list")
    # The HTML pipeline computes its context from test results and never
    # consumes fields — a fields-bearing html manifest is a silent trap.
    if kind == "html" and fields:
        raise SchemaError("schema.fields must be [] for kind 'html' (fields are never rendered)")
    seen: set[str] = set()
    for f in fields:
        _validate_field(f, seen)


def _validate_tool(schema: dict) -> None:
    """A report tool's manifest: :data:`TOOL_KEYS` and nothing else, its entry, its output and
    its arguments. Where its entry lies (inside its folder, a file) is the load's
    (``export_packages.load_report_tool``): it needs the folder."""
    for key in schema:
        if key in ("template", "fields"):
            raise SchemaError(f"schema: a report tool runs its entry, it has no {key}")
        if key not in TOOL_KEYS and not key.startswith("$"):
            raise SchemaError(f"schema: {key} is not a key of a report tool (a note starts with $)")
    _refuse_null(schema, TOOL_KEYS, "schema")
    for key in (key for key, needed in TOOL_KEYS.items() if needed and key != "arguments"):
        if not _text(schema.get(key)):
            raise SchemaError(f"schema.{key} must be a non-empty string")
    for key in ("title", "description"):
        if key in schema and not _text(schema[key]):
            raise SchemaError(f"schema.{key} must be a non-empty string when present")
    sha = schema.get(_TOOL_SPEC.hash_field)
    if sha is not None and not (isinstance(sha, str) and library_entry.SHA_HEX.fullmatch(sha)):
        raise SchemaError(f"schema.{_TOOL_SPEC.hash_field} must be 64 lower-case hex digits")
    size = schema.get(_TOOL_SPEC.size_field)
    if size is not None and (isinstance(size, bool) or not isinstance(size, int) or size < 0):
        raise SchemaError(f"schema.{_TOOL_SPEC.size_field} must be a whole number >= 0")
    entry = schema["entry"]
    if PurePath(entry).suffix.lower() in REFUSED_ENTRIES:
        raise SchemaError(
            f"schema.entry {entry!r}: a .bat, .cmd or .ps1 file cannot be a tool's entry, since "
            "cmd and PowerShell read the arguments again: use a .py or an .exe"
        )
    if not _OUTPUT.fullmatch(schema["output"]):
        raise SchemaError(
            f"schema.output {schema['output']!r} must be the extension of the file the tool "
            'writes: a dot, then letters or digits, such as ".pdf"'
        )
    arguments = schema.get("arguments")
    if not isinstance(arguments, list):
        raise SchemaError("schema.arguments must be a list (empty when the tool takes none)")
    seen: set[str] = set()
    for argument in arguments:
        _validate_argument(argument, seen)


def _text(value: Any) -> bool:
    """Whether *value* is a string with something in it."""
    return isinstance(value, str) and bool(value.strip())


def _validate_argument(argument: Any, seen: set[str]) -> None:
    """One of a tool's arguments: its key unique, its type's keys only, each of the right kind."""
    if not isinstance(argument, dict):
        raise SchemaError(f"an argument must be an object, got {argument!r}")
    key = argument.get("key")
    if not isinstance(key, str) or not _ARGUMENT_KEY.fullmatch(key):
        raise SchemaError(
            f"argument key {key!r}: use letters, digits, _ and -, starting with a letter"
        )
    if key in seen:
        raise SchemaError(f"duplicate argument key: {key}")
    seen.add(key)
    where = f"argument {key}"
    kind = argument.get("type")
    if kind not in ARGUMENT_TYPES:  # a tuple: a list given as the type is refused, not a crash
        raise SchemaError(f"{where}: type must be one of {', '.join(ARGUMENT_TYPES)}, got {kind!r}")
    used = (*ARGUMENT_COMMON, *ARGUMENT_OPTIONS[kind])
    for name in argument:
        if name not in used and not name.startswith("$"):
            raise SchemaError(f"{where}: {name} is not used on a {kind} argument")
    _refuse_null(argument, used, where)
    if not _text(argument.get("label")):
        raise SchemaError(f"{where}: label must be a non-empty string")
    for name in ("help", "placeholder"):
        if name in argument and not isinstance(argument[name], str):
            raise SchemaError(f"{where}: {name} must be a string")
    if "required" in argument and not isinstance(argument["required"], bool):
        raise SchemaError(f"{where}: required must be true or false")
    if "filter" in argument and not _text(argument["filter"]):
        raise SchemaError(f'{where}: filter must be a non-empty string, such as "Pictures (*.png)"')
    if kind == "number":
        _validate_number(argument, where)
    elif kind == "choice":
        _validate_choices(argument, where)
    elif "default" in argument:
        wanted = bool if kind == "yes_no" else str
        if not isinstance(argument["default"], wanted):
            what = "true or false" if kind == "yes_no" else "a text"
            raise SchemaError(f"{where}: default must be {what}, got {argument['default']!r}")


def _number(value: Any) -> bool:
    """Whether *value* is a finite JSON number (a bool is an int in Python: not one; ``1e999``
    reads as infinity; a whole number too big for a float is not one either)."""
    try:
        return (
            isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
        )
    except OverflowError:
        return False


def _validate_number(argument: dict, where: str) -> None:
    """A number's ``min`` at most its ``max``, its ``decimals`` (0, the default: whole numbers)
    and its default between them with no more decimals."""
    for name in ("min", "max", "default"):
        if name in argument and not _number(argument[name]):
            raise SchemaError(f"{where}: {name} must be a number, got {argument[name]!r}")
    decimals = argument.get("decimals", 0)
    if isinstance(decimals, bool) or not isinstance(decimals, int) or decimals < 0:
        raise SchemaError(f"{where}: decimals must be a whole number >= 0, got {decimals!r}")
    low, high = argument.get("min"), argument.get("max")
    if low is not None and high is not None and low > high:
        raise SchemaError(f"{where}: min {low} is greater than max {high}")
    default = argument.get("default")
    if default is None:
        return
    if (low is not None and default < low) or (high is not None and default > high):
        raise SchemaError(f"{where}: default {default} is outside min..max")
    if round(default, decimals) != default:
        raise SchemaError(f"{where}: default {default} has more than {decimals} decimals")


def _validate_choices(argument: dict, where: str) -> None:
    """A choice's ``choices``: one or more, each a value or a ``{value, label}``, the values
    unique and its default one of them."""
    choices = argument.get("choices")
    if not isinstance(choices, list) or not choices:
        raise SchemaError(f"{where}: choices must be a non-empty list")
    values = []
    for choice in choices:
        if isinstance(choice, dict):
            if set(choice) != {"value", "label"} or not all(map(_text, choice.values())):
                raise SchemaError(
                    f"{where}: a choice is a text or a {{value, label}} of two texts, got {choice!r}"
                )
            choice = choice["value"]
        elif not _text(choice):
            raise SchemaError(f"{where}: a choice must be a non-empty text, got {choice!r}")
        if choice in values:
            raise SchemaError(f"{where}: the choice {choice!r} is given twice")
        values.append(choice)
    if "default" in argument and argument["default"] not in values:
        raise SchemaError(f"{where}: default {argument['default']!r} is not one of its choices")


def _refuse_null(obj: dict, keys, where: str) -> None:
    """A *keys* of *obj* given as null: refused, never taken for left out. Looked at by going
    through *obj*: the help's test sees only the keys the code reads."""
    for key, value in obj.items():
        if value is None and key in keys:
            raise SchemaError(f"{where}: {key} must not be null (leave it out)")


#: The keys a field may have; a note of the author's starts with ``$`` (``$comment``).
FIELD_KEYS = ("key", "type", "fields", "item", "cardinality", *OPTIONS)


def _refuse_unknown(obj: dict, known, where: str) -> None:
    """A key of *obj* that is neither *known* nor a ``$`` note: refused (looked at by going
    through *obj*, as :func:`_refuse_null`)."""
    for key in obj:
        if key not in known and not key.startswith("$"):
            raise SchemaError(f"{where}: {key} is not a key of a field (a note starts with $)")


def _refuse_others(obj: dict, used, where: str, why: str) -> None:
    """A key of *obj* that is not in *used*: refused, saying *why* (looked at by going through
    *obj*, as :func:`_refuse_null`)."""
    for key in obj:
        if key not in used:
            raise SchemaError(f"{where}: {key} is not used {why}")


def _validate_field(f: Any, seen: set[str]) -> None:
    if not isinstance(f, dict):
        raise SchemaError(f"field entry must be an object, got {f!r}")
    key = f.get("key")
    if not isinstance(key, str) or not key.strip():
        raise SchemaError(f"field needs a non-empty string key: {f!r}")
    if key in seen:
        raise SchemaError(f"duplicate field key: {key}")
    if key in RESERVED_KEYS:
        raise SchemaError(f"field key is reserved (engine-owned): {key}")
    seen.add(key)
    where = f"field {key}"
    _validate_name(key, where)
    _refuse_unknown(f, FIELD_KEYS, where)
    _refuse_null(f, (*OPTIONS, "cardinality"), where)
    t = f.get("type", SCALAR)
    if t not in FIELD_TYPES:
        raise SchemaError(f"{where}: bad type {t!r}")
    if t == SCALAR:
        _validate_presentation(f, where, "text")
    elif t == RECORD:
        _validate_presentation(f, where, "record")
        _validate_subfields(f.get("fields"), key, "sub-field")
    else:
        item = f.get("item")
        if not isinstance(item, dict):
            raise SchemaError(f"list field {key}: missing item")
        item_type = item.get("type", SCALAR)
        if item_type not in ITEM_TYPES:
            raise SchemaError(
                f"list field {key}: item.type must be 'scalar' or 'record', got {item_type!r}"
            )
        rows = item_type == RECORD
        _refuse_others(
            item, ("type", "fields") if rows else ("type",), f"{where}: item", f"on a {item_type}"
        )
        fixed = _validate_cardinality(f.get("cardinality"), key)
        _validate_presentation(f, where, "list of records" if rows else "list of texts")
        if rows:
            _validate_subfields(item.get("fields"), key, "sub-field" if fixed else "column")


def _validate_presentation(f: dict, where: str, place: str) -> None:
    """Presentation hints the form renders verbatim — a non-string label/group
    would crash DocForm (e.g. ``.replace()`` on an int group title) — each one the form uses
    on a *place* (:data:`OPTIONS_USED`)."""
    _refuse_others(
        {k: v for k, v in f.items() if k in OPTIONS}, OPTIONS_USED[place], where, f"on a {place}"
    )
    for key in TEXT_HINTS:
        value = f.get(key)
        if value is not None and not isinstance(value, str):
            raise SchemaError(f"{where}: {key} must be a string, got {value!r}")


def _validate_name(key: str, where: str, sub: bool = False) -> None:
    taken = key in _JINJA_WORDS or (sub and key in _DICT_NAMES)
    if not _NAME.fullmatch(key) or taken:
        raise SchemaError(
            f"{where}: {key!r} cannot be read in a template: use letters, digits and _, "
            "starting with a letter"
            + (", and not a word of the template language or a dict's own" if taken else "")
        )


def _validate_cardinality(card: Any, owner: str) -> bool:
    """Whether a list's *card* is fixed (absent: growable); refused when it is not one."""
    if card is None:  # absent means growable
        return False
    if not isinstance(card, dict):
        raise SchemaError(f"list field {owner}: cardinality must be an object, got {card!r}")
    mode = card.get("mode")
    if mode not in CARDINALITY_MODES:
        raise SchemaError(
            f"list field {owner}: cardinality.mode must be 'growable' or 'fixed', got {mode!r}"
        )
    fixed = mode == "fixed"
    _refuse_others(
        card, ("mode", "count") if fixed else ("mode",), f"list field {owner}: cardinality",
        f"on a {mode} list",
    )  # fmt: skip
    if fixed:
        count = card.get("count")
        # bool is an int in Python — count: true must not pass as 1.
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            raise SchemaError(f"fixed list {owner}: count must be an integer >= 1, got {count!r}")
    return fixed


def _validate_subfields(subs: Any, owner: str, place: str) -> None:
    """*owner*'s sub-fields, each a *place* ("sub-field" or "column")."""
    # Sub-keys are names WITHIN the parent's value only (build_metadata_context
    # emits top-level keys; list_keys yields sub-keys as table-column names), so
    # they can never shadow the engine-owned RESERVED_KEYS — no reserved check.
    if not isinstance(subs, list) or not subs:
        raise SchemaError(f"{owner}: record needs a non-empty fields[]")
    sub_seen: set[str] = set()
    for at, s in enumerate(subs):
        if not isinstance(s, dict):
            raise SchemaError(f"{owner}: sub-field entry must be an object, got {s!r}")
        k = s.get("key")
        if not isinstance(k, str) or not k.strip():
            raise SchemaError(f"{owner}: sub-field needs a non-empty string key: {s!r}")
        if k in sub_seen:
            raise SchemaError(f"{owner}: duplicate sub-field key {k!r}")
        sub_seen.add(k)
        where = f"{owner}.{k}"
        _validate_name(k, where, sub=True)
        _refuse_null(s, OPTIONS, where)
        for kind, _value in s.items():
            if kind in ("type", "item", "cardinality", "fields"):
                raise SchemaError(f"{where}: {kind} is not used: a sub-field is a text")
        _refuse_unknown(s, ("key", *OPTIONS), where)
        _validate_presentation(s, where, place)
        stretch = s.get("stretch")
        # The documented contract is 0/1 (bool is an int, True == 1) — any
        # other int (stretch: 42) is a typo, not a column weight.
        if stretch is not None and (not isinstance(stretch, int) or stretch not in STRETCH_VALUES):
            raise SchemaError(f"{where}: stretch must be 0, 1 or a bool, got {stretch!r}")
        width = s.get("width")
        if width is not None and (
            isinstance(width, bool) or not isinstance(width, int) or width < 1
        ):
            raise SchemaError(f"{where}: width must be an integer >= 1, got {width!r}")
        if width is not None and (stretch or at == len(subs) - 1):
            raise SchemaError(
                f"{where}: width is not used on the last column or one that stretches: they "
                "take the table's spare width"
            )


# ---------------------------------------------------------------------------
#  Default materialization
# ---------------------------------------------------------------------------


def materialize_defaults(schema: dict) -> dict:
    """Default value dict from a schema: empty scalars, blank records, [] for a
    growable list, N blank items for a fixed list."""
    return {f["key"]: _default_value(f) for f in schema["fields"]}


def list_keys(field: dict) -> list[str]:
    """The ordered record sub-keys of a list/record field — the SINGLE source that
    replaces the triplicated positional key arrays in the dialog."""
    item = field.get("item", field)
    return [s["key"] for s in item.get("fields", [])]


def initial_value(f: dict) -> str:
    """A text's value when it is made: its ``default`` (:data:`TODAY`: today's date), else
    empty."""
    default = f.get("default") or ""
    return date.today().strftime("%d/%m/%Y") if default == TODAY else default


def _default_value(f: dict) -> Any:
    t = f.get("type", SCALAR)
    if t == SCALAR:
        return initial_value(f)
    if t == RECORD:
        return {s["key"]: initial_value(s) for s in f["fields"]}
    if t == LIST:
        card = f.get("cardinality", {"mode": "growable"})
        if card.get("mode") == "fixed":
            return [item_default(f["item"]) for _ in range(int(card["count"]))]
        return []
    return ""


def item_default(item: dict) -> Any:
    """A new row of a list whose items are *item*: its texts as they are made
    (:func:`initial_value`)."""
    if item.get("type", SCALAR) == RECORD:
        return {s["key"]: initial_value(s) for s in item["fields"]}
    return ""


def declared_values(schema: dict, values: dict) -> dict:
    """The values of *values* (a document's, read back) that *schema* declares, each checked
    against its field's shape: texts everywhere. ``SchemaError`` naming the first field whose
    value is not, so that a caller uses all of them or none."""
    found = {}
    for f in schema["fields"]:
        key = f["key"]
        if key in values:
            _check_value(f, values[key], key)
            found[key] = values[key]
    return found


def fitting_values(schema: dict, values: dict) -> tuple[dict, list[str]]:
    """*values* (a sidecar's) without those of a declared field that the form cannot show
    (:func:`declared_values`' check); the keys of those left out."""
    misfits = []
    for f in schema["fields"]:
        if f["key"] in values:
            try:
                _check_value(f, values[f["key"]], f["key"])
            except SchemaError:
                misfits.append(f["key"])
    return {k: v for k, v in values.items() if k not in misfits}, misfits


def _check_value(f: dict, value: Any, key: str) -> None:
    """*value* one the form shows as it is: texts where *f* has texts, a fixed list's rows at
    most its count, a record's keys its sub-fields'."""
    t = f.get("type", SCALAR)
    if t == LIST:
        if not isinstance(value, list):
            raise SchemaError(f"{key}: a list is expected, not {value!r}")
        card = f.get("cardinality") or {}
        if card.get("mode") == "fixed" and len(value) > card["count"]:
            raise SchemaError(f"{key}: {len(value)} rows, the form has {card['count']}")
        for item in value:
            _check_value(f["item"], item, key)
    elif t == RECORD:
        if not isinstance(value, dict):
            raise SchemaError(f"{key}: an object of texts is expected, not {value!r}")
        unknown = sorted(set(value) - {s["key"] for s in f["fields"]})
        if unknown:
            raise SchemaError(f"{key}: {', '.join(unknown)} is no sub-field of it")
        for sub, text in value.items():
            if not isinstance(text, str):
                raise SchemaError(f"{key}: {sub} must be a text, not {text!r}")
    elif not isinstance(value, str):
        raise SchemaError(f"{key}: a text is expected, not {value!r}")


# ---------------------------------------------------------------------------
#  Render context (the document-metadata block fed to a template)
# ---------------------------------------------------------------------------


def build_metadata_context(schema: dict, sidecar: dict) -> dict:
    """Map a sidecar into the document-metadata render context: every schema
    field, with an empty-container fallback (scalar -> "", record -> {}, list ->
    []). The single source for the metadata block that the Word export (and, later,
    the HTML report) layer their execution payload on top of."""
    return {f["key"]: sidecar.get(f["key"], _empty_context_value(f)) for f in schema["fields"]}


def _empty_context_value(f: dict) -> Any:
    t = f.get("type", SCALAR)
    if t == RECORD:
        return {}
    if t == LIST:
        return []
    return ""
