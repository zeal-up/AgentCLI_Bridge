import json
import logging
import os
import secrets
import time
from collections import deque
from threading import Lock
from uuid import UUID
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .password import derive, read_verifier
from .sessions import Catalog, read_page
from ..agents import get_adapter

ROOT = Path(__file__).resolve().parent
ASSETS = {"/": ("login.html", "text/html"), "/style.css": ("style.css", "text/css"),
          "/login.js": ("login.js", "text/javascript"), "/sessions.js": ("sessions.js", "text/javascript")}
catalog = Catalog()
TTL = 3600
tokens = {}
failures = deque()
lock = Lock()

class SessionHandler(BaseHTTPRequestHandler):
    def log_request(self, code="-", size="-"):
        # Polls run every second. Keep only failures and omit session identifiers.
        if isinstance(code, int) and code >= 400:
            logging.info("Web request %s %s: %d", self.command, urlsplit(self.path).path, code)


    def send_data(self, body, kind, status=200):
        self.send_response(status)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; form-action 'none'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, value, status=200):
        self.send_data(json.dumps(value, ensure_ascii=False).encode(), "application/json", status)

    def authorized(self):
        with lock:
            return tokens.get(self.headers.get("X-Bridge-Session", ""), 0) > time.monotonic()

    def login(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= 512 or self.headers.get_content_type() != "application/json":
                return self.send_error(400)
            password = json.loads(self.rfile.read(length))["password"].encode()
        except (ValueError, KeyError, TypeError, AttributeError):
            return self.send_error(400)
        with lock:
            now = time.monotonic()
            while failures and failures[0] <= now - 60:
                failures.popleft()
            if len(failures) >= 10:
                return self.send_data(b"", "text/plain", 429)
            if not secrets.compare_digest(derive(password, self.server.salt), self.server.digest):
                failures.append(now)
                return self.send_data(b"", "text/plain", 401)
            for key in list(tokens):
                if tokens[key] <= now:
                    del tokens[key]
            token = secrets.token_urlsafe(32)
            tokens[token] = now + TTL
        self.send_json({"token": token, "expiresIn": TTL})

    def do_GET(self):
        parts = urlsplit(self.path)
        path = parts.path
        if path not in ASSETS and not self.authorized():
            return self.send_data(b"", "text/plain", 401)
        if path == "/view":
            return self.send_data((ROOT / "view.html").read_bytes(), "text/html")
        if path == "/api/sessions":
            return self.send_json(catalog.listing())
        if path == "/api/events":
            params = parse_qs(parts.query)
            agent = params.get("agent", [""])[0]
            sid = params.get("session", [""])[0]
            row = catalog.lookup(agent, sid)
            if not row:
                return self.send_error(404)
            try:
                after, before = (int(params[k][0]) if k in params else None for k in ("after", "before"))
                if (after is not None and before is not None) or min(after or 0, before or 0) < 0:
                    raise ValueError
                page = read_page(get_adapter(agent), row["events_path"], after, before,
                                 params.get("identity", [None])[0])
            except ValueError:
                return self.send_error(400)
            except OSError:
                return self.send_error(404)
            page["command"] = catalog.command_status(agent, sid)
            return self.send_json(page)
        if path not in ASSETS:
            return self.send_error(404)
        name, kind = ASSETS[path]
        self.send_data((ROOT / name).read_bytes(), kind)

    def do_POST(self):
        if self.path == "/api/login":
            return self.login()
        if not self.authorized():
            return self.send_data(b"", "text/plain", 401)
        if self.path == "/api/logout":
            with lock:
                tokens.pop(self.headers["X-Bridge-Session"], None)
            return self.send_data(b"", "text/plain", 204)
        if self.path != "/api/commands":
            return self.send_error(404)
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= 65536 or self.headers.get_content_type() != "application/json":
                return self.send_error(400)
            data = json.loads(self.rfile.read(length))
            agent, sid, text = data["agent"], data["session"], data["text"]
            request_id = str(UUID(data["requestId"]))
            if not all(isinstance(v, str) for v in (agent, sid, text)) or (not text.strip() or len(text) > 8000):
                raise ValueError
            row = catalog.lookup(agent, sid)
            if not row:
                return self.send_error(404)
            status = catalog.submit(agent, row, text, request_id)
        except BlockingIOError:
            return self.send_json({"error": "该会话已有发送请求"}, 409)
        except (KeyError, TypeError, ValueError, AttributeError):
            return self.send_error(400)
        self.send_json(status, 202)


def serve():
    port = int(os.environ.get("AGENTCLI_BRIDGE_WEB_PORT", "10518"))
    salt, digest = read_verifier()
    with ThreadingHTTPServer(("127.0.0.1", port), SessionHandler) as server:
        server.salt, server.digest = salt, digest
        catalog.start()
        logging.info("Local session UI listening on 127.0.0.1:%d", port)
        server.serve_forever()
