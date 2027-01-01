"""사이드바 화면(ingress). 보기만 하는 화면이라 GET만 받는다."""
from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from .report import view

PORT = 8099
ALLOWED = {"172.30.32.2"}  # HA ingress 프록시만 허용
PAGE = os.path.join(os.path.dirname(__file__), "static", "index.html")


def serve(engine, port: int = PORT, allowed=frozenset(ALLOWED), host: str = "") -> ThreadingHTTPServer:
    class H(BaseHTTPRequestHandler):
        timeout = 30

        def log_message(self, *_a):
            pass

        def _send(self, code: int, body: bytes, ctype: str = "application/json"):
            self.send_response(code)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.client_address[0] not in allowed:
                return self._send(403, b'{"error":"forbidden"}')
            u = urlsplit(self.path)
            if u.path == "/":
                with open(PAGE, "rb") as f:
                    return self._send(200, f.read(), "text/html")
            if u.path == "/api/state":
                q = parse_qs(u.query).get("hours", ["48"])[0]
                hours = int(q) if q in ("24", "48", "168") else 48
                v = view(engine, hours)
                return self._send(200, json.dumps(v, ensure_ascii=False, default=lambda o: o.item()).encode())
            self._send(404, b'{"error":"not found"}')

    return ThreadingHTTPServer((host, port), H)
