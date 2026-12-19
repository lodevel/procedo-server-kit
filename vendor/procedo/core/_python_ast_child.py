"""The child process of :mod:`procedo.core.python_ast`: one JSON request a line on stdin, its
answer a line on stdout, till stdin closes. Standard library only (run as ``python -I -S``).

* ``{"imports": <a file's bytes as latin-1>}``: its import statements, ``[module, names,
  level]`` each (a plain ``import``: no module, no level), from the statement lists alone
  (walking every node of a 200-step test.py took ~47 ms more);
* ``{"text": <a module>, "names": [...]}``: its top-level assignments of those names,
  ``[name, start, end, value]`` each (offsets of the statement in the text, its value's source);
* ``{"inventory": <a module>}``: the ``repr`` of its :func:`inventory`.

None for a source that does not parse (an ``inventory``: no entry).
"""

from __future__ import annotations

import ast
import io
import json
import sys
from typing import Any

#: The fields of a statement that hold statements (an ``except`` / ``case`` holds its own).
_BLOCKS = ("body", "handlers", "orelse", "finalbody", "cases")


def inventory(source: str) -> list[tuple[Any, dict]]:
    """The entries of the generated test *source*'s ``INVENTORY`` by PARSING it (no execution),
    ``(name, bench)`` each, a bench's ``NAME`` values resolved through the module-level constants
    (that is how codegen emits them); [] when it does not parse or has no literal ``INVENTORY``.
    A test's claims are read with it: here (:mod:`procedo.core.python_ast`) and in the app's
    process (``bench_claims.extract_claims``, a run's start guard), never apart."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    consts: dict[str, Any] = {}
    found: ast.AST | None = None
    for node in tree.body:  # module level only — where codegen emits them
        if not (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            continue
        name = node.targets[0].id
        if name == "INVENTORY":
            found = node.value
        else:
            try:
                consts[name] = ast.literal_eval(node.value)
            except ValueError:
                pass  # non-literal module constant — not a bench field
    if not isinstance(found, ast.Dict):
        return []
    entries = []
    for key_node, value_node in zip(found.keys, found.values):
        try:
            eid = ast.literal_eval(key_node)
            if not isinstance(value_node, ast.Dict):
                continue
            bench = {
                ast.literal_eval(k): _resolve_node(v, consts)
                for k, v in zip(value_node.keys, value_node.values)
            }
        except (ValueError, TypeError):
            continue
        entries.append((eid, bench))
    return entries


def _resolve_node(node: ast.AST, consts: dict) -> Any:
    """Literal value of an INVENTORY value node; NAME references resolve
    through the module-level constants."""
    if isinstance(node, ast.Name):
        return consts.get(node.id)
    return ast.literal_eval(node)


def _answer(request: dict) -> list | str | None:
    if "inventory" in request:
        return repr(inventory(request["inventory"]))
    source = request["text"] if "text" in request else request["imports"].encode("latin-1")
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    if "text" in request:
        return _assigned(source, tree, set(request["names"]))
    return [
        [getattr(node, "module", None), [a.name for a in node.names], getattr(node, "level", None)]
        for node in _statements(tree.body)
        if isinstance(node, ast.Import | ast.ImportFrom)
    ]


def _statements(nodes: list):
    for node in nodes:
        yield node
        for field in _BLOCKS:
            yield from _statements(getattr(node, field, ()))


def _assigned(source: str, tree: ast.Module, wanted: set[str]) -> list:
    lines = io.StringIO(source, newline="").readlines()
    starts = [0]
    for line in lines:
        starts.append(starts[-1] + len(line))

    def at(line: int, col: int) -> int:  # ast's columns count UTF-8 bytes
        return starts[line - 1] + len(lines[line - 1].encode()[:col].decode())

    found = []
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target = node.target
        else:
            continue
        if isinstance(target, ast.Name) and target.id in wanted:
            start, end = at(node.lineno, node.col_offset), at(node.end_lineno, node.end_col_offset)
            found.append([target.id, start, end, ast.get_source_segment(source, node.value)])
    return found


if __name__ == "__main__":
    for request in sys.stdin.buffer:
        sys.stdout.buffer.write(json.dumps(_answer(json.loads(request))).encode() + b"\n")
        sys.stdout.buffer.flush()
