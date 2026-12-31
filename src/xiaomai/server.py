"""Standard-library webhook server for Feishu and WeChat callbacks.

Routes:
- ``GET /health`` -> JSON health/status (no secrets)
- ``GET /metrics`` -> Prometheus text metrics (no secrets)
- ``GET|POST /webhooks/feishu`` -> FeishuChannel
- ``GET|POST /webhooks/wechat`` -> WeChatChannel

The server binds ``127.0.0.1`` by default on purpose; put it behind an HTTPS
reverse proxy or tunnel for public callbacks. Request bodies are capped at 1 MiB.
"""

from __future__ import annotations

import logging
import socketserver
import threading
import time
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from . import __version__
from .channels.base import WebhookChannel, WebhookResponse
from .channels.feishu import FeishuChannel
from .channels.wechat import WeChatChannel
from .channels.weixin import WeixinChannel
from .config import Config
from .domain import read_lock
from .errors import ConfigError
from .http import HttpClient
from .metrics import render_prometheus
from .runtime import Runtime

logger = logging.getLogger("xiaomai.server")

MAX_BODY_BYTES = 1024 * 1024


class _WebhookHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer without the reverse-DNS lookup in ``server_bind``.

    ``HTTPServer.server_bind`` calls ``socket.getfqdn(host)``; on networks where
    reverse DNS for 127.0.0.1 is slow (macOS mDNS), that can stall startup for tens
    of seconds. The server name is not used by xiaomai, so set it directly.
    """

    daemon_threads = True

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


def build_channels(config: Config, http: HttpClient | None = None) -> dict[str, WebhookChannel]:
    """Instantiate enabled webhook channels and map them to webhook paths."""
    client = http or HttpClient()
    channels: dict[str, WebhookChannel] = {}
    if config.channels.feishu.enabled:
        channels["/webhooks/feishu"] = FeishuChannel(config.channels.feishu, http=client)
    if config.channels.wechat.enabled:
        channels["/webhooks/wechat"] = WeChatChannel(config.channels.wechat, http=client)
    return channels


def build_polling_channels(
    config: Config,
    *,
    home: Path,
    http: HttpClient | None = None,
) -> list[WebhookChannel]:
    """Instantiate enabled long-poll channels (currently the iLink Bot channel)."""
    if not config.channels.weixin.enabled:
        return []
    return [WeixinChannel(config.channels.weixin, home=home, http=http)]


class WebhookServer:
    """Threaded HTTP server routing webhook paths to channel adapters."""

    def __init__(
        self,
        runtime: Runtime,
        channels: Mapping[str, WebhookChannel] | None = None,
        *,
        http: HttpClient | None = None,
        polling_channels: list[WebhookChannel] | None = None,
    ) -> None:
        self.runtime = runtime
        self.channels: dict[str, WebhookChannel] = (
            dict(channels)
            if channels is not None
            else build_channels(runtime.config, http=http)
        )
        self.polling_channels: list[WebhookChannel] = (
            list(polling_channels)
            if polling_channels is not None
            else build_polling_channels(runtime.config, home=runtime.paths.root, http=http)
        )
        for channel in [*self.channels.values(), *self.polling_channels]:
            channel.dispatcher = self._dispatch
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._started_at = time.monotonic()
        self._closed = False
        self._request_lock = threading.Lock()
        self._request_counts: dict[tuple[str, int], int] = {}

    def _dispatch(self, inbound: Any) -> str:
        return self.runtime.handle_message(
            inbound.channel, inbound.chat_id, inbound.user_id, inbound.text
        )

    def _health(self) -> dict[str, Any]:
        lock = read_lock(self.runtime.paths)
        return {
            "status": "ok",
            "version": __version__,
            "domain": self.runtime.genome.slug,
            "domain_hash": str(lock.get("domain_hash", ""))[:12],
            "channels": sorted(
                channel.name for channel in [*self.channels.values(), *self.polling_channels]
            ),
            "uptime_s": round(time.monotonic() - self._started_at, 1),
        }

    def _route_label(self, path: str) -> str:
        if path in ("/health", "/metrics") or path in self.channels:
            return path
        return "other"

    def _record_request(self, path: str, status_code: int) -> None:
        key = (self._route_label(path), int(status_code))
        with self._request_lock:
            self._request_counts[key] = self._request_counts.get(key, 0) + 1

    def _metrics_text(self) -> str:
        with self._request_lock:
            counts = dict(self._request_counts)
        return render_prometheus(
            status=self.runtime.status(),
            uptime_seconds=time.monotonic() - self._started_at,
            request_counts=counts,
        )

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            server_version = f"xiaomai/{__version__}"
            sys_version = ""

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                logger.debug("%s - %s", self.address_string(), format % args)

            def _send(self, response: WebhookResponse) -> None:
                self.send_response(response.status)
                headers = dict(response.headers)
                headers.setdefault("Content-Length", str(len(response.body)))
                for key, value in headers.items():
                    self.send_header(key, value)
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(response.body)
                outer._record_request(urlsplit(self.path).path, response.status)

            def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
                self._handle("GET")

            def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
                self._handle("POST")

            def _handle(self, method: str) -> None:
                split = urlsplit(self.path)
                path = split.path
                if path == "/health":
                    if method != "GET":
                        self._send(
                            WebhookResponse.json({"error": "method not allowed"}, status=405)
                        )
                        return
                    self._send(WebhookResponse.json(outer._health()))
                    return
                if path == "/metrics":
                    if method != "GET":
                        self._send(
                            WebhookResponse.json({"error": "method not allowed"}, status=405)
                        )
                        return
                    try:
                        metrics = outer._metrics_text()
                    except Exception:
                        logger.exception("metrics rendering failed")
                        self._send(
                            WebhookResponse.json({"error": "internal error"}, status=500)
                        )
                        return
                    self._send(
                        WebhookResponse.text(
                            metrics,
                            content_type="text/plain; version=0.0.4; charset=utf-8",
                        )
                    )
                    return
                channel = outer.channels.get(path)
                if channel is None:
                    self._send(WebhookResponse.json({"error": "not found"}, status=404))
                    return
                body = b""
                if method == "POST":
                    try:
                        length = int(self.headers.get("Content-Length", "0"))
                    except ValueError:
                        length = -1
                    if length < 0 or length > MAX_BODY_BYTES:
                        self._send(
                            WebhookResponse.json({"error": "payload too large"}, status=413)
                        )
                        return
                    body = self.rfile.read(length) if length else b""
                query = {
                    key: values[0]
                    for key, values in parse_qs(
                        split.query, keep_blank_values=True
                    ).items()
                    if values
                }
                headers = {key: value for key, value in self.headers.items()}
                try:
                    response = channel.handle_http(method, headers, body, query=query)
                except Exception:
                    logger.exception("webhook handler failed for %s", path)
                    response = WebhookResponse.json({"error": "internal error"}, status=500)
                self._send(response)

        return Handler

    def _bind(self) -> ThreadingHTTPServer:
        if self._httpd is None:
            host = self.runtime.config.server.host
            port = self.runtime.config.server.port
            try:
                httpd = _WebhookHTTPServer((host, port), self._make_handler())
            except OSError as exc:
                raise ConfigError(f"无法监听 {host}:{port}：{exc}") from exc
            httpd.daemon_threads = True
            self._httpd = httpd
        return self._httpd

    def start(self) -> tuple[str, int]:
        """Bind and serve in a background thread; returns the actual host and port."""
        httpd = self._bind()
        host, port = httpd.server_address[0], httpd.server_address[1]
        self._thread = threading.Thread(
            target=httpd.serve_forever, name="xiaomai-server", daemon=True
        )
        for channel in self.polling_channels:
            channel.start()
        self._thread.start()
        return str(host), int(port)

    def wait(self) -> None:
        """Block until a server started with ``start`` stops."""
        if self._thread is not None:
            self._thread.join()

    def serve_forever(self) -> None:
        """Serve in the current thread until interrupted or closed."""
        httpd = self._bind()
        logger.info("xiaomai webhook server listening on http://%s:%s", *httpd.server_address[:2])
        try:
            httpd.serve_forever()
        finally:
            self.close()

    def close(self) -> None:
        """Stop the HTTP server, close channels and the runtime (idempotent)."""
        if self._closed:
            return
        self._closed = True
        httpd = self._httpd
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
            self._httpd = None
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=5)
        self._thread = None
        for channel in [*self.channels.values(), *self.polling_channels]:
            try:
                channel.close()
            except Exception:
                logger.exception("channel close failed")
        self.runtime.close()
