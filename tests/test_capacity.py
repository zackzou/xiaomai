"""Tests for usage counters, capacity reports and candidate suggestions."""

from __future__ import annotations

import tempfile
import unittest

from tests.helpers import FakeLLM, make_instance, open_runtime
from xiaomai.capacity import build_capacity_report
from xiaomai.skills import Skill

SKILL_BODY = (
    "# ALD 前驱体选型清单\n\n"
    "1. 先确认工艺温度窗口与蒸气压要求。\n"
    "2. 对比热稳定性、分解温度与杂质控制。\n"
    "3. 记录结论出处；无出处时标注为推断。\n"
)


class CapacityTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = make_instance(self._tmp.name)
        self.runtime = open_runtime(self.home, llm=FakeLLM([]))

    def tearDown(self) -> None:
        self.runtime.close()
        self._tmp.cleanup()

    def _add_memory(self, text: str, *, pinned: bool = False):
        return self.runtime.memory.add(
            kind="fact",
            text=text,
            tags=["ALD", "前驱体"],
            confidence=0.8,
            source="test",
            pinned=pinned,
        )

    def _add_skill(self, name: str = "ald-precursor-checklist") -> None:
        self.runtime.skills.create(
            Skill(
                name=name,
                description="ALD 前驱体选型的检查清单与判据",
                when_to_use="用户询问 ALD 前驱体选型时",
                domain_tags=["ALD", "前驱体"],
                body=SKILL_BODY,
                origin="evolved",
            )
        )

    def test_usage_counters_candidates_and_genesis_exclusion(self) -> None:
        pinned = self._add_memory("ALD 前驱体优先看蒸气压", pinned=True)
        plain = self._add_memory("ALD 前驱体还要关注热稳定性")
        self.runtime.memory.record_hits([plain.id])
        self._add_skill()
        self.runtime.skills.record_hit("ald-precursor-checklist")
        report = self.runtime.capacity()
        memory = report["memory"]
        self.assertEqual(memory["entries"], 2)
        self.assertEqual(memory["pinned"], 1)
        self.assertEqual(memory["total_hits"], 1)
        self.assertEqual(memory["never_hit"], 1)
        self.assertEqual([item["id"] for item in memory["candidates"]], [plain.id])
        self.assertEqual(memory["candidates"][0]["hits"], 1)
        self.assertEqual(memory["candidates"][0]["last_hit_at"] != "", True)
        self.assertNotIn(pinned.id, [item["id"] for item in memory["candidates"]])

        skills = report["skills"]
        self.assertEqual(skills["count"], 2)
        self.assertEqual(skills["total_hits"], 1)
        self.assertEqual(skills["never_used"], 1)
        self.assertEqual(
            [item["name"] for item in skills["candidates"]], ["ald-precursor-checklist"]
        )
        self.assertFalse(report["pressure"])

    def test_capacity_pressure_and_limits(self) -> None:
        self._add_memory("ALD 前驱体优先看蒸气压")
        self._add_skill()
        report = build_capacity_report(
            memory=self.runtime.memory,
            skills=self.runtime.skills,
            memory_budget_chars=1,
            max_skills=1,
            limit=1,
        )
        self.assertTrue(report["pressure"])
        self.assertEqual(len(report["pressure_reasons"]), 2)
        self.assertEqual(len(report["memory"]["candidates"]), 1)

    def test_usage_is_pruned_when_entries_are_removed(self) -> None:
        entry = self._add_memory("ALD 前驱体蒸气压")
        self.runtime.memory.record_hits([entry.id, "M-unknown"])
        self.assertEqual(self.runtime.memory.usage_for(entry.id).hits, 1)
        self.runtime.memory.remove(entry.id)
        self.assertEqual(self.runtime.memory.usage(), {})
        self._add_skill()
        self.runtime.skills.record_hit("ald-precursor-checklist")
        self.assertEqual(self.runtime.skills.usage_for("ald-precursor-checklist").hits, 1)
        self.runtime.skills.delete("ald-precursor-checklist")
        self.assertEqual(self.runtime.skills.usage(), {})


if __name__ == "__main__":
    unittest.main()
