"""Visit Parking 애드온 메인: 버튼을 눌렀을 때만 조회해서 MQTT로 올린다."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import urllib.request
from datetime import datetime, timedelta, timezone

import paho.mqtt.client as mqtt

from .api import ApiError, Client, LoginFailed, check_options

DATA = os.environ.get("PARKING_DATA", "/data")
P = "visit_parking"
STATE, HEALTH, CMD = f"{P}/state", f"{P}/health", f"{P}/cmd/refresh"
DEVICE = {"identifiers": ["visit_parking_addon"], "name": "방문차량",
          "manufacturer": "wallpad_addons", "model": P}

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo(os.environ.get("TZ") or "Asia/Seoul")
except Exception:  # noqa: BLE001
    TZ = timezone(timedelta(hours=9))


def load_json(name: str, default=None):
    try:
        with open(os.path.join(DATA, name)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(name: str, data) -> None:
    """세션이 들어가므로 소유자만 읽게 저장한다."""
    path = os.path.join(DATA, name)
    fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(path + ".tmp", path)


OPTS = load_json("options.json", {})
logging.basicConfig(level=OPTS.get("log_level", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger(P)


def mqtt_config() -> dict:
    if os.environ.get("MQTT_HOST"):
        return {"host": os.environ["MQTT_HOST"], "port": int(os.environ.get("MQTT_PORT", 1883)),
                "username": os.environ.get("MQTT_USER"), "password": os.environ.get("MQTT_PASS")}
    req = urllib.request.Request("http://supervisor/services/mqtt", headers={
        "Authorization": f"Bearer {os.environ.get('SUPERVISOR_TOKEN', '')}"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())["data"]


def discovery() -> dict[str, dict]:
    def ent(key, name, icon, **kw):
        kind = kw.pop("kind", "sensor")
        return f"{kind}/{P}/{key}", {
            "name": name, "unique_id": f"{P}_{key}", "default_entity_id": f"{kind}.{P}_{key}",
            "icon": icon, "availability_topic": f"{P}/status", "device": DEVICE, **kw}
    return dict([
        ent("reservations", "예약 목록", "mdi:car-clock", state_topic=STATE,
            value_template="{{ value_json['reservations'] | count }}", unit_of_measurement="건",
            json_attributes_topic=STATE,
            json_attributes_template="{{ {'items': value_json['reservations'], 'updated': value_json['updated']} | tojson }}"),
        ent("history", "입출차 기록", "mdi:car-arrow-right", state_topic=STATE,
            value_template="{{ value_json['history'] | count }}", unit_of_measurement="건",
            json_attributes_topic=STATE,
            json_attributes_template="{{ {'items': value_json['history'], 'updated': value_json['updated']} | tojson }}"),
        ent("status", "상태", "mdi:information-outline", state_topic=HEALTH,
            value_template="{{ value_json['state'] }}", json_attributes_topic=HEALTH,
            entity_category="diagnostic"),
        ent("refresh", "조회", "mdi:refresh", kind="button", command_topic=CMD, payload_press="refresh"),
    ])


class App:
    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.press = asyncio.Event()
        self.last = load_json("last.json")
        self.health = {"state": "대기"}
        self.api = Client(OPTS, load_json("session.json"))
        self.login_blocked = ""
        self.client: mqtt.Client | None = None

    def start_mqtt(self, cfg: dict):
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="visit-parking-addon")
        if cfg.get("username"):
            c.username_pw_set(cfg["username"], cfg.get("password"))
        c.will_set(f"{P}/status", "offline", retain=True)
        c.on_connect = self._on_connect
        c.on_message = self._on_message
        c.reconnect_delay_set(2, 60)
        c.connect_async(cfg["host"], int(cfg.get("port", 1883)))
        c.loop_start()
        self.client = c

    def _on_message(self, _c, _u, m):
        if not m.retain:  # 남아 있던 옛 메시지로 로그인하지 않게
            self.loop.call_soon_threadsafe(self.press.set)

    def _on_connect(self, c, _u, _f, rc, _p=None):
        if rc != 0:
            log.warning("MQTT 연결 실패 rc=%s", rc)
            return
        c.subscribe(CMD)
        for path, cfg in discovery().items():
            c.publish(f"homeassistant/{path}/config", json.dumps(cfg, ensure_ascii=False), retain=True)
        c.publish(f"{P}/status", "online", retain=True)
        if self.last:
            self.pub(STATE, self.last)
        self.pub(HEALTH, self.health)
        log.info("MQTT 연결됨")

    def pub(self, topic: str, data: dict):
        if self.client:
            self.client.publish(topic, json.dumps(data, ensure_ascii=False), retain=True)

    def set_health(self, state: str, **extra):
        self.health = {"state": state, **extra, "checked": datetime.now(TZ).isoformat(timespec="seconds")}
        self.pub(HEALTH, self.health)

    async def run_once(self):
        bad = check_options(OPTS)
        if bad:
            log.error("옵션을 확인하세요: %s", ", ".join(bad))
            return self.set_health("설정 필요", error="옵션 확인: " + ", ".join(bad))
        if self.login_blocked:
            return self.set_health("로그인 실패", error=self.login_blocked
                                   + " — 아이디·비밀번호를 확인하고 애드온을 재시작하세요")
        self.set_health("조회 중")
        try:
            r = await asyncio.to_thread(self.api.fetch)
        except LoginFailed as e:
            self.login_blocked = str(e)
            log.error("로그인 거절됨: %s (재시작 전까지 다시 시도하지 않음)", e)
            return self.set_health("로그인 실패", error=str(e))
        except ApiError as e:
            log.warning("조회 실패: %s", e)
            return self.set_health("오류", error=str(e))
        except Exception as e:  # noqa: BLE001
            log.exception("예상하지 못한 오류")
            return self.set_health("오류", error=type(e).__name__)
        finally:
            save_json("session.json", self.api.session)
        logged_in, errors = r.pop("logged_in"), r.pop("errors")
        # 못 받은 목록은 직전 값을 유지한다
        self.last = {"reservations": [], "history": [], **(self.last or {}), **r,
                     "updated": datetime.now(TZ).isoformat(timespec="seconds")}
        save_json("last.json", self.last)
        self.pub(STATE, self.last)
        if errors:
            log.warning("일부 조회 실패: %s", " / ".join(errors))
            self.set_health("일부 실패", error=" / ".join(errors), new_login=logged_in)
        else:
            self.set_health("정상", new_login=logged_in)
        log.info("조회 완료: 예약 %s건, 기록 %s건%s", len(r["reservations"]) if "reservations" in r else "?",
                 len(r["history"]) if "history" in r else "?",
                 " (새로 로그인함)" if logged_in else "")

    async def run(self):
        try:
            self.start_mqtt(mqtt_config())
        except Exception as e:  # noqa: BLE001
            log.error("MQTT 설정을 가져오지 못함: %s (Mosquitto 애드온/MQTT 통합 확인)", e)
        bad = check_options(OPTS)
        if bad:
            self.set_health("설정 필요", error="옵션 확인: " + ", ".join(bad))
        log.info("대기 중 — HA에서 '조회' 버튼을 누를 때만 서버에 접속합니다")
        while True:
            await self.press.wait()
            self.press.clear()
            await self.run_once()


async def _main():
    await App().run()


if __name__ == "__main__":
    asyncio.run(_main())
