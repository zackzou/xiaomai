"""Tests for the immutable domain lock, init and verification."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import EXAMPLE_DOMAIN, make_instance
from xiaomai.domain import init_instance, parse_genome, verify_instance
from xiaomai.errors import ConfigError, DomainLockError, LedgerIntegrityError
from xiaomai.ledger import Ledger
from xiaomai.paths import InstancePaths
from xiaomai.skills import SkillStore

MINIMAL_GENOME = """\
version = 1
name = "测试领域"
slug = "test-domain"
mission = "这是一个用于测试的领域使命描述"
principles = ["原则一"]
vocabulary = ["测试词"]

[scope]
in_scope = ["测试范围"]
out_of_scope = ["范围外"]
"""


class DomainTest(unittest.TestCase):
    def test_minimal_genome_defaults(self) -> None:
        genome = parse_genome(MINIMAL_GENOME)
        self.assertEqual(genome.slug, "test-domain")
        self.assertEqual(genome.evolution.memory_budget_chars, 6000)
        self.assertEqual(genome.evolution.max_skills, 40)
        self.assertEqual(genome.evolution.min_relevance_score, 0.5)
        self.assertEqual(genome.tags, frozenset({"test-domain", "测试词"}))
        self.assertEqual(genome.metrics, ())

    def test_invalid_genomes_rejected(self) -> None:
        cases = {
            "bad slug": MINIMAL_GENOME.replace('slug = "test-domain"', 'slug = "Bad_Slug"'),
            "missing mission": MINIMAL_GENOME.replace(
                'mission = "这是一个用于测试的领域使命描述"\n', ""
            ),
            "short mission": MINIMAL_GENOME.replace(
                'mission = "这是一个用于测试的领域使命描述"', 'mission = "太短"'
            ),
            "empty vocabulary": MINIMAL_GENOME.replace(
                'vocabulary = ["测试词"]', "vocabulary = []"
            ),
            "missing scope": MINIMAL_GENOME.split("[scope]")[0],
            "bad version": MINIMAL_GENOME.replace("version = 1", "version = 0"),
            "bad policy": MINIMAL_GENOME
            + "\n[evolution]\nmax_skills = 0\n",
            "not toml": "version = [",
        }
        for label, text in cases.items():
            with self.subTest(label=label), self.assertRaises(ConfigError):
                parse_genome(text)

    def test_init_creates_locked_instance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = make_instance(tmp)
            paths = InstancePaths.at(home)
            for required in (
                paths.domain,
                paths.lock,
                paths.key,
                paths.config,
                paths.memory_json,
                paths.memory_md,
                paths.ledger,
                paths.state,
            ):
                self.assertTrue(required.is_file(), f"missing {required}")
            self.assertEqual(os.stat(paths.key).st_mode & 0o777, 0o600)
            self.assertNotIn(str(paths.key.read_text().strip()), paths.lock.read_text())
            lock = json.loads(paths.lock.read_text(encoding="utf-8"))
            self.assertEqual(len(lock["domain_hash"]), 64)
            self.assertEqual(len(lock["signature"]), 64)
            self.assertEqual(lock["genome_version"], 1)

            genome = verify_instance(home)
            self.assertEqual(genome.slug, "ic-materials")
            self.assertGreater(genome.evolution.memory_budget_chars, 0)

            skills = SkillStore(paths.skills_dir, genome)
            self.assertEqual([skill.name for skill in skills.list()], ["domain-brief"])
            brief = skills.get("domain-brief")
            self.assertEqual(brief.origin, "genesis")  # type: ignore[union-attr]

            entries = Ledger(paths.ledger).entries()
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0].record["type"], "genesis")
            self.assertEqual(entries[0].record["payload"]["domain_hash"], lock["domain_hash"])

    def test_second_init_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = make_instance(tmp)
            with self.assertRaises(DomainLockError):
                init_instance(home, EXAMPLE_DOMAIN)

    def test_init_with_missing_domain_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ConfigError):
                init_instance(Path(tmp) / "inst", Path(tmp) / "nope.toml")
            self.assertFalse((Path(tmp) / "inst" / "lock.json").exists())

    def test_init_failure_cleans_up_fresh_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "inst"
            with (
                mock.patch.object(SkillStore, "create", side_effect=RuntimeError("boom")),
                self.assertRaises(RuntimeError),
            ):
                init_instance(home, EXAMPLE_DOMAIN)
            self.assertFalse(home.exists())
            init_instance(home, EXAMPLE_DOMAIN)
            self.assertTrue((home / "lock.json").is_file())

    def test_init_failure_preserves_preexisting_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "inst"
            home.mkdir()
            keep = home / "keep.txt"
            keep.write_text("keep", encoding="utf-8")
            with (
                mock.patch.object(SkillStore, "create", side_effect=RuntimeError("boom")),
                self.assertRaises(RuntimeError),
            ):
                init_instance(home, EXAMPLE_DOMAIN)
            self.assertEqual(keep.read_text(encoding="utf-8"), "keep")
            self.assertFalse((home / "domain.toml").exists())
            self.assertFalse((home / "lock.json").exists())
            init_instance(home, EXAMPLE_DOMAIN)
            self.assertTrue((home / "lock.json").is_file())
            self.assertEqual(keep.read_text(encoding="utf-8"), "keep")

    def test_modified_genome_bytes_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = make_instance(tmp)
            domain = home / "domain.toml"
            domain.write_bytes(domain.read_bytes() + b"\n# edited\n")
            with self.assertRaisesRegex(DomainLockError, "哈希"):
                verify_instance(home)

    def test_modified_lock_hash_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = make_instance(tmp)
            lock_path = home / "lock.json"
            lock = json.loads(lock_path.read_text(encoding="utf-8"))
            lock["domain_hash"] = "0" * 64
            lock_path.write_text(json.dumps(lock), encoding="utf-8")
            with self.assertRaisesRegex(DomainLockError, "哈希"):
                verify_instance(home)

    def test_modified_signature_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = make_instance(tmp)
            lock_path = home / "lock.json"
            lock = json.loads(lock_path.read_text(encoding="utf-8"))
            lock["signature"] = "0" * 64
            lock_path.write_text(json.dumps(lock), encoding="utf-8")
            with self.assertRaisesRegex(DomainLockError, "签名"):
                verify_instance(home)

    def test_missing_key_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = make_instance(tmp)
            (home / ".instance_key").unlink()
            with self.assertRaisesRegex(DomainLockError, "缺失"):
                verify_instance(home)

    def test_uninitialized_home_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(DomainLockError):
            verify_instance(Path(tmp) / "missing")

    def test_deleted_ledger_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = make_instance(tmp)
            (home / "evolution" / "ledger.jsonl").unlink()
            with self.assertRaises(LedgerIntegrityError):
                verify_instance(home)

    def test_tampered_ledger_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = make_instance(tmp)
            ledger_path = home / "evolution" / "ledger.jsonl"
            entry = json.loads(ledger_path.read_text(encoding="utf-8").splitlines()[0])
            entry["record"]["payload"]["domain"] = "evil-domain"
            ledger_path.write_text(json.dumps(entry, ensure_ascii=False) + "\n", encoding="utf-8")
            with self.assertRaisesRegex(LedgerIntegrityError, "hash"):
                verify_instance(home)

    def test_valid_ledger_from_other_domain_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            first = make_instance(tmp)
            second = Path(tmp) / "second"
            other_domain = Path(tmp) / "other.toml"
            other_domain.write_text(
                MINIMAL_GENOME.replace('slug = "test-domain"', 'slug = "other-domain"'),
                encoding="utf-8",
            )
            init_instance(second, other_domain)
            other_ledger = second / "evolution" / "ledger.jsonl"
            (first / "evolution" / "ledger.jsonl").write_bytes(other_ledger.read_bytes())
            with self.assertRaisesRegex(DomainLockError, "创世记录"):
                verify_instance(first)


if __name__ == "__main__":
    unittest.main()
