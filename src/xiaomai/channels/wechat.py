"""WeChat Official Account (公众号) callback channel.

Protocol summary:
- ``GET /webhooks/wechat``: echo ``echostr`` after checking the sha1 signature.
- ``POST /webhooks/wechat``: parse the XML message. WeChat expects a reply within
  ~5 seconds, so the dispatcher is awaited up to ``reply_timeout_s`` (default 4 s).
  If it finishes in time, return a passive text reply XML; otherwise return
  ``success`` and send the answer later through the customer-service message API.
  Requests whose timestamp is outside ±300 s are rejected; duplicate ``MsgId``
  values (bounded in-memory LRU) are acknowledged with ``success`` without dispatching.
- Plaintext/compatible mode only; ``encrypt_type=aes`` is rejected explicitly.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import threading
import time
import xml.etree.ElementTree as ET
from collections import OrderedDict
from collections.abc import Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from urllib.parse import quote

from ..config import WeChatConfig, required_env
from ..errors import ChannelError, HttpRequestError
from ..http import HttpClient
from ..util import truncate_utf8
from .base import (
    InboundMessage,
    WebhookChannel,
    WebhookResponse,
    timestamp_within_window,
)

logger = logging.getLogger("xiaomai.channels.wechat")

_MAX_TEXT_BYTES = 2000
_SEEN_LIMIT = 2048
_SIGNATURE_MAX_AGE_S = 300


def _cdata(value: str) -> str:
    """Make ``value`` safe to embed inside a CDATA section."""
    return value.replace("]]>", "]]]]><![CDATA[>")


def parse_wechat_xml(body: bytes) -> dict[str, str]:
    """Parse a flat WeChat XML message into a tag -> text mapping."""
    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        raise ValueError("invalid xml") from exc
    if root.tag != "xml":
        raise ValueError("invalid xml root")
    fields: dict[str, str] = {}
    for child in root:
        fields[child.tag] = child.text or ""
    return fields


def passive_text_xml(to_user: str, from_user: str, content: str, now: int | None = None) -> str:
    """Build a passive text reply XML document."""
    timestamp = int(time.time()) if now is None else now
    return (
        "<xml>"
        f"<ToUserName><![CDATA[{_cdata(to_user)}]]></ToUserName>"
        f"<FromUserName><![CDATA[{_cdata(from_user)}]]></FromUserName>"
        f"<CreateTime>{timestamp}</CreateTime>"
        "<MsgType><![CDATA[text]]></MsgType>"
        f"<Content><![CDATA[{_cdata(content)}]]></Content>"
        "</xml>"
    )


class WeChatChannel(WebhookChannel):
    """Webhook adapter for the WeChat Official Account platform."""

    name = "wechat"

    def __init__(self, config: WeChatConfig, *, http: HttpClient | None = None) -> None:
        super().__init__()
        self.config = config
        self.http = http or HttpClient()
        self.token = required_env(config.token_env, "微信公众号 Token")
        self.app_id = required_env(config.app_id_env, "微信公众号 AppID")
        self.app_secret = required_env(config.app_secret_env, "微信公众号 AppSecret")
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="xiaomai-wechat")
        self._access_token = ""
        self._token_expires_at = 0.0
        self._token_lock = threading.Lock()
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._seen_lock = threading.Lock()

    # -- helpers -------------------------------------------------------------

    def _api_url(self, path: str) -> str:
        return self.config.api_base.rstrip("/") + path

    def signature_ok(self, signature: str, timestamp: str, nonce: str) -> bool:
        if not signature or not timestamp or not nonce:
            return False
        if not timestamp_within_window(timestamp, _SIGNATURE_MAX_AGE_S):
            return False
        parts = sorted([self.token, timestamp, nonce])
        expected = hashlib.sha1("".join(parts).encode("utf-8")).hexdigest()
        return hmac.compare_digest(expected, signature)

    def _remember_message(self, key: str) -> bool:
        """Return False for a duplicate MsgId; keep at most ``_SEEN_LIMIT`` keys."""
        with self._seen_lock:
            if key in self._seen:
                return False
            self._seen[key] = None
            while len(self._seen) > _SEEN_LIMIT:
                self._seen.popitem(last=False)
            return True

    def _get_access_token(self) -> str:
        now = time.monotonic()
        with self._token_lock:
            if self._access_token and now < self._token_expires_at:
                return self._access_token
            url = self._api_url(
                "/cgi-bin/token?grant_type=client_credential"
                f"&appid={quote(self.app_id)}&secret={quote(self.app_secret)}"
            )
            try:
                response = self.http.request("GET", url, timeout=15.0)
            except HttpRequestError as exc:
                raise ChannelError(f"微信获取 access_token 失败：{exc}") from exc
            if response.status != 200:
                raise ChannelError(f"微信获取 access_token 失败：HTTP {response.status}")
            try:
                data = response.json()
            except HttpRequestError as exc:
                raise ChannelError("微信 access_token 响应不是合法 JSON") from exc
            token = data.get("access_token") if isinstance(data, dict) else None
            if not isinstance(token, str) or not token:
                errcode = data.get("errcode") if isinstance(data, dict) else "?"
                errmsg = data.get("errmsg") if isinstance(data, dict) else "?"
                raise ChannelError(f"微信获取 access_token 失败：errcode={errcode} errmsg={errmsg}")
            expires_in = data.get("expires_in", 7200)
            if isinstance(expires_in, bool) or not isinstance(expires_in, int | float):
                expires_in = 7200
            self._access_token = token
            self._token_expires_at = now + max(60.0, float(expires_in) - 300.0)
            return self._access_token

    # -- webhook -------------------------------------------------------------

    def handle_http(
        self,
        method: str,
        headers: Mapping[str, str],
        body: bytes,
        query: Mapping[str, str] | None = None,
    ) -> WebhookResponse:
        query = query or {}
        if query.get("encrypt_type") == "aes":
            logger.error("wechat encrypted message mode (aes) is not supported")
            return WebhookResponse.text("encrypted message mode not supported", status=400)
        if not self.signature_ok(
            query.get("signature", ""), query.get("timestamp", ""), query.get("nonce", "")
        ):
            return WebhookResponse.text("invalid signature", status=403)
        verb = method.upper()
        if verb == "GET":
            echostr = query.get("echostr", "")
            if not echostr:
                return WebhookResponse.text("missing echostr", status=400)
            return WebhookResponse.text(echostr)
        if verb != "POST":
            return WebhookResponse.text("method not allowed", status=405)
        try:
            fields = parse_wechat_xml(body)
        except ValueError:
            return WebhookResponse.text("invalid xml", status=400)
        from_user = fields.get("FromUserName", "")
        to_user = fields.get("ToUserName", "")
        if not from_user or not to_user:
            return WebhookResponse.text("invalid message", status=400)
        msg_id = fields.get("MsgId", "")
        if msg_id and not self._remember_message(msg_id):
            logger.info("duplicate wechat message ignored: %s", msg_id)
            return WebhookResponse.text("success")
        if fields.get("MsgType", "") != "text":
            content = truncate_utf8("目前只支持文字消息。", _MAX_TEXT_BYTES)
            return WebhookResponse.xml(passive_text_xml(from_user, to_user, content))
        content = fields.get("Content", "").strip()
        if not content:
            return WebhookResponse.text("success")
        inbound = InboundMessage(
            channel=self.name,
            message_id=msg_id,
            chat_id=from_user,
            user_id=from_user,
            text=content,
        )
        dispatcher = self.dispatcher
        if dispatcher is None:
            logger.warning("wechat channel has no dispatcher; dropping message")
            return WebhookResponse.text("success")
        future = self._executor.submit(dispatcher, inbound)
        try:
            reply = future.result(timeout=self.config.reply_timeout_s)
        except FutureTimeoutError:
            future.add_done_callback(
                lambda done, message=inbound: self._send_after_timeout(done, message)
            )
            return WebhookResponse.text("success")
        except Exception:
            logger.exception("wechat dispatch failed")
            return WebhookResponse.text("success")
        if not reply:
            return WebhookResponse.text("success")
        text = truncate_utf8(reply, _MAX_TEXT_BYTES)
        return WebhookResponse.xml(passive_text_xml(from_user, to_user, text))

    def _send_after_timeout(self, future: Future[str], inbound: InboundMessage) -> None:
        try:
            reply = future.result()
        except Exception:
            logger.exception("wechat async dispatch failed")
            return
        if not reply:
            return
        try:
            self.send(inbound, reply)
        except Exception:
            logger.exception("wechat async customer-service send failed")

    # -- sending -------------------------------------------------------------

    def send(self, inbound: InboundMessage, text: str) -> None:
        token = self._get_access_token()
        url = self._api_url(f"/cgi-bin/message/custom/send?access_token={quote(token)}")
        payload = {
            "touser": inbound.user_id,
            "msgtype": "text",
            "text": {"content": truncate_utf8(text, _MAX_TEXT_BYTES)},
        }
        try:
            response = self.http.request("POST", url, json_body=payload, timeout=15.0)
        except HttpRequestError as exc:
            raise ChannelError(f"微信客服消息发送失败：{exc}") from exc
        if response.status != 200:
            raise ChannelError(f"微信客服消息发送失败：HTTP {response.status}")
        try:
            data = response.json()
        except HttpRequestError as exc:
            raise ChannelError("微信客服消息响应不是合法 JSON") from exc
        if not isinstance(data, dict) or data.get("errcode", -1) != 0:
            errcode = data.get("errcode") if isinstance(data, dict) else "?"
            errmsg = data.get("errmsg") if isinstance(data, dict) else "?"
            raise ChannelError(f"微信客服消息发送失败：errcode={errcode} errmsg={errmsg}")

    def close(self) -> None:
        self._executor.shutdown(wait=True)
