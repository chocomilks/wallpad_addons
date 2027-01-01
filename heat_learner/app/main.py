"""Heat Learner 애드온 메인: 관찰 스레드 + 사이드바 화면 + MQTT 센서(읽기 전용)."""
from __future__ import annotations

import json
import logging
import os
import threading
import urllib.request

import paho.mqtt.client as mqtt

from .engine import Engine
from .ha import Ha
from .report import view
from .store import load_json
from .web import serve

DATA = os.environ.get("HEAT_DATA", "/data")
P = "heat_learner"
STATE = f"{P}/state"
DEVICE = {"identifiers": ["heat_learner_addon"], "name": "학습형 난방 (관찰)", "manufacturer": "wallpad_addons", "model": P}
log = logging.getLogger(P)


def mqtt_config() -> dict:
    if os.environ.get("MQTT_HOST"):
        return {"host": os.environ["MQTT_HOST"], "port": int(os.environ.get("MQTT_PORT", 1883)),
                "username": os.environ.get("MQTT_USER"), "password": os.environ.get("MQTT_PASS")}
    req = urllib.request.Request("http://supervisor/services/mqtt", headers={
        "Authorization": f"Bearer {os.environ.get('SUPERVISOR_TOKEN', '')}"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())["data"]


def discovery(rooms) -> dict[str, dict]:
    def ent(key, name, icon, tpl, **kw):
        return f"sensor/{P}/{key}", {
            "name": name, "unique_id": f"{P}_{key}", "default_entity_id": f"sensor.{P}_{key}", "icon": icon,
            "state_topic": STATE, "value_template": tpl, "availability_topic": f"{P}/status", "device": DEVICE, **kw}
    out = [ent("status", "상태", "mdi:school-outline", "{{ value_json.verdict }}", json_attributes_topic=STATE,
               json_attributes_template="{{ {'점검': value_json.checks, '오류': value_json.error, '관찰 일수': value_json.live_days} | tojson }}"),
           ent("ready", "적용 준비도", "mdi:clipboard-check-outline", "{{ value_json.ready }}", unit_of_measurement="%", state_class="measurement"),
           ent("saving", "예상 난방 절감 (절약형)", "mdi:piggy-bank-outline", "{{ value_json.save }}", unit_of_measurement="%", state_class="measurement"),
           ent("error_6h", "6시간 예측 오차", "mdi:target", "{{ value_json.err6 }}", unit_of_measurement="°C", state_class="measurement")]
    for i, r in enumerate(rooms):
        out.append(ent(f"temp_{i + 1}", f"{r['name']} 추정 온도", "mdi:thermometer", "{{ value_json.temps[" + str(i) + "] }}",
                       unit_of_measurement="°C", device_class="temperature", state_class="measurement"))
    return dict(out)


def summary(v: dict) -> dict:
    n = len(v.get("checks", [])) or 1
    return {"verdict": "오류" if v.get("error") else v.get("verdict", v["msg"]), "error": v.get("error"),
            "ready": round(100 * v.get("ready", 0) / n), "live_days": v.get("live_days"),
            "save": v.get("total", {}).get("save", {}).get("save"), "err6": v.get("acc", {}).get("6", {}).get("err"),
            "temps": [r["temp"] for r in v["rooms"]] or [None] * 8,
            "checks": {c["name"]: ("O " if c["ok"] else "X ") + c["now"] for c in v.get("checks", [])}}


class Mqtt:
    def __init__(self, engine: Engine):
        self.e, self.client = engine, None

    def start(self, cfg: dict):
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="heat-learner-addon")
        if cfg.get("username"):
            c.username_pw_set(cfg["username"], cfg.get("password"))
        c.will_set(f"{P}/status", "offline", retain=True)
        c.on_connect = self._on_connect
        c.reconnect_delay_set(2, 60)
        c.connect_async(cfg["host"], int(cfg.get("port", 1883)))
        c.loop_start()
        self.client = c

    def _on_connect(self, c, _u, _f, rc, _p=None):
        if rc != 0:
            log.warning("MQTT 연결 실패 rc=%s", rc)
            return
        for path, cfg in discovery(self.e.rooms).items():
            c.publish(f"homeassistant/{path}/config", json.dumps(cfg, ensure_ascii=False), retain=True)
        c.publish(f"{P}/status", "online", retain=True)
        threading.Thread(target=self.publish, daemon=True).start()
        log.info("MQTT 연결됨")

    def publish(self):
        if self.client:
            s = summary(view(self.e, 24))
            self.client.publish(STATE, json.dumps(s, ensure_ascii=False, default=lambda o: o.item()), retain=True)


def main():
    opts = load_json(os.path.join(DATA, "options.json"), {})
    logging.basicConfig(level=opts.get("log_level", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    e = Engine(Ha(), opts, DATA)
    m = Mqtt(e)
    e.on_change = m.publish
    try:
        m.start(mqtt_config())
    except Exception as x:  # noqa: BLE001
        log.error("MQTT 설정을 가져오지 못함: %s (Mosquitto 애드온/MQTT 통합 확인)", x)
    log.info("관찰만 합니다. 보일러에는 명령을 보내지 않습니다")
    threading.Thread(target=e.loop, daemon=True).start()
    serve(e).serve_forever()


if __name__ == "__main__":
    main()
