"""Visit Parking 애드온 메인: 사이드바 화면 + MQTT(조회 버튼·센서)."""
from __future__ import annotations

import json
import logging
import os
import threading
import urllib.request

import paho.mqtt.client as mqtt

from .service import Refused, Service, Store
from .web import serve

DATA = os.environ.get("PARKING_DATA", "/data")
P = "visit_parking"
STATE, HEALTH, CMD = f"{P}/state", f"{P}/health", f"{P}/cmd/refresh"
DEVICE = {"identifiers": ["visit_parking_addon"], "name": "방문차량",
          "manufacturer": "wallpad_addons", "model": P}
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

    def attrs(key):
        return "{{ {'items': value_json['" + key + "'], 'updated': value_json['updated']} | tojson }}"
    return dict([
        ent("reservations", "예약 목록", "mdi:car-clock", state_topic=STATE,
            value_template="{{ value_json['reservations'] | count }}",
            json_attributes_topic=STATE, json_attributes_template=attrs("reservations")),
        ent("history", "입출차 기록", "mdi:car-arrow-right", state_topic=STATE,
            value_template="{{ value_json['history'] | count }}",
            json_attributes_topic=STATE, json_attributes_template=attrs("history")),
        ent("status", "상태", "mdi:information-outline", state_topic=HEALTH,
            value_template="{{ value_json['state'] }}", json_attributes_topic=HEALTH,
            entity_category="diagnostic"),
        ent("refresh", "조회", "mdi:refresh", kind="button", command_topic=CMD, payload_press="refresh"),
    ])


class Mqtt:
    def __init__(self, svc: Service):
        self.svc = svc
        self.client: mqtt.Client | None = None

    def start(self, cfg: dict):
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
            threading.Thread(target=self._refresh, daemon=True).start()

    def _refresh(self):
        try:
            self.svc.refresh()
        except Refused as e:
            log.info("조회 안 됨: %s", e)

    def _on_connect(self, c, _u, _f, rc, _p=None):
        if rc != 0:
            log.warning("MQTT 연결 실패 rc=%s", rc)
            return
        c.subscribe(CMD)
        for path, cfg in discovery().items():
            c.publish(f"homeassistant/{path}/config", json.dumps(cfg, ensure_ascii=False), retain=True)
        c.publish(f"{P}/status", "online", retain=True)
        self.publish()
        log.info("MQTT 연결됨")

    def publish(self):
        if self.client:
            for topic, data in ((STATE, self.svc.last), (HEALTH, self.svc.health)):
                if topic == HEALTH or data.get("updated"):
                    self.client.publish(topic, json.dumps(data, ensure_ascii=False), retain=True)


def main():
    opts = Store(DATA).load("options.json", {})
    logging.basicConfig(level=opts.get("log_level", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    svc = Service(opts, DATA)
    m = Mqtt(svc)
    svc.on_change = m.publish
    try:
        m.start(mqtt_config())
    except Exception as e:  # noqa: BLE001
        log.error("MQTT 설정을 가져오지 못함: %s (Mosquitto 애드온/MQTT 통합 확인)", e)
    if svc.health["state"] == "설정 필요":
        log.error(svc.health["error"])
    log.info("대기 중 — 화면이나 버튼에서 요청할 때만 서버에 접속합니다")
    serve(svc).serve_forever()


if __name__ == "__main__":
    main()
