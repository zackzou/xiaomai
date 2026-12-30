"""Tests for the skill store and SKILL.md round-tripping."""

from __future__ import annotations

import dataclasses
import tempfile
import unittest

from tests.helpers import make_instance
from xiaomai.domain import verify_instance
from xiaomai.errors import ValidationError
from xiaomai.paths import InstancePaths
from xiaomai.skills import Skill, SkillStore, dump_skill, parse_skill_text

VALID_BODY = (
    "# ALD 前驱体选型清单\n\n"
    "1. 先确认工艺温度窗口与蒸气压要求。\n"
    "2. 对比热稳定性、分解温度与杂质控制。\n"
    "3. 记录结论出处；无出处时标注为推断。\n"
)


def make_skill(name: str = "ald-precursor-checklist") -> Skill:
    return Skill(
        name=name,
        description="ALD 前驱体选型的检查清单与判据",
        when_to_use="用户询问 ALD 前驱体选型或对比时",
        domain_tags=["ALD", "前驱体"],
        body=VALID_BODY,
        origin="evolved",
    )


class SkillTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = make_instance(self._tmp.name)
        self.paths = InstancePaths.at(self.home)
        self.genome = verify_instance(self.home)
        self.store = SkillStore(self.paths.skills_dir, self.genome)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_genesis_skill_exists(self) -> None:
        skills = self.store.list()
        self.assertEqual([skill.name for skill in skills], ["domain-brief"])
        brief = skills[0]
        self.assertEqual(brief.origin, "genesis")
        self.assertEqual(brief.version, 1)
        self.assertIn("ic-materials", brief.domain_tags)
        self.assertIn("领域工作准则", brief.body)
        self.assertIn("domain-brief", self.store.index_for_prompt())
        self.assertEqual(self.store.search("领域宪章")[0].name, "domain-brief")

    def test_create_roundtrip_and_versioning(self) -> None:
        created = self.store.create(make_skill())
        self.assertEqual(created.version, 1)
        path = self.paths.skills_dir / created.name / "SKILL.md"
        text = path.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("+++\n"))
        parsed = parse_skill_text(text)
        self.assertEqual(parsed.description, created.description)
        self.assertEqual(parsed.domain_tags, ["ald", "前驱体"])
        self.assertEqual(parsed.body, VALID_BODY.strip())

        updated = self.store.update(
            created.name,
            description="ALD 前驱体选型的检查清单、判据与常见误区",
            when_to_use="用户询问 ALD 前驱体选型、对比或评审时",
            domain_tags=["ALD"],
            body=VALID_BODY + "4. 补充：核对供应链与批次一致性。\n",
        )
        self.assertEqual(updated.version, 2)
        self.assertEqual(updated.origin, "evolved")
        self.assertEqual(updated.created_at, created.created_at)
        self.assertEqual(self.store.get(created.name).version, 2)  # type: ignore[union-attr]
        self.assertIn("供应链", self.store.get(created.name).body)  # type: ignore[union-attr]

    def test_quotes_and_newlines_roundtrip(self) -> None:
        skill = make_skill("quoted-skill")
        skill.body = '包含 "双引号"、\'单引号\'、反斜杠 \\ 与换行：\n\n' + VALID_BODY
        skill.description = '带 "引号" 的 ALD 前驱体说明'
        created = self.store.create(skill)
        loaded = self.store.get(created.name)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.body, skill.body.strip())  # type: ignore[union-attr]
        self.assertEqual(loaded.description, skill.description)  # type: ignore[union-attr]

    def test_invalid_skills_rejected(self) -> None:
        cases = {
            "bad name": make_skill("Bad_Name"),
            "short name": make_skill("a"),
            "off-domain tag": dataclasses.replace(make_skill(), domain_tags=["cooking"]),
            "empty tags": dataclasses.replace(make_skill(), domain_tags=[]),
            "short description": dataclasses.replace(make_skill(), description="太短"),
            "short body": dataclasses.replace(make_skill(), body="太短"),
            "bad when": dataclasses.replace(make_skill(), when_to_use="x"),
        }
        for label, skill in cases.items():
            with self.subTest(label=label):
                with self.assertRaises(ValidationError):
                    self.store.create(skill)
        with self.assertRaises(ValidationError):
            self.store.update(
                "nope",
                description="一条足够长的技能描述",
                when_to_use="需要时",
                domain_tags=["ald"],
                body=VALID_BODY,
            )
        with self.assertRaises(ValidationError):
            self.store.delete("nope")

    def test_path_traversal_names_are_ignored(self) -> None:
        self.assertIsNone(self.store.get("../../etc/passwd"))
        self.assertFalse(self.store.exists("../x"))
        with self.assertRaises(ValidationError):
            self.store.delete("../x")

    def test_max_skills_limit(self) -> None:
        genome = dataclasses.replace(
            self.genome, evolution=dataclasses.replace(self.genome.evolution, max_skills=1)
        )
        store = SkillStore(self.paths.skills_dir, genome)
        with self.assertRaisesRegex(ValidationError, "上限"):
            store.create(make_skill())
        self.assertEqual(len(store.list()), 1)

    def test_export_import_restores_exact_set(self) -> None:
        snapshot = self.store.export_state()
        created = self.store.create(make_skill())
        self.assertTrue(self.store.exists(created.name))
        self.store.import_state(snapshot)
        self.assertEqual([skill.name for skill in self.store.list()], ["domain-brief"])
        self.assertFalse((self.paths.skills_dir / created.name).exists())

    def test_dump_parse_malformed(self) -> None:
        skill = make_skill()
        text = dump_skill(skill)
        self.assertIn('name = "ald-precursor-checklist"', text)
        with self.assertRaises(Exception):
            parse_skill_text("no front matter")
        with self.assertRaises(Exception):
            parse_skill_text("+++\nname = \n+++\nbody")


if __name__ == "__main__":
    unittest.main()
