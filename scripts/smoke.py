#!/usr/bin/env python3
"""Offline smoke test for xiaomai.

Exercises the real code paths without network access or API keys:
init -> verify -> domain tamper detection -> chat (scripted LLM) -> evolve
(dry-run + apply) -> rollback -> webhook /health -> ledger verification.
"""

from __future__ import annotations

import json
import sys
import tempfile
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xiaomai import __version__  # noqa: E402
from xiaomai.backup import create_backup, restore_backup  # noqa: E402
from xiaomai.domain import init_instance, verify_instance  # noqa: E402
from xiaomai.errors import DomainLockError  # noqa: E402
from xiaomai.evaluation import (  # noqa: E402
    evaluate_runtime,
    load_eval_set,
    save_eval_report,
)
from xiaomai.ledger import Ledger  # noqa: E402
from xiaomai.llm import LLMResponse  # noqa: E402
from xiaomai.paths import InstancePaths  # noqa: E402
from xiaomai.runtime import Runtime  # noqa: E402
from xiaomai.server import WebhookServer  # noqa: E402

EXAMPLE = ROOT / "examples" / "domains" / "ic-materials" / "domain.toml"

PROPOSAL = json.dumps(
    {
        "memory": [
            {
                "op": "add",
                "kind": "fact",
                "text": "ALD 前驱体选型要关注蒸气压、热稳定性与分解温度",
                "tags": ["ALD", "前驱体"],
                "confidence": 0.85,
                "reason": "smoke",
            }
        ],
        "skills": [
            {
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
                "reason": "smoke",
            }
        ],
        "notes": "smoke",
    },
    ensure_ascii=False,
)


class ScriptedLLM:
    """Small queue-backed LLM stand-in for the smoke run."""

    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)
        self.calls = 0

    def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        json_mode: bool = False,
    ) -> LLMResponse:
        self.calls += 1
        if not self._responses:
            raise RuntimeError("smoke LLM ran out of scripted responses")
        return self._responses.pop(0)


def check(condition: bool, label: str) -> None:
    if not condition:
        raise AssertionError(f"smoke check failed: {label}")
    print(f"ok  {label}")


def expect_raises(exc_type: type[BaseException], label: str, func: Any, *args: Any) -> None:
    try:
        func(*args)
    except exc_type:
        print(f"ok  {label}")
        return
    raise AssertionError(f"smoke check failed (no {exc_type.__name__}): {label}")


def main() -> int:
    print(f"xiaomai smoke (v{__version__})")
    with tempfile.TemporaryDirectory(prefix="xiaomai-smoke-") as tmp:
        home = Path(tmp) / "instance"
        info = init_instance(home, EXAMPLE)
        check(info["slug"] == "ic-materials", "init locks the example domain")
        paths = InstancePaths.at(home)
        genome = verify_instance(home)
        check(genome.name == "集成电路材料", "verify reads the locked genome")
        expect_raises(DomainLockError, "second init is refused", init_instance, home, EXAMPLE)

        original = paths.domain.read_bytes()
        paths.domain.write_bytes(original + b"\n# tamper\n")
        expect_raises(DomainLockError, "modified domain.toml is detected", verify_instance, home)
        paths.domain.write_bytes(original)
        verify_instance(home)
        print("ok  restored domain verifies again")

        llm = ScriptedLLM(
            [
                LLMResponse(content="ALD 前驱体选型先看蒸气压与热稳定性。"),
                LLMResponse(content=PROPOSAL),
                LLMResponse(content=PROPOSAL),
            ]
        )
        runtime = Runtime.open(home, llm=llm)
        reply = runtime.chat("ALD 前驱体怎么选？", session_id="smoke:local")
        check("蒸气压" in reply, "chat returns the scripted reply")
        check(
            runtime.evolution.pending("smoke:local") == 2,
            "session transcript is pending evolution",
        )

        dry = runtime.evolve(dry_run=True)
        check(dry.status == "ok" and len(dry.accepted) == 2, "evolve dry-run validates proposals")
        check(runtime.memory.list() == [], "dry-run writes nothing")
        check(runtime.evolution.pending("smoke:local") == 2, "dry-run keeps the watermark")

        report = runtime.evolve()
        check(report.status == "ok" and len(report.accepted) == 2, "evolve applies proposals")
        check(len(runtime.memory.list()) == 1, "memory entry stored")
        check(runtime.skills.get("ald-precursor-checklist") is not None, "skill created")
        check(report.snapshot is not None, "snapshot created for rollback")
        check(runtime.evolution.pending("smoke:local") == 0, "watermark advanced")
        check(len(Ledger(paths.ledger).entries()) > 2, "ledger records evolution")

        server = WebhookServer(runtime)
        host, port = server.start()
        try:
            with urllib.request.urlopen(f"http://{host}:{port}/health", timeout=5) as response:
                health = json.loads(response.read())
            check(health["status"] == "ok", "webhook server answers /health")
            check(health["domain"] == "ic-materials", "health reports the locked domain")
            with urllib.request.urlopen(f"http://{host}:{port}/metrics", timeout=5) as response:
                metrics = response.read().decode("utf-8")
            check("xiaomai_up 1" in metrics, "metrics endpoint answers")
            check("xiaomai_memory_entries 1" in metrics, "metrics exports memory count")
        finally:
            server.close()
        print("ok  server stopped and runtime closed")

        eval_path = Path(tmp) / "eval.jsonl"
        eval_path.write_text(
            json.dumps(
                {
                    "id": "smoke-recall",
                    "question": "ALD 前驱体选型",
                    "expected_memory_terms": ["蒸气压"],
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        eval_report = evaluate_runtime(runtime, load_eval_set(eval_path), set_path=eval_path)
        check(
            eval_report["metrics"]["memory_pass_rate"] == 1.0,
            "eval harness measures memory recall",
        )
        saved_eval = save_eval_report(runtime.paths, eval_report)
        check(saved_eval.is_file(), "eval report is saved")

        archive = Path(tmp) / "smoke-backup.tar.gz"
        backup_info = create_backup(home, archive)
        check(
            archive.is_file() and len(backup_info.archive_sha256) == 64,
            "backup archive and checksum are created",
        )
        restored_home = Path(tmp) / "restored"
        restore_info = restore_backup(archive, restored_home)
        check(restore_info.checksum_verified, "backup checksum is verified on restore")
        verify_instance(restored_home)
        restored_runtime = Runtime.open(restored_home, llm=ScriptedLLM([]))
        try:
            check(
                len(restored_runtime.memory.list()) == 1,
                "restored instance keeps memory and verifies",
            )
        finally:
            restored_runtime.close()

        runtime2 = Runtime.open(
            home, llm=ScriptedLLM([LLMResponse(content="unused")])
        )
        try:
            rollback = runtime2.rollback(str(report.snapshot))
            check(rollback.status == "ok", "rollback succeeds")
            check(runtime2.memory.list() == [], "rollback removes the evolved memory")
            check(
                runtime2.skills.get("ald-precursor-checklist") is None,
                "rollback removes the skill",
            )
        finally:
            runtime2.close()

        verify_instance(home)
        print("ok  domain lock and ledger chain remain valid")

    print("smoke OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
