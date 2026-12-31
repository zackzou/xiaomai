"""Long-term memory store.

``memory.json`` is the source of truth; ``MEMORY.md`` is regenerated on every write
for human readers. Every entry carries domain tags; total characters are hard-capped
by the immutable domain policy (``memory_budget_chars``). All public methods are
thread-safe.
"""

from __future__ import annotations

import json
import logging
import threading
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from .errors import StoreError, ValidationError
from .paths import InstancePaths
from .usage import UsageStat, UsageTracker
from .util import atomic_write_text, normalize_tags, tokenize, utc_now

logger = logging.getLogger("xiaomai.memory")

KINDS = ("fact", "preference", "lesson")


@dataclass
class MemoryEntry:
    id: str
    kind: str
    text: str
    tags: list[str]
    confidence: float
    source: str
    pinned: bool
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "text": self.text,
            "tags": list(self.tags),
            "confidence": self.confidence,
            "source": self.source,
            "pinned": self.pinned,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Any) -> MemoryEntry:
        if not isinstance(data, dict):
            raise StoreError("记忆条目必须是对象")
        entry_id = data.get("id")
        text = data.get("text")
        if not isinstance(entry_id, str) or not entry_id:
            raise StoreError("记忆条目缺少 id")
        if not isinstance(text, str):
            raise StoreError(f"记忆条目 {entry_id} 缺少正文")
        kind = data.get("kind", "fact")
        if kind not in KINDS:
            raise StoreError(f"记忆条目 {entry_id} 的 kind 非法：{kind}")
        raw_tags = data.get("tags")
        tags = normalize_tags(raw_tags) if isinstance(raw_tags, list) else []
        confidence = data.get("confidence", 0.7)
        if isinstance(confidence, bool) or not isinstance(confidence, int | float):
            raise StoreError(f"记忆条目 {entry_id} 的 confidence 非法")
        now = utc_now()
        return cls(
            id=entry_id,
            kind=kind,
            text=text,
            tags=tags,
            confidence=float(confidence),
            source=str(data.get("source", "manual")),
            pinned=bool(data.get("pinned", False)),
            created_at=str(data.get("created_at") or now),
            updated_at=str(data.get("updated_at") or now),
        )


def _check_shape(kind: str, text: str, tags: Iterable[object], confidence: float) -> list[str]:
    if kind not in KINDS:
        raise ValidationError("kind 必须是 fact、preference 或 lesson")
    if not text:
        raise ValidationError("记忆正文不能为空")
    norm_tags = normalize_tags(tags)
    if not norm_tags:
        raise ValidationError("记忆至少需要一个标签")
    if isinstance(confidence, bool) or not isinstance(confidence, int | float):
        raise ValidationError("confidence 必须是 0 到 1 之间的数字")
    if not 0.0 <= float(confidence) <= 1.0:
        raise ValidationError("confidence 必须在 0 到 1 之间")
    return norm_tags


class MemoryStore:
    """File-backed memory with budget enforcement, recall and markdown rendering."""

    def __init__(
        self,
        paths: InstancePaths,
        budget_chars: int,
        slug: str,
        *,
        lock: Any = None,
    ) -> None:
        self._paths = paths
        self._budget = budget_chars
        self._slug = slug
        self._lock = lock if lock is not None else threading.RLock()
        self._entries: list[MemoryEntry] | None = None
        self._usage = UsageTracker(paths.memory_usage, lock=self._lock)

    # -- persistence ---------------------------------------------------------

    def _load(self) -> list[MemoryEntry]:
        if self._entries is not None:
            return self._entries
        path = self._paths.memory_json
        if not path.exists():
            self._entries = []
            return self._entries
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise StoreError(f"记忆文件损坏：{path}（{exc}）") from exc
        if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
            raise StoreError(f"记忆文件格式错误：{path}")
        self._entries = [MemoryEntry.from_dict(item) for item in data["entries"]]
        return self._entries

    def _save(self) -> None:
        entries = self._load()
        state = {
            "version": 1,
            "updated_at": utc_now(),
            "entries": [entry.to_dict() for entry in entries],
        }
        atomic_write_text(
            self._paths.memory_json,
            json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        )
        atomic_write_text(self._paths.memory_md, self.render_markdown())

    def initialize(self) -> None:
        """Create empty memory files if they do not exist yet."""
        with self._lock:
            if self._paths.memory_json.exists():
                self._load()
                return
            self._entries = []
            self._save()

    # -- read ----------------------------------------------------------------

    def list(self) -> list[MemoryEntry]:
        with self._lock:
            return list(self._load())

    def get(self, entry_id: str) -> MemoryEntry | None:
        with self._lock:
            for entry in self._load():
                if entry.id == entry_id:
                    return entry
            return None

    def texts(self) -> list[str]:
        with self._lock:
            return [entry.text for entry in self._load()]

    def total_chars(self) -> int:
        with self._lock:
            return sum(len(entry.text) for entry in self._load())

    def search(self, query: str, limit: int = 5) -> list[MemoryEntry]:
        """Keyword / tag recall; returns at most ``limit`` entries, best first."""
        terms = tokenize(query)
        if not terms:
            return []
        with self._lock:
            entries = self._load()
        scored: list[tuple[float, str, MemoryEntry]] = []
        for entry in entries:
            haystack = entry.text.lower()
            tag_set = set(entry.tags)
            score = 0.0
            for term in terms:
                if term in tag_set:
                    score += 2.0
                elif term in haystack:
                    score += 1.0
            if score > 0:
                weighted = score * (0.5 + 0.5 * entry.confidence)
                scored.append((weighted, entry.updated_at, entry))
        scored.sort(key=lambda item: (item[2].pinned, item[0], item[1]), reverse=True)
        return [item[2] for item in scored[:limit]]

    def record_hits(self, entry_ids: Iterable[str]) -> None:
        """Increment recall counters for existing entries; unknown IDs are ignored."""
        with self._lock:
            existing = {entry.id for entry in self._load()}
            valid = [entry_id for entry_id in entry_ids if entry_id in existing]
            if valid:
                self._usage.record(valid)

    def usage(self) -> dict[str, UsageStat]:
        """Return a copy of the memory recall counters keyed by entry ID."""
        with self._lock:
            return self._usage.all()

    def usage_for(self, entry_id: str) -> UsageStat:
        with self._lock:
            return self._usage.get(entry_id)

    def _prune_usage(self, entries: Iterable[MemoryEntry]) -> None:
        try:
            self._usage.prune(entry.id for entry in entries)
        except StoreError as exc:
            logger.warning("记忆使用统计清理失败：%s", exc)

    def render_markdown(self) -> str:
        with self._lock:
            entries = list(self._load())
        lines = [
            f"# 长期记忆（{self._slug}）",
            "",
            "> 由 xiaomai 根据 memory.json 自动生成，请勿手工编辑。",
            "",
        ]
        if not entries:
            lines.append("（暂无）")
            return "\n".join(lines) + "\n"
        for kind in KINDS:
            group = [entry for entry in entries if entry.kind == kind]
            if not group:
                continue
            lines.extend([f"## {kind}", ""])
            for entry in group:
                pin = " · 置顶" if entry.pinned else ""
                lines.append(f"- **{entry.id}**{pin} {entry.text}")
                lines.append(
                    "  - tags: "
                    f"{', '.join(entry.tags)} · confidence: {entry.confidence:g}"
                    f" · source: {entry.source} · updated: {entry.updated_at}"
                )
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"

    def render_for_prompt(self) -> str:
        with self._lock:
            entries = list(self._load())
        if not entries:
            return "（暂无）"
        lines = []
        for entry in entries:
            tags = ", ".join(entry.tags)
            pin = "; pinned" if entry.pinned else ""
            lines.append(
                f"- [{entry.id}] ({entry.kind}; tags: {tags}; conf: {entry.confidence:g}{pin}) "
                f"{entry.text}"
            )
        return "\n".join(lines)

    # -- write ---------------------------------------------------------------

    def _check_budget(self, delta: int) -> None:
        total = self.total_chars() + delta
        if total > self._budget:
            raise ValidationError(
                f"记忆超出预算：{total} > {self._budget} 字，请先删除或替换旧条目"
            )

    def add(
        self,
        *,
        kind: str,
        text: str,
        tags: Iterable[object],
        confidence: float,
        source: str,
        pinned: bool = False,
    ) -> MemoryEntry:
        with self._lock:
            text = text.strip()
            norm_tags = _check_shape(kind, text, tags, confidence)
            entries = self._load()
            self._check_budget(len(text))
            now = utc_now()
            entry = MemoryEntry(
                id="M-" + uuid.uuid4().hex[:8],
                kind=kind,
                text=text,
                tags=norm_tags,
                confidence=float(confidence),
                source=source,
                pinned=pinned,
                created_at=now,
                updated_at=now,
            )
            entries.append(entry)
            self._save()
            return entry

    def replace(
        self,
        entry_id: str,
        *,
        kind: str | None = None,
        text: str | None = None,
        tags: Iterable[object] | None = None,
        confidence: float | None = None,
        source: str | None = None,
    ) -> MemoryEntry:
        with self._lock:
            entries = self._load()
            target: MemoryEntry | None = None
            for entry in entries:
                if entry.id == entry_id:
                    target = entry
                    break
            if target is None:
                raise ValidationError(f"记忆条目不存在：{entry_id}")
            new_kind = target.kind if kind is None else kind
            new_text = target.text if text is None else text.strip()
            raw_tags: Iterable[object] = target.tags if tags is None else tags
            new_confidence = target.confidence if confidence is None else confidence
            new_tags = _check_shape(new_kind, new_text, raw_tags, new_confidence)
            self._check_budget(len(new_text) - len(target.text))
            target.kind = new_kind
            target.text = new_text
            target.tags = new_tags
            target.confidence = float(new_confidence)
            if source is not None:
                target.source = source
            target.updated_at = utc_now()
            self._save()
            return target

    def remove(self, entry_id: str) -> None:
        with self._lock:
            entries = self._load()
            for index, entry in enumerate(entries):
                if entry.id == entry_id:
                    del entries[index]
                    self._save()
                    self._prune_usage(entries)
                    return
            raise ValidationError(f"记忆条目不存在：{entry_id}")

    # -- snapshots / rollback ------------------------------------------------

    def export_state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "version": 1,
                "entries": [entry.to_dict() for entry in self._load()],
            }

    def import_state(self, state: Any) -> None:
        """Replace all memory with a snapshot state (used by rollback)."""
        if not isinstance(state, dict) or not isinstance(state.get("entries"), list):
            raise StoreError("记忆快照格式错误")
        parsed = [MemoryEntry.from_dict(item) for item in state["entries"]]
        if len({entry.id for entry in parsed}) != len(parsed):
            raise StoreError("记忆快照中存在重复 ID")
        with self._lock:
            self._entries = parsed
            self._save()
            self._prune_usage(parsed)
