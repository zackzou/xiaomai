"""Tests for the standard-library webhook server and routing."""

from __future__ import annotations

import http.client
import json
import socket
import tempfile
import unittest
import urllib.error
import urllib.request

from tests.helpers import FakeLLM, make_instance, open_runtime, rewrite_config
from xiaomai.channels.base import InboundMessage, WebhookChannel, WebhookResponse
from xiaomai.llm import LLMResponse
from xiaomai.server import MAX_BODY_BYTES, WebhookServer


class EchoChannel(WebhookChannel):
    name = "echo"

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[dict] = []
        self.sent: list[tuple[InboundMessage, str]] = []

    def handle_http(self, method, headers, body, query=None):
        self.calls.append(
            {
                "method": method,
                "headers": {str(k).lower(): v for k, v in headers.items()},
                "body": body,
                "query": dict(query or {}),
            }
        )
        return WebhookResponse.json(
            {"echo": body.decode("utf-8", "replace"), "method": method, "query": dict(query or {})}
        )

    def send(self, inbound: InboundMessage, text: str) -> None:
        self.sent.append((inbound, text))


class FailingChannel(WebhookChannel):
    name = "fail"

    def handle_http(self, method, headers, body, query=None):
        raise RuntimeError("boom")

    def send(self, inbound: InboundMessage, text: str) -> None:
        return None


class ServerTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = make_instance(self._tmp.name)
        rewrite_config(self.home, {"port = 8765": "port = 0"})
        self.fake_llm = FakeLLM([LLMResponse(content="ALD 前驱体看蒸气压。")])
        self.runtime = open_runtime(self.home, llm=self.fake_llm)
        self.echo = EchoChannel()
        self.fail_channel = FailingChannel()
        self.server = WebhookServer(
            self.runtime,
            {"/webhooks/echo": self.echo, "/webhooks/fail": self.fail_channel},
        )
        self.host, self.port = self.server.start()
        self.base = f"http://{self.host}:{self.port}"

    def tearDown(self) -> None:
        self.server.close()
        self._tmp.cleanup()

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
            return exc.code, dict(exc.headers), exc.read()

    def test_health(self) -> None:
        status, headers, body = self._request("GET", "/health")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["domain"], "ic-materials")
        self.assertEqual(payload["channels"], ["echo", "fail"])
        self.assertNotIn("app_secret", body.decode("utf-8"))
        self.assertIn("application/json", headers.get("Content-Type", ""))
        self.assertEqual(self._request("POST", "/health", b"{}")[0], 405)

    def test_unknown_path(self) -> None:
        self.assertEqual(self._request("GET", "/nope")[0], 404)

    def test_metrics_endpoint_exports_prometheus_text(self) -> None:
        self.assertEqual(self._request("GET", "/health")[0], 200)
        status, headers, body = self._request("GET", "/metrics")
        self.assertEqual(status, 200)
        self.assertIn("text/plain", headers.get("Content-Type", ""))
        text = body.decode("utf-8")
        for line in (
            "xiaomai_up 1",
            'xiaomai_info{domain="ic-materials"',
            "xiaomai_memory_entries 0",
            "xiaomai_skills_count 1",
            "xiaomai_ledger_entries 1",
            'xiaomai_webhook_requests_total{route="/health",status="200"} 1',
        ):
            self.assertIn(line, text)
        self.assertNotIn("app_secret", text)
        self.assertNotIn("Bearer", text)
        self.assertEqual(self._request("POST", "/metrics", b"{}")[0], 405)

        self.runtime.memory.add(
            kind="fact",
            text="ALD 前驱体选型要看蒸气压",
            tags=["ALD", "前驱体"],
            confidence=0.8,
            source="test",
        )
        entry = self.runtime.memory.list()[0]
        self.runtime.memory.record_hits([entry.id])
        _, _, body = self._request("GET", "/metrics")
        updated = body.decode("utf-8")
        self.assertIn("xiaomai_memory_entries 1", updated)
        self.assertIn("xiaomai_memory_hits_total 1", updated)
        self.assertIn("xiaomai_memory_never_hit 0", updated)

    def test_webhook_routing_and_dispatcher(self) -> None:
        status, _, body = self._request(
            "POST",
            "/webhooks/echo?x=1&y=2",
            b'{"a": 1}',
            {"Content-Type": "application/json", "X-Custom": "v"},
        )
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["echo"], '{"a": 1}')
        self.assertEqual(payload["method"], "POST")
        self.assertEqual(payload["query"], {"x": "1", "y": "2"})
        self.assertEqual(self.echo.calls[0]["headers"]["x-custom"], "v")
        self.assertEqual(self.echo.calls[0]["body"], b'{"a": 1}')

        # GET is passed through to the channel as well.
        status, _, _ = self._request("GET", "/webhooks/echo")
        self.assertEqual(status, 200)
        self.assertEqual(self.echo.calls[-1]["method"], "GET")

        # The channel dispatcher is wired to the runtime's agent loop.
        self.assertIsNotNone(self.echo.dispatcher)
        inbound = InboundMessage(
            channel="echo",
            message_id="m1",
            chat_id="chat1",
            user_id="u1",
            text="ALD 前驱体怎么选？",
        )
        reply = self.echo.dispatcher(inbound)  # type: ignore[misc]
        self.assertEqual(reply, "ALD 前驱体看蒸气压。")
        records = self.runtime.sessions.records("echo:chat1")
        self.assertEqual([item["role"] for item in records], ["user", "assistant"])
        self.assertEqual(self.fake_llm.calls[0]["messages"][0]["role"], "system")

    def test_handler_exception_returns_500_and_server_survives(self) -> None:
        status, _, body = self._request("POST", "/webhooks/fail", b"{}")
        self.assertEqual(status, 500)
        self.assertEqual(json.loads(body), {"error": "internal error"})
        self.assertEqual(self._request("GET", "/health")[0], 200)

    def test_oversized_body_rejected(self) -> None:
        connection = http.client.HTTPConnection(self.host, self.port, timeout=5)
        try:
            connection.putrequest("POST", "/webhooks/echo")
            connection.putheader("Content-Length", str(MAX_BODY_BYTES + 1))
            connection.endheaders()
            response = connection.getresponse()
            self.assertEqual(response.status, 413)
            self.assertEqual(json.loads(response.read()), {"error": "payload too large"})
        finally:
            connection.close()

    def test_close_releases_port_and_is_idempotent(self) -> None:
        self.server.close()
        self.server.close()
        self.server.close()
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.settimeout(1)
        try:
            self.assertNotEqual(probe.connect_ex((self.host, self.port)), 0)
        finally:
            probe.close()


if __name__ == "__main__":
    unittest.main()
