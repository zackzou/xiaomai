"""Capacity accounting and eviction candidates for memory and skills.

Usage is recorded by the agent tools (``recall`` / ``skill_view``). This module only
reads those counters and the current stores; it never deletes or rewrites anything.
Candidates are suggestions for the curator prompt or the operator, not automatic
actions.
"""

from __future__ import annotations

from typing import Any

from .memory import MemoryStore
from .skills import SkillStore
from .usage import UsageStat

PRESSURE_THRESHOLD = 0.8
DEFAULT_CANDIDATE_LIMIT = 5


def _ratio(used: int, capacity: int) -> float:
    if capacity <= 0:
        return 0.0
    return round(min(1.0, max(0.0, used / capacity)), 4)


def _memory_candidates(
    memory: MemoryStore, usage: dict[str, UsageStat], limit: int
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for entry in memory.list():
        if entry.pinned:
            continue
        stat = usage.get(entry.id, UsageStat())
        if stat.hits == 0:
            reason = "从未命中"
        elif stat.hits <= 2:
            reason = f"仅命中 {stat.hits} 次"
        else:
            reason = "命中较少且更新时间较早"
        candidates.append(
            {
                "id": entry.id,
                "chars": len(entry.text),
                "hits": stat.hits,
                "last_hit_at": stat.last_hit_at,
                "updated_at": entry.updated_at,
                "reason": reason,
            }
        )
    candidates.sort(key=lambda item: (item["hits"], item["updated_at"], item["id"]))
    return candidates[:limit]


def _skill_candidates(
    skills: SkillStore, usage: dict[str, UsageStat], limit: int
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for skill in skills.list():
        if skill.origin == "genesis":
            continue
        stat = usage.get(skill.name, UsageStat())
        if stat.hits == 0:
            reason = "从未使用"
        elif stat.hits <= 2:
            reason = f"仅加载 {stat.hits} 次"
        else:
            reason = "加载较少且更新时间较早"
        candidates.append(
            {
                "name": skill.name,
                "version": skill.version,
                "body_chars": len(skill.body),
                "hits": stat.hits,
                "last_hit_at": stat.last_hit_at,
                "updated_at": skill.updated_at,
                "reason": reason,
            }
        )
    candidates.sort(key=lambda item: (item["hits"], item["updated_at"], item["name"]))
    return candidates[:limit]


def build_capacity_report(
    *,
    memory: MemoryStore,
    skills: SkillStore,
    memory_budget_chars: int,
    max_skills: int,
    limit: int = DEFAULT_CANDIDATE_LIMIT,
    threshold: float = PRESSURE_THRESHOLD,
) -> dict[str, Any]:
    """Build a read-only capacity report with low-usage eviction candidates."""
    safe_limit = max(1, int(limit))
    memory_usage = memory.usage()
    skill_usage = skills.usage()
    entries = memory.list()
    skill_list = skills.list()
    memory_chars = sum(len(entry.text) for entry in entries)
    memory_hits = sum(memory_usage.get(entry.id, UsageStat()).hits for entry in entries)
    never_hit = sum(1 for entry in entries if memory_usage.get(entry.id, UsageStat()).hits == 0)
    pinned = sum(1 for entry in entries if entry.pinned)
    skill_hits = sum(skill_usage.get(skill.name, UsageStat()).hits for skill in skill_list)
    never_used = sum(
        1 for skill in skill_list if skill_usage.get(skill.name, UsageStat()).hits == 0
    )
    memory_ratio = _ratio(memory_chars, memory_budget_chars)
    skill_ratio = _ratio(len(skill_list), max_skills)
    reasons: list[str] = []
    if memory_ratio >= threshold:
        reasons.append(
            f"记忆字数已用 {memory_ratio * 100:.1f}%（{memory_chars}/{memory_budget_chars} 字）"
        )
    if skill_ratio >= threshold:
        used = len(skill_list)
        reasons.append(f"技能数量已用 {skill_ratio * 100:.1f}%（{used}/{max_skills} 个）")
    return {
        "threshold": threshold,
        "pressure": bool(reasons),
        "pressure_reasons": reasons,
        "memory": {
            "entries": len(entries),
            "chars": memory_chars,
            "budget_chars": memory_budget_chars,
            "usage_ratio": memory_ratio,
            "pinned": pinned,
            "never_hit": never_hit,
            "total_hits": memory_hits,
            "candidates": _memory_candidates(memory, memory_usage, safe_limit),
        },
        "skills": {
            "count": len(skill_list),
            "max": max_skills,
            "usage_ratio": skill_ratio,
            "never_used": never_used,
            "total_hits": skill_hits,
            "candidates": _skill_candidates(skills, skill_usage, safe_limit),
        },
    }


def _candidate_lines(report: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    memory = report["memory"]
    for item in memory["candidates"]:
        lines.append(
            f"- 记忆 {item['id']}：{item['reason']}；{item['chars']} 字；"
            f"最后命中 {item['last_hit_at'] or '从未'}；更新于 {item['updated_at']}"
        )
    skills = report["skills"]
    for item in skills["candidates"]:
        lines.append(
            f"- 技能 {item['name']}：{item['reason']}；正文 {item['body_chars']} 字；"
            f"最后使用 {item['last_hit_at'] or '从未'}；更新于 {item['updated_at']}"
        )
    return lines


def format_capacity_prompt(report: dict[str, Any]) -> str:
    """Compact capacity/usage block injected into the evolution prompt."""
    memory = report["memory"]
    skills = report["skills"]
    lines = [
        f"- 记忆：{memory['chars']}/{memory['budget_chars']} 字"
        f"（{memory['usage_ratio'] * 100:.1f}%），{memory['entries']} 条；"
        f"置顶 {memory['pinned']}；从未命中 {memory['never_hit']}；"
        f"命中合计 {memory['total_hits']}",
        f"- 技能：{skills['count']}/{skills['max']} 个"
        f"（{skills['usage_ratio'] * 100:.1f}%）；从未加载 {skills['never_used']}；"
        f"加载合计 {skills['total_hits']}",
    ]
    if report["pressure"]:
        lines.append("- 容量压力：" + "；".join(report["pressure_reasons"]))
        lines.append("- 必须先 replace/remove 合并或淘汰低价值条目腾出空间，再做 add/create。")
    else:
        lines.append("- 容量压力：正常。")
    candidates = _candidate_lines(report)
    if candidates:
        lines.append("- 低价值候选（仅建议，不表示必须删除）：")
        lines.extend(candidates)
    return "\n".join(lines)


def format_capacity_report(report: dict[str, Any]) -> str:
    """Human-readable capacity report for the CLI."""
    memory = report["memory"]
    skills = report["skills"]
    lines = [
        "容量报告",
        f"记忆：{memory['entries']} 条 / {memory['chars']} 字"
        f"（预算 {memory['budget_chars']}，已用 {memory['usage_ratio'] * 100:.1f}%）"
        f" · 置顶 {memory['pinned']} · 从未命中 {memory['never_hit']}"
        f" · 命中合计 {memory['total_hits']}",
        f"技能：{skills['count']}/{skills['max']}（已用 {skills['usage_ratio'] * 100:.1f}%）"
        f" · 从未加载 {skills['never_used']} · 加载合计 {skills['total_hits']}",
    ]
    if report["pressure"]:
        lines.append("压力：接近上限 · " + "；".join(report["pressure_reasons"]))
    else:
        lines.append("压力：正常")
    candidates = _candidate_lines(report)
    if candidates:
        lines.append("低价值候选（仅建议，不会自动删除）：")
        lines.extend(candidates)
    else:
        lines.append("低价值候选：无")
    return "\n".join(lines)
