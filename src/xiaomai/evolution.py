"""Self-evolution engine: proposals -> deterministic validation -> apply -> ledger.

Only memory and skills can change here. Every accepted and rejected item is appended
to the hash-chained ledger; a snapshot is written before any real run so the whole
change can be rolled back with ``rollback(snapshot_id)``. Dry runs validate without
writing anything or advancing session watermarks.
"""

from __future__ import annotations

import json
import re
import secrets
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import prompts
from .agent import SessionStore
from .capacity import build_capacity_report, format_capacity_prompt
from .config import Config
from .domain import DomainGenome
from .errors import LLMError, StoreError, ValidationError
from .ledger import Ledger
from .llm import LLM
from .memory import MemoryEntry, MemoryStore
from .paths import InstancePaths
from .skills import Skill, SkillStore
from .util import atomic_write_text, truncate_chars, utc_now, utc_now_compact
from .validator import Validator

SNAPSHOT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,80}$")


class ProposalError(ValueError):
    """The model output could not be parsed into a proposal."""


@dataclass
class MemoryProposal:
    op: str = ""
    target_id: str | None = None
    kind: str = "fact"
    text: str = ""
    tags: list[str] = field(default_factory=list)
    confidence: float = 0.7
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SkillProposal:
    op: str = ""
    name: str = ""
    description: str = ""
    when_to_use: str = ""
    domain_tags: list[str] = field(default_factory=list)
    body: str = ""
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Proposal:
    memory: list[MemoryProposal] = field(default_factory=list)
    skills: list[SkillProposal] = field(default_factory=list)
    notes: str = ""


@dataclass
class EvolutionReport:
    status: str
    message: str = ""
    sessions: list[str] = field(default_factory=list)
    accepted: list[dict[str, Any]] = field(default_factory=list)
    rejected: list[dict[str, Any]] = field(default_factory=list)
    snapshot: str | None = None
    gate: dict[str, Any] | None = None
    rolled_back: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def effective_accepted(self) -> list[dict[str, Any]]:
        """Validator-accepted items that remain applied after the eval gate."""
        if self.rolled_back:
            return []
        return list(self.accepted)


def _str_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value]


def _strip_code_fence(text: str) -> str:
    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped
    lines = stripped.splitlines()
    if lines and lines[0].startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]
    return "\n".join(lines).strip()


def parse_proposal(text: str) -> Proposal:
    """Parse the curator's JSON output (tolerates a surrounding code fence)."""
    candidate = _strip_code_fence(text)
    start, end = candidate.find("{"), candidate.rfind("}")
    if start < 0 or end <= start:
        raise ProposalError("输出中找不到 JSON 对象")
    try:
        data = json.loads(candidate[start : end + 1])
    except json.JSONDecodeError as exc:
        raise ProposalError(f"JSON 解析失败：{exc.msg}") from exc
    if not isinstance(data, dict):
        raise ProposalError("顶层必须是 JSON 对象")
    raw_memory = data.get("memory", [])
    raw_skills = data.get("skills", [])
    if not isinstance(raw_memory, list) or not isinstance(raw_skills, list):
        raise ProposalError("memory 与 skills 必须是数组")
    memory: list[MemoryProposal] = []
    for item in raw_memory:
        if not isinstance(item, dict):
            raise ProposalError("memory 数组元素必须是对象")
        raw_confidence = item.get("confidence", 0.7)
        valid_confidence = isinstance(raw_confidence, int | float) and not isinstance(
            raw_confidence, bool
        )
        confidence = float(raw_confidence) if valid_confidence else -1.0
        target_id = item.get("target_id")
        memory.append(
            MemoryProposal(
                op=str(item.get("op", "")).strip(),
                target_id=(
                    str(target_id).strip()
                    if isinstance(target_id, str) and target_id
                    else None
                ),
                kind=str(item.get("kind", "fact")).strip(),
                text=str(item.get("text", "")).strip(),
                tags=_str_list(item.get("tags")),
                confidence=confidence,
                reason=str(item.get("reason", "")).strip(),
            )
        )
    skills: list[SkillProposal] = []
    for item in raw_skills:
        if not isinstance(item, dict):
            raise ProposalError("skills 数组元素必须是对象")
        skills.append(
            SkillProposal(
                op=str(item.get("op", "")).strip(),
                name=str(item.get("name", "")).strip(),
                description=str(item.get("description", "")).strip(),
                when_to_use=str(item.get("when_to_use", "")).strip(),
                domain_tags=_str_list(item.get("domain_tags")),
                body=str(item.get("body", "")).strip(),
                reason=str(item.get("reason", "")).strip(),
            )
        )
    notes = data.get("notes", "")
    return Proposal(memory=memory, skills=skills, notes=notes if isinstance(notes, str) else "")


class EvolutionEngine:
    """Runs bounded evolution for one instance; all public methods are thread-safe."""

    def __init__(
        self,
        *,
        paths: InstancePaths,
        genome: DomainGenome,
        memory: MemoryStore,
        skills: SkillStore,
        llm: LLM,
        config: Config,
        ledger: Ledger,
        validator: Validator,
        sessions: SessionStore,
        lock: Any = None,
    ) -> None:
        self.paths = paths
        self.genome = genome
        self.memory = memory
        self.skills = skills
        self.llm = llm
        self.config = config
        self.ledger = ledger
        self.validator = validator
        self.sessions = sessions
        self._lock = lock if lock is not None else threading.RLock()
        self._run_lock = threading.RLock()

    # -- state ---------------------------------------------------------------

    def _load_state(self) -> dict[str, Any]:
        path = self.paths.state
        if not path.exists():
            return {"sessions": {}}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise StoreError(f"进化状态文件损坏：{path}（{exc}）") from exc
        if not isinstance(data, dict) or not isinstance(data.get("sessions"), dict):
            raise StoreError(f"进化状态文件格式错误：{path}")
        sessions: dict[str, int] = {}
        for key, value in data["sessions"].items():
            if not isinstance(key, str) or isinstance(value, bool) or not isinstance(value, int):
                raise StoreError(f"进化状态文件 sessions 条目非法：{path}")
            sessions[key] = max(0, value)
        return {"sessions": sessions}

    def _save_state(self, state: dict[str, Any]) -> None:
        atomic_write_text(
            self.paths.state, json.dumps(state, ensure_ascii=False, indent=2) + "\n"
        )

    def pending(self, session_id: str) -> int:
        """Number of session messages not yet processed by evolution."""
        with self._lock:
            state = self._load_state()
            total = self.sessions.count(session_id)
            processed = int(state["sessions"].get(session_id, 0))
            return max(0, total - processed)

    def has_pending(self, session_id: str) -> bool:
        return self.pending(session_id) > 0

    # -- snapshots -----------------------------------------------------------

    def create_snapshot(self) -> str:
        """Create a full-state snapshot and return its ID (used by evolve and remember)."""
        with self._lock:
            return self._create_snapshot()

    def discard_snapshot(self, snapshot_id: str) -> None:
        """Delete a snapshot created for a write that did not happen."""
        if not SNAPSHOT_ID_RE.fullmatch(snapshot_id or ""):
            return
        with self._lock:
            self._delete_snapshot(snapshot_id)

    def prune_snapshots(self, keep: int | None = None) -> list[str]:
        """Delete oldest snapshots beyond ``keep``; return removed snapshot IDs."""
        limit = self.config.evolution.snapshot_keep if keep is None else keep
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValidationError("快照保留数量必须是 ≥ 1 的整数")
        with self._lock:
            return self._prune_snapshots(limit)

    def _create_snapshot(self) -> str:
        snapshot_id = f"{utc_now_compact()}-{secrets.token_hex(2)}"
        payload = {
            "snapshot_id": snapshot_id,
            "created_at": utc_now(),
            "memory": self.memory.export_state(),
            "skills": self.skills.export_state(),
        }
        atomic_write_text(
            self.paths.snapshots_dir / f"{snapshot_id}.json",
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        )
        self._prune_snapshots(self.config.evolution.snapshot_keep, preserve=snapshot_id)
        return snapshot_id

    def _prune_snapshots(self, keep: int, *, preserve: str | None = None) -> list[str]:
        directory = self.paths.snapshots_dir
        if not directory.is_dir():
            return []
        try:
            paths = sorted(
                directory.glob("*.json"),
                key=lambda path: (path.stat().st_mtime_ns, path.name),
            )
        except OSError:
            return []
        remove_count = max(0, len(paths) - keep)
        removed: list[str] = []
        for path in paths:
            if len(removed) >= remove_count:
                break
            if preserve is not None and path.stem == preserve:
                continue
            self._delete_snapshot(path.stem)
            removed.append(path.stem)
        return removed

    def _delete_snapshot(self, snapshot_id: str) -> None:
        path = self.paths.snapshots_dir / f"{snapshot_id}.json"
        if path.exists():
            path.unlink()

    # -- ledger --------------------------------------------------------------

    def _record(
        self,
        *,
        record_type: str,
        status: str,
        payload: dict[str, Any],
        reasons: list[str] | tuple[str, ...] = (),
        score: float | None = None,
        session_id: str | None = None,
    ) -> None:
        self.ledger.append(
            {
                "type": record_type,
                "status": status,
                "payload": payload,
                "reasons": list(reasons),
                "score": score,
                "session_id": session_id,
            }
        )

    # -- run -----------------------------------------------------------------

    def run(
        self,
        session_id: str | None = None,
        dry_run: bool = False,
        gate: Callable[[], dict[str, Any]] | None = None,
    ) -> EvolutionReport:
        """Process unprocessed messages, optionally gating accepted changes by eval.

        ``gate`` runs after validator-accepted items are applied and before the
        watermark is advanced. It must return a dict with a boolean ``passed`` field.
        On rejection the snapshot is restored, the candidate is recorded in the
        ledger, and the watermark still advances so the same transcript is not
        proposed again.
        """
        with self._run_lock:
            return self._run_locked(session_id=session_id, dry_run=dry_run, gate=gate)

    def _run_locked(
        self,
        *,
        session_id: str | None,
        dry_run: bool,
        gate: Callable[[], dict[str, Any]] | None = None,
    ) -> EvolutionReport:
        max_messages = self.config.evolution.max_transcript_messages
        with self._lock:
            state = self._load_state()
            session_ids = [session_id] if session_id else self.sessions.list_ids()
            targets: list[tuple[str, int]] = []
            transcript_parts: list[str] = []
            for sid in session_ids:
                records = self.sessions.records(sid)
                processed = int(state["sessions"].get(sid, 0))
                if processed >= len(records):
                    continue
                new_records = records[processed:][-max_messages:]
                targets.append((sid, len(records)))
                lines = [f"## 会话 {sid}"]
                for record in new_records:
                    role = "用户" if record.get("role") == "user" else "助手"
                    lines.append(f"{role}：{record.get('content', '')}")
                transcript_parts.append("\n".join(lines))
            if not targets:
                return EvolutionReport(status="empty", message="没有待处理的对话消息")
            capacity_notes = format_capacity_prompt(
                build_capacity_report(
                    memory=self.memory,
                    skills=self.skills,
                    memory_budget_chars=self.genome.evolution.memory_budget_chars,
                    max_skills=self.genome.evolution.max_skills,
                )
            )
            user_prompt = prompts.evolution_user_prompt(
                genome=self.genome,
                memory_lines=self.memory.render_for_prompt(),
                skill_index=self.skills.index_for_prompt(),
                transcript="\n\n".join(transcript_parts),
                capacity_notes=capacity_notes,
            )
        target_sessions = [sid for sid, _ in targets]
        ledger_session = target_sessions[0] if len(target_sessions) == 1 else None
        try:
            response = self.llm.chat(
                [
                    {"role": "system", "content": prompts.EVOLUTION_SYSTEM_PROMPT},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.2,
                max_tokens=max(self.config.llm.max_tokens, 3000),
                json_mode=True,
            )
        except LLMError as exc:
            return EvolutionReport(
                status="error",
                message=f"LLM 调用失败：{exc}",
                sessions=target_sessions,
            )
        try:
            proposal = parse_proposal(response.content)
        except ProposalError as exc:
            if not dry_run:
                with self._lock:
                    self._record(
                        record_type="proposal.rejected",
                        status="rejected",
                        payload={"error": str(exc), "snippet": response.content[:200]},
                        reasons=[str(exc)],
                    )
            return EvolutionReport(
                status="error",
                message=f"提案解析失败：{exc}",
                sessions=target_sessions,
            )

        with self._lock:
            accepted: list[dict[str, Any]] = []
            rejected: list[dict[str, Any]] = []
            snapshot_id: str | None = None if dry_run else self._create_snapshot()
            for item in proposal.memory:
                self._apply_memory(
                    item, accepted, rejected, dry_run=dry_run, session_id=ledger_session
                )
            for skill_item in proposal.skills:
                self._apply_skill(
                    skill_item, accepted, rejected, dry_run=dry_run, session_id=ledger_session
                )

            if dry_run:
                return EvolutionReport(
                    status="ok",
                    message="dry-run：校验完成，未写入任何变更（评测门未运行）",
                    sessions=target_sessions,
                    accepted=accepted,
                    rejected=rejected,
                    snapshot=None,
                )

            gate_result: dict[str, Any] | None = None
            rolled_back = False
            if gate is not None and accepted and snapshot_id is not None:
                try:
                    gate_result = dict(gate())
                except Exception as exc:
                    self.rollback(snapshot_id)
                    self._record(
                        record_type="eval.gate",
                        status="error",
                        payload={"error": str(exc)},
                    )
                    raise
                gate_result["passed"] = bool(gate_result.get("passed"))
                self._record(
                    record_type="eval.gate",
                    status="accepted" if gate_result["passed"] else "rejected",
                    payload=gate_result,
                )
                if not gate_result["passed"]:
                    rolled_back = True
                    self.rollback(snapshot_id)

            if accepted:
                self._record(
                    record_type="run.summary",
                    status="ok",
                    payload={
                        "sessions": target_sessions,
                        "accepted": 0 if rolled_back else len(accepted),
                        "validator_accepted": len(accepted),
                        "rejected": len(rejected),
                        "rolled_back": rolled_back,
                        "gate": gate_result is not None,
                        "snapshot": snapshot_id,
                    },
                )
            else:
                if snapshot_id is not None:
                    self._delete_snapshot(snapshot_id)
                    snapshot_id = None
                self._record(
                    record_type="run.summary",
                    status="ok",
                    payload={
                        "sessions": target_sessions,
                        "accepted": 0,
                        "rejected": len(rejected),
                        "rolled_back": False,
                        "gate": False,
                        "snapshot": None,
                    },
                )
            for sid, count in targets:
                state["sessions"][sid] = count
            self._save_state(state)
            if rolled_back:
                message = (
                    f"进化完成：校验接受 {len(accepted)} 条，拒绝 {len(rejected)} 条；"
                    "评测门未通过，已回滚（生效 0 条）"
                )
            else:
                message = (
                    f"进化完成：接受 {len(accepted)} 条，拒绝 {len(rejected)} 条"
                    + (f"，快照 {snapshot_id}" if snapshot_id else "，无变更未保留快照")
                )
            return EvolutionReport(
                status="ok",
                message=message,
                sessions=target_sessions,
                accepted=accepted,
                rejected=rejected,
                snapshot=snapshot_id,
                gate=gate_result,
                rolled_back=rolled_back,
            )

    def _reject(
        self,
        *,
        item_type: str,
        payload: dict[str, Any],
        reasons: tuple[str, ...] | list[str],
        rejected: list[dict[str, Any]],
        dry_run: bool,
        session_id: str | None,
        score: float | None = None,
    ) -> None:
        safe_payload = dict(payload)
        for key in ("text", "body"):
            value = safe_payload.get(key)
            if isinstance(value, str) and self.validator.contains_secret(value):
                safe_payload[key] = "[已隐去：疑似包含密钥]"
        rejected.append({"type": item_type, "reasons": list(reasons), "payload": safe_payload})
        if not dry_run:
            self._record(
                record_type=item_type,
                status="rejected",
                payload=safe_payload,
                reasons=reasons,
                score=score,
                session_id=session_id,
            )

    def _accept(
        self,
        *,
        item_type: str,
        payload: dict[str, Any],
        summary: dict[str, Any],
        score: float,
        accepted: list[dict[str, Any]],
        dry_run: bool,
        session_id: str | None,
    ) -> None:
        accepted.append({"type": item_type, "score": score, **summary})
        if not dry_run:
            self._record(
                record_type=item_type,
                status="accepted",
                payload=payload,
                score=score,
                session_id=session_id,
            )

    # -- memory proposals ----------------------------------------------------

    def _apply_memory(
        self,
        item: MemoryProposal,
        accepted: list[dict[str, Any]],
        rejected: list[dict[str, Any]],
        *,
        dry_run: bool,
        session_id: str | None,
    ) -> None:
        item_type = f"memory.{item.op}" if item.op in ("add", "replace", "remove") else (
            "memory.invalid"
        )
        payload = item.to_dict()

        def reject(reasons: tuple[str, ...] | list[str], score: float | None = None) -> None:
            self._reject(
                item_type=item_type,
                payload=payload,
                reasons=reasons,
                rejected=rejected,
                dry_run=dry_run,
                session_id=session_id,
                score=score,
            )

        if item.op == "remove":
            if not item.target_id or self.memory.get(item.target_id) is None:
                reject(("remove 需要一个存在的 target_id",))
                return
            if not dry_run:
                self.memory.remove(item.target_id)
            self._accept(
                item_type=item_type,
                payload={"target_id": item.target_id},
                summary={"op": "remove", "id": item.target_id},
                score=1.0,
                accepted=accepted,
                dry_run=dry_run,
                session_id=session_id,
            )
            return

        if item.op == "replace":
            existing: MemoryEntry | None = (
                self.memory.get(item.target_id) if item.target_id else None
            )
            if existing is None:
                reject(("replace 需要一个存在的 target_id",))
                return
            other_texts = [entry.text for entry in self.memory.list() if entry.id != existing.id]
            result = self.validator.validate_memory(
                item.kind, item.text, item.tags, item.confidence, existing_texts=other_texts
            )
            if not result.ok:
                reject(result.reasons, result.score)
                return
            if dry_run:
                self._accept(
                    item_type=item_type,
                    payload=payload,
                    summary={
                        "op": "replace",
                        "id": existing.id,
                        "text": item.text,
                        "preview": True,
                    },
                    score=result.score,
                    accepted=accepted,
                    dry_run=True,
                    session_id=session_id,
                )
                return
            try:
                entry = self.memory.replace(
                    existing.id,
                    kind=item.kind,
                    text=item.text,
                    tags=list(result.tags),
                    confidence=item.confidence,
                    source="evolution",
                )
            except ValidationError as exc:
                reject((str(exc),), result.score)
                return
            self._accept(
                item_type=item_type,
                payload={
                    "id": entry.id,
                    "target_id": existing.id,
                    "kind": entry.kind,
                    "text": entry.text,
                    "tags": entry.tags,
                    "confidence": entry.confidence,
                },
                summary={"op": "replace", "id": entry.id, "text": entry.text},
                score=result.score,
                accepted=accepted,
                dry_run=False,
                session_id=session_id,
            )
            return

        if item.op == "add":
            result = self.validator.validate_memory(
                item.kind,
                item.text,
                item.tags,
                item.confidence,
                existing_texts=self.memory.texts(),
            )
            if not result.ok:
                reject(result.reasons, result.score)
                return
            if dry_run:
                self._accept(
                    item_type=item_type,
                    payload=payload,
                    summary={
                        "op": "add",
                        "kind": item.kind,
                        "text": item.text,
                        "preview": True,
                    },
                    score=result.score,
                    accepted=accepted,
                    dry_run=True,
                    session_id=session_id,
                )
                return
            try:
                entry = self.memory.add(
                    kind=item.kind,
                    text=item.text,
                    tags=list(result.tags),
                    confidence=item.confidence,
                    source="evolution",
                )
            except ValidationError as exc:
                reject((str(exc),), result.score)
                return
            self._accept(
                item_type=item_type,
                payload={
                    "id": entry.id,
                    "kind": entry.kind,
                    "text": entry.text,
                    "tags": entry.tags,
                    "confidence": entry.confidence,
                },
                summary={"op": "add", "id": entry.id, "text": entry.text},
                score=result.score,
                accepted=accepted,
                dry_run=False,
                session_id=session_id,
            )
            return

        reject((f"未知的记忆操作：{item.op or '(空)'}",))

    # -- skill proposals -----------------------------------------------------

    def _apply_skill(
        self,
        item: SkillProposal,
        accepted: list[dict[str, Any]],
        rejected: list[dict[str, Any]],
        *,
        dry_run: bool,
        session_id: str | None,
    ) -> None:
        item_type = (
            f"skill.{item.op}"
            if item.op in ("create", "update", "remove")
            else "skill.invalid"
        )
        payload = item.to_dict()

        def reject(reasons: tuple[str, ...] | list[str], score: float | None = None) -> None:
            self._reject(
                item_type=item_type,
                payload=payload,
                reasons=reasons,
                rejected=rejected,
                dry_run=dry_run,
                session_id=session_id,
                score=score,
            )

        if item.op == "remove":
            if item.name == "domain-brief":
                reject(("创世技能 domain-brief 不可删除",))
                return
            if not self.skills.exists(item.name):
                reject((f"remove 需要一个存在的技能：{item.name or '(空)'}",))
                return
            if not dry_run:
                self.skills.delete(item.name)
            self._accept(
                item_type=item_type,
                payload={"name": item.name, "reason": item.reason},
                summary={"op": "remove", "name": item.name},
                score=1.0,
                accepted=accepted,
                dry_run=dry_run,
                session_id=session_id,
            )
            return

        if item.op == "create":
            if self.skills.exists(item.name):
                reject((f"技能已存在：{item.name}（请使用 update）",))
                return
            result = self.validator.validate_skill(
                item.name, item.description, item.when_to_use, item.domain_tags, item.body
            )
            if not result.ok:
                reject(result.reasons, result.score)
                return
            if dry_run:
                self._accept(
                    item_type=item_type,
                    payload=payload,
                    summary={
                        "op": "create",
                        "name": item.name,
                        "version": 1,
                        "description": item.description,
                        "preview": True,
                    },
                    score=result.score,
                    accepted=accepted,
                    dry_run=True,
                    session_id=session_id,
                )
                return
            try:
                skill = self.skills.create(
                    Skill(
                        name=item.name,
                        description=item.description,
                        when_to_use=item.when_to_use,
                        domain_tags=list(result.tags),
                        body=item.body,
                        origin="evolved",
                    )
                )
            except ValidationError as exc:
                reject((str(exc),), result.score)
                return
            self._accept(
                item_type=item_type,
                payload={
                    "name": skill.name,
                    "version": skill.version,
                    "description": skill.description,
                    "when_to_use": skill.when_to_use,
                    "domain_tags": skill.domain_tags,
                    "body": skill.body,
                },
                summary={
                    "op": "create",
                    "name": skill.name,
                    "version": skill.version,
                    "description": skill.description,
                },
                score=result.score,
                accepted=accepted,
                dry_run=False,
                session_id=session_id,
            )
            return

        if item.op == "update":
            existing_skill = self.skills.get(item.name)
            if existing_skill is None:
                reject((f"技能不存在：{item.name}（update 需要已存在的技能）",))
                return
            result = self.validator.validate_skill(
                item.name, item.description, item.when_to_use, item.domain_tags, item.body
            )
            if not result.ok:
                reject(result.reasons, result.score)
                return
            new_version = existing_skill.version + 1
            if dry_run:
                self._accept(
                    item_type=item_type,
                    payload=payload,
                    summary={
                        "op": "update",
                        "name": item.name,
                        "version": new_version,
                        "description": item.description,
                        "preview": True,
                    },
                    score=result.score,
                    accepted=accepted,
                    dry_run=True,
                    session_id=session_id,
                )
                return
            try:
                updated = self.skills.update(
                    item.name,
                    description=item.description,
                    when_to_use=item.when_to_use,
                    domain_tags=list(result.tags),
                    body=item.body,
                )
            except ValidationError as exc:
                reject((str(exc),), result.score)
                return
            self._accept(
                item_type=item_type,
                payload={
                    "name": updated.name,
                    "version": updated.version,
                    "description": updated.description,
                    "when_to_use": updated.when_to_use,
                    "domain_tags": updated.domain_tags,
                    "body": updated.body,
                },
                summary={
                    "op": "update",
                    "name": updated.name,
                    "version": updated.version,
                    "description": updated.description,
                },
                score=result.score,
                accepted=accepted,
                dry_run=False,
                session_id=session_id,
            )
            return

        reject((f"未知的技能操作：{item.op or '(空)'}",))

    # -- rollback ------------------------------------------------------------

    def rollback(self, snapshot_id: str) -> EvolutionReport:
        """Restore memory and skills from a snapshot and record the rollback."""
        with self._run_lock, self._lock:
            if not SNAPSHOT_ID_RE.fullmatch(snapshot_id or ""):
                raise ValidationError("快照 ID 不合法（只允许字母、数字、下划线与连字符）")
            path = self.paths.snapshots_dir / f"{snapshot_id}.json"
            if not path.is_file():
                raise ValidationError(f"快照不存在：{snapshot_id}")
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise StoreError(f"快照文件损坏：{snapshot_id}") from exc
            if not isinstance(data, dict):
                raise StoreError(f"快照格式错误：{snapshot_id}")
            memory_state = data.get("memory")
            skills_state = data.get("skills")
            if not isinstance(memory_state, dict) or not isinstance(skills_state, list):
                raise StoreError(f"快照格式错误：{snapshot_id}")
            self.memory.import_state(memory_state)
            self.skills.import_state(skills_state)
            self._record(
                record_type="rollback",
                status="ok",
                payload={"snapshot": snapshot_id},
            )
            return EvolutionReport(
                status="ok",
                message=f"已回滚到快照 {snapshot_id}",
                snapshot=snapshot_id,
            )


def snapshot_ids(snapshots_dir: Path) -> list[str]:
    """List available snapshot IDs (oldest first by filename)."""
    if not snapshots_dir.is_dir():
        return []
    return sorted(path.stem for path in snapshots_dir.glob("*.json"))


def preview_text(text: str, limit: int = 60) -> str:
    """Shorten text for CLI report lines."""
    return truncate_chars(" ".join(text.split()), limit, suffix="…")
