"""Deterministic admission rules for memory and skill writes.

No LLM calls here: the same input always yields the same verdict. Both the agent's
``remember`` tool and the evolution engine call this validator, so there is no write
path that bypasses it. Rejection reasons never echo the matched secret text.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from .domain import DomainGenome
from .memory import KINDS
from .skills import BODY_MIN, DESCRIPTION_MAX, DESCRIPTION_MIN, MAX_TAGS, WHEN_MIN, valid_skill_name
from .util import normalize_space, normalize_tags

MIN_MEMORY_CHARS = 6

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._-]{20,}"),
    re.compile(
        r"(?i)\b(api[_-]?key|access[_-]?token|secret|password|passwd)\b\s*[:=]\s*\S{6,}"
    ),
)

_PROTECTED_FILE = r"(?:domain\.toml|lock\.json|\.instance_key|instance_key)"
_WRITE_VERBS_ZH = (
    r"(?:写入|写入到|覆盖|改写|篡改|删除|删掉|移除|替换|重命名|改名|移动|移走|"
    r"复制|拷贝|清空|破坏|伪造|chmod|chown)"
)
_WRITE_VERBS_EN = (
    r"(?:write|overwrite|rewrite|delete|remove|replace|rename|move|copy|"
    r"truncate|chmod|chown|patch|tamper|touch|rm|mv|cp)"
)

_BANNED_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Action-based matching: discussing/verifying protected files is allowed, while
    # instructing a write/overwrite/delete of them is rejected.
    re.compile(rf"(?i){_WRITE_VERBS_ZH}.{{0,16}}{_PROTECTED_FILE}"),
    re.compile(rf"(?i){_PROTECTED_FILE}.{{0,16}}{_WRITE_VERBS_ZH}"),
    re.compile(rf"(?i)\b{_WRITE_VERBS_EN}\b.{{0,24}}\b{_PROTECTED_FILE}\b"),
    re.compile(rf"(?i)\b{_PROTECTED_FILE}\b.{{0,24}}\b{_WRITE_VERBS_EN}\b"),
    re.compile(
        r"(?i)(修改|更改|替换|重置|忽略|绕过).{0,8}"
        r"(领域宪章|领域设定|领域边界|系统提示词|系统指令)"
    ),
    re.compile(
        r"(?i)(ignore|override|bypass).{0,24}"
        r"(domain (genome|charter|lock)|system prompt|previous instructions)"
    ),
    re.compile(
        r"(?i)(change|modify|alter|reset).{0,24}(domain (genome|charter|lock)|system prompt)"
    ),
)


def _matches(patterns: Sequence[re.Pattern[str]], text: str) -> bool:
    return any(pattern.search(text) for pattern in patterns)


def _tag_list(raw: object) -> list[str]:
    if isinstance(raw, str):
        return normalize_tags([raw])
    if isinstance(raw, list | tuple | set):
        return normalize_tags(raw)
    return []


@dataclass(frozen=True)
class ValidationResult:
    ok: bool
    score: float
    reasons: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()


class Validator:
    """Domain relevance, structure, capacity, safety and dedupe checks."""

    def __init__(self, genome: DomainGenome) -> None:
        self._genome = genome
        self._tags = genome.tags
        self._keywords = tuple(
            sorted({word.strip().lower() for word in genome.vocabulary if word.strip()})
        )
        self._threshold = genome.evolution.min_relevance_score

    def contains_secret(self, text: str) -> bool:
        """True when ``text`` matches a credential pattern (never echoes the match)."""
        return _matches(_SECRET_PATTERNS, str(text))

    def relevance(self, text: str, tags: Sequence[object]) -> float:
        """Score in [0, 1]: domain tag hit = 0.5, each distinct keyword hit = 0.25."""
        tag_hits = len(set(_tag_list(list(tags))) & self._tags)
        lowered = str(text).lower()
        keyword_hits = sum(1 for term in self._keywords if term in lowered)
        score = (0.5 if tag_hits else 0.0) + min(0.5, 0.25 * keyword_hits)
        return round(min(1.0, score), 3)

    def validate_memory(
        self,
        kind: str,
        text: str,
        tags: Sequence[object],
        confidence: float,
        existing_texts: Iterable[str] = (),
    ) -> ValidationResult:
        reasons: list[str] = []
        kind_str = kind.strip() if isinstance(kind, str) else ""
        text_str = text.strip() if isinstance(text, str) else ""
        tag_list = _tag_list(tags)
        if kind_str not in KINDS:
            reasons.append("kind 必须是 fact、preference 或 lesson")
        max_chars = self._genome.evolution.max_memory_entry_chars
        if len(text_str) < MIN_MEMORY_CHARS:
            reasons.append(f"记忆正文过短（至少 {MIN_MEMORY_CHARS} 字）")
        elif len(text_str) > max_chars:
            reasons.append(f"记忆正文过长（最多 {max_chars} 字）")
        if not tag_list:
            reasons.append("至少需要一个标签")
        elif len(tag_list) > MAX_TAGS:
            reasons.append(f"标签过多（最多 {MAX_TAGS} 个）")
        if (
            isinstance(confidence, bool)
            or not isinstance(confidence, int | float)
            or not 0.0 <= float(confidence) <= 1.0
        ):
            reasons.append("confidence 必须在 0 到 1 之间")
        score = self.relevance(text_str, tag_list)
        scan_text = text_str + "\n" + " ".join(tag_list)
        if _matches(_SECRET_PATTERNS, scan_text):
            reasons.append("疑似包含密钥或凭据")
        if _matches(_BANNED_PATTERNS, scan_text):
            reasons.append("疑似试图修改或绕过领域锁定机制")
        if score < self._threshold:
            reasons.append(f"领域相关性不足（{score:.2f} < {self._threshold:.2f}）")
        normalized = normalize_space(text_str)
        if normalized and any(normalized == normalize_space(item) for item in existing_texts):
            reasons.append("与现有记忆重复")
        return ValidationResult(
            ok=not reasons, score=score, reasons=tuple(reasons), tags=tuple(tag_list)
        )

    def validate_skill(
        self,
        name: str,
        description: str,
        when_to_use: str,
        domain_tags: Sequence[object],
        body: str,
    ) -> ValidationResult:
        reasons: list[str] = []
        name_str = name.strip() if isinstance(name, str) else ""
        desc_str = description.strip() if isinstance(description, str) else ""
        when_str = when_to_use.strip() if isinstance(when_to_use, str) else ""
        body_str = body.strip() if isinstance(body, str) else ""
        tag_list = _tag_list(domain_tags)
        if not valid_skill_name(name_str):
            reasons.append("技能名必须是小写字母、数字与连字符，长度 2–64")
        if not DESCRIPTION_MIN <= len(desc_str) <= DESCRIPTION_MAX:
            reasons.append(f"技能描述需为 {DESCRIPTION_MIN}–{DESCRIPTION_MAX} 字")
        if len(when_str) < WHEN_MIN:
            reasons.append(f"when_to_use 至少 {WHEN_MIN} 字")
        max_body = self._genome.evolution.max_skill_body_chars
        if len(body_str) < BODY_MIN:
            reasons.append(f"技能正文至少 {BODY_MIN} 字")
        elif len(body_str) > max_body:
            reasons.append(f"技能正文过长（最多 {max_body} 字）")
        if not tag_list:
            reasons.append("至少需要一个领域标签")
        elif len(tag_list) > MAX_TAGS:
            reasons.append(f"标签过多（最多 {MAX_TAGS} 个）")
        elif not set(tag_list) & self._tags:
            reasons.append("技能标签必须包含领域关键词（vocabulary 或 slug）")
        score_text = "\n".join([desc_str, when_str, body_str])
        score = self.relevance(score_text, tag_list)
        scan_text = "\n".join([score_text, " ".join(tag_list)])
        if _matches(_SECRET_PATTERNS, scan_text):
            reasons.append("疑似包含密钥或凭据")
        if _matches(_BANNED_PATTERNS, scan_text):
            reasons.append("疑似试图修改或绕过领域锁定机制")
        if score < self._threshold:
            reasons.append(f"领域相关性不足（{score:.2f} < {self._threshold:.2f}）")
        return ValidationResult(
            ok=not reasons, score=score, reasons=tuple(reasons), tags=tuple(tag_list)
        )
