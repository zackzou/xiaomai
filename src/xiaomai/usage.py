"""Lightweight usage counters for memory recall and skill loading.

Usage lives in a JSON sidecar so it never changes memory/skill content or consumes
the domain memory budget. The counters are best-effort observability: callers that
record hits should treat a statistics write failure as non-fatal.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import StoreError
from .util import atomic_write_text, utc_now


@dataclass(frozen=True)
class UsageStat:
    """Hit count and last access time for one memory entry or skill."""

    hits: int = 0
    last_hit_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"hits": self.hits, "last_hit_at": self.last_hit_at}

    @classmethod
    def from_dict(cls, data: Any, *, source: str) -> UsageStat:
        if not isinstance(data, dict):
            raise StoreError(f"使用统计条目必须是对象：{source}")
        hits = data.get("hits", 0)
        last_hit_at = data.get("last_hit_at", "")
        if isinstance(hits, bool) or not isinstance(hits, int) or hits < 0:
            raise StoreError(f"使用统计 hits 非法：{source}")
        if not isinstance(last_hit_at, str):
            raise StoreError(f"使用统计 last_hit_at 非法：{source}")
        return cls(hits=hits, last_hit_at=last_hit_at)


class UsageTracker:
    """Thread-safe JSON sidecar mapping item keys to ``UsageStat`` values."""

    def __init__(self, path: Path, *, lock: Any = None) -> None:
        self._path = Path(path)
        self._lock = lock if lock is not None else threading.RLock()

    def _load(self) -> dict[str, UsageStat]:
        if not self._path.exists():
            return {}
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise StoreError(f"使用统计文件损坏：{self._path}（{exc}）") from exc
        if not isinstance(data, dict) or not isinstance(data.get("items"), dict):
            raise StoreError(f"使用统计文件格式错误：{self._path}")
        items: dict[str, UsageStat] = {}
        for key, value in data["items"].items():
            if not isinstance(key, str) or not key:
                raise StoreError(f"使用统计键非法：{self._path}")
            items[key] = UsageStat.from_dict(value, source=str(self._path))
        return items

    def _save(self, items: dict[str, UsageStat]) -> None:
        payload = {
            "version": 1,
            "updated_at": utc_now(),
            "items": {key: stat.to_dict() for key, stat in sorted(items.items())},
        }
        try:
            atomic_write_text(
                self._path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
            )
        except OSError as exc:
            raise StoreError(f"无法写入使用统计文件 {self._path}：{exc}") from exc

    def record(self, keys: Iterable[str], *, at: str | None = None) -> None:
        """Increment each distinct key once and update its last-hit timestamp."""
        unique = list(dict.fromkeys(str(key).strip() for key in keys if str(key).strip()))
        if not unique:
            return
        with self._lock:
            items = self._load()
            now = at or utc_now()
            for key in unique:
                previous = items.get(key, UsageStat())
                items[key] = UsageStat(hits=previous.hits + 1, last_hit_at=now)
            self._save(items)

    def all(self) -> dict[str, UsageStat]:
        with self._lock:
            return dict(self._load())

    def get(self, key: str) -> UsageStat:
        with self._lock:
            return self._load().get(key, UsageStat())

    def prune(self, valid_keys: Iterable[str]) -> None:
        """Drop counters whose memory entry or skill no longer exists."""
        valid = {str(key) for key in valid_keys}
        with self._lock:
            items = self._load()
            kept = {key: stat for key, stat in items.items() if key in valid}
            if len(kept) != len(items):
                self._save(kept)
