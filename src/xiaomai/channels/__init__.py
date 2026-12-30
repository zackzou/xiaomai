"""Channel adapters for Feishu and WeChat Official Account."""

from __future__ import annotations

from .base import InboundMessage, WebhookChannel, WebhookResponse
from .feishu import FeishuChannel
from .wechat import WeChatChannel

__all__ = [
    "FeishuChannel",
    "InboundMessage",
    "WeChatChannel",
    "WebhookChannel",
    "WebhookResponse",
]
