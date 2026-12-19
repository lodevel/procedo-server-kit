"""Board pictures, through the ODB image tool: its long-lived render daemon, its
one-shot CLI render, and the project's machine-local picture cache.

The cache holds a folder of pictures per view, the rendered board faces and the board's
listing, each named by what it is made from (:class:`BoardArchive`): another archive or other
picture settings have files of their own, so what is there is never out of date, and two apps
drawing at once never share a file.

No Qt.
"""

from __future__ import annotations

import atexit
import contextlib
import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from procedo.core import app_home, atomic_write, odb_archive, paths

if TYPE_CHECKING:
    from procedo.core.procedure_media import MediaRef

log = logging.getLogger(__name__)


# The ODB image generator's CLI: the checkout's submodule, or the installation's copy of it.
# Both scripts are started with -B: they write no __pycache__ into the installation.
ODB_CLI_PATH = app_home.root() / "external" / "odb_image_generator" / "cli.py"
RENDER_DAEMON_PATH = ODB_CLI_PATH.with_name("render_daemon.py")


class _RenderDaemonClient:
    """Managed long-lived render daemon (NDJSON over stdio).

    The daemon keeps the parsed board and the DECODED face images in RAM, so a
    warm render request costs only crop+encode (~0.3-0.4s) instead of paying
    interpreter startup + archive parse + face decode (~1.3s) per subprocess.
    Lazy spawn, restart-if-dead; any failure returns None and the caller falls
    back to the one-shot CLI — correctness never depends on the daemon."""

    def __init__(self) -> None:
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._next_id = 0

    def _ensure(self) -> subprocess.Popen | None:
        """The live daemon, spawned if needed; None when it cannot be. Returned,
        not re-read from ``_proc``: a kill() outside the lock may clear that."""
        proc = self._proc
        if proc is not None and proc.poll() is None:
            return proc
        self._proc = None
        if not RENDER_DAEMON_PATH.exists():
            return None
        try:
            self._proc = proc = subprocess.Popen(
                [sys.executable, "-B", str(RENDER_DAEMON_PATH)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
            )
        except OSError:
            self._proc = None
            return None
        return proc

    def request(self, obj: dict, timeout: float, cancelled: Callable[[], bool]) -> dict | None:
        """One request/response. None on any failure (caller falls back), and
        without asking once ``cancelled()``: a cancel's ``kill()`` that came
        before this request held the lock found no process to stop."""
        with self._lock:
            proc = self._ensure()
            if proc is None or cancelled():
                return None
            self._next_id += 1
            obj = {**obj, "id": self._next_id}
            try:
                proc.stdin.write(json.dumps(obj) + "\n")
                proc.stdin.flush()
            except OSError:
                self.kill()
                return None
            holder: dict = {}

            def _read() -> None:
                try:
                    holder["line"] = proc.stdout.readline()
                except Exception:  # noqa: BLE001
                    holder["line"] = ""

            t = threading.Thread(target=_read, daemon=True)
            t.start()
            t.join(timeout)
            line = holder.get("line", "")
            if t.is_alive() or not line:
                self.kill()  # wedged or died — reap, respawn next use
                return None
            try:
                return json.loads(line)
            except ValueError:
                self.kill()
                return None

    def kill(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except Exception:  # noqa: BLE001
                pass


_render_daemon = _RenderDaemonClient()
atexit.register(_render_daemon.kill)


def _daemon_render(
    odb: BoardArchive,
    drawn: Path,
    views: list[str],
    target_specs: list,
    timeout: float,
    cancelled: Callable[[], bool],
) -> bool:
    """Render *target_specs* (``REF`` / ``REF:PIN``) via the persistent daemon.
    Output files land in the same ``<drawn>/<view>/images/`` paths the
    CLI writes. False on ANY failure — the caller falls back to the CLI."""
    if not target_specs:
        return True
    cfg = odb.settings
    resp = _render_daemon.request(
        {
            "cmd": "render",
            "odb": str(odb.path),
            "png_compress_level": 1,
            "render_cache": str(odb.faces),
            # the tool's own settings: the daemon exports with the tool's loop
            **{
                name: cfg[name]
                for name in (
                    "img_size",
                    "render_size",
                    "parallel_export",
                    "max_workers",
                    "batch_size",
                )
            },
            "views": [
                {
                    "out_dir": str(drawn / view),
                    **{
                        name: cfg[f"{name}_{view}"]
                        for name in ("window_mm", "cross_arm_mm", "cross_thickness_px")
                    },
                }
                for view in views
            ],
            "targets": list(target_specs),
        },
        timeout,
        cancelled,
    )
    return bool(resp and resp.get("ok"))


#: The two pictures of a location; each view's are in a folder of their own.
VIEWS = ("zoomed", "wide")
FILE_NOT_FOUND = "file not found"  # BoardArchive.problem
BOARD_CHANGED = "The ODB++ archive changed since it was read: refresh the project to see it."
#: What the cache holds goes once no board it was made from was opened for as long: another app,
#: or a run still open, may show it.
KEPT_S = 30 * 24 * 3600


@dataclass(frozen=True)
class BoardArchive:
    """A project's ODB++ archive as read at one moment (``project_load.read_odb``), with the
    settings its pictures are drawn with. Whoever shows a board keeps the one it opened with:
    its pictures and its net names then always come from the same archive."""

    path: Path | None = None  # None: the project has none
    checksum: str = ""  # "": not read (:attr:`why`)
    version: tuple[int, int] = (0, 0)  # the file's size and time when it was read
    settings: dict[str, Any] = field(default_factory=dict)  # get_image_generator_settings
    folder: Path | None = None  # the project's cache on this PC; None: it has no id
    problem: str = ""  # what keeps a named archive from being read
    #: Grows with each reading, as it starts: an answer that comes late is known by it.
    asked: int = field(default=0, compare=False)

    @property
    def why(self) -> str:
        """Why there is no board to show, "" when there is one."""
        if self.checksum:
            return ""
        if self.problem:
            return f"ODB++ archive {self.path.name if self.path else ''}: {self.problem}"
        return "No ODB++ for this project"

    def unchanged(self) -> bool:
        """Whether the file is still the one read: what is drawn from it now is this board."""
        try:
            return odb_archive.version(self.path.stat()) == self.version
        except OSError:
            return False

    def _named(self, kind: str, *made_from: Any) -> Path:
        made = json.dumps([self.checksum, *made_from])
        return self.folder / f"{kind}-{hashlib.md5(made.encode()).hexdigest()[:16]}"

    def pictures_of(self, view: str) -> Path:
        """The folder of a view's pictures: named by the settings that change them (the others
        only say how fast they are made)."""
        names = ("window_mm", "cross_arm_mm", "cross_thickness_px")
        sizes = [self.settings[name] for name in ("img_size", "render_size")]
        return self._named(view, *sizes, *(self.settings[f"{name}_{view}"] for name in names))

    @property
    def faces(self) -> Path:
        """The folder of the whole board's faces, the pictures' source (the image tool's)."""
        return self._named("faces")

    @property
    def listing(self) -> Path:
        """The file of the board's components and nets."""
        return self._named("board")

    def pictures(self, component: str, pin: str | None) -> tuple[Path | None, Path | None]:
        """The cached (zoomed, wide) pictures of a component or of one of its pins: both, or
        (None, None). A pin is never answered with its component's."""
        if self.why or self.folder is None:
            return None, None
        zoomed, wide = (self.pictures_of(view) / _file_name(component, pin) for view in VIEWS)
        return (zoomed, wide) if zoomed.exists() and wide.exists() else (None, None)


NO_BOARD = BoardArchive()  # no project, or none read yet


def _file_name(component: str, pin: int | str | None) -> str:
    """The name the image tool gives a location's picture."""
    return f"{component}_pad{pin}.png" if pin not in (None, "") else f"{component}.png"


def mark_opened(odb: BoardArchive) -> None:
    """For a worker: what the cache holds of *odb* is dated now, for :func:`sweep`."""
    if odb.why or odb.folder is None:
        return
    for made in (odb.faces, odb.listing, *map(odb.pictures_of, VIEWS)):
        with contextlib.suppress(OSError):  # not made yet
            os.utime(made)


def sweep(odb: BoardArchive) -> None:
    """For a worker, once the project is shown: the files of *odb*'s cache whose board nobody
    opened for :data:`KEPT_S` are removed. One that cannot be is left for the next time:
    nothing reads it. A cache that is a link leads to somebody else's files: left alone."""
    if odb.folder is None or paths.is_link(odb.folder):
        return
    with contextlib.suppress(OSError):
        for entry in list(odb.folder.iterdir()):
            with contextlib.suppress(OSError):
                if entry.stat().st_mtime > time.time() - KEPT_S:
                    continue
                elif entry.is_dir():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink()


# ── board inspection (components + netlist, no rendering) ─────────────


class CliError(Exception):
    """The ODB CLI could not answer; the message says why, for a person to read."""


def run_cli(odb_tgz_path: Path | str, args: list[str]) -> object:
    """The CLI's JSON answer for the archive and the inspection *args*
    (``--list-nets``, ``--list``, ``--list-property-fields``…); raises :class:`CliError`.
    Synchronous (run it off the UI thread)."""
    if not ODB_CLI_PATH.exists():
        raise CliError(f"ODB image generator not found: {ODB_CLI_PATH}")
    try:
        proc = subprocess.run(
            [sys.executable, "-B", str(ODB_CLI_PATH), "--odb-tgz", str(odb_tgz_path), *args],
            # A reader in an ancestor process can lock inherited stdin on Windows.
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CliError(f"Could not run the ODB CLI: {exc}") from exc
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()
        why = tail[-1] if tail else f"exit code {proc.returncode}"
        raise CliError(f"ODB CLI failed (exit {proc.returncode}): {why}")
    if not proc.stdout.strip():
        raise CliError("ODB CLI returned no data.")
    try:
        return json.loads(proc.stdout)
    except ValueError as exc:
        raise CliError("ODB CLI output was not valid JSON.") from exc


def list_board(odb: BoardArchive) -> dict:
    """The board's ``{components, nets, error}`` from the CLI ``--list-nets`` (components carry
    per-pin net names; nets map to their pins), kept in the project's cache. **Graceful**: never
    raises; without an archive or when the CLI fails the listing is empty and ``error`` says why
    (``""`` on success). Synchronous (run it off the UI thread)."""

    def empty(error: str) -> dict:
        return {"components": [], "nets": [], "error": error}

    if odb.why:
        return empty(f"{odb.why}.")
    if odb.folder is not None:
        try:
            return json.loads(odb.listing.read_text(encoding="utf-8"))
        except FileNotFoundError:
            pass  # not listed yet
        except (OSError, ValueError):
            log.debug("Board listing unreadable, made again: %s", odb.listing)
    try:
        data = run_cli(odb.path, ["--list-nets"])
    except CliError as exc:
        return empty(str(exc))
    if not isinstance(data, dict):
        return empty("ODB CLI output had an unexpected shape.")
    if not odb.unchanged():
        return empty(BOARD_CHANGED)
    data = {"components": [], "nets": [], "error": "", **data}
    if odb.folder is not None:
        try:
            odb.folder.mkdir(parents=True, exist_ok=True)
            atomic_write.write_text(odb.listing, json.dumps(data))
        except OSError:
            # cache write is best-effort
            log.debug("Board listing not kept: %s", odb.listing)
    return data


CANCELLED = "Cancelled by user"  # what a render stopped by cancel() answers


class OdbImageWorker:
    """ODB batch image generation, run on the caller's background thread.

    ``run()`` renders, then returns ``(ok, error_message)``; ``cancel()``, from
    any thread, stops it. ``on_progress(text)`` hears each phase, on the
    render's thread.
    """

    def __init__(
        self,
        odb: BoardArchive,
        uncached_refs: list[MediaRef],
        on_progress: Callable[[str], None],
    ) -> None:
        self._odb = odb
        self._uncached_refs = uncached_refs
        self._on_progress = on_progress
        self._cancelled = False
        self._proc: subprocess.Popen[str] | None = None
        self._proc_lock = threading.Lock()

    # -- public API ----------------------------------------------------

    def cancel(self) -> None:
        """Request cancellation and terminate any running subprocess."""
        self._cancelled = True
        with self._proc_lock:
            if self._proc is not None:
                try:
                    self._proc.terminate()
                except OSError:
                    # best-effort: process may have already exited
                    log.debug("terminate() on batch render subprocess failed", exc_info=True)
        # A daemon request can't be interrupted mid-render — kill the daemon
        # (it respawns lazily on the next use).
        _render_daemon.kill()

    # -- internals -----------------------------------------------------

    def run(self) -> tuple[bool, str]:
        """Render every reference: ``(True, "")``, or ``(False, what went wrong)``. Drawn in a
        folder of its own, then put in place: a picture found in the cache is whole."""
        if not self._odb.unchanged():
            return False, BOARD_CHANGED
        try:
            self._odb.folder.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(
                prefix="drawing-", dir=self._odb.folder, ignore_cleanup_errors=True
            ) as folder:
                drawn, views = Path(folder), self._views()
                try:
                    self._draw(drawn, views)
                finally:  # cancelled or failed too
                    replaced = not self._odb.unchanged()
                    if replaced:  # the image tool put the new board's faces among this one's
                        shutil.rmtree(self._odb.faces, ignore_errors=True)
                if self._cancelled:
                    return False, CANCELLED
                if replaced:
                    return False, BOARD_CHANGED
                self._put_in_place(drawn, views)
        except subprocess.TimeoutExpired:
            return False, "ODB CLI timed out for batch generation"
        except Exception as exc:
            return False, f"Failed to run ODB CLI batch: {exc}"
        return True, ""

    def _draw(self, drawn: Path, views: list[str]) -> None:
        # Persistent daemon first (warm ~0.3-0.4s); else ONE one-shot CLI run —
        # the views from one board render.
        self._on_progress("Generating board images…")
        targets = self._build_targets()
        specs = targets[1::2]  # every --target value
        if (
            not _daemon_render(self._odb, drawn, views, specs, 300, lambda: self._cancelled)
            and not self._cancelled
        ):
            self._run_subprocess(self._build_command(drawn, views, targets))

    def _put_in_place(self, drawn: Path, views: list[str]) -> None:
        for view in views:
            folder = self._odb.pictures_of(view)
            folder.mkdir(exist_ok=True)
            for ref in self._uncached_refs:
                name = _file_name(ref.component, ref.pin)
                try:
                    atomic_write.replace(drawn / view / "images" / name, folder / name)
                except FileNotFoundError:
                    pass  # the board has no such part
                except PermissionError:  # held: the same picture, open elsewhere
                    if not (folder / name).exists():
                        raise

    def _views(self) -> list[str]:
        """The views that lack a picture asked for (a view's settings changed: the other view's
        stay); both when none does: a picture that is there and cannot be read is made again."""
        names = {_file_name(ref.component, ref.pin) for ref in self._uncached_refs}
        lacking = [
            view
            for view in VIEWS
            if names - {f.name for f in self._odb.pictures_of(view).glob("*.png")}
        ]
        return lacking or list(VIEWS)

    def _build_targets(self) -> list[str]:
        targets: list[str] = []
        for ref in self._uncached_refs:
            if ref.pin:
                targets.extend(["--target", f"{ref.component}:{ref.pin}"])
            else:
                targets.extend(["--target", ref.component])
        return targets

    @staticmethod
    def _build_common_args(cfg: dict) -> list[str]:
        args = [
            "--img-size",
            str(cfg["img_size"]),
            "--render-size",
            str(cfg["render_size"]),
            "--max-workers",
            str(cfg["max_workers"]),
            "--batch-size",
            str(cfg["batch_size"]),
        ]
        args.append("--parallel-render" if cfg["parallel_render"] else "--no-parallel-render")
        args.append("--parallel-export" if cfg["parallel_export"] else "--no-parallel-export")
        return args

    def _build_command(self, drawn: Path, views: list[str], targets: list[str]) -> list[str]:
        cfg = self._odb.settings
        command = [sys.executable, "-B", str(ODB_CLI_PATH), "--odb-tgz", str(self._odb.path)]
        for view in views:
            command += [
                "--view",
                str(drawn / view),
                str(cfg[f"window_mm_{view}"]),
                str(cfg[f"cross_arm_mm_{view}"]),
                str(cfg[f"cross_thickness_px_{view}"]),
            ]
        command += ["--render-cache", str(self._odb.faces)]
        return command + self._build_common_args(cfg) + targets

    def _run_subprocess(self, cmd: list[str]) -> None:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        with self._proc_lock:
            self._proc = proc
            # A cancel() between the daemon's failure and the Popen saw no
            # process to stop: stop it here.
            if self._cancelled:
                proc.terminate()
        try:
            # One combined run replaces the old zoomed+wide pair (2x60s) — keep
            # the same overall budget.
            proc.communicate(timeout=120)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise
        finally:
            with self._proc_lock:
                self._proc = None
