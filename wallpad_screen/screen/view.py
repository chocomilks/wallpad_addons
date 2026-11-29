"""HA 상태 → 월패드 화면에 그대로 그릴 데이터(뷰 모델).

앱은 계산하지 않고 받은 글자를 그리기만 하므로, 문구·계산 방식은 여기서만 바꾸면 된다.
섹션: weather / ev / meter — 섹션 단위로 바뀐 것만 앱에 보낸다.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

WEEKDAYS = "월화수목금토일"
CONDITIONS = {
    "clear-night": "맑음", "sunny": "맑음", "partlycloudy": "구름 조금", "cloudy": "흐림",
    "fog": "안개", "rainy": "비", "pouring": "폭우", "snowy": "눈", "snowy-rainy": "진눈깨비",
    "hail": "우박", "lightning": "뇌우", "lightning-rainy": "뇌우·비", "windy": "바람",
    "windy-variant": "바람·구름", "exceptional": "기상 특보",
}
# 화면 순서 (월패드 원격검침 애드온 항목 키)
METER_ORDER = [("elec", "전기"), ("heating", "난방"), ("hotwater", "온수"), ("water", "수도"), ("gas", "가스")]
UNITS = {"m3": "㎥", "m³": "㎥"}
TREND_PCT = 3.0  # 이 정도 이상 늘거나 줄어야 색을 입힌다
RATIO_HIDE = 20.0  # 지난달의 이 배수 이상이면 지난달이 너무 적은 것 → 증감 표시 안 함
ARRIVED_SHOW_S = 60  # 도착 표시 유지 시간

State = dict  # HA 상태 객체: {"state": str, "attributes": {...}, "last_changed": iso}


def _num(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None  # NaN 제외


def _ok(s: State | None) -> bool:
    return bool(s) and s.get("state") not in (None, "", "unknown", "unavailable")


def _deg(v) -> str:
    f = _num(v)
    return "—" if f is None else f"{round(f)}°"


def _local(iso: str, tz) -> datetime | None:
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(tz)
    except (AttributeError, ValueError):
        return None


# ---------------- 날씨 ----------------

def weather(st: State | None, forecast: list[dict] | None, now: datetime) -> dict:
    if not _ok(st):
        return {"temp": "—", "cond": "날씨 정보 없음", "icon": "", "hilo": "", "days": []}
    a = st.get("attributes", {})
    out = {"temp": _deg(a.get("temperature")), "cond": CONDITIONS.get(st["state"], st["state"]),
           "icon": st["state"], "hilo": "", "days": []}
    tz = now.tzinfo or timezone(timedelta(hours=9))
    today = now.date()
    days = []
    for f in forecast or []:
        dt = _local(f.get("datetime", ""), tz)
        if dt is None:
            continue
        if dt.date() == today and not out["hilo"]:
            parts = [f"최고 {_deg(f.get('temperature'))}", f"최저 {_deg(f.get('templow'))}"]
            pp = _num(f.get("precipitation_probability"))
            pr = _num(f.get("precipitation"))
            if pp is not None:
                parts.append(f"강수 {round(pp)}%")
            elif pr:
                parts.append(f"강수 {pr:g}mm")
            out["hilo"] = " · ".join(parts)
        elif dt.date() > today and len(days) < 3:
            days.append({"d": WEEKDAYS[dt.weekday()], "icon": f.get("condition") or "",
                         "t": f"{_deg(f.get('temperature'))} / {_deg(f.get('templow'))}"})
    out["days"] = days
    return out


# ---------------- 엘리베이터 ----------------

def elevator(states: dict[str, State], o: dict, now: datetime) -> dict:
    fl = states.get(o["ev_floor_entity"])
    floor = fl["state"] if _ok(fl) else "—"
    d = (states.get(o["ev_direction_entity"]) or {}).get("state")
    direction = d if d in ("up", "down") else "stop"
    home_n = _num((states.get(o.get("ev_home_floor_entity") or "") or {}).get("state"))
    home = str(int(home_n)) if home_n is not None else None

    cs = (states.get(o.get("ev_call_status_entity") or "") or {}).get("state")
    call = cs if cs in ("idle", "calling", "failed") else "idle"
    tracking = (states.get(o.get("ev_tracking_timer") or "") or {}).get("state") == "active"

    arrived = False
    ph = states.get(o.get("ev_phase_entity") or "")
    if ph and ph.get("state") == "arrived" and home and floor == home:
        changed = _local(ph.get("last_changed", ""), now.tzinfo or timezone.utc)
        arrived = changed is not None and (now - changed).total_seconds() < ARRIVED_SHOW_S

    if arrived:
        label = "도착했어요"
    else:
        label = {"up": "올라가는 중", "down": "내려가는 중"}.get(direction, "멈춤")
        if home:
            label += f" · 우리집 {home}층"
    return {"floor": floor, "dir": direction, "label": label, "call": call,
            "arrived": arrived, "keep_on": call == "calling" or tracking}


# ---------------- 원격검침 ----------------

def _amount(v: float) -> str:
    if v >= 100:
        return f"{v:,.0f}"
    if v >= 10:
        return f"{v:.1f}"
    return f"{v:.2f}".rstrip("0").rstrip(".") if v else "0"


def won_short(v) -> str:
    f = _num(v)
    if f is None:
        return "—"
    if f >= 10000:
        s = f"{f / 10000:.1f}".rstrip("0").rstrip(".")
        return f"{s}만원"
    return f"{f:,.0f}원"


def delta(prev: float | None, proj: float | None) -> tuple[str, str]:
    """월말 예상 vs 지난달 → (문구, up/down/flat).

    두 배 이상이면 % 대신 '지난달의 N배' (난방처럼 계절 따라 확 늘 때 +842% 같은 숫자를 피함),
    지난달이 너무 적어 RATIO_HIDE 배를 넘으면 비교가 무의미하므로 빈칸."""
    if not prev or proj is None or prev <= 0:
        return "", "flat"
    ratio = proj / prev
    if ratio >= RATIO_HIDE:
        return "", "flat"
    if ratio >= 2:
        n = f"{ratio:.1f}".rstrip("0").rstrip(".") if ratio < 10 else f"{ratio:.0f}"
        return f"지난달의 {n}배", "up"
    pct = (ratio - 1) * 100
    trend = "up" if pct >= TREND_PCT else "down" if pct <= -TREND_PCT else "flat"
    return f"{pct:+.0f}%", trend


def meter(states: dict[str, State], prefix: str) -> dict:
    tiles = []
    for key, name in METER_ORDER:
        st = states.get(f"{prefix}_{key}_month")
        if not _ok(st):
            continue
        a = st.get("attributes", {})
        month = _num(a.get("month", st["state"]))
        unit = a.get("unit") or a.get("unit_of_measurement") or ""
        unit = UNITS.get(unit, unit)
        tile = {"name": a.get("name") or name,
                "value": "—" if month is None else f"{_amount(month)} {unit}".strip(),
                "delta": "", "trend": "flat", "sub": ""}
        tile["delta"], tile["trend"] = delta(_num(a.get("prev_month")), _num(a.get("projected")))
        pc = _num(a.get("projected_cost"))
        if pc is not None:
            tile["sub"] = f"예상 {won_short(pc)}"
        elif _num(a.get("cost")) is not None:
            tile["sub"] = won_short(a.get("cost"))
        tiles.append(tile)

    footer = ""
    tot = states.get(f"{prefix}_cost_total")
    if _ok(tot):
        c = _num(tot["state"])
        p = _num(tot.get("attributes", {}).get("월말 예상"))
        if c is not None:
            footer = f"이번달 공과금 {c:,.0f}원"
            if p is not None:
                footer += f" · 월말 예상 {p:,.0f}원"
    return {"tiles": tiles, "footer": footer}


def watched(o: dict) -> list[str]:
    """HA 에서 지켜볼 엔티티 목록."""
    keys = ("weather_entity", "ev_floor_entity", "ev_direction_entity", "ev_call_status_entity",
            "ev_phase_entity", "ev_tracking_timer", "ev_home_floor_entity")
    ids = [o[k] for k in keys if o.get(k)]
    p = o.get("meter_prefix")
    if p:
        ids += [f"{p}_{k}_month" for k, _ in METER_ORDER] + [f"{p}_cost_total"]
    return ids
