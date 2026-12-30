"""Small shared helpers: time, hashing, atomic writes, text normalization."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import tempfile
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def utc_now() -> str:
    """Return the current UTC time as ``YYYY-MM-DDTHH:MM:SSZ``."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_now_compact() -> str:
    """Return the current UTC time as ``YYYYMMDDTHHMMSSZ`` (used in snapshot IDs)."""
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def sha256_hex(data: bytes) -> str:
    """Return the lowercase hex SHA-256 digest of ``data``."""
    return hashlib.sha256(data).hexdigest()


def canonical_json(value: Any) -> str:
    """Serialize ``value`` deterministically for hashing (sorted keys, no spaces)."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def atomic_write_bytes(path: Path, data: bytes, mode: int | None = None) -> None:
    """Write ``data`` to ``path`` atomically via a temp file in the same directory."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def atomic_write_text(path: Path, text: str, mode: int | None = None) -> None:
    """Write UTF-8 text to ``path`` atomically."""
    atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


def normalize_space(text: str) -> str:
    """Lowercase and collapse whitespace; used for dedupe comparison."""
    return " ".join(text.lower().split())


def normalize_tags(tags: Iterable[object]) -> list[str]:
    """Normalize tags: strip, lowercase, drop empties, dedupe while keeping order."""
    result: list[str] = []
    seen: set[str] = set()
    for raw in tags:
        tag = str(raw).strip().lower()
        if tag and tag not in seen:
            seen.add(tag)
            result.append(tag)
    return result


_ASCII_TERM_RE = re.compile(r"[a-z0-9_]+")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")


def tokenize(query: str) -> list[str]:
    """Split a query into ASCII words and CJK single chars / bigrams for recall."""
    lowered = query.lower()
    terms: list[str] = []
    seen: set[str] = set()

    def add(term: str) -> None:
        if term and term not in seen:
            seen.add(term)
            terms.append(term)

    for word in _ASCII_TERM_RE.findall(lowered):
        if len(word) >= 2:
            add(word)
    for run in _CJK_RUN_RE.findall(lowered):
        if len(run) == 1:
            add(run)
            continue
        for idx in range(len(run) - 1):
            add(run[idx : idx + 2])
    return terms


def truncate_chars(text: str, limit: int, suffix: str = "…") -> str:
    """Truncate ``text`` to at most ``limit`` characters, appending ``suffix`` if cut."""
    if len(text) <= limit:
        return text
    if limit <= len(suffix):
        return text[:limit]
    return text[: limit - len(suffix)] + suffix


def truncate_utf8(text: str, max_bytes: int, suffix: str = "…") -> str:
    """Truncate ``text`` so its UTF-8 encoding fits ``max_bytes``; never splits a character."""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    suffix_bytes = suffix.encode("utf-8")
    room = max(0, max_bytes - len(suffix_bytes))
    head = encoded[:room].decode("utf-8", errors="ignore")
    return head + suffix
