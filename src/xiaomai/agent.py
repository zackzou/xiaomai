"""Session transcripts and the agent loop.

The agent never touches the network directly: it talks to an ``LLM`` protocol
object, executes tools through a per-reply registry, and persists only the final
user/assistant messages to the session JSONL file.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import prompts
from .config import Config
from .domain import DomainGenome
from .errors import StoreError, ValidationError
from .ledger import Ledger
from .llm import LLM, LLMResponse
from .memory import MemoryStore
from .skills import SkillStore
from .tools import Snapshotter, build_default_tools
from .util import utc_now
from .validator import Validator

_SAFE_SESSION_RE = re.compile(r"[^A-Za-z0-9_.-]")


class SessionStore:
    """Append-only JSONL transcripts, one file per session ID."""

    def __init__(self, sessions_dir: Path, *, lock: Any = None) -> None:
        self._dir = Path(sessions_dir)
        self._lock = lock if lock is not None else threading.RLock()

    def _path(self, session_id: str) -> Path:
        safe = _SAFE_SESSION_RE.sub("_", session_id)[:48]
        digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:16]
        return self._dir / f"{safe}-{digest}.jsonl"

    @staticmethod
    def _check_session(session_id: str) -> str:
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValidationError("session_id 不能为空")
        return session_id.strip()

    def append(self, session_id: str, role: str, content: str) -> None:
        session_id = self._check_session(session_id)
        if role not in ("user", "assistant"):
            raise ValidationError("role 必须是 user 或 assistant")
        record = {
            "ts": utc_now(),
            "session_id": session_id,
            "role": role,
            "content": content,
        }
        line = json.dumps(record, ensure_ascii=False)
        with self._lock:
            self._dir.mkdir(parents=True, exist_ok=True)
            with self._path(session_id).open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
                handle.flush()

    def records(self, session_id: str) -> list[dict[str, Any]]:
        session_id = self._check_session(session_id)
        path = self._path(session_id)
        if not path.exists():
            return []
        with self._lock:
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise StoreError(f"无法读取会话文件 {path}：{exc}") from exc
        records: list[dict[str, Any]] = []
        for line_no, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError as exc:
                raise StoreError(f"会话文件第 {line_no} 行不是合法 JSON：{path}") from exc
            if not isinstance(item, dict) or item.get("role") not in ("user", "assistant"):
                raise StoreError(f"会话文件第 {line_no} 行结构错误：{path}")
            if not isinstance(item.get("content"), str):
                raise StoreError(f"会话文件第 {line_no} 行缺少 content：{path}")
            item.setdefault("session_id", session_id)
            item.setdefault("ts", "")
            records.append(item)
        return records

    def messages(self, session_id: str, limit: int | None = None) -> list[dict[str, str]]:
        records = self.records(session_id)
        if limit is not None:
            if limit <= 0:
                return []
            records = records[-limit:]
        return [{"role": str(item["role"]), "content": str(item["content"])} for item in records]

    def count(self, session_id: str) -> int:
        return len(self.records(session_id))

    def list_ids(self) -> list[str]:
        if not self._dir.is_dir():
            return []
        ids: set[str] = set()
        with self._lock:
            paths = sorted(self._dir.glob("*.jsonl"))
        for path in paths:
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise StoreError(f"无法读取会话文件 {path}：{exc}") from exc
            for line in text.splitlines():
                if not line.strip():
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise StoreError(f"会话文件不是合法 JSON：{path}") from exc
                session_id = item.get("session_id") if isinstance(item, dict) else None
                if isinstance(session_id, str) and session_id:
                    ids.add(session_id)
                break
        return sorted(ids)


@dataclass
class Agent:
    """Domain-locked agent loop with tool calls and session persistence."""

    genome: DomainGenome
    memory: MemoryStore
    skills: SkillStore
    llm: LLM
    config: Config
    validator: Validator
    ledger: Ledger
    sessions: SessionStore
    snapshotter: Snapshotter | None = None
    state_lock: Any = None

    def system_prompt(self, *, now: str | None = None, channel: str | None = None) -> str:
        return prompts.agent_system_prompt(
            genome=self.genome,
            memory_text=self.memory.render_for_prompt(),
            skills_index=self.skills.index_for_prompt(),
            now=now or utc_now(),
            channel=channel,
        )

    def reply(self, session_id: str, text: str, channel: str | None = None) -> str:
        """Produce a reply for ``text`` and persist the exchange to the session."""
        if not isinstance(text, str) or not text.strip():
            raise ValidationError("消息内容不能为空")
        user_text = text.strip()
        lock = self.state_lock if self.state_lock is not None else nullcontext()
        with lock:
            history = self.sessions.messages(
                session_id, limit=self.config.agent.history_messages
            )
            system_content = self.system_prompt(channel=channel)
        registry = build_default_tools(
            memory=self.memory,
            skills=self.skills,
            validator=self.validator,
            ledger=self.ledger,
            session_id=session_id,
            snapshotter=self.snapshotter,
            state_lock=self.state_lock,
        )
        tool_specs = registry.specs()
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_content},
            *history,
            {"role": "user", "content": user_text},
        ]
        final_text: str | None = None
        for _ in range(self.config.agent.max_tool_rounds):
            response = self.llm.chat(messages, tools=tool_specs)
            if not response.tool_calls:
                final_text = response.content
                break
            messages.append(_assistant_tool_message(response))
            for call in response.tool_calls:
                result = registry.call(call.name, call.arguments)
                messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
        if final_text is None:
            # Tool rounds exhausted: ask once more without tools to force a text answer.
            response = self.llm.chat(messages, tools=None)
            final_text = response.content
        answer = final_text.strip() if final_text.strip() else "（模型未返回内容）"
        with lock:
            self.sessions.append(session_id, "user", user_text)
            self.sessions.append(session_id, "assistant", answer)
        return answer


def _assistant_tool_message(response: LLMResponse) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": response.content or "",
        "tool_calls": [
            {
                "id": call.id,
                "type": "function",
                "function": {"name": call.name, "arguments": call.arguments},
            }
            for call in response.tool_calls
        ],
    }
