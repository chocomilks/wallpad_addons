"""조회·등록·취소 순서와 안전장치. 모든 서버 작업은 한 번에 하나씩만 한다."""
from __future__ import annotations

import json
import logging
import os
import threading
from datetime import date, datetime

from .api import CAR_RE, TZ, ApiError, Client, LoginFailed, SessionExpired, Unreachable, check_options

log = logging.getLogger("visit_parking")


class Refused(Exception):
    """사용자에게 그대로 보여줄 거절 사유."""


class Store:
    def __init__(self, root: str):
        self.root = root

    def load(self, name: str, default=None):
        try:
            with open(os.path.join(self.root, name)) as f:
                return json.load(f)
        except (OSError, ValueError):
            return default

    def save(self, name: str, data) -> None:
        """세션·차량번호가 들어가므로 소유자만 읽게 저장한다."""
        path = os.path.join(self.root, name)
        fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(path + ".tmp", path)


def _now() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def norm_car(v) -> str:
    car = "".join(str(v or "").split())
    if not CAR_RE.match(car):
        raise Refused("차량번호 형식이 올바르지 않습니다 (예: 12가3456)")
    return car


def _day(v, label: str) -> date:
    try:
        return datetime.strptime(str(v or ""), "%Y-%m-%d").date()
    except ValueError:
        raise Refused(f"{label} 날짜를 확인하세요") from None


def _clock(v, label: str) -> str:
    try:
        return datetime.strptime(str(v or ""), "%H:%M").strftime("%H:%M")
    except ValueError:
        raise Refused(f"{label} 시간을 확인하세요") from None


class Service:
    def __init__(self, opts: dict, root: str, on_change=lambda: None):
        self.o, self.store, self.on_change = opts, Store(root), on_change
        self.lock = threading.Lock()
        self.last = {"reservations": [], "history": [], "updated": None, **(self.store.load("last.json") or {})}
        self.rules = self.store.load("rules.json")
        self.favorites = self.store.load("favorites.json", [])
        self.api = Client(opts, self.store.load("session.json"))
        self.login_blocked = ""
        self.health = {"state": "대기"}
        bad = check_options(opts)
        if bad:
            self.health = {"state": "설정 필요", "error": "옵션 확인: " + ", ".join(bad)}

    # ---------- 공통 ----------
    def set_health(self, state: str, **extra):
        self.health = {"state": state, **extra, "checked": _now()}
        self.on_change()

    def _locked(self, fn):
        if not self.lock.acquire(blocking=False):
            raise Refused("다른 작업이 진행 중입니다. 잠시 뒤 다시 시도하세요")
        try:
            bad = check_options(self.o)
            if bad:
                self.set_health("설정 필요", error="옵션 확인: " + ", ".join(bad))
                raise Refused(self.health["error"])
            if self.login_blocked:
                msg = self.login_blocked + " — 아이디·비밀번호를 확인하고 애드온을 재시작하세요"
                self.set_health("로그인 실패", error=msg)
                raise Refused("로그인 실패: " + msg)
            self.set_health("작업 중")
            try:
                return fn()
            except LoginFailed as e:
                self.login_blocked = str(e)
                log.error("로그인 거절됨: %s (재시작 전까지 다시 시도하지 않음)", e)
                self.set_health("로그인 실패", error=str(e))
                raise Refused(f"로그인 실패: {e}") from None
            except ApiError as e:
                log.warning("실패: %s", e)
                self.set_health("오류", error=str(e))
                raise Refused(str(e)) from None
            except Refused:
                self.set_health("정상")
                raise
            except Exception as e:
                log.exception("예상하지 못한 오류")
                self.set_health("오류", error=type(e).__name__)
                raise Refused("애드온 내부 오류입니다. 로그를 확인하세요") from None
            finally:
                self.store.save("session.json", self.api.session)
        finally:
            self.lock.release()

    def _read(self) -> list[str]:
        """목록을 읽는다. 세션이 풀렸으면 여기서 한 번만 다시 로그인된다."""
        r = self.api.fetch()
        errors = r.pop("errors")
        if r.pop("logged_in"):
            log.info("새로 로그인함")
        try:
            self.rules = self.api.rules()
            self.store.save("rules.json", self.rules)
        except ApiError as e:
            log.warning("단지 규칙을 읽지 못함: %s", e)
        self.last = {**self.last, **r, "updated": _now()}
        self.store.save("last.json", self.last)
        return errors

    def _done(self, errors: list[str]):
        if errors:
            log.warning("일부 조회 실패: %s", " / ".join(errors))
            self.set_health("일부 실패", error=" / ".join(errors))
        else:
            self.set_health("정상")

    def _fresh_reservations(self) -> list[dict]:
        """쓰기 전에는 반드시 방금 읽은 예약 목록이 있어야 한다."""
        errors = self._read()
        if any(e.startswith("예약 목록") for e in errors):
            raise ApiError(" / ".join(errors))
        return self.last["reservations"]

    # ---------- 조회 ----------
    def refresh(self) -> str:
        def run():
            self._done(self._read())
            log.info("조회 완료: 예약 %d건, 기록 %d건", len(self.last["reservations"]), len(self.last["history"]))
            return "조회했습니다"
        return self._locked(run)

    # ---------- 등록 ----------
    def register(self, d: dict) -> str:
        car = norm_car(d.get("car"))
        start, end = _day(d.get("start"), "들어오는"), _day(d.get("end"), "나가는")
        if start < datetime.now(TZ).date():
            raise Refused("들어오는 날은 오늘 이후여야 합니다")
        if end < start:
            raise Refused("나가는 날이 들어오는 날보다 빠릅니다")
        memo = str(d.get("memo") or "").strip()[:100]

        def run():
            rows = self._fresh_reservations()
            rules = self.rules or {}
            if self.rules is None:
                raise ApiError("단지 등록 규칙을 읽지 못해 등록하지 않았습니다. 잠시 뒤 다시 시도하세요")
            s, e = start.isoformat(), end.isoformat()
            if rules.get("time"):
                s += " " + _clock(d.get("start_time"), "들어오는")
                e += " " + _clock(d.get("end_time"), "나가는")
                if e <= s:
                    raise Refused("나가는 시간이 들어오는 시간보다 늦어야 합니다")
            if rules.get("memo_required") and not memo:
                raise Refused("이 단지는 방문 목적을 꼭 입력해야 합니다")
            area = 0
            if rules.get("areas"):
                ok = {str(a["value"]): a["value"] for a in rules["areas"]}
                if str(d.get("area")) not in ok:
                    raise Refused("주차 구역을 선택하세요")
                area = int(ok[str(d["area"])])
            n = len(s)
            for r in rows:
                rs, re_ = str(r.get("start") or "")[:n], str(r.get("end") or "")[:n]
                if norm(r.get("car")) == car and rs <= e and s <= re_:
                    raise Refused(f"같은 차량이 이미 예약되어 있습니다 ({rs} ~ {re_})")
            before = {str(r.get("id")) for r in rows}
            unsure = ""
            try:
                self.api.add(car, s, e, memo, area)
            except SessionExpired:
                raise ApiError("다른 기기에서 로그인되어 등록하지 못했습니다. 다시 눌러주세요") from None
            except Unreachable as err:
                unsure = str(err)  # 서버에 들어갔는지 알 수 없음 → 목록으로 확인
            except ApiError as err:
                if err.status and err.status < 500:
                    raise
                unsure = str(err)
            try:
                rows = self._fresh_reservations()
            except ApiError:
                raise ApiError("등록 요청을 보냈지만 결과를 확인하지 못했습니다. "
                               "다시 등록하지 말고 먼저 조회로 확인하세요") from None
            found = any(str(r.get("id")) not in before and norm(r.get("car")) == car for r in rows)
            if not found:
                raise ApiError("등록되지 않은 것으로 보입니다: " + unsure if unsure else
                               "서버는 등록했다고 응답했지만 예약 목록에 없습니다. 조회로 다시 확인하세요")
            self._done([])
            log.info("등록 완료 (목록에서 확인함)")
            return f"{car} 등록했습니다"
        return self._locked(run)

    # ---------- 취소 ----------
    def cancel(self, d: dict) -> str:
        rid, car = str(d.get("id") or ""), norm(d.get("car"))

        def run():
            # 화면에서 본 예약과 번호·차량이 모두 같을 때만 취소한다
            if not rid or not any(str(r.get("id")) == rid and norm(r.get("car")) == car
                                  for r in self._fresh_reservations()):
                raise Refused("그 예약이 목록에 없습니다. 이미 취소됐을 수 있습니다")
            try:
                self.api.cancel(rid)
            except SessionExpired:
                raise ApiError("다른 기기에서 로그인되어 취소하지 못했습니다. 다시 눌러주세요") from None
            except ApiError as err:
                if err.status and err.status < 500:
                    raise
            if any(str(r.get("id")) == rid for r in self._fresh_reservations()):
                raise ApiError("취소되지 않았습니다. 잠시 뒤 다시 시도하세요")
            self._done([])
            log.info("취소 완료 (목록에서 확인함)")
            return f"{car} 예약을 취소했습니다"
        return self._locked(run)

    # ---------- 자주 오는 차 (HA 안에만 저장) ----------
    def add_favorite(self, d: dict) -> str:
        car, name = norm_car(d.get("car")), str(d.get("name") or "").strip()[:20]
        if not name:
            raise Refused("이름을 입력하세요")
        self.favorites = sorted([f for f in self.favorites if f["car"] != car] + [{"car": car, "name": name}],
                                key=lambda f: f["name"])
        self.store.save("favorites.json", self.favorites)
        return f"{name} 저장했습니다"

    def del_favorite(self, d: dict) -> str:
        self.favorites = [f for f in self.favorites if f["car"] != norm(d.get("car"))]
        self.store.save("favorites.json", self.favorites)
        return "삭제했습니다"

    def view(self) -> dict:
        return {**self.last, "health": self.health, "favorites": self.favorites, "busy": self.lock.locked(),
                "rules": self.rules or {"time": False, "memo_required": False, "areas": []},
                "today": datetime.now(TZ).date().isoformat()}


def norm(v) -> str:
    return "".join(str(v or "").split())
