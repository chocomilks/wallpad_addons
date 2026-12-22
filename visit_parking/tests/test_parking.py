import json
import os
import re
import sys
import threading
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.api import ApiError, Client, LoginFailed, check_options, old_id  # noqa: E402


class Fake(BaseHTTPRequestHandler):
    def log_message(self, *_a):
        pass

    def _send(self, code, obj, headers=()):
        b = json.dumps(obj).encode()
        self.send_response(code)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_POST(self):
        s = self.server
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        s.calls.append(("POST", self.path, dict(self.headers), body))
        if self.path == "/user/mig":
            return self._send(200 if s.migrated else 404, {})
        if s.mode == "redirect":
            return self._send(302, {}, [("Location", s.url + "/evil")])
        if body["password"] != "pw":
            return self._send(400, {"error_code": 1001, "message": "비밀번호 불일치"})
        s.token = f"T{len(s.calls)}"
        if s.mode == "notoken":
            return self._send(200, {"uid": body["uid"], "hid": "H1"})
        self._send(200, {"session_token": s.token, "uid": "p0001-x", "hid": "H1", "local_url": s.url})

    def do_GET(self):
        s = self.server
        s.calls.append(("GET", self.path, dict(self.headers), None))
        if (s.mode != "notoken" and self.headers.get("Authorization") != f"Bearer {s.token}") or s.mode == "always401":
            return self._send(401, {"error_code": 1004})
        q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
        want = {"/visit/reservation": {"hid": "H1", "page": "1", "size": "10", "sort": "1"},
                "/visit/history": {"hid": "H1", "page": "1", "size": "10", "reg": "2", "accept": "2",
                                   "regular": "2", "io_status": "0"}}[urlsplit(self.path).path]
        if q != want or s.mode == urlsplit(self.path).path or s.mode == "bad":
            return self._send(400, {"error_code": 1051, "message": "INVALID_PARAMETER"})
        if urlsplit(self.path).path == "/visit/reservation":
            return self._send(200, [{"ord_num": 7, "car_num": "00가0000", "visit_startdate": "2026-01-01 00:00:00",
                                     "visit_enddate": "2026-01-02 00:00:00", "memo": None, "uid": "secret"}])
        self._send(200, [{"io_seq": 1, "car_number": "00가0000", "visit_in_at": "x", "visit_out_at": None}])


class T(unittest.TestCase):
    def setUp(self):
        self.s = HTTPServer(("127.0.0.1", 0), Fake)
        self.s.calls, self.s.token, self.s.mode, self.s.migrated = [], "", "", False
        self.s.url = f"http://127.0.0.1:{self.s.server_port}"
        threading.Thread(target=self.s.serve_forever, daemon=True).start()
        self.o = {"login_id": "me", "password": "pw", "api_key": "K", "server": self.s.url}

    def tearDown(self):
        self.s.shutdown()
        self.s.server_close()

    def logins(self):
        return sum(c[1] == "/user/login" for c in self.s.calls)

    def test_fetch(self):
        r = Client(self.o).fetch()
        self.assertEqual(r["reservations"][0]["car"], "00가0000")
        self.assertNotIn("uid", r["reservations"][0])
        self.assertTrue(r["logged_in"])
        g = self.s.calls[1]
        self.assertEqual(parse_qs(urlsplit(g[1]).query)["hid"], ["H1"])
        h = {k.lower(): v for k, v in g[2].items()}
        self.assertEqual((h["x-api-key"], h["park_id"]), ("K", "p0001"))

    def test_partial_failure(self):
        self.s.mode = "/visit/history"
        r = Client(self.o).fetch()
        self.assertEqual(len(r["reservations"]), 1)
        self.assertNotIn("history", r)
        self.assertIn("입출차 기록: HTTP 400 / 1051", r["errors"][0])
        self.s.mode = "bad"
        with self.assertRaisesRegex(ApiError, "예약 목록.*입출차 기록"):
            Client(self.o).fetch()

    def test_session_reused(self):
        c = Client(self.o)
        c.fetch()
        self.assertFalse(Client(self.o, c.session).fetch()["logged_in"])
        self.assertEqual(self.logins(), 1)

    def test_other_device_relogin_once(self):
        c = Client(self.o)
        c.fetch()
        self.s.token = "phone"
        self.assertTrue(c.fetch()["logged_in"])
        self.assertEqual(self.logins(), 2)

    def test_no_login_loop(self):
        self.s.mode = "always401"
        with self.assertRaises(ApiError):
            Client(self.o).fetch()
        self.assertEqual(self.logins(), 1)

    def test_bad_password_once(self):
        with self.assertRaises(LoginFailed) as e:
            Client({**self.o, "password": "no"}).fetch()
        self.assertEqual((e.exception.code, self.logins()), (1001, 1))

    def test_redirect_not_followed(self):
        self.s.mode = "redirect"
        with self.assertRaises(ApiError):
            Client(self.o).fetch()
        self.assertEqual(len(self.s.calls), 1)

    def test_account_change_drops_session(self):
        c = Client(self.o)
        c.fetch()
        self.assertEqual(Client({**self.o, "login_id": "other"}, c.session).session, {})

    def test_options(self):
        self.assertEqual(check_options(self.o), [])
        self.assertIn("api_key", check_options({**self.o, "api_key": ""}))
        self.assertEqual(check_options({**self.o, "login_id": "p0001-0101-1001-1"}), [])
        self.assertEqual(old_id("0001-0101-1001-1"), "p0001-0101-1001-1")
        self.assertIsNone(old_id("me"))

    def old(self, host=None, **o):
        c = Client({**self.o, "login_id": "0001-0101-1001-1", **o})
        with mock.patch("app.api.OLD_HOST", host or self.s.url):
            return c, c.fetch()

    def test_old_id_old_server(self):
        c, r = self.old()
        self.assertEqual([x[1] for x in self.s.calls[:2]], ["/user/mig", "/user/login"])
        self.assertEqual(self.s.calls[0][3], {"uid": "p0001-0101-1001-1"})
        self.assertEqual(self.s.calls[1][3], {"uid": "p0001-0101-1001-1", "password": "pw"})
        self.assertEqual(len(r["reservations"]), 1)
        self.assertFalse(c.fetch()["logged_in"])

    def test_old_id_migrated(self):
        self.s.migrated = True
        self.old()
        self.assertEqual(self.s.calls[1][3]["login_id"], "p0001-0101-1001-1")

    def test_old_server_gone_uses_new(self):
        self.old(host="http://127.0.0.1:1")
        self.assertEqual(self.s.calls[1][3]["login_id"], "p0001-0101-1001-1")

    def test_old_bad_password_not_sent_elsewhere(self):
        with self.assertRaises(LoginFailed):
            self.old(password="no")
        self.assertEqual(self.logins(), 1)

    def test_old_server_without_token(self):
        self.s.mode = "notoken"
        c, r = self.old()
        self.assertEqual(len(r["history"]), 1)
        self.assertNotIn("Authorization", self.s.calls[2][2])

    def test_read_only(self):
        with open(os.path.join(os.path.dirname(__file__), "..", "app", "api.py")) as f:
            src = f.read()
        self.assertEqual(set(re.findall(r'"POST", "([^"]+)"', src)), {"/user/login", "/user/mig"})
        self.assertEqual(src.count('"POST"'), 2)
        self.assertNotRegex(src, r'"(PATCH|DELETE|PUT)"')

    def test_button_flow_and_templates(self):
        import asyncio
        import tempfile
        from unittest import mock
        import jinja2
        from app import main
        with tempfile.TemporaryDirectory() as d, mock.patch.object(main, "DATA", d):
            async def go(opts):
                with mock.patch.object(main, "OPTS", opts):
                    a = main.App()
                    await a.run_once()
                    await a.run_once()
                    return a
            a = asyncio.run(go({**self.o, "password": "no"}))
            self.assertEqual((a.health["state"], self.logins()), ("로그인 실패", 1))
            a = asyncio.run(go(self.o))
            self.assertEqual((a.health["state"], self.logins()), ("정상", 2))
            self.assertEqual(os.stat(os.path.join(d, "session.json")).st_mode & 0o777, 0o600)
            for c in main.discovery().values():
                for k in ("value_template", "json_attributes_template"):
                    if k in c:
                        v = a.last if c["state_topic"] == main.STATE else a.health
                        self.assertTrue(jinja2.Template(c[k]).render(value_json=v))


if __name__ == "__main__":
    unittest.main()
