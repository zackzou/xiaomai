"""Runtime wiring: verify the instance, build the stack, route messages, schedule evolution."""

from __future__ import annotations

import logging
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .agent import Agent, SessionStore
from .capacity import DEFAULT_CANDIDATE_LIMIT, build_capacity_report
from .config import Config, load_config
from .domain import DomainGenome, read_lock, verify_instance
from .evaluation import EvalCase, evaluate_gate, evaluate_runtime, load_eval_set
from .evolution import EvolutionEngine, EvolutionReport, snapshot_ids
from .ledger import Ledger
from .llm import LLM, OpenAICompatLLM
from .memory import MemoryStore
from .paths import InstancePaths
from .skills import SkillStore
from .validator import Validator

logger = logging.getLogger("xiaomai.runtime")

FALLBACK_REPLY = "抱歉，我暂时无法处理这条消息，请稍后再试。"


class Runtime:
    """One initialized instance: stores + agent + evolution engine + auto-evolve worker."""

    def __init__(
        self,
        *,
        paths: InstancePaths,
        genome: DomainGenome,
        config: Config,
        memory: MemoryStore,
        skills: SkillStore,
        validator: Validator,
        ledger: Ledger,
        llm: LLM,
        sessions: SessionStore,
        agent: Agent,
        evolution: EvolutionEngine,
    ) -> None:
        self.paths = paths
        self.genome = genome
        self.config = config
        self.memory = memory
        self.skills = skills
        self.validator = validator
        self.ledger = ledger
        self.llm = llm
        self.sessions = sessions
        self.agent = agent
        self.evolution = evolution
        self._evo_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="xiaomai-evo")
        self._evo_lock = threading.Lock()
        self._evo_inflight: set[str] = set()
        self._evo_futures: list[Future[None]] = []

    @classmethod
    def open(cls, home: Path | str, *, llm: LLM | None = None, http: Any = None) -> Runtime:
        """Verify the domain lock and ledger, then assemble all components."""
        paths = InstancePaths.at(home)
        genome = verify_instance(paths.root)
        config = load_config(paths.config)
        validator = Validator(genome)
        state_lock = threading.RLock()
        memory = MemoryStore(
            paths, genome.evolution.memory_budget_chars, genome.slug, lock=state_lock
        )
        skills = SkillStore(paths.skills_dir, genome, lock=state_lock)
        ledger = Ledger(paths.ledger)
        sessions = SessionStore(paths.sessions_dir, lock=state_lock)
        llm_client: LLM = llm if llm is not None else OpenAICompatLLM.from_config(config.llm, http)
        evolution = EvolutionEngine(
            paths=paths,
            genome=genome,
            memory=memory,
            skills=skills,
            llm=llm_client,
            config=config,
            ledger=ledger,
            validator=validator,
            sessions=sessions,
            lock=state_lock,
        )
        agent = Agent(
            genome=genome,
            memory=memory,
            skills=skills,
            llm=llm_client,
            config=config,
            validator=validator,
            ledger=ledger,
            sessions=sessions,
            snapshotter=evolution,
            state_lock=state_lock,
        )
        return cls(
            paths=paths,
            genome=genome,
            config=config,
            memory=memory,
            skills=skills,
            validator=validator,
            ledger=ledger,
            llm=llm_client,
            sessions=sessions,
            agent=agent,
            evolution=evolution,
        )

    # -- entry points --------------------------------------------------------

    def handle_message(self, channel: str, chat_id: str, user_id: str, text: str) -> str:
        """Web/channel entry point: never raises, returns a safe fallback on failure."""
        session_id = f"{channel}:{chat_id}"
        try:
            reply = self.agent.reply(session_id, text, channel=channel)
        except Exception:
            logger.exception("message handling failed (channel=%s)", channel)
            return FALLBACK_REPLY
        self._maybe_auto_evolve(session_id)
        return reply

    def chat(self, text: str, session_id: str = "cli:local") -> str:
        """CLI entry point: exceptions propagate so the user sees the real error."""
        reply = self.agent.reply(session_id, text, channel="cli")
        self._maybe_auto_evolve(session_id)
        return reply

    def evolve(
        self,
        session_id: str | None = None,
        dry_run: bool = False,
        eval_set: Path | None = None,
        eval_answers: bool = False,
    ) -> EvolutionReport:
        """Run one evolution round, optionally gating it on a golden eval set.

        The baseline report is taken before the proposal is applied. The candidate
        report runs after validator-accepted items are applied; if it does not beat
        the baseline without regressing any metric, the evolution snapshot is
        restored and the candidate is recorded in the ledger.
        """
        selected_set = eval_set
        if selected_set is None and self.config.evolution.eval_set:
            selected_set = Path(self.config.evolution.eval_set).expanduser()
            if not selected_set.is_absolute():
                selected_set = self.paths.root / selected_set
        if selected_set is None:
            return self.evolution.run(session_id=session_id, dry_run=dry_run)
        cases: list[EvalCase] = load_eval_set(selected_set)
        if dry_run:
            return self.evolution.run(session_id=session_id, dry_run=True)
        baseline = evaluate_runtime(
            self,
            cases,
            with_answers=eval_answers,
            set_path=selected_set,
        )

        def gate() -> dict[str, Any]:
            candidate = evaluate_runtime(
                self,
                cases,
                with_answers=eval_answers,
                set_path=selected_set,
            )
            result = evaluate_gate(baseline, candidate)
            result["cases"] = len(cases)
            result["with_answers"] = eval_answers
            return result

        return self.evolution.run(session_id=session_id, dry_run=False, gate=gate)

    def rollback(self, snapshot_id: str) -> EvolutionReport:
        return self.evolution.rollback(snapshot_id)

    def prune_snapshots(self, keep: int | None = None) -> list[str]:
        return self.evolution.prune_snapshots(keep)

    def capacity(self, limit: int = DEFAULT_CANDIDATE_LIMIT) -> dict[str, Any]:
        """Read-only capacity report with usage counters and eviction candidates."""
        return build_capacity_report(
            memory=self.memory,
            skills=self.skills,
            memory_budget_chars=self.genome.evolution.memory_budget_chars,
            max_skills=self.genome.evolution.max_skills,
            limit=limit,
        )

    # -- auto evolution ------------------------------------------------------

    def _maybe_auto_evolve(self, session_id: str) -> None:
        evolve_cfg = self.config.evolution
        if not evolve_cfg.auto:
            return
        if self.evolution.pending(session_id) < evolve_cfg.every_turns:
            return
        with self._evo_lock:
            if session_id in self._evo_inflight:
                return
            self._evo_inflight.add(session_id)

        def job() -> None:
            try:
                report = self.evolve(session_id=session_id)
                if report.status == "error":
                    logger.warning("auto evolution failed: %s", report.message)
            except Exception:
                logger.exception("auto evolution crashed")
            finally:
                with self._evo_lock:
                    self._evo_inflight.discard(session_id)

        future = self._evo_executor.submit(job)
        with self._evo_lock:
            self._evo_futures.append(future)

    def wait_for_evolution(self, timeout: float | None = None) -> None:
        """Wait for auto-evolution jobs queued so far (used by tests and shutdown)."""
        with self._evo_lock:
            futures = list(self._evo_futures)
        for future in futures:
            future.result(timeout=timeout)
        with self._evo_lock:
            self._evo_futures = [future for future in self._evo_futures if not future.done()]

    # -- reporting / lifecycle ----------------------------------------------

    def status(self) -> dict[str, Any]:
        lock = read_lock(self.paths)
        skill_list = self.skills.list()
        memory_entries = self.memory.list()
        head = self.ledger.head()
        capacity = self.capacity()
        memory_cap = capacity["memory"]
        skill_cap = capacity["skills"]
        enabled_channels = [
            name
            for name, channel_cfg in (
                ("feishu", self.config.channels.feishu),
                ("wechat", self.config.channels.wechat),
            )
            if channel_cfg.enabled
        ]
        return {
            "home": str(self.paths.root),
            "domain": {
                "name": self.genome.name,
                "slug": self.genome.slug,
                "domain_hash": str(lock.get("domain_hash", "")),
                "locked_at": str(lock.get("locked_at", "")),
            },
            "memory": {
                "entries": len(memory_entries),
                "chars": sum(len(entry.text) for entry in memory_entries),
                "budget_chars": self.genome.evolution.memory_budget_chars,
                "pinned": memory_cap["pinned"],
                "never_hit": memory_cap["never_hit"],
                "hits": memory_cap["total_hits"],
                "usage_ratio": memory_cap["usage_ratio"],
            },
            "skills": {
                "count": len(skill_list),
                "names": [skill.name for skill in skill_list],
                "max": self.genome.evolution.max_skills,
                "never_used": skill_cap["never_used"],
                "hits": skill_cap["total_hits"],
                "usage_ratio": skill_cap["usage_ratio"],
            },
            "sessions": {"count": len(self.sessions.list_ids())},
            "snapshots": {"count": len(snapshot_ids(self.paths.snapshots_dir))},
            "capacity": {
                "pressure": capacity["pressure"],
                "pressure_reasons": list(capacity["pressure_reasons"]),
            },
            "ledger": {
                "entries": (head.seq + 1) if head else 0,
                "head_hash": head.hash if head else None,
            },
            "config": {
                "model": self.config.llm.model,
                "base_url": self.config.llm.base_url,
                "auto_evolve": self.config.evolution.auto,
                "every_turns": self.config.evolution.every_turns,
                "channels": enabled_channels,
            },
        }

    def close(self) -> None:
        """Wait for pending auto-evolution jobs and stop the worker."""
        self.wait_for_evolution()
        self._evo_executor.shutdown(wait=True)
