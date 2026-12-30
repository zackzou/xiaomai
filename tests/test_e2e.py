"""End-to-end tests: real webhook server + channels + runtime + fake upstream HTTP."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import tempfile
import time
import unittest
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from unittest import mock

from tests.helpers import FakeHttp, json_response, make_instance, rewrite_config
from xiaomai.config import parse_config
from xiaomai.errors import ConfigError
from xiaomai.runtime import Runtime
from xiaomai.server import WebhookServer, build_channels

FEISHU_TOKEN = "e2e-verify-token"
WECHAT_TOKEN = "e2e-wechat-token"
FEISHU_REPLY = "ALD 前驱体选型先看蒸气压、热稳定性与分解温度。"
WECHAT_REPLY = "ALD 前驱体要关注杂质控制与台阶覆盖率。"
EVOLVED_MEMORY = "ALD 前驱体选型要关注蒸气压、热稳定性与分解温度"
EVOLUTION_PROPOSAL = json.dumps(
    {
        "memory": [
            {
                "op": "add",
                "kind": "fact",
                "text": EVOLVED_MEMORY,
                "tags": ["ALD", "前驱体"],
                "confidence": 0.85,
                "reason": "对话中给出的可复用判据",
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
                "reason": "对话中多次用到同一套判据",
            }
        ],
        "notes": "e2e",
    },
    ensure_ascii=False,
)


def feishu_event(
    text: str = "ALD 前驱体怎么选？", event_id: str = "ev_1", message_id: str = "om_1"
) -> dict:
    return {
        "schema": "2.0",
        "header": {
            "event_id": event_id,
            "event_type": "im.message.receive_v1",
            "token": FEISHU_TOKEN,
        },
        "event": {
            "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_1"}},
            "message": {
                "message_id": message_id,
                "chat_id": "oc_1",
                "message_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False),
            },
        },
    }


def wechat_query(timestamp: str | None = None, nonce: str = "n1", **extra: str) -> dict[str, str]:
    timestamp = str(int(time.time())) if timestamp is None else timestamp
    signature = hashlib.sha1(
        "".join(sorted([WECHAT_TOKEN, timestamp, nonce])).encode("utf-8")
    ).hexdigest()
    return {"signature": signature, "timestamp": timestamp, "nonce": nonce, **extra}


def wechat_xml(content: str = "ALD 前驱体怎么选？") -> bytes:
    return (
        "<xml>"
        "<ToUserName><![CDATA[gh_official]]></ToUserName>"
        "<FromUserName><![CDATA[o_user]]></FromUserName>"
        "<CreateTime>1700000000</CreateTime>"
        "<MsgType><![CDATA[text]]></MsgType>"
        f"<Content><![CDATA[{content}]]></Content>"
        "<MsgId>987654321</MsgId>"
        "</xml>"
    ).encode()


class E2ETest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = make_instance(self._tmp.name)
        rewrite_config(
            self.home,
            {
                "port = 8765": "port = 0",
                'base_url = "https://api.openai.com/v1"': 'base_url = "https://llm.test/v1"',
                "[channels.feishu]\nenabled = false": "[channels.feishu]\nenabled = true",
                "[channels.wechat]\nenabled = false": "[channels.wechat]\nenabled = true",
            },
        )
        self._env = mock.patch.dict(
            os.environ,
            {
                "XIAOMAI_LLM_API_KEY": "e2e-dummy-key",
                "FEISHU_APP_ID": "app_e2e",
                "FEISHU_APP_SECRET": "secret_e2e",
                "FEISHU_VERIFICATION_TOKEN": FEISHU_TOKEN,
                "FEISHU_ENCRYPT_KEY": "",
                "WECHAT_TOKEN": WECHAT_TOKEN,
                "WECHAT_APP_ID": "wx_e2e",
                "WECHAT_APP_SECRET": "wx_secret_e2e",
            },
        )
        self._env.start()
        self.llm_systems: list[str] = []

        def handler(call: dict):
            url = call["url"]
            if "tenant_access_token" in url:
                return json_response({"code": 0, "tenant_access_token": "t-e2e", "expire": 7200})
            if "/im/v1/messages" in url:
                return json_response({"code": 0, "data": {}})
            if "/cgi-bin/token" in url:
                return json_response({"access_token": "wx-e2e-token", "expires_in": 7200})
            if "/cgi-bin/message/custom/send" in url:
                return json_response({"errcode": 0, "errmsg": "ok"})
            if url.endswith("/chat/completions"):
                messages = call["json_body"]["messages"]
                system = messages[0]["content"] if messages else ""
                self.llm_systems.append(system)
                if "策展人" in system:
                    return json_response(
                        {"choices": [{"message": {"content": EVOLUTION_PROPOSAL}}]}
                    )
                reply = (
                    WECHAT_REPLY if "- 当前对话渠道：wechat" in system else FEISHU_REPLY
                )
                return json_response({"choices": [{"message": {"content": reply}}]})
            return json_response({"error": f"unexpected url {url}"}, status=404)

        self.http = FakeHttp(handler)
        self.runtime = Runtime.open(self.home, http=self.http)
        self.server = WebhookServer(self.runtime, http=self.http)
        self.host, self.port = self.server.start()
        self.base = f"http://{self.host}:{self.port}"

    def tearDown(self) -> None:
        self.server.close()
        self._env.stop()
        self._tmp.cleanup()

    # -- helpers -------------------------------------------------------------

    def _request(
        self, method: str, path: str, body: bytes | None = None, headers: dict | None = None
    ) -> tuple[int, dict[str, str], bytes]:
        request = urllib.request.Request(
            self.base + path, data=body, headers=headers or {}, method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as exc:
            try:
                content = exc.read()
            finally:
                exc.close()
            return exc.code, dict(exc.headers or {}), content

    def _wait(self, predicate, timeout: float = 8.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return False

    def _post_feishu(self, payload: dict) -> tuple[int, bytes]:
        status, _, body = self._request(
            "POST",
            "/webhooks/feishu",
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        return status, body

    def _post_wechat(self, body: bytes, **extra: str) -> tuple[int, bytes]:
        from urllib.parse import urlencode

        path = "/webhooks/wechat?" + urlencode(wechat_query(**extra))
        status, _, response = self._request(
            "POST", path, body, {"Content-Type": "application/xml"}
        )
        return status, response

    # -- tests ---------------------------------------------------------------

    def test_health_lists_enabled_channels(self) -> None:
        status, _, body = self._request("GET", "/health")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["version"], "0.1.0")
        self.assertEqual(payload["domain"], "ic-materials")
        self.assertEqual(payload["channels"], ["feishu", "wechat"])
        for secret in ("secret_e2e", "wx_secret_e2e", "e2e-dummy-key", "t-e2e"):
            self.assertNotIn(secret, body.decode("utf-8"))

    def test_feishu_webhook_to_reply(self) -> None:
        status, body = self._post_feishu(
            {"type": "url_verification", "challenge": "chal-1", "token": FEISHU_TOKEN}
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"challenge": "chal-1"})

        status, body = self._post_feishu(feishu_event())
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"code": 0})

        def reply_sent() -> bool:
            return any(
                "/open-apis/im/v1/messages/om_1/reply" in call["url"]
                for call in list(self.http.calls)
            )

        self.assertTrue(self._wait(reply_sent), "feishu reply was not sent")
        reply_call = next(
            call
            for call in self.http.calls
            if "/open-apis/im/v1/messages/om_1/reply" in call["url"]
        )
        self.assertEqual(
            json.loads(reply_call["json_body"]["content"]), {"text": FEISHU_REPLY}
        )
        # Token fetch happened once and the LLM saw the domain-locked system prompt.
        token_calls = [c for c in self.http.calls if "tenant_access_token" in c["url"]]
        self.assertEqual(len(token_calls), 1)
        self.assertTrue(any("集成电路材料" in system for system in self.llm_systems))
        self.assertTrue(any("- 当前对话渠道：feishu" in system for system in self.llm_systems))

        records = self.runtime.sessions.records("feishu:oc_1")
        self.assertEqual([item["role"] for item in records], ["user", "assistant"])
        self.assertEqual(records[0]["content"], "ALD 前驱体怎么选？")
        self.assertEqual(records[1]["content"], FEISHU_REPLY)

        # Re-delivery of the same event is deduplicated.
        status, _ = self._post_feishu(feishu_event())
        self.assertEqual(status, 200)
        time.sleep(0.2)
        self.assertEqual(len(self.runtime.sessions.records("feishu:oc_1")), 2)

    def test_wechat_webhook_to_passive_reply(self) -> None:
        from urllib.parse import urlencode

        status, _, body = self._request(
            "GET",
            "/webhooks/wechat?" + urlencode(wechat_query(echostr="echo-1")),
        )
        self.assertEqual(status, 200)
        self.assertEqual(body, b"echo-1")

        status, body = self._post_wechat(wechat_xml())
        self.assertEqual(status, 200)
        root = ET.fromstring(body)
        fields = {child.tag: child.text or "" for child in root}
        self.assertEqual(fields["Content"], WECHAT_REPLY)
        self.assertEqual(fields["ToUserName"], "o_user")
        self.assertEqual(fields["FromUserName"], "gh_official")

        records = self.runtime.sessions.records("wechat:o_user")
        self.assertEqual([item["role"] for item in records], ["user", "assistant"])
        self.assertEqual(records[1]["content"], WECHAT_REPLY)
        self.assertTrue(any("- 当前对话渠道：wechat" in system for system in self.llm_systems))

        # Wrong signature is rejected before touching the runtime.
        status, _ = self._post_wechat(wechat_xml(), signature="0" * 40)
        self.assertEqual(status, 403)
        self.assertEqual(len(self.runtime.sessions.records("wechat:o_user")), 2)

    def test_auto_evolution_after_turns_then_rollback(self) -> None:
        self.server.close()
        rewrite_config(
            self.home,
            {"auto = false": "auto = true", "every_turns = 6": "every_turns = 2"},
        )
        self.runtime = Runtime.open(self.home, http=self.http)
        self.server = WebhookServer(self.runtime, http=self.http)
        self.host, self.port = self.server.start()
        self.base = f"http://{self.host}:{self.port}"

        status, body = self._post_feishu(feishu_event(event_id="ev_auto", message_id="om_auto"))
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"code": 0})

        def auto_done() -> bool:
            return (
                len(self.runtime.memory.list()) == 1
                and self.runtime.skills.get("ald-precursor-checklist") is not None
            )

        self.assertTrue(self._wait(auto_done, timeout=10.0), "auto evolution did not finish")
        self.runtime.wait_for_evolution(timeout=5.0)
        entries = self.runtime.memory.list()
        self.assertEqual(entries[0].text, EVOLVED_MEMORY)
        self.assertEqual(entries[0].source, "evolution")
        self.assertEqual(self.runtime.evolution.pending("feishu:oc_1"), 0)
        snapshots = list((self.home / "evolution" / "snapshots").glob("*.json"))
        self.assertEqual(len(snapshots), 1)

        # The evolved memory and skill are now part of the next turn's prompt.
        before = len(self.llm_systems)
        status, _ = self._post_feishu(feishu_event(event_id="ev_auto2", message_id="om_auto2"))
        self.assertEqual(status, 200)
        self.assertTrue(self._wait(lambda: len(self.llm_systems) > before))
        system = self.llm_systems[before]
        self.assertIn(EVOLVED_MEMORY, system)
        self.assertIn("ald-precursor-checklist", system)
        # Wait for the second turn's auto-evolution to finish; it should reject the
        # duplicate memory and existing skill without creating a new snapshot.
        self.runtime.wait_for_evolution(timeout=5.0)
        self.assertEqual(len(self.runtime.memory.list()), 1)
        snapshots = list((self.home / "evolution" / "snapshots").glob("*.json"))
        self.assertEqual(len(snapshots), 1)

        report = self.runtime.rollback(snapshots[0].stem)
        self.assertEqual(report.status, "ok")
        self.assertEqual(self.runtime.memory.list(), [])
        self.assertEqual(
            [skill.name for skill in self.runtime.skills.list()], ["domain-brief"]
        )

    def test_server_shutdown_closes_port(self) -> None:
        self.server.close()
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.settimeout(1)
        try:
            self.assertNotEqual(probe.connect_ex((self.host, self.port)), 0)
        finally:
            probe.close()


class BuildChannelsTest(unittest.TestCase):
    def test_default_config_has_no_channels(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(build_channels(parse_config("")), {})

    def test_enabled_channel_without_env_fails(self) -> None:
        config = parse_config("[channels.feishu]\nenabled = true\n")
        with mock.patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(
            ConfigError, "FEISHU_APP_ID"
        ):
            build_channels(config)
        config = parse_config("[channels.wechat]\nenabled = true\n")
        with mock.patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(
            ConfigError, "WECHAT_TOKEN"
        ):
            build_channels(config)


if __name__ == "__main__":
    unittest.main()
