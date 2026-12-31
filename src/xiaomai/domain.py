"""Domain genome: parsing, initialization, locking and verification.

The genome is immutable after ``init_instance``: no other module writes
``domain.toml`` or ``lock.json``. Verification recomputes the SHA-256 of the raw
file bytes and checks an HMAC-SHA256 signature made with the instance key, then
verifies the evolution ledger chain. Any byte change — including whitespace —
makes verification fail on purpose.
"""

from __future__ import annotations

import contextlib
import hmac
import json
import re
import secrets
import shutil
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import DEFAULT_CONFIG_TOML
from .errors import ConfigError, DomainLockError
from .ledger import Ledger
from .memory import MemoryStore
from .paths import InstancePaths
from .skills import SkillStore, genesis_skill
from .util import atomic_write_bytes, atomic_write_text, sha256_hex, utc_now

SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{1,40}$")


@dataclass(frozen=True)
class Scope:
    in_scope: tuple[str, ...]
    out_of_scope: tuple[str, ...]


@dataclass(frozen=True)
class EvolutionPolicy:
    memory_budget_chars: int = 6000
    max_skills: int = 40
    min_relevance_score: float = 0.5
    max_memory_entry_chars: int = 400
    max_skill_body_chars: int = 8000


@dataclass(frozen=True)
class DomainGenome:
    version: int
    name: str
    slug: str
    mission: str
    principles: tuple[str, ...]
    vocabulary: tuple[str, ...]
    metrics: tuple[str, ...]
    scope: Scope
    evolution: EvolutionPolicy

    @property
    def tags(self) -> frozenset[str]:
        """Domain tag set used for relevance checks: slug plus lowercase vocabulary."""
        return frozenset(
            {self.slug, *(word.strip().lower() for word in self.vocabulary if word.strip())}
        )

    def to_summary(self) -> str:
        """Plain-text charter summary injected into prompts."""
        lines = [
            f"名称：{self.name}（{self.slug}）",
            f"使命：{self.mission}",
            "范围内：",
            *(f"- {item}" for item in self.scope.in_scope),
            "范围外：",
            *(f"- {item}" for item in self.scope.out_of_scope),
            "工作原则：",
            *(f"- {item}" for item in self.principles),
            "领域关键词：" + "、".join(self.vocabulary),
        ]
        if self.metrics:
            lines.append("关注指标：" + "、".join(self.metrics))
        return "\n".join(lines)


def _require_str(
    data: dict[str, Any], key: str, *, min_len: int = 1, max_len: int | None = None
) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"领域宪章缺少字段或类型错误：{key}（需要非空字符串）")
    text = value.strip()
    if len(text) < min_len:
        raise ConfigError(f"领域宪章字段 {key} 至少需要 {min_len} 个字符")
    if max_len is not None and len(text) > max_len:
        raise ConfigError(f"领域宪章字段 {key} 最多 {max_len} 个字符")
    return text


def _require_str_list(
    data: dict[str, Any], key: str, *, min_items: int = 1, where: str = ""
) -> tuple[str, ...]:
    label = f"{where}.{key}" if where else key
    value = data.get(key)
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ConfigError(f"领域宪章字段 {label} 必须是字符串列表")
    items = tuple(item.strip() for item in value if item.strip())
    if len(items) < min_items:
        raise ConfigError(f"领域宪章字段 {label} 至少需要 {min_items} 项")
    return items


def _optional_int(data: dict[str, Any], key: str, default: int, low: int, high: int) -> int:
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"领域宪章字段 evolution.{key} 必须是整数")
    if not low <= value <= high:
        raise ConfigError(f"领域宪章字段 evolution.{key} 必须在 {low} 到 {high} 之间")
    return value


def _optional_float(
    data: dict[str, Any], key: str, default: float, low: float, high: float
) -> float:
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ConfigError(f"领域宪章字段 evolution.{key} 必须是数字")
    number = float(value)
    if not low <= number <= high:
        raise ConfigError(f"领域宪章字段 evolution.{key} 必须在 {low} 到 {high} 之间")
    return number


def _parse_evolution(data: dict[str, Any]) -> EvolutionPolicy:
    if not isinstance(data, dict):
        raise ConfigError("领域宪章字段 evolution 必须是表（table）")
    return EvolutionPolicy(
        memory_budget_chars=_optional_int(
            data, "memory_budget_chars", 6000, low=500, high=200_000
        ),
        max_skills=_optional_int(data, "max_skills", 40, low=1, high=500),
        min_relevance_score=_optional_float(
            data, "min_relevance_score", 0.5, low=0.0, high=1.0
        ),
        max_memory_entry_chars=_optional_int(
            data, "max_memory_entry_chars", 400, low=20, high=10_000
        ),
        max_skill_body_chars=_optional_int(
            data, "max_skill_body_chars", 8000, low=100, high=100_000
        ),
    )


def parse_genome(text: str) -> DomainGenome:
    """Parse and validate a domain genome from TOML text; raises ``ConfigError``."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"领域宪章不是合法 TOML：{exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError("领域宪章顶层必须是 TOML 表")
    version = data.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise ConfigError("领域宪章字段 version 必须是 ≥ 1 的整数")
    name = _require_str(data, "name", max_len=80)
    slug = _require_str(data, "slug")
    if not SLUG_RE.match(slug):
        raise ConfigError("领域宪章字段 slug 必须匹配 ^[a-z][a-z0-9-]{1,40}$")
    mission = _require_str(data, "mission", min_len=10)
    principles = _require_str_list(data, "principles")
    vocabulary = _require_str_list(data, "vocabulary")
    raw_metrics = data.get("metrics", [])
    if not isinstance(raw_metrics, list) or not all(isinstance(item, str) for item in raw_metrics):
        raise ConfigError("领域宪章字段 metrics 必须是字符串列表")
    metrics = tuple(item.strip() for item in raw_metrics if item.strip())
    scope_data = data.get("scope")
    if not isinstance(scope_data, dict):
        raise ConfigError("领域宪章缺少 [scope] 表")
    scope = Scope(
        in_scope=_require_str_list(scope_data, "in_scope", where="scope"),
        out_of_scope=_require_str_list(scope_data, "out_of_scope", where="scope"),
    )
    evolution = _parse_evolution(data.get("evolution", {}))
    return DomainGenome(
        version=version,
        name=name,
        slug=slug,
        mission=mission,
        principles=principles,
        vocabulary=vocabulary,
        metrics=metrics,
        scope=scope,
        evolution=evolution,
    )


def read_lock(paths: InstancePaths) -> dict[str, Any]:
    """Read and shape-check ``lock.json``."""
    try:
        data = json.loads(paths.lock.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise DomainLockError(f"实例未初始化：缺少 {paths.lock}") from exc
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DomainLockError(f"领域锁文件损坏：{paths.lock}（{exc}）") from exc
    if not isinstance(data, dict):
        raise DomainLockError("领域锁文件格式错误：顶层不是对象")
    for key, expected in (
        ("format", int),
        ("algorithm", str),
        ("genome_version", int),
        ("domain_hash", str),
        ("locked_at", str),
        ("signature", str),
    ):
        value = data.get(key)
        if not isinstance(value, expected) or isinstance(value, bool):
            raise DomainLockError(f"领域锁文件字段 {key} 缺失或类型错误")
    return data


def _materialize_instance(
    paths: InstancePaths, genome: DomainGenome, raw: bytes
) -> tuple[str, str]:
    paths.ensure_dirs()
    atomic_write_bytes(paths.domain, raw)
    key_hex = secrets.token_hex(32)
    atomic_write_text(paths.key, key_hex + "\n", mode=0o600)
    domain_hash = sha256_hex(raw)
    signature = hmac.new(
        key_hex.encode("ascii"), domain_hash.encode("ascii"), "sha256"
    ).hexdigest()
    locked_at = utc_now()
    lock = {
        "format": 1,
        "algorithm": "sha256",
        "genome_version": genome.version,
        "domain_hash": domain_hash,
        "locked_at": locked_at,
        "signature": signature,
    }
    atomic_write_text(paths.lock, json.dumps(lock, ensure_ascii=False, indent=2) + "\n")
    atomic_write_text(paths.config, DEFAULT_CONFIG_TOML)

    memory = MemoryStore(paths, genome.evolution.memory_budget_chars, genome.slug)
    memory.initialize()
    skills = SkillStore(paths.skills_dir, genome)
    skills.initialize()
    skills.create(genesis_skill(genome))

    ledger = Ledger(paths.ledger)
    ledger.append(
        {
            "type": "genesis",
            "status": "info",
            "payload": {"domain": genome.slug, "domain_hash": domain_hash},
            "reasons": [],
            "score": None,
            "session_id": None,
        }
    )
    atomic_write_text(paths.state, json.dumps({"sessions": {}}, ensure_ascii=False) + "\n")
    return domain_hash, locked_at


def _cleanup_partial_init(
    paths: InstancePaths,
    *,
    root_existed: bool,
    preexisting_files: set[Path],
    new_dirs: tuple[Path, ...],
) -> None:
    if not root_existed:
        shutil.rmtree(paths.root, ignore_errors=True)
        return
    for path in (
        paths.domain,
        paths.lock,
        paths.key,
        paths.config,
        paths.memory_json,
        paths.memory_md,
        paths.ledger,
        paths.state,
    ):
        if path not in preexisting_files:
            with contextlib.suppress(OSError):
                path.unlink()
    for directory in reversed(new_dirs):
        shutil.rmtree(directory, ignore_errors=True)


def init_instance(home: Path, domain_path: Path) -> dict[str, Any]:
    """Validate and lock a domain genome, then initialize a fresh instance."""
    home = Path(home).expanduser()
    paths = InstancePaths.at(home)
    if paths.lock.exists() or paths.domain.exists() or paths.key.exists():
        raise DomainLockError(
            f"实例已初始化（{home}）：领域初始化后不可更改；如需更换领域请使用新的目录"
        )
    domain_path = Path(domain_path).expanduser()
    if not domain_path.is_file():
        raise ConfigError(f"领域宪章文件不存在：{domain_path}")
    try:
        raw = domain_path.read_bytes()
        genome = parse_genome(raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise ConfigError("领域宪章文件必须是 UTF-8 编码") from exc

    dirs = (
        paths.memory_dir,
        paths.skills_dir,
        paths.sessions_dir,
        paths.evolution_dir,
        paths.snapshots_dir,
        paths.evals_dir,
    )
    watched_files = (
        paths.domain,
        paths.lock,
        paths.key,
        paths.config,
        paths.memory_json,
        paths.memory_md,
        paths.ledger,
        paths.state,
    )
    root_existed = paths.root.exists()
    new_dirs = tuple(directory for directory in dirs if not directory.exists())
    preexisting_files = {path for path in watched_files if path.exists()}
    try:
        domain_hash, locked_at = _materialize_instance(paths, genome, raw)
    except BaseException:
        _cleanup_partial_init(
            paths,
            root_existed=root_existed,
            preexisting_files=preexisting_files,
            new_dirs=new_dirs,
        )
        raise

    return {
        "root": str(home),
        "name": genome.name,
        "slug": genome.slug,
        "domain_hash": domain_hash,
        "locked_at": locked_at,
    }


def verify_instance(home: Path) -> DomainGenome:
    """Verify the domain lock (hash + HMAC) and ledger chain; return the genome."""
    paths = InstancePaths.at(Path(home).expanduser())
    if not paths.root.is_dir():
        raise DomainLockError(f"实例目录不存在：{paths.root}（先执行 xiaomai init）")
    for required in (paths.domain, paths.lock, paths.key):
        if not required.is_file():
            raise DomainLockError(f"实例文件缺失：{required.name}（实例可能被篡改或未完整初始化）")
    lock = read_lock(paths)
    if lock.get("algorithm") != "sha256" or lock.get("format") != 1:
        raise DomainLockError("领域锁文件版本不受支持")
    try:
        raw = paths.domain.read_bytes()
    except OSError as exc:
        raise DomainLockError(f"无法读取领域宪章：{exc}") from exc
    domain_hash = sha256_hex(raw)
    if not hmac.compare_digest(str(lock["domain_hash"]), domain_hash):
        raise DomainLockError(
            "领域宪章校验失败：domain.toml 的哈希与 lock.json 不一致（领域在初始化后被修改）"
        )
    try:
        key_bytes = paths.key.read_text(encoding="ascii").strip().encode("ascii")
    except (OSError, UnicodeEncodeError) as exc:
        raise DomainLockError(f"实例密钥文件损坏：{paths.key}") from exc
    if not key_bytes:
        raise DomainLockError("实例密钥文件为空")
    expected_signature = hmac.new(
        key_bytes, domain_hash.encode("ascii"), "sha256"
    ).hexdigest()
    if not hmac.compare_digest(str(lock["signature"]), expected_signature):
        raise DomainLockError("领域锁签名校验失败：lock.json 与实例密钥不匹配")
    try:
        genome = parse_genome(raw.decode("utf-8"))
    except (UnicodeDecodeError, ConfigError) as exc:
        raise DomainLockError(f"领域宪章解析失败：{exc}") from exc
    if genome.version != lock["genome_version"]:
        raise DomainLockError("领域锁记录的宪章版本与 domain.toml 不一致")
    ledger = Ledger(paths.ledger)
    ledger.verify()
    genesis = ledger.entries()[0].record
    payload = genesis.get("payload")
    anchored = payload.get("domain_hash") if isinstance(payload, dict) else None
    if (
        genesis.get("type") != "genesis"
        or not isinstance(anchored, str)
        or not hmac.compare_digest(anchored, domain_hash)
    ):
        raise DomainLockError(
            "账本创世记录与领域锁不一致：账本的 domain_hash 不匹配（可能替换了账本）"
        )
    return genome
