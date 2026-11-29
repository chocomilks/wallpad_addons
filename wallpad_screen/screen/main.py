"""Wallpad Screen 애드온 메인.

  HA(WebSocket) ──상태──▶ view.py(화면 데이터) ──patch──▶ AppLink ──SSH 터널──▶ 월패드 앱
                ◀─timer.start / script.turn_on── 앱의 visible / cmd

- 앱이 '화면 보이는 중'(visible)이면 ev_watch_timer 를 10초마다 다시 시작 → HA 의 엘베 모니터링
  자동화가 폴링을 켠다. 연결이 끊기면 재시작을 멈추므로 30초 뒤 저절로 만료된다.
- 호출 버튼(cmd ev_call)은 ev_call_script 를 실행한다(현관폰 층수 화면 + TCP 호출은 그 스크립트가 결정).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
from datetime import datetime, timedelta, timezone

from . import view
from .ha import HA
from .link import AppLink
from .mango import Mango, check_options

DATA = os.environ.get("SCREEN_DATA", "/data")
APK = os.environ.get("SCREEN_APK", "/apk/wallpad-screen.apk")
WATCH_RENEW_S = 10
FORECAST_EVERY_S = 30 * 60

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo(os.environ.get("TZ") or "Asia/Seoul")
except Exception:  # noqa: BLE001
    TZ = timezone(timedelta(hours=9))


def load_json(path: str, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


OPTS = load_json(os.path.join(DATA, "options.json"), {})
logging.basicConfig(level=OPTS.get("log_level", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("wallpad_screen")


def token() -> str:
    path = os.path.join(DATA, "app_token")
    t = ""
    try:
        with open(path) as f:
            t = f.read().strip()
    except OSError:
        pass
    if len(t) < 32:
        t = secrets.token_hex(16)
        with open(path, "w") as f:
            f.write(t)
    return t


def apk_version() -> int:
    try:
        with open(APK + ".version") as f:
            return int(f.readline().strip())
    except (OSError, ValueError):
        return 0


class App:
    def __init__(self, o: dict):
        self.o = o
        self.mango = Mango(o, DATA)
        self.token = token()
        self.ha = HA(view.watched(o), self._ha_changed)
        self.link = AppLink(self.mango, self.token, self._app_connected, self._app_message,
                            self._app_disconnected, self._recover)
        self.forecast: list[dict] = []
        self.sent: dict[str, dict] = {}  # 앱에 마지막으로 보낸 섹션
        self.visible = False
        self.dirty = asyncio.Event()
        self.forecast_now = asyncio.Event()

    # ---------- 화면 데이터 ----------

    def sections(self) -> dict[str, dict]:
        now = datetime.now(TZ)
        st = self.ha.states
        return {
            "weather": view.weather(st.get(self.o["weather_entity"]), self.forecast, now),
            "ev": view.elevator(st, self.o, now),
            "meter": view.meter(st, self.o["meter_prefix"]),
        }

    def _ha_changed(self, eid: str | None):
        if eid is None or eid == self.o["weather_entity"]:
            self.forecast_now.set()
        self.dirty.set()

    async def push_loop(self):
        """바뀐 섹션만 patch 로. 1초 폴링 엘베도 바로 반영되도록 짧게 모아서 보낸다."""
        while True:
            await self.dirty.wait()
            await asyncio.sleep(0.05)
            self.dirty.clear()
            if not self.link.connected:
                continue
            cur = self.sections()
            changed = {k: v for k, v in cur.items() if self.sent.get(k) != v}
            if changed and await self.link.send({"t": "patch", "data": changed}):
                self.sent.update(changed)

    async def tick_loop(self):
        """'도착' 표시처럼 시간이 지나면 바뀌는 값 때문에 가끔 다시 계산."""
        while True:
            await asyncio.sleep(15)
            self.dirty.set()

    async def forecast_loop(self):
        while True:
            try:
                await asyncio.wait_for(self.forecast_now.wait(), FORECAST_EVERY_S)
            except asyncio.TimeoutError:
                pass
            self.forecast_now.clear()
            await self.ha.ready.wait()
            eid = self.o["weather_entity"]
            try:
                r = await self.ha.call("weather", "get_forecasts", {"type": "daily"},
                                       target={"entity_id": eid}, response=True)
                self.forecast = ((r or {}).get(eid) or {}).get("forecast") or []
                self.dirty.set()
            except Exception as e:  # noqa: BLE001
                log.warning("날씨 예보 조회 실패: %s", e)
            await asyncio.sleep(60)  # 날씨 상태가 자주 바뀌어도 1분에 한 번만

    # ---------- 앱 연결 ----------

    async def _app_connected(self, hello: dict):
        self.visible = bool(hello.get("visible"))
        cur = self.sections()
        if await self.link.send({"t": "snap", "data": cur}):
            self.sent = cur

    async def _app_disconnected(self):
        self.sent = {}
        self.visible = False  # 재시작을 멈춰 ev_watch_timer 가 저절로 만료되게

    async def _app_message(self, msg: dict):
        t = msg.get("t")
        if t == "visible":
            self.visible = bool(msg.get("on"))
            log.debug("화면 %s", "보임" if self.visible else "숨김")
            await self._watch(self.visible)
        elif t == "cmd":
            await self._command(msg)

    async def _command(self, msg: dict):
        cid, what = msg.get("id"), msg.get("do")
        ok, note = False, ""
        try:
            if what == "ev_call":
                await self.ha.call("script", "turn_on", target={"entity_id": self.o["ev_call_script"]})
                ok = True
                log.info("월패드에서 엘베 호출")
            else:
                note = "알 수 없는 명령"
        except Exception as e:  # noqa: BLE001
            note = "HA 호출 실패"
            log.warning("명령 %s 실패: %s", what, e)
        await self.link.send({"t": "ack", "id": cid, "ok": ok, "msg": note})

    async def _watch(self, on: bool):
        tid = self.o.get("ev_watch_timer")
        if not tid:
            return
        try:
            await self.ha.call("timer", "start" if on else "cancel", target={"entity_id": tid})
        except Exception as e:  # noqa: BLE001
            log.debug("watch timer 실패: %s", e)

    async def watch_loop(self):
        while True:
            await asyncio.sleep(WATCH_RENEW_S)
            if self.visible and self.link.connected:
                await self._watch(True)

    # ---------- 설치·복구 ----------

    async def prepare(self):
        """앱 버전 확인 → 필요하면 설치 → 서비스 시작. 될 때까지 1분마다 재시도."""
        want = apk_version()
        while True:
            try:
                have = await self.mango.app_version()
                if want and have != want:
                    log.info("월패드 앱 설치/업데이트: %s → %s", have or "없음", want)
                    with open(APK, "rb") as f:
                        await self.mango.install(f.read())
                    log.info("앱 설치 완료")
                await self.mango.start_service(self.token)
                log.info("월패드 앱 서비스 시작 (버전 %s)", want or have)
                return
            except Exception as e:  # noqa: BLE001
                log.warning("월패드 준비 실패: %s (1분 뒤 재시도)", e)
                await asyncio.sleep(60)

    async def _recover(self):
        log.info("앱 서비스 다시 시작")
        await self.mango.start_service(self.token)

    async def run(self):
        bad = check_options(self.o)
        if bad:
            log.error("옵션을 확인하세요: %s", ", ".join(bad))
            while True:
                await asyncio.sleep(3600)
        pub = await self.mango.ensure_key()
        log.info("망고 /etc/dropbear/authorized_keys 에 아래 공개키를 한 줄로 추가하세요:\n%s", pub)
        tasks = [asyncio.create_task(c) for c in (
            self.ha.run(), self.push_loop(), self.tick_loop(), self.forecast_loop(), self.watch_loop())]
        await self.prepare()
        tasks.append(asyncio.create_task(self.link.run()))
        await asyncio.gather(*tasks)


def main():
    asyncio.run(App(OPTS).run())


if __name__ == "__main__":
    main()
