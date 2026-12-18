"""Localhost HTTP server: the JSON API plus the static single-page UI.

Routes (see docs/centralized-dashboard-plan.md, section 7):

    GET  /                                         web/index.html
    GET  /app.js, /styles.css                      static UI files
    GET  /api/automations                          fleet summary cards
    GET  /api/automations/<id>/overview            one automation's detail
    GET  /api/automations/<id>/logs?file=&lines=   log list + tail
    GET  /api/automations/<id>/items/<item>?revision=
    POST /api/automations/<id>/actions/<action>    run an action

Security: binds to localhost only, rejects requests whose Host header isn't
localhost (DNS rebinding), and rejects POSTs without a localhost Origin
(cross-site requests from other browser tabs).
"""

from __future__ import annotations

import json
import logging
import re
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from dashboard.adapters.base import (
    DEFAULT_LOG_LINES,
    AdapterError,
    AutomationAdapter,
    InvalidRequestError,
    NotFoundError,
)
from dashboard.config import ALLOWED_HOSTS, DashboardConfig

logger = logging.getLogger(__name__)

WEB_DIR = Path(__file__).resolve().parent / "web"

# Only these files are ever served from web/; nothing else on disk is reachable.
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
}

MAX_BODY_BYTES = 64 * 1024

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
        "base-uri 'none'; form-action 'none'"
    ),
}

_SEGMENT = r"([A-Za-z0-9._-]+)"
_ROUTE_OVERVIEW = re.compile(rf"^/api/automations/{_SEGMENT}/overview$")
_ROUTE_LOGS = re.compile(rf"^/api/automations/{_SEGMENT}/logs$")
_ROUTE_ITEM = re.compile(rf"^/api/automations/{_SEGMENT}/items/{_SEGMENT}$")
_ROUTE_ACTION = re.compile(rf"^/api/automations/{_SEGMENT}/actions/{_SEGMENT}$")


class DashboardServer(ThreadingHTTPServer):
    """HTTP server that carries the loaded config and adapters for handlers."""

    daemon_threads = True

    def __init__(
        self, config: DashboardConfig, adapters: dict[str, AutomationAdapter]
    ) -> None:
        self.config = config
        self.adapters = adapters
        self.allowed_hosts = frozenset(
            f"{host}:{config.server.port}" for host in ALLOWED_HOSTS
        )
        self.allowed_origins = frozenset(f"http://{h}" for h in self.allowed_hosts)
        super().__init__((config.server.host, config.server.port), RequestHandler)


class RequestHandler(BaseHTTPRequestHandler):
    server: DashboardServer
    server_version = "AutomationDashboard"
    sys_version = ""

    # ----- HTTP verbs -----------------------------------------------------

    def do_GET(self) -> None:
        self._dispatch(self._route_get)

    def do_POST(self) -> None:
        self._dispatch(self._route_post)

    def log_message(self, format: str, *args: Any) -> None:
        logger.info("%s %s", self.address_string(), format % args)

    # ----- Routing --------------------------------------------------------

    def _dispatch(self, route) -> None:
        if self.headers.get("Host") not in self.server.allowed_hosts:
            self._send_json({"error": "Invalid Host header."}, HTTPStatus.FORBIDDEN)
            return
        url = urlsplit(self.path)
        try:
            route(url.path, parse_qs(url.query))
        except AdapterError as exc:
            self._send_json({"error": str(exc)}, exc.status)
        except Exception:
            logger.exception("Unhandled error for %s %s", self.command, self.path)
            self._send_json({"error": "Internal server error."}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def _route_get(self, path: str, query: dict[str, list[str]]) -> None:
        if path in STATIC_FILES:
            self._send_static(*STATIC_FILES[path])
        elif path == "/api/automations":
            self._send_json({
                "poll_interval_seconds": self.server.config.server.poll_interval_seconds,
                "automations": [_safe_summary(a) for a in self.server.adapters.values()],
            })
        elif match := _ROUTE_OVERVIEW.match(path):
            self._send_json(self._adapter(match[1]).overview())
        elif match := _ROUTE_LOGS.match(path):
            self._send_json(self._logs(self._adapter(match[1]), query))
        elif match := _ROUTE_ITEM.match(path):
            revision = _query_value(query, "revision")
            self._send_json(self._adapter(match[1]).get_item(match[2], revision))
        else:
            raise NotFoundError("Not found.")

    def _route_post(self, path: str, _query: dict[str, list[str]]) -> None:
        if self.headers.get("Origin") not in self.server.allowed_origins:
            self._send_json({"error": "Cross-origin request refused."}, HTTPStatus.FORBIDDEN)
            return
        match = _ROUTE_ACTION.match(path)
        if not match:
            raise NotFoundError("Not found.")
        adapter = self._adapter(match[1])
        self._send_json(adapter.run_action(match[2], self._read_json_body()))

    # ----- Helpers --------------------------------------------------------

    def _adapter(self, automation_id: str) -> AutomationAdapter:
        adapter = self.server.adapters.get(automation_id)
        if adapter is None:
            raise NotFoundError(f"Unknown automation: {automation_id!r}")
        return adapter

    @staticmethod
    def _logs(adapter: AutomationAdapter, query: dict[str, list[str]]) -> dict[str, Any]:
        files = adapter.list_logs()
        filename = _query_value(query, "file") or (files[0] if files else None)
        lines = _query_int(query, "lines", DEFAULT_LOG_LINES)
        log = adapter.read_log(filename, lines) if filename else {"file": None, "lines": []}
        return {"files": files, **log}

    def _read_json_body(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError as exc:
            raise InvalidRequestError("Invalid Content-Length.") from exc
        if length < 0 or length > MAX_BODY_BYTES:
            raise InvalidRequestError("Request body is too large.")
        if length == 0:
            return {}
        try:
            body = json.loads(self.rfile.read(length))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise InvalidRequestError("Request body must be JSON.") from exc
        if not isinstance(body, dict):
            raise InvalidRequestError("Request body must be a JSON object.")
        return body

    def _send_static(self, filename: str, content_type: str) -> None:
        path = WEB_DIR / filename
        if not path.is_file():
            raise NotFoundError(f"{filename} has not been built yet.")
        self._send(path.read_bytes(), content_type, HTTPStatus.OK)

    def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(payload).encode("utf-8")
        self._send(body, "application/json; charset=utf-8", status)

    def _send(self, body: bytes, content_type: str, status: int) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)


def _safe_summary(adapter: AutomationAdapter) -> dict[str, Any]:
    """One fleet card; a broken automation shows as an error card, not a 500."""
    try:
        return adapter.summary()
    except Exception as exc:
        logger.exception("summary() failed for %s", adapter.id)
        message = str(exc) if isinstance(exc, AdapterError) else "Failed to read status."
        return {
            "id": adapter.id,
            "name": adapter.config.name,
            "description": adapter.config.description,
            "run_state": "error",
            "error": message,
        }


def _query_value(query: dict[str, list[str]], name: str) -> str | None:
    values = query.get(name)
    return values[0] if values else None


def _query_int(query: dict[str, list[str]], name: str, default: int) -> int:
    value = _query_value(query, name)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError as exc:
        raise InvalidRequestError(f"{name} must be an integer.") from exc
