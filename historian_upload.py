"""Normalize bugreport ZIP uploads before they reach Battery Historian.

Battery Historian recursively unpacks every nested ZIP in an upload, collects all
files that look like a bugreport, and then uses one of them in Go map iteration
order, which is random. Xiaomi bugreport ZIPs often embed older "lite" bugreports
(for example ``FS/mnt/rescue/mqsas/UnhealthyBootLog/*.zip``). Historian then
sometimes parses the embedded report instead of the real one and renders an empty
timeline ("no report version found", Duration 0s).

This module rewrites each ZIP file part of a multipart upload into a ZIP that
contains only the main bugreport, so Historian always parses the right file. The
original file name is kept, so the UI still shows the uploaded ZIP name.
"""

from __future__ import annotations

import io
import posixpath
import re
import zipfile
from dataclasses import dataclass

ZIP_MAGIC = (b"PK\x03\x04", b"PK\x05\x06")
BUGREPORT_FIELDS = {"bugreport", "bugreport2"}
MAX_NESTED_DEPTH = 2
_NAME_RE = re.compile(rb'\bname="([^"]*)"', re.IGNORECASE)
_BOUNDARY_RE = re.compile(r'boundary=(?:"([^"]+)"|([^;\s]+))', re.IGNORECASE)


@dataclass(frozen=True)
class _Part:
    headers: bytes
    start: int
    end: int


def _boundary(content_type: str) -> bytes | None:
    if not content_type.lower().startswith("multipart/form-data"):
        return None
    match = _BOUNDARY_RE.search(content_type)
    if not match:
        return None
    return (match.group(1) or match.group(2)).encode("latin-1")


def _split_parts(body: bytes, boundary: bytes) -> list[_Part] | None:
    """Return part boundaries, or None when the body is not well-formed multipart."""
    delimiter = b"--" + boundary
    position = body.find(delimiter)
    if position < 0:
        return None
    position += len(delimiter)
    parts: list[_Part] = []
    while True:
        if body.startswith(b"--", position):
            return parts
        if not body.startswith(b"\r\n", position):
            return None
        position += 2
        header_end = body.find(b"\r\n\r\n", position)
        if header_end < 0:
            return None
        content_start = header_end + 4
        next_delimiter = body.find(b"\r\n" + delimiter, content_start)
        if next_delimiter < 0:
            return None
        parts.append(_Part(body[position:header_end], content_start, next_delimiter))
        position = next_delimiter + 2 + len(delimiter)


def _field_name(headers: bytes) -> str:
    for line in headers.split(b"\r\n"):
        if line.lower().startswith(b"content-disposition:"):
            match = _NAME_RE.search(line)
            if match:
                return match.group(1).decode("utf-8", errors="replace")
    return ""


def _is_bugreport_txt(name: str) -> bool:
    base = posixpath.basename(name).lower()
    return base.startswith("bugreport") and base.endswith(".txt")


def _select_main_bugreport(archive: zipfile.ZipFile, depth: int = 0) -> tuple[str, bytes] | None:
    """Find the main bugreport text in a ZIP: main_entry.txt first, then top-level files."""
    entries = {info.filename: info for info in archive.infolist() if not info.is_dir()}

    main_entry = entries.get("main_entry.txt")
    if main_entry is not None:
        target = archive.read(main_entry).decode("utf-8", errors="replace").strip().replace("\\", "/")
        info = entries.get(target) or entries.get(posixpath.basename(target))
        if info is not None:
            return posixpath.basename(info.filename), archive.read(info)

    top_level = [info for name, info in entries.items() if "/" not in name]
    reports = [info for info in top_level if _is_bugreport_txt(info.filename)]
    if reports:
        info = max(reports, key=lambda item: item.file_size)
        return posixpath.basename(info.filename), archive.read(info)

    # A ZIP that only wraps another bugreport ZIP (e.g. a re-zipped bugreport).
    if depth < MAX_NESTED_DEPTH:
        nested = [
            info for info in top_level
            if posixpath.basename(info.filename).lower().startswith("bugreport")
            and info.filename.lower().endswith(".zip")
        ]
        for info in sorted(nested, key=lambda item: item.file_size, reverse=True):
            try:
                with zipfile.ZipFile(io.BytesIO(archive.read(info))) as inner:
                    selected = _select_main_bugreport(inner, depth + 1)
            except zipfile.BadZipFile:
                continue
            if selected:
                return selected
    return None


def _single_report_zip(name: str, content: bytes) -> bytes:
    output = io.BytesIO()
    # ZIP_STORED keeps this fast; the archive only travels over loopback.
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
        archive.writestr(name, content)
    return output.getvalue()


def sanitize_historian_upload(body: bytes, content_type: str) -> tuple[bytes, list[str]]:
    """Rewrite bugreport ZIP parts so they contain only the main bugreport.

    Returns the (possibly unchanged) body and human-readable notes for logging.
    Any parsing problem leaves the body untouched so Historian behaves as before.
    """
    boundary = _boundary(content_type)
    if boundary is None:
        return body, []
    parts = _split_parts(body, boundary)
    if not parts:
        return body, []

    notes: list[str] = []
    replacements: dict[int, bytes] = {}
    for index, part in enumerate(parts):
        if _field_name(part.headers) not in BUGREPORT_FIELDS:
            continue
        if body[part.start:part.start + 4] not in ZIP_MAGIC:
            continue
        try:
            with zipfile.ZipFile(io.BytesIO(body[part.start:part.end])) as archive:
                selected = _select_main_bugreport(archive)
        except (zipfile.BadZipFile, OSError, ValueError, RuntimeError) as error:
            notes.append(f"kept original ZIP (could not read it: {error})")
            continue
        if selected is None:
            notes.append("kept original ZIP (no main bugreport found)")
            continue
        name, content = selected
        replacements[index] = _single_report_zip(name, content)
        notes.append(f"using main bugreport {name} ({len(content) / (1024 * 1024):.1f} MB)")

    if not replacements:
        return body, notes

    delimiter = b"--" + boundary
    chunks: list[bytes | memoryview] = []
    view = memoryview(body)
    for index, part in enumerate(parts):
        chunks += [delimiter, b"\r\n", part.headers, b"\r\n\r\n"]
        chunks.append(replacements.get(index, view[part.start:part.end]))
        chunks.append(b"\r\n")
    chunks += [delimiter, b"--\r\n"]
    return b"".join(chunks), notes


# --- Response trimming -------------------------------------------------------
# Historian returns every logcat tag as its own timeline series (System, Event,
# Radio logs). A busy bugreport yields ~180k rows / 38 MB of CSV, which freezes the
# browser while it builds the timeline. Keep the Battery History log intact and
# cap the other logs by dropping the noisiest tags (most rows) first.

import csv
import json
import os

LOG_CSV_BUDGET = int(os.environ.get("POWERAI_HISTORIAN_LOG_BUDGET_KB", "2048")) * 1024
PROTECTED_SOURCES = {"Battery History"}


def _trim_csv(text: str, budget: int) -> tuple[str, int, int]:
    """Return (csv_text, kept_metrics, dropped_metrics), noisiest metrics dropped first."""
    reader = csv.reader(io.StringIO(text))
    rows = list(reader)
    if not rows:
        return text, 0, 0
    header, data = rows[0], rows[1:]
    groups: dict[str, list[list[str]]] = {}
    for row in data:
        groups.setdefault(row[0] if row else "", []).append(row)
    sizes = {name: sum(sum(len(c) + 1 for c in r) for r in items) for name, items in groups.items()}
    kept: set[str] = set()
    used = 0
    for name in sorted(groups, key=lambda n: (len(groups[n]), sizes[n])):
        if used + sizes[name] > budget:
            continue
        kept.add(name)
        used += sizes[name]
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(header)
    for row in data:  # preserve original order
        if (row[0] if row else "") in kept:
            writer.writerow(row)
    return out.getvalue(), len(kept), len(groups) - len(kept)


def trim_historian_response(body: bytes) -> tuple[bytes, list[str]]:
    """Shrink oversized non-Battery-History logs in a Historian upload response."""
    if LOG_CSV_BUDGET <= 0 or len(body) < 4 * 1024 * 1024:
        return body, []
    try:
        payload = json.loads(body)
        notes: list[str] = []
        for upload in payload.get("UploadResponse") or []:
            for log in upload.get("historianV2Logs") or []:
                csv_text = log.get("csv") or ""
                if log.get("source") in PROTECTED_SOURCES or len(csv_text) <= LOG_CSV_BUDGET:
                    continue
                trimmed, kept, dropped = _trim_csv(csv_text, LOG_CSV_BUDGET)
                log["csv"] = trimmed
                notes.append(
                    f"trimmed {log.get('source')} log {len(csv_text) / 1048576:.1f} MB -> "
                    f"{len(trimmed) / 1048576:.1f} MB (kept {kept} series, dropped {dropped} noisiest)"
                )
        if not notes:
            return body, []
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), notes
    except Exception as error:  # noqa: BLE001 - never break a result because trimming failed
        return body, [f"kept original response (trim failed: {error})"]
