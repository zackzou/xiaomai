"""Tests for the agent loop, tools and session persistence."""

from __future__ import annotations

import json
import tempfile
import unittest

from tests.helpers import FakeLLM, make_instance, open_runtime, tool_call
from xiaomai.errors import LLMError, ValidationError
from xiaomai.ledger import Ledger
from xiaomai.llm import LLMResponse, ToolCall
from xiaomai.paths import InstancePaths


class AgentTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = make_instance(self._tmp.name)
        self.paths = InstancePaths.at(self.home)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_plain_reply_persists_history_and_builds_prompt(self) -> None:
        fake = FakeLLM(
            [
                LLMResponse(content="ALD 前驱体先看蒸气压与热稳定性。"),
                LLMResponse(content="第二句"),
            ]
        )
        runtime = open_runtime(self.home, llm=fake)
        try:
            reply = runtime.chat("ALD 前驱体怎么选？", session_id="cli:test")
            self.assertEqual(reply, "ALD 前驱体先看蒸气压与热稳定性。")
            records = runtime.sessions.records("cli:test")
            self.assertEqual([item["role"] for item in records], ["user", "assistant"])
            self.assertEqual(records[0]["content"], "ALD 前驱体怎么选？")

            first_call = fake.calls[0]
            system = first_call["messages"][0]
            self.assertEqual(system["role"], "system")
            self.assertIn("集成电路材料", system["content"])
            self.assertIn("领域锁定规则（最高优先级）", system["content"])
            self.assertIn("domain-brief", system["content"])
            self.assertIn("当前对话渠道：cli", system["content"])
            self.assertEqual(
                first_call["messages"][1], {"role": "user", "content": "ALD 前驱体怎么选？"}
            )
            tool_names = {tool["function"]["name"] for tool in first_call["tools"]}
            self.assertEqual(tool_names, {"recall", "skill_view", "remember"})
            self.assertNotIn("domain.toml", json.dumps(first_call["tools"], ensure_ascii=False))

            runtime.chat("我要注意哪些参数？", session_id="cli:test")
            second_messages = fake.calls[1]["messages"]
            self.assertEqual(
                [item["role"] for item in second_messages], ["system", "user", "assistant", "user"]
            )
            self.assertEqual(second_messages[2]["content"], "ALD 前驱体先看蒸气压与热稳定性。")
            self.assertEqual(len(runtime.sessions.records("cli:test")), 4)
        finally:
            runtime.close()

    def test_empty_message_rejected(self) -> None:
        runtime = open_runtime(self.home, llm=FakeLLM([]))
        try:
            for text in ("", "   ", "\n"):
                with self.assertRaises(ValidationError):
                    runtime.chat(text)
            self.assertEqual(runtime.sessions.list_ids(), [])
        finally:
            runtime.close()

    def test_recall_tool_reads_memory(self) -> None:
        runtime = open_runtime(
            self.home,
            llm=FakeLLM(
                [
                    tool_call("recall", {"query": "ALD 前驱体", "limit": 3}),
                    LLMResponse(content="根据记忆：蒸气压很关键。"),
                ]
            ),
        )
        try:
            runtime.memory.add(
                kind="fact",
                text="ALD 前驱体需要关注蒸气压与热稳定性",
                tags=["ALD", "前驱体"],
                confidence=0.8,
                source="test",
            )
            fake = runtime.llm
            reply = runtime.chat("ALD 前驱体要注意什么？", session_id="cli:recall")
            self.assertEqual(reply, "根据记忆：蒸气压很关键。")
            tool_message = fake.calls[1]["messages"][-1]  # type: ignore[attr-defined]
            self.assertEqual(tool_message["role"], "tool")
            self.assertEqual(tool_message["tool_call_id"], "call_1")
            payload = json.loads(tool_message["content"])
            self.assertEqual(len(payload["matches"]), 1)
            self.assertIn("蒸气压", payload["matches"][0]["text"])
            entry_id = payload["matches"][0]["id"]
            self.assertEqual(runtime.memory.usage_for(entry_id).hits, 1)
            # Tool chatter is not persisted; only the final exchange is.
            self.assertEqual(len(runtime.sessions.records("cli:recall")), 2)
        finally:
            runtime.close()

    def test_skill_view_tool(self) -> None:
        fake = FakeLLM(
            [
                tool_call("skill_view", {"name": "domain-brief"}),
                tool_call("skill_view", {"name": "missing-skill"}, call_id="call_2"),
                LLMResponse(content="完成"),
            ]
        )
        runtime = open_runtime(self.home, llm=fake)
        try:
            runtime.chat("领域宪章说什么？")
            third_messages = fake.calls[2]["messages"]
            tool_messages = [item for item in third_messages if item["role"] == "tool"]
            self.assertEqual(len(tool_messages), 2)
            self.assertIn("领域工作准则", tool_messages[0]["content"])
            self.assertIn("技能不存在", json.loads(tool_messages[1]["content"])["error"])
            self.assertEqual(runtime.skills.usage_for("domain-brief").hits, 1)
        finally:
            runtime.close()

    def test_remember_tool_stores_valid_memory(self) -> None:
        fake = FakeLLM(
            [
                tool_call(
                    "remember",
                    {
                        "text": "ALD 前驱体需要关注蒸气压与热稳定性",
                        "kind": "fact",
                        "tags": ["ALD", "前驱体"],
                        "confidence": 0.8,
                    },
                ),
                LLMResponse(content="已记住。"),
            ]
        )
        runtime = open_runtime(self.home, llm=fake)
        try:
            reply = runtime.chat("记住：ALD 前驱体需要关注蒸气压与热稳定性", session_id="cli:mem")
            self.assertEqual(reply, "已记住。")
            entries = runtime.memory.list()
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0].source, "agent")
            self.assertEqual(entries[0].tags, ["ald", "前驱体"])
            tool_message = fake.calls[1]["messages"][-1]
            tool_payload = json.loads(tool_message["content"])
            snapshot_id = tool_payload["snapshot"]
            self.assertEqual(tool_payload["stored"], entries[0].id)
            self.assertIsInstance(snapshot_id, str)
            self.assertTrue((self.paths.snapshots_dir / f"{snapshot_id}.json").is_file())
            records = [entry.record for entry in Ledger(self.paths.ledger).entries()]
            self.assertEqual(records[-1]["type"], "memory.agent_add")
            self.assertEqual(records[-1]["status"], "accepted")
            self.assertEqual(records[-1]["session_id"], "cli:mem")
            self.assertEqual(records[-1]["payload"]["id"], entries[0].id)
            self.assertEqual(records[-1]["payload"]["snapshot"], snapshot_id)
            # The stored memory appears in the next system prompt.
            fake._responses = [LLMResponse(content="好的")]  # noqa: SLF001
            runtime.chat("我刚才让你记什么？", session_id="cli:mem")
            system = fake.calls[-1]["messages"][0]["content"]
            self.assertIn("ALD 前驱体需要关注蒸气压与热稳定性", system)
            # Each remember write has its own snapshot, so it can be rolled back alone.
            report = runtime.rollback(snapshot_id)
            self.assertEqual(report.status, "ok")
            self.assertEqual(runtime.memory.list(), [])
            self.assertEqual(runtime.skills.list()[0].name, "domain-brief")
        finally:
            runtime.close()

    def test_remember_tool_rejects_off_domain_and_secrets(self) -> None:
        secret = "sk-" + "abcdefghijklmnopqrstuvwx"
        fake = FakeLLM(
            [
                tool_call(
                    "remember",
                    {"text": "今天天气不错适合出去散步", "kind": "fact", "tags": ["闲聊"]},
                    call_id="call_1",
                ),
                tool_call(
                    "remember",
                    {"text": f"ALD 前驱体配置密钥 {secret}", "kind": "fact", "tags": ["ALD"]},
                    call_id="call_2",
                ),
                LLMResponse(content="这些不能记住。"),
            ]
        )
        runtime = open_runtime(self.home, llm=fake)
        try:
            reply = runtime.chat("试着记住一些内容")
            self.assertEqual(reply, "这些不能记住。")
            self.assertEqual(runtime.memory.list(), [])
            messages = fake.calls[2]["messages"]
            tool_messages = [item for item in messages if item["role"] == "tool"]
            self.assertEqual(len(tool_messages), 2)
            first_error = json.loads(tool_messages[0]["content"])["error"]
            second_error = json.loads(tool_messages[1]["content"])["error"]
            self.assertIn("领域相关性", first_error)
            self.assertIn("密钥", second_error)
            self.assertNotIn(secret, second_error)
            records = [entry.record for entry in Ledger(self.paths.ledger).entries()]
            self.assertEqual(
                [(item["type"], item["status"]) for item in records[1:]],
                [("memory.agent_add", "rejected"), ("memory.agent_add", "rejected")],
            )
            self.assertNotIn(secret, self.paths.ledger.read_text(encoding="utf-8"))
        finally:
            runtime.close()

    def test_unknown_tool_and_bad_arguments_become_errors(self) -> None:
        fake = FakeLLM(
            [
                tool_call("delete_domain", {}, call_id="call_1"),
                LLMResponse(
                    content="",
                    tool_calls=(
                        ToolCall(id="call_2", name="recall", arguments="{not json"),
                    ),
                ),
                tool_call("recall", {"query": ""}, call_id="call_3"),
                LLMResponse(content="好了"),
            ]
        )
        runtime = open_runtime(self.home, llm=fake)
        try:
            reply = runtime.chat("测试错误处理")
            self.assertEqual(reply, "好了")
            tool_messages = [item for item in fake.calls[3]["messages"] if item["role"] == "tool"]
            self.assertIn("未知工具", json.loads(tool_messages[0]["content"])["error"])
            self.assertIn("不是合法 JSON", json.loads(tool_messages[1]["content"])["error"])
            self.assertIn("缺少 query", json.loads(tool_messages[2]["content"])["error"])
        finally:
            runtime.close()

    def test_tool_round_limit_forces_text_answer(self) -> None:
        fake = FakeLLM(
            [
                tool_call("recall", {"query": "ALD"}, call_id="c1"),
                tool_call("recall", {"query": "ALD"}, call_id="c2"),
                tool_call("recall", {"query": "ALD"}, call_id="c3"),
                tool_call("recall", {"query": "ALD"}, call_id="c4"),
                LLMResponse(content="最终回答"),
            ]
        )
        runtime = open_runtime(self.home, llm=fake)
        try:
            reply = runtime.chat("一直调用工具")
            self.assertEqual(reply, "最终回答")
            self.assertEqual(len(fake.calls), 5)
            self.assertIsNone(fake.calls[4]["tools"])
            self.assertEqual(len(runtime.sessions.records("cli:local")), 2)
        finally:
            runtime.close()

    def test_llm_error_propagates_and_history_untouched(self) -> None:
        def boom(_messages: object, _tools: object) -> LLMResponse:
            raise LLMError("upstream 500")

        runtime = open_runtime(self.home, llm=FakeLLM([boom]))
        try:
            with self.assertRaisesRegex(LLMError, "upstream 500"):
                runtime.chat("ALD 前驱体")
            self.assertEqual(runtime.sessions.records("cli:local"), [])
        finally:
            runtime.close()

    def test_history_is_windowed(self) -> None:
        from tests.helpers import rewrite_config

        rewrite_config(self.home, {"history_messages = 20": "history_messages = 2"})
        fake = FakeLLM([LLMResponse(content=f"回答{i}") for i in range(3)])
        runtime = open_runtime(self.home, llm=fake)
        try:
            runtime.chat("第一问")
            runtime.chat("第二问")
            runtime.chat("第三问")
            self.assertEqual(
                [item["role"] for item in fake.calls[2]["messages"]],
                ["system", "user", "assistant", "user"],
            )
            self.assertEqual(fake.calls[2]["messages"][1]["content"], "第二问")
            self.assertEqual(fake.calls[2]["messages"][-1]["content"], "第三问")
        finally:
            runtime.close()

    def test_empty_llm_content_gets_placeholder(self) -> None:
        runtime = open_runtime(self.home, llm=FakeLLM([LLMResponse(content="   ")]))
        try:
            self.assertEqual(runtime.chat("你好"), "（模型未返回内容）")
        finally:
            runtime.close()

    def test_state_stores_share_one_lock(self) -> None:
        runtime = open_runtime(self.home, llm=FakeLLM([]))
        try:
            lock = runtime.memory._lock  # noqa: SLF001
            self.assertIs(runtime.skills._lock, lock)  # noqa: SLF001
            self.assertIs(runtime.sessions._lock, lock)  # noqa: SLF001
            self.assertIs(runtime.evolution._lock, lock)  # noqa: SLF001
        finally:
            runtime.close()


if __name__ == "__main__":
    unittest.main()
