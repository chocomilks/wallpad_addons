/*
 * ev-floor-card — 엘리베이터 층수 카드 (현관 대시보드 층수 화면용)
 *
 * 월패드 대기화면 앱(FloorView / ChevronView)과 같은 표현:
 *  - 층수가 바뀌면 숫자가 굴러간다. 방향은 숫자 비교(B1=-1)로 정한다 — 도착 순간 방향 센서가
 *    멈춤·반대로 먼저 바뀌어도 올라와 도착하면 아래에서 올라오게.
 *  - 이동 중(현황 보기·호출 추적 중이고 방향이 up/down)에는 숫자 오른쪽 셰브론 3개가 이동 방향으로 흐른다.
 *  - 숫자 색: 호출 실패 tomato · 도착 lightgreen · 거의 도착 orange · 호출 추적/이동 lightblue · 그 외 기본 글자색
 *    (기존 층수 화면 button-card 템플릿과 같은 규칙)
 *
 * 층수 화면 가운데 카드 전체(위 라벨 · 가운데 층수 · 아래 상태 문구)를 그린다. 상태 문구 규칙도 기존 템플릿과 같다.
 * button-card 안에 넣지 않는다: 그 안의 카드는 리소스가 늦게 오면 '구성 오류'로 남고 다시 그려지지 않음
 * (vertical-stack 등 일반 위치에선 HA 가 코드 도착 뒤 다시 그려 준다).
 * 애니메이션은 requestAnimationFrame 으로 직접 계산(CSS transition 없이) — 0.7초마다 다시 그려도 끊기지 않게.
 *
 * 설정 (모두 생략 가능):
 *   type: custom:ev-floor-card
 *   entity: sensor.wallpad_elevator_elevator_floor
 *   direction_entity: sensor.wallpad_elevator_elevator_direction
 *   tracking_timer: timer.elevator_tracking
 *   monitor_timer: timer.elevator_monitor
 *   phase_entity: input_select.elevator_phase
 *   call_status_entity: input_select.elevator_call_status
 *   weight: 300            # 숫자 굵기 (월패드처럼 얇게)
 *   label: 엘리베이터 현재 위치
 *   min_height: calc(100vh - 300px)
 */
const EV_FLOOR_CARD_VERSION = "1.1.1";
const ROLL_MS = 600;
const CHEVRON_PERIOD_MS = 1100;
const ARRIVED_RECENT_MS = 60000;

const DEFAULTS = {
  entity: "sensor.wallpad_elevator_elevator_floor",
  direction_entity: "sensor.wallpad_elevator_elevator_direction",
  tracking_timer: "timer.elevator_tracking",
  monitor_timer: "timer.elevator_monitor",
  phase_entity: "input_select.elevator_phase",
  call_status_entity: "input_select.elevator_call_status",
  weight: 300,
  label: "엘리베이터 현재 위치",
  min_height: "calc(100vh - 300px)",
};

/** "7" → 7, "B1" → -1, 그 외 null */
function evLevel(f) {
  if (f == null) return null;
  const t = String(f).trim().toUpperCase();
  const m = /^(B?)(\d+)$/.exec(t);
  if (!m) return null;
  const n = parseInt(m[2], 10);
  return m[1] ? -n : n;
}

/** 이전·새 층 → 굴러갈 방향 ("up" | "down" | null=교차 페이드) */
function evRollDir(oldF, newF, dir) {
  const a = evLevel(oldF);
  const b = evLevel(newF);
  if (a != null && b != null && a !== b) return b > a ? "up" : "down";
  return dir === "up" || dir === "down" ? dir : null;
}

/** 현재 HA 상태 → 표시 상태 {floor, dir, moving, color} */
function evView(states, c, now) {
  const st = (id) => (states[id] || {}).state;
  let floor = st(c.entity);
  if (floor == null || floor === "unavailable" || floor === "unknown") floor = "-";
  const d = st(c.direction_entity) || "";
  const t = st(c.tracking_timer);
  const m = st(c.monitor_timer) || "idle";
  const p = st(c.phase_entity);
  const call = st(c.call_status_entity);
  const ph = states[c.phase_entity];
  const recent = ph ? now - new Date(ph.last_changed).getTime() < ARRIVED_RECENT_MS : false;
  const live = t === "active" || m === "active";
  const dirMoving = d === "up" || d === "down";
  let color = "var(--primary-text-color)";
  if (call === "failed") color = "tomato";
  else if (p === "arrived" && (t === "active" || recent)) color = "lightgreen";
  else if (t === "active" && p === "near") color = "orange";
  else if (t === "active") color = "lightblue";
  else if (m === "active" && dirMoving) color = "lightblue";
  let sub;
  if (call === "failed") sub = "호출 실패";
  else if (t === "active") {
    sub = p === "wait" ? "호출 접수 중…" : p === "near" ? "거의 도착!" : p === "arrived" ? "도착했어요"
      : d === "up" ? "올라가는 중" : d === "down" ? "내려가는 중" : "이동 중";
  } else if (m === "active") {
    sub = d === "up" ? "올라가는 중" : d === "down" ? "내려가는 중" : "현황 보는 중";
  } else sub = p === "arrived" && recent ? "도착했어요" : "대기 중";
  return { floor, dir: dirMoving ? d : "stop", moving: live && dirMoving, color, sub };
}

class EvFloorCard extends HTMLElement {
  setConfig(config) {
    this._c = Object.assign({}, DEFAULTS, config || {});
    if (this._root) this._applyConfig();
  }

  _applyConfig() {
    const c = this._c || DEFAULTS;
    this._root.querySelector(".num").style.fontWeight = c.weight;
    this._label.textContent = c.label;
    this._label.style.display = c.label ? "" : "none";
    this._cardEl.style.minHeight = c.min_height;
  }

  set hass(hass) {
    this._hass = hass;
    this._update();
  }

  getCardSize() {
    return 6;
  }

  connectedCallback() {
    this._build();
    this._update();
  }

  disconnectedCallback() {
    if (this._raf) cancelAnimationFrame(this._raf);
    this._raf = null;
    this._finishRoll();
  }

  _build() {
    if (this._root) return;
    const r = this.attachShadow({ mode: "open" });
    r.innerHTML = `
      <style>
        :host { display: block; }
        .card { box-sizing: border-box; display: flex; flex-direction: column; align-items: center;
                background: #000; padding: 16px; color: var(--primary-text-color); }
        .label { font-size: 6vmin; opacity: 0.7; }
        .mid { flex: 1; display: flex; align-items: center; justify-content: center; font-size: 42vmin; line-height: 1; }
        .sub { font-size: 8vmin; font-weight: 600; }
        /* 숫자만 흐름에 두고 셰브론은 숫자 오른쪽에 겹쳐 띄움 → 셰브론 유무와 상관없이 숫자는 정가운데 */
        .wrap { position: relative; display: flex; align-items: center; justify-content: center; }
        .num { position: relative; overflow: hidden; height: 1.08em; text-align: center; }
        .num .sizer { visibility: hidden; display: block; white-space: nowrap; line-height: 1.08em; padding: 0 0.04em; }
        .num .t { position: absolute; left: 0; right: 0; top: 0; white-space: nowrap; line-height: 1.08em;
                  will-change: transform, opacity; }
        svg { position: absolute; left: 100%; top: 50%; margin-left: 0.1em; transform: translateY(-50%);
              width: 0.24em; height: 0.66em; overflow: visible; }
        polyline { fill: none; stroke: lightblue; stroke-width: 9; stroke-linecap: round; stroke-linejoin: round; }
      </style>
      <div class="card">
        <div class="label"></div>
        <div class="mid"><div class="wrap">
          <div class="num"><span class="sizer"></span><span class="t a"></span><span class="t b"></span></div>
          <svg viewBox="0 0 40 110" aria-hidden="true"><polyline/><polyline/><polyline/></svg>
        </div></div>
        <div class="sub"></div>
      </div>`;
    this._root = r;
    this._sizer = r.querySelector(".sizer");
    this._cur = r.querySelector(".a");
    this._spare = r.querySelector(".b");
    this._spare.style.opacity = "0";
    this._svg = r.querySelector("svg");
    this._lines = Array.from(r.querySelectorAll("polyline"));
    this._label = r.querySelector(".label");
    this._subEl = r.querySelector(".sub");
    this._cardEl = r.querySelector(".card");
    this._applyConfig();
    this._dir = null;
  }

  _update() {
    if (!this._root || !this._hass || !this._c) return;
    const v = evView(this._hass.states, this._c, Date.now());
    this._cur.style.color = v.color;
    this._spare.style.color = v.color;
    if (this._subEl.textContent !== v.sub) this._subEl.textContent = v.sub;
    this._setFloor(v.floor, v.dir);
    this._setChevrons(v.moving ? v.dir : null);
  }

  // ---------- 층수 롤링 ----------

  _setFloor(text, dir) {
    const old = this._cur.textContent;
    if (old === text) return;
    this._finishRoll();
    if (!old || !this.isConnected) {
      this._cur.textContent = text;
      this._sizer.textContent = text;
      return;
    }
    const roll = evRollDir(old, text, dir);
    const inEl = this._spare;
    const outEl = this._cur;
    inEl.textContent = text;
    this._sizer.textContent = text.length >= old.length ? text : old; // 나가는 숫자가 더 길면 잘리지 않게
    this._cur = inEl;
    this._spare = outEl;
    this._roll = { inEl, outEl, from: roll === "down" ? -1 : roll === "up" ? 1 : 0, start: performance.now(), text };
    this._applyRoll(0);
    this._kick();
  }

  _applyRoll(t) {
    const r = this._roll;
    const e = 1 - Math.pow(1 - t, 3); // easeOutCubic
    if (r.from) {
      r.inEl.style.transform = `translateY(${r.from * 1.08 * (1 - e)}em)`;
      r.outEl.style.transform = `translateY(${-r.from * 1.08 * e}em)`;
      r.inEl.style.opacity = String(0.3 + 0.7 * e);
      r.outEl.style.opacity = String(1 - e);
    } else {
      r.inEl.style.transform = "";
      r.inEl.style.opacity = String(e);
      r.outEl.style.opacity = String(1 - e);
    }
  }

  _finishRoll() {
    const r = this._roll;
    if (!r) return;
    this._roll = null;
    r.inEl.style.transform = "";
    r.inEl.style.opacity = "1";
    r.outEl.style.transform = "";
    r.outEl.style.opacity = "0";
    this._sizer.textContent = r.text;
  }

  // ---------- 셰브론 ----------

  _setChevrons(dir) {
    if (dir === this._dir) return;
    this._dir = dir;
    this._svg.style.visibility = dir ? "visible" : "hidden";
    if (dir) {
      // 위(0)부터 3개: up 이면 ^ 모양, down 이면 v 모양
      this._lines.forEach((pl, i) => {
        const top = 8 + i * 34;
        pl.setAttribute("points", dir === "up" ? `4,${top + 22} 20,${top} 36,${top + 22}` : `4,${top} 20,${top + 22} 36,${top}`);
      });
      this._kick();
    }
  }

  _drawChevrons(now) {
    const up = this._dir === "up";
    const phase = (now % CHEVRON_PERIOD_MS) / CHEVRON_PERIOD_MS;
    this._lines.forEach((pl, i) => {
      const order = up ? 2 - i : i; // 흐름: 올라갈 땐 아래부터, 내려갈 땐 위부터
      let x = phase - order / 3;
      if (x < 0) x += 1;
      const glow = x < 0.3 ? x / 0.3 : x < 0.6 ? 1 - (x - 0.3) / 0.3 : 0;
      pl.style.opacity = String(0.18 + 0.82 * glow);
    });
  }

  // ---------- 프레임 루프 (움직일 것이 있을 때만) ----------

  _kick() {
    if (this._raf || !this.isConnected) return;
    const frame = (now) => {
      this._raf = null;
      if (this._roll) {
        const t = (now - this._roll.start) / ROLL_MS;
        if (t >= 1) this._finishRoll();
        else this._applyRoll(t);
      }
      if (this._dir) this._drawChevrons(now);
      if (this._roll || this._dir) this._raf = requestAnimationFrame(frame);
    };
    this._raf = requestAnimationFrame(frame);
  }
}

if (!customElements.get("ev-floor-card")) {
  customElements.define("ev-floor-card", EvFloorCard);
  window.customCards = window.customCards || [];
  window.customCards.push({ type: "ev-floor-card", name: "엘리베이터 층수 (롤링·셰브론)", description: "층수 롤링과 방향 셰브론" });
  console.info(`%c ev-floor-card ${EV_FLOOR_CARD_VERSION} `, "background:#1e90ff;color:#fff;border-radius:3px");
}

if (typeof module !== "undefined") module.exports = { evLevel, evRollDir, evView };
