"""Shared test helpers: temporary instances, scripted LLM and fake HTTP."""

from __future__ import annotations

import copy
import json
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from xiaomai.domain import init_instance
from xiaomai.http import HttpResponse
from xiaomai.llm import LLMResponse, ToolCall
from xiaomai.runtime import Runtime

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_DOMAIN = REPO_ROOT / "examples" / "domains" / "ic-materials" / "domain.toml"


def make_instance(tmp: str | Path, name: str = "inst") -> Path:
    """Initialize a fresh instance from the example domain under ``tmp``."""
    home = Path(tmp) / name
    init_instance(home, EXAMPLE_DOMAIN)
    return home


def rewrite_config(home: Path, replacements: dict[str, str]) -> None:
    """Patch the generated config.toml by exact string replacement."""
    path = home / "config.toml"
    text = path.read_text(encoding="utf-8")
    for old, new in replacements.items():
        if old not in text:
            raise AssertionError(f"config template does not contain {old!r}")
        text = text.replace(old, new, 1)
    path.write_text(text, encoding="utf-8")


def json_response(data: Any, status: int = 200) -> HttpResponse:
    return HttpResponse(
        status=status,
        headers={"content-type": "application/json; charset=utf-8"},
        body=json.dumps(data, ensure_ascii=False).encode("utf-8"),
    )


class FakeHttp:
    """Records requests and delegates responses to a handler."""

    def __init__(self, handler: Callable[[dict[str, Any]], HttpResponse]) -> None:
        self.handler = handler
        self.calls: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: Any = None,
        data: bytes | None = None,
        timeout: float = 30.0,
    ) -> HttpResponse:
        call = {
            "method": method,
            "url": url,
            "headers": dict(headers or {}),
            "json_body": copy.deepcopy(json_body),
            "data": data,
            "timeout": timeout,
        }
        with self._lock:
            self.calls.append(call)
        return self.handler(call)


class FakeLLM:
    """Scripted LLM: pops responses in order; thread-safe for auto-evolution tests."""

    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        json_mode: bool = False,
    ) -> LLMResponse:
        snapshot = {
            "messages": copy.deepcopy(messages),
            "tools": copy.deepcopy(tools),
            "temperature": temperature,
            "max_tokens": max_tokens,
            "json_mode": json_mode,
        }
        with self._lock:
            self.calls.append(snapshot)
            if not self._responses:
                raise AssertionError("FakeLLM ran out of scripted responses")
            nxt = self._responses.pop(0)
        if callable(nxt):
            return nxt(messages, tools)
        if isinstance(nxt, LLMResponse):
            return nxt
        return LLMResponse(content=str(nxt))


def tool_call(name: str, arguments: dict[str, Any], call_id: str = "call_1") -> LLMResponse:
    return LLMResponse(
        content="",
        tool_calls=(
            ToolCall(id=call_id, name=name, arguments=json.dumps(arguments, ensure_ascii=False)),
        ),
    )


def open_runtime(home: str | Path, *, llm: Any = None, http: Any = None) -> Runtime:
    return Runtime.open(home, llm=llm, http=http)
