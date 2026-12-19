"""The keys of ``app_settings.json``, declared once: each key's group (a preference, what the app
remembers, what it keeps itself), its JSON type and its default (:data:`KEYS`), and the reading
rule that puts a value of another type back on its default (:func:`typed_keys`).

:mod:`app_settings` reads and writes the file with them; the help's tables of the file and the
keys Bench's and Studio's sources use are tested against :data:`KEYS`
(tests/test_storage_settings_help.py). Qt-free, stdlib only.
"""

from __future__ import annotations

import copy
import logging
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger("procedo.core.app_settings")

#: The key the writer stamps in the file: this process, and the number of the last queued change
#: the file holds. A read applies only the queued changes after it.
STAMP = "_written"
#: :attr:`Key.default` of a key whose owner says what it reads when the file holds none.
OWNED = object()


@dataclass(frozen=True)
class Key:
    """One key of the settings file: what it is to the person (*group*: :data:`PREFERENCE`, a
    choice; :data:`HISTORY`, what the app remembers; :data:`KEPT`, written and checked by the app
    alone), the JSON type it holds (*kind*; *items*: a list's, ``None``: any), and its value when
    the file holds none or holds another type (:data:`OWNED`: its owner's)."""

    group: str
    kind: type | tuple[type, ...]
    default: Any = OWNED
    items: type | None = None


PREFERENCE, HISTORY, KEPT = "preference", "history", "kept"
RUN_SIDE_PANE, STUDIO_SIDE_PANE = "side_pane_collapsed", "studio_side_pane_collapsed"
EXPORT_PREVIEW_PANE = "export_preview_collapsed"
DEFAULT_MAX_VENVS = 5
#: Every key of the settings file, in one place: the help's tables, the getters' defaults and the
#: keys the app's and Studio's sources use are tested against it (tests/test_storage_settings_help).
KEYS: dict[str, Key] = {
    "operators": Key(PREFERENCE, list, [], str),
    "current": Key(PREFERENCE, (str, type(None)), None),
    "theme": Key(PREFERENCE, str, "original"),
    "indicators": Key(PREFERENCE, str, "classic"),
    "alert_sound": Key(PREFERENCE, bool, True),
    "break_on_fail": Key(PREFERENCE, bool, True),
    "max_venvs": Key(PREFERENCE, int, DEFAULT_MAX_VENVS),
    "default_evidence_root": Key(PREFERENCE, str, ""),
    "default_config": Key(PREFERENCE, (str, type(None)), None),
    "servers": Key(PREFERENCE, list),
    "library_server": Key(PREFERENCE, str),
    "evidence_database": Key(PREFERENCE, dict),
    "packages_off": Key(PREFERENCE, list, items=str),
    "self_test_bundle": Key(PREFERENCE, dict),
    "recent_projects": Key(HISTORY, list, [], str),
    "serial_history": Key(HISTORY, list, [], str),
    "last_export_folder": Key(HISTORY, (str, type(None)), None),
    "last_used_config": Key(HISTORY, (str, type(None)), None),
    "search_last_part_number": Key(HISTORY, str, ""),
    "search_last_board": Key(HISTORY, str, ""),
    "search_last_test": Key(HISTORY, str, ""),
    "bundle_capability_subset": Key(HISTORY, list, items=str),
    "bundle_skill_subset": Key(HISTORY, list, items=str),
    RUN_SIDE_PANE: Key(HISTORY, bool, False),
    STUDIO_SIDE_PANE: Key(HISTORY, bool, True),
    EXPORT_PREVIEW_PANE: Key(HISTORY, bool, False),
    "shared_wording_sets": Key(HISTORY, list, items=str),
    "published_wording_sets": Key(HISTORY, list, items=str),
    "report_export": Key(HISTORY, dict),
    "evidence_credentials": Key(KEPT, dict),
    "evidence_known_hosts": Key(KEPT, dict),
    "licence": Key(KEPT, dict),
    "packages_changed": Key(KEPT, str),
    "package_trust": Key(KEPT, list, items=str),
    STAMP: Key(KEPT, list),
}


def default(key: str) -> Any:
    """*key*'s value when the file holds none (a copy: a list default is never shared); ``None``
    for a key :data:`KEYS` does not declare or gives no default of its own (said in the log: a
    test fails on it, the app goes on)."""
    spec = KEYS.get(key)
    if spec is None or spec.default is OWNED:
        logger.warning("app_settings.default(%r): no default declared in KEYS", key)
        return None
    return copy.deepcopy(spec.default)


def number(value: Any, spec: Key) -> Any:
    """*value* as *spec*'s number type when it is one written the other way (JSON ``8.0`` for a
    whole number, ``8`` for a decimal one); else *value* as it is. A bool is never a number."""
    kinds = spec.kind if isinstance(spec.kind, tuple) else (spec.kind,)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return value
    if int in kinds and isinstance(value, float) and value.is_integer():
        return int(value)
    if float in kinds and isinstance(value, int):
        return float(value)
    return value


def fits(value: Any, spec: Key) -> bool:
    """*value* is of *spec*'s JSON type (a bool is never a number; ``8.0`` is a whole number)."""
    kinds = spec.kind if isinstance(spec.kind, tuple) else (spec.kind,)
    value = number(value, spec)
    return isinstance(value, kinds) and not (isinstance(value, bool) and bool not in kinds)


def typed_keys(data: dict[str, Any]) -> dict[str, Any]:
    """*data* with each declared key that holds another type (a hand edit: ``"operators": null``)
    back on its default, or left out when its owner gives the default; a list's items of another
    type left out, a number written the other way (``8.0``) taken as the declared one. Keys
    :data:`KEYS` does not declare are kept as they are. For READING only (``app_settings._filled``): the
    writer keeps on disk what the person wrote for every key a change does not set
    (``app_settings._merged``)."""
    for key, spec in KEYS.items():
        if key not in data:
            continue
        value = data[key] = number(data[key], spec)
        if not fits(value, spec):
            logger.warning("app_settings.json: %s holds %r, not used", key, value)
            if spec.default is OWNED:
                del data[key]
            else:
                data[key] = copy.deepcopy(spec.default)
        elif spec.items is not None:
            data[key] = [item for item in value if isinstance(item, spec.items)]
    return data


#: The keys every settings dict has, with their values when the file holds none.
FILLED: dict[str, Any] = {
    key: KEYS[key].default
    for key in (
        "operators",
        "current",
        "serial_history",
        "last_export_folder",
        "default_config",
        "recent_projects",
        "theme",
        "indicators",
    )
}
