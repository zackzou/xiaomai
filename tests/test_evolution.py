"""Tests for the bounded evolution engine."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from tests.helpers import FakeLLM, make_instance, open_runtime, rewrite_config
from xiaomai.errors import LLMError, ValidationError
from xiaomai.evolution import ProposalError, parse_proposal, snapshot_ids
from xiaomai.ledger import Ledger
from xiaomai.llm import LLMResponse
from xiaomai.paths import InstancePaths
from xiaomai.skills import Skill

SECRET = "sk-" + "abcdefghijklmnopqrstuvwx"

MEMORY_ADD = {
    "op": "add",
    "kind": "fact",
    "text": "ALD 前驱体选型要关注蒸气压、热稳定性与分解温度",
    "tags": ["ALD", "前驱体"],
    "confidence": 0.85,
    "reason": "对话中给出的可复用判据",
}

SKILL_CREATE = {
    "op": "create",
    "name": "ald-precursor-checklist",
    "description": "ALD 前驱体选型的检查清单与判据",
    "when_to_use": "用户询问 ALD 前驱体选型或对比时",
    "domain_tags": ["ALD", "前驱体"],
    "body": (
        "# ALD 前驱体选型清单\n\n"
        "1. 先确认工艺温度窗口与蒸气压要求。\n"
        "2. 对比热稳定性、分解温度与杂质控制。\n"
        "3. 记录结论出处；无出处时标注为推断。\n"
    ),
    "reason": "对话中多次用到同一套判据",
}


def proposal_text(memory: list[dict] | None = None, skills: list[dict] | None = None) -> str:
    return json.dumps(
        {"memory": memory or [], "skills": skills or [], "notes": "test"}, ensure_ascii=False
    )


def run_chat(fake: FakeLLM, runtime, session_id: str = "feishu:chat1") -> None:
    reply = runtime.chat("ALD 前驱体选型要注意什么？", session_id=session_id)
    assert reply


class ParseProposalTest(unittest.TestCase):
    def test_parse_plain_and_fenced(self) -> None:
        text = proposal_text([MEMORY_ADD], [SKILL_CREATE])
        parsed = parse_proposal(text)
        self.assertEqual(len(parsed.memory), 1)
        self.assertEqual(parsed.memory[0].op, "add")
        self.assertEqual(parsed.memory[0].tags, ["ALD", "前驱体"])
        self.assertEqual(parsed.skills[0].name, "ald-precursor-checklist")
        fenced = parse_proposal("```json\n" + text + "\n```\n")
        self.assertEqual(len(fenced.memory), 1)
        with_prefix = parse_proposal("好的，提案如下：" + text + " 完毕")
        self.assertEqual(len(with_prefix.skills), 1)

    def test_parse_errors(self) -> None:
        for text in (
            "没有 JSON",
            "{not json}",
            "[]",
            json.dumps({"memory": "bad"}),
            json.dumps({"memory": ["bad"]}),
            json.dumps({"memory": [], "skills": "bad"}),
        ):
            with self.subTest(text=text[:30]), self.assertRaises(ProposalError):
                parse_proposal(text)

    def test_bad_confidence_becomes_invalid(self) -> None:
        parsed = parse_proposal(
            json.dumps(
                {
                    "memory": [
                        {"op": "add", "kind": "fact", "text": "x", "tags": [], "confidence": "x"}
                    ]
                }
            )
        )
        self.assertEqual(parsed.memory[0].confidence, -1.0)


class EvolutionTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = make_instance(self._tmp.name)
        self.paths = InstancePaths.at(self.home)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _ledger_records(self, runtime) -> list[dict]:
        return [entry.record for entry in Ledger(self.paths.ledger).entries()]

    def test_evolve_applies_memory_and_skill_and_advances_watermark(self) -> None:
        fake = FakeLLM(
            [
                LLMResponse(content="ALD 前驱体选型先看蒸气压与热稳定性。"),
                proposal_text([MEMORY_ADD], [SKILL_CREATE]),
            ]
        )
        runtime = open_runtime(self.home, llm=fake)
        try:
            run_chat(fake, runtime)
            self.assertEqual(runtime.evolution.pending("feishu:chat1"), 2)
            self.assertEqual(len(list(self.paths.snapshots_dir.glob("*.json"))), 0)

            report = runtime.evolve()

            self.assertEqual(report.status, "ok")
            self.assertEqual(report.sessions, ["feishu:chat1"])
            self.assertEqual(
                [item["type"] for item in report.accepted], ["memory.add", "skill.create"]
            )
            self.assertEqual(report.rejected, [])
            self.assertIsNotNone(report.snapshot)
            self.assertTrue((self.paths.snapshots_dir / f"{report.snapshot}.json").is_file())

            entries = runtime.memory.list()
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0].text, MEMORY_ADD["text"])
            self.assertEqual(entries[0].source, "evolution")
            self.assertEqual(entries[0].tags, ["ald", "前驱体"])
            skill = runtime.skills.get("ald-precursor-checklist")
            self.assertIsNotNone(skill)
            self.assertEqual(skill.version, 1)  # type: ignore[union-attr]
            self.assertEqual(skill.origin, "evolved")  # type: ignore[union-attr]

            self.assertEqual(runtime.evolution.pending("feishu:chat1"), 0)
            state = json.loads(self.paths.state.read_text(encoding="utf-8"))
            self.assertEqual(state["sessions"]["feishu:chat1"], 2)

            records = self._ledger_records(runtime)
            self.assertEqual(
                [(item["type"], item["status"]) for item in records],
                [
                    ("genesis", "info"),
                    ("memory.add", "accepted"),
                    ("skill.create", "accepted"),
                    ("run.summary", "ok"),
                ],
            )
            self.assertEqual(records[1]["payload"]["id"], entries[0].id)
            self.assertEqual(records[2]["payload"]["name"], "ald-precursor-checklist")

            # Second run has nothing pending.
            second = runtime.evolve()
            self.assertEqual(second.status, "empty")
            self.assertEqual(len(fake.calls), 2)
            self.assertTrue(fake.calls[1]["json_mode"])
        finally:
            runtime.close()

    def test_skill_remove_and_genesis_protection(self) -> None:
        runtime = open_runtime(self.home, llm=FakeLLM([]))
        try:
            runtime.skills.create(
                Skill(
                    name="ald-precursor-checklist",
                    description="ALD 前驱体选型的检查清单与判据",
                    when_to_use="用户询问 ALD 前驱体选型时",
                    domain_tags=["ALD", "前驱体"],
                    body=SKILL_CREATE["body"],
                    origin="evolved",
                )
            )
            runtime.skills.record_hit("ald-precursor-checklist")
            fake = FakeLLM(
                [
                    LLMResponse(content="回答"),
                    LLMResponse(
                        content=proposal_text(
                            skills=[
                                {
                                    "op": "remove",
                                    "name": "ald-precursor-checklist",
                                    "reason": "低命中且内容可合并",
                                },
                                {
                                    "op": "remove",
                                    "name": "domain-brief",
                                    "reason": "尝试删除创世技能",
                                },
                            ]
                        )
                    ),
                ]
            )
            runtime.llm = fake  # type: ignore[assignment]
            runtime.agent.llm = fake
            runtime.evolution.llm = fake
            run_chat(fake, runtime)
            report = runtime.evolve()
            self.assertEqual(report.status, "ok")
            self.assertEqual([item["type"] for item in report.accepted], ["skill.remove"])
            self.assertEqual(len(report.rejected), 1)
            self.assertIn("创世技能", "；".join(report.rejected[0]["reasons"]))
            self.assertIsNone(runtime.skills.get("ald-precursor-checklist"))
            self.assertIsNotNone(runtime.skills.get("domain-brief"))
            self.assertEqual(runtime.skills.usage(), {})
            records = self._ledger_records(runtime)
            self.assertEqual(
                [item["type"] for item in records[-3:]],
                ["skill.remove", "skill.remove", "run.summary"],
            )
            self.assertEqual(
                [item["status"] for item in records[-3:-1]], ["accepted", "rejected"]
            )
        finally:
            runtime.close()

    def test_evolution_prompt_includes_capacity_usage(self) -> None:
        runtime = open_runtime(
            self.home,
            llm=FakeLLM(
                [
                    LLMResponse(content="回答"),
                    LLMResponse(content=proposal_text()),
                ]
            ),
        )
        try:
            entry = runtime.memory.add(
                kind="fact",
                text="ALD 前驱体选型要看蒸气压与热稳定性",
                tags=["ALD", "前驱体"],
                confidence=0.85,
                source="test",
            )
            runtime.memory.record_hits([entry.id])
            run_chat(runtime.llm, runtime)
            report = runtime.evolve()
            self.assertEqual(report.status, "ok")
            prompt = runtime.llm.calls[1]["messages"][1]["content"]  # type: ignore[attr-defined]
            self.assertIn("# 容量与使用统计", prompt)
            self.assertIn("命中合计 1", prompt)
            self.assertIn("从未命中 0", prompt)
            self.assertIn("低价值候选", prompt)
            self.assertIn(entry.id, prompt)
        finally:
            runtime.close()

    def test_snapshot_retention_and_prune(self) -> None:
        rewrite_config(self.home, {"snapshot_keep = 20": "snapshot_keep = 2"})
        runtime = open_runtime(self.home, llm=FakeLLM([]))
        try:
            ids = [runtime.evolution.create_snapshot() for _ in range(3)]
            remaining = snapshot_ids(self.paths.snapshots_dir)
            self.assertEqual(len(remaining), 2)
            self.assertIn(ids[-1], remaining)
            self.assertNotIn(ids[0], remaining)
            with self.assertRaisesRegex(ValidationError, "快照保留数量"):
                runtime.evolution.prune_snapshots(0)
        finally:
            runtime.close()

    def test_prune_snapshots_removes_oldest(self) -> None:
        runtime = open_runtime(self.home, llm=FakeLLM([]))
        try:
            ids = [runtime.evolution.create_snapshot() for _ in range(3)]
            for index, snapshot_id in enumerate(ids):
                path = self.paths.snapshots_dir / f"{snapshot_id}.json"
                os.utime(path, (1_700_000_000 + index, 1_700_000_000 + index))
            removed = runtime.prune_snapshots(2)
            self.assertEqual(removed, [ids[0]])
            self.assertEqual(snapshot_ids(self.paths.snapshots_dir), sorted(ids[1:]))
        finally:
            runtime.close()

    def test_rejections_do_not_write_and_still_advance_watermark(self) -> None:
        bad_memory = {
            "op": "add",
            "kind": "fact",
            "text": "今天天气不错适合出去散步",
            "tags": ["闲聊"],
            "confidence": 0.8,
        }
        secret_memory = {
            "op": "add",
            "kind": "fact",
            "text": f"ALD 前驱体实验记录里写了 {SECRET} 作为访问密钥",
            "tags": ["ALD"],
            "confidence": 0.8,
        }
        bad_skill = {
            **SKILL_CREATE,
            "name": "bad-skill",
            "domain_tags": ["cooking"],
            "body": "完全不相关的内容" * 5,
        }
        missing_remove = {"op": "remove", "target_id": "M-nope"}
        invalid_op = {
            "op": "upsert",
            "kind": "fact",
            "text": "ALD 前驱体标签写错了操作名",
            "tags": ["ALD"],
            "confidence": 0.8,
        }
        fake = FakeLLM(
            [
                LLMResponse(content="回答"),
                proposal_text(
                    [bad_memory, secret_memory, missing_remove, invalid_op], [bad_skill]
                ),
            ]
        )
        runtime = open_runtime(self.home, llm=fake)
        try:
            run_chat(fake, runtime)
            before = len(self._ledger_records(runtime))
            report = runtime.evolve()

            self.assertEqual(report.status, "ok")
            self.assertEqual(report.accepted, [])
            self.assertEqual(len(report.rejected), 5)
            self.assertIsNone(report.snapshot)
            self.assertEqual(list(self.paths.snapshots_dir.glob("*.json")), [])
            self.assertEqual(runtime.memory.list(), [])
            self.assertEqual([skill.name for skill in runtime.skills.list()], ["domain-brief"])
            self.assertEqual(runtime.evolution.pending("feishu:chat1"), 0)

            records = self._ledger_records(runtime)[before:]
            self.assertEqual(
                [(item["type"], item["status"]) for item in records],
                [
                    ("memory.add", "rejected"),
                    ("memory.add", "rejected"),
                    ("memory.remove", "rejected"),
                    ("memory.invalid", "rejected"),
                    ("skill.create", "rejected"),
                    ("run.summary", "ok"),
                ],
            )
            ledger_text = self.paths.ledger.read_text(encoding="utf-8")
            self.assertNotIn(SECRET, ledger_text)
            self.assertIn("[已隐去", ledger_text)
        finally:
            runtime.close()

    def test_replace_remove_and_skill_update(self) -> None:
        fake = FakeLLM([])
        runtime = open_runtime(self.home, llm=fake)
        try:
            try:
                first = runtime.memory.add(
                    kind="fact",
                    text="ALD 前驱体蒸气压影响台阶覆盖率",
                    tags=["ald"],
                    confidence=0.7,
                    source="test",
                )
                second = runtime.memory.add(
                    kind="lesson",
                    text="CMP 抛光液需要关注颗粒粒径分布",
                    tags=["cmp"],
                    confidence=0.7,
                    source="test",
                )
            except Exception as exc:  # pragma: no cover - surfaced as test failure
                self.fail(f"seeding memory failed: {exc}")
            fake._responses = [  # noqa: SLF001 - test re-scripts the fake
                LLMResponse(content="第一轮回答"),
                proposal_text(
                    [
                        {
                            "op": "replace",
                            "target_id": first.id,
                            "kind": "fact",
                            "text": "ALD 前驱体蒸气压决定台阶覆盖率与工艺窗口",
                            "tags": ["ALD"],
                            "confidence": 0.9,
                        },
                        {"op": "remove", "target_id": second.id},
                    ],
                    [
                        {
                            "op": "create",
                            "name": "cmp-slurry-notes",
                            "description": "CMP 抛光液关键参数与常见问题清单",
                            "when_to_use": "用户讨论 CMP 抛光液配方或缺陷时",
                            "domain_tags": ["CMP", "抛光液"],
                            "body": (
                                "# CMP 抛光液要点\n\n"
                                "1. 记录 pH、粒径分布与去除速率。\n"
                                "2. 区分事实与推断，注明出处。\n"
                            ),
                            "reason": "对话中的可复用要点",
                        }
                    ],
                ),
            ]
            run_chat(fake, runtime)
            report = runtime.evolve()
            self.assertEqual(report.status, "ok")
            self.assertEqual(
                [item["type"] for item in report.accepted],
                ["memory.replace", "memory.remove", "skill.create"],
            )
            entries = runtime.memory.list()
            self.assertEqual([entry.id for entry in entries], [first.id])
            self.assertIn("工艺窗口", entries[0].text)
            self.assertAlmostEqual(entries[0].confidence, 0.9)

            fake._responses = [  # noqa: SLF001
                LLMResponse(content="第二轮回答"),
                proposal_text(
                    [],
                    [
                        {
                            "op": "update",
                            "name": "cmp-slurry-notes",
                            "description": "CMP 抛光液关键参数、常见问题与验证步骤",
                            "when_to_use": "用户讨论 CMP 抛光液配方、缺陷或验证时",
                            "domain_tags": ["CMP", "抛光液"],
                            "body": (
                                "# CMP 抛光液要点\n\n"
                                "1. 记录 pH、粒径分布与去除速率。\n"
                                "2. 区分事实与推断，注明出处。\n"
                                "3. 每次调整只改一个变量。\n"
                            ),
                            "reason": "补充验证步骤",
                        }
                    ],
                ),
            ]
            run_chat(fake, runtime)
            report2 = runtime.evolve()
            self.assertEqual([item["type"] for item in report2.accepted], ["skill.update"])
            updated = runtime.skills.get("cmp-slurry-notes")
            self.assertEqual(updated.version, 2)  # type: ignore[union-attr]
            self.assertIn("只改一个变量", updated.body)  # type: ignore[union-attr]
        finally:
            runtime.close()

    def test_dry_run_does_not_write_or_advance(self) -> None:
        fake = FakeLLM(
            [LLMResponse(content="回答"), proposal_text([MEMORY_ADD], [SKILL_CREATE])]
        )
        runtime = open_runtime(self.home, llm=fake)
        try:
            run_chat(fake, runtime)
            before_ledger = self._ledger_records(runtime)
            report = runtime.evolve(dry_run=True)
            self.assertEqual(report.status, "ok")
            self.assertIsNone(report.snapshot)
            self.assertEqual(len(report.accepted), 2)
            self.assertTrue(all(item.get("preview") for item in report.accepted))
            self.assertEqual(runtime.memory.list(), [])
            self.assertEqual([skill.name for skill in runtime.skills.list()], ["domain-brief"])
            self.assertEqual(list(self.paths.snapshots_dir.glob("*.json")), [])
            self.assertEqual(self._ledger_records(runtime), before_ledger)
            self.assertEqual(runtime.evolution.pending("feishu:chat1"), 2)
            state_text = (
                self.paths.state.read_text(encoding="utf-8")
                if self.paths.state.exists()
                else ""
            )
            self.assertNotIn("feishu:chat1", state_text)
        finally:
            runtime.close()

    def test_invalid_proposal_json_recorded_and_watermark_kept(self) -> None:
        fake = FakeLLM([LLMResponse(content="回答"), LLMResponse(content="这不是 JSON")])
        runtime = open_runtime(self.home, llm=fake)
        try:
            run_chat(fake, runtime)
            report = runtime.evolve()
            self.assertEqual(report.status, "error")
            self.assertIn("解析失败", report.message)
            self.assertEqual(runtime.evolution.pending("feishu:chat1"), 2)
            records = self._ledger_records(runtime)
            self.assertEqual(
                (records[-1]["type"], records[-1]["status"]), ("proposal.rejected", "rejected")
            )
            self.assertEqual(list(self.paths.snapshots_dir.glob("*.json")), [])
        finally:
            runtime.close()

    def test_llm_error_keeps_watermark(self) -> None:
        def boom(_messages: object, _tools: object) -> LLMResponse:
            raise LLMError("timeout")

        fake = FakeLLM([LLMResponse(content="回答"), boom])
        runtime = open_runtime(self.home, llm=fake)
        try:
            run_chat(fake, runtime)
            before = len(self._ledger_records(runtime))
            report = runtime.evolve()
            self.assertEqual(report.status, "error")
            self.assertIn("LLM", report.message)
            self.assertEqual(runtime.evolution.pending("feishu:chat1"), 2)
            self.assertEqual(len(self._ledger_records(runtime)), before)
        finally:
            runtime.close()

    def test_rollback_restores_snapshot(self) -> None:
        fake = FakeLLM(
            [LLMResponse(content="回答"), proposal_text([MEMORY_ADD], [SKILL_CREATE])]
        )
        runtime = open_runtime(self.home, llm=fake)
        try:
            run_chat(fake, runtime)
            report = runtime.evolve()
            snapshot = report.snapshot
            self.assertIsNotNone(snapshot)
            self.assertEqual(len(runtime.memory.list()), 1)
            self.assertIsNotNone(runtime.skills.get("ald-precursor-checklist"))
            extra = runtime.memory.add(
                kind="fact",
                text="薄膜厚度量测需要关注折射率模型",
                tags=["薄膜"],
                confidence=0.7,
                source="test",
            )
            self.assertIsNotNone(extra.id)
            self.assertEqual(len(runtime.memory.list()), 2)

            # The snapshot was taken right before the evolution run, so rollback
            # undoes the whole run (snapshot contents, not the later additions).
            rollback_report = runtime.rollback(str(snapshot))
            self.assertEqual(rollback_report.status, "ok")
            self.assertEqual(runtime.memory.list(), [])
            self.assertEqual([skill.name for skill in runtime.skills.list()], ["domain-brief"])
            last = self._ledger_records(runtime)[-1]
            self.assertEqual((last["type"], last["status"]), ("rollback", "ok"))
            self.assertEqual(last["payload"]["snapshot"], snapshot)
        finally:
            runtime.close()

        # Reloading after rollback still verifies the ledger chain.
        from xiaomai.domain import verify_instance

        verify_instance(self.home)

    def test_rollback_rejects_bad_or_missing_snapshot(self) -> None:
        fake = FakeLLM([])
        runtime = open_runtime(self.home, llm=fake)
        try:
            for bad in ("../etc", "nope", "", "a b"):
                with self.subTest(bad=bad), self.assertRaises(ValidationError):
                    runtime.rollback(bad)
        finally:
            runtime.close()

    def test_summary_mentions_session_and_counts(self) -> None:
        fake = FakeLLM(
            [LLMResponse(content="回答"), proposal_text([MEMORY_ADD], [])]
        )
        runtime = open_runtime(self.home, llm=fake)
        try:
            run_chat(fake, runtime)
            report = runtime.evolve()
            self.assertIn("接受 1 条", report.message)
            self.assertIn("拒绝 0 条", report.message)
            summary = self._ledger_records(runtime)[-1]
            self.assertEqual(summary["payload"]["sessions"], ["feishu:chat1"])
            self.assertEqual(summary["payload"]["accepted"], 1)
            self.assertEqual(summary["payload"]["snapshot"], report.snapshot)
        finally:
            runtime.close()

    def test_evolution_prompt_includes_genome_and_memory_ids(self) -> None:
        fake = FakeLLM(
            [LLMResponse(content="回答"), proposal_text([], [])]
        )
        runtime = open_runtime(self.home, llm=fake)
        try:
            runtime.memory.add(
                kind="fact",
                text="ALD 前驱体需要关注蒸气压",
                tags=["ald"],
                confidence=0.7,
                source="test",
            )
            run_chat(fake, runtime)
            runtime.evolve()
            system_prompt = fake.calls[1]["messages"][0]["content"]
            user_prompt = fake.calls[1]["messages"][1]["content"]
            self.assertIn("只输出一个 JSON 对象", system_prompt)
            self.assertIn("集成电路材料", user_prompt)
            self.assertIn("M-", user_prompt)
            self.assertIn("ALD 前驱体需要关注蒸气压", user_prompt)
            self.assertIn("ALD 前驱体选型要注意什么", user_prompt)
            self.assertIn("domain-brief", user_prompt)
            self.assertIn("只输出", system_prompt)
        finally:
            runtime.close()

    def _eval_set(self) -> Path:
        path = Path(self._tmp.name) / "gate.jsonl"
        path.write_text(
            json.dumps(
                {
                    "id": "precursor",
                    "question": "ALD 前驱体选型要注意什么？",
                    "expected_memory_terms": ["蒸气压", "热稳定性"],
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        return path

    def test_eval_gate_accepts_improving_candidate(self) -> None:
        fake = FakeLLM(
            [
                LLMResponse(content="ALD 前驱体选型先看蒸气压与热稳定性。"),
                proposal_text([MEMORY_ADD], []),
            ]
        )
        eval_set = self._eval_set()
        runtime = open_runtime(self.home, llm=fake)
        try:
            run_chat(fake, runtime)
            report = runtime.evolve(eval_set=eval_set)

            self.assertEqual(report.status, "ok")
            self.assertTrue(report.gate and report.gate["passed"])
            self.assertFalse(report.rolled_back)
            self.assertEqual(len(report.effective_accepted), 1)
            self.assertEqual(len(runtime.memory.list()), 1)
            records = self._ledger_records(runtime)
            self.assertIn(("eval.gate", "accepted"), [(r["type"], r["status"]) for r in records])
        finally:
            runtime.close()

    def test_eval_gate_rolls_back_non_improving_candidate(self) -> None:
        unrelated = {
            "op": "add",
            "kind": "fact",
            "text": "ALD 设备腔体需要定期清洁维护",
            "tags": ["ALD", "设备"],
            "confidence": 0.8,
            "reason": "设备维护经验",
        }
        fake = FakeLLM(
            [
                LLMResponse(content="回答"),
                proposal_text([unrelated], []),
            ]
        )
        eval_set = self._eval_set()
        runtime = open_runtime(self.home, llm=fake)
        try:
            run_chat(fake, runtime)
            report = runtime.evolve(eval_set=eval_set)

            self.assertEqual(report.status, "ok")
            self.assertTrue(report.gate is not None and not report.gate["passed"])
            self.assertTrue(report.rolled_back)
            self.assertEqual(report.effective_accepted, [])
            self.assertEqual(runtime.memory.list(), [])
            records = self._ledger_records(runtime)
            self.assertIn(("eval.gate", "rejected"), [(r["type"], r["status"]) for r in records])
            self.assertEqual(records[-2]["type"], "rollback")
        finally:
            runtime.close()


if __name__ == "__main__":
    unittest.main()
