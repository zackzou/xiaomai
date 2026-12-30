"""OpenAI-compatible Chat Completions client (stdlib only).

The API key is resolved from the environment variable named in config at call time,
so ``status`` and other read-only commands work without any key configured.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Protocol

from .config import LLMConfig, required_env
from .errors import ConfigError, HttpRequestError, LLMError
from .http import HttpClient


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: str


@dataclass(frozen=True)
class LLMResponse:
    content: str
    tool_calls: tuple[ToolCall, ...] = ()


class LLM(Protocol):
    """Chat model interface; the agent and evolution engine depend only on this."""

    def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        json_mode: bool = False,
    ) -> LLMResponse: ...


def _brief(text: str, limit: int = 300) -> str:
    return " ".join(text.split())[:limit]


class OpenAICompatLLM:
    """Calls ``POST {base_url}/chat/completions`` with an OpenAI-style payload."""

    def __init__(self, config: LLMConfig, http: HttpClient | None = None) -> None:
        if config.provider != "openai-compatible":
            raise ConfigError(
                f"不支持的 llm.provider：{config.provider}（目前仅支持 openai-compatible）"
            )
        self.config = config
        self.http = http or HttpClient()

    @classmethod
    def from_config(cls, config: LLMConfig, http: HttpClient | None = None) -> OpenAICompatLLM:
        return cls(config, http=http)

    def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        json_mode: bool = False,
    ) -> LLMResponse:
        api_key = required_env(self.config.api_key_env, "LLM 模型密钥")
        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": messages,
            "temperature": self.config.temperature if temperature is None else temperature,
            "max_tokens": self.config.max_tokens if max_tokens is None else max_tokens,
        }
        if tools:
            payload["tools"] = tools
        if json_mode or self.config.json_mode:
            payload["response_format"] = {"type": "json_object"}
        url = self.config.base_url.rstrip("/") + "/chat/completions"
        try:
            response = self.http.request(
                "POST",
                url,
                headers={"Authorization": f"Bearer {api_key}"},
                json_body=payload,
                timeout=self.config.timeout_s,
            )
        except HttpRequestError as exc:
            raise LLMError(f"LLM 请求失败：{exc}") from exc
        if not 200 <= response.status < 300:
            raise LLMError(f"LLM 返回 HTTP {response.status}：{_brief(response.text())}")
        try:
            data = response.json()
        except HttpRequestError as exc:
            raise LLMError(f"LLM 响应无法解析：{exc}") from exc
        return self._parse(data)

    @staticmethod
    def _parse(data: Any) -> LLMResponse:
        if not isinstance(data, dict):
            raise LLMError("LLM 响应结构错误：顶层不是对象")
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LLMError("LLM 响应缺少 choices")
        first = choices[0] if isinstance(choices[0], dict) else {}
        message = first.get("message")
        if not isinstance(message, dict):
            raise LLMError("LLM 响应缺少 message")
        raw_content = message.get("content")
        content = raw_content.strip() if isinstance(raw_content, str) else ""
        tool_calls: list[ToolCall] = []
        raw_calls = message.get("tool_calls") or []
        if not isinstance(raw_calls, list):
            raise LLMError("LLM 响应中的 tool_calls 结构错误")
        for index, raw_call in enumerate(raw_calls):
            if not isinstance(raw_call, dict):
                raise LLMError("LLM 响应中的 tool_call 不是对象")
            function = raw_call.get("function")
            if not isinstance(function, dict):
                raise LLMError("LLM 响应中的 tool_call 缺少 function")
            name = function.get("name")
            if not isinstance(name, str) or not name:
                raise LLMError("LLM 响应中的 tool_call 缺少 name")
            raw_arguments = function.get("arguments", "{}")
            arguments = (
                raw_arguments
                if isinstance(raw_arguments, str)
                else json.dumps(raw_arguments, ensure_ascii=False)
            )
            call_id = raw_call.get("id")
            tool_calls.append(
                ToolCall(
                    id=call_id if isinstance(call_id, str) and call_id else f"call_{index}",
                    name=name,
                    arguments=arguments,
                )
            )
        return LLMResponse(content=content, tool_calls=tuple(tool_calls))
