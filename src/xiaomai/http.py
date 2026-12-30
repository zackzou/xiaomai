"""Minimal HTTP client on top of ``urllib.request``.

Non-2xx responses are returned as ``HttpResponse`` (not raised) so callers can decide
how to map them; connection failures raise ``HttpRequestError``. Tests inject a fake
object exposing the same ``request`` method.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from . import __version__
from .errors import HttpRequestError


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""

    def json(self) -> Any:
        """Parse the body as JSON or raise ``HttpRequestError``."""
        try:
            return json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HttpRequestError(f"响应不是合法 JSON（HTTP {self.status}）") from exc

    def text(self) -> str:
        """Decode the body as UTF-8 text, replacing invalid bytes."""
        return self.body.decode("utf-8", errors="replace")


class HttpClient:
    """Thin synchronous HTTP client with an injectable-for-tests interface."""

    def __init__(self, user_agent: str | None = None) -> None:
        self.user_agent = user_agent or f"xiaomai/{__version__}"

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json_body: Any = None,
        data: bytes | None = None,
        timeout: float = 30.0,
    ) -> HttpResponse:
        """Send a request and return status, lowercase headers and body bytes."""
        request_headers = {"User-Agent": self.user_agent}
        if headers:
            request_headers.update(headers)
        payload = data
        if json_body is not None:
            payload = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            request_headers.setdefault("Content-Type", "application/json; charset=utf-8")
        request = urllib.request.Request(
            url, data=payload, headers=request_headers, method=method.upper()
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return HttpResponse(
                    status=response.status,
                    headers={key.lower(): value for key, value in response.headers.items()},
                    body=response.read(),
                )
        except urllib.error.HTTPError as exc:
            body = exc.read() if exc.fp is not None else b""
            headers_out = (
                {key.lower(): value for key, value in exc.headers.items()} if exc.headers else {}
            )
            return HttpResponse(status=exc.code, headers=headers_out, body=body)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise HttpRequestError(f"HTTP 请求失败：{type(exc).__name__}: {exc}") from exc
