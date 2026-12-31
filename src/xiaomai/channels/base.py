"""Channel abstraction: normalized inbound messages and webhook responses."""

from __future__ import annotations

import json
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any


@dataclass
class InboundMessage:
    channel: str
    message_id: str
    chat_id: str
    user_id: str
    text: str


@dataclass
class WebhookResponse:
    status: int = 200
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""

    @classmethod
    def json(cls, data: Any, status: int = 200) -> WebhookResponse:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        return cls(
            status=status,
            headers={"Content-Type": "application/json; charset=utf-8"},
            body=body,
        )

    @classmethod
    def text(
        cls, value: str, status: int = 200, content_type: str = "text/plain; charset=utf-8"
    ) -> WebhookResponse:
        return cls(
            status=status,
            headers={"Content-Type": content_type},
            body=value.encode("utf-8"),
        )

    @classmethod
    def xml(cls, value: str, status: int = 200) -> WebhookResponse:
        return cls.text(value, status=status, content_type="application/xml; charset=utf-8")


def lower_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Return request headers with lowercase names."""
    return {str(key).lower(): str(value) for key, value in headers.items()}


def timestamp_within_window(timestamp: str, max_age_s: int, *, now: float | None = None) -> bool:
    """Return True when ``timestamp`` is an integer within ``max_age_s`` seconds of now."""
    try:
        value = int(timestamp)
    except (TypeError, ValueError):
        return False
    current = time.time() if now is None else now
    return abs(current - value) <= max_age_s


class WebhookChannel(ABC):
    """A channel that receives inbound messages over HTTP webhooks.

    The HTTP server sets ``dispatcher`` to a callable that turns an ``InboundMessage``
    into reply text (normally ``Runtime.handle_message``). Channels never import the
    agent or runtime directly.
    """

    name: str = ""

    def __init__(self) -> None:
        self.dispatcher: Callable[[InboundMessage], str] | None = None

    @abstractmethod
    def handle_http(
        self,
        method: str,
        headers: Mapping[str, str],
        body: bytes,
        query: Mapping[str, str] | None = None,
    ) -> WebhookResponse:
        """Handle one HTTP request for this channel's webhook path."""

    @abstractmethod
    def send(self, inbound: InboundMessage, text: str) -> None:
        """Send a reply message back to the channel."""

    def start(self) -> None:
        """Start optional background workers (idempotent)."""
        return None

    def close(self) -> None:
        """Release any worker threads; idempotent."""
        return None
