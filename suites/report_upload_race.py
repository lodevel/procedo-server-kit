"""A run waiting in this PC's outbox and uploaded while a report reads it: the run (on a draft,
so what it ran is its own copy; a picture its record attaches), the report's test of it, the
upload landing at a chosen point of the read or leaving part of this PC's copy behind, and what
the report gets of the run. Shared by the shared folder store's pins (``test_outbox_reads``),
the history's and the version chip's, and the storage conformance suite's case (every storage:
the folder, the database, FTPS, SFTP, the JSON API)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from procedo.core import evidence_outbox, evidence_store_fs, outbox_reads, run_provenance, run_reads
from procedo.core.evidence_board import board_of
from procedo.core.evidence_store import CURRENT_RUN, EvidenceKey
from procedo.core.evidence_store_fs_shared import FilesystemStore
from procedo.core.testing import id_for, id_of_test, run_record

PID = "6e1f0a2b-0000-4000-8000-000000000000"  # :func:`waiting_store`'s project
T1 = id_for("t1")  # the test's hidden id, which store calls name it by
#: The procedure the run ran, and the test's as it is now (edited since): a read that falls back
#: to the project, or to a part of the copy, never shows the first.
PROCEDURE = b'{"id": "t1", "steps": ["Power on the board.", "Measure the 3.3 V rail."]}'
NOW = b'{"id": "t1", "steps": ["Edited since the run."]}'
PICTURE = b"\x89PNG\r\n\x1a\n made-up scope of the run"
#: What the report gets of the run read as it ran (:func:`shown`).
AS_IT_RAN = ("FAIL", PROCEDURE, None, None, PICTURE)


def waiting_store(tmp_path: Path, monkeypatch) -> FilesystemStore:
    """A store on a share whose runs wait in this PC's outbox until a flush sends them, its
    project (:data:`PID`) holding the test t1."""
    monkeypatch.setattr(evidence_store_fs, "is_remote_root", lambda _root: True)
    project = tmp_path / "project"
    (project / "config").mkdir(parents=True)
    (project / "config" / "config.json").write_text(json.dumps({"project_id": PID}), "utf-8")
    id_of_test(project, "t1")
    (tmp_path / "evidence").mkdir()
    return FilesystemStore(
        tmp_path / "evidence", machine_id="m1", project_root=project, outbox=tmp_path / "outbox"
    )


def pending_draft(
    store, pid: str, board: str = "SN1", test: str = "t1", test_id: str = T1
) -> SimpleNamespace:
    """A FAIL of *board*/*test* waiting in this PC's outbox, run on a draft (never released):
    what it ran (:data:`PROCEDURE`) is its own copy (``definition/``), the test edited since
    (:data:`NOW`), its record attaching a picture beside it (:data:`PICTURE`); and the report's
    test of it, from the badge snapshot (this PC's copy). The caller sets the clock."""
    project = Path(store.project_root)
    folder = project / "tests" / test
    script = folder / "test.py"
    (folder / "procedure.json").write_bytes(PROCEDURE)
    if not script.exists():
        script.write_text("DEVICES_API = 1\n\n\ndef main():\n    return 0\n", encoding="utf-8")
    start = run_provenance.read_start(project, test, script, run_provenance.BundleUsed(None))
    (folder / "procedure.json").write_bytes(NOW)
    staged = store.stage(EvidenceKey(pid, board, "run", test_id, CURRENT_RUN))
    record = run_record("FAIL")
    record["phases"] = [
        {"name": "Step 1", "outcome": "FAIL", "attachments": {"scope.png": {"file": "scope.png"}}}
    ]
    (staged.path / "results.json").write_text(json.dumps(record), encoding="utf-8")
    (staged.path / "scope.png").write_bytes(PICTURE)
    serial = board_of(board).serial
    made = {"operator": "alice", "serial_number": serial, "provenance": start.provenance}
    run = store.commit_run(staged, made)
    key = EvidenceKey(pid, board, "run", test_id, run.run_id, "results.json")
    path = outbox_reads.local_path(store, key)  # as the badge snapshot hands it out
    assert (path.parent / "definition" / "test.py").is_file()  # this PC's copy
    return SimpleNamespace(
        name=test,
        test_id=test_id,
        has_result=True,
        result_path=path,
        result_key=key,
        evidence=store,
        load_procedure_data=lambda: json.loads(NOW),
    )


def upload_after(monkeypatch, store, name: str) -> None:
    """The upload lands right after the report's read of one test calls ``run_reads.<name>``."""
    real = getattr(run_reads, name)

    def then_upload(*args, **kwargs):
        answer = real(*args, **kwargs)
        store.flush_outbox()
        return answer

    monkeypatch.setattr(run_reads, name, then_upload)


def leave_behind(monkeypatch, kept: tuple[str, ...]) -> None:
    """The upload's delete of this PC's copy leaves the files *kept* names (paths in the run, a
    folder for all it holds), as a file held open there does — in the middle of that delete."""

    def delete(folder, **_kwargs) -> None:
        for p in sorted(Path(folder).rglob("*"), reverse=True):
            name = p.relative_to(folder).as_posix()
            if any(name == k or name.startswith(k + "/") or k.startswith(name + "/") for k in kept):
                continue
            if p.is_file():
                p.unlink()
            else:
                p.rmdir()

    monkeypatch.setattr(evidence_outbox, "rmtree", delete)


def shown(store, proc, rows: list[dict], reads: list) -> tuple:
    """What the report gets of the run (``run_reads.report_test_data``'s ``rows, reads``): its
    verdict, the procedure it shows as having run, why what ran was not read, its files missing,
    and its picture, read as the report reads it (beside the record, through ``read_file``)."""
    row, ran = rows[0], reads[0].ran
    picture = outbox_reads.read_file(
        store, Path(row["_result_dir"]) / "scope.png", [proc.result_key]
    )
    return (
        row["verdict"],
        ran.procedure if ran is not None else None,
        row.get(run_reads.RAN_UNREAD),
        row.get("missing"),
        picture,
    )
