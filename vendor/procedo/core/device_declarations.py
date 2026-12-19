"""The packs' device declarations as the engine reads them: how each pack says a device of one
of its types lives — built, opened, closed, switched off — its settings (each kept on this PC
or with the project), its drive modes and its connection (the ``devices`` block of the pack's
``rules_index.json``, design round LC). The engine owns that reading
(``rules_packager_base.devices.declaration``, the ``device_declaration`` op of the project's
TOOLS engine); the app has no engine of its own.

As :mod:`bench_identity` does for addresses, the answers are read from a table the engine
filled before, off the GUI thread (:func:`resolve`); a device the table lacks raises
:class:`bench_identity.Unresolved`. Unlike an address's fold, a declaration is what the
project's installed bundle says: each project has its own table, kept under the bundle key it
was read with (``display_snapshot.kept_bundle_key``, what the project's engine is kept under
too). Once something says the bundle may have changed (``project_local_state.forget_resolved``:
every bundle swap, install and pull, and F5) the table answers nothing until :func:`resolve`
looked at the key again: the same bundle keeps its answers, another one starts empty. The
readers below each answer one question of a declaration the table gave: the drive modes and who
handles Manual, whether it powers something, which setting its switch-off sweeps
(:func:`off_channels_setting`), its identity and its endpoint. Every
:func:`bench_identity.resolve` reads the declarations of the benches it resolves (project open,
a test's change, the preflight, a session's admission), so the guards, the claims and the
windows find them read.
"""

from __future__ import annotations

import threading
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from . import bench_identity, project_local_state

_lock = threading.Lock()
#: project -> (the resolution generation and the bundle key it was read under, its table:
#: (pack, type) -> declaration | None, the pack declares none)
_tables: dict[str, tuple[int, tuple, dict]] = {}


def _key(bench: Mapping) -> tuple[str, str]:
    return str(bench.get("pack") or ""), str(bench.get("type") or "")


def _current(project_root: Path | str) -> dict:
    """The project's table, empty while its bundle may have changed since it was read."""
    kept = _tables.get(str(Path(project_root)))
    if kept is None or kept[0] != project_local_state.resolution_generation():
        return {}
    return kept[2]


def declaration(project_root: Path | str, bench: Mapping) -> dict | None:
    """The declaration of the device an inventory row *bench* of the project names (its ``pack``
    and ``type``); None when its pack declares no such device. Raises
    :class:`bench_identity.Unresolved` when the engine has not read it under the project's
    bundle yet."""
    try:
        return _current(project_root)[_key(bench)]
    except KeyError:
        pack, etype = _key(bench)
        raise bench_identity.Unresolved(
            f"the {etype} declaration of pack {pack!r} is not read yet"
        ) from None


def missing(project_root: Path | str, benches: Iterable[Mapping]) -> list[Mapping]:
    """The inventory rows whose declaration the project's table lacks, each pack and type once."""
    table, out = _current(project_root), {}
    for bench in benches:
        if _key(bench) not in table:
            out.setdefault(_key(bench), bench)
    return list(out.values())


def resolve(project_root: Path | str, benches: Iterable[Mapping]) -> str | None:
    """Have the project's TOOLS engine read the declaration of every device its table lacks
    under the bundle it has now; the error when it could not (None when every one is read). OFF
    the GUI thread only (the bundle key may be read from the disk)."""
    from .display_snapshot import kept_bundle_key, tools_answer

    generation = project_local_state.resolution_generation()  # before the key: a forget wins
    bundle, root = kept_bundle_key(project_root), str(Path(project_root))
    with _lock:
        kept = _tables.get(root)
        table = kept[2] if kept is not None and kept[1] == bundle else {}
        _tables[root] = (generation, bundle, table)
    todo = [{"pack": pack, "type": etype} for pack, etype in map(_key, missing(root, benches))]
    if not todo:
        return None
    out = tools_answer(project_root, {"op": "device_declaration", "devices": todo})
    if not out.get("ok"):
        return str(out.get("error"))
    with _lock:
        for device, decl in zip(todo, out["declarations"]):
            table[_key(device)] = decl
    return None


def of_inventory(
    project_root: Path | str, entries: Iterable[tuple[Any, Mapping]]
) -> dict[str, dict | None]:
    """``{eid: declaration}`` of a test's ``INVENTORY`` *entries* (``(eid, bench)`` each) in the
    project: what ``bench_values.is_bench_name`` reads a constant's device from. Raises
    :class:`bench_identity.Unresolved` when one is not read yet."""
    return {str(eid): declaration(project_root, bench) for eid, bench in entries}


# ---------------------------------------------------------------------------
# One declaration's answers (pure: a declaration the table gave, or None).
# ---------------------------------------------------------------------------


def drive_modes(decl: Mapping | None) -> list[str]:
    """Its drive modes, the default first: ``["remote"]``, ``["manual"]`` or both; a type its
    pack declares nothing for, or a declaration without ``drive_modes``, is manual only (the
    engine's twin: ``rules_packager_base.devices.drive_modes``)."""
    modes = (decl or {}).get("drive_modes")
    return list(modes) if isinstance(modes, list) and modes else ["manual"]


def has_switch(decl: Mapping | None, *, code: bool = False) -> bool:
    """Whether the remote/manual switch shows: the device has both drive modes — for a code test
    (*code*), only when its driver asks the operator itself in Manual (:func:`driver_takes_manual`):
    the test cannot ask for a device the app would drive by hand, so it needs it remote."""
    both = set(drive_modes(decl)) == {"remote", "manual"}
    return both and (not code or driver_takes_manual(decl))


def driver_takes_manual(decl: Mapping | None) -> bool:
    """Whether its driver is still created and called in Manual and asks the operator itself
    (``manual: "driver"``); else (``"app"``, the default) the app asks and never calls it."""
    return (decl or {}).get("manual") == "driver"


def powers_something(decl: Mapping | None) -> bool:
    """Whether the device powers something: its pack declares a switch-off (``safe_off`` not
    null) — the one rule of the preflight's warning, the session's badge, its end and the
    recovery."""
    return (decl or {}).get("safe_off") is not None


def hold(decl: Mapping | None) -> str | None:
    """Its session policy by default (``hold``: ``per_session`` / ``per_step``), None when its
    pack says none; the project's ``session_policies.json`` overrides it."""
    return (decl or {}).get("hold")


def off_channels_setting(decl: Mapping | None) -> str | None:
    """The setting whose channels its switch-off sweeps (``safe_off.each_channel``,
    ``"$channels"`` -> ``channels``); None when it declares none."""
    return _named(((decl or {}).get("safe_off") or {}).get("each_channel"))


def _setting(decl: Mapping, name: str) -> Mapping:
    return next((s for s in decl.get("settings") or () if s.get("name") == name), {})


def _named(value: Any) -> str | None:
    """The setting a declared ``$name`` value reads (``$$`` writes a literal ``$``)."""
    if isinstance(value, str) and value.startswith("$") and not value.startswith("$$"):
        return value[1:]
    return None


#: The fields each KNOWN connection type imposes in a declaration's ``connection`` line (its address
#: first), each a ``$setting`` of the pack's own, as the engine checks them: the ONLY place the app
#: gives a setting a meaning — the terminal, the scan / port lists and the folding of one port's
#: spellings read the address from it. A ``custom`` connection imposes none.
KNOWN_CONNECTIONS = {"visa": ("address",), "serial": ("port", "baud"), "ble": ("device",)}


def connection_settings(decl: Mapping | None) -> list[str]:
    """The settings a known connection's fields name, its address first; [] for a custom one and a
    device with no connection (manual only)."""
    connection = (decl or {}).get("connection") or {}
    fields = KNOWN_CONNECTIONS.get(connection.get("type"), ())
    return [name for name in map(_named, (connection.get(f) for f in fields)) if name]


def address_setting(decl: Mapping | None) -> str | None:
    """The setting a known connection's address is; None for a custom one (it has none)."""
    return next(iter(connection_settings(decl)), None)


def identity_settings(decl: Mapping | None) -> list[str]:
    """The settings that make two usages one instrument: a known connection's address, else
    every setting it keeps on this PC; none for a device with no connection (manual only)."""
    if address := address_setting(decl):
        return [address]
    if not (decl or {}).get("connection"):
        return []
    return [s["name"] for s in decl.get("settings") or () if s.get("keep") == "pc"]


def instrument_settings(decl: Mapping | None) -> list[str]:
    """What makes it one instrument (:func:`identity_settings`), then the rest of its
    connection's fields (a serial port's baud rate): what must match where test procedures
    share it, and what Test connection says it opened it at."""
    return list(dict.fromkeys(identity_settings(decl) + connection_settings(decl)))


def _value(decl: Mapping, bench: Mapping, name: str) -> Any:
    """The setting *name*'s value in *bench*; an empty one its default."""
    value = bench.get(name)
    return _setting(decl, name).get("default") if value in (None, "", []) else value


def typed(decl: Mapping | None, name: str, value: Any) -> Any:
    """*value* of the setting *name* as its declaration types it, as the engine's runner does
    (``"03"`` an integer 3; an empty one its default); one that does not convert as it is."""
    setting = _setting(decl or {}, name)
    if value in (None, "", []):
        value = setting.get("default")
    kind = setting.get("type")
    try:
        if value is None or kind in ("enum", "int_list"):
            return value
        if kind == "integer":  # as the engine holds it: int(); a kept "3.0" / "3.5" is its 3
            numeric = isinstance(value, (int, float)) and not isinstance(value, bool)
            return int(value) if numeric else int(float(str(value)))
        if kind == "number":
            numeric = isinstance(value, (int, float)) and not isinstance(value, bool)
            return value if numeric else float(value)
        if kind == "bool":
            return (
                value
                if isinstance(value, bool)
                else str(value).strip().lower() in ("1", "true", "yes", "on")
            )
    except (TypeError, ValueError):
        return value
    return str(value)


def probe_family(decl: Mapping | None) -> str | None:
    """The family :mod:`bench_identity` folds a known connection's address in: ``visa``, a serial
    or BLE device's ``port`` (one key for every spelling of one port); None for a custom
    connection and a device with none."""
    if address_setting(decl) is None:
        return None
    return "visa" if (decl.get("connection") or {}).get("type") == "visa" else "port"


def identity_probe(decl: Mapping | None, bench: Mapping) -> dict | None:
    """The bench dict :mod:`bench_identity` folds a known connection's address from (``{"visa":
    …}``, ``{"port": …}``: :func:`probe_family`); None for a custom connection and a device with
    none."""
    family = probe_family(decl)
    return None if family is None else {family: _value(decl, bench, address_setting(decl))}


def endpoint(decl: Mapping | None, bench: Mapping) -> str | None:
    """The canonical endpoint of the device an inventory row *bench* names, as its declared
    ``connection`` says: a VISA or serial address folded by the engine (``visa:…``, ``port:…``;
    a BLE port ``port:ble:<name>``). None for a manual one (``remote: False``) and when its first
    identity value is empty. A custom connection's endpoint is the engine's fold of the whole
    row (``custom:<type>:`` and its identity values: the host and the bench session fold it with
    one function), read from :mod:`bench_identity`'s table, never made by the app. Raises
    :class:`bench_identity.Unresolved` when the engine has not folded it yet."""
    names = identity_settings(decl)
    if bench.get("remote") is False or not names or _value(decl, bench, names[0]) in ("", None):
        return None
    probe = identity_probe(decl, bench)
    return bench_identity.endpoint(bench if probe is None else probe)
