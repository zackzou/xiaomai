"""Skill store: ``skills/<name>/SKILL.md`` with TOML front matter.

Skills are progressively disclosed: the prompt only carries name/description/when_to_use,
and the body is loaded on demand. Writes are structural-checked here; domain relevance
and safety scans live in ``Validator`` (which the write paths call first).
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import threading
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .errors import StoreError, ValidationError
from .usage import UsageStat, UsageTracker
from .util import atomic_write_text, normalize_tags, tokenize, utc_now

if TYPE_CHECKING:
    from .domain import DomainGenome

logger = logging.getLogger("xiaomai.skills")

NAME_RE = re.compile(r"^[a-z][a-z0-9]*(-[a-z0-9]+)*$")
DESCRIPTION_MIN, DESCRIPTION_MAX = 8, 120
WHEN_MIN, WHEN_MAX = 4, 200
BODY_MIN = 30
MAX_TAGS = 8


def valid_skill_name(name: str) -> bool:
    """Return True when ``name`` is a safe skill directory name."""
    return isinstance(name, str) and 2 <= len(name) <= 64 and bool(NAME_RE.match(name))


def _toml_literal(value: str) -> str:
    # JSON strings are valid TOML basic strings (same escapes for quotes/newlines/unicode).
    return json.dumps(value, ensure_ascii=False)


@dataclass
class Skill:
    name: str
    description: str
    when_to_use: str
    domain_tags: list[str]
    body: str
    version: int = 1
    origin: str = "evolved"
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "when_to_use": self.when_to_use,
            "domain_tags": list(self.domain_tags),
            "body": self.body,
            "version": self.version,
            "origin": self.origin,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Any) -> Skill:
        if not isinstance(data, dict):
            raise StoreError("技能快照条目必须是对象")
        body = data.get("body", "")
        if not isinstance(body, str):
            raise StoreError("技能快照的 body 必须是字符串")
        return _skill_from_meta(data, body.strip(), source=str(data.get("name", "<snapshot>")))


def _skill_from_meta(meta: dict[str, Any], body: str, *, source: str) -> Skill:
    name = meta.get("name")
    description = meta.get("description")
    when_to_use = meta.get("when_to_use")
    raw_tags = meta.get("domain_tags")
    if not isinstance(name, str) or not valid_skill_name(name):
        raise StoreError(f"技能名非法：{source}")
    if not isinstance(description, str) or not description.strip():
        raise StoreError(f"技能缺少 description：{source}")
    if not isinstance(when_to_use, str) or not when_to_use.strip():
        raise StoreError(f"技能缺少 when_to_use：{source}")
    if not isinstance(raw_tags, list) or not all(isinstance(tag, str) for tag in raw_tags):
        raise StoreError(f"技能 domain_tags 必须是字符串列表：{source}")
    version = meta.get("version", 1)
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise StoreError(f"技能 version 非法：{source}")
    origin = meta.get("origin", "evolved")
    if not isinstance(origin, str) or not origin:
        raise StoreError(f"技能 origin 非法：{source}")
    return Skill(
        name=name,
        description=description.strip(),
        when_to_use=when_to_use.strip(),
        domain_tags=normalize_tags(raw_tags),
        body=body,
        version=version,
        origin=origin,
        created_at=str(meta.get("created_at", "")),
        updated_at=str(meta.get("updated_at", "")),
    )


def dump_skill(skill: Skill) -> str:
    """Serialize a skill to ``SKILL.md`` text (TOML front matter + body)."""
    tags = ", ".join(_toml_literal(tag) for tag in skill.domain_tags)
    front = [
        "+++",
        f"name = {_toml_literal(skill.name)}",
        f"description = {_toml_literal(skill.description)}",
        f"when_to_use = {_toml_literal(skill.when_to_use)}",
        f"domain_tags = [{tags}]",
        f"version = {int(skill.version)}",
        f"origin = {_toml_literal(skill.origin)}",
        f"created_at = {_toml_literal(skill.created_at)}",
        f"updated_at = {_toml_literal(skill.updated_at)}",
        "+++",
        "",
    ]
    return "\n".join(front) + skill.body.rstrip() + "\n"


def parse_skill_text(text: str, *, source: str = "<skill>") -> Skill:
    """Parse ``SKILL.md`` content; raises ``StoreError`` on malformed files."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "+++":
        raise StoreError(f"技能文件缺少 +++ 头：{source}")
    end = None
    for index in range(1, len(lines)):
        if lines[index].strip() == "+++":
            end = index
            break
    if end is None:
        raise StoreError(f"技能文件缺少结束 +++：{source}")
    try:
        meta = tomllib.loads("\n".join(lines[1:end]))
    except tomllib.TOMLDecodeError as exc:
        raise StoreError(f"技能元数据不是合法 TOML：{source}（{exc}）") from exc
    body = "\n".join(lines[end + 1 :]).strip()
    return _skill_from_meta(meta, body, source=source)


def genesis_skill(genome: DomainGenome) -> Skill:
    """Build the genesis skill installed at ``init`` from the domain genome."""
    in_scope = "\n".join(f"- {item}" for item in genome.scope.in_scope)
    out_scope = "\n".join(f"- {item}" for item in genome.scope.out_of_scope)
    principles = "\n".join(f"- {item}" for item in genome.principles)
    body = (
        f"# {genome.name} 领域工作准则\n\n"
        f"## 使命\n{genome.mission}\n\n"
        f"## 范围内\n{in_scope}\n\n"
        f"## 范围外\n{out_scope}\n\n"
        f"## 工作原则\n{principles}\n\n"
        "## 使用方式\n"
        "- 回答前先确认问题是否落在范围内；范围外直接说明边界，不展开作答。\n"
        "- 引用数据、文献或工艺参数时给出出处；无法核实的信息明确标注为推断。\n"
        "- 值得长期保留的领域知识用 remember 工具写入，由校验器决定是否接纳。\n"
    )
    now = utc_now()
    return Skill(
        name="domain-brief",
        description=f"{genome.name} 领域宪章与工作准则",
        when_to_use="每次任务开始前，确认领域边界、工作原则与输出要求",
        domain_tags=[genome.slug, *genome.vocabulary[:2]],
        body=body,
        version=1,
        origin="genesis",
        created_at=now,
        updated_at=now,
    )


class SkillStore:
    """Thread-safe skill directory with structural validation and versioning."""

    def __init__(self, skills_dir: Path, genome: DomainGenome, *, lock: Any = None) -> None:
        self._dir = Path(skills_dir)
        self._genome = genome
        self._lock = lock if lock is not None else threading.RLock()
        self._usage = UsageTracker(self._dir / ".usage.json", lock=self._lock)

    def initialize(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)

    def _path(self, name: str) -> Path:
        return self._dir / name / "SKILL.md"

    def _check_structure(
        self, name: str, description: str, when_to_use: str, domain_tags: Any, body: str
    ) -> list[str]:
        if not valid_skill_name(name):
            raise ValidationError("技能名必须是小写字母、数字与连字符，长度 2–64")
        if not isinstance(description, str) or not (
            DESCRIPTION_MIN <= len(description.strip()) <= DESCRIPTION_MAX
        ):
            raise ValidationError(f"技能描述需为 {DESCRIPTION_MIN}–{DESCRIPTION_MAX} 字")
        if not isinstance(when_to_use, str) or not (
            WHEN_MIN <= len(when_to_use.strip()) <= WHEN_MAX
        ):
            raise ValidationError(f"when_to_use 需为 {WHEN_MIN}–{WHEN_MAX} 字")
        max_body = self._genome.evolution.max_skill_body_chars
        if not isinstance(body, str) or not (BODY_MIN <= len(body.strip()) <= max_body):
            raise ValidationError(f"技能正文需为 {BODY_MIN}–{max_body} 字")
        if isinstance(domain_tags, str) or not isinstance(domain_tags, list | tuple):
            raise ValidationError("domain_tags 必须是列表")
        tags = normalize_tags(domain_tags)
        if not tags:
            raise ValidationError("至少需要一个领域标签")
        if len(tags) > MAX_TAGS:
            raise ValidationError(f"标签过多（最多 {MAX_TAGS} 个）")
        if not set(tags) & self._genome.tags:
            raise ValidationError("技能标签必须包含领域关键词（vocabulary 或 slug）")
        return tags

    def _read_file(self, path: Path) -> Skill:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise StoreError(f"无法读取技能文件 {path}：{exc}") from exc
        return parse_skill_text(text, source=str(path))

    def _write(self, skill: Skill) -> None:
        atomic_write_text(self._path(skill.name), dump_skill(skill))

    def list(self) -> list[Skill]:
        with self._lock:
            if not self._dir.is_dir():
                return []
            skills: list[Skill] = []
            for child in sorted(self._dir.iterdir(), key=lambda path: path.name):
                if not child.is_dir() or child.name.startswith("."):
                    continue
                path = child / "SKILL.md"
                if path.exists():
                    skills.append(self._read_file(path))
            return skills

    def get(self, name: str) -> Skill | None:
        if not valid_skill_name(name):
            return None
        path = self._path(name)
        if not path.is_file():
            return None
        with self._lock:
            return self._read_file(path)

    def exists(self, name: str) -> bool:
        return valid_skill_name(name) and self._path(name).is_file()

    def create(self, skill: Skill) -> Skill:
        with self._lock:
            tags = self._check_structure(
                skill.name, skill.description, skill.when_to_use, skill.domain_tags, skill.body
            )
            if self.exists(skill.name):
                raise ValidationError(f"技能已存在：{skill.name}")
            limit = self._genome.evolution.max_skills
            if len(self.list()) >= limit:
                raise ValidationError(f"技能数量已达上限（{limit}）")
            now = utc_now()
            stored = Skill(
                name=skill.name,
                description=skill.description.strip(),
                when_to_use=skill.when_to_use.strip(),
                domain_tags=tags,
                body=skill.body.strip(),
                version=1,
                origin=skill.origin or "evolved",
                created_at=now,
                updated_at=now,
            )
            self._write(stored)
            return stored

    def update(
        self,
        name: str,
        *,
        description: str,
        when_to_use: str,
        domain_tags: Any,
        body: str,
    ) -> Skill:
        with self._lock:
            existing = self.get(name)
            if existing is None:
                raise ValidationError(f"技能不存在：{name}")
            tags = self._check_structure(name, description, when_to_use, domain_tags, body)
            updated = Skill(
                name=name,
                description=description.strip(),
                when_to_use=when_to_use.strip(),
                domain_tags=tags,
                body=body.strip(),
                version=existing.version + 1,
                origin=existing.origin,
                created_at=existing.created_at,
                updated_at=utc_now(),
            )
            self._write(updated)
            return updated

    def delete(self, name: str) -> None:
        with self._lock:
            if not valid_skill_name(name) or not (self._dir / name).is_dir():
                raise ValidationError(f"技能不存在：{name}")
            shutil.rmtree(self._dir / name)
            self._prune_usage(self.list())

    def record_hit(self, name: str) -> None:
        """Increment the load counter for an existing skill."""
        with self._lock:
            if self.exists(name):
                self._usage.record([name])

    def usage(self) -> dict[str, UsageStat]:
        """Return a copy of the skill load counters keyed by skill name."""
        with self._lock:
            return self._usage.all()

    def usage_for(self, name: str) -> UsageStat:
        with self._lock:
            return self._usage.get(name)

    def _prune_usage(self, skills: list[Skill]) -> None:
        try:
            self._usage.prune(skill.name for skill in skills)
        except StoreError as exc:
            logger.warning("技能使用统计清理失败：%s", exc)

    def search(self, query: str, limit: int = 5) -> list[Skill]:
        terms = tokenize(query)
        if not terms:
            return []
        scored: list[tuple[float, Skill]] = []
        for skill in self.list():
            name = skill.name.lower()
            text = " ".join(
                [skill.description.lower(), skill.when_to_use.lower(), " ".join(skill.domain_tags)]
            )
            score = 0.0
            for term in terms:
                if term in name:
                    score += 2.0
                elif term in text:
                    score += 1.0
            if score > 0:
                scored.append((score, skill))
        scored.sort(key=lambda item: (item[0], item[1].name), reverse=True)
        return [item[1] for item in scored[:limit]]

    def index_for_prompt(self) -> str:
        skills = self.list()
        if not skills:
            return "（暂无）"
        return "\n".join(
            f"- {skill.name}: {skill.description}（适用：{skill.when_to_use}）" for skill in skills
        )

    def export_state(self) -> list[dict[str, Any]]:
        return [skill.to_dict() for skill in self.list()]

    def import_state(self, skills: Any) -> None:
        """Replace every skill with the snapshot content (used by rollback)."""
        if not isinstance(skills, list):
            raise StoreError("技能快照格式错误")
        parsed = [Skill.from_dict(item) for item in skills]
        names = [skill.name for skill in parsed]
        if len(set(names)) != len(names):
            raise StoreError("技能快照中存在重名技能")
        with self._lock:
            self._dir.mkdir(parents=True, exist_ok=True)
            for child in list(self._dir.iterdir()):
                if child.is_dir():
                    shutil.rmtree(child)
            for skill in parsed:
                self._write(skill)
            self._prune_usage(parsed)
