"""What the project's engine reads of its code tests, Qt-free (design openhtf_results_design.md
§4, slices 10 and 13): a code test's Check — the one function Studio's Check button and Bench
ask —, what it holds (:func:`describe`), the project's functions and phases
(:func:`functions_catalog`), and the same two for one file of ``functions/`` (:func:`describe_phase_file`,
:func:`check_phase_file`), which Studio edits as it edits a test.

The project's TOOLS engine answers (the ``check_code_test`` / ``describe_code_test`` /
``describe_phase_file`` / ``check_phase_file`` ops, ``rules_packager_base.code_test``; the
``functions_catalog`` op, the wheel's catalogue of ``functions/``): the syntax of
``openhtf/test.py``, its import in the project's environment in a child process (it runs nothing
else: no ``execute()``, no plug), and what it holds read without running it — its steps,
measurements and instruments.
The app imports and runs nothing.
"""

from __future__ import annotations

import base64
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from . import display_snapshot

#: How long the engine may take (seconds): longer than its own limit on the import (120 s).
DEADLINE_S = 180.0


@dataclass(frozen=True)
class CodeCheck:
    """What the Check found: why the test cannot run (none: it can), what it should look at, and
    ``3 phases · 4 measurements · 2 instruments`` ("" when the test could not be read)."""

    problems: tuple[str, ...]
    warnings: tuple[str, ...]
    summary: str
    describe: dict | None  # the engine's describe_code_test answer; None when not read

    @property
    def ok(self) -> bool:
        return not self.problems


def describe(project_root: Path, test: str, source: str | None = None) -> tuple[dict | None, str]:
    """``(what *test*'s code version holds, "")``, read without running it — *source*: its text as
    an editor holds it, in place of the file's; ``(None, why not)`` when it cannot be read (a
    syntax error, no engine)."""
    return _described(project_root, {"op": "describe_code_test", "test": test}, source)


def describe_phase_file(
    project_root: Path, file: str, source: str | None = None
) -> tuple[dict | None, str]:
    """``(what *file* holds, "")`` — a file of phases, its path in the project
    (``functions/power.py``, ``tests/<test>/openhtf/helpers.py``): its phases, as :func:`describe`
    reads a test's —, *source* as for :func:`describe`; ``(None, why not)`` when it cannot be
    read."""
    return _described(project_root, {"op": "describe_phase_file", "file": file}, source)


def _described(project_root: Path, spec: dict, source: str | None) -> tuple[dict | None, str]:
    spec = {**spec, "project": str(project_root)}
    if source is not None:
        spec["source"] = source
    out = display_snapshot.tools_answer(project_root, spec)
    return (out["describe"], "") if out.get("ok") else (None, str(out.get("error")))


def functions_catalog(
    project_root: Path, given: Mapping[str, bytes] | None = None
) -> tuple[dict, str]:
    """``(the catalogue of the project's functions/, "")`` — ``{"functions": [entry],
    "problems": [{file, message}], "installed": [name]}``, each function and phase with the
    tests that use it, by name (``used_by``), and the bundle's top-level modules —; ``({}, why
    not)`` when the engine cannot answer. *given*: files read already, their bytes by their
    paths in the project (``tests/PWR_ON_01/procedure.json``): the engine takes them as they
    are."""
    spec = {"op": "functions_catalog", "project": str(project_root)}
    if given:
        spec["given"] = {rel: base64.b64encode(data).decode("ascii") for rel, data in given.items()}
    out = display_snapshot.tools_answer(project_root, spec)
    if not out.get("ok"):
        return {}, str(out.get("error"))
    return {
        "functions": list(out["functions"]),
        "problems": list(out["problems"]),
        "installed": list(out["installed"]),
    }, ""


def check(project_root: Path, test: str) -> CodeCheck:
    """The Check of *test*'s code version, in *project_root*'s environment."""
    return _checked(project_root, {"op": "check_code_test", "test": test})


def check_phase_file(project_root: Path, file: str) -> CodeCheck:
    """The Check of *file*, a file of phases (its path in the project): its syntax, what it
    holds and its warnings (nothing loads it: the tests that use it do)."""
    return _checked(project_root, {"op": "check_phase_file", "file": file})


def _checked(project_root: Path, spec: dict) -> CodeCheck:
    spec = {**spec, "project": str(project_root)}
    out = display_snapshot.tools_answer(project_root, spec, deadline=DEADLINE_S)
    if not out.get("ok"):
        return CodeCheck((f"The Check could not run: {out.get('error')}",), (), "", None)
    described = out.get("describe")
    return CodeCheck(
        tuple(out.get("problems") or ()),
        tuple(described.get("warnings") or ()) if described else (),
        str(out.get("summary") or ""),
        described,
    )
