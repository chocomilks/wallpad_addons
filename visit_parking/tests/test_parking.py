import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from unittest import mock
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.api import TZ, ApiError, Client, LoginFailed, check_options, old_id  # noqa: E402
from app.service import Refused, Service  # noqa: E402
from app.web import serve  # noqa: E402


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
        if self.path == "/visit/reservation":
            return self._add(body)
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

    def _auth(self):
        return self.headers.get("Authorization") == f"Bearer {self.server.token}"

    def do_DELETE(self):
        s = self.server
        s.calls.append(("DELETE", self.path, dict(self.headers), None))
        if not self._auth():
            return self._send(401, {"error_code": 1004})
        rid = parse_qs(urlsplit(self.path).query)["ord_num"][0]
        s.rows = [r for r in s.rows if str(r["ord_num"]) != rid]
        self._send(200, {"success": True})

    def _add(self, body):
        s = self.server
        if s.add == "kicked":
            s.token = "phone"
        if not self._auth():
            return self._send(401, {"error_code": 1004})
        if s.add == "deny":
            return self._send(400, {"error_code": 1124, "message": "X"})
        if s.add != "lost":
            s.rows.append({"ord_num": 100 + len(s.rows), "car_num": body["car_number"], "memo": body["memo"],
                           "visit_startdate": body["visit_startdate"], "visit_enddate": body["visit_enddate"]})
        if s.add in ("drop", "lost"):
            return self.connection.close()
        self._send(200, s.rows[-1])

    def do_GET(self):
        s = self.server
        s.calls.append(("GET", self.path, dict(self.headers), None))
        if (s.mode != "notoken" and self.headers.get("Authorization") != f"Bearer {s.token}") or s.mode == "always401":
            return self._send(401, {"error_code": 1004})
        if self.path == "/setting":
            return self._send(200, s.setting) if s.setting is not None else self._send(500, {})
        q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
        want = {"/visit/reservation": {"hid": "H1", "page": "1", "size": "10", "sort": "1"},
                "/visit/history": {"hid": "H1", "page": "1", "size": "10", "reg": "2", "accept": "2",
                                   "regular": "2", "io_status": "0"}}[urlsplit(self.path).path]
        if q != want or s.mode == urlsplit(self.path).path or s.mode == "bad":
            return self._send(400, {"error_code": 1051, "message": "INVALID_PARAMETER"})
        if urlsplit(self.path).path == "/visit/reservation":
            return self._send(200, s.rows)
        self._send(200, [{"io_seq": 1, "car_number": "00가0000", "visit_in_at": "2026-12-22T22:30:00.000Z", "visit_out_at": None}])


class T(unittest.TestCase):
    def setUp(self):
        self.s = HTTPServer(("127.0.0.1", 0), Fake)
        self.s.calls, self.s.token, self.s.mode, self.s.migrated = [], "", "", False
        self.s.rows = [{"ord_num": 7, "car_num": "00가0000", "visit_startdate": "2026-01-01 00:00:00",
                        "visit_enddate": "2026-01-02 00:00:00", "memo": None, "uid": "secret"}]
        self.s.setting, self.s.add = {"is_reserv_datetime": "0"}, ""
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
        self.assertEqual(r["history"][0]["in"], "2026-12-23 07:30")  # UTC → 한국 시간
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

    # ---------- 등록·취소 ----------
    def svc(self, **o):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        return Service({**self.o, **o}, d.name)

    def form(self, **k):
        day = datetime.now(TZ).date()
        return {"car": "12가 3456", "start": str(day), "end": str(day + timedelta(1)), "memo": " 방문 ", **k}

    def count(self, method, path="/visit/reservation"):
        return sum(c[0] == method and c[1].startswith(path) for c in self.s.calls)

    def test_register_and_cancel(self):
        v = self.svc()
        self.assertIn("등록했습니다", v.register(self.form()))
        body = next(c[3] for c in self.s.calls if c[:2] == ("POST", "/visit/reservation"))
        f = self.form()
        self.assertEqual(body, {"uid": "p0001-x", "hid": "H1", "car_number": "12가3456", "visit_startdate": f["start"],
                                "visit_enddate": f["end"], "memo": "방문", "area_type": 0})
        r = next(x for x in v.last["reservations"] if x["car"] == "12가3456")
        with self.assertRaisesRegex(Refused, "목록에 없습니다"):
            v.cancel({"id": r["id"], "car": "99가9999"})
        self.assertEqual(self.count("DELETE"), 0)
        self.assertIn("취소했습니다", v.cancel(r))
        self.assertEqual([x["id"] for x in v.last["reservations"]], [7])
        self.assertEqual(self.logins(), 1)
        self.assertEqual(v.health["state"], "정상")

    def test_duplicate_blocked_before_sending(self):
        v = self.svc()
        v.register(self.form())
        with self.assertRaisesRegex(Refused, "이미 예약"):
            v.register(self.form())
        self.assertEqual(self.count("POST"), 1)

    def test_bad_input_never_reaches_server(self):
        v = self.svc()
        for k in ({"car": "abc"}, {"start": ""}, {"start": "2020-01-01"}, {"end": "2020-01-01"}):
            with self.assertRaises(Refused):
                v.register(self.form(**k))
        self.assertEqual(self.s.calls, [])

    def test_dropped_reply_is_checked_not_resent(self):
        self.s.add = "drop"
        self.assertIn("등록했습니다", self.svc().register(self.form()))
        self.assertEqual(self.count("POST"), 1)

    def test_lost_request_is_reported_not_resent(self):
        self.s.add = "lost"
        with self.assertRaisesRegex(Refused, "등록되지 않은"):
            self.svc().register(self.form())
        self.assertEqual(self.count("POST"), 1)

    def test_kicked_during_register(self):
        self.s.add = "kicked"
        with self.assertRaisesRegex(Refused, "다시 눌러주세요"):
            self.svc().register(self.form())
        self.assertEqual(self.count("POST"), 1)

    def test_server_reason_shown(self):
        self.s.add = "deny"
        with self.assertRaisesRegex(Refused, "1일 1회"):
            self.svc().register(self.form())

    def test_complex_rules(self):
        self.s.setting = {"is_reserv_datetime": 1, "is_reserv_required_memo": True, "is_reserv_restrict": "1",
                          "reserv_restriction": [{"type": "a", "name": "지하", "value": 2}]}
        v = self.svc()
        t = {"start_time": "09:00", "end_time": "18:00"}
        for k, why in (({"area": "2"}, "시간"), ({**t, "area": "2", "memo": ""}, "방문 목적"), (t, "주차 구역")):
            with self.assertRaisesRegex(Refused, why):
                v.register(self.form(**k))
        v.register(self.form(**t, area="2"))
        body = [c[3] for c in self.s.calls if c[:2] == ("POST", "/visit/reservation")]
        self.assertEqual(len(body), 1)
        self.assertEqual((body[0]["area_type"], body[0]["visit_startdate"][-6:]), (2, " 09:00"))

    def test_unknown_rules_stop_register(self):
        self.s.setting = None
        with self.assertRaisesRegex(Refused, "규칙"):
            self.svc().register(self.form())
        self.assertEqual(self.count("POST"), 0)

    def test_paging(self):
        self.s.rows = [dict(self.s.rows[0], ord_num=i) for i in range(10)]
        c = Client(self.o)
        c.login()
        with self.assertRaises(ApiError):  # 가짜 서버는 2쪽을 거절 → 2쪽까지 요청했다는 뜻
            c.reservations()
        self.assertIn("page=2", self.s.calls[-1][1])

    def test_login_blocked_after_refusal(self):
        v = self.svc(password="no")
        for _ in range(2):
            with self.assertRaisesRegex(Refused, "로그인 실패"):
                v.refresh()
        self.assertEqual(self.logins(), 1)

    def test_files_private_and_favorites(self):
        v = self.svc()
        v.refresh()
        v.add_favorite({"car": "12가3456", "name": "부모님"})
        self.assertEqual(Service(self.o, v.store.root).favorites, [{"car": "12가3456", "name": "부모님"}])
        for f in os.listdir(v.store.root):
            self.assertEqual(os.stat(os.path.join(v.store.root, f)).st_mode & 0o777, 0o600)
        self.assertNotIn("token", v.view())

    def test_web(self):
        v = self.svc()

        def call(path, body=None, ctype="application/json", allowed=("127.0.0.1",)):
            h = serve(v, 0, allowed, "127.0.0.1")
            threading.Thread(target=h.serve_forever, daemon=True).start()
            try:
                req = urllib.request.Request(f"http://127.0.0.1:{h.server_port}{path}",
                                             None if body is None else json.dumps(body).encode(), {"Content-Type": ctype})
                with urllib.request.urlopen(req) as r:
                    return r.status, r.read().decode()
            except urllib.error.HTTPError as e:
                with e:
                    return e.code, e.read().decode()
            finally:
                h.shutdown(); h.server_close()
        self.assertEqual(call("/")[0], 200)
        self.assertEqual(call("/api/refresh", {})[0], 200)
        self.assertEqual(call("/api/register", {"car": "x"})[0], 409)
        self.assertEqual(call("/api/refresh", {}, "text/plain")[0], 404)
        self.assertEqual(call("/api/state", allowed=())[0], 403)
        self.assertNotIn("H1", call("/api/state")[1])

    def test_templates(self):
        import jinja2
        from app import main
        v = self.svc()
        v.refresh()
        for c in main.discovery().values():
            for k in ("value_template", "json_attributes_template"):
                if k in c:
                    x = v.last if c["state_topic"] == main.STATE else v.health
                    self.assertTrue(jinja2.Template(c[k]).render(value_json=x))


if __name__ == "__main__":
    unittest.main()
