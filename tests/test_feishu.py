"""Tests for the Feishu webhook channel."""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import os
import time
import unittest
from unittest import mock

from tests.helpers import FakeHttp, json_response
from xiaomai.channels.base import InboundMessage
from xiaomai.channels.feishu import FeishuChannel
from xiaomai.config import FeishuConfig
from xiaomai.errors import ChannelError, ConfigError

TOKEN = "vtoken-123"
ENCRYPT_KEY = "encrypt-key-123"


def event_payload(
    *,
    text: str = "@_user_1 ALD 前驱体怎么选？",
    event_id: str = "ev_1",
    message_id: str = "om_1",
    chat_id: str = "oc_1",
    open_id: str = "ou_1",
    sender_type: str = "user",
    msg_type: str = "text",
    content: str | None = None,
    event_type: str = "im.message.receive_v1",
    token: str = TOKEN,
) -> dict:
    if content is None:
        content = json.dumps({"text": text}, ensure_ascii=False)
    return {
        "schema": "2.0",
        "header": {
            "event_id": event_id,
            "event_type": event_type,
            "token": token,
            "create_time": "1700000000000",
        },
        "event": {
            "sender": {"sender_type": sender_type, "sender_id": {"open_id": open_id}},
            "message": {
                "message_id": message_id,
                "chat_id": chat_id,
                "message_type": msg_type,
                "content": content,
            },
        },
    }


class FeishuTest(unittest.TestCase):
    def setUp(self) -> None:
        self._env = mock.patch.dict(
            os.environ,
            {
                "FEISHU_APP_ID": "app_x",
                "FEISHU_APP_SECRET": "sec_x",
                "FEISHU_VERIFICATION_TOKEN": TOKEN,
                "FEISHU_ENCRYPT_KEY": "",
            },
        )
        self._env.start()
        self.sent: list[dict] = []
        self.token_calls = 0

        def handler(call: dict):
            url = call["url"]
            if "tenant_access_token" in url:
                self.token_calls += 1
                return json_response(
                    {"code": 0, "tenant_access_token": "t-1", "expire": 7200}
                )
            if "/im/v1/messages" in url:
                self.sent.append(call)
                return json_response({"code": 0, "data": {}})
            return json_response({"error": "not found"}, status=404)

        self.http = FakeHttp(handler)

    def tearDown(self) -> None:
        self._env.stop()

    def make_channel(self, **overrides: object) -> FeishuChannel:
        params: dict[str, object] = {"api_base": "https://feishu.test"}
        params.update(overrides)
        config = dataclasses.replace(FeishuConfig(), **params)  # type: ignore[arg-type]
        return FeishuChannel(config, http=self.http)

    def post(self, channel: FeishuChannel, payload: dict, headers: dict | None = None):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return channel.handle_http("POST", headers or {}, body)

    def test_url_verification(self) -> None:
        channel = self.make_channel()
        response = self.post(
            channel, {"type": "url_verification", "challenge": "abc", "token": TOKEN}
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(response.body), {"challenge": "abc"})
        bad = self.post(channel, {"type": "url_verification", "challenge": "abc", "token": "x"})
        self.assertEqual(bad.status, 401)

    def test_request_validation(self) -> None:
        channel = self.make_channel()
        self.assertEqual(channel.handle_http("GET", {}, b"").status, 405)
        self.assertEqual(
            channel.handle_http("POST", {}, b"{not json").status, 400
        )
        self.assertEqual(channel.handle_http("POST", {}, b"[]").status, 400)
        self.assertEqual(
            self.post(channel, {"type": "url_verification", "token": TOKEN}).status, 400
        )

    def test_event_requires_token(self) -> None:
        channel = self.make_channel()
        self.assertEqual(self.post(channel, event_payload(token="wrong")).status, 401)
        no_header = {"event": {}}
        self.assertEqual(self.post(channel, no_header).status, 400)
        payload = event_payload()
        del payload["header"]["token"]
        self.assertEqual(self.post(channel, payload).status, 401)

    def test_message_event_dispatches_and_replies(self) -> None:
        channel = self.make_channel()
        received: list[InboundMessage] = []

        def dispatcher(inbound: InboundMessage) -> str:
            received.append(inbound)
            return "ALD 前驱体先看蒸气压与热稳定性。"

        channel.dispatcher = dispatcher
        response = self.post(channel, event_payload())
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(response.body), {"code": 0})
        channel.close()

        self.assertEqual(len(received), 1)
        inbound = received[0]
        self.assertEqual(
            (inbound.channel, inbound.message_id, inbound.chat_id, inbound.user_id, inbound.text),
            ("feishu", "om_1", "oc_1", "ou_1", "ALD 前驱体怎么选？"),
        )
        self.assertEqual(self.token_calls, 1)
        self.assertEqual(len(self.sent), 1)
        call = self.sent[0]
        self.assertTrue(call["url"].endswith("/open-apis/im/v1/messages/om_1/reply"))
        self.assertEqual(call["headers"]["Authorization"], "Bearer t-1")
        self.assertEqual(call["json_body"]["msg_type"], "text")
        self.assertEqual(
            json.loads(call["json_body"]["content"]),
            {"text": "ALD 前驱体先看蒸气压与热稳定性。"},
        )

    def test_duplicate_event_is_ignored(self) -> None:
        channel = self.make_channel()
        count = 0

        def dispatcher(inbound: InboundMessage) -> str:
            nonlocal count
            count += 1
            return "ok"

        channel.dispatcher = dispatcher
        payload = event_payload()
        self.post(channel, payload)
        self.post(channel, payload)
        channel.close()
        self.assertEqual(count, 1)
        self.assertEqual(len(self.sent), 1)

    def test_event_filters(self) -> None:
        channel = self.make_channel()
        count = 0

        def dispatcher(inbound: InboundMessage) -> str:
            nonlocal count
            count += 1
            return "ok"

        channel.dispatcher = dispatcher
        for payload in (
            event_payload(event_type="im.chat.created_v1"),
            event_payload(sender_type="app"),
            event_payload(msg_type="image"),
            event_payload(text="   "),
            event_payload(content="{bad json"),
        ):
            with self.subTest(payload=json.dumps(payload, ensure_ascii=False)[:80]):
                response = self.post(channel, payload)
                self.assertEqual(response.status, 200)
        channel.close()
        self.assertEqual(count, 0)
        self.assertEqual(self.sent, [])

    def test_token_cached_and_fallback_create_message(self) -> None:
        channel = self.make_channel()
        replies: list[InboundMessage] = []

        def dispatcher(inbound: InboundMessage) -> str:
            replies.append(inbound)
            return "回复"

        channel.dispatcher = dispatcher
        self.post(channel, event_payload(event_id="ev_1", message_id=""))
        self.post(channel, event_payload(event_id="ev_2", message_id="om_2"))
        channel.close()
        self.assertEqual(self.token_calls, 1)
        self.assertEqual(len(self.sent), 2)
        first = self.sent[0]
        self.assertIn("/open-apis/im/v1/messages?receive_id_type=chat_id", first["url"])
        self.assertEqual(first["json_body"]["receive_id"], "oc_1")

    def test_dispatcher_failure_is_logged_not_raised(self) -> None:
        channel = self.make_channel()

        def dispatcher(inbound: InboundMessage) -> str:
            raise RuntimeError("boom")

        channel.dispatcher = dispatcher
        response = self.post(channel, event_payload())
        self.assertEqual(response.status, 200)
        channel.close()
        self.assertEqual(self.sent, [])

    def test_no_dispatcher_drops_message(self) -> None:
        channel = self.make_channel()
        response = self.post(channel, event_payload())
        self.assertEqual(response.status, 200)
        channel.close()
        self.assertEqual(self.sent, [])

    def test_send_errors(self) -> None:
        channel = self.make_channel()
        inbound = InboundMessage(
            channel="feishu", message_id="om_1", chat_id="oc_1", user_id="ou_1", text="hi"
        )
        bad_code = FakeHttp(lambda call: json_response({"code": 99991663, "msg": "bad token"}))
        channel.http = bad_code
        with self.assertRaisesRegex(ChannelError, "code=99991663"):
            channel.send(inbound, "hi")

        token_fail = FakeHttp(lambda call: json_response({"code": 1, "msg": "denied"}))
        channel.http = token_fail
        with self.assertRaisesRegex(ChannelError, "tenant_access_token"):
            channel.send(inbound, "hi")

        http_fail = FakeHttp(lambda call: json_response({"error": "x"}, status=500))
        channel.http = http_fail
        with self.assertRaisesRegex(ChannelError, "tenant_access_token"):
            channel.send(inbound, "hi")
        channel.close()

    def test_missing_env_fails(self) -> None:
        config = dataclasses.replace(
            FeishuConfig(),
            app_id_env="XM_MISSING_FEISHU_APP_ID",
            app_secret_env="XM_MISSING_FEISHU_APP_SECRET",
            verification_token_env="XM_MISSING_FEISHU_TOKEN",
        )
        with self.assertRaises(ConfigError):
            FeishuChannel(config, http=self.http)

    def test_signed_request_with_encrypt_key(self) -> None:
        with mock.patch.dict(os.environ, {"FEISHU_ENCRYPT_KEY": ENCRYPT_KEY}):
            config = dataclasses.replace(FeishuConfig(), api_base="https://feishu.test")
            channel = FeishuChannel(config, http=self.http)

        def signed_post(payload: dict, signature: str | None = None, timestamp: str | None = None):
            raw = json.dumps(payload, ensure_ascii=False)
            timestamp = str(int(time.time())) if timestamp is None else timestamp
            nonce = "n1"
            expected = hashlib.sha256(
                (timestamp + nonce + ENCRYPT_KEY + raw).encode("utf-8")
            ).hexdigest()
            headers = {
                "X-Lark-Request-Timestamp": timestamp,
                "X-Lark-Request-Nonce": nonce,
                "X-Lark-Signature": expected if signature is None else signature,
            }
            return channel.handle_http("POST", headers, raw.encode("utf-8"))

        payload = {"type": "url_verification", "challenge": "c1", "token": TOKEN}
        self.assertEqual(json.loads(signed_post(payload).body), {"challenge": "c1"})
        self.assertEqual(signed_post(payload, signature="0" * 64).status, 401)
        stale = str(int(time.time()) - 301)
        self.assertEqual(signed_post(payload, timestamp=stale).status, 401)
        self.assertEqual(channel.handle_http("POST", {}, json.dumps(payload).encode()).status, 401)

        # Encrypted-looking payload without cryptography installed (or with bad ciphertext).
        envelope = {"encrypt": base64.b64encode(b"x" * 48).decode("ascii")}
        self.assertEqual(signed_post(envelope).status, 400)

    def test_encrypted_event_roundtrip(self) -> None:
        try:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        except ImportError:
            self.skipTest("cryptography not installed (optional xiaomai[crypto])")

        with mock.patch.dict(os.environ, {"FEISHU_ENCRYPT_KEY": ENCRYPT_KEY}):
            config = dataclasses.replace(FeishuConfig(), api_base="https://feishu.test")
            channel = FeishuChannel(config, http=self.http)

        def reply_ok(inbound: InboundMessage) -> str:
            return "ok"

        channel.dispatcher = reply_ok

        inner = json.dumps(
            {"type": "url_verification", "challenge": "enc-1", "token": TOKEN},
            ensure_ascii=False,
        ).encode("utf-8")
        key = hashlib.sha256(ENCRYPT_KEY.encode("utf-8")).digest()
        iv = b"0" * 16
        pad = 16 - (len(inner) % 16)
        padded = inner + bytes([pad]) * pad
        encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
        ciphertext = encryptor.update(padded) + encryptor.finalize()
        envelope = {"encrypt": base64.b64encode(iv + ciphertext).decode("ascii")}
        raw = json.dumps(envelope)
        timestamp, nonce = str(int(time.time())), "n1"
        signature = hashlib.sha256(
            (timestamp + nonce + ENCRYPT_KEY + raw).encode("utf-8")
        ).hexdigest()
        response = channel.handle_http(
            "POST",
            {
                "X-Lark-Request-Timestamp": timestamp,
                "X-Lark-Request-Nonce": nonce,
                "X-Lark-Signature": signature,
            },
            raw.encode("utf-8"),
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(response.body), {"challenge": "enc-1"})
        channel.close()

    def test_parse_message_event_static(self) -> None:
        parse = FeishuChannel._parse_message_event
        self.assertIsNone(parse(None))
        self.assertIsNone(parse({}))
        payload = event_payload()
        inbound = parse(payload["event"])
        self.assertEqual(inbound.text if inbound else None, "ALD 前驱体怎么选？")
        payload["event"]["message"]["content"] = json.dumps({"text": "@_user_1   "})
        self.assertIsNone(parse(payload["event"]))
        payload["event"]["message"]["chat_id"] = ""
        payload["event"]["message"]["content"] = json.dumps({"text": "ALD"})
        inbound = parse(payload["event"])
        self.assertEqual(inbound.chat_id if inbound else None, "ou_1")


if __name__ == "__main__":
    unittest.main()
