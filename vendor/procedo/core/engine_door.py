"""The local channel a Procedo window uses to ask another one to stop its engines, so a
*Reinstall* can delete the Python environment they run out of. Qt-free, stdlib only.

An engine's claim on an environment names the app that owns it (``venv_pool.engine_token``:
``engine-<app pid>``), so the reinstalling window knows whom to ask. Every app process that runs
an engine listens (:func:`listen`) on a name made of its own pid (:func:`address`): a named pipe
on Windows, an abstract socket elsewhere. Bench and Studio both do, so the ask goes either way.

One request per connection, one JSON object each way:

1. the asker: ``{"stop": "<the environment's folder>"}`` (:func:`ask_stop`);
2. the window: it stops its engines running out of that folder, on the door's own thread (never
   its GUI thread), then answers ``{"ok": true}``. Its next op starts an engine again.

No door (the window is gone, or runs no engine), a refusal, or no answer within the time: the
asker reads ``False`` and refuses the delete as before.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from multiprocessing.connection import Listener

log = logging.getLogger(__name__)

#: The longest message either side reads.
MAX_MESSAGE = 4096
#: How long the door waits for the request once a window connected.
REQUEST_S = 5.0

_lock = threading.Lock()
_listening = False


def address(pid: int) -> str:
    """Where the app process *pid* listens."""
    name = f"procedo-engines-{pid}"
    return rf"\\.\pipe\{name}" if sys.platform == "win32" else f"\0{name}"


def listen(stop: Callable[[Path], None]) -> None:
    """Open this process's door, once: each request runs ``stop(folder)``, then is answered."""
    global _listening
    with _lock:
        if _listening:
            return
        # Imported here: loading multiprocessing registers ``__mp_main__``, which a process
        # that never opens a door (the server kit, built from these modules) must not carry.
        from multiprocessing.connection import Listener

        try:
            listener = Listener(address(os.getpid()))
        except OSError:
            log.warning("cannot open the engine door; a Reinstall elsewhere will refuse")
            return
        _listening = True
    threading.Thread(target=_serve, args=(listener, stop), daemon=True, name="engine door").start()


def _serve(listener: Listener, stop: Callable[[Path], None]) -> None:
    while True:
        try:
            conn = listener.accept()
        except OSError:
            log.warning("the engine door stopped listening", exc_info=True)
            return
        with conn:
            try:
                _answer(conn, stop)
            except Exception:  # noqa: BLE001 — one request that failed never closes the door
                log.warning("an engine door request failed", exc_info=True)


def _answer(conn, stop: Callable[[Path], None]) -> None:
    if not conn.poll(REQUEST_S):
        return
    folder = _read(conn.recv_bytes(MAX_MESSAGE)).get("stop")
    if not isinstance(folder, str) or not folder:
        conn.send_bytes(_line({"ok": False}))
        return
    stop(Path(folder))
    conn.send_bytes(_line({"ok": True}))


def ask_stop(pid: int, folder: Path, timeout: float) -> bool:
    """Ask the app process *pid* to stop its engines running out of *folder*: True once it
    said it has, within *timeout* seconds."""
    from multiprocessing.connection import Client

    try:
        with Client(address(pid)) as conn:
            conn.send_bytes(_line({"stop": os.fspath(folder)}))
            if not conn.poll(timeout):
                log.warning("process %s did not stop its engines in time", pid)
                return False
            return _read(conn.recv_bytes(MAX_MESSAGE)).get("ok") is True
    except (OSError, EOFError):
        return False


def _line(obj: dict) -> bytes:
    return json.dumps(obj).encode("utf-8")


def _read(data: bytes) -> dict:
    try:
        obj = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {}
    return obj if isinstance(obj, dict) else {}
