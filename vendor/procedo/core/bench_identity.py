"""The bench's identities as the engine reads them: each address's canonical
endpoint (one key for every spelling of one physical port — a serial controller's
``COM22`` and a VISA instrument's ``ASRL22::INSTR`` are the same port) and each
bench dict's declared power channels. The engine owns that reading
(``rules_packager_base.bench_endpoints``, the ``bench_identity`` op of the
project's TOOLS engine); the app has no engine of its own.

The guards, the preflight and the recovery safe-off ask synchronously, on the GUI
thread, so the answers are read from a table the engine filled before, off the
GUI thread: for every test's claims at project open and whenever a test changes
(:func:`refresh`, with the display snapshot's sweep), and for any other address
on demand (:func:`resolve_later`); each resolution reads the devices' declarations
too (:mod:`device_declarations`). A bench the table lacks raises
:class:`Unresolved`: the caller refuses or keeps the device in its safe-off —
two addresses are never assumed distinct. The table only grows: an answer is a
pure function of its bench row (a custom connection's identity is several of its
settings, its pack says which: the engine folds it).
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Iterable, Mapping
from pathlib import Path

from . import bench_values, test_format, workers

logger = logging.getLogger(__name__)

# The families an address typed by hand (a probe: no ``pack``) is folded in, one key each:
# ``{"visa": …}`` or ``{"port": …}`` (the engine's ``bench_endpoints.PROBE_FAMILIES``); a
# device's own address is the setting its declaration's connection names.
PROBE_FAMILIES = ("visa", "port")

_lock = threading.Lock()
_endpoints: dict = {}  # address spelling -> canonical endpoint | None (no address)
_channels: dict = {}  # channel declaration -> declared channels


class Unresolved(Exception):
    """The engine has not read this bench's identity yet."""


def _address_key(bench: Mapping) -> str:
    """What the engine folds *bench* from: the whole row (its pack and type say which of its
    settings make its identity — a custom connection's several ones too), but the session
    policy a guided run stamps on it at each ask."""
    row = {k: v for k, v in bench.items() if k != "session_policy"}
    return json.dumps(row, sort_keys=True, default=repr)


def _channel_key(bench: Mapping) -> str:
    return json.dumps(bench.get("channels"), sort_keys=True, default=repr)


def endpoint(bench: Mapping) -> str | None:
    """The canonical endpoint of ``bench`` (None: it names no address); raises
    :class:`Unresolved` when the engine has not read it yet."""
    try:
        return _endpoints[_address_key(bench)]
    except KeyError:
        raise Unresolved(f"the address of {_shown(bench)} is not resolved yet") from None


def channels(bench: Mapping) -> list[int]:
    """The declared power channels of ``bench``; raises :class:`Unresolved` when
    the engine has not read them yet."""
    try:
        return list(_channels[_channel_key(bench)])
    except KeyError:
        raise Unresolved(f"the channels of {_shown(bench)} are not resolved yet") from None


def _shown(bench: Mapping) -> str:
    """A probe's address, else the device the row names (its ``type``)."""
    found = next((str(bench[f]) for f in PROBE_FAMILIES if bench.get(f)), None)
    return found or (f"a {bench['type']}" if bench.get("type") else "a bench entry")


def missing(benches: Iterable[Mapping]) -> list[Mapping]:
    """The benches whose endpoint or channels the table lacks."""
    out = []
    for bench in benches:
        try:
            endpoint(bench)
            channels(bench)
        except Unresolved:
            out.append(bench)
    return out


def resolve(project_root: Path | str, benches: Iterable[Mapping]) -> str | None:
    """Have the project's TOOLS engine read every bench the table lacks, and each one's device
    declaration (``device_declarations.resolve``: every reader of a bench's power, drive modes
    and settings asks after this); the error when it could not (None when every one is read).
    OFF the GUI thread only."""
    from . import device_declarations
    from .display_snapshot import tools_answer

    benches = [dict(b) for b in benches]
    error = device_declarations.resolve(project_root, benches)
    if error:
        return error
    todo = missing(benches)
    if not todo:
        return None
    out = tools_answer(project_root, {"op": "bench_identity", "benches": todo})
    if not out.get("ok"):  # the guards refuse
        return str(out.get("error"))
    with _lock:
        for bench, ep, chans in zip(todo, out["endpoints"], out["channels"]):
            _endpoints[_address_key(bench)] = ep
            _channels[_channel_key(bench)] = list(chans)
    return None


def resolve_later(benches: Iterable[Mapping], project_root: Path | str) -> None:
    """:func:`resolve` on one of the app's workers, by *project_root*'s engine: the next ask
    finds the answers."""
    todo = [dict(b) for b in _unread(project_root, benches)]
    if not todo:
        return
    workers.submit(lambda: resolve(project_root, todo), name="bench-identity")


def refresh(
    project_root: Path | str,
    tests: Iterable[str] | None = None,
    sources: Mapping[str, str] | None = None,
    *,
    files=None,
) -> str | None:
    """Resolve the bench of every test's generated ``test.py`` (``tests``: only
    those folders; ``sources``: the project's texts already read, by folder — the others
    are read here), this PC's bench values in it — the claims every guard asks about. OFF
    the GUI thread only. Each text is parsed in a child process (``bench_claims.claims_apart``):
    a 200-step test's parse held this process's GIL ~100 ms, the window's too, at each project
    open, F5 and folder change."""
    from .bench_claims import claims_apart
    from .bench_inventory import for_script

    root = Path(project_root)
    sources = sources or {}
    try:
        folders = (
            list(tests)
            if tests is not None
            else [
                d.name
                for d in (root / "tests").iterdir()
                if test_format.is_test_folder(d.name) and d.is_dir()
            ]
        )
    except OSError:
        folders = []
    benches = []
    for folder in folders:
        if test_format.active_format(root / "tests" / folder) == test_format.CODE:
            continue  # its root test.py is its inactive text; it claims no instrument
        script = root / "tests" / folder / "test.py"
        try:
            inventory = for_script(script, files)
        except OSError as exc:
            logger.warning("Cannot resolve equipment for %s: %s", folder, exc)
            continue
        if inventory is not None:
            benches.extend(inventory.values())
            continue
        source = sources.get(folder)
        if source is None:
            try:
                source = script.read_text(encoding="utf-8")
            except OSError:
                continue
        source = bench_values.effective_source(script, source)  # the addresses this PC uses
        benches += [c.get("bench") or {} for c in claims_apart(folder, script, source)]
    return resolve(root, benches)


def unresolved_refusal(project_root: Path | str, claims_by_test: Mapping[str, list]) -> str | None:
    """Why a run over these claims is refused now — an address or a channel declaration or a
    device declaration the engine, asked here for those it has not read (an address just
    set), could not read; None when every one is read. OFF the GUI thread only."""
    todo = _unread(project_root, claim_benches(claims_by_test))
    if todo:
        resolve(project_root, todo)
        todo = _unread(project_root, todo)
    return refusal_text(todo) if todo else None


def _unread(project_root: Path | str, benches: Iterable[Mapping]) -> list[Mapping]:
    """The benches whose identity the table lacks, or whose device declaration the project's
    table does (:mod:`device_declarations`)."""
    from . import device_declarations

    return [b for b in benches if missing([b]) or device_declarations.missing(project_root, [b])]


def claim_benches(claims_by_test: Mapping[str, list]) -> list[Mapping]:
    return [c.get("bench") or {} for claims in claims_by_test.values() for c in claims]


def refusal_text(todo: list[Mapping]) -> str:
    """What a guard says while these benches are being read."""
    return f"Bench addresses are not resolved yet by the project's engine ({_shown(todo[0])}) — try again in a moment."
