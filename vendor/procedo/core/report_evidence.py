"""A test's evidence (its run record's attachments) for the HTML report: each screenshot as an
embeddable image, filed under the reading it shows or, failing that, with the test's ungrouped
evidence. Any other file (a CSV a project function wrote) is shown by its name,
never embedded. A file the run lost (``evidence_missing``) is a placeholder that names it and
why it is not shown."""

from __future__ import annotations

import base64
import html
import logging
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from . import run_record
from .evidence_missing import NOT_FOUND, UNREACHABLE, missing_text
from .evidence_store import EvidenceError

log = logging.getLogger(__name__)

_IMAGE_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".svg": "image/svg+xml",
}
#: The types a picture inside the record is embedded as (a ``data:`` URI): raster images only.
_INLINE_MIME = frozenset(_IMAGE_MIME.values()) - {"image/svg+xml"}


#: How a picture's bytes are read: by default the file itself; a report passes the
#: reader that finds a pending run's picture on the store once it was uploaded mid-render.
ReadFile = Callable[[Path], bytes]


#: Why a picture of a report drawn again from its record is not shown: its run was deleted
#: (:mod:`report_rebuild`; a report never holds its pictures, they are read from the runs).
RUN_DELETED = "run_deleted"


def is_picture(att: run_record.Attachment) -> bool:
    """Whether the report embeds *att* as a picture: a raster image inside the record, or a
    file of the run that is an image."""
    if att.data:
        return att.mimetype in _INLINE_MIME
    name = att.file or att.name
    return Path(name).suffix.lower() in _IMAGE_MIME or att.mimetype.startswith("image/")


#: What a page says in place of a picture whose run was deleted, above its name.
_RUN_GONE = "Picture not available: its run was deleted."


def missing_sentence(name: str, why: str) -> str:
    """Why the file *name* is not shown, as plain text in the page's words: what a report tool
    gets in place of a picture (:mod:`report_tool_run`)."""
    return _RUN_GONE if why == RUN_DELETED else missing_text(name, why)


def missing_named(name: str, why: str) -> str:
    """:func:`missing_sentence` with the file's name, as the page names it after the sentence
    when the run is deleted: ``Picture not available: its run was deleted. (scope_1.png)``."""
    said = missing_sentence(name, why)
    return f"{said} ({name})" if why == RUN_DELETED else said


def _placeholder(name: str, why: str) -> str:
    """What the page shows in place of a file it cannot show, and its name."""
    if why == RUN_DELETED:
        # Imported here: a run's pictures (``run_pictures``) read this module's other names, and
        # the server kit, built from the modules its suites load, ships no markupsafe.
        from markupsafe import Markup

        return Markup(f"{_RUN_GONE}<br>") + name
    return missing_text(name, why)


def file_url(path: Path) -> str:
    """A picture on this PC, by its absolute path, as a page shows it (a file URL: a page of the
    app's own view has no size limit for it, as an embedded picture has)."""
    return f"file:///{path.as_posix()}"


#: What a run's page shows where a picture still being read will be (owner 2026-11-25).
LOADING = "Loading picture…"


def loading_src(page: int, name: str) -> str:
    """The light grey box a run's page shows in place of its picture *name* while it is read:
    an image, so it fits any report template's picture; *page* makes it this page's alone (a
    picture of another run's page never lands in it)."""
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="640" height="400">'
        f"<desc>{page} {html.escape(name)}</desc>"
        '<rect width="100%" height="100%" fill="#eeeeee"/>'
        '<text x="50%" y="50%" text-anchor="middle" dominant-baseline="middle" '
        f'font-family="Segoe UI, sans-serif" font-size="18" fill="#757575">{LOADING}</text>'
        "</svg>"
    )
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode("utf-8")).decode("ascii")


def image_to_base64(image_path: str | Path, read: ReadFile = Path.read_bytes) -> str | None:
    """Convert image file to base64 data URL. Returns None if file not found/readable; raises the
    EvidenceError of a store that did not answer for it."""
    try:
        path = Path(image_path)
        ext = path.suffix.lower()
        mime_type = _IMAGE_MIME.get(ext, "application/octet-stream")

        try:
            data = read(path)
        except (FileNotFoundError, IsADirectoryError):
            return None
        return f"data:{mime_type};base64,{base64.b64encode(data).decode('utf-8')}"
    except EvidenceError:
        raise
    except Exception as e:
        log.warning(f"Failed to encode image {image_path}: {e}")
        return None


def group_evidence(
    found: list[run_record.Attachment],
    result_dir: str,
    readings: dict[str, run_record.Measurement],
    use_file_urls: bool,
    read: ReadFile = Path.read_bytes,
    missing: Mapping[str, str] | None = None,
    sources: Mapping[str, str] | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    """Return (evidence by reading name, ungrouped evidence) for one test's run record;
    embedded pictures are read with ``read``, a picture inside the record is shown as it is. A
    file *missing* names (``{name: why}``, the run's) is an item with ``missing``, the sentence
    shown in its place, and nothing to embed. In a page of this PC's view (*use_file_urls*), a
    picture *sources* names (``{name: src}``, decided on a worker: its file, or the box a run's
    page shows while it is read, :func:`loading_src`) is shown from there, nothing looked at
    here."""
    missing = missing or {}
    sources = sources or {}
    evidence_by_reading: dict[str, list[dict[str, Any]]] = {}
    ungrouped_evidence: list[dict[str, Any]] = []

    for att in found:
        label, file_path = att.label, att.file or att.name
        shown = readings.get(att.reading)
        if att.reading and (shown is None or not shown.measured):
            # Evidence for a reading the test never took is shown ungrouped, saying why.
            why = "not computed" if shown is not None and shown.reason else "not measured"
            label = f"{label} (for {att.reading}, {why})"

        # Resolve relative evidence paths against the result directory
        resolved_path = file_path
        if att.file and result_dir and not Path(file_path).is_absolute():
            resolved_path = str(Path(result_dir) / file_path)

        # Use file:// URLs for QWebEngine previews to avoid the 2 MB
        # setHtml() limit.  Final reports embed base64 for portability.
        # A file that is no image is shown by its name: nothing to embed. A picture inside the
        # record is embedded only as a raster image.
        is_image = is_picture(att)
        image_src: str | None = None
        # The manifest names a run's files by their "/" path in it.
        lost = None if att.data or not att.file else missing.get(att.file.replace("\\", "/"))
        if lost is not None:
            is_image = False
        elif is_image and att.data:
            image_src = f"data:{att.mimetype};base64,{att.data}"
        elif is_image and use_file_urls and att.file.replace("\\", "/") in sources:
            image_src = sources[att.file.replace("\\", "/")]
        elif is_image:
            why = NOT_FOUND
            if use_file_urls and resolved_path and Path(resolved_path).is_file():
                image_src = file_url(Path(resolved_path).resolve())
            elif resolved_path:
                try:
                    image_src = image_to_base64(resolved_path, read)
                except EvidenceError as exc:
                    log.warning("Cannot read picture %s: %s", file_path, exc)
                    why = UNREACHABLE
            if image_src is None:  # never a path of this PC in the page: what is not there says so
                is_image, lost = False, why

        ev_item = {
            "label": label,
            "src": image_src,
            "file": file_path,
            "is_image": is_image,
            "missing": _placeholder(file_path, lost) if lost is not None else "",
        }

        if shown is not None and shown.measured:
            evidence_by_reading.setdefault(att.reading, []).append(ev_item)
        else:
            ungrouped_evidence.append(ev_item)

    return evidence_by_reading, ungrouped_evidence
