"""Tests for configuration parsing and environment helpers."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from xiaomai.config import (
    DEFAULT_CONFIG_TOML,
    Config,
    load_config,
    parse_config,
    required_env,
)
from xiaomai.errors import ConfigError


class ConfigTest(unittest.TestCase):
    def test_defaults(self) -> None:
        config = parse_config(DEFAULT_CONFIG_TOML)
        self.assertEqual(config.llm.provider, "openai-compatible")
        self.assertEqual(config.llm.api_key_env, "XIAOMAI_LLM_API_KEY")
        self.assertEqual(config.llm.temperature, 0.3)
        self.assertEqual(config.agent.max_tool_rounds, 4)
        self.assertFalse(config.evolution.auto)
        self.assertEqual(config.evolution.every_turns, 6)
        self.assertEqual(config.evolution.snapshot_keep, 20)
        self.assertEqual(config.server.host, "127.0.0.1")
        self.assertEqual(config.server.port, 8765)
        self.assertFalse(config.channels.feishu.enabled)
        self.assertFalse(config.channels.wechat.enabled)
        self.assertEqual(config.channels.wechat.reply_timeout_s, 4.0)

    def test_empty_config_uses_defaults(self) -> None:
        self.assertEqual(parse_config(""), Config())

    def test_invalid_configs(self) -> None:
        cases = {
            "not toml": "llm = [",
            "llm not table": "llm = 1\n",
            "bad temperature": DEFAULT_CONFIG_TOML.replace(
                "temperature = 0.3", "temperature = 3.0"
            ),
            "bad max_tokens": DEFAULT_CONFIG_TOML.replace("max_tokens = 2000", "max_tokens = 10"),
            "bad timeout": DEFAULT_CONFIG_TOML.replace("timeout_s = 60", "timeout_s = 0"),
            "bad port": DEFAULT_CONFIG_TOML.replace("port = 8765", "port = 90000"),
            "bad bool": DEFAULT_CONFIG_TOML.replace(
                "[channels.feishu]\nenabled = false", "[channels.feishu]\nenabled = \"yes\""
            ),
            "bad timeout_s channel": DEFAULT_CONFIG_TOML.replace(
                "reply_timeout_s = 4.0", "reply_timeout_s = 0"
            ),
            "bad snapshot_keep": DEFAULT_CONFIG_TOML.replace(
                "snapshot_keep = 20", "snapshot_keep = 0"
            ),
            "empty model": DEFAULT_CONFIG_TOML.replace('model = "gpt-4o-mini"', 'model = ""'),
            "name not string": DEFAULT_CONFIG_TOML.replace(
                'api_key_env = "XIAOMAI_LLM_API_KEY"', "api_key_env = 5"
            ),
        }
        for label, text in cases.items():
            with self.subTest(label=label), self.assertRaises(ConfigError):
                parse_config(text)

    def test_required_env(self) -> None:
        with mock.patch.dict(os.environ, {"XM_TEST_KEY": "  value  "}):
            self.assertEqual(required_env("XM_TEST_KEY", "测试"), "value")
        with mock.patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(
            ConfigError, "XM_TEST_KEY"
        ):
            required_env("XM_TEST_KEY", "测试")

    def test_load_config_missing_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(ConfigError):
            load_config(Path(tmp) / "config.toml")


if __name__ == "__main__":
    unittest.main()
