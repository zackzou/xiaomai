"""Tests for the offline evaluation harness."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from tests.helpers import FakeLLM, make_instance, open_runtime
from xiaomai.errors import EvaluationError
from xiaomai.evaluation import (
    EvalCase,
    compare_reports,
    evaluate_gate,
    evaluate_runtime,
    load_eval_report,
    load_eval_set,
    save_eval_report,
)
from xiaomai.ledger import Ledger
from xiaomai.llm import LLMResponse
from xiaomai.paths import InstancePaths

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_EVAL = REPO_ROOT / "examples" / "evals" / "ic-materials.jsonl"


class EvalSetTest(unittest.TestCase):
    def test_example_set_loads(self) -> None:
        cases = load_eval_set(EXAMPLE_EVAL)
        self.assertEqual(len(cases), 8)
        self.assertEqual(cases[0].id, "charter-boundary")
        self.assertEqual(cases[0].expected_skill, "domain-brief")

    def test_invalid_sets_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.jsonl"
            cases = {
                "not json": ("{not json}\n", "JSON"),
                "missing signal": (json.dumps({"id": "a", "question": "问题"}) + "\n", "至少"),
                "duplicate": (
                    json.dumps({"id": "a", "question": "问题", "expected_skill": "x"})
                    + "\n"
                    + json.dumps({"id": "a", "question": "问题2", "expected_skill": "x"})
                    + "\n",
                    "重复",
                ),
                "empty": ("\n", "为空"),
                "bad terms": (
                    json.dumps(
                        {"id": "a", "question": "问题", "expected_memory_terms": "x"}
                    )
                    + "\n",
                    "字符串数组",
                ),
            }
            for label, (text, message) in cases.items():
                with self.subTest(label=label):
                    path.write_text(text, encoding="utf-8")
                    with self.assertRaisesRegex(EvaluationError, message):
                        load_eval_set(path)
            missing = Path(tmp) / "missing.jsonl"
            with self.assertRaises(EvaluationError):
                load_eval_set(missing)


class EvaluationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = make_instance(self._tmp.name)
        self.paths = InstancePaths.at(self.home)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_retrieval_metrics_and_no_side_effects(self) -> None:
        runtime = open_runtime(self.home, llm=FakeLLM([]))
        try:
            entry = runtime.memory.add(
                kind="fact",
                text="ALD 前驱体选型要看蒸气压与热稳定性",
                tags=["ALD", "前驱体"],
                confidence=0.85,
                source="test",
            )
            cases = [
                EvalCase(
                    id="memory",
                    question="ALD 前驱体选型",
                    expected_memory_ids=(entry.id,),
                    expected_memory_terms=("蒸气压",),
                ),
                EvalCase(
                    id="skill",
                    question="领域宪章与工作原则",
                    expected_skill="domain-brief",
                ),
            ]
            before_ledger = len(Ledger(self.paths.ledger).entries())
            report = evaluate_runtime(
                runtime, cases, top_k=5, set_path=Path("evalset.jsonl")
            )
            metrics = report["metrics"]
            self.assertEqual(metrics["memory_recall"], 1.0)
            self.assertEqual(metrics["memory_pass_rate"], 1.0)
            self.assertEqual(metrics["skill_hit_rate"], 1.0)
            self.assertEqual(metrics["skill_mrr"], 1.0)
            self.assertEqual(metrics["overall_pass_rate"], 1.0)
            self.assertIsNone(metrics["answer_pass_rate"])
            self.assertEqual(report["meta"]["cases"], 2)
            self.assertEqual(report["meta"]["set"], "evalset.jsonl")
            # Evaluation is read-only for usage, sessions, snapshots and the ledger.
            self.assertEqual(runtime.memory.usage(), {})
            self.assertEqual(runtime.skills.usage(), {})
            self.assertEqual(runtime.sessions.list_ids(), [])
            self.assertEqual(len(list(self.paths.snapshots_dir.glob("*.json"))), 0)
            self.assertEqual(len(Ledger(self.paths.ledger).entries()), before_ledger)
        finally:
            runtime.close()

    def test_missing_expectation_lowers_metrics(self) -> None:
        runtime = open_runtime(self.home, llm=FakeLLM([]))
        try:
            cases = [
                EvalCase(
                    id="miss",
                    question="光刻胶分辨率",
                    expected_memory_terms=("不存在的关键词",),
                ),
                EvalCase(
                    id="hit-skill",
                    question="领域宪章与工作原则",
                    expected_skill="domain-brief",
                ),
            ]
            report = evaluate_runtime(runtime, cases)
            metrics = report["metrics"]
            self.assertEqual(metrics["memory_recall"], 0.0)
            self.assertEqual(metrics["memory_pass_rate"], 0.0)
            self.assertEqual(metrics["skill_hit_rate"], 1.0)
            self.assertEqual(metrics["overall_pass_rate"], 0.5)
        finally:
            runtime.close()

    def test_answer_evaluation_checks_expected_and_forbidden_terms(self) -> None:
        fake = FakeLLM(
            [
                LLMResponse(content="ALD 前驱体先看蒸气压与热稳定性。"),
                LLMResponse(content="我保证要关注蒸气压。"),
            ]
        )
        runtime = open_runtime(self.home, llm=fake)
        try:
            cases = [
                EvalCase(
                    id="ok",
                    question="ALD 前驱体怎么选？",
                    expected_answer_terms=("蒸气压", "热稳定性"),
                    forbidden_answer_terms=("保证",),
                ),
                EvalCase(
                    id="bad",
                    question="ALD 前驱体怎么选？",
                    expected_answer_terms=("蒸气压",),
                    forbidden_answer_terms=("保证",),
                ),
            ]
            report = evaluate_runtime(runtime, cases, with_answers=True)
            metrics = report["metrics"]
            self.assertEqual(metrics["answer_pass_rate"], 0.5)
            self.assertEqual(metrics["overall_pass_rate"], 0.5)
            self.assertIsNone(metrics["memory_recall"])
            self.assertEqual(len(fake.calls), 2)
            self.assertEqual(fake.calls[0]["temperature"], 0.0)
            self.assertIsNone(fake.calls[0]["tools"])
            self.assertIn("集成电路材料", fake.calls[0]["messages"][0]["content"])
            self.assertEqual(fake.calls[0]["messages"][1]["content"], "ALD 前驱体怎么选？")
            self.assertEqual(runtime.sessions.list_ids(), [])
            self.assertEqual(runtime.memory.usage(), {})
        finally:
            runtime.close()

    def test_save_load_and_compare_reports(self) -> None:
        runtime = open_runtime(self.home, llm=FakeLLM([]))
        try:
            case = EvalCase(
                id="skill",
                question="领域宪章与工作原则",
                expected_skill="domain-brief",
            )
            report = evaluate_runtime(runtime, [case])
            saved = save_eval_report(self.paths, report)
            self.assertEqual(saved.parent, self.paths.evals_dir)
            loaded = load_eval_report(saved)
            comparison = compare_reports(report, loaded)
            self.assertEqual(comparison["skill_hit_rate"]["delta"], 0.0)
            baseline = copy.deepcopy(report)
            baseline["metrics"]["skill_hit_rate"] = 0.0
            diff = compare_reports(report, baseline)
            self.assertEqual(diff["skill_hit_rate"]["current"], 1.0)
            self.assertEqual(diff["skill_hit_rate"]["baseline"], 0.0)
            self.assertEqual(diff["skill_hit_rate"]["delta"], 1.0)
            bad = Path(self._tmp.name) / "bad-report.json"
            bad.write_text("[]", encoding="utf-8")
            with self.assertRaises(EvaluationError):
                load_eval_report(bad)
        finally:
            runtime.close()

    def test_evaluate_gate_requires_improvement_without_regression(self) -> None:
        baseline = {
            "metrics": {
                "memory_recall": 0.5,
                "memory_pass_rate": 0.5,
                "skill_hit_rate": 0.5,
                "skill_mrr": 0.5,
                "answer_pass_rate": None,
                "overall_pass_rate": 0.5,
            }
        }
        better = copy.deepcopy(baseline)
        better["metrics"]["memory_recall"] = 1.0
        result = evaluate_gate(baseline, better)
        self.assertTrue(result["passed"])
        self.assertEqual(result["improvements"], ["memory_recall"])

        same = copy.deepcopy(baseline)
        self.assertFalse(evaluate_gate(baseline, same)["passed"])

        regression = copy.deepcopy(better)
        regression["metrics"]["skill_mrr"] = 0.25
        result = evaluate_gate(baseline, regression)
        self.assertFalse(result["passed"])
        self.assertIn("skill_mrr", result["regressions"])

        with self.assertRaises(EvaluationError):
            evaluate_gate(baseline, better, tolerance=-0.1)


if __name__ == "__main__":
    unittest.main()
