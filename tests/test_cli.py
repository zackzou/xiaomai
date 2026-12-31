"""Tests for the CLI entry point."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import EXAMPLE_DOMAIN, FakeLLM, open_runtime
from xiaomai.cli import main
from xiaomai.llm import LLMResponse


def run_cli(*argv: str) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = main(list(argv))
    return code, stdout.getvalue(), stderr.getvalue()


class CliTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = str(Path(self._tmp.name) / "inst")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _init(self) -> None:
        code, out, _ = run_cli("--home", self.home, "init", "--domain", str(EXAMPLE_DOMAIN))
        self.assertEqual(code, 0, out)

    def test_version(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), self.assertRaises(SystemExit) as ctx:
            main(["--version"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("xiaomai 0.1.0", stdout.getvalue())

    def test_init_verify_status_flow(self) -> None:
        self._init()
        code, out, _ = run_cli("--home", self.home, "verify")
        self.assertEqual(code, 0)
        self.assertIn("校验通过", out)
        self.assertIn("ic-materials", out)
        self.assertIn("账本 1 条", out)

        code, out, _ = run_cli("--home", self.home, "status")
        self.assertEqual(code, 0)
        self.assertIn("领域：集成电路材料（ic-materials）", out)
        self.assertIn("记忆：0 条", out)
        self.assertIn("技能：1/40（domain-brief）", out)
        self.assertIn("账本：1 条", out)
        self.assertIn("模型：gpt-4o-mini", out)
        self.assertIn("自动进化：关闭", out)
        self.assertIn("渠道：未启用", out)

    def test_init_twice_fails_cleanly(self) -> None:
        self._init()
        code, _, err = run_cli("--home", self.home, "init", "--domain", str(EXAMPLE_DOMAIN))
        self.assertEqual(code, 1)
        self.assertIn("错误：", err)
        self.assertIn("已初始化", err)

    def test_status_on_uninitialized_home_fails(self) -> None:
        code, _, err = run_cli("--home", self.home, "status")
        self.assertEqual(code, 1)
        self.assertIn("错误：", err)

    def test_verify_fails_after_tamper(self) -> None:
        self._init()
        domain = Path(self.home) / "domain.toml"
        domain.write_text(domain.read_text(encoding="utf-8") + "\n# tamper\n", encoding="utf-8")
        code, _, err = run_cli("--home", self.home, "verify")
        self.assertEqual(code, 1)
        self.assertIn("领域", err)

    def test_evolve_with_nothing_pending(self) -> None:
        self._init()
        code, out, _ = run_cli("--home", self.home, "evolve")
        self.assertEqual(code, 0)
        self.assertIn("没有待处理的对话消息", out)

    def test_chat_prints_reply(self) -> None:
        self._init()
        runtime = open_runtime(self.home, llm=FakeLLM([LLMResponse(content="ALD 看蒸气压。")]))
        try:
            with mock.patch("xiaomai.cli.Runtime.open", return_value=runtime):
                code, out, _ = run_cli(
                    "--home", self.home, "chat", "ALD", "前驱体", "怎么选？"
                )
            self.assertEqual(code, 0)
            self.assertEqual(out.strip(), "ALD 看蒸气压。")
            records = runtime.sessions.records("cli:local")
            self.assertEqual(records[0]["content"], "ALD 前驱体 怎么选？")
        finally:
            runtime.close()

    def test_evolve_dry_run_apply_and_rollback(self) -> None:
        self._init()
        proposal = json.dumps(
            {
                "memory": [
                    {
                        "op": "add",
                        "kind": "fact",
                        "text": "ALD 前驱体选型要关注蒸气压与热稳定性",
                        "tags": ["ALD", "前驱体"],
                        "confidence": 0.85,
                    }
                ],
                "skills": [],
            },
            ensure_ascii=False,
        )
        runtime = open_runtime(
            self.home,
            llm=FakeLLM(
                [
                    LLMResponse(content="回答"),
                    LLMResponse(content=proposal),
                    LLMResponse(content=proposal),
                ]
            ),
        )
        try:
            runtime.chat("ALD 前驱体怎么选？", session_id="feishu:cli-cli")
            with mock.patch("xiaomai.cli.Runtime.open", return_value=runtime):
                code, out, _ = run_cli("--home", self.home, "evolve", "--dry-run")
                self.assertEqual(code, 0)
                self.assertIn("dry-run", out)
                self.assertIn("接受 1 条", out)
                self.assertEqual(runtime.evolution.pending("feishu:cli-cli"), 2)

                code, out, _ = run_cli("--home", self.home, "evolve")
                self.assertEqual(code, 0)
                self.assertIn("接受 1 条", out)
                self.assertIn("快照：", out)
                self.assertEqual(len(runtime.memory.list()), 1)

                snapshots = list((Path(self.home) / "evolution" / "snapshots").glob("*.json"))
                self.assertEqual(len(snapshots), 1)
                code, out, _ = run_cli(
                    "--home", self.home, "evolve", "--rollback", snapshots[0].stem
                )
                self.assertEqual(code, 0)
                self.assertIn("已回滚", out)
                self.assertEqual(runtime.memory.list(), [])
        finally:
            runtime.close()

    def test_prune_command_keeps_requested_count(self) -> None:
        self._init()
        runtime = open_runtime(self.home, llm=FakeLLM([]))
        try:
            for _ in range(3):
                runtime.evolution.create_snapshot()
            with mock.patch("xiaomai.cli.Runtime.open", return_value=runtime):
                code, out, _ = run_cli("--home", self.home, "prune", "--keep", "1")
            self.assertEqual(code, 0)
            self.assertIn("删除 2 份，保留 1 份", out)
            snapshots = list((Path(self.home) / "evolution" / "snapshots").glob("*.json"))
            self.assertEqual(len(snapshots), 1)
            with mock.patch("xiaomai.cli.Runtime.open", return_value=runtime):
                code, _, err = run_cli("--home", self.home, "prune", "--keep", "0")
            self.assertEqual(code, 1)
            self.assertIn("快照保留数量", err)
        finally:
            runtime.close()

    def test_capacity_and_eval_commands(self) -> None:
        self._init()
        eval_path = Path(self._tmp.name) / "eval.jsonl"
        eval_path.write_text(
            json.dumps(
                {
                    "id": "charter",
                    "question": "领域宪章与工作原则",
                    "expected_skill": "domain-brief",
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        report_path = Path(self._tmp.name) / "report.json"
        code, out, err = run_cli(
            "--home", self.home, "eval", "--set", str(eval_path), "--output", str(report_path)
        )
        self.assertEqual(code, 0, err)
        self.assertIn("技能命中率：1.000", out)
        self.assertIn("总体通过率：1.000", out)
        self.assertIn("报告已保存", out)
        self.assertTrue(report_path.is_file())

        code, out, err = run_cli(
            "--home",
            self.home,
            "eval",
            "--set",
            str(eval_path),
            "--baseline",
            str(report_path),
            "--no-save",
        )
        self.assertEqual(code, 0, err)
        self.assertIn("基线 1.000", out)

        code, out, _ = run_cli("--home", self.home, "capacity")
        self.assertEqual(code, 0)
        self.assertIn("容量报告", out)
        self.assertIn("压力：正常", out)
        self.assertIn("低价值候选：无", out)
        code, out, _ = run_cli("--home", self.home, "capacity", "--json")
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertIn("memory", payload)
        self.assertIn("skills", payload)

    def test_backup_and_restore_commands(self) -> None:
        self._init()
        archive = Path(self._tmp.name) / "backup.tar.gz"
        code, out, err = run_cli(
            "--home", self.home, "backup", "--output", str(archive)
        )
        self.assertEqual(code, 0, err)
        self.assertIn("备份完成", out)
        self.assertTrue(archive.is_file())
        self.assertTrue(Path(str(archive) + ".sha256").is_file())

        restored = str(Path(self._tmp.name) / "restored")
        code, out, err = run_cli(
            "--home", restored, "restore", "--from", str(archive)
        )
        self.assertEqual(code, 0, err)
        self.assertIn("恢复完成", out)
        self.assertIn("ic-materials", out)
        self.assertTrue((Path(restored) / "lock.json").is_file())

    def test_evolve_reports_rejections(self) -> None:
        self._init()
        proposal = json.dumps(
            {
                "memory": [
                    {
                        "op": "add",
                        "kind": "fact",
                        "text": "今天天气不错适合出去散步",
                        "tags": ["闲聊"],
                        "confidence": 0.8,
                    }
                ],
                "skills": [],
            },
            ensure_ascii=False,
        )
        runtime = open_runtime(
            self.home,
            llm=FakeLLM([LLMResponse(content="回答"), LLMResponse(content=proposal)]),
        )
        try:
            runtime.chat("随便聊聊", session_id="cli:bad")
            with mock.patch("xiaomai.cli.Runtime.open", return_value=runtime):
                code, out, _ = run_cli("--home", self.home, "evolve")
            self.assertEqual(code, 0)
            self.assertIn("接受 0 条，拒绝 1 条", out)
            self.assertIn("领域相关性", out)
            self.assertEqual(runtime.memory.list(), [])
        finally:
            runtime.close()


if __name__ == "__main__":
    unittest.main()
