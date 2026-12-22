"""사이드바 화면(ingress)과 API."""
from __future__ import annotations

import json
import logging
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .service import Refused, Service

log = logging.getLogger("visit_parking")
PORT = 8099
ALLOWED = {"172.30.32.2"}  # HA ingress 프록시만 허용
PAGE = os.path.join(os.path.dirname(__file__), "static", "index.html")


def serve(svc: Service, port: int = PORT, allowed=frozenset(ALLOWED), host: str = "") -> ThreadingHTTPServer:
    actions = {"/api/refresh": lambda d: svc.refresh(), "/api/register": svc.register,
               "/api/cancel": svc.cancel, "/api/favorite": svc.add_favorite,
               "/api/favorite/delete": svc.del_favorite}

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

        def _json(self, code: int, obj):
            self._send(code, json.dumps(obj, ensure_ascii=False).encode())

        def _ok(self) -> bool:
            if self.client_address[0] in allowed:
                return True
            self._json(403, {"error": "forbidden"})
            return False

        def do_GET(self):
            if not self._ok():
                return
            path = self.path.split("?")[0]
            if path == "/":
                with open(PAGE, "rb") as f:
                    self._send(200, f.read(), "text/html")
            elif path == "/api/state":
                self._json(200, svc.view())
            else:
                self._json(404, {"error": "not found"})

        def do_POST(self):
            if not self._ok():
                return
            fn = actions.get(self.path.split("?")[0])
            # JSON만 받아서 다른 사이트의 폼이 대신 누르지 못하게 한다
            if not fn or not self.headers.get("Content-Type", "").startswith("application/json"):
                return self._json(404, {"error": "not found"})
            try:
                n = int(self.headers.get("Content-Length") or 0)
                d = json.loads(self.rfile.read(n)) if 0 < n <= 4096 else {}
                if not isinstance(d, dict):
                    raise ValueError
            except ValueError:
                return self._json(400, {"error": "잘못된 요청입니다"})
            try:
                self._json(200, {"message": fn(d), "state": svc.view()})
            except Refused as e:
                self._json(409, {"error": str(e), "state": svc.view()})

    return ThreadingHTTPServer((host, port), H)
