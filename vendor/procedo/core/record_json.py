"""A record as JSON text every storage and every server takes (``docs/plans/data_format.md`` §2,
Numbers: a value JSON cannot hold is never written as a number).

* **A float that is not finite** (a NaN or infinite reading, a trace's invalid sample) is
  written ``{"$numberDouble": "NaN"}`` (``"Infinity"``, ``"-Infinity"``: MongoDB Extended JSON's
  form): PostgreSQL's ``json`` and ``jsonb`` refuse the bare ``NaN`` token Python writes, and so
  does a strict JSON server. :func:`loads` reads it back as that float, so a record reads back as
  it went in. A text ``"NaN"`` stays a text.
* **Where:** a report's record, wherever it is written (:mod:`run_report`), and ``run.record``,
  the database's copy of a run's ``results.json`` (``evidence_db.record_rows``). ``results.json``
  itself is OpenHTF's record and keeps OpenHTF's forms: it travels as a file.
* **The one limit:** a record's own object holding exactly the key ``$numberDouble`` and one of
  those three texts reads back as the float. No reading makes one; any other such object stays
  as it is, and nothing here ever raises on it.

Qt-free, I/O-free.
"""

from __future__ import annotations

import json
import math
from typing import Any

#: The key of the object a float JSON cannot hold is written as.
NON_FINITE = "$numberDouble"
_TEXTS = ("NaN", "Infinity", "-Infinity")


def non_finite_text(value: float) -> str:
    """A float that is not finite as text: ``NaN``, ``Infinity`` or ``-Infinity`` — the record's
    ``$numberDouble`` and a measurement row's ``value_text`` alike."""
    return "NaN" if math.isnan(value) else "Infinity" if value > 0 else "-Infinity"


def dumps(record: Any, **kwargs: Any) -> str:
    """*record* as JSON text (``json.dumps``' *kwargs*), each float that is not finite written in
    the module's form; a record holding none is written as ``json.dumps`` writes it."""
    try:
        return json.dumps(record, allow_nan=False, **kwargs)
    except ValueError:  # a float that is not finite somewhere: only then is the record walked
        return json.dumps(_marked(record), allow_nan=False, **kwargs)


def _marked(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return {NON_FINITE: non_finite_text(value)}
    if isinstance(value, dict):
        return {k: _marked(v) for k, v in value.items()}
    # a tuple too: a report's record is built by the app, and JSON writes a tuple as a list
    return [_marked(v) for v in value] if isinstance(value, list | tuple) else value


def loads(text: str | bytes) -> Any:
    """JSON text as the record it holds, each ``{"$numberDouble": …}`` of the three texts the
    float it names (only an object is looked at: a trace's lists cost nothing more)."""
    return json.loads(text, object_hook=_float_of)


def _float_of(obj: dict) -> Any:
    if len(obj) == 1 and obj.get(NON_FINITE) in _TEXTS:
        return float(obj[NON_FINITE])
    return obj
