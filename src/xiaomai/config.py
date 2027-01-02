"""Configuration loading and environment variable helpers.

Secrets never live in config files: ``config.toml`` stores only the *names* of the
environment variables that hold them, resolved lazily where they are needed.
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import ConfigError

DEFAULT_CONFIG_TOML = """\
# xiaomai 运行配置（可修改；领域宪章在 domain.toml 中，初始化后不可修改）
# 密钥只写环境变量名，不把真实密钥写进本文件。

[llm]
provider = "openai-compatible"
base_url = "https://api.openai.com/v1"
model = "gpt-4o-mini"
api_key_env = "XIAOMAI_LLM_API_KEY"
temperature = 0.3
max_tokens = 2000
timeout_s = 60
json_mode = false

[agent]
history_messages = 20
max_tool_rounds = 4

[evolution]
auto = false
every_turns = 6
max_transcript_messages = 60
snapshot_keep = 20
# eval_set = "evals/golden.jsonl"   # 可选：自动进化评测门（相对实例根目录）

[server]
host = "127.0.0.1"
port = 8765

[channels.feishu]
enabled = false
app_id_env = "FEISHU_APP_ID"
app_secret_env = "FEISHU_APP_SECRET"
verification_token_env = "FEISHU_VERIFICATION_TOKEN"
encrypt_key_env = "FEISHU_ENCRYPT_KEY"

[channels.wechat]
enabled = false
token_env = "WECHAT_TOKEN"
app_id_env = "WECHAT_APP_ID"
app_secret_env = "WECHAT_APP_SECRET"
reply_timeout_s = 4.0

[channels.weixin]
enabled = false
token_env = "WEIXIN_TOKEN"
base_url_env = "WEIXIN_BASE_URL"
account_id_env = "WEIXIN_ACCOUNT_ID"
allowed_users_env = "WEIXIN_ALLOWED_USERS"
poll_timeout_s = 35.0
"""


def required_env(name: str, purpose: str) -> str:
    """Read a required environment variable or raise ``ConfigError``."""
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigError(f"缺少环境变量 {name}（{purpose}）")
    return value


def optional_env(name: str) -> str:
    """Read an optional environment variable (empty string when unset)."""
    return os.environ.get(name, "").strip()


def _table(data: Mapping[str, Any], key: str, full_name: str = "") -> Mapping[str, Any]:
    value = data.get(key, {})
    label = full_name or key
    if not isinstance(value, Mapping):
        raise ConfigError(f"配置项 {label} 必须是表（table）")
    return value


def _get_str(data: Mapping[str, Any], key: str, default: str, full: str) -> str:
    value = data.get(key, default)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"配置项 {full}.{key} 必须是非空字符串")
    return value.strip()


def _get_bool(data: Mapping[str, Any], key: str, default: bool, full: str) -> bool:
    value = data.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f"配置项 {full}.{key} 必须是布尔值（true/false）")
    return value


def _get_int(
    data: Mapping[str, Any], key: str, default: int, full: str, *, minimum: int | None = None
) -> int:
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"配置项 {full}.{key} 必须是整数")
    if minimum is not None and value < minimum:
        raise ConfigError(f"配置项 {full}.{key} 不能小于 {minimum}")
    return value


def _get_float(
    data: Mapping[str, Any],
    key: str,
    default: float,
    full: str,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float:
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ConfigError(f"配置项 {full}.{key} 必须是数字")
    number = float(value)
    if minimum is not None and number < minimum:
        raise ConfigError(f"配置项 {full}.{key} 不能小于 {minimum}")
    if maximum is not None and number > maximum:
        raise ConfigError(f"配置项 {full}.{key} 不能大于 {maximum}")
    return number


@dataclass(frozen=True)
class LLMConfig:
    provider: str = "openai-compatible"
    base_url: str = "https://api.openai.com/v1"
    model: str = "gpt-4o-mini"
    api_key_env: str = "XIAOMAI_LLM_API_KEY"
    temperature: float = 0.3
    max_tokens: int = 2000
    timeout_s: float = 60.0
    json_mode: bool = False

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LLMConfig:
        full = "llm"
        return cls(
            provider=_get_str(data, "provider", "openai-compatible", full),
            base_url=_get_str(data, "base_url", "https://api.openai.com/v1", full),
            model=_get_str(data, "model", "gpt-4o-mini", full),
            api_key_env=_get_str(data, "api_key_env", "XIAOMAI_LLM_API_KEY", full),
            temperature=_get_float(data, "temperature", 0.3, full, minimum=0.0, maximum=2.0),
            max_tokens=_get_int(data, "max_tokens", 2000, full, minimum=64),
            timeout_s=_get_float(data, "timeout_s", 60.0, full, minimum=1.0),
            json_mode=_get_bool(data, "json_mode", False, full),
        )


@dataclass(frozen=True)
class AgentConfig:
    history_messages: int = 20
    max_tool_rounds: int = 4

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AgentConfig:
        full = "agent"
        return cls(
            history_messages=_get_int(data, "history_messages", 20, full, minimum=0),
            max_tool_rounds=_get_int(data, "max_tool_rounds", 4, full, minimum=1),
        )


@dataclass(frozen=True)
class EvolveConfig:
    auto: bool = False
    every_turns: int = 6
    max_transcript_messages: int = 60
    snapshot_keep: int = 20
    eval_set: str = ""

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EvolveConfig:
        full = "evolution"
        eval_set = data.get("eval_set", "")
        if not isinstance(eval_set, str):
            raise ConfigError("配置项 evolution.eval_set 必须是字符串")
        return cls(
            auto=_get_bool(data, "auto", False, full),
            every_turns=_get_int(data, "every_turns", 6, full, minimum=1),
            max_transcript_messages=_get_int(
                data, "max_transcript_messages", 60, full, minimum=1
            ),
            snapshot_keep=_get_int(data, "snapshot_keep", 20, full, minimum=1),
            eval_set=eval_set.strip(),
        )


@dataclass(frozen=True)
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 8765

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ServerConfig:
        full = "server"
        port = _get_int(data, "port", 8765, full, minimum=0)
        if port > 65535:
            raise ConfigError("配置项 server.port 不能大于 65535")
        return cls(host=_get_str(data, "host", "127.0.0.1", full), port=port)


@dataclass(frozen=True)
class FeishuConfig:
    enabled: bool = False
    app_id_env: str = "FEISHU_APP_ID"
    app_secret_env: str = "FEISHU_APP_SECRET"
    verification_token_env: str = "FEISHU_VERIFICATION_TOKEN"
    encrypt_key_env: str = "FEISHU_ENCRYPT_KEY"
    api_base: str = "https://open.feishu.cn"

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FeishuConfig:
        full = "channels.feishu"
        return cls(
            enabled=_get_bool(data, "enabled", False, full),
            app_id_env=_get_str(data, "app_id_env", "FEISHU_APP_ID", full),
            app_secret_env=_get_str(data, "app_secret_env", "FEISHU_APP_SECRET", full),
            verification_token_env=_get_str(
                data, "verification_token_env", "FEISHU_VERIFICATION_TOKEN", full
            ),
            encrypt_key_env=_get_str(data, "encrypt_key_env", "FEISHU_ENCRYPT_KEY", full),
            api_base=_get_str(data, "api_base", "https://open.feishu.cn", full),
        )


@dataclass(frozen=True)
class WeChatConfig:
    enabled: bool = False
    token_env: str = "WECHAT_TOKEN"
    app_id_env: str = "WECHAT_APP_ID"
    app_secret_env: str = "WECHAT_APP_SECRET"
    reply_timeout_s: float = 4.0
    api_base: str = "https://api.weixin.qq.com"

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WeChatConfig:
        full = "channels.wechat"
        return cls(
            enabled=_get_bool(data, "enabled", False, full),
            token_env=_get_str(data, "token_env", "WECHAT_TOKEN", full),
            app_id_env=_get_str(data, "app_id_env", "WECHAT_APP_ID", full),
            app_secret_env=_get_str(data, "app_secret_env", "WECHAT_APP_SECRET", full),
            reply_timeout_s=_get_float(
                data, "reply_timeout_s", 4.0, full, minimum=0.1, maximum=15.0
            ),
            api_base=_get_str(data, "api_base", "https://api.weixin.qq.com", full),
        )


@dataclass(frozen=True)
class WeixinConfig:
    """Tencent iLink Bot (个人微信) long-poll channel configuration."""

    enabled: bool = False
    token_env: str = "WEIXIN_TOKEN"
    base_url_env: str = "WEIXIN_BASE_URL"
    account_id_env: str = "WEIXIN_ACCOUNT_ID"
    allowed_users_env: str = "WEIXIN_ALLOWED_USERS"
    poll_timeout_s: float = 35.0

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WeixinConfig:
        full = "channels.weixin"
        return cls(
            enabled=_get_bool(data, "enabled", False, full),
            token_env=_get_str(data, "token_env", "WEIXIN_TOKEN", full),
            base_url_env=_get_str(data, "base_url_env", "WEIXIN_BASE_URL", full),
            account_id_env=_get_str(data, "account_id_env", "WEIXIN_ACCOUNT_ID", full),
            allowed_users_env=_get_str(
                data, "allowed_users_env", "WEIXIN_ALLOWED_USERS", full
            ),
            poll_timeout_s=_get_float(
                data, "poll_timeout_s", 35.0, full, minimum=0.1, maximum=600.0
            ),
        )


@dataclass(frozen=True)
class ChannelsConfig:
    feishu: FeishuConfig = field(default_factory=FeishuConfig)
    wechat: WeChatConfig = field(default_factory=WeChatConfig)
    weixin: WeixinConfig = field(default_factory=WeixinConfig)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ChannelsConfig:
        return cls(
            feishu=FeishuConfig.from_dict(_table(data, "feishu", "channels.feishu")),
            wechat=WeChatConfig.from_dict(_table(data, "wechat", "channels.wechat")),
            weixin=WeixinConfig.from_dict(_table(data, "weixin", "channels.weixin")),
        )


@dataclass(frozen=True)
class Config:
    llm: LLMConfig = field(default_factory=LLMConfig)
    agent: AgentConfig = field(default_factory=AgentConfig)
    evolution: EvolveConfig = field(default_factory=EvolveConfig)
    server: ServerConfig = field(default_factory=ServerConfig)
    channels: ChannelsConfig = field(default_factory=ChannelsConfig)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Config:
        if not isinstance(data, Mapping):
            raise ConfigError("配置文件顶层必须是 TOML 表")
        return cls(
            llm=LLMConfig.from_dict(_table(data, "llm")),
            agent=AgentConfig.from_dict(_table(data, "agent")),
            evolution=EvolveConfig.from_dict(_table(data, "evolution")),
            server=ServerConfig.from_dict(_table(data, "server")),
            channels=ChannelsConfig.from_dict(_table(data, "channels")),
        )


def parse_config(text: str) -> Config:
    """Parse ``config.toml`` text into a validated ``Config``."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"配置文件不是合法 TOML：{exc}") from exc
    return Config.from_dict(data)


def load_config(path: Path) -> Config:
    """Read and validate the instance's ``config.toml``."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"无法读取配置文件 {path}：{exc}") from exc
    return parse_config(text)
