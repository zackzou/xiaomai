"""Tests for the OpenAI-compatible LLM client."""

from __future__ import annotations

import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from tests.helpers import FakeHttp, json_response
from xiaomai.config import LLMConfig
from xiaomai.errors import ConfigError, HttpRequestError, LLMError
from xiaomai.http import HttpClient, HttpResponse
from xiaomai.llm import OpenAICompatLLM

API_KEY = "xm-test-key-not-a-real-secret"


def llm_config(**overrides: object) -> LLMConfig:
    params: dict[str, object] = {
        "base_url": "https://llm.test/v1",
        "model": "test-model",
        "api_key_env": "XM_LLM_TEST_KEY",
        "temperature": 0.3,
        "max_tokens": 1234,
        "timeout_s": 12.5,
    }
    params.update(overrides)
    return LLMConfig(**params)  # type: ignore[arg-type]


class LLMTest(unittest.TestCase):
    def setUp(self) -> None:
        self._env = mock.patch.dict(os.environ, {"XM_LLM_TEST_KEY": API_KEY})
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()

    def test_plain_message(self) -> None:
        http = FakeHttp(
            lambda call: json_response({"choices": [{"message": {"content": "  你好  "}}]})
        )
        llm = OpenAICompatLLM(llm_config(), http=http)
        response = llm.chat(
            [{"role": "user", "content": "hi"}],
            tools=[{"type": "function", "function": {"name": "recall"}}],
            json_mode=True,
        )
        self.assertEqual(response.content, "你好")
        self.assertEqual(response.tool_calls, ())
        call = http.calls[0]
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["url"], "https://llm.test/v1/chat/completions")
        self.assertEqual(call["headers"]["Authorization"], f"Bearer {API_KEY}")
        self.assertEqual(call["timeout"], 12.5)
        payload = call["json_body"]
        self.assertEqual(payload["model"], "test-model")
        self.assertEqual(payload["temperature"], 0.3)
        self.assertEqual(payload["max_tokens"], 1234)
        self.assertEqual(payload["messages"], [{"role": "user", "content": "hi"}])
        self.assertEqual(payload["tools"][0]["function"]["name"], "recall")
        self.assertEqual(payload["response_format"], {"type": "json_object"})

    def test_overrides_and_no_tools_no_json_mode(self) -> None:
        http = FakeHttp(lambda call: json_response({"choices": [{"message": {"content": "ok"}}]}))
        llm = OpenAICompatLLM(llm_config(json_mode=True), http=http)
        llm.chat(
            [{"role": "user", "content": "hi"}],
            temperature=0.9,
            max_tokens=42,
        )
        payload = http.calls[0]["json_body"]
        self.assertEqual(payload["temperature"], 0.9)
        self.assertEqual(payload["max_tokens"], 42)
        self.assertNotIn("tools", payload)
        # config.json_mode = True still requests JSON output.
        self.assertEqual(payload["response_format"], {"type": "json_object"})

    def test_tool_calls_parsed(self) -> None:
        body = {
            "choices": [
                {
                    "message": {
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_x",
                                "function": {
                                    "name": "recall",
                                    "arguments": '{"query": "ALD"}',
                                },
                            },
                            {
                                "function": {
                                    "name": "remember",
                                    "arguments": {"text": "值", "tags": ["ALD"]},
                                }
                            },
                        ],
                    }
                }
            ]
        }
        http = FakeHttp(lambda call: json_response(body))
        llm = OpenAICompatLLM(llm_config(), http=http)
        response = llm.chat([{"role": "user", "content": "hi"}])
        self.assertEqual(response.content, "")
        self.assertEqual(len(response.tool_calls), 2)
        self.assertEqual(response.tool_calls[0].id, "call_x")
        self.assertEqual(response.tool_calls[0].name, "recall")
        self.assertEqual(response.tool_calls[0].arguments, '{"query": "ALD"}')
        self.assertEqual(response.tool_calls[1].id, "call_1")
        self.assertEqual(
            json.loads(response.tool_calls[1].arguments),
            {"text": "值", "tags": ["ALD"]},
        )

    def test_missing_api_key_raises_before_http(self) -> None:
        http = FakeHttp(lambda call: json_response({}))
        llm = OpenAICompatLLM(llm_config(api_key_env="XM_LLM_TEST_MISSING"), http=http)
        with self.assertRaisesRegex(ConfigError, "XM_LLM_TEST_MISSING"):
            llm.chat([{"role": "user", "content": "hi"}])
        self.assertEqual(http.calls, [])

    def test_http_status_errors(self) -> None:
        http = FakeHttp(lambda call: HttpResponse(status=502, body=b"bad gateway"))
        llm = OpenAICompatLLM(llm_config(), http=http)
        with self.assertRaisesRegex(LLMError, "HTTP 502"):
            llm.chat([{"role": "user", "content": "hi"}])
        try:
            llm.chat([{"role": "user", "content": "hi"}])
        except LLMError as exc:
            self.assertIn("bad gateway", str(exc))
            self.assertNotIn(API_KEY, str(exc))

    def test_invalid_json_response(self) -> None:
        http = FakeHttp(lambda call: HttpResponse(status=200, body=b"<html>oops</html>"))
        llm = OpenAICompatLLM(llm_config(), http=http)
        with self.assertRaisesRegex(LLMError, "无法解析"):
            llm.chat([{"role": "user", "content": "hi"}])

    def test_connection_error(self) -> None:
        def handler(call: dict) -> object:
            raise HttpRequestError("HTTP 请求失败：timeout")

        llm = OpenAICompatLLM(llm_config(), http=FakeHttp(handler))  # type: ignore[arg-type]
        with self.assertRaisesRegex(LLMError, "LLM 请求失败"):
            llm.chat([{"role": "user", "content": "hi"}])

    def test_malformed_responses(self) -> None:
        bad_bodies = [
            [],
            {},
            {"choices": []},
            {"choices": ["bad"]},
            {"choices": [{"message": "bad"}]},
            {"choices": [{"message": {"tool_calls": "bad"}}]},
            {"choices": [{"message": {"tool_calls": ["bad"]}}]},
            {"choices": [{"message": {"tool_calls": [{"function": "bad"}]}}]},
            {"choices": [{"message": {"tool_calls": [{"function": {"name": ""}}]}}]},
        ]
        for body in bad_bodies:
            with self.subTest(body=body):
                http = FakeHttp(lambda call, b=body: json_response(b))
                llm = OpenAICompatLLM(llm_config(), http=http)
                with self.assertRaises(LLMError):
                    llm.chat([{"role": "user", "content": "hi"}])

    def test_provider_must_be_openai_compatible(self) -> None:
        with self.assertRaises(ConfigError):
            OpenAICompatLLM(llm_config(provider="other"))

    def test_from_config(self) -> None:
        llm = OpenAICompatLLM.from_config(
            llm_config(), http=FakeHttp(lambda call: json_response({}))
        )
        self.assertIsInstance(llm, OpenAICompatLLM)


class _QuietHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return


class HttpClientSecurityTest(unittest.TestCase):
    def _start(self, handler: type[BaseHTTPRequestHandler]) -> ThreadingHTTPServer:
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    def test_redirect_is_rejected_without_forwarding_authorization(self) -> None:
        seen: list[str | None] = []

        class Target(_QuietHandler):
            def do_GET(self) -> None:
                seen.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")

        target = self._start(Target)
        target_url = f"http://127.0.0.1:{target.server_port}/target"

        class Redirect(_QuietHandler):
            def do_GET(self) -> None:
                self.send_response(302)
                self.send_header("Location", target_url)
                self.end_headers()

        redirect = self._start(Redirect)
        try:
            url = f"http://127.0.0.1:{redirect.server_port}/start"
            with self.assertRaisesRegex(HttpRequestError, "重定向"):
                HttpClient().request("GET", url, headers={"Authorization": "Bearer secret"})
            self.assertEqual(seen, [])
        finally:
            redirect.shutdown()
            redirect.server_close()
            target.shutdown()
            target.server_close()

    def test_response_body_size_is_bounded(self) -> None:
        class Big(_QuietHandler):
            def do_GET(self) -> None:
                body = b"x" * 2048
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = self._start(Big)
        try:
            url = f"http://127.0.0.1:{server.server_port}/big"
            with self.assertRaisesRegex(HttpRequestError, "过大"):
                HttpClient(max_response_bytes=1024).request("GET", url)
        finally:
            server.shutdown()
            server.server_close()

    def test_invalid_response_limit_rejected(self) -> None:
        with self.assertRaises(ValueError):
            HttpClient(max_response_bytes=0)


if __name__ == "__main__":
    unittest.main()
