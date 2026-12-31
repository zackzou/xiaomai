"""Tests for the Tencent iLink Bot (personal Weixin) long-poll channel."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import FakeHttp, json_response
from xiaomai.channels.base import InboundMessage
from xiaomai.channels.weixin import WeixinChannel, _extract_text, _split_text
from xiaomai.config import parse_config
from xiaomai.errors import ChannelError, ConfigError
from xiaomai.server import build_polling_channels

TOKEN = "ilink-token-123"
BASE_URL = "https://ilink.test"
SENDER = "peer@im.wechat"


class WeixinTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self._env = mock.patch.dict(
            os.environ,
            {
                "WEIXIN_TOKEN": TOKEN,
                "WEIXIN_BASE_URL": BASE_URL,
                "WEIXIN_ACCOUNT_ID": "bot@im.bot",
                "WEIXIN_ALLOWED_USERS": SENDER,
            },
        )
        self._env.start()
        self.sent: list[dict] = []
        self.updates: list[dict] = []
        self.poll_calls = 0

        def handler(call: dict):
            url = call["url"]
            if url.endswith("/ilink/bot/getupdates"):
                self.poll_calls += 1
                payload = self.updates[min(self.poll_calls - 1, len(self.updates) - 1)]
                return json_response(payload)
            if url.endswith("/ilink/bot/sendmessage"):
                self.sent.append(call)
                return json_response({"ret": 0})
            return json_response({"error": "not found"}, status=404)

        self.http = FakeHttp(handler)

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def make_channel(self, **overrides: object) -> WeixinChannel:
        config = parse_config(
            "[channels.weixin]\n"
            "enabled = true\n"
            "base_url_env = \"WEIXIN_BASE_URL\"\n"
        ).channels.weixin
        if overrides:
            from dataclasses import replace

            config = replace(config, **overrides)
        return WeixinChannel(config, home=self.home, http=self.http)

    def test_split_text_respects_utf8_budget(self) -> None:
        chunks = _split_text("数学" * 800)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk.encode("utf-8")) <= 1800 for chunk in chunks))
        self.assertEqual("".join(chunks), "数学" * 800)
        self.assertEqual(_split_text("   "), [])

    def test_extract_text_handles_quoted_media(self) -> None:
        text = _extract_text(
            [
                {
                    "type": 1,
                    "text_item": {"text": "这题怎么做？"},
                    "ref_msg": {
                        "title": "图片",
                        "message_item": {"type": 2},
                    },
                }
            ]
        )
        self.assertEqual(text, "[引用: 图片]\n这题怎么做？")

    def test_poll_once_replies_and_persists_cursor(self) -> None:
        self.updates = [
            {
                "ret": 0,
                "get_updates_buf": "cursor-1",
                "msgs": [
                    {
                        "message_id": "m1",
                        "from_user_id": SENDER,
                        "context_token": "ctx-1",
                        "item_list": [
                            {"type": 1, "text_item": {"text": "3/4 + 1/4 等于多少？"}}
                        ],
                    }
                ],
            }
        ]
        channel = self.make_channel()
        received: list[InboundMessage] = []

        def dispatcher(inbound: InboundMessage) -> str:
            received.append(inbound)
            return "等于 1。可以先把分母相同的分数相加。"

        channel.dispatcher = dispatcher
        self.assertTrue(channel.poll_once())
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0].channel, "weixin")
        self.assertEqual(received[0].user_id, SENDER)
        self.assertEqual(len(self.sent), 1)
        sent = self.sent[0]
        self.assertEqual(sent["method"], "POST")
        self.assertEqual(sent["headers"]["Authorization"], f"Bearer {TOKEN}")
        self.assertEqual(sent["headers"]["AuthorizationType"], "ilink_bot_token")
        self.assertIn("X-WECHAT-UIN", sent["headers"])
        message = sent["json_body"]["msg"]
        self.assertEqual(message["to_user_id"], SENDER)
        self.assertEqual(message["context_token"], "ctx-1")
        self.assertEqual(message["item_list"][0]["type"], 1)
        self.assertIn("等于 1", message["item_list"][0]["text_item"]["text"])
        sync = json.loads((self.home / "weixin" / "sync.json").read_text(encoding="utf-8"))
        self.assertEqual(sync["get_updates_buf"], "cursor-1")
        tokens = json.loads(
            (self.home / "weixin" / "context-tokens.json").read_text(encoding="utf-8")
        )
        self.assertEqual(tokens[SENDER], "ctx-1")
        self.assertEqual((self.home / "weixin" / "sync.json").stat().st_mode & 0o777, 0o600)

    def test_duplicate_message_is_ignored(self) -> None:
        message = {
            "message_id": "m1",
            "from_user_id": SENDER,
            "context_token": "ctx-1",
            "item_list": [{"type": 1, "text_item": {"text": "2+2=?"}}],
        }
        self.updates = [
            {"ret": 0, "get_updates_buf": "cursor-1", "msgs": [message]},
            {"ret": 0, "get_updates_buf": "cursor-2", "msgs": [message]},
        ]
        channel = self.make_channel()
        channel.dispatcher = lambda inbound: "4"
        channel.poll_once()
        channel.poll_once()
        self.assertEqual(len(self.sent), 1)

    def test_media_message_gets_text_hint(self) -> None:
        self.updates = [
            {
                "ret": 0,
                "get_updates_buf": "cursor-1",
                "msgs": [
                    {
                        "message_id": "m1",
                        "from_user_id": SENDER,
                        "context_token": "ctx-1",
                        "item_list": [{"type": 2, "image_item": {"media": {}}}],
                    }
                ],
            }
        ]
        channel = self.make_channel()
        channel.poll_once()
        self.assertEqual(len(self.sent), 1)
        self.assertIn("文字消息", self.sent[0]["json_body"]["msg"]["item_list"][0]["text_item"]["text"])

    def test_allowed_users_filters_messages(self) -> None:
        self.updates = [
            {
                "ret": 0,
                "get_updates_buf": "cursor-1",
                "msgs": [
                    {
                        "message_id": "m1",
                        "from_user_id": "other@im.wechat",
                        "context_token": "ctx-1",
                        "item_list": [{"type": 1, "text_item": {"text": "hi"}}],
                    }
                ],
            }
        ]
        channel = self.make_channel()
        channel.dispatcher = lambda inbound: "should not send"
        channel.poll_once()
        self.assertEqual(self.sent, [])

    def test_stale_context_token_retries_without_token(self) -> None:
        self.updates = [
            {
                "ret": 0,
                "get_updates_buf": "cursor-1",
                "msgs": [
                    {
                        "message_id": "m1",
                        "from_user_id": SENDER,
                        "context_token": "ctx-1",
                        "item_list": [{"type": 1, "text_item": {"text": "1+1=?"}}],
                    }
                ],
            }
        ]
        attempts = 0
        fake = FakeHttp(lambda call: json_response({}))

        def handler(call: dict):
            nonlocal attempts
            if call["url"].endswith("/ilink/bot/getupdates"):
                return json_response(self.updates[0])
            attempts += 1
            if attempts == 1:
                return json_response({"ret": -2, "errmsg": "prepare failed"})
            return json_response({"ret": 0})

        fake.handler = handler
        channel = WeixinChannel(
            self.make_channel().config,
            home=self.home,
            http=fake,
        )
        channel.dispatcher = lambda inbound: "2"
        channel.poll_once()
        self.assertEqual(attempts, 2)
        self.assertNotIn("context_token", fake.calls[-1]["json_body"]["msg"])

    def test_send_error_surfaces(self) -> None:
        channel = self.make_channel()
        with mock.patch.object(channel, "_post", return_value={"ret": -2, "errmsg": "bad"}):
            with self.assertRaisesRegex(ChannelError, "sendmessage"):
                channel._send_chunk(SENDER, "hi")

    def test_build_polling_channels_reads_env(self) -> None:
        config = parse_config("[channels.weixin]\nenabled = true\n")
        channels = build_polling_channels(config, home=self.home, http=self.http)
        self.assertEqual([channel.name for channel in channels], ["weixin"])
        with mock.patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(
            ConfigError, "WEIXIN_TOKEN"
        ):
            build_polling_channels(config, home=self.home, http=self.http)

    def test_disabled_weixin_builds_nothing(self) -> None:
        self.assertEqual(build_polling_channels(parse_config(""), home=self.home), [])


if __name__ == "__main__":
    unittest.main()
