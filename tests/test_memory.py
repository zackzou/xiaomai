"""Tests for the memory store."""

from __future__ import annotations

import json
import tempfile
import unittest

from tests.helpers import make_instance
from xiaomai.domain import verify_instance
from xiaomai.errors import StoreError, ValidationError
from xiaomai.memory import MemoryStore
from xiaomai.paths import InstancePaths


class MemoryTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = make_instance(self._tmp.name)
        self.paths = InstancePaths.at(self.home)
        self.genome = verify_instance(self.home)
        self.store = MemoryStore(
            self.paths, self.genome.evolution.memory_budget_chars, self.genome.slug
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _add(self, text: str = "ALD 前驱体需要关注蒸气压与热稳定性", **kwargs: object):
        params = {
            "kind": "fact",
            "text": text,
            "tags": ["ALD", "前驱体"],
            "confidence": 0.8,
            "source": "test",
        }
        params.update(kwargs)
        return self.store.add(**params)  # type: ignore[arg-type]

    def test_add_persists_and_renders(self) -> None:
        entry = self._add()
        self.assertTrue(entry.id.startswith("M-"))
        self.assertEqual(entry.tags, ["ald", "前驱体"])
        data = json.loads(self.paths.memory_json.read_text(encoding="utf-8"))
        self.assertEqual(len(data["entries"]), 1)
        markdown = self.paths.memory_md.read_text(encoding="utf-8")
        self.assertIn(entry.id, markdown)
        self.assertIn("ALD 前驱体", markdown)
        reloaded = MemoryStore(self.paths, 6000, "ic-materials")
        self.assertEqual([item.id for item in reloaded.list()], [entry.id])
        self.assertIn(entry.id, reloaded.render_for_prompt())

    def test_empty_memory_rendering(self) -> None:
        self.assertEqual(self.store.render_for_prompt(), "（暂无）")
        self.assertIn("（暂无）", self.paths.memory_md.read_text(encoding="utf-8"))

    def test_budget_enforced_on_add_and_replace(self) -> None:
        small = MemoryStore(self.paths, 25, "ic-materials")
        first = small.add(
            kind="fact", text="ALD 前驱体蒸气压", tags=["ald"], confidence=0.8, source="test"
        )
        with self.assertRaisesRegex(ValidationError, "预算"):
            small.add(
                kind="fact",
                text="ALD 前驱体热稳定性需要重点关注的参数",
                tags=["ald"],
                confidence=0.8,
                source="test",
            )
        with self.assertRaisesRegex(ValidationError, "预算"):
            small.replace(first.id, text="ALD " + "很长" * 12)
        self.assertEqual(small.total_chars(), len("ALD 前驱体蒸气压"))

    def test_replace_and_remove(self) -> None:
        entry = self._add()
        updated = self.store.replace(
            entry.id,
            text="ALD 前驱体选型要看蒸气压、热稳定性与分解温度",
            tags=["ALD"],
            confidence=0.9,
            source="evolution",
        )
        self.assertEqual(updated.id, entry.id)
        self.assertEqual(updated.created_at, entry.created_at)
        self.assertEqual(updated.tags, ["ald"])
        self.assertEqual(updated.source, "evolution")
        self.assertAlmostEqual(updated.confidence, 0.9)
        self.assertIn("分解温度", self.paths.memory_md.read_text(encoding="utf-8"))
        self.store.remove(entry.id)
        self.assertEqual(self.store.list(), [])
        with self.assertRaises(ValidationError):
            self.store.remove(entry.id)
        with self.assertRaises(ValidationError):
            self.store.replace("M-missing", text="ALD 新的正文内容")

    def test_invalid_input_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            self._add(kind="rumor")
        with self.assertRaises(ValidationError):
            self._add(tags=[])
        with self.assertRaises(ValidationError):
            self._add(confidence=1.5)
        with self.assertRaises(ValidationError):
            self._add(text="   ")

    def test_search_prefers_tag_matches(self) -> None:
        ald = self._add()
        photo = self._add(text="光刻胶的灵敏度与分辨率需要权衡", tags=["光刻胶"])
        results = self.store.search("光刻胶", limit=5)
        self.assertEqual([item.id for item in results], [photo.id])
        results = self.store.search("ALD 前驱体", limit=5)
        self.assertEqual(results[0].id, ald.id)
        self.assertEqual(self.store.search("   "), [])
        self.assertEqual(self.store.search("完全无关词汇"), [])

    def test_pinned_entry_is_ranked_and_rendered(self) -> None:
        plain = self._add(text="ALD 前驱体优先看蒸气压", confidence=1.0)
        pinned = self._add(text="ALD 前驱体优先看蒸气压", confidence=0.6, pinned=True)
        results = self.store.search("ALD 前驱体", limit=5)
        self.assertEqual([item.id for item in results[:2]], [pinned.id, plain.id])
        markdown = self.store.render_markdown()
        self.assertIn("置顶", markdown)
        self.assertIn("; pinned)", self.store.render_for_prompt())
        updated = self.store.replace(pinned.id, confidence=0.7)
        self.assertTrue(updated.pinned)

    def test_export_import_roundtrip(self) -> None:
        entry = self._add()
        state = self.store.export_state()
        self.store.remove(entry.id)
        self.assertEqual(self.store.list(), [])
        self.store.import_state(state)
        self.assertEqual([item.id for item in self.store.list()], [entry.id])
        with self.assertRaises(StoreError):
            self.store.import_state({"entries": "bad"})
        with self.assertRaises(StoreError):
            self.store.import_state({"entries": [{"id": "M-1"}]})


if __name__ == "__main__":
    unittest.main()
