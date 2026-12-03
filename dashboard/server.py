"""Pure-stdlib HTTP server for the Shadow Guardrail Runtime Web Dashboard.

Security guardrails:
- Strictly binds to loopback interfaces only (127.0.0.1 / localhost / ::1).
- Never reads or exposes API keys, secrets, or .env files.
- Mutating POST endpoints enforce JSON content-type, bounded payload size, and
  loopback Origin verification against CSRF.
"""
from __future__ import annotations

import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
from pathlib import Path
import sqlite3
import sys
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from .queries import DashboardStore

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
STATIC_DIR = (Path(__file__).resolve().parent / "static").resolve()
MAX_BODY_BYTES = 65536

EXTRA_MIME = {
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
}


def validate_host(host: str) -> str:
    if host not in LOOPBACK_HOSTS:
        raise ValueError(
            f"Refusing to bind dashboard to non-loopback host {host!r}. "
            "Only 127.0.0.1 / localhost / ::1 are permitted."
        )
    return host


def _is_loopback_origin(origin: str) -> bool:
    if not origin:
        return True
    parsed = urlparse(origin)
    return parsed.scheme in ("http", "https") and parsed.hostname in LOOPBACK_HOSTS


class DashboardHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], store: DashboardStore) -> None:
        self.store = store
        super().__init__(server_address, DashboardHandler)


class DashboardHandler(BaseHTTPRequestHandler):
    server: DashboardHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        # Suppress noisy per-request stdout logs unless stderr debugging is desired.
        return

    def _send_common_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")

    def _send_json(self, status: int, payload: Any) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_common_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _send_file(self, target: Path) -> None:
        resolved = target.resolve()
        if not resolved.is_relative_to(STATIC_DIR) or not resolved.is_file():
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            return
        data = resolved.read_bytes()
        ctype = EXTRA_MIME.get(resolved.suffix.lower()) or mimetypes.guess_type(resolved.name)[0] or "application/octet-stream"
        self.send_response(HTTPStatus.OK)
        self._send_common_headers()
        self.send_header("Content-Type", ctype)
        cache = "public, max-age=86400" if "vendor" in resolved.parts else "no-cache"
        self.send_header("Cache-Control", cache)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_json_body(self) -> dict[str, Any]:
        origin = self.headers.get("Origin", "")
        if not _is_loopback_origin(origin):
            raise PermissionError("Cross-origin control request rejected")
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise ValueError("Content-Type must be application/json")
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0 or length > MAX_BODY_BYTES:
            raise ValueError("Invalid request body length")
        body = self.rfile.read(length)
        parsed = json.loads(body.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("JSON body must be an object")
        return parsed

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        def q1(name: str, default: str | None = None) -> str | None:
            vals = qs.get(name)
            return vals[0] if vals and vals[0] != "" else default

        try:
            if path.startswith("/api/"):
                self._handle_api_get(path, q1)
                return
            if path in ("/", ""):
                self._send_file(STATIC_DIR / "index.html")
                return
            rel = unquote(path.lstrip("/"))
            self._send_file(STATIC_DIR / rel)
        except (ValueError, KeyError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except sqlite3.Error as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Database error: {exc}"})

    def _handle_api_get(self, path: str, q1: Any) -> None:
        store = self.server.store
        if path == "/api/health":
            self._send_json(HTTPStatus.OK, store.get_health())
            return
        if path == "/api/runs":
            self._send_json(HTTPStatus.OK, store.list_runs())
            return

        parts = [unquote(p) for p in path.strip("/").split("/")]
        # /api/runs/<run_id>/<resource>
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "runs":
            run_id, resource = parts[2], parts[3]
            if resource == "summary":
                data = store.get_run_summary(run_id)
            elif resource == "series":
                data = store.get_run_series(run_id)
            elif resource == "candles":
                data = store.get_run_candles_and_markers(run_id, strategy=q1("strategy"))
            elif resource == "orders":
                data = store.get_run_orders(
                    run_id,
                    strategy=q1("strategy"),
                    status=q1("status"),
                    limit=int(q1("limit", "300") or "300"),
                )
            elif resource == "ledger":
                data = store.get_run_ledger(
                    run_id,
                    strategy=q1("strategy"),
                    limit=int(q1("limit", "200") or "200"),
                    offset=int(q1("offset", "0") or "0"),
                )
            elif resource == "events":
                data = store.get_run_events(run_id, limit=int(q1("limit", "200") or "200"))
            elif resource == "model-calls":
                data = store.get_run_model_calls(
                    run_id,
                    strategy=q1("strategy"),
                    limit=int(q1("limit", "100") or "100"),
                )
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown API resource"})
                return
            if data is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Run not found: {run_id}"})
                return
            self._send_json(HTTPStatus.OK, data)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown endpoint"})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        store = self.server.store
        try:
            body = self._read_json_body()
            if path == "/api/controls/kill":
                if not isinstance(body.get("enabled"), bool):
                    raise ValueError("'enabled' boolean is required")
                if body.get("confirm") is not True:
                    raise ValueError("Explicit confirmation (confirm: true) is required for Kill Switch")
                result = store.set_kill_switch(body["enabled"])
                self._send_json(HTTPStatus.OK, result)
                return
            if path == "/api/controls/strategy":
                run_id = body.get("run_id")
                strategy = body.get("strategy")
                enabled = body.get("enabled")
                if not isinstance(run_id, str) or not isinstance(strategy, str) or not isinstance(enabled, bool):
                    raise ValueError("'run_id', 'strategy', and boolean 'enabled' are required")
                result = store.set_strategy_enabled(run_id, strategy, enabled)
                self._send_json(HTTPStatus.OK, result)
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown control endpoint"})
        except PermissionError as exc:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": str(exc)})
        except KeyError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except sqlite3.Error as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Database error: {exc}"})


def create_server(db_path: str | Path, host: str = "127.0.0.1", port: int = 8876) -> DashboardHTTPServer:
    safe_host = validate_host(host)
    store = DashboardStore(db_path)
    return DashboardHTTPServer((safe_host, int(port)), store)


def main(argv: list[str] | None = None) -> None:
    root = Path(__file__).resolve().parents[1]
    default_db = root / ".runtime/synthetic.sqlite"

    parser = argparse.ArgumentParser(description="Shadow Guardrail Runtime Web Dashboard (loopback only)")
    parser.add_argument("--db", type=Path, default=default_db, help="SQLite database path")
    parser.add_argument("--host", default="127.0.0.1", help="Loopback bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8876, help="Port to listen on (default: 8876)")
    args = parser.parse_args(argv)

    try:
        server = create_server(args.db, args.host, args.port)
    except (ValueError, FileNotFoundError) as exc:
        sys.exit(str(exc))

    bound_host, bound_port = server.server_address[:2]
    print(f"Shadow Guardrail Runtime dashboard listening on http://{bound_host}:{bound_port} (db: {args.db.resolve()})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
