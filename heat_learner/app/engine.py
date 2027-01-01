"""관찰 본체: 기록 → 학습 → 예측 채점 → 가상 운전 비교. 보일러에는 아무 명령도 보내지 않는다.

가상 운전(T_가상)은 실제 집에서 추정한 온도에 '난방을 다르게 했을 때의 차이'만 더해서 구한다.
창문, 손님, 요리처럼 모델이 모르는 일은 실제 온도에 이미 들어 있어서 양쪽에 똑같이 반영된다.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone

import numpy as np

from . import model, planner
from .model import DAY, DT, Params
from .store import STEP, Bins, bin_mean, load_json, save_json

log = logging.getLogger("heat_learner")
BLOCK_S = STEP * planner.BLOCK
HORIZ = (1, 3, 6, 12)
OFF_BELOW = 16.0
VERSION = 2
# 목표온도에서 얼마까지 내려가도 되는지: 아침(5~9시) / 낮 / 밤(23~5시) / 모두 외출
PROFILES = {"save": {"name": "절약형", "morning": -0.5, "day": -1.5, "night": -2.5, "away": -3.0},
            "even": {"name": "균형형", "morning": -0.3, "day": -1.0, "night": -1.5, "away": -2.5}}


def num(x):
    try:
        v = float(x)
        return v if np.isfinite(v) else np.nan
    except (TypeError, ValueError):
        return np.nan


def rnd(x, k=2):
    return None if x is None or not np.isfinite(x) else round(float(x), k)


class Engine:
    def __init__(self, ha, opts: dict, data: str):
        self.ha, self.o, self.data = ha, opts, data
        self.rooms = [r for r in opts.get("rooms", []) if r.get("climate")]
        self.lock = threading.RLock()
        s = load_json(os.path.join(data, "state.json"), {})
        if s and s.get("v") != VERSION:      # 저장 형식이나 읽는 방법이 바뀌면 HA 기록에서 다시 모은다
            for f in ("state.json", "bins.npz"):
                if os.path.exists(os.path.join(data, f)):
                    os.replace(os.path.join(data, f), os.path.join(data, f + ".old"))
            s = {}
        self.b = Bins(os.path.join(data, "bins.npz"))
        self.params = {k: Params.from_dict(v) for k, v in s.get("params", {}).items()}
        self.fitted = s.get("fitted", 0)          # 마지막 학습 시각
        self.live_from = s.get("live_from")       # 실시간 관찰 시작 시각
        self.cf = s.get("cf", {})                 # 가상 운전 상태
        self.pending = s.get("pending", [])       # 아직 채점하지 않은 예측
        self.scores = s.get("scores", [])         # [원점, 방번호, 시간, 모델오차, 그대로오차, 어제오차, 실시간여부]
        self.done = s.get("done", 0)              # 처리한 마지막 15분 칸 시각
        self.fc = s.get("fc", [])
        self.fc_at = s.get("fc_at", 0)
        self.lat, self.lon, self.tz = s.get("loc", [37.5, 127.0, "Asia/Seoul"])
        self.msg = "시작 중"
        self.error = None
        self.last_ok = 0.0
        self.saved = 0.0
        self.plans: dict = {}
        self.on_change = lambda: None

    # ---------- 시간 ----------
    def zone(self):
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(self.tz)
        except Exception:  # noqa: BLE001
            return timezone(timedelta(hours=9))

    def hours(self, ts):
        off = datetime.fromtimestamp(float(np.atleast_1d(ts)[0]), self.zone()).utcoffset().total_seconds()
        loc = np.asarray(ts, float) + off
        return loc % 86400 / 3600, ((loc // 86400 + 3) % 7).astype(int)     # 월=0

    # ---------- 기록 ----------
    def _events(self, ent, a, b, pick):
        return [(t, pick(s)) for t, s in self.ha.history(ent, a, b)]

    def collect(self, a: int, b: int) -> dict[str, np.ndarray]:
        n = (b - a) // STEP
        gone = {"unavailable", "unknown", None}
        plain = lambda s: num(s["state"])  # noqa: E731
        col: dict[str, np.ndarray] = {}
        for i, r in enumerate(self.rooms):
            hist = self.ha.history(r["climate"], a, b)
            at = lambda s, k: num((s.get("attributes") or {}).get(k)) if s["state"] not in gone else np.nan  # noqa: E731
            col[f"r{i}"] = bin_mean([(t, at(s, "current_temperature")) for t, s in hist], a, n)

            def valve(s):
                c, sp = at(s, "current_temperature"), at(s, "temperature")
                if not (np.isfinite(c) and np.isfinite(sp)):
                    return np.nan
                return 1.0 if s["state"] == "heat" and sp > c else 0.0
            col[f"u{i}"] = bin_mean([(t, valve(s)) for t, s in hist], a, n)
            if r.get("extra_temp"):
                f = plain if r["extra_temp"].startswith("sensor.") else lambda s: at(s, "current_temperature")
                col[f"x{i}"] = bin_mean(self._events(r["extra_temp"], a, b, f), a, n)
            if r.get("target"):
                col[f"g{i}"] = bin_mean(self._events(r["target"], a, b, plain), a, n)
        w = self.o.get("weather")
        if w:
            hist = self.ha.history(w, a, b)
            at = lambda s, k: num((s.get("attributes") or {}).get(k)) if s["state"] not in gone else np.nan  # noqa: E731
            col["to"] = bin_mean([(t, at(s, "temperature")) for t, s in hist], a, n)
            col["cl"] = bin_mean([(t, at(s, "cloud_coverage") / 100) for t, s in hist], a, n)
        ppl = [p for p in self.o.get("persons", []) if p]
        if ppl:
            H = [bin_mean(self._events(p, a, b, lambda s: np.nan if s["state"] in gone else float(s["state"] == "home")), a, n)
                 for p in ppl]
            A = np.array(H)
            col["home"] = np.where(np.isfinite(A).any(0), np.nansum(A, 0), np.nan)
        if self.o.get("heat_meter"):
            col["mt"] = bin_mean(self._events(self.o["heat_meter"], a, b, plain), a, n)
        return col

    def sync(self, now: float):
        """마지막 칸부터 지금까지 채운다. 하루씩 나눠 읽어 HA에 부담을 주지 않는다."""
        end = int(now // STEP * STEP)
        a = self.b.end if self.b.end else int((now - self.o.get("backfill_days", 10) * 86400) // 86400 * 86400)
        if end - a > 12 * 86400:
            a = end - 12 * 86400         # 오래 꺼져 있었으면 HA에 남은 기록만
        while a < end:
            e = min(end, a + 86400)
            c = self.collect(a, e)
            if self.b.t0 is None and not any(np.isfinite(c.get(f"r{i}", [np.nan])).any() for i in range(len(self.rooms))):
                a = e                    # 기록이 시작되기 전
                continue
            self.b.append(a, (e - a) // STEP, c)
            a = e

    def series(self, i: int, a: int, b: int):
        """i번 방의 [a,b) 입력. 날씨 빈칸은 앞뒤 값으로 잇는다."""
        g = lambda k: self.b.get(k)[a:b]  # noqa: E731
        ts = self.b.t0 + STEP * np.arange(a, b)
        to, cl = self._fill("to")[a:b], self._fill("cl", 0.5)[a:b]
        x = g(f"x{i}") if f"x{i}" in self.b.c else None
        return g(f"r{i}"), np.nan_to_num(g(f"u{i}")), to, model.sun_basis(ts, self.lat, self.lon, cl), x

    def _fill(self, k, default=0.0):
        v = self.b.get(k)
        ok = np.isfinite(v)
        if not ok.any():
            return np.full(len(v), default)
        return np.interp(np.arange(len(v)), np.nonzero(ok)[0], v[ok])

    def target(self, i: int, j: int) -> float:
        v = self.b.get(f"g{i}")[:j]
        ok = np.nonzero(np.isfinite(v))[0]
        return float(v[ok[-1]]) if len(ok) else np.nan

    # ---------- 학습 ----------
    def learn(self, j: int):
        """칸 j 이전 기록만으로 학습."""
        out, cold = {}, []
        for i in range(len(self.rooms)):
            r, u, to, sun, x = self.series(i, 0, j)
            if u.sum() * DT < 6:
                cold.append(i)
                continue
            p = model.fit(r, u, to, sun, x, start=self.params.get(str(i)) if self.params.get(str(i)) and self.params[str(i)].heated_h >= 6 else None)
            if p:
                out[str(i)] = p
        if cold:
            ref = list(out.values()) or [Params.prior()]
            pr = Params(np.exp(np.mean([np.log(p.a) for p in ref], 0)), [np.mean([p.q for p in ref]), .4, .4, .1])
            for i in cold:
                r, u, to, sun, x = self.series(i, 0, j)
                p = model.fit(r, u, to, sun, x, prior=pr)
                if p:
                    out[str(i)] = p
        self.params.update(out)

    # ---------- 온도 하한 ----------
    def arrival(self, j: int):
        """요일 구분(평일/주말)×시각별로 집에 사람이 있을 확률."""
        h = self.b.get("home")[:j]
        ok = np.isfinite(h)
        P = np.full((2, 24), np.nan)
        if ok.sum() < 3 * DAY:
            return P
        hr, wd = self.hours(self.b.ts()[:j])
        for w in (0, 1):
            for k in range(24):
                m = ok & (hr.astype(int) == k) & ((wd >= 5) == bool(w))
                if m.sum() >= 24:
                    P[w, k] = (h[m] > 0.5).mean()
        return P

    def low(self, prof: str, tgt: float, ts: np.ndarray, away: bool, P) -> np.ndarray:
        o = PROFILES[prof]
        h, wd = self.hours(ts)
        m0, m1, n0 = self.o.get("morning_start", 5), self.o.get("morning_end", 9), self.o.get("night_start", 23)
        off = np.where((h >= m0) & (h < m1), o["morning"], np.where((h >= n0) | (h < m0), o["night"], o["day"]))
        if away and self.o.get("use_away", True):
            p = P[(wd >= 5).astype(int), h.astype(int)]
            back = np.nonzero(np.where(np.isfinite(p), p >= 0.5, False) & (np.arange(len(ts)) >= 12))[0]
            k = back[0] if len(back) else min(len(ts), 120)
            off = off.astype(float)
            off[:k] = o["away"]
        return tgt + off

    # ---------- 15분마다 ----------
    def weather_ahead(self, t: float, n: int, j: int, live: bool):
        """(기온, 구름) 앞으로 n칸. 실시간이면 예보, 지난 기록을 돌릴 때는 실제 날씨."""
        ts = t + STEP * np.arange(n)
        if not live:
            to, cl = self._fill("to"), self._fill("cl", .5)
            k = np.minimum(np.arange(j, j + n), len(to) - 1)
            return to[k], cl[k]
        if self.fc and self.fc[-1][0] - t > 6 * 3600 and t - self.fc_at < 6 * 3600:
            f = np.array(self.fc)
            to, cl = np.interp(ts, f[:, 0], f[:, 1]), np.interp(ts, f[:, 0], f[:, 2])
            last = self._fill("to")[j - 1]          # 지금 기온과의 차이는 6시간에 걸쳐 줄인다
            return to + (last - to[0]) * np.exp(-np.arange(n) * DT / 3), cl
        k = np.maximum(j - DAY + np.arange(n) % DAY, 0)   # 예보가 없으면 어제와 같다고 본다
        return self._fill("to")[k], self._fill("cl", .5)[k]

    def step(self, t: int, live: bool):
        """시각 t(15분 경계)에서 모든 방을 추정하고 가상 운전을 한 칸 진행."""
        j = self.b.idx(t)
        if j < DAY:
            return
        home = self.b.get("home")[max(0, j - 6):j]
        away = bool(np.isfinite(home).any() and np.nanmax(home) < 0.5)
        P = self.arrival(j) if away else None
        to_f, cl_f = self.weather_ahead(t, planner.HORIZON, j, live)
        ts_f = t + STEP * np.arange(planner.HORIZON)
        sun_f = model.sun_basis(ts_f, self.lat, self.lon, cl_f)
        for i in range(len(self.rooms)):
            p = self.params.get(str(i))
            if not p:
                continue
            r, u, to, sun, x = self.series(i, j - DAY, j)
            est = model.estimate(p, r, u, to, sun, x)
            if est is None or not np.isfinite(r[-3:]).any():
                self.cf.pop(str(i), None)        # 연결이 끊기면 비교도 처음부터
                continue
            s, d, path = est
            self.b.get(f"e{i}")[j - 3:j] = path[-3:]
            tgt = self.target(i, j)
            active = np.isfinite(tgt) and tgt >= OFF_BELOW
            st = self.cf.setdefault(str(i), {})
            for k in PROFILES:
                c = st.get(k)
                if c is None or c["t"] != t - BLOCK_S:
                    c = {"dx": [0.0, 0.0], "u": None, "run": 0}
                dx = np.array(c["dx"])
                if c["u"] is not None:
                    for q in range(3):
                        dx = p.M @ dx + p.B[:, 1] * p.q * (c["u"] - u[-3 + q])
                        self.b.get(f"v{k}{i}")[j - 3 + q] = path[-3 + q] + dx[0]
                        self.b.get(f"w{k}{i}")[j - 3 + q] = c["u"]
                if active:
                    low = self.low(k, tgt, ts_f, away, P)
                    on = planner.plan(p, s + dx, to_f, sun_f, low, d, before=c["run"])
                    self.b.get(f"l{k}{i}")[j - 3:j] = low[0]
                    nu = float(on[0])
                    if live:
                        self.plans[f"{k}{i}"] = {"t": t, "on": [int(q) for q in on], "low": low[::3].round(2).tolist(),
                                                 "T": p.run(s + dx, np.repeat(on.astype(float), 3), to_f, sun_f, d)[1::3, 0].round(2).tolist()}
                else:
                    nu = None
                    dx[:] = 0
                    self.plans.pop(f"{k}{i}", None)
                st[k] = {"dx": [float(q) for q in dx], "u": nu, "run": c["run"] + 1 if nu else 0, "t": t}
            if t % 3600 == 0:                    # 한 시간마다 예측을 적어 둔다
                self.pending.append({"t": t, "i": i, "p": p.to_dict(), "s": [float(q) for q in s], "d": d, "live": live,
                                     "to": to_f[:145:12].round(2).tolist(), "cl": cl_f[:145:12].round(2).tolist()})

    def score(self, end: int):
        """예측 시점에서 시간이 지나면, 그동안 실제로 난방한 대로 계산해 실제 온도와 비교."""
        keep = []
        for q in self.pending:
            if q["t"] + HORIZ[-1] * 3600 > end:
                keep.append(q)
                continue
            j, i, n = self.b.idx(q["t"]), q["i"], HORIZ[-1] * 12
            if j < DAY:
                continue
            p = Params.from_dict(q["p"])
            ts = q["t"] + STEP * np.arange(n)
            g = np.arange(n) / 12
            to, cl = np.interp(g, np.arange(13), q["to"]), np.interp(g, np.arange(13), q["cl"])
            T = p.run(q["s"], np.nan_to_num(self.b.get(f"u{i}")[j:j + n]), to, model.sun_basis(ts, self.lat, self.lon, cl), q["d"])[:, 0]
            c, hw, _ = model.observe(self.b.get(f"r{i}")[j:j + n])
            yest = self.b.get(f"e{i}")[max(0, j - DAY):j - DAY + n]
            miss = lambda v, k: float(np.sign(v - c[k]) * max(0.0, abs(v - c[k]) - hw[k]))  # noqa: E731
            for h in HORIZ:
                k = h * 12 - 1
                if np.isfinite(c[k]):
                    y = yest[k] if k < len(yest) and np.isfinite(yest[k]) else q["s"][0]
                    self.scores.append([q["t"], i, h, round(miss(T[k], k), 3), round(miss(q["s"][0], k), 3), round(miss(y, k), 3), int(q["live"])])
        self.pending = keep
        self.scores = self.scores[-40000:]

    # ---------- 흐름 ----------
    def catch_up(self, now: float):
        """처리하지 않은 15분 칸을 차례로 돌린다. 처음에는 지난 기록으로 연습한다."""
        end = int(self.b.end // BLOCK_S * BLOCK_S)
        t = self.done + BLOCK_S if self.done else int((self.b.t0 + 3 * 86400) // BLOCK_S * BLOCK_S)
        total = max(1, (end - t) // BLOCK_S + 1)
        k = 0
        while t <= end:
            live = bool(self.live_from) and t >= self.live_from
            if t - self.fitted >= 86400 or not self.params:
                h = self.hours([t])[0][0]
                if not self.params or 3 <= h < 4 or t - self.fitted >= 2 * 86400:
                    if total > 50:
                        self.msg = f"지난 기록으로 배우는 중 ({100 * k // total}%)"
                    with self.lock:
                        self.learn(self.b.idx(t))
                    self.fitted = t
            with self.lock:
                self.step(t, live and now - t < 1800)
                if t % 3600 == 0:
                    self.score(t)
            self.done = t
            t += BLOCK_S
            k += 1
            if k % 96 == 0:
                self.msg = f"지난 기록으로 배우는 중 ({100 * k // total}%)"
                time.sleep(0.05)

    def refresh_forecast(self, now: float):
        if now - self.fc_at < 1800 or not self.o.get("weather"):
            return
        try:
            f = self.ha.forecast(self.o["weather"])
            if f:
                self.fc, self.fc_at = [list(q) for q in f], now
        except Exception as e:  # noqa: BLE001
            log.warning("예보를 받지 못함: %s", e)

    def tick(self, now: float | None = None):
        now = now or time.time()
        first = self.b.t0 is None
        if first or now - self.last_ok > 86400:
            c = self.ha.config()
            self.lat, self.lon, self.tz = c["latitude"], c["longitude"], c["time_zone"]
        if first:
            self.msg = "HA에 남은 기록을 읽는 중"
        self.refresh_forecast(now)
        with self.lock:
            self.sync(now)
        if self.b.t0 is None:
            self.msg, self.error = "기록 없음", "온도 기록을 찾지 못했어요. 옵션의 온도조절기 이름을 확인하세요."
            return
        if self.b.n < 3 * DAY:
            self.msg = "기록 모으는 중 (3일 필요)"
        else:
            if not self.live_from:
                self.live_from = int(now // BLOCK_S * BLOCK_S)
            self.catch_up(now)
            self.msg = "관찰 중"
        self.error = None
        self.last_ok = now
        if now - self.saved >= 900:      # 기록과 상태를 함께 저장해야 다시 켰을 때 어긋나지 않는다
            self.save()
            self.saved = now
        self.on_change()

    def save(self):
        with self.lock:
            self.b.save()
            save_json(os.path.join(self.data, "state.json"), {"v": VERSION,
                "params": {k: p.to_dict() for k, p in self.params.items()}, "fitted": self.fitted,
                "live_from": self.live_from, "cf": self.cf, "pending": self.pending, "scores": self.scores,
                "done": self.done, "fc": self.fc, "fc_at": self.fc_at, "loc": [self.lat, self.lon, self.tz]})

    def loop(self):
        while True:
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001
                self.error = f"{type(e).__name__}: {e}"
                log.exception("처리 실패")
                self.on_change()
            time.sleep(STEP - time.time() % STEP + 20)
