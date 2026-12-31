"""Tests for portable backups, safe restores and checksum failures."""

from __future__ import annotations

import io
import os
import shutil
import tarfile
import tempfile
import unittest
from pathlib import Path

from tests.helpers import FakeLLM, make_instance, open_runtime
from xiaomai.backup import create_backup, restore_backup
from xiaomai.domain import verify_instance
from xiaomai.errors import BackupError


class BackupTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = make_instance(self.root)
        runtime = open_runtime(self.home, llm=FakeLLM([]))
        try:
            runtime.memory.add(
                kind="fact",
                text="ALD 前驱体选型要看蒸气压与热稳定性",
                tags=["ALD", "前驱体"],
                confidence=0.85,
                source="test",
            )
            runtime.memory.record_hits([runtime.memory.list()[0].id])
        finally:
            runtime.close()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_backup_and_restore_roundtrip(self) -> None:
        archive = self.root / "backups" / "inst.tar.gz"
        info = create_backup(self.home, archive)
        self.assertTrue(archive.is_file())
        self.assertEqual(len(info.archive_sha256), 64)
        self.assertTrue(Path(info.checksum_file).is_file())
        self.assertGreater(info.files, 0)
        self.assertGreater(info.bytes, 0)
        dest = self.root / "restored"
        restored = restore_backup(archive, dest)
        self.assertTrue(restored.checksum_verified)
        self.assertEqual(restored.slug, "ic-materials")
        self.assertEqual(len(restored.domain_hash), 64)
        verify_instance(dest)
        self.assertEqual(os.stat(dest / ".instance_key").st_mode & 0o777, 0o600)
        runtime = open_runtime(dest, llm=FakeLLM([]))
        try:
            self.assertEqual(len(runtime.memory.list()), 1)
            self.assertEqual(runtime.memory.usage_for(runtime.memory.list()[0].id).hits, 1)
        finally:
            runtime.close()

    def test_refuse_output_inside_instance(self) -> None:
        with self.assertRaisesRegex(BackupError, "实例目录内部"):
            create_backup(self.home, self.home / "backup.tar.gz")
        self.assertFalse((self.home / "backup.tar.gz").exists())

    def test_refuse_non_empty_destination(self) -> None:
        archive = self.root / "inst.tar.gz"
        create_backup(self.home, archive)
        dest = self.root / "occupied"
        dest.mkdir()
        (dest / "keep.txt").write_text("keep", encoding="utf-8")
        with self.assertRaisesRegex(BackupError, "非空"):
            restore_backup(archive, dest)
        self.assertEqual((dest / "keep.txt").read_text(encoding="utf-8"), "keep")

    def test_tampered_archive_fails_checksum(self) -> None:
        archive = self.root / "inst.tar.gz"
        create_backup(self.home, archive)
        archive.write_bytes(archive.read_bytes() + b"tamper")
        dest = self.root / "restored"
        with self.assertRaisesRegex(BackupError, "校验失败"):
            restore_backup(archive, dest)
        self.assertFalse(dest.exists())

    def test_restore_without_checksum_sidecar_is_allowed_with_flag(self) -> None:
        archive = self.root / "inst.tar.gz"
        create_backup(self.home, archive)
        clean = self.root / "no-sidecar.tar.gz"
        shutil.copy2(archive, clean)
        info = restore_backup(clean, self.root / "restored-no-sidecar")
        self.assertFalse(info.checksum_verified)
        verify_instance(Path(info.dest))

    def test_unsafe_tar_member_is_rejected(self) -> None:
        bad = self.root / "bad.tar.gz"
        with tarfile.open(bad, "w:gz") as tar:
            payload = b"evil"
            member = tarfile.TarInfo(name="../evil.txt")
            member.size = len(payload)
            tar.addfile(member, io.BytesIO(payload))
        dest = self.root / "restored-bad"
        with self.assertRaisesRegex(BackupError, "不安全"):
            restore_backup(bad, dest)
        self.assertFalse((self.root / "evil.txt").exists())
        self.assertFalse(dest.exists())


if __name__ == "__main__":
    unittest.main()
