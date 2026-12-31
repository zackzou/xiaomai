"""Tencent iLink Bot (个人微信) long-poll channel.

The bot polls ``ilink/bot/getupdates`` and answers through ``ilink/bot/sendmessage``.
Every outbound reply echoes the peer's latest ``context_token``. Credentials and
state stay inside the instance directory; the channel never reads another profile.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..config import WeixinConfig, optional_env, required_env
from ..errors import ChannelError, HttpRequestError
from ..http import HttpClient
from ..util import truncate_utf8
from .base import InboundMessage, WebhookChannel, WebhookResponse

logger = logging.getLogger("xiaomai.channels.weixin")

_ILINK_APP_ID = "bot"
_ILINK_CLIENT_VERSION = str((2 << 16) | (2 << 8))
_CHANNEL_VERSION = "2.2.0"
_EP_GET_UPDATES = "ilink/bot/getupdates"
_EP_SEND_MESSAGE = "ilink/bot/sendmessage"
_ITEM_TEXT = 1
_MSG_TYPE_BOT = 2
_MSG_STATE_FINISH = 2
_MAX_TEXT_BYTES = 1800
_SEEN_LIMIT = 2048
_RETRY_DELAY_S = 2.0
_BACKOFF_DELAY_S = 30.0
_MAX_CONSECUTIVE_FAILURES = 3


def _split_text(text: str) -> list[str]:
    """Split text into chunks that fit the iLink text item byte budget."""
    if not text.strip():
        return []
    chunks: list[str] = []
    current = ""
    for char in text:
        candidate = current + char
        if current and len(candidate.encode("utf-8")) > _MAX_TEXT_BYTES:
            chunks.append(current)
            current = char
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def _extract_text(item_list: Any) -> str:
    """Return the first text item, including quoted-message context."""
    if not isinstance(item_list, list):
        return ""
    for item in item_list:
        if not isinstance(item, dict) or item.get("type") != _ITEM_TEXT:
            continue
        text_item = item.get("text_item")
        text = text_item.get("text") if isinstance(text_item, dict) else ""
        text = str(text or "")
        ref = item.get("ref_msg")
        if isinstance(ref, dict):
            ref_item = ref.get("message_item")
            if isinstance(ref_item, dict) and ref_item:
                title = str(ref.get("title") or "").strip()
                prefix = f"[引用: {title}]" if title else "[引用]"
                return f"{prefix}\n{text}".strip()
        return text
    return ""


class WeixinChannel(WebhookChannel):
    """Long-poll adapter for Tencent's iLink Bot (personal Weixin) API."""

    name = "weixin"

    def __init__(
        self,
        config: WeixinConfig,
        *,
        home: Path,
        http: HttpClient | None = None,
    ) -> None:
        super().__init__()
        self.config = config
        self.home = Path(home)
        self.http = http or HttpClient()
        self.token = required_env(config.token_env, "iLink Bot Token")
        self.base_url = required_env(config.base_url_env, "iLink Bot Base URL").rstrip("/")
        self.account_id = optional_env(config.account_id_env)
        raw_allowed = optional_env(config.allowed_users_env)
        self.allowed_users = {
            item.strip() for item in raw_allowed.replace("\n", ",").split(",") if item.strip()
        }
        self.state_dir = self.home / "weixin"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._sync_path = self.state_dir / "sync.json"
        self._tokens_path = self.state_dir / "context-tokens.json"
        self._sync_buf = self._load_sync_buf()
        self._tokens = self._load_tokens()
        self._tokens_lock = threading.Lock()
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._seen_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # -- state ---------------------------------------------------------------

    def _read_json(self, path: Path, default: Any) -> Any:
        try:
            return json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError, TypeError):
            return default

    def _write_json(self, path: Path, payload: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(path.suffix + ".tmp")
        temp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        with open(temp, "rb") as handle:
            os.fsync(handle.fileno())
        os.chmod(temp, 0o600)
        os.replace(temp, path)

    def _load_sync_buf(self) -> str:
        data = self._read_json(self._sync_path, {})
        if isinstance(data, dict):
            value = data.get("get_updates_buf", "")
            return value if isinstance(value, str) else ""
        return ""

    def _load_tokens(self) -> dict[str, str]:
        data = self._read_json(self._tokens_path, {})
        if not isinstance(data, dict):
            return {}
        return {str(key): str(value) for key, value in data.items() if value}

    def _context_token(self, user_id: str) -> str:
        with self._tokens_lock:
            return self._tokens.get(user_id, "")

    def _remember_context_token(self, user_id: str, token: str) -> None:
        if not user_id or not token:
            return
        with self._tokens_lock:
            if self._tokens.get(user_id) == token:
                return
            self._tokens[user_id] = token
            self._write_json(self._tokens_path, self._tokens)

    def _remember_message(self, key: str) -> bool:
        if not key:
            return True
        with self._seen_lock:
            if key in self._seen:
                return False
            self._seen[key] = None
            while len(self._seen) > _SEEN_LIMIT:
                self._seen.popitem(last=False)
            return True

    def _allowed(self, sender_id: str) -> bool:
        return not self.allowed_users or sender_id in self.allowed_users

    # -- iLink API -----------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        uin = base64.b64encode(
            str(int.from_bytes(os.urandom(4), "big")).encode("utf-8")
        ).decode("ascii")
        return {
            "Content-Type": "application/json",
            "AuthorizationType": "ilink_bot_token",
            "X-WECHAT-UIN": uin,
            "iLink-App-Id": _ILINK_APP_ID,
            "iLink-App-ClientVersion": _ILINK_CLIENT_VERSION,
            "Authorization": f"Bearer {self.token}",
        }

    def _post(self, endpoint: str, payload: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        body = {**payload, "base_info": {"channel_version": _CHANNEL_VERSION}}
        try:
            response = self.http.request(
                "POST",
                f"{self.base_url}/{endpoint}",
                headers=self._headers(),
                json_body=body,
                timeout=timeout,
            )
        except HttpRequestError as exc:
            raise ChannelError(f"iLink 请求失败：{exc}") from exc
        if response.status != 200:
            raise ChannelError(f"iLink HTTP {response.status}：{endpoint}")
        try:
            data = response.json()
        except HttpRequestError as exc:
            raise ChannelError("iLink 响应不是合法 JSON") from exc
        if not isinstance(data, dict):
            raise ChannelError("iLink 响应结构异常")
        return data

    def _get_updates(self, sync_buf: str) -> dict[str, Any]:
        try:
            return self._post(
                _EP_GET_UPDATES,
                {"get_updates_buf": sync_buf},
                timeout=self.config.poll_timeout_s + 5.0,
            )
        except ChannelError as exc:
            message = str(exc).lower()
            if "timed out" in message or "timeout" in message:
                return {"ret": 0, "msgs": [], "get_updates_buf": sync_buf}
            raise

    def _send_text(self, to_user: str, text: str) -> None:
        chunks = _split_text(text)
        if not chunks:
            return
        for chunk in chunks:
            self._send_chunk(to_user, chunk)

    def _send_chunk(self, to_user: str, text: str) -> None:
        context_token = self._context_token(to_user)
        for attempt in range(2):
            message: dict[str, Any] = {
                "from_user_id": "",
                "to_user_id": to_user,
                "client_id": uuid.uuid4().hex,
                "message_type": _MSG_TYPE_BOT,
                "message_state": _MSG_STATE_FINISH,
                "item_list": [{"type": _ITEM_TEXT, "text_item": {"text": text}}],
            }
            if context_token:
                message["context_token"] = context_token
            response = self._post(
                _EP_SEND_MESSAGE, {"msg": message}, timeout=15.0
            )
            ret = response.get("ret", 0)
            errcode = response.get("errcode", 0)
            if ret in (0, None) and errcode in (0, None):
                return
            if attempt == 0 and context_token:
                # Stale tokens are retried once without the token, matching iLink SDK.
                context_token = ""
                continue
            raise ChannelError(
                f"iLink sendmessage 失败：ret={ret} errcode={errcode} "
                f"errmsg={response.get('errmsg', '')}"
            )

    # -- inbound -------------------------------------------------------------

    def _process_message(self, message: dict[str, Any]) -> None:
        sender_id = str(message.get("from_user_id") or "").strip()
        message_id = str(message.get("message_id") or "").strip()
        if not sender_id or sender_id == self.account_id:
            return
        if not self._remember_message(message_id):
            return
        context_token = str(message.get("context_token") or "").strip()
        self._remember_context_token(sender_id, context_token)
        if not self._allowed(sender_id):
            logger.info("weixin: ignored sender outside allowed list")
            return
        text = _extract_text(message.get("item_list"))
        if not text.strip():
            self._reply_media_hint(sender_id)
            return
        if message_id:
            fingerprint = hashlib.md5(
                f"{sender_id}:{text}".encode("utf-8", "replace")
            ).hexdigest()
            if not self._remember_message(f"content:{fingerprint}"):
                return
        inbound = InboundMessage(
            channel=self.name,
            message_id=message_id or uuid.uuid4().hex,
            chat_id=sender_id,
            user_id=sender_id,
            text=text,
        )
        dispatcher = self.dispatcher
        if dispatcher is None:
            return
        try:
            reply = dispatcher(inbound)
        except Exception:
            logger.exception("weixin dispatcher failed")
            reply = "抱歉，我这会儿有点卡住了，请稍后再发一次。"
        reply = truncate_utf8(reply or "", _MAX_TEXT_BYTES * 4)
        if reply.strip():
            self._send_text(sender_id, reply)

    def _reply_media_hint(self, sender_id: str) -> None:
        try:
            self._send_text(sender_id, "我目前只能读懂文字消息，请把题目打成文字发给我。")
        except ChannelError:
            logger.warning("weixin: failed to send media hint")

    def poll_once(self) -> bool:
        """Run one long-poll cycle; return True when the cursor moved."""
        response = self._get_updates(self._sync_buf)
        ret = response.get("ret", 0)
        errcode = response.get("errcode", 0)
        if ret not in (0, None) or errcode not in (0, None):
            raise ChannelError(
                f"iLink getupdates 失败：ret={ret} errcode={errcode} "
                f"errmsg={response.get('errmsg', '')}"
            )
        for message in response.get("msgs") or []:
            if isinstance(message, dict):
                self._process_message(message)
        new_buf = response.get("get_updates_buf")
        if isinstance(new_buf, str) and new_buf and new_buf != self._sync_buf:
            self._sync_buf = new_buf
            self._write_json(self._sync_path, {"get_updates_buf": new_buf})
            return True
        return False

    # -- polling thread ------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._poll_loop, name="xiaomai-weixin", daemon=True
        )
        self._thread.start()

    def _poll_loop(self) -> None:
        failures = 0
        while not self._stop.is_set():
            try:
                self.poll_once()
                failures = 0
            except Exception as exc:
                failures += 1
                logger.error("weixin poll error (%d): %s", failures, exc)
                delay = (
                    _BACKOFF_DELAY_S if failures >= _MAX_CONSECUTIVE_FAILURES else _RETRY_DELAY_S
                )
                if failures >= _MAX_CONSECUTIVE_FAILURES:
                    failures = 0
                self._stop.wait(delay)

    def close(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        self._thread = None

    # -- channel API ---------------------------------------------------------

    def handle_http(
        self,
        method: str,
        headers: Mapping[str, str],
        body: bytes,
        query: Mapping[str, str] | None = None,
    ) -> WebhookResponse:
        return WebhookResponse.json({"error": "not found"}, status=404)

    def send(self, inbound: InboundMessage, text: str) -> None:
        self._send_text(inbound.chat_id, text)
