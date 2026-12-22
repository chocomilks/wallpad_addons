"""마이홈파킹 서버 통신. 등록·취소는 한 번만 보내고 자동으로 다시 보내지 않는다."""
from __future__ import annotations

import http.client
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

log = logging.getLogger("visit_parking")

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Asia/Seoul")
except Exception:  # noqa: BLE001
    TZ = timezone(timedelta(hours=9))

APP_VERSION = "1.19.4"
OTHER_DEVICE = 1004  # 401 + 이 코드 = 다른 기기에서 로그인됨
PAGE_SIZE = 10
MAX_PAGES = 5
CAR_RE = re.compile(r"^(?:[가-힣]{2}\d{1,2}[가-힣]\d{4}|\d{2,3}[가-힣]\d{4})$")  # 앱과 같은 규칙
MESSAGES = {1051: "입력값이 유효하지 않습니다", 1121: "예약을 찾을 수 없습니다",
            1122: "같은 차량으로 해당 시간에 이미 등록된 예약이 있습니다",
            1123: "주차 구역의 주차 가능 대수를 초과했습니다", 1124: "차량당 1일 1회만 등록할 수 있습니다",
            1125: "예약 제한 기간을 초과했습니다"}
# 세대번호 형태의 구형 아이디 (단지-동-호-번호). 앱처럼 앞에 p 를 붙여서 쓴다
_OLD_ID = re.compile(r"^p?(\d{4}-\d{4}-\d{4}-\d)$")
OLD_HOST = "https://{park}.api.thehambiz.com"


class ApiError(Exception):
    def __init__(self, message: str, status: int = 0, code: int | None = None):
        super().__init__(message)
        self.status, self.code = status, code


class SessionExpired(ApiError):
    """로그인이 풀림 (다른 기기 로그인 포함)."""


class Unreachable(ApiError):
    """서버에 연결하지 못함."""


class LoginFailed(ApiError):
    """서버가 로그인을 거절함. 계정 잠김을 막기 위해 자동으로 다시 시도하지 않는다."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """인증 정보가 다른 주소로 넘어가지 않게 리다이렉트를 따라가지 않는다."""

    def redirect_request(self, *_a, **_k):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def check_options(o: dict) -> list[str]:
    bad = [k for k in ("login_id", "password", "api_key", "server") if not str(o.get(k) or "").strip()]
    return bad


def old_id(login_id) -> str | None:
    """구형 아이디면 p 를 붙인 형태로, 아니면 None."""
    m = _OLD_ID.match(str(login_id or "").strip())
    return "p" + m.group(1) if m else None


def _http_url(u) -> str:
    u = str(u or "").strip().rstrip("/")
    p = urllib.parse.urlsplit(u)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ApiError("서버 주소 형식이 올바르지 않음")
    return u


class Client:
    def __init__(self, o: dict, session: dict | None = None):
        self.o = o
        s = session or {}
        # 아이디나 서버를 바꿨으면 예전 세션은 버린다
        same = (s.get("login_id"), s.get("server")) == (o.get("login_id"), o.get("server"))
        self.session = s if same and s.get("uid") else {}

    def _call(self, base: str, method: str, path: str, query: dict | None = None, body: dict | None = None):
        url = _http_url(base) + path
        if query:
            url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
        h = {"x-api-key": self.o["api_key"], "x-app-version": APP_VERSION, "x-app-os": "android",
             "Accept": "application/json"}
        if self.session.get("park_id"):
            h["park_id"] = self.session["park_id"]
        if self.session.get("token"):
            h["Authorization"] = "Bearer " + self.session["token"]
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=h, method=method)
        try:
            with _opener.open(req, timeout=15) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            code, msg = _error_body(e.read())
            msg = MESSAGES.get(code, msg)
            text = f"HTTP {e.code}" + (f" / {code}" if code is not None else "") + (f": {msg}" if msg else "")
            raise (SessionExpired if e.code == 401 else ApiError)(text, e.code, code) from None
        except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
            raise Unreachable(f"서버에 연결하지 못함: {getattr(e, 'reason', e)}") from None
        try:
            return json.loads(raw)
        except ValueError:
            raise ApiError("서버 응답이 JSON이 아님") from None

    def _login_call(self, base: str, id_field: str, login_id: str) -> dict:
        try:
            r = self._call(base, "POST", "/user/login",
                           body={id_field: login_id, "password": self.o["password"]})
        except ApiError as e:
            if 400 <= e.status < 500:
                raise LoginFailed(str(e), e.status, e.code) from None
            raise
        # 구형 서버는 토큰을 주지 않을 수 있다
        if not isinstance(r, dict) or not r.get("hid") or (id_field == "login_id" and not r.get("session_token")):
            raise ApiError("로그인 응답에 필요한 값이 없음 (받은 항목: "
                           + (", ".join(sorted(r)) if isinstance(r, dict) else type(r).__name__) + ")")
        return r

    def _migrated(self, uid: str) -> bool:
        """구형 계정이 새 서버로 옮겨졌는지 (비밀번호는 보내지 않는다)."""
        try:
            self._call(self.o["server"], "POST", "/user/mig", body={"uid": uid})
            return True
        except Unreachable:
            raise
        except ApiError as e:
            if e.status and e.status < 500:
                return False
            raise

    def login(self) -> None:
        self.session = {}
        uid = old_id(self.o["login_id"])
        if uid and not self._migrated(uid):
            park = uid.split("-")[0]
            base = OLD_HOST.format(park=park)
            try:
                r = self._login_call(base, "uid", uid)
            except Unreachable:
                log.info("단지별 구형 서버에 연결되지 않아 새 서버로 로그인합니다")
            else:
                self.session = {"login_id": self.o["login_id"], "server": self.o["server"],
                                "token": str(r.get("session_token") or ""), "hid": str(r["hid"]),
                                "uid": str(r.get("uid") or uid),
                                "park_id": "", "endpoint": base}
                log.info("구형 서버로 로그인함")
                return
        r = self._login_call(self.o["server"], "login_id", uid or self.o["login_id"])
        log.info("새 서버로 로그인함")
        self.session = {
            "login_id": self.o["login_id"], "server": self.o["server"],
            "token": str(r["session_token"]), "hid": str(r["hid"]), "uid": str(r.get("uid") or ""),
            "park_id": str(r.get("park_id") or str(r.get("uid") or "").split("-")[0]),
            # 로그인 뒤 조회는 단지별 서버(local_url)로 간다
            "endpoint": _http_url(r.get("local_url") or self.o["server"])}

    def _get_list(self, path: str, query: dict) -> list[dict]:
        r = self._call(self.session["endpoint"], "GET", path, query={"hid": self.session["hid"], **query})
        if not isinstance(r, list):
            got = ", ".join(sorted(r)) if isinstance(r, dict) else type(r).__name__
            raise ApiError(f"응답이 목록이 아님 (받은 항목: {got})")
        return [x for x in r if isinstance(x, dict)]

    def reservations(self) -> list[dict]:
        rows: list[dict] = []
        for page in range(1, MAX_PAGES + 1):
            # sort 0=등록순, 1=입차일순 (앱 기본값)
            part = self._get_list("/visit/reservation", {"page": page, "size": PAGE_SIZE, "sort": 1})
            rows += part
            if len(part) < PAGE_SIZE:
                break
        return [{"id": x.get("ord_num"), "car": x.get("car_num"), "start": x.get("visit_startdate"),
                 "end": x.get("visit_enddate"), "memo": x.get("memo")} for x in rows]

    def history(self) -> list[dict]:
        rows = self._get_list("/visit/history", {
            "page": 1, "size": PAGE_SIZE, "reg": 2, "accept": 2, "regular": 2, "io_status": 0})  # 2=전체
        return [{"car": x.get("car_number"), "in": local_time(x.get("visit_in_at")), "out": local_time(x.get("visit_out_at")),
                 "reason": x.get("visit_reason")} for x in rows]

    def rules(self) -> dict:
        """단지별 등록 규칙."""
        r = self._call(self.session["endpoint"], "GET", "/setting")
        if not isinstance(r, dict):
            raise ApiError("설정 응답 형식이 다름")

        def on(k):
            return str(r.get(k)).lower() in ("1", "true")
        areas = [{"value": a.get("value"), "name": str(a.get("name") or a.get("value"))}
                 for a in (r.get("reserv_restriction") or []) if isinstance(a, dict)]
        return {"time": on("is_reserv_datetime"), "memo_required": on("is_reserv_required_memo"),
                "areas": areas if on("is_reserv_restrict") else []}

    def add(self, car: str, start: str, end: str, memo: str, area: int) -> None:
        self._call(self.session["endpoint"], "POST", "/visit/reservation", body={
            "uid": self.session["uid"], "hid": self.session["hid"], "car_number": car,
            "visit_startdate": start, "visit_enddate": end, "memo": memo, "area_type": area})

    def cancel(self, ord_num) -> None:
        self._call(self.session["endpoint"], "DELETE", "/visit/reservation", query={"ord_num": ord_num})

    def fetch(self) -> dict:
        """저장된 세션으로 먼저 조회하고, 풀렸을 때만 한 번 로그인한다."""
        fresh = False
        if not self.session.get("hid"):
            self.login()
            fresh = True
        try:
            return {**self._both(), "logged_in": fresh}
        except SessionExpired:
            if fresh:
                raise
        self.login()
        return {**self._both(), "logged_in": True}

    def _both(self) -> dict:
        """한쪽이 실패해도 다른 쪽 결과는 살린다. 둘 다 실패하면 오류."""
        out, errors = {}, []
        for key, name, fn in (("reservations", "예약 목록", self.reservations),
                              ("history", "입출차 기록", self.history)):
            try:
                out[key] = fn()
            except SessionExpired:
                raise
            except ApiError as e:
                errors.append(f"{name}: {e}")
        if not out:
            raise ApiError(" / ".join(errors))
        return {**out, "errors": errors}


def local_time(v) -> str | None:
    """서버의 UTC 시각(...Z)을 이 기기 시간대의 'YYYY-MM-DD HH:MM'으로. 다른 형식은 그대로 둔다."""
    if not v:
        return None
    try:
        t = datetime.strptime(str(v), "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return str(v)
    return t.astimezone(TZ).strftime("%Y-%m-%d %H:%M")


def _error_body(raw: bytes) -> tuple[int | None, str]:
    try:
        d = json.loads(raw)
    except ValueError:
        return None, ""
    if not isinstance(d, dict):
        return None, ""
    try:
        code = int(d.get("error_code"))
    except (TypeError, ValueError):
        code = None
    return code, str(d.get("message") or d.get("error") or "")[:200]
