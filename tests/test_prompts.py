"""Tests for prompt templates."""

from __future__ import annotations

import unittest

from tests.helpers import EXAMPLE_DOMAIN
from xiaomai.domain import parse_genome
from xiaomai.prompts import (
    EVOLUTION_SYSTEM_PROMPT,
    PROPOSAL_JSON_HINT,
    agent_system_prompt,
    evolution_user_prompt,
)


class PromptTest(unittest.TestCase):
    def setUp(self) -> None:
        self.genome = parse_genome(EXAMPLE_DOMAIN.read_text(encoding="utf-8"))

    def test_agent_system_prompt_contains_locked_context(self) -> None:
        prompt = agent_system_prompt(
            genome=self.genome,
            memory_text="M-1 ALD 前驱体看蒸气压",
            skills_index="- ald-precursor-checklist：选型清单",
            now="2026-12-31T00:00:00Z",
            channel="feishu",
        )
        self.assertIn(self.genome.name, prompt)
        self.assertIn(self.genome.mission, prompt)
        self.assertIn("领域锁定规则（最高优先级）", prompt)
        self.assertIn("M-1 ALD 前驱体看蒸气压", prompt)
        self.assertIn("ald-precursor-checklist", prompt)
        self.assertIn("当前对话渠道：feishu", prompt)
        self.assertIn("当前时间：2026-12-31T00:00:00Z", prompt)
        for tool in ("recall", "skill_view", "remember"):
            self.assertIn(tool, prompt)

    def test_agent_system_prompt_omits_channel_by_default(self) -> None:
        prompt = agent_system_prompt(
            genome=self.genome,
            memory_text="（暂无）",
            skills_index="（空）",
            now="2026-12-31T00:00:00Z",
        )
        self.assertNotIn("当前对话渠道", prompt)

    def test_evolution_prompts_include_policy_and_schema(self) -> None:
        self.assertIn("只输出一个 JSON 对象", EVOLUTION_SYSTEM_PROMPT)
        prompt = evolution_user_prompt(
            genome=self.genome,
            memory_lines="- M-1 ALD 前驱体看蒸气压",
            skill_index="- domain-brief",
            transcript="用户：ALD 前驱体怎么选？",
        )
        self.assertIn(self.genome.name, prompt)
        self.assertIn("用户：ALD 前驱体怎么选？", prompt)
        self.assertIn("domain-brief", prompt)
        self.assertIn(str(self.genome.evolution.memory_budget_chars), prompt)
        self.assertIn(str(self.genome.evolution.max_skills), prompt)
        self.assertIn(PROPOSAL_JSON_HINT, prompt)


if __name__ == "__main__":
    unittest.main()
