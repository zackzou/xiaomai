"""Tests for the WeChat Official Account webhook channel."""

from __future__ import annotations

import hashlib
import os
import time
import unittest
import xml.etree.ElementTree as ET
from unittest import mock

from tests.helpers import FakeHttp, json_response
from xiaomai.channels.base import InboundMessage
from xiaomai.channels.wechat import WeChatChannel, parse_wechat_xml, passive_text_xml
from xiaomai.config import WeChatConfig
from xiaomai.errors import ChannelError, ConfigError

TOKEN = "wechat-token-123"


def sign(token: str, timestamp: str, nonce: str) -> str:
    return hashlib.sha1("".join(sorted([token, timestamp, nonce])).encode("utf-8")).hexdigest()


def text_message_xml(
    content: str = "ALD 前驱体怎么选？",
    *,
    from_user: str = "o_user",
    to_user: str = "gh_official",
    msg_type: str = "text",
    msg_id: str = "123456789",
) -> bytes:
    return (
        "<xml>"
        f"<ToUserName><![CDATA[{to_user}]]></ToUserName>"
        f"<FromUserName><![CDATA[{from_user}]]></FromUserName>"
        "<CreateTime>1700000000</CreateTime>"
        f"<MsgType><![CDATA[{msg_type}]]></MsgType>"
        f"<Content><![CDATA[{content}]]></Content>"
        f"<MsgId>{msg_id}</MsgId>"
        "</xml>"
    ).encode()


class WeChatTest(unittest.TestCase):
    def setUp(self) -> None:
        self._env = mock.patch.dict(
            os.environ,
            {
                "WECHAT_TOKEN": TOKEN,
                "WECHAT_APP_ID": "wx_app",
                "WECHAT_APP_SECRET": "wx_secret",
            },
        )
        self._env.start()
        self.sent: list[dict] = []
        self.token_calls = 0

        def handler(call: dict):
            url = call["url"]
            if "/cgi-bin/token" in url:
                self.token_calls += 1
                return json_response({"access_token": "wx-token", "expires_in": 7200})
            if "/cgi-bin/message/custom/send" in url:
                self.sent.append(call)
                return json_response({"errcode": 0, "errmsg": "ok"})
            return json_response({"error": "not found"}, status=404)

        self.http = FakeHttp(handler)

    def tearDown(self) -> None:
        self._env.stop()

    def make_channel(self, **overrides: object) -> WeChatChannel:
        params: dict[str, object] = {
            "api_base": "https://wechat.test",
            "reply_timeout_s": 2.0,
        }
        params.update(overrides)
        config = WeChatConfig(**params)  # type: ignore[arg-type]
        return WeChatChannel(config, http=self.http)

    @staticmethod
    def query(timestamp: str | None = None, nonce: str = "n1", **extra: str) -> dict[str, str]:
        timestamp = str(int(time.time())) if timestamp is None else timestamp
        params = {
            "signature": sign(TOKEN, timestamp, nonce),
            "timestamp": timestamp,
            "nonce": nonce,
            **extra,
        }
        return params

    def post(self, channel: WeChatChannel, body: bytes, **extra: str):
        return channel.handle_http("POST", {}, body, query=self.query(**extra))

    def test_get_verification(self) -> None:
        channel = self.make_channel()
        response = channel.handle_http(
            "GET", {}, b"", query=self.query(echostr="hello-echo")
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(response.body, b"hello-echo")
        self.assertEqual(channel.handle_http("GET", {}, b"", query=self.query()).status, 400)
        bad = self.query(echostr="x")
        bad["signature"] = "0" * 40
        self.assertEqual(channel.handle_http("GET", {}, b"", query=bad).status, 403)
        self.assertEqual(
            channel.handle_http(
                "GET", {}, b"", query=self.query(encrypt_type="aes", echostr="x")
            ).status,
            400,
        )

    def test_signature_required_for_post(self) -> None:
        channel = self.make_channel()
        bad = self.query()
        bad["signature"] = "0" * 40
        response = channel.handle_http("POST", {}, text_message_xml(), query=bad)
        self.assertEqual(response.status, 403)
        stale = self.query(timestamp=str(int(time.time()) - 301))
        self.assertEqual(
            channel.handle_http("POST", {}, text_message_xml(), query=stale).status, 403
        )
        self.assertEqual(
            channel.handle_http(
                "POST", {}, text_message_xml(), query=self.query(encrypt_type="aes")
            ).status,
            400,
        )
        self.assertEqual(
            channel.handle_http("DELETE", {}, b"", query=self.query()).status, 405
        )

    def test_duplicate_msg_id_is_ignored(self) -> None:
        channel = self.make_channel()
        calls: list[str] = []

        def dispatcher(inbound: InboundMessage) -> str:
            calls.append(inbound.message_id)
            return "只回复一次"

        channel.dispatcher = dispatcher
        first = self.post(channel, text_message_xml("第一条"))
        second = self.post(channel, text_message_xml("第一条（重试）"))
        other = self.post(channel, text_message_xml("另一条", msg_id="123456790"))
        channel.close()
        self.assertEqual(first.status, 200)
        self.assertIn("只回复一次".encode(), first.body)
        self.assertEqual(second.status, 200)
        self.assertEqual(second.body, b"success")
        self.assertIn("只回复一次".encode(), other.body)
        self.assertEqual(calls, ["123456789", "123456790"])

    def test_text_message_sync_passive_reply(self) -> None:
        channel = self.make_channel()
        received: list[InboundMessage] = []

        def dispatcher(inbound: InboundMessage) -> str:
            received.append(inbound)
            return "ALD 前驱体先看蒸气压与热稳定性。"

        channel.dispatcher = dispatcher
        response = self.post(channel, text_message_xml())
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["Content-Type"], "application/xml; charset=utf-8")
        root = ET.fromstring(response.body)
        fields = {child.tag: child.text or "" for child in root}
        self.assertEqual(fields["ToUserName"], "o_user")
        self.assertEqual(fields["FromUserName"], "gh_official")
        self.assertEqual(fields["MsgType"], "text")
        self.assertEqual(fields["Content"], "ALD 前驱体先看蒸气压与热稳定性。")
        self.assertTrue(fields["CreateTime"].isdigit())

        self.assertEqual(len(received), 1)
        inbound = received[0]
        self.assertEqual(
            (inbound.channel, inbound.message_id, inbound.chat_id, inbound.user_id, inbound.text),
            ("wechat", "123456789", "o_user", "o_user", "ALD 前驱体怎么选？"),
        )
        channel.close()
        self.assertEqual(self.sent, [])

    def test_non_text_and_empty_content(self) -> None:
        channel = self.make_channel()
        called = 0

        def dispatcher(inbound: InboundMessage) -> str:
            nonlocal called
            called += 1
            return "不应调用"

        channel.dispatcher = dispatcher
        response = self.post(channel, text_message_xml("", msg_type="image"))
        fields = parse_wechat_xml(response.body)
        self.assertIn("目前只支持文字消息", fields["Content"])
        response = self.post(channel, text_message_xml("   "))
        self.assertEqual(response.body, b"success")
        channel.close()
        self.assertEqual(called, 0)

    def test_invalid_xml_and_missing_fields(self) -> None:
        channel = self.make_channel()
        self.assertEqual(self.post(channel, b"<xml><bad>").status, 400)
        self.assertEqual(self.post(channel, b"<notxml><a>1</a></notxml>").status, 400)
        self.assertEqual(self.post(channel, b"<xml><MsgType>text</MsgType></xml>").status, 400)

    def test_no_dispatcher(self) -> None:
        channel = self.make_channel()
        response = self.post(channel, text_message_xml())
        self.assertEqual(response.body, b"success")
        channel.close()

    def test_timeout_falls_back_to_customer_service_message(self) -> None:
        channel = self.make_channel(reply_timeout_s=0.05)

        def dispatcher(inbound: InboundMessage) -> str:
            time.sleep(0.25)
            return "迟到的回答"

        channel.dispatcher = dispatcher
        response = self.post(channel, text_message_xml())
        self.assertEqual(response.status, 200)
        self.assertEqual(response.body, b"success")
        channel.close()

        self.assertEqual(self.token_calls, 1)
        self.assertEqual(len(self.sent), 1)
        call = self.sent[0]
        self.assertIn("/cgi-bin/message/custom/send?access_token=wx-token", call["url"])
        self.assertEqual(
            call["json_body"],
            {"touser": "o_user", "msgtype": "text", "text": {"content": "迟到的回答"}},
        )

    def test_dispatcher_exception_returns_success(self) -> None:
        channel = self.make_channel()

        def dispatcher(inbound: InboundMessage) -> str:
            raise RuntimeError("boom")

        channel.dispatcher = dispatcher
        response = self.post(channel, text_message_xml())
        self.assertEqual(response.status, 200)
        self.assertEqual(response.body, b"success")
        channel.close()
        self.assertEqual(self.sent, [])

    def test_reply_is_utf8_truncated(self) -> None:
        channel = self.make_channel()

        def long_reply(inbound: InboundMessage) -> str:
            return "长" * 1000

        channel.dispatcher = long_reply
        response = self.post(channel, text_message_xml())
        fields = parse_wechat_xml(response.body)
        self.assertLessEqual(len(fields["Content"].encode("utf-8")), 2000)
        self.assertGreater(len(fields["Content"]), 500)

    def test_cdata_escaping_and_xml_roundtrip(self) -> None:
        xml = passive_text_xml("u", "o", "a]]>b <tag> & 中文", now=1700000000)
        fields = parse_wechat_xml(xml.encode("utf-8"))
        self.assertEqual(fields["Content"], "a]]>b <tag> & 中文")
        self.assertEqual(fields["CreateTime"], "1700000000")

    def test_send_errors(self) -> None:
        channel = self.make_channel()
        inbound = InboundMessage(
            channel="wechat", message_id="1", chat_id="o_user", user_id="o_user", text="hi"
        )
        channel.http = FakeHttp(lambda call: json_response({"errcode": 40001, "errmsg": "bad"}))
        with self.assertRaisesRegex(ChannelError, "errcode=40001"):
            channel.send(inbound, "hi")

        channel.http = FakeHttp(lambda call: json_response({"error": "x"}, status=500))
        with self.assertRaisesRegex(ChannelError, "access_token"):
            channel.send(inbound, "hi")
        channel.close()

    def test_missing_env_fails(self) -> None:
        config = WeChatConfig(
            token_env="XM_MISSING_WX_TOKEN",
            app_id_env="XM_MISSING_WX_APP",
            app_secret_env="XM_MISSING_WX_SECRET",
        )
        with self.assertRaises(ConfigError):
            WeChatChannel(config, http=self.http)


if __name__ == "__main__":
    unittest.main()
