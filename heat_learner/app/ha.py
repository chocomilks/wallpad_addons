"""HA에서 읽기만 하는 클라이언트.

이 애드온은 관찰 전용이다. 상태를 바꿀 수 있는 요청은 만들 수 없게, 허용 목록에 있는 주소만 보낸다.
POST는 날씨 예보를 '조회'하는 weather.get_forecasts 하나뿐이다(HA가 조회도 POST로 받기 때문).
"""
from __future__ import annotations

import json
import os
import re
import urllib.parse
import urllib.request
from datetime import datetime, timezone

GET_OK = re.compile(r"^/(config|states/[a-z_]+\.[a-z0-9_]+|history/period/[^/]+)$")
POST_OK = {"/services/weather/get_forecasts"}


class NotAllowed(RuntimeError):
    pass


class Ha:
    def __init__(self, base: str | None = None, token: str | None = None):
        self.base = (base or os.environ.get("HA_URL") or "http://supervisor/core/api").rstrip("/")
        self.token = token if token is not None else os.environ.get("SUPERVISOR_TOKEN", "")

    def _call(self, method: str, path: str, query: dict | None = None, body: dict | None = None, timeout=60):
        if not (GET_OK.match(path) if method == "GET" else method == "POST" and path in POST_OK):
            raise NotAllowed(f"{method} {path}")
        url = self.base + urllib.parse.quote(path, safe="/:+") + ("?" + urllib.parse.urlencode(query) if query else "")
        req = urllib.request.Request(url, method=method, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())

    def config(self) -> dict:
        return self._call("GET", "/config")

    def state(self, entity: str) -> dict:
        return self._call("GET", f"/states/{entity}")

    def history(self, entity: str, start: float, end: float) -> list[tuple[float, dict]]:
        """[(시각, {state, attributes})] 시각순. 첫 줄은 start 시점의 값."""
        iso = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat()  # noqa: E731
        res = self._call("GET", f"/history/period/{iso(start)}", {
            "end_time": iso(end), "filter_entity_id": entity, "significant_changes_only": "0"})
        rows = res[0] if res else []
        out = []
        for s in rows:
            t = s.get("last_updated") or s.get("last_changed")
            out.append((max(start, datetime.fromisoformat(t).timestamp()), s))
        if not out:
            # 오래 안 바뀐 값은 HA 기록에서 지워져 빈 목록이 온다. 그 전부터 그대로였으면 지금 값을 쓴다
            now = self.state(entity)
            t = datetime.fromisoformat(now["last_updated"]).timestamp()
            if t < end:
                out.append((max(start, t), now))
        return sorted(out, key=lambda x: x[0])

    def forecast(self, entity: str) -> list[tuple[float, float, float]]:
        """[(시각, 기온, 구름 0~1)]"""
        r = self._call("POST", "/services/weather/get_forecasts", {"return_response": "true"},
                       {"entity_id": entity, "type": "hourly"})
        rows = r.get("service_response", r).get(entity, {}).get("forecast", [])
        out = []
        for f in rows:
            if f.get("temperature") is None:
                continue
            c = f.get("cloud_coverage")
            out.append((datetime.fromisoformat(f["datetime"]).timestamp(), float(f["temperature"]),
                        0.5 if c is None else float(c) / 100))
        return sorted(out)
