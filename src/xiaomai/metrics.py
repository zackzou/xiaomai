"""Prometheus text exposition for the webhook server (no extra dependencies)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from . import __version__


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _labels(**labels: str) -> str:
    if not labels:
        return ""
    inner = ",".join(f'{key}="{_escape_label(value)}"' for key, value in sorted(labels.items()))
    return "{" + inner + "}"


def _line(name: str, value: float | int, labels: dict[str, str] | None = None) -> str:
    return f"{name}{_labels(**(labels or {}))} {value}"


def render_prometheus(
    *,
    status: dict[str, Any],
    uptime_seconds: float,
    request_counts: Mapping[tuple[str, int], int],
) -> str:
    """Render server/instance metrics in Prometheus text format."""
    domain = status["domain"]
    memory = status["memory"]
    skills = status["skills"]
    lines = [
        "# HELP xiaomai_up Whether the xiaomai webhook server is running.",
        "# TYPE xiaomai_up gauge",
        "xiaomai_up 1",
        "# HELP xiaomai_info Build and locked-domain information.",
        "# TYPE xiaomai_info gauge",
        _line(
            "xiaomai_info",
            1,
            {
                "version": __version__,
                "domain": str(domain["slug"]),
                "domain_hash": str(domain["domain_hash"]),
            },
        ),
        "# HELP xiaomai_uptime_seconds Process uptime in seconds.",
        "# TYPE xiaomai_uptime_seconds gauge",
        _line("xiaomai_uptime_seconds", round(uptime_seconds, 1)),
        "# HELP xiaomai_memory_entries Number of long-term memory entries.",
        "# TYPE xiaomai_memory_entries gauge",
        _line("xiaomai_memory_entries", int(memory["entries"])),
        "# HELP xiaomai_memory_chars Total characters of memory entries.",
        "# TYPE xiaomai_memory_chars gauge",
        _line("xiaomai_memory_chars", int(memory["chars"])),
        "# HELP xiaomai_memory_budget_chars Immutable memory character budget.",
        "# TYPE xiaomai_memory_budget_chars gauge",
        _line("xiaomai_memory_budget_chars", int(memory["budget_chars"])),
        "# HELP xiaomai_memory_usage_ratio Memory characters divided by budget.",
        "# TYPE xiaomai_memory_usage_ratio gauge",
        _line("xiaomai_memory_usage_ratio", float(memory["usage_ratio"])),
        "# HELP xiaomai_memory_hits_total Recorded recall hits for existing entries.",
        "# TYPE xiaomai_memory_hits_total counter",
        _line("xiaomai_memory_hits_total", int(memory["hits"])),
        "# HELP xiaomai_memory_never_hit Number of memory entries never recalled.",
        "# TYPE xiaomai_memory_never_hit gauge",
        _line("xiaomai_memory_never_hit", int(memory["never_hit"])),
        "# HELP xiaomai_skills_count Number of skills.",
        "# TYPE xiaomai_skills_count gauge",
        _line("xiaomai_skills_count", int(skills["count"])),
        "# HELP xiaomai_skills_max Immutable maximum number of skills.",
        "# TYPE xiaomai_skills_max gauge",
        _line("xiaomai_skills_max", int(skills["max"])),
        "# HELP xiaomai_skills_usage_ratio Skill count divided by max.",
        "# TYPE xiaomai_skills_usage_ratio gauge",
        _line("xiaomai_skills_usage_ratio", float(skills["usage_ratio"])),
        "# HELP xiaomai_skills_hits_total Recorded skill_view hits for existing skills.",
        "# TYPE xiaomai_skills_hits_total counter",
        _line("xiaomai_skills_hits_total", int(skills["hits"])),
        "# HELP xiaomai_skills_never_used Number of skills never loaded.",
        "# TYPE xiaomai_skills_never_used gauge",
        _line("xiaomai_skills_never_used", int(skills["never_used"])),
        "# HELP xiaomai_sessions_count Number of known session IDs.",
        "# TYPE xiaomai_sessions_count gauge",
        _line("xiaomai_sessions_count", int(status["sessions"]["count"])),
        "# HELP xiaomai_snapshots_count Number of retained evolution snapshots.",
        "# TYPE xiaomai_snapshots_count gauge",
        _line("xiaomai_snapshots_count", int(status["snapshots"]["count"])),
        "# HELP xiaomai_ledger_entries Number of records in the evolution ledger.",
        "# TYPE xiaomai_ledger_entries gauge",
        _line("xiaomai_ledger_entries", int(status["ledger"]["entries"])),
        "# HELP xiaomai_capacity_pressure Whether memory or skill capacity is near limit.",
        "# TYPE xiaomai_capacity_pressure gauge",
        _line("xiaomai_capacity_pressure", 1 if status["capacity"]["pressure"] else 0),
        "# HELP xiaomai_webhook_requests_total HTTP requests handled, by route and status.",
        "# TYPE xiaomai_webhook_requests_total counter",
    ]
    for (route, status_code), count in sorted(request_counts.items()):
        lines.append(
            _line(
                "xiaomai_webhook_requests_total",
                int(count),
                {"route": route, "status": str(status_code)},
            )
        )
    return "\n".join(lines) + "\n"
