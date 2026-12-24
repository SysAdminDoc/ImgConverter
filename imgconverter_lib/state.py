"""Versioned JSON state files: safe writes, safe reads, and what to do with bad ones.

Nothing here knows where the app keeps its files: every function takes the
path. Diagnostics go through ``log``, which the app points at its own log.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Callable


def _no_log(message: str, level: str = "INFO") -> None:
    pass


log: Callable[..., None] = _no_log


def set_logger(function: Callable[..., None]) -> None:
    """Send diagnostics to ``function(message, level=...)``."""
    global log
    log = function


def write_text_atomic(path: Path, text: str, encoding: str = "utf-8") -> None:
    """Write text via same-directory temp + replace so state files are never torn."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding=encoding) as fp:
            fp.write(text)
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def quarantine_path(path: Path) -> Path:
    """Return a collision-safe recovery name beside an app-owned state file."""
    path = Path(path)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    candidate = path.with_name(f"{path.name}.corrupt-{stamp}")
    suffix = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.corrupt-{stamp}-{suffix}")
        suffix += 1
    return candidate


def quarantine(path: Path, kind: str) -> Path | None:
    """Move corrupt app-owned state aside without putting its path in logs."""
    path = Path(path)
    if not path.is_file():
        return None
    candidate = quarantine_path(path)
    try:
        os.replace(path, candidate)
    except OSError:
        log(f"{kind} state quarantine failed", level="WARNING")
        return None
    log(f"{kind} state quarantined", level="WARNING")
    return candidate


def read_versioned_json(
    path: Path,
    kind: str,
    current_schema: int,
    *,
    schema_keys: tuple[str, ...] = ("schema_version",),
    allow_legacy_list: bool = False,
) -> tuple[object | None, str, int | None]:
    """Read a versioned JSON state document with safe upgrade outcomes.

    The status is one of ``missing``, ``legacy``, ``current``, ``unsupported``,
    ``unreadable`` or ``corrupt``.  Unsupported and unreadable documents remain
    at their original path; only a document that doesn't parse is moved to a
    timestamped quarantine file.
    """
    path = Path(path)
    if not path.is_file():
        return None, "missing", None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        # Often a virus scanner or a sync tool holding the file for a moment.
        log(f"{kind} couldn't be read ({exc.strerror or exc}); left as it is", level="WARNING")
        return None, "unreadable", None
    try:
        data = json.loads(text)
    except ValueError:
        quarantine(path, kind)
        return None, "corrupt", None

    schema_key = None
    if isinstance(data, dict):
        present = [key for key in schema_keys if key in data]
        if len(present) > 1 and any(data[key] != data[present[0]] for key in present[1:]):
            quarantine(path, kind)
            return None, "corrupt", None
        schema_key = present[0] if present else None
        raw_schema = data[schema_key] if schema_key else 0
    elif isinstance(data, list) and allow_legacy_list:
        raw_schema = 0
    else:
        quarantine(path, kind)
        return None, "corrupt", None

    if isinstance(raw_schema, bool):
        quarantine(path, kind)
        return None, "corrupt", None
    try:
        schema = int(raw_schema)
    except (TypeError, ValueError, OverflowError):
        quarantine(path, kind)
        return None, "corrupt", None
    if schema < 0:
        quarantine(path, kind)
        return None, "corrupt", None
    if schema > current_schema:
        log(
            f"{kind} schema v{schema} is newer than supported v{current_schema}; preserved",
            level="WARNING",
        )
        return None, "unsupported", schema

    canonical_key = schema_keys[0] if schema_keys else None
    status = "current" if schema == current_schema and schema_key == canonical_key else "legacy"
    return data, status, schema


def newer_schema_on_disk(
    path: Path, current_schema: int, schema_keys: tuple[str, ...] = ("schema_version",),
) -> int | None:
    """The schema of a state file a newer version wrote, which this one must not overwrite."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    for key in schema_keys:
        value = data.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > current_schema:
            return value
    return None
