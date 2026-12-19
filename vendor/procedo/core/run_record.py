"""A run's record (``results.json``) as Bench reads it — the ONE reader of a result (Qt-free).

The record is OpenHTF's test record; Procedo only adds keys (``metadata.procedo`` for the run,
a ``procedo`` key on a phase or a measurement, ``file``/``label``/``reading`` on an attachment,
``step``/``then`` on an ``outcome_details`` entry). A text test's record, a code test's and
OpenHTF's own JSON are read by the same rules, a missing Procedo key reads as "not provided":

* a check (a row of the Expected table) is a measurement with validators; the table lists a text
  test's checks in its ``## Expected`` order (``procedo.order``), then any check without one (a
  code test's) in the record's order;
* a reading is a measurement without validators, or a check that judges its own value (no
  ``procedo.refs``: a code test's measurement is both); a text test's check carries its
  ``procedo.refs`` (the readings it judges, maybe none) and is named by its Expected line;
* Bench's verdict is ``metadata.procedo.verdict`` (PARTIAL and SKIP exist only there), else
  OpenHTF's ``outcome``, TIMEOUT shown as ERROR.
"""

from __future__ import annotations

import base64
import hashlib
import html
import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

#: What a result file that is no run record reads as.
NOT_A_RECORD = "This result is no run record."
#: The phase Procedo closes a record with: the checks whose step never ran.
NOT_REACHED = "Not reached"
_OPENHTF_TRIGGER = "trigger_phase"  # OpenHTF's own first phase: no step of the test

_VERDICT_OF_OUTCOME = {"TIMEOUT": "ERROR"}
_CHECK_VERDICT = {"PASS": "PASS", "FAIL": "FAIL"}  # UNSET, SKIPPED, PARTIALLY_SET: not judged

# A base unit's value is shown with the SI prefix that fits it (1.89e-06 s -> 1.89 µs); a
# prefixed or other unit (mV, %, degC) is shown as recorded. OpenHTF writes the ohm U+2126.
_SI_BASES = frozenset(
    {"V", "A", "s", "Hz", "\u2126", "\u03a9", "Ohm", "ohm", "W", "F", "H", "T", "J", "C"}
)
_SUFFIX_SHOWN = {"pct": "%"}  # OpenHTF's suffix -> what a person reads
_PREFIXES = (
    (1e-12, "p"),
    (1e-9, "n"),
    (1e-6, "µ"),
    (1e-3, "m"),
    (1.0, ""),
    (1e3, "k"),
    (1e6, "M"),
    (1e9, "G"),
)


class NotARecord(ValueError):
    """A result file this build cannot read as a record; its message says why."""


def require(data: Any) -> dict:
    """``data`` when it is a run record; :class:`NotARecord` (:data:`NOT_A_RECORD`) otherwise."""
    if isinstance(data, dict) and isinstance(data.get("phases"), list) and "outcome" in data:
        return data
    raise NotARecord(NOT_A_RECORD)


def no_result_record(test: str, description: str) -> dict:
    """The record Bench writes for a code test whose run ended without one (its child died before
    the adapter wrote it): an ERROR saying *description*, in OpenHTF's shape — the engine's
    ``run_record.failed_record`` across the border (the app never imports the engine)."""
    now = int(time.time() * 1000)
    return {
        "dut_id": "",
        "station_id": "",
        "start_time_millis": now,
        "end_time_millis": now,
        "outcome": "ERROR",
        "outcome_details": [{"code": "NO_RESULT", "description": description, "then": "stopped"}],
        "marginal": None,
        "metadata": {
            "test_name": test,
            "test_description": "",
            "procedo": {"verdict": "ERROR", "source": "code", "attachments": "separate"},
        },
        "phases": [],
        "subtests": [],
        "branches": [],
        "diagnosers": [],
        "diagnoses": [],
        "log_records": [],
    }


def procedo(record: dict) -> dict:
    """The run's Procedo additions (``metadata.procedo``); ``{}`` for OpenHTF's own JSON."""
    return _dict(_dict(record.get("metadata")).get("procedo"))


def with_procedo(record: dict, fields: dict) -> dict:
    """``record`` with ``fields`` added to its ``metadata.procedo`` (a new dict; the run's
    provenance, functions and packages, added after the run)."""
    metadata = dict(_dict(record.get("metadata")))
    metadata["procedo"] = {**procedo(record), **fields}
    return {**record, "metadata": metadata}


def verdict(record: dict) -> str:
    """Bench's verdict of the run (see the module rules); ``""`` when the record says none."""
    found = str(procedo(record).get("verdict") or record.get("outcome") or "")
    return _VERDICT_OF_OUTCOME.get(found, found)


def verdict_text(record: dict) -> str:
    """The verdict as a report shows it: ``PASS (marginal)`` for OpenHTF's marginal pass."""
    found = verdict(record)
    return f"{found} (marginal)" if found == "PASS" and record.get("marginal") is True else found


def ended(record: dict) -> datetime | None:
    """When the run ended, local time; ``None`` when not recorded (or no time)."""
    millis = record.get("end_time_millis")
    if isinstance(millis, bool) or not isinstance(millis, int | float):
        return None
    try:
        return datetime.fromtimestamp(millis / 1000)
    except (OverflowError, OSError, ValueError):
        return None


def problems(record: dict) -> list[dict]:
    """What went wrong (``outcome_details``: OpenHTF's code and description, with Procedo's
    step and what the run did then)."""
    return [d for d in _list(record.get("outcome_details")) if isinstance(d, dict)]


def _dict(found: Any) -> dict:
    """``found`` when it is a dict, else ``{}``: a malformed record reads as one without that
    part, never a raise (a badge read must not fail on it)."""
    return found if isinstance(found, dict) else {}


def _list(found: Any) -> list:
    """``found`` when it is a list, else ``[]`` (see :func:`_dict`)."""
    return found if isinstance(found, list) else []


def _phases(record: dict) -> list[dict]:
    return [p for p in _list(record.get("phases")) if isinstance(p, dict)]


@dataclass(frozen=True)
class Measurement:
    """One measurement of the record, a reading or a check (see the module rules)."""

    name: str
    outcome: str  # OpenHTF's: PASS, FAIL, UNSET, PARTIALLY_SET, SKIPPED
    measured: bool  # whether the record holds a value
    value: Any
    units: str  # the unit's suffix, "" for none
    validators: tuple[str, ...]
    refs: tuple[str, ...] | None  # a text check: the readings it judges; None: not given
    reason: str  # why it was not computed, "" when not said
    order: int | None  # a text check's position in ``## Expected``; None: not given
    key: str  # the criterion's stable key (``procedo.key``), else the name: its notes' key
    dimensions: tuple[str, ...]  # a dimensioned measurement's axis names
    phase: str
    step: Any  # Procedo's step number, None when not provided
    phase_index: int = 0  # its phase's place in the record: a loop's turns may share a name
    phase_limit: bool = False  # a code phase's own limit (``procedo.type``): its turn's value
    reading_name: str = ""  # its name in its step's line (``procedo.name``: ``scale``), or ""
    timestamp: bool = False  # a Timestamp's reading (``procedo.timestamp``): local time shown
    hex_digits: int = 0  # shown in hex, with these digits at least (``procedo.hex``); 0: not in hex

    @property
    def is_check(self) -> bool:
        return bool(self.validators)

    @property
    def is_reading(self) -> bool:
        return not self.validators or self.refs is None

    @property
    def verdict(self) -> str:
        """The check's verdict in Bench's words: PASS, FAIL, else SKIP (not judged)."""
        return _CHECK_VERDICT.get(self.outcome, "SKIP")

    @property
    def expression(self) -> str:
        """The Expected row's expression: a text check is named by it, a reading judged by its
        own validators shows them (``rise_time: x <= 5e-06``)."""
        if self.refs is not None:
            return self.name
        return f"{self.name}: {'; '.join(self.validators)}"

    def value_html(self) -> str:
        """The value as a report cell (escaped); ``N/A`` when not measured."""
        if not self.measured:
            return "N/A"
        if self.dimensions and isinstance(self.value, list):
            return _table_html(self.dimensions, self.value, self.units)
        if self.timestamp:
            return clock_text(self.value)
        if self.hex_digits:  # its exact decimal in the tooltip, as in the run view
            return f'<span title="{int(self.value)}">{hex_text(self.value, self.hex_digits)}</span>'
        return html.escape(report_value(self.value, self.units))


def measurements(record: dict) -> list[Measurement]:
    """Every measurement of the record, in the order it was recorded."""
    out = []
    for place, phase in enumerate(_phases(record)):
        step = _dict(phase.get("procedo")).get("step")
        for name, m in _dict(phase.get("measurements")).items():
            if not isinstance(m, dict):
                continue
            extra = _dict(m.get("procedo"))
            order, suffix = extra.get("order"), str(_dict(m.get("units")).get("suffix") or "")
            out.append(
                Measurement(
                    name=str(m.get("name", name)),
                    outcome=str(m.get("outcome") or ""),
                    measured=m.get("measured_value") is not None,
                    value=m.get("measured_value"),
                    units=_SUFFIX_SHOWN.get(suffix, suffix),
                    validators=tuple(str(v) for v in _list(m.get("validators"))),
                    refs=tuple(str(r) for r in extra["refs"])
                    if isinstance(extra.get("refs"), list)
                    else None,
                    reason=str(extra.get("reason") or ""),
                    order=order if isinstance(order, int) and not isinstance(order, bool) else None,
                    key=str(extra.get("key") or m.get("name", name)),
                    dimensions=tuple(
                        _dimension_name(d, i) for i, d in enumerate(_list(m.get("dimensions")))
                    ),
                    phase=str(phase.get("name") or ""),
                    step=extra.get("step", step),
                    phase_index=place,
                    phase_limit=extra.get("type") == "phase_limit",
                    reading_name=str(extra.get("name") or ""),
                    timestamp=extra.get("timestamp") is True,
                    hex_digits=_hex_digits(m),
                )
            )
    return out


def checks(record: dict) -> list[Measurement]:
    """The Expected table's rows: by ``procedo.order``, then the checks without one in the
    record's order (a stable sort)."""
    found = [m for m in measurements(record) if m.is_check]
    return sorted(found, key=lambda m: (m.order is None, m.order or 0))


def readings(record: dict) -> list[Measurement]:
    """Every reading, in the order recorded: a name measured in two phases (a loop's) is two."""
    return [m for m in measurements(record) if m.is_reading]


def by_name(found: list[Measurement]) -> dict[str, Measurement]:
    """``found`` by name, the last one recorded under a name winning: the reading a check's
    ``procedo.refs`` and an attachment's ``reading`` name."""
    return {m.name: m for m in found}


def by_phase(found: list[Measurement]) -> dict[int, dict[str, Measurement]]:
    """The readings each phase (its ``phase_index``) took itself, by name."""
    phases: dict[int, list[Measurement]] = {}
    for m in found:
        phases.setdefault(m.phase_index, []).append(m)
    return {place: by_name(taken) for place, taken in phases.items()}


def check_measured_html(check: Measurement, found: Mapping[str, Measurement]) -> str:
    """The Expected row's Measured cell (escaped): each reading the check judges
    (``{Vout} = 4.96 V``; a named one ``{1} scale = 0.2 V/div``; or why it was not computed: the
    reading's reason, else the check's), else the check's own value; a check not computed and with
    none of its readings says why."""
    if check.refs is None:
        return (
            html.escape(check.reason) if check.reason and not check.measured else check.value_html()
        )
    if not any(r in found for r in check.refs):
        if check.measured:
            return check.value_html()  # a check of CSV evidence carries its own measured value
        if check.reason:
            return html.escape(check.reason)
    parts = []
    for i, ref in enumerate(check.refs):
        reading = found.get(ref)
        why = (reading.reason or check.reason) if reading and not reading.measured else ""
        if why:
            parts.append(html.escape(why))
        else:
            named = (
                f" {html.escape(reading.reading_name)}" if reading and reading.reading_name else ""
            )
            value = reading.value_html() if reading else "N/A"
            if (
                not reading
                and isinstance(check.value, list)
                and len(check.value) == len(check.refs)
            ):
                value = html.escape(report_value(check.value[i], check.units))
            parts.append(f"{{{html.escape(ref)}}}{named} = {value}")
    return "<br>".join(parts) or "N/A"


@dataclass(frozen=True)
class Attachment:
    """A file the run kept: beside the record (``file``) or inside it (``data``, base64)."""

    name: str
    label: str
    file: str  # the file in the run folder, "" when inline
    data: str  # base64, "" when beside the record
    mimetype: str
    reading: str  # the reading it shows, "" for none


def attachments(record: dict) -> list[Attachment]:
    """Every attachment of the record, in the order of its phases."""
    return [att for att, _held in attachments_held(record)]


def attachments_held(record: dict) -> list[tuple[Attachment, dict]]:
    """Every attachment of the record, in the order of its phases, each with the object of the
    record that holds it: a copy of a record given to a program gets a field added there."""
    return [
        (
            Attachment(
                name=str(name),
                label=str(a.get("label") or name),
                file=str(a.get("file") or ""),
                data=str(a.get("data") or ""),
                mimetype=str(a.get("mimetype") or ""),
                reading=str(a.get("reading") or ""),
            ),
            a,
        )
        for phase in _phases(record)
        for name, a in _dict(phase.get("attachments")).items()
        if isinstance(a, dict)
    ]


#: How a run keeps its pictures and files (``metadata.procedo.attachments``): beside its record,
#: or inside it as OpenHTF writes them (base64 ``data``).
SEPARATE, SINGLE = "separate", "single"
#: Every way a run keeps its pictures and files (``config.json`` -> ``results.attachments``).
ATTACHMENT_MODES = (SEPARATE, SINGLE)


def inlined(record: dict, read: Callable[[str], bytes | None]) -> tuple[dict, list[str]]:
    """``record`` with each attachment kept beside it (``file``) inside it instead, as OpenHTF
    writes one (``mimetype``, ``sha1``, base64 ``data``; its ``label`` and ``reading`` kept), and
    ``metadata.procedo.attachments`` "single"; and the files so embedded, each once.
    ``read(file)``: the file's bytes, None to leave that attachment beside the record (so is one
    too big to hold). A new dict; no key the record did not have is added but that one."""
    embedded: list[str] = []
    found = _each_attachment(record, lambda att: _inside(att, read, embedded))
    return with_procedo(found, {"attachments": SINGLE}), embedded


def _each_attachment(record: dict, made: Callable[[Any], Any]) -> dict:
    """``record`` with each attachment of its phases as ``made(attachment)`` makes it: a new dict
    (a record without phases as it is)."""
    phases = [
        {**p, "attachments": {name: made(att) for name, att in p["attachments"].items()}}
        if isinstance(p, dict) and _dict(p.get("attachments"))
        else p
        for p in _list(record.get("phases"))
    ]
    return {**record, "phases": phases} if "phases" in record else record


def _inside(att: Any, read: Callable[[str], bytes | None], embedded: list[str]) -> Any:
    """One attachment of :func:`inlined`: inside the record, its file added to *embedded*; as it
    was when it names no file, or its file is not read or too big to hold."""
    file = str(att.get("file") or "") if isinstance(att, dict) else ""
    if not file:
        return att
    try:
        data = read(file)
        if data is None:
            return att
        inside = {
            **{k: v for k, v in att.items() if k != "file"},
            "sha1": hashlib.sha1(data).hexdigest(),
            "data": base64.b64encode(data).decode("ascii"),
        }
    except MemoryError:
        return att
    if file not in embedded:
        embedded.append(file)
    return inside


def with_sha1(record: dict, sha1: Mapping[str, str]) -> dict:
    """``record`` with the ``sha1`` of each attachment whose ``file`` *sha1* names (``{file:
    sha1}``: the run's PNG pictures as it stores them, compressed) made that one. A new dict; an
    attachment holding no ``sha1``, or an empty one (its file was not there when the run ended:
    the engine's word for a file missing), is left so."""

    def kept(att: Any) -> Any:
        file = str(att.get("file") or "") if isinstance(att, dict) else ""
        return {**att, "sha1": sha1[file]} if file in sha1 and att.get("sha1") else att

    return _each_attachment(record, kept)


def calls(record: dict) -> list[tuple[dict, dict[str, int]]]:
    """The ``Call`` steps' records, in the order they ran, each with the hex digits its step's readings
    show with (``{"30": 4}``: :attr:`Measurement.hex_digits`)."""
    out = []
    for phase in _phases(record):
        if made := _list(_dict(phase.get("procedo")).get("calls")):
            taken = _dict(phase.get("measurements")).items()
            in_hex = {key: _hex_digits(m) for key, m in taken if isinstance(m, dict)}
            out += [(call, in_hex) for call in made if isinstance(call, dict)]
    return out


def steps(record: dict) -> list[dict]:
    """The steps that ran, as the procedure's steps are listed (``{"n", "text"}``): what a
    test without a procedure (a code test) shows."""
    return [
        {
            "n": _dict(p.get("procedo")).get("step", i),
            "text": _dict(p.get("procedo")).get("text") or p.get("name", ""),
        }
        for i, p in enumerate(
            (p for p in _phases(record) if p.get("name") not in (_OPENHTF_TRIGGER, NOT_REACHED)), 1
        )
    ]


def log_lines(record: dict) -> list:
    """The run's log as the report lists it: each message (info and above) as text, each
    instrument exchange as ``{"cmd", "resp"}``."""
    out: list = []
    for entry in _list(record.get("log_records")):
        if not isinstance(entry, dict):
            continue
        exchange, level = entry.get("procedo"), entry.get("level") or 0
        if isinstance(exchange, dict) and "cmd" in exchange:
            out.append(exchange)
        elif not isinstance(level, int | float) or level >= 20:  # a level that is no number: shown
            out.append(str(entry.get("message", "")))
    return out


#: The significant digits a measured float shows, the values of a list the report shows (the
#: engine's ``value_forms.SHOWN_DIGITS`` and ``SHOWN_ITEMS``: the report writes a value as the run
#: view and the step's FAIL message do).
SHOWN_DIGITS = 7
SHOWN_ITEMS = 5


def meas_text(value: Any) -> str:
    """A measured value as the report writes it — the one writer of a value in the report (its
    measurement table, its Calls rows), the engine's ``value_forms.meas_text``, which the report
    cannot import, but a text unquoted (the help says so): a whole number with every digit and no
    ``.0`` (an integer, a float equal to one below 2**53: ``13``, ``10000053``); any other float to 7
    significant digits, never an exponent — none of a float's noise: a 32-bit reading and
    ``0.1 + 0.2 + 12.4`` read ``12.7`` —, ``NaN``, ``inf``, ``-inf``; a truth ``TRUE`` / ``FALSE``;
    a list by its first five values (``[0.1, 0.2, 0.3, 0.4, 0.5, … 3 more]``); anything else as its
    text."""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, list):
        shown = [meas_text(item) for item in value[:SHOWN_ITEMS]]
        shown += [f"… {len(value) - SHOWN_ITEMS} more"] if len(value) > SHOWN_ITEMS else []
        return f"[{', '.join(shown)}]"
    if not isinstance(value, float):
        return str(value)
    if _whole(value):
        return str(int(value))
    if math.isfinite(value):
        return format(Decimal(f"{value:.{SHOWN_DIGITS}g}"), "f")
    return "NaN" if math.isnan(value) else "inf" if value > 0 else "-inf"


def hex_text(value: Any, digits: int) -> str:
    """A whole value in hex, *digits* digits at least (``0x001A``): the engine's ``value_forms.hex_text``,
    which the report cannot import."""
    return f"0x{int(value):0{digits}X}"


def _hex_digits(measurement: dict) -> int:
    """The digits the engine says a reading shows in hex (``procedo.hex``), 0 when it does not."""
    digits = _dict(measurement.get("procedo")).get("hex")
    number = isinstance(measurement.get("measured_value"), int | float)
    return digits if type(digits) is int and number else 0


def clock_text(seconds: float) -> str:
    """A Timestamp's reading (the clock's seconds) as the local time it is, to the millisecond
    (``11:02:15.412``): the engine's ``value_forms.clock_text``, which the report cannot import."""
    moment = datetime.fromtimestamp(seconds)
    return f"{moment:%H:%M:%S}.{moment.microsecond // 1000:03d}"


def report_value(value: Any, units: str) -> str:
    """A measured value with its unit as the report writes it (:func:`meas_text`): a base unit's
    number with the SI prefix that fits it (``1.89 µs``, ``470 mA``, ``10 MHz``); an integer whose
    digits a prefix would cut keeps them all (a counter's ``10000053 Hz``, a bus reading), a whole
    float as that integer; a truth without its unit. The record keeps SI, not the written unit, so
    a whole reading in a unit below its base reads 7 digits (``10000053 ns`` is ``10.00005 ms``)."""
    if isinstance(value, bool):
        return meas_text(value)
    if _whole(value):
        value = int(value)
    number = isinstance(value, float) or (type(value) is int and _fits(value))
    if number and value and math.isfinite(value) and units in _SI_BASES:
        scale, prefix = max(
            (p for p in _PREFIXES if abs(value) >= p[0] * 0.9999), default=_PREFIXES[0]
        )
        return f"{meas_text(value / scale)} {prefix}{units}"
    return f"{meas_text(value)} {units}".strip()


def _whole(value: Any) -> bool:
    """Whether *value* is a float equal to an integer below 2**53, which it holds exactly, so it
    reads as that integer — the engine's twin is ``value_forms.meas_text``'s whole-number test."""
    return isinstance(value, float) and value.is_integer() and abs(value) < 2**53


def _fits(whole: int) -> bool:
    """Whether a prefix writes an integer exactly: its significant digits are no more than the 7
    shown (``10000000`` is ``10 M``, ``10000053`` keeps its digits), and a float holds it."""
    return abs(whole) <= 2**53 and len(str(abs(whole)).rstrip("0")) <= SHOWN_DIGITS


def _dimension_name(dimension: Any, i: int) -> str:
    if isinstance(dimension, dict):
        return str(
            dimension.get("name")
            or dimension.get("description")
            or dimension.get("uom_suffix")
            or f"dim {i + 1}"
        )
    return f"dim {i + 1}"


def _table_html(dimensions: tuple[str, ...], rows: list, units: str) -> str:
    """A dimensioned measurement as a small table: one column per dimension, then the value."""
    head = "".join(f"<th>{html.escape(d)}</th>" for d in (*dimensions, f"value {units}".strip()))
    body = "".join(
        "<tr>" + "".join(f"<td>{html.escape(report_value(c, ''))}</td>" for c in row) + "</tr>"
        for row in rows
        if isinstance(row, list | tuple)
    )
    return f'<table class="dimensioned"><tr>{head}</tr>{body}</table>'
