"""This PC's bench values: each test's instrument addresses and remote/manual, kept on this PC.

A test's ``test.py`` on the shared project holds its constants (``PSU1_VISA = "…"``,
``PSU1_REMOTE = True``); two benches with different equipment cannot share them. So a bench's
own values never go into that file: they are kept in ``bench_values.json`` in the project's
per-PC folder (``project_local_state.bench_state_file``), per test,
``{"<test>": {"PSU1_VISA": "TCPIP0::10.0.0.5::INSTR", "PSU1_REMOTE": true}}``. A constant this
PC never set keeps the project's value.

The one seam, two operations:

* :func:`effective_source` — a test's ``test.py`` text with this PC's values written into their
  constants: what every reader of a bench value reads (the Equipment window through
  :func:`read_text`, the session's claims, the run's copy…), never the file;
* :func:`set_values` — what every writer of a bench value calls, never the file.

Which constants are a bench's: :func:`is_bench_name` (addresses and remote/manual; timeouts,
channels and the rest stay the project's, the same for everyone).
"""

from __future__ import annotations

import ast
import copy
import json
import logging
import re
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import (
    atomic_write,
    file_cache,
    project_local_state,
    test_format,
)
from .file_cache import FileCache

_FILE = "bench_values.json"
BINDINGS = "__equipment_bindings__"
logger = logging.getLogger(__name__)
_damaged: set[Path] = set()  # each damaged file logged once

_lock = threading.Lock()  # a write is read-change-write: the Equipment window's worker and the GUI


def is_bench_name(name: str, device_context: Mapping[str, Mapping | None] | None = None) -> bool:
    """Whether the constant *name* is a bench value — this PC's own — as its device's
    declaration says: *device_context* is ``{eid: its pack's declaration}`` of the test's devices
    (``device_declarations.of_inventory``); a setting it keeps on this PC (``keep: "pc"``,
    ``<EID>_<SETTING>``) or the device's ``<EID>_REMOTE`` is; a setting kept with the project, a
    name of no device, or any name with no device context (none read), is not."""
    if device_context is None:
        return False
    this_pc = {f"{constant_prefix(eid)}_REMOTE" for eid in device_context} | {
        f"{constant_prefix(eid)}_{s.get('name', '').upper()}"
        for eid, decl in device_context.items()
        for s in (decl or {}).get("settings") or ()
        if s.get("keep") == "pc"
    }
    return name in this_pc


def constant_prefix(eid: str) -> str:
    """The prefix of a device's constants, as codegen names them (``io-box`` -> ``IO_BOX``):
    ``<PREFIX>_<SETTING>``."""
    return re.sub(r"\W", "_", str(eid)).upper()


def device_context(script: Path, source: str) -> dict[str, dict | None] | None:
    """``{eid: its pack's declaration}`` of the devices of *source* — the ``test.py`` at
    *script* — from its ``INVENTORY`` and the project's declarations
    (``device_declarations.of_inventory``): what :func:`is_bench_name` reads a constant's device
    from. None when it has no ``INVENTORY`` (a code test's script), cannot be read, or a
    declaration is not read yet. Parsed in a child process: OFF the GUI thread only."""
    from . import bench_identity, device_declarations, python_ast

    where = _where(script)
    try:
        entries = python_ast.inventory(source) if where else []
        return device_declarations.of_inventory(where[0], entries) if entries else None
    except (bench_identity.Unresolved, OSError, ValueError, SyntaxError):
        return None


def effective_source(script: Path, source: str) -> str:
    """*source* — the text of the test's ``test.py`` at *script* (``tests/<test>/test.py``, a
    code test's ``openhtf/test.py``) — with this PC's values written into their constants. A
    constant the text no longer has is skipped."""
    record = _record(script)
    values = {name: value for name, value in record.items() if name != BINDINGS}
    bindings = record.get(BINDINGS)
    if isinstance(bindings, dict) and bindings:
        values = _compatible_constants(script, source, values, bindings)
    return apply_constants(source, values)


def _compatible_constants(script: Path, source: str, values: dict, bindings: dict) -> dict:
    """Keep scoped text bindings on the same kind of device, including in an archived script."""
    from . import bench_inventory, python_ast

    identities: dict[str, list[str]] = {}
    if script.parent == test_format.test_dir_of(script):
        try:
            identities = {
                f"{constant_prefix(eid)}_": list(bench_inventory.identity(row))
                for eid, row in python_ast.inventory(source)
            }
        except (OSError, ValueError, SyntaxError):
            pass
    owners = sorted(identities, key=len, reverse=True)

    def compatible(name: str) -> bool:
        if name not in bindings:
            return True
        prefix = next((p for p in owners if name.startswith(p)), "")
        return identities.get(prefix) == bindings[name]

    return {name: value for name, value in values.items() if compatible(name)}


def apply_constants(source: str, values: Mapping[str, Any], *, strict: bool = False) -> str:
    """Apply typed settings to the run's source copy, wherever it declares their constants."""
    for name, value in values.items():
        updated = rewritten(source, name, *_token(value))
        if strict and updated is None:
            raise OSError(f"{name} cannot be applied to test.py. Regenerate the procedure.")
        source = updated or source
    return source


def read_text(script: Path, files: FileCache | None = None) -> str | None:
    """The text of the test script *script* as it runs on this PC (:func:`effective_source`) —
    what the equipment scanners read every constant from; None when it cannot be read. *files*:
    the open project's cache, kept until the test's folder is said to change (as
    :func:`set_values` says)."""
    if files is None:
        return _effective_text(script, None)
    return files.get_or_compute("bench text", script, lambda p: _effective_text(p, files))


def values_of(script: Path) -> dict[str, Any]:
    """This PC's values for the test of *script*, ``{constant: value}``; {} for none."""
    return {name: value for name, value in _record(script).items() if name != BINDINGS}


def _record(script: Path) -> dict:
    where = _where(script)
    own = project_values(where[0]).get(where[1]) if where else None
    return own if isinstance(own, dict) else {}


def project_values(project_root: Path) -> dict[str, dict]:
    """This PC's stored settings, read once for a project's equipment sweep."""
    path = _store(project_root)
    return _read(path) if path is not None else {}


def set_values(script: Path, values: dict[str, Any], device_context: Mapping | None = None) -> bool:
    """Keep *values* (``{constant: value}``: a str or None for an address, a bool for
    remote/manual, a number for a numeric one) as this PC's for the test of *script*; its
    ``test.py`` is never written. A kept value whose constant the test no longer has goes.
    True (written). *device_context*: its devices' declarations (:func:`device_context`), what
    says which constants are this PC's (:func:`is_bench_name`).

    Raises:
        ValueError: a constant that is not a bench value (:func:`is_bench_name`).
        OSError: the project has no id (``NO_PROJECT_ID``), its test or the store cannot be
            read or written.
    """
    if not all(is_bench_name(name, device_context) for name in values):
        raise ValueError(f"not bench values: {sorted(values)}")
    where = _where(script)
    path = _store(where[0]) if where else None
    if path is None:
        raise OSError(project_local_state.NO_PROJECT_ID)
    source = Path(script).read_text(encoding="utf-8")
    test = where[1]
    with _lock:
        data = _read_to_change(path)
        own = {**(data.get(test) or {}), **values}
        data[test] = {
            n: v
            for n, v in own.items()
            if n == BINDINGS or rewritten(source, n, *_token(v)) is not None
        }
        atomic_write.write_json(path, data)
    file_cache.written(Path(script))  # what was read of its constants is stale
    return True


def set_inventory_values(
    script: Path,
    values: dict[str, Any],
    device_context: Mapping[str, Mapping | None],
    identity: tuple[str, str, str],
) -> bool:
    """Save PC-local fields validated against a structured inventory, without reading Python."""
    if not all(is_bench_name(name, device_context) for name in values):
        raise ValueError(f"not bench values: {sorted(values)}")
    test_dir = test_format.test_dir_of(script)
    _save_inventory_values(test_dir, values, dict.fromkeys(values, identity), missing_only=False)
    return True


def seed(
    test_dir: Path,
    defaults: dict[str, Any],
    *,
    bindings: dict[str, tuple[str, str, str]] | None = None,
) -> None:
    """Migrate the former generated defaults once, preserving any existing PC-local choices."""
    if defaults or bindings:
        _save_inventory_values(test_dir, defaults, bindings or {}, missing_only=True)


def _save_inventory_values(
    test_dir: Path, values: dict, bindings: dict, *, missing_only: bool
) -> None:
    where = _where(test_dir / "test.py")
    path = _store(where[0]) if where else None
    if path is None:
        raise OSError(project_local_state.NO_PROJECT_ID)
    with _lock:
        data = _read_to_change(path)
        current = data.get(test_dir.name) or {}
        updated = {**values, **current} if missing_only else {**current, **values}
        tagged = {name: list(binding) for name, binding in bindings.items() if name in updated}
        existing = current.get(BINDINGS) or {}
        if tagged:
            updated[BINDINGS] = {**tagged, **existing} if missing_only else {**existing, **tagged}
        if updated == current:
            return
        data[test_dir.name] = updated
        atomic_write.write_json(path, data)
    file_cache.written(test_dir / "test.py")


def rename_test(project_root: Path, old: str, new: str) -> None:
    """The test *old* is now *new*: its values follow."""
    path = _store(project_root)
    if path is None:
        return
    with _lock:
        data = _read_to_change(path)
        if old in data:
            data[new] = data.pop(old)
            atomic_write.write_json(path, data)


def copy_test(project_root: Path, source: str, new: str) -> None:
    """The test *new* is a copy of *source* (Studio's Duplicate Test): it gets *source*'s values,
    so it runs on the same instruments."""
    path = _store(project_root)
    if path is None:
        return
    with _lock:
        data = _read_to_change(path)
        if source in data:
            data[new] = copy.deepcopy(data[source])
            atomic_write.write_json(path, data)


def forget_test(project_root: Path, test: str) -> None:
    """The test *test* was deleted: its values go."""
    path = _store(project_root)
    if path is None:
        return
    with _lock:
        data = _read_to_change(path)
        if data.pop(test, None) is not None:
            atomic_write.write_json(path, data)


def used(source: str, device_context: Mapping | None = None) -> dict[str, Any]:
    """The bench values *source* (a ``test.py`` as it runs) holds, ``{constant: value}``: what a
    run records it was measured on — the constants :func:`is_bench_name` says are this PC's,
    *device_context* its devices' declarations (:func:`device_context`). {} when it does not
    parse."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {}
    found = {}
    for node in tree.body:  # module level: where codegen writes them
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and is_bench_name(node.targets[0].id, device_context)
        ):
            try:
                found[node.targets[0].id] = ast.literal_eval(node.value)
            except ValueError:
                pass  # not a literal: no value to record
    return found


def rewritten(
    content: str,
    var_name: str,
    new_value: str | None,
    is_bool: bool = False,
    is_number: bool = False,
    is_list: bool = False,
) -> str | None:
    """*content* with the literal of the module constant *var_name* replaced by *new_value*;
    None when it holds no such constant to replace with it. Only that literal changes, every
    other character stays (LF or CRLF line endings alike).

    *new_value*: ``None`` or a string for an address (written quoted), ``"True"``/``"False"``
    (*is_bool*), the ``str()`` of an int/float (*is_number*: a bare numeric literal), a flat list
    literal like ``"[1, 2]"`` (*is_list*). The flags are mutually exclusive.
    """
    if is_list:
        # Flat list literal RHS ([ints/whitespace/commas], no nesting). The
        # new value must itself be a bracketed literal so a failed caller can
        # never half-write prose into code.
        pattern = re.compile(
            rf"^({re.escape(var_name)})\s*=\s*\[[^\]#\n]*\](?=\s*(?:#.*)?$)",
            re.MULTILINE,
        )
        if not (
            isinstance(new_value, str) and new_value.startswith("[") and new_value.endswith("]")
        ):
            return None
        replacement = lambda m: f"{m.group(1)} = {new_value}"
    elif is_bool:
        pattern = re.compile(rf"^({re.escape(var_name)})\s*=\s*(True|False)", re.MULTILINE)
        if new_value not in ("True", "False"):
            return None
        replacement = rf"\1 = {new_value}"
    elif is_number:
        # Bare numeric literal (int / float / exponent), written without quotes.
        # The RHS starts with a digit, so it is mutually exclusive with the
        # quoted/None (VISA) and True/False (remote) patterns. The trailing
        # lookahead pins the match to a COMPLETE numeric RHS (only whitespace /
        # comment / EOL may follow), so the leading ``0`` of a hex literal like
        # ``0x1F`` can't be half-replaced into ``99x1F``.
        pattern = re.compile(
            rf"^({re.escape(var_name)})\s*=\s*[-+]?[0-9][0-9_]*\.?[0-9]*(?:[eE][-+]?[0-9]+)?(?=\s*(?:#.*)?$)",
            re.MULTILINE,
        )
        if new_value is None:
            return None
        # Callable replacement: avoids re interpreting a stray backslash / group
        # reference inside ``new_value`` (defensive — numeric input has none).
        replacement = lambda m: f"{m.group(1)} = {new_value}"
    else:  # an address: None or a quoted string
        pattern = re.compile(
            rf"""^({re.escape(var_name)})\s*=\s*(?:None|"(?:[^"\\\r\n]|\\.)*"|'(?:[^'\\\r\n]|\\.)*')""",
            re.MULTILINE,
        )
        encoded = "None" if new_value is None else json.dumps(new_value, ensure_ascii=False)
        replacement = lambda m: f"{m.group(1)} = {encoded}"
    new_content, count = pattern.subn(replacement, content)
    return new_content if count else None


def _token(value: Any) -> tuple[str | None, bool, bool, bool]:
    """``(new_value, is_bool, is_number, is_list)`` of a kept *value* for :func:`rewritten`."""
    if isinstance(value, bool):
        return str(value), True, False, False
    if isinstance(value, (int, float)):
        return str(value), False, True, False
    if isinstance(value, list):
        return repr(value), False, False, True
    return value, False, False, False


def _effective_text(script: Path, files: FileCache | None) -> str | None:
    text = file_cache.read_text(script, files)
    return None if text is None else effective_source(script, text)


def _where(script: Path) -> tuple[Path, str] | None:
    """``(project root, test)`` of a test's script, None for a script outside a ``tests/``."""
    test_dir = test_format.test_dir_of(Path(script))
    if test_dir.parent.name != "tests":
        return None
    return test_dir.parent.parent, test_dir.name


def _store(project_root: Path) -> Path | None:
    """This PC's ``bench_values.json`` for the project; None without a project id."""
    return project_local_state.bench_state_file(project_root, _FILE)


def _read(path: Path) -> dict:
    """The kept values, ``{test: {constant: value}}``, to use them: {} when none, and when the
    file is damaged (logged; the project's values are used meanwhile)."""
    try:
        return _read_to_change(path)
    except OSError as e:
        if path not in _damaged:
            _damaged.add(path)
            logger.warning("%s", e)
        return {}


def _read_to_change(path: Path) -> dict:
    """The kept values, to change them: {} when none. Raises OSError, so nothing overwrites
    them, when the file is there but cannot be read or holds no values."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        data = e
    if not isinstance(data, dict):
        raise OSError(
            f"This PC's equipment values cannot be read ({path}: {data}). Fix or delete that "
            "file; until then the project's values are used."
        )
    return data
