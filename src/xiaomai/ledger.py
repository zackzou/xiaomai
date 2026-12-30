"""Append-only, hash-chained evolution ledger.

Each line is ``{"seq", "ts", "prev_hash", "hash", "record"}`` and
``hash = sha256(canonical_json({seq, ts, prev_hash, record}))``.
The first entry's ``prev_hash`` is 64 zeros; any deletion, reordering or edit of a
line breaks verification. This is tamper *evidence* for a local instance.
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import LedgerIntegrityError, StoreError
from .util import canonical_json, sha256_hex, utc_now

GENESIS_PREV_HASH = "0" * 64


@dataclass(frozen=True)
class LedgerEntry:
    seq: int
    ts: str
    prev_hash: str
    hash: str
    record: dict[str, Any]


def _entry_hash(seq: int, ts: str, prev_hash: str, record: dict[str, Any]) -> str:
    body = {"seq": seq, "ts": ts, "prev_hash": prev_hash, "record": record}
    return sha256_hex(canonical_json(body).encode("utf-8"))


def _entry_from_obj(obj: Any, line_no: int) -> LedgerEntry:
    if not isinstance(obj, dict):
        raise LedgerIntegrityError(f"账本第 {line_no} 行必须是 JSON 对象")
    for key, expected in (("seq", int), ("ts", str), ("prev_hash", str), ("hash", str)):
        value = obj.get(key)
        if not isinstance(value, expected) or isinstance(value, bool):
            raise LedgerIntegrityError(f"账本第 {line_no} 行字段 {key} 缺失或类型错误")
    record = obj.get("record")
    if not isinstance(record, dict):
        raise LedgerIntegrityError(f"账本第 {line_no} 行字段 record 必须是对象")
    return LedgerEntry(
        seq=obj["seq"],
        ts=obj["ts"],
        prev_hash=obj["prev_hash"],
        hash=obj["hash"],
        record=record,
    )


class Ledger:
    """Thread-safe ledger reader/appender anchored to a JSONL file."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._entries: list[LedgerEntry] | None = None

    def _read_from_disk(self, *, allow_missing: bool) -> list[LedgerEntry]:
        if not self.path.exists():
            if allow_missing:
                return []
            raise LedgerIntegrityError(f"账本文件缺失：{self.path}（实例可能被篡改）")
        try:
            text = self.path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise LedgerIntegrityError(f"无法读取账本 {self.path}：{exc}") from exc
        entries: list[LedgerEntry] = []
        for line_no, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                raise LedgerIntegrityError(f"账本第 {line_no} 行为空行")
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as exc:
                raise LedgerIntegrityError(f"账本第 {line_no} 行不是合法 JSON") from exc
            entries.append(_entry_from_obj(obj, line_no))
        return entries

    def _load(self, *, allow_missing: bool) -> list[LedgerEntry]:
        if self._entries is not None:
            return self._entries
        entries = self._read_from_disk(allow_missing=allow_missing)
        self._entries = entries
        return entries

    def entries(self) -> list[LedgerEntry]:
        """Return all entries in order (loads from disk on first use)."""
        with self._lock:
            return list(self._load(allow_missing=False))

    def head(self) -> LedgerEntry | None:
        """Return the last entry, or ``None`` if the ledger file does not exist yet."""
        with self._lock:
            entries = self._load(allow_missing=True)
            return entries[-1] if entries else None

    def append(self, record: dict[str, Any]) -> LedgerEntry:
        """Append one record and return the stored entry."""
        if not isinstance(record, dict):
            raise StoreError("账本记录必须是字典")
        with self._lock:
            entries = self._load(allow_missing=True)
            if entries:
                last = entries[-1]
                seq, prev_hash = last.seq + 1, last.hash
            else:
                seq, prev_hash = 0, GENESIS_PREV_HASH
            ts = utc_now()
            entry_hash = _entry_hash(seq, ts, prev_hash, record)
            line = json.dumps(
                {
                    "seq": seq,
                    "ts": ts,
                    "prev_hash": prev_hash,
                    "hash": entry_hash,
                    "record": record,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
            except OSError as exc:
                raise StoreError(f"无法写入账本 {self.path}：{exc}") from exc
            entry = LedgerEntry(seq, ts, prev_hash, entry_hash, record)
            entries.append(entry)
            self._entries = entries
            return entry

    def verify(self) -> None:
        """Re-read the file and verify sequence numbers, previous hashes and hashes."""
        with self._lock:
            entries = self._read_from_disk(allow_missing=False)
            if not entries:
                raise LedgerIntegrityError("账本为空：缺少创世记录")
            prev_hash = GENESIS_PREV_HASH
            for index, entry in enumerate(entries):
                if entry.seq != index:
                    raise LedgerIntegrityError(
                        f"账本序号不连续：第 {index + 1} 条记录的 seq={entry.seq}"
                    )
                if entry.prev_hash != prev_hash:
                    raise LedgerIntegrityError(
                        f"账本第 {index + 1} 条记录的 prev_hash 与上一条不匹配"
                    )
                expected = _entry_hash(entry.seq, entry.ts, entry.prev_hash, entry.record)
                if expected != entry.hash:
                    raise LedgerIntegrityError(
                        f"账本第 {index + 1} 条记录的 hash 校验失败（内容被修改）"
                    )
                prev_hash = entry.hash
            self._entries = entries
