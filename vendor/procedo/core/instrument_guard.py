"""The instrument guard: in a shell OpenCode started, a real instrument opens only after its checkpoint.

``kit_instrument.install_guard`` copies this file as ``procedo_instrument_guard.py`` with a
``.pth`` line that calls :func:`activate` at every start of that Python: into a user
installation's ``.venv``, every pooled project environment, the ``procedo-kit pack test``
environment and the separate driver environments the add-instrument skill creates (``procedo-kit
instrument guard``).
It needs nothing but the standard library, as a driver environment holds no Procedo.

Active only when ``OPENCODE`` is ``1`` (OpenCode sets it for every command its model runs, with
``OPENCODE_SESSION_ID`` in v2 and ``OPENCODE_PID`` in v1). Then PyVISA's
``ResourceManager.open_resource`` and pyserial's ``Serial.open`` refuse an address without a
checkpoint for this OpenCode session (v1: this OpenCode process), and a read-only checkpoint
(only ``procedo-kit instrument query`` reads it); with neither id they refuse every address. The
kit's commands follow the same rule (:func:`refusal`, :func:`no_session`). PyVISA's simulated backend
(``@sim``) and fake resource managers never reach the guard.

``PROCEDO_INSTRUMENT_LOCK=off`` (:data:`LOCK`, any case) turns all of it off: the author takes
responsibility, instruments open as outside OpenCode and the kit needs no checkpoint.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import importlib.util
import json
import os
import re
import sys
import time
from pathlib import Path

#: What OpenCode sets for every command its model runs: the marker, v2's session id, v1's process id.
#: The one place naming them.
MARKER = "OPENCODE"
SESSION_ID = "OPENCODE_SESSION_ID"
PROCESS_ID = "OPENCODE_PID"
SESSION_VARIABLES = (MARKER, SESSION_ID, PROCESS_ID)
#: The author's off switch: ``off`` (any case) turns the lock off, any other value or none keeps it.
LOCK = "PROCEDO_INSTRUMENT_LOCK"
#: The checkpoint cases ``procedo-kit instrument checkpoint --case`` records.
CASES = ("nothing-wired", "wired-allowed", "read-only")
#: A checkpoint older than this lapses: a forgotten one never carries over to the same OpenCode
#: session continued the next day, or to a later OpenCode v1 process that got the same id.
LAPSE_S = 12 * 3600
#: v2's session ids: ``ses_`` + letters and digits, a scheduled run's child ``ses_aut_<id>_<run>``.
_SESSION_ID = re.compile(r"ses_[A-Za-z0-9]+(_[A-Za-z0-9]+)*")
#: Set while an open already checked runs: the serial port of a VISA serial resource, the
#: kit's own read of a read-only instrument.
_checked = contextvars.ContextVar("procedo_instrument_checked", default=False)


def state_dir() -> Path:
    """Where the checkpoints and the log are kept: ``<local data folder>/instrument``.

    The local data folder of ``procedo.core.app_identity.local_data_dir``, spelled again
    because a driver environment has no Procedo to ask (a test keeps the two equal)."""
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        base = Path.home() / ".cache"
    return base / "Procedo" / "instrument"


def run_id() -> str:
    """The OpenCode session the checkpoints belong to (``none`` outside OpenCode): in v2 a new
    session, a fork or a subagent has its own id, so it needs its own checkpoint; v1 gives only
    its process id."""
    session = os.environ.get(SESSION_ID, "")
    if _SESSION_ID.fullmatch(session):
        return session
    pid = os.environ.get(PROCESS_ID, "")
    return pid if re.fullmatch(r"[0-9]+", pid) else "none"


def checkpoints_file() -> Path:
    return state_dir() / f"checkpoints_{run_id()}.json"


def address_key(address: str) -> str:
    """VISA resource names are case-insensitive: one key for each spelling's case."""
    return address.strip().upper()


def read_checkpoints() -> dict:
    """This OpenCode session's checkpoints by :func:`address_key`, the lapsed ones left out."""
    try:
        data = json.loads(checkpoints_file().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        return {}
    oldest = time.time() - LAPSE_S
    return {key: entry for key, entry in data.items() if entry.get("time", 0) > oldest}


def missing_checkpoint(address: str) -> str:
    return (
        f"No approved instrument checkpoint for {address} in this OpenCode session. Run "
        f"`procedo-kit instrument checkpoint {address} --case <nothing-wired|wired-allowed|read-only>` "
        "(with --limits for wired-allowed) and wait for the user's answer first."
    )


def read_only(address: str) -> str:
    return (
        f"The checkpoint for {address} is read-only: send each query with "
        f'`procedo-kit instrument query {address} "<command>?"`, nothing else.'
    )


def lock_off() -> bool:
    """Whether the author turned the lock off (:data:`LOCK`)."""
    return os.environ.get(LOCK, "").lower() == "off"


def _locked() -> bool:
    """Whether the lock applies: under OpenCode, unless the author turned it off."""
    return os.environ.get(MARKER) == "1" and not lock_off()


def no_session() -> str | None:
    """Why no checkpoint applies here: under OpenCode with no valid session id."""
    if _locked() and run_id() == "none":
        return "OpenCode gave this command no session id: no instrument checkpoint applies to it."
    return None


def refusal(address: str, *, reads_only: bool = False) -> str | None:
    """Why ``address`` may not be used now, or ``None`` when it may (always with the lock off): a
    script's open or the kit's setting (``reads_only``: the kit's query, which a read-only
    checkpoint allows)."""
    if lock_off():
        return None
    reason = no_session()
    if reason is not None:
        return reason
    entry = read_checkpoints().get(address_key(address))
    if entry is None:
        return missing_checkpoint(address)
    if entry.get("case") == "read-only" and not reads_only:
        return read_only(address)
    return None


@contextlib.contextmanager
def checked():
    """Opens inside are not checked again: the caller checked them."""
    token = _checked.set(True)
    try:
        yield
    finally:
        _checked.reset(token)


def _guard(address: object) -> None:
    if _checked.get():
        return
    reason = refusal(str(address))
    if reason is not None:
        raise PermissionError(reason)


def _patch_pyvisa(module) -> None:
    original = module.ResourceManager.open_resource

    @functools.wraps(original)
    def open_resource(self, resource_name, *args, **kwargs):
        if type(self.visalib).__module__.split(".")[0] != "pyvisa_sim":
            _guard(resource_name)
        with checked():  # a serial resource opens its port through pyserial
            return original(self, resource_name, *args, **kwargs)

    module.ResourceManager.open_resource = open_resource


def _guard_open(cls) -> None:
    """``cls.open`` checks the port it opens, once per class; loop:// is a fake."""
    if getattr(cls.open, "_procedo_guarded", False) or cls.__module__.endswith("protocol_loop"):
        return
    original = cls.open

    @functools.wraps(original)
    def open(self):  # noqa: A001 - pyserial's name
        _guard(self.port)
        return original(self)

    open._procedo_guarded = True
    cls.open = open


def _patch_serial(module) -> None:
    if getattr(module, "Serial", None) is None:  # a platform pyserial does not support
        return
    _guard_open(module.Serial)
    for_url = module.serial_for_url

    @functools.wraps(for_url)
    def serial_for_url(url, *args, do_not_open=False, **kwargs):
        # A URL's handler (socket://, rfc2217://) is a class with an open of its own.
        port = for_url(url, *args, do_not_open=True, **kwargs)
        _guard_open(type(port))
        if not do_not_open:
            port.open()
        return port

    module.serial_for_url = serial_for_url


#: The modules patched right after they load, never imported before a script asks for them.
_PATCHES = {"pyvisa.highlevel": _patch_pyvisa, "serial": _patch_serial}


class _PatchOnLoad:
    """A meta-path finder that only wraps the loader of the modules in :data:`_PATCHES`."""

    def find_spec(self, name, path=None, target=None):
        patch = _PATCHES.get(name)
        if patch is None:
            return None
        sys.meta_path.remove(self)
        try:
            spec = importlib.util.find_spec(name)
        finally:
            sys.meta_path.insert(0, self)
        if spec is None or spec.loader is None:
            return spec
        execute = spec.loader.exec_module

        def exec_module(module):
            execute(module)
            patch(module)

        spec.loader.exec_module = exec_module
        return spec


def activate() -> None:
    """Called by the ``.pth`` line at each start of the Python: patches only under OpenCode with
    the lock on.

    Once: Python may read a venv's ``.pth`` files twice at start-up (seen with 3.12)."""
    if _locked() and not any(isinstance(finder, _PatchOnLoad) for finder in sys.meta_path):
        sys.meta_path.insert(0, _PatchOnLoad())
