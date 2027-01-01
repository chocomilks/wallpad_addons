"""가상 집 4칸의 기록을 HA처럼 돌려주는 가짜."""
from datetime import datetime, timezone

import numpy as np

from . import sim

ROOMS = [{"name": n, "climate": f"climate.heater_{i+1}", "extra_temp": f"climate.ac_{i+1}", "target": f"input_number.t{i+1}"}
         for i, n in enumerate(["방1", "방2", "방3", "방4"])]
OPTS = {"rooms": ROOMS, "weather": "weather.home", "heat_meter": "sensor.meter", "persons": ["person.a"], "backfill_days": 10,
        "heat_price_per_kwh": 99.4}


class FakeHa:
    def __init__(self, days=30, seed=1, cold=-3):
        self.ts, self.to, self.cl = sim.weather(days, seed, cold)
        self.now = None
        self.d, hrs = [], 0
        for k in range(4):
            off = k == 1
            R, U, T = sim.House(k, seed).run(self.ts, self.to, self.cl, (lambda m, r: 0.) if off else sim.v2(24, [45, 30, 30, 45][k], 90), seed=k)
            self.d.append((R, U, T))
            hrs = hrs + U
        self.meter = np.floor((38000 + np.cumsum(hrs) / 12 * 2.2) / 10) / 100
        h = (self.ts + 32400) % 86400 / 3600
        wd = ((self.ts + 32400) // 86400 + 3) % 7
        self.home = ~((wd < 5) & (h >= 9.2) & (h < 14))
        self.ac = [np.round(T - 0.6 + 0.2 * k) for k, (_, _, T) in enumerate(self.d)]
        self.down = False

    def config(self):
        return {"latitude": 37.5, "longitude": 127.0, "time_zone": "Asia/Seoul"}

    def _val(self, e, j):
        if e.startswith("climate.heater_"):
            k = int(e[-1]) - 1
            R, U, _ = self.d[k]
            # 5분 평균 r, u를 분 단위 계단으로 되돌린다
            out = []
            lo = np.floor(R[j] + 1e-9)
            f = R[j] - lo
            out.append((0, lo + 1 if f > 0.02 else lo))
            if 0.02 < f < 0.98:
                out.append((300 * f, lo))
            on = U[j]
            return [(dt, {"state": "heat", "attributes": {"current_temperature": v, "temperature": 30.0 if (dt < 300 * on) else 5.0}})
                    for dt, v in out] + ([(300 * on, {"state": "heat", "attributes": {"current_temperature": out[-1][1], "temperature": 5.0}})] if 0.02 < on < 0.98 else [])
        v = {"a": self.ac[int(e[-1]) - 1] if e.startswith("climate.ac") else None, "w": None}
        if e.startswith("climate.ac"):
            return [(0, {"state": "off", "attributes": {"current_temperature": v["a"][j], "temperature": 27}})]
        if e.startswith("input_number"):
            return [(0, {"state": "15" if e[-1] == "2" else "24", "attributes": {}})]
        if e.startswith("weather"):
            return [(0, {"state": "sunny", "attributes": {"temperature": round(self.to[j], 1), "cloud_coverage": round(100 * self.cl[j])}})]
        if e.startswith("sensor"):
            return [(0, {"state": str(self.meter[j]), "attributes": {}})]
        if e.startswith("person"):
            return [(0, {"state": "home" if self.home[j] else "not_home", "attributes": {}})]
        raise KeyError(e)

    def history(self, e, a, b):
        if self.down:
            raise OSError("연결 안 됨")
        out = []
        b = min(b, self.now)
        for j in range(max(0, int((a - self.ts[0]) // 300)), min(len(self.ts), int((b - self.ts[0] + 299) // 300))):
            for dt, s in sorted(self._val(e, j), key=lambda x: x[0]):
                out.append((self.ts[j] + dt, s))
        return out

    def forecast(self, e):
        k = int((self.now - self.ts[0]) // 3600) * 12
        g = np.random.default_rng(k)
        idx = [j for j in range(k, min(k + 48 * 12, len(self.ts)), 12)]
        return [(float(self.ts[j]), float(self.to[j] + g.normal(0, .3) + .02 * (j - k) / 12), float(self.cl[j])) for j in idx]
