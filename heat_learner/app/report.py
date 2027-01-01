"""화면과 센서에 보여줄 요약."""
from __future__ import annotations

import time

import numpy as np

from . import model
from .engine import HORIZ, OFF_BELOW, PROFILES, Engine, rnd
from .model import DAY, DT
from .store import STEP

DAYS = 14


def energy(e: Engine) -> dict:
    """열량계와 난방 시간으로 '한 시간 켜면 몇 kWh'를 구한다. 열량계 눈금이 10kWh라 집 전체 평균만 쓴다."""
    m = e.b.get("mt")
    ok = np.nonzero(np.isfinite(m))[0]
    if len(ok) < 2:
        return {}
    a, b = ok[0], ok[-1]
    hrs = sum(np.nansum(e.b.get(f"u{i}")[a:b]) * DT for i in range(len(e.rooms)))
    kwh = (m[b] - m[a]) * 1000
    if hrs < 20 or kwh < 50:
        return {}
    return {"per_h": kwh / hrs, "per_day": kwh / ((b - a) / DAY)}


def compare(e: Engine, i: int, k: str, a: int) -> dict | None:
    """같은 기간의 실제와 가상 운전 비교."""
    b = e.b
    w = b.get(f"w{k}{i}")[a:]
    ok = np.isfinite(w) & np.isfinite(b.get(f"e{i}")[a:])
    if ok.sum() < DAY:
        return None
    ts = b.ts()[a:]
    h = e.hours(ts)[0]
    act, cf, u = b.get(f"e{i}")[a:], b.get(f"v{k}{i}")[a:], np.nan_to_num(b.get(f"u{i}")[a:])
    g = b.get(f"g{i}")[a:]
    days = ok.sum() / DAY
    am = ok & (h >= e.o.get("morning_start", 5)) & (h < e.o.get("morning_end", 9))
    cold = lambda T: float(np.nansum((T < g - 0.6)[am]) * 5 / days)  # noqa: E731
    return {"days": rnd(days, 1), "act_h": rnd(u[ok].sum() * DT / days), "cf_h": rnd(w[ok].sum() * DT / days),
            "act_cold": rnd(cold(act), 0), "cf_cold": rnd(cold(cf), 0),
            "act_am": rnd(np.nanmean(act[am]) if am.any() else np.nan, 1), "cf_am": rnd(np.nanmean(cf[am]) if am.any() else np.nan, 1),
            "act_mean": rnd(np.nanmean(act[ok]), 1), "cf_mean": rnd(np.nanmean(cf[ok]), 1),
            "act_max": rnd(np.nanpercentile(act[ok], 98), 1), "cf_max": rnd(np.nanpercentile(cf[ok], 98), 1)}


def accuracy(e: Engine, i: int | None, since: float, live_only=False) -> dict:
    S = np.array([s for s in e.scores if s[0] >= since and (i is None or s[1] == i) and (s[6] or not live_only)], float)
    out = {}
    for h in HORIZ:
        q = S[S[:, 2] == h] if len(S) else S
        if len(q) >= 12:
            A = np.abs(q[:, 3:6]).mean(0)
            out[str(h)] = {"n": len(q), "err": rnd(A[0]), "same": rnd(A[1]), "yday": rnd(A[2]), "bias": rnd(q[:, 3].mean()),
                           "hit": rnd(100 * (np.abs(q[:, 3]) <= 0.25).mean(), 0)}
    return out


def trait(p) -> dict:
    imp = p.impulse(DAY, 6)          # 30분 켰을 때
    peak = int(np.argmax(imp))
    half = np.nonzero(imp[:peak + 1] >= imp[peak] / 2)[0]
    free = p.run([10, 10], np.zeros(DAY), np.zeros(DAY), np.zeros((DAY, 2)), -p.g)[:, 0]
    return {"gain30": rnd(imp[peak]), "peak_h": rnd(peak * DT, 1), "half_h": rnd(half[0] * DT, 1),
            "sun": rnd(max(p.s1, p.s2), 2), "loss": rnd(10 - free[96], 1), "heated_h": rnd(p.heated_h, 0), "days": rnd(p.days, 0)}


def view(e: Engine, hours: int = 48) -> dict:
    with e.lock:
        b = e.b
        out = {"msg": e.msg, "error": e.error, "now": int(time.time()), "rooms": [], "profiles": {k: v["name"] for k, v in PROFILES.items()},
               "live_from": e.live_from, "updated": int(e.last_ok)}
        if b.t0 is None or not e.params:
            return out
        now = b.end
        a = max(0, b.n - DAYS * DAY)
        live_days = (now - e.live_from) / 86400 if e.live_from else 0
        en = energy(e)
        price = float(e.o.get("heat_price_per_kwh", 99.4))
        c0 = max(0, b.n - hours * 12)
        pick = lambda v: [rnd(x) for x in v[c0::3]]  # noqa: E731
        tot = {k: [0.0, 0.0, 0.0, 0.0] for k in PROFILES}
        act_rooms = []
        for i, r in enumerate(e.rooms):
            p = e.params.get(str(i))
            tgt = e.target(i, b.n)
            on = bool(np.isfinite(tgt) and tgt >= OFF_BELOW)
            q = {"name": r["name"], "target": rnd(tgt, 0), "active": on, "reading": rnd(b.get(f"r{i}")[-1] if b.n else np.nan, 0),
                 "temp": rnd(b.get(f"e{i}")[-3:][np.isfinite(b.get(f"e{i}")[-3:])][-1], 1) if np.isfinite(b.get(f"e{i}")[-3:]).any() else None,
                 "acc": accuracy(e, i, now - DAYS * 86400), "cmp": {}, "plan": {}, "trait": trait(p) if p else None}
            q["chart"] = {"t0": int(b.t0 + c0 * STEP), "dt": 3 * STEP, "act": pick(b.get(f"e{i}")), "u": pick(np.nan_to_num(b.get(f"u{i}")))}
            for k in PROFILES:
                q["chart"][k] = pick(b.get(f"v{k}{i}"))
                q["chart"]["u_" + k] = pick(b.get(f"w{k}{i}"))
                q["chart"]["low_" + k] = pick(b.get(f"l{k}{i}"))
                c = compare(e, i, k, a) if on else None
                if c:
                    q["cmp"][k] = c
                    for z, v in enumerate((c["act_h"], c["cf_h"], c["act_cold"], c["cf_cold"])):
                        tot[k][z] += v or 0
                if f"{k}{i}" in e.plans:
                    q["plan"][k] = e.plans[f"{k}{i}"]
            if on:
                act_rooms.append(i)
            out["rooms"].append(q)
        out["total"] = {}
        for k, (ah, ch, ac, cc) in tot.items():
            if ah > 0:
                s = (ah - ch) / ah
                out["total"][k] = {"act_h": rnd(ah), "cf_h": rnd(ch), "save": rnd(100 * s, 1), "act_cold": rnd(ac / len(act_rooms), 0), "cf_cold": rnd(cc / len(act_rooms), 0),
                                   "won_month": rnd((ah - ch) * en["per_h"] * price * 30, 0) if en else None}
        out["energy"] = {k: rnd(v, 1) for k, v in en.items()}
        out["acc"] = accuracy(e, None, now - DAYS * 86400)
        # ---------- 적용해도 되는지 ----------
        A = [accuracy(e, i, now - DAYS * 86400, True).get("6") for i in act_rooms]
        have = bool(A) and all(x and x["n"] >= 48 for x in A)
        seen = max(1, b.n - max(a, b.idx(e.live_from) if e.live_from else a))
        miss = max([float(np.isnan(b.get(f"r{i}")[-seen:]).mean()) for i in act_rooms] or [1.0])
        to = b.get("to")[-seen:]
        dm = [np.nanmean(to[z:z + DAY]) for z in range(0, len(to) - DAY + 1, DAY) if np.isfinite(to[z:z + DAY]).any()]
        span = max(dm) - min(dm) if len(dm) > 1 else 0.0
        T = out["total"].get("save", {})
        worst = max((x["err"] for x in A if x), default=None)
        # 오차가 이미 0.1도 이하면 더 정확한지 따질 필요가 없다
        skills = [1 - x["err"] / max(min(x["same"], x["yday"]), 0.02) for x in A if x and x["err"] > 0.1]
        skill = min(skills, default=1.0)
        bias = max((abs(x["bias"]) for x in A if x), default=None)
        out["checks"] = [
            {"k": "days", "name": "14일 이상 관찰", "ok": bool(live_days >= 14), "now": f"{live_days:.1f}일"},
            {"k": "err", "name": "6시간 뒤 온도 오차 0.35도 이하", "ok": bool(have and worst <= 0.35), "now": f"{worst:.2f}도" if have else "모으는 중"},
            {"k": "skill", "name": "어림짐작보다 20% 이상 정확", "ok": bool(have and skill >= 0.2), "now": (f"{100 * skill:+.0f}%" if skills else "오차가 아주 작음") if have else "모으는 중"},
            {"k": "bias", "name": "한쪽으로 치우침 0.3도 이하", "ok": bool(have and bias <= 0.3), "now": f"{bias:.2f}도" if have else "모으는 중"},
            {"k": "span", "name": "추운 날과 덜 추운 날을 모두 겪음 (하루 평균 6도 차이)", "ok": bool(span >= 6), "now": f"{span:.1f}도 차이"},
            {"k": "gap", "name": "빠진 기록 5% 이하", "ok": bool(miss <= 0.05), "now": f"{100 * miss:.1f}%"},
            {"k": "cold", "name": "아침 추운 시간이 줄어듦 (절약형)", "ok": bool(T and T["cf_cold"] <= max(10, 0.5 * T["act_cold"])),
             "now": f"하루 {T['act_cold']:.0f}분 → {T['cf_cold']:.0f}분" if T else "모으는 중"},
            {"k": "save", "name": "난방 시간이 늘지 않음 (절약형)", "ok": bool(T and T["save"] >= 0), "now": f"{-T['save']:+.1f}%" if T else "모으는 중"}]
        out["ready"] = sum(c["ok"] for c in out["checks"])
        out["verdict"] = "적용 검토 가능" if out["ready"] == len(out["checks"]) else "관찰 중"
        out["live_days"] = rnd(live_days, 1)
        return out
