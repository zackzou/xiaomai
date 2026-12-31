"""Direct tests for shared utility helpers."""

from __future__ import annotations

import os
import re
import tempfile
import unittest
from pathlib import Path

from xiaomai.util import (
    atomic_write_bytes,
    atomic_write_text,
    canonical_json,
    normalize_space,
    normalize_tags,
    sha256_hex,
    tokenize,
    truncate_chars,
    truncate_utf8,
    utc_now,
    utc_now_compact,
)


class UtilTest(unittest.TestCase):
    def test_utc_timestamps(self) -> None:
        self.assertRegex(utc_now(), r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertRegex(utc_now_compact(), r"^\d{8}T\d{6}Z$")

    def test_sha256_and_canonical_json(self) -> None:
        self.assertEqual(
            sha256_hex(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
        )
        self.assertEqual(canonical_json({"b": 1, "a": "中"}), '{"a":"中","b":1}')

    def test_atomic_write_text_and_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "secret.txt"
            atomic_write_text(path, "第一版", mode=0o600)
            self.assertEqual(path.read_text(encoding="utf-8"), "第一版")
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            atomic_write_text(path, "第二版")
            self.assertEqual(path.read_text(encoding="utf-8"), "第二版")
            raw = Path(tmp) / "bytes.bin"
            atomic_write_bytes(raw, b"\x00\x01")
            self.assertEqual(raw.read_bytes(), b"\x00\x01")

    def test_normalize_space_and_tags(self) -> None:
        self.assertEqual(normalize_space("  ALD\t前驱体\n 选型 "), "ald 前驱体 选型")
        self.assertEqual(
            normalize_tags([" ALD ", "ald", "", "前驱体", "ALD", 42]),
            ["ald", "前驱体", "42"],
        )

    def test_tokenize(self) -> None:
        self.assertEqual(tokenize("ALD 前驱体 ALD"), ["ald", "前驱", "驱体"])
        self.assertEqual(tokenize("膜"), ["膜"])
        self.assertEqual(tokenize("a b c"), [])
        self.assertEqual(tokenize("   "), [])

    def test_truncate_chars(self) -> None:
        self.assertEqual(truncate_chars("短文本", 10), "短文本")
        self.assertEqual(truncate_chars("abcdef", 4), "abc…")
        self.assertEqual(truncate_chars("abcdef", 1), "a")

    def test_truncate_utf8(self) -> None:
        self.assertEqual(truncate_utf8("你好", 100), "你好")
        cut = truncate_utf8("你好世界", 7)
        self.assertEqual(cut, "你…")
        self.assertLessEqual(len(cut.encode("utf-8")), 7)
        self.assertEqual(truncate_utf8("你好", 3), "…")
        self.assertTrue(re.match(r"^[\u4e00-\u9fff]+…$", cut))


if __name__ == "__main__":
    unittest.main()
