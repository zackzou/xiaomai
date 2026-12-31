"""Tool registry and the three built-in tools: recall, skill_view, remember.

There is deliberately no tool that can modify the domain genome, config, ledger or
validator rules. ``remember`` goes through the same deterministic validator as the
evolution engine and appends a ledger record when it stores an entry.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from .errors import ValidationError, XiaomaiError
from .ledger import Ledger
from .memory import MemoryStore
from .skills import SkillStore
from .validator import Validator

logger = logging.getLogger("xiaomai.tools")

ToolHandler = Callable[[dict[str, Any]], str]


class Snapshotter(Protocol):
    """Full-state snapshots taken before any memory or skill write."""

    def create_snapshot(self) -> str: ...

    def discard_snapshot(self, snapshot_id: str) -> None: ...


def _error(message: str) -> str:
    return json.dumps({"error": message}, ensure_ascii=False)


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: ToolHandler


class ToolRegistry:
    """Holds tool specs and dispatches calls; handler errors become error strings."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._tools:
            raise ValidationError(f"工具已注册：{spec.name}")
        self._tools[spec.name] = spec

    def names(self) -> list[str]:
        return list(self._tools)

    def specs(self) -> list[dict[str, Any]]:
        """Return OpenAI-style function tool definitions."""
        return [
            {
                "type": "function",
                "function": {
                    "name": spec.name,
                    "description": spec.description,
                    "parameters": spec.parameters,
                },
            }
            for spec in self._tools.values()
        ]

    def call(self, name: str, arguments: str) -> str:
        spec = self._tools.get(name)
        if spec is None:
            return _error(f"未知工具：{name}")
        try:
            args = json.loads(arguments) if arguments.strip() else {}
        except json.JSONDecodeError:
            return _error("工具参数不是合法 JSON")
        if not isinstance(args, dict):
            return _error("工具参数必须是 JSON 对象")
        try:
            return spec.handler(args)
        except XiaomaiError as exc:
            return _error(str(exc))
        except Exception as exc:
            logger.exception("tool %s failed", name)
            return _error(f"工具执行失败：{type(exc).__name__}")


def build_default_tools(
    *,
    memory: MemoryStore,
    skills: SkillStore,
    validator: Validator,
    ledger: Ledger,
    session_id: str | None = None,
    snapshotter: Snapshotter | None = None,
    state_lock: Any = None,
) -> ToolRegistry:
    """Create a registry with ``recall``, ``skill_view`` and ``remember``."""
    lock = state_lock if state_lock is not None else threading.RLock()

    def recall(args: dict[str, Any]) -> str:
        query = args.get("query")
        if not isinstance(query, str) or not query.strip():
            return _error("缺少 query")
        raw_limit = args.get("limit", 5)
        try:
            limit = int(raw_limit)
        except (TypeError, ValueError):
            limit = 5
        limit = max(1, min(limit, 10))
        matches = memory.search(query.strip(), limit=limit)
        if matches:
            try:
                memory.record_hits(entry.id for entry in matches)
            except XiaomaiError as exc:
                logger.warning("记忆命中统计写入失败：%s", exc)
        return json.dumps(
            {
                "matches": [
                    {
                        "id": entry.id,
                        "kind": entry.kind,
                        "text": entry.text,
                        "tags": entry.tags,
                        "confidence": entry.confidence,
                    }
                    for entry in matches
                ]
            },
            ensure_ascii=False,
        )

    def skill_view(args: dict[str, Any]) -> str:
        name = args.get("name")
        if not isinstance(name, str) or not name.strip():
            return _error("缺少 name")
        skill = skills.get(name.strip())
        if skill is None:
            return _error(f"技能不存在：{name.strip()}")
        try:
            skills.record_hit(skill.name)
        except XiaomaiError as exc:
            logger.warning("技能使用统计写入失败：%s", exc)
        return skill.body

    def remember(args: dict[str, Any]) -> str:
        kind = args.get("kind", "fact")
        text = args.get("text")
        raw_tags = args.get("tags", [])
        raw_confidence = args.get("confidence", 0.7)
        try:
            confidence = float(raw_confidence)
        except (TypeError, ValueError):
            confidence = -1.0
        tags = list(raw_tags) if isinstance(raw_tags, list) else []
        with lock:
            result = validator.validate_memory(
                str(kind),
                text if isinstance(text, str) else "",
                tags,
                confidence,
                existing_texts=memory.texts(),
            )
            if not result.ok:
                ledger.append(
                    {
                        "type": "memory.agent_add",
                        "status": "rejected",
                        "payload": {
                            "kind": str(kind),
                            "tags": [str(tag) for tag in tags][:8],
                        },
                        "reasons": list(result.reasons),
                        "score": result.score,
                        "session_id": session_id,
                    }
                )
                return _error("；".join(result.reasons))
            snapshot_id: str | None = None
            if snapshotter is not None:
                snapshot_id = snapshotter.create_snapshot()
            try:
                entry = memory.add(
                    kind=str(kind).strip(),
                    text=text.strip() if isinstance(text, str) else "",
                    tags=list(result.tags),
                    confidence=confidence,
                    source="agent",
                )
            except ValidationError as exc:
                if snapshotter is not None and snapshot_id is not None:
                    snapshotter.discard_snapshot(snapshot_id)
                return _error(str(exc))
            ledger.append(
                {
                    "type": "memory.agent_add",
                    "status": "accepted",
                    "payload": {
                        "id": entry.id,
                        "kind": entry.kind,
                        "text": entry.text,
                        "tags": entry.tags,
                        "confidence": entry.confidence,
                        "snapshot": snapshot_id,
                    },
                    "reasons": [],
                    "score": result.score,
                    "session_id": session_id,
                }
            )
        return json.dumps({"stored": entry.id, "snapshot": snapshot_id}, ensure_ascii=False)

    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="recall",
            description="按关键词检索长期记忆，返回最相关的若干条领域记忆。",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "检索关键词"},
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 10,
                        "description": "返回条数，默认 5",
                    },
                },
                "required": ["query"],
            },
            handler=recall,
        )
    )
    registry.register(
        ToolSpec(
            name="skill_view",
            description="读取某个技能的完整正文（步骤、判据或模板）。",
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "技能名，来自技能索引"},
                },
                "required": ["name"],
            },
            handler=skill_view,
        )
    )
    registry.register(
        ToolSpec(
            name="remember",
            description=(
                "把值得长期保留的领域知识写入长期记忆（会经过领域相关性与安全校验）。"
                "只在信息以后还会反复用到时调用。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "kind": {
                        "type": "string",
                        "enum": ["fact", "preference", "lesson"],
                        "description": "记忆类型",
                    },
                    "text": {"type": "string", "description": "记忆正文"},
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "领域标签/关键词，至少一个",
                    },
                    "confidence": {
                        "type": "number",
                        "minimum": 0,
                        "maximum": 1,
                        "description": "置信度，默认 0.7",
                    },
                },
                "required": ["kind", "text", "tags"],
            },
            handler=remember,
        )
    )
    return registry
