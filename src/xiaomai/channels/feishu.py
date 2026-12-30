"""Feishu (Lark) custom-app webhook channel.

Protocol summary:
- Event subscription callback at ``POST /webhooks/feishu``.
- ``url_verification``: echo ``challenge`` after checking the verification token.
- Event v2: check ``header.token``; when ``encrypt_key`` is configured also verify
  ``X-Lark-Signature = sha256(timestamp + nonce + encrypt_key + raw_body)`` and
  that the request timestamp is within ±300 s, then decrypt ``{"encrypt": ...}``
  payloads (AES-256-CBC, optional ``cryptography``).
- Inbound events are deduplicated by ``event_id`` (bounded in-memory LRU), acknowledged
  immediately, and dispatched on a worker thread pool via the Feishu IM reply API.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from ..config import FeishuConfig, optional_env, required_env
from ..errors import ChannelError, HttpRequestError
from ..http import HttpClient
from ..util import truncate_chars
from .base import (
    InboundMessage,
    WebhookChannel,
    WebhookResponse,
    lower_headers,
    timestamp_within_window,
)

logger = logging.getLogger("xiaomai.channels.feishu")

_MENTION_RE = re.compile(r"@_user_\d+\s*")
_MAX_TEXT_CHARS = 8000
_SEEN_LIMIT = 2048
_SIGNATURE_MAX_AGE_S = 300


def _decrypt_feishu(encrypt_key: str, encrypted: str) -> bytes:
    """Decrypt a Feishu encrypted event payload (AES-256-CBC, PKCS#7)."""
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError as exc:
        raise ChannelError(
            "收到飞书加密事件，但未安装 cryptography：请安装 xiaomai[crypto] 或关闭事件加密"
        ) from exc
    try:
        raw = base64.b64decode(encrypted, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ChannelError("飞书加密事件不是合法 base64") from exc
    if len(raw) < 32:
        raise ChannelError("飞书加密事件长度不足")
    key = hashlib.sha256(encrypt_key.encode("utf-8")).digest()
    iv, ciphertext = raw[:16], raw[16:]
    try:
        decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        padded = decryptor.update(ciphertext) + decryptor.finalize()
    except ValueError as exc:
        raise ChannelError("飞书加密事件解密失败") from exc
    pad = padded[-1] if padded else 0
    if pad < 1 or pad > 16 or pad > len(padded):
        raise ChannelError("飞书加密事件填充非法")
    if any(byte != pad for byte in padded[-pad:]):
        raise ChannelError("飞书加密事件填充非法")
    return padded[:-pad]


class FeishuChannel(WebhookChannel):
    """Event-subscription webhook adapter for Feishu custom apps."""

    name = "feishu"

    def __init__(self, config: FeishuConfig, *, http: HttpClient | None = None) -> None:
        super().__init__()
        self.config = config
        self.http = http or HttpClient()
        self.app_id = required_env(config.app_id_env, "飞书应用 App ID")
        self.app_secret = required_env(config.app_secret_env, "飞书应用 App Secret")
        self.verification_token = required_env(
            config.verification_token_env, "飞书事件 Verification Token"
        )
        self.encrypt_key = optional_env(config.encrypt_key_env)
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="xiaomai-feishu")
        self._token = ""
        self._token_expires_at = 0.0
        self._token_lock = threading.Lock()
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._seen_lock = threading.Lock()

    # -- helpers -------------------------------------------------------------

    def _api_url(self, path: str) -> str:
        return self.config.api_base.rstrip("/") + path

    def _tenant_token(self) -> str:
        now = time.monotonic()
        with self._token_lock:
            if self._token and now < self._token_expires_at:
                return self._token
            try:
                response = self.http.request(
                    "POST",
                    self._api_url("/open-apis/auth/v3/tenant_access_token/internal"),
                    json_body={"app_id": self.app_id, "app_secret": self.app_secret},
                    timeout=15.0,
                )
            except HttpRequestError as exc:
                raise ChannelError(f"飞书获取 tenant_access_token 失败：{exc}") from exc
            if response.status != 200:
                raise ChannelError(f"飞书获取 tenant_access_token 失败：HTTP {response.status}")
            try:
                data = response.json()
            except HttpRequestError as exc:
                raise ChannelError("飞书 token 响应不是合法 JSON") from exc
            token = data.get("tenant_access_token") if isinstance(data, dict) else None
            if not isinstance(token, str) or not token or data.get("code", 0) != 0:
                raise ChannelError(
                    "飞书获取 tenant_access_token 失败："
                    f"code={data.get('code') if isinstance(data, dict) else '?'} "
                    f"msg={data.get('msg') if isinstance(data, dict) else '?'}"
                )
            expire = data.get("expire", 7200)
            if isinstance(expire, bool) or not isinstance(expire, int | float):
                expire = 7200
            self._token = token
            self._token_expires_at = now + max(60.0, float(expire) - 300.0)
            return self._token

    def _remember_event(self, key: str) -> bool:
        """Return False for a duplicate event key; keep at most ``_SEEN_LIMIT`` keys."""
        with self._seen_lock:
            if key in self._seen:
                return False
            self._seen[key] = None
            while len(self._seen) > _SEEN_LIMIT:
                self._seen.popitem(last=False)
            return True

    def _signature_ok(self, headers: dict[str, str], raw_body: str) -> bool:
        timestamp = headers.get("x-lark-request-timestamp", "")
        nonce = headers.get("x-lark-request-nonce", "")
        signature = headers.get("x-lark-signature", "")
        if not timestamp or not nonce or not signature:
            return False
        if not timestamp_within_window(timestamp, _SIGNATURE_MAX_AGE_S):
            return False
        content = timestamp + nonce + self.encrypt_key + raw_body
        expected = hashlib.sha256(content.encode("utf-8")).hexdigest()
        return hmac.compare_digest(expected, signature)

    def _verify_token(self, token: Any) -> bool:
        return isinstance(token, str) and hmac.compare_digest(token, self.verification_token)

    # -- webhook -------------------------------------------------------------

    def handle_http(
        self,
        method: str,
        headers: Mapping[str, str],
        body: bytes,
        query: Mapping[str, str] | None = None,
    ) -> WebhookResponse:
        if method.upper() != "POST":
            return WebhookResponse.json({"error": "method not allowed"}, status=405)
        lowered = lower_headers(headers)
        try:
            raw_body = body.decode("utf-8")
        except UnicodeDecodeError:
            return WebhookResponse.json({"error": "body must be utf-8"}, status=400)
        try:
            payload = json.loads(raw_body)
        except json.JSONDecodeError:
            return WebhookResponse.json({"error": "invalid json"}, status=400)
        if not isinstance(payload, dict):
            return WebhookResponse.json({"error": "invalid json"}, status=400)

        if self.encrypt_key and not self._signature_ok(lowered, raw_body):
            # Feishu signs the raw request body (the encrypted envelope when encrypted).
            return WebhookResponse.json({"error": "invalid signature"}, status=401)

        if "encrypt" in payload:
            if not self.encrypt_key:
                return WebhookResponse.json({"error": "encrypted event not configured"}, status=401)
            encrypted = payload.get("encrypt")
            if not isinstance(encrypted, str):
                return WebhookResponse.json({"error": "invalid encrypted payload"}, status=400)
            try:
                decrypted = _decrypt_feishu(self.encrypt_key, encrypted)
                raw_body = decrypted.decode("utf-8")
                payload = json.loads(raw_body)
            except (ChannelError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                logger.error("feishu encrypted event could not be decoded: %s", exc)
                return WebhookResponse.json({"error": "decrypt failed"}, status=400)
            if not isinstance(payload, dict):
                return WebhookResponse.json({"error": "invalid encrypted payload"}, status=400)

        if payload.get("type") == "url_verification":
            if not self._verify_token(payload.get("token")):
                return WebhookResponse.json({"error": "invalid token"}, status=401)
            challenge = payload.get("challenge")
            if not isinstance(challenge, str):
                return WebhookResponse.json({"error": "missing challenge"}, status=400)
            return WebhookResponse.json({"challenge": challenge})

        header = payload.get("header")
        if not isinstance(header, dict):
            return WebhookResponse.json({"error": "missing header"}, status=400)
        if not self._verify_token(header.get("token")):
            return WebhookResponse.json({"error": "invalid token"}, status=401)
        if header.get("event_type") != "im.message.receive_v1":
            return WebhookResponse.json({"code": 0})

        inbound = self._parse_message_event(payload.get("event"))
        if inbound is None:
            return WebhookResponse.json({"code": 0})
        dedupe_key = header.get("event_id") or inbound.message_id or ""
        if isinstance(dedupe_key, str) and dedupe_key and not self._remember_event(dedupe_key):
            return WebhookResponse.json({"code": 0})
        self._executor.submit(self._process, inbound)
        return WebhookResponse.json({"code": 0})

    @staticmethod
    def _parse_message_event(event: Any) -> InboundMessage | None:
        if not isinstance(event, dict):
            return None
        sender = event.get("sender")
        message = event.get("message")
        if not isinstance(sender, dict) or not isinstance(message, dict):
            return None
        if sender.get("sender_type") != "user":
            return None
        if message.get("message_type") != "text":
            return None
        raw_content = message.get("content")
        try:
            content = json.loads(raw_content) if isinstance(raw_content, str) else {}
        except json.JSONDecodeError:
            return None
        text = content.get("text") if isinstance(content, dict) else None
        if not isinstance(text, str):
            return None
        text = _MENTION_RE.sub("", text).strip()
        if not text:
            return None
        sender_id = sender.get("sender_id")
        open_id = sender_id.get("open_id") if isinstance(sender_id, dict) else None
        chat_id = message.get("chat_id") or open_id
        message_id = message.get("message_id")
        if not isinstance(chat_id, str) or not chat_id:
            return None
        return InboundMessage(
            channel="feishu",
            message_id=message_id if isinstance(message_id, str) else "",
            chat_id=chat_id,
            user_id=open_id if isinstance(open_id, str) else "",
            text=text,
        )

    def _process(self, inbound: InboundMessage) -> None:
        dispatcher = self.dispatcher
        if dispatcher is None:
            logger.warning("feishu channel has no dispatcher; dropping message")
            return
        try:
            reply = dispatcher(inbound)
            if reply:
                self.send(inbound, reply)
        except Exception:
            logger.exception("feishu message processing failed")

    # -- sending -------------------------------------------------------------

    def send(self, inbound: InboundMessage, text: str) -> None:
        token = self._tenant_token()
        body_text = truncate_chars(text, _MAX_TEXT_CHARS)
        content = json.dumps({"text": body_text}, ensure_ascii=False)
        if inbound.message_id:
            url = self._api_url(f"/open-apis/im/v1/messages/{inbound.message_id}/reply")
            payload: dict[str, Any] = {"msg_type": "text", "content": content}
        else:
            url = self._api_url("/open-apis/im/v1/messages?receive_id_type=chat_id")
            payload = {
                "receive_id": inbound.chat_id,
                "msg_type": "text",
                "content": content,
            }
        try:
            response = self.http.request(
                "POST",
                url,
                headers={"Authorization": f"Bearer {token}"},
                json_body=payload,
                timeout=15.0,
            )
        except HttpRequestError as exc:
            raise ChannelError(f"飞书发送消息失败：{exc}") from exc
        if response.status != 200:
            raise ChannelError(f"飞书发送消息失败：HTTP {response.status}")
        try:
            data = response.json()
        except HttpRequestError as exc:
            raise ChannelError("飞书发送消息响应不是合法 JSON") from exc
        if not isinstance(data, dict) or data.get("code", -1) != 0:
            code = data.get("code") if isinstance(data, dict) else "?"
            message = data.get("msg") if isinstance(data, dict) else "?"
            raise ChannelError(f"飞书发送消息失败：code={code} msg={message}")

    def close(self) -> None:
        self._executor.shutdown(wait=True)
