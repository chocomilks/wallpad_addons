"""스캔 세션: 캡처 → 인식 → 판정(→ 문열기). 모드: auto(실사용) / test(문 안 엶) / enroll(등록용 촬영)."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import shutil
import time
import uuid
from datetime import datetime

import cv2
import numpy as np

from . import ha, snaps
from .engine import align, clahe, dark_boost, deinterlace, light_stats
from .learn import Votes, entry
from .store import Events

log = logging.getLogger("doorface.scan")


def _jpg(img, width=None, q=85) -> bytes:
    if width and img.shape[1] > width:
        h = int(img.shape[0] * width / img.shape[1])
        img = cv2.resize(img, (width, h), interpolation=cv2.INTER_AREA)
    return cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, q])[1].tobytes()


def _data_url(b: bytes) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(b).decode()


MAX_FACES = 4   # 한 프레임에서 판정할 최대 얼굴 수 (큰 순)


def _bump(streak, miss, passing, any_qok):
    """이번 프레임 통과자는 +1, 품질 되는 얼굴이 있는데 통과 못 한 사람은 불일치 1회(2회 연속이면 초기화)."""
    for pid in passing:
        streak[pid] = streak.get(pid, 0) + 1
        miss[pid] = 0
    if any_qok:
        for pid in list(streak):
            if pid not in passing:
                miss[pid] = miss.get(pid, 0) + 1
                if miss[pid] > 1:
                    streak[pid] = 0


def _annotate(img, faces, judged):
    """테스트 화면용: 얼굴마다 상자와 번호 (초록=통과, 빨강=불일치, 회색=품질 미달)."""
    out = img.copy()
    for k, (f, j) in enumerate(zip(faces, judged)):
        color = (60, 200, 60) if j["pass"] else ((60, 60, 220) if j["qok"] else (150, 150, 150))
        x1, y1, x2, y2 = [int(v) for v in f.bbox]
        cv2.rectangle(out, (x1, y1), (x2, y2), color, 3)
        cv2.putText(out, str(k + 1), (x1 + 4, max(24, y1 - 6)), cv2.FONT_HERSHEY_SIMPLEX, 0.9, color, 2)
    return out


def _times(v) -> list:
    """"0,0.3,0.8" 또는 [0, 0.3] → 초 목록"""
    if isinstance(v, (list, tuple)):
        items = v
    else:
        items = str(v or "").replace(" ", "").split(",")
    out = []
    for x in items:
        try:
            out.append(max(0.0, min(30.0, float(x))))
        except (TypeError, ValueError):
            pass
    return sorted(out)


def _nose_ratio(kps) -> list:
    """입체 확인용: 코 위치를 (왼눈, 오른눈, 입 중앙) 삼각형 기준 좌표 (가로 a, 세로 b)로.
    이 좌표는 평면을 어떻게 기울이고 돌리고 키워도(아핀 변환) 변하지 않음 → 사진·화면은 거의 고정,
    진짜 얼굴은 코가 튀어나와 있어 고개를 조금만 돌려도 값이 움직임."""
    if kps is None:
        return [None, None]
    le, re, nose, ml, mr = (np.asarray(k, np.float64) for k in kps)
    mm = (ml + mr) / 2
    A = np.stack([re - le, mm - le], axis=1)
    if abs(np.linalg.det(A)) < 1e-6:
        return [None, None]
    a, b = np.linalg.solve(A, nose - le)
    return [round(float(a), 3), round(float(b), 3)]


class Scanner:
    def __init__(self, app_state):
        self.s = app_state          # engine/capturer/settings/people/events/notify
        self.lock = asyncio.Lock()
        self.session: dict | None = None
        self.candidates: dict[str, dict] = {}   # 등록 후보 (메모리에만)
        self._cancel = False
        self._phone_only = False

    @property
    def busy(self):
        return self.lock.locked()

    def cancel(self):
        self._cancel = True

    # ------------------------------------------------------------------
    async def run(self, mode="auto", trigger="manual", delay=0, frames=None):
        if self.lock.locked():
            return {"error": "busy"}
        async with self.lock:
            self._cancel = False
            self._phone_only = False
            self._pool = {}       # 자동 보강 후보 {pid: [{sim, emb, aligned, q}]} (메모리에만)
            self._scores = []     # 프레임별 가장 큰 얼굴 [유사도, 크기, 1등 이름] — 기준 맞추기용 기록(사진 없음)
            self._ab = []         # 화질 보정 비교용 얼굴 (메모리에만, 스캔 뒤 점수만 계산)
            self._light = {"frames": [], "faces": [], "blown": [], "retry": 0, "retry_found": 0, "retry_pass": 0,
                           "big": 0, "big_found": 0}
            self._col = []        # 스캔에서 본 얼굴들 (놓친 얼굴 모으기·큰 모델 관찰용, 메모리에만)
            self._near = set()    # 스캔 중 폰이 확인된 사람 이름
            self._dec_i = 0       # 판정이 난 프레임 번호
            self._snap = None     # 문 앞 사진 저장 후보 (켰을 때, 실제 스캔만, 메모리에만)
            st = self.s.settings.get()
            cap, m = st["capture"], st["match"]
            n = int(frames or cap["max_frames"])
            sess = {"id": uuid.uuid4().hex[:8], "mode": mode, "trigger": trigger, "state": "starting",
                    "started": time.time(), "frames": [], "result": None, "countdown": int(delay)}
            self.session = sess
            if mode == "enroll":
                self.candidates.clear()
            await self.s.notify_scanning(True)
            self._led("start")      # 등록 촬영도: 흰 줄 보조 조명을 켜고 눈으로 카메라 위치를 알려줌
            try:
                if self.s.engine is None:
                    raise RuntimeError("모델 준비 중")
                for i in range(int(delay), 0, -1):
                    if self._cancel:
                        break
                    sess["countdown"] = i
                    await asyncio.sleep(1)
                sess["countdown"] = 0
                skip = await self._door_guard(st) if mode == "auto" else None
                if skip:
                    result = skip
                else:
                    sess["state"] = "capturing"
                    result = await self._loop(sess, mode, n, cap, m, st)
            except Exception as e:  # noqa: BLE001
                log.exception("스캔 실패")
                result = {"result": "error", "detail": str(e)}
            if self._phone_only:
                result["door_unknown"] = True    # 문 센서 이상으로 얼굴+폰 정책만 허용한 스캔
            if mode != "enroll" and self._scores:
                result["fs"] = self._scores[:40]
            if mode != "enroll" and self._light["frames"]:
                L = self._light
                avg = lambda xs: int(sum(xs) / len(xs)) if xs else None   # noqa: E731
                result["light"] = {"frame": avg(L["frames"]), "face": avg(L["faces"]), "blown": max(L["blown"]),
                                   "retry": L["retry"], "retry_found": L["retry_found"], "retry_pass": L["retry_pass"],
                                   "big": L["big"], "big_found": L["big_found"]}
            result.update({"mode": mode, "trigger": trigger, "frames": len(sess["frames"]),
                           "duration": round(time.time() - sess["started"], 2),
                           "capture": sess.get("capture")})
            sess["result"], sess["state"] = result, "done"
            if mode != "enroll":
                r = result.get("result")
                if r == "match" and (result.get("opened") or mode == "test"):
                    self._led("pass")
                elif r == "door_skip":
                    self._led("skip")
                elif r in ("door_opened", "cancelled", "enroll"):
                    self._led("idle")       # 문이 이미 열렸거나 취소됨 — 조용히 끔
                else:
                    self._led("fail")
            else:
                self._led("idle")           # 등록 촬영 끝: 끔
            # #201 모니터링 통화를 걸었으면 끝나고 바로 끊음 (월패드 타임아웃까지 두지 않음)
            if st["capture"].get("hangup", True) and sess.get("capture") is not None:
                asyncio.create_task(self._hangup(sess))
            snap_picks = None
            if self._snap is not None:
                # 사진 저장은 부가 기능: 여기서 무슨 오류가 나도 기록·알림은 그대로
                try:
                    sn = st.get("snap") or {}
                    snap_picks = self._snap.pick(float(sn.get("change", 8)))
                    result["chg"] = round(self._snap.max_chg, 1)   # 화면 변화(기준 맞추기용)
                    if snap_picks:
                        result["snap"] = {"id": time.strftime("%Y%m%d-%H%M%S", time.localtime(sess["started"]))
                                          + "-" + sess["id"], "n": len(snap_picks)}
                except Exception:  # noqa: BLE001
                    log.exception("문 앞 사진 고르기 실패 (스캔에는 영향 없음)")
                    snap_picks = None
                self._snap = None
            ev = None
            if mode != "enroll":
                ev = self.s.events.add(result)
                await self.s.notify_result(result)
            if snap_picks:
                # 문 열기 신호를 다 보낸 뒤라 인식·문 열기 시간에 영향 없음
                meta = {k: result.get(k) for k in ("result", "person", "sim", "opened", "trigger", "chg")}
                meta["ts"] = sess["started"]
                asyncio.create_task(self._snap_save(result["snap"]["id"], snap_picks, meta))
            if ev and mode == "auto" and self._col and (st["review"]["enabled"] or st["shadow"]["enabled"]):
                sid = time.strftime("%Y%m%d-%H%M%S", time.localtime(sess["started"])) + "-" + sess["id"]
                asyncio.create_task(self.s.learner.after_scan(sid, sess["started"], dict(result), self._col,
                                                              sorted(self._near), st))
            if ev and self._ab:
                asyncio.create_task(self._ab_eval(ev, self._ab))
            if (mode == "auto" and result.get("result") == "match" and result.get("opened")
                    and result.get("via") == "phone" and result.get("faces_max") == 1
                    and st["match"].get("auto_enrich") and (st["door"].get("sensor") or "").strip()
                    and self._pool.get(result.get("person_id"))):
                # 판정 직전 연속 구간(판정 프레임과 그 앞 3장)만 — 스캔 초반에 혼자 지나간 다른 사람 사진이 섞이지 않게
                pool = [c for c in self._pool[result["person_id"]] if c["i"] >= self._dec_i - 3]
                if pool:
                    asyncio.create_task(self._enrich(result["person_id"], pool, st))
            await self.s.notify_scanning(False)
            return result

    # ------------------------------------------------------------------
    async def _loop(self, sess, mode, n, cap, m, st):
        # 실사용/테스트는 최신 프레임 위주(밀리면 버림), 등록 촬영은 전부 보존
        q: asyncio.Queue = asyncio.Queue(maxsize=0 if mode == "enroll" else 2)
        t0 = time.time()

        stats = {"ok": 0, "empty": 0, "partial": 0, "dropped": 0, "stale": 0, "dup": 0,
                 "first_at": None, "face_at": None, "cap_sum": 0.0}
        sess["capture"] = stats
        auto_like = mode in ("auto", "test")
        # 월패드 자동 종료(25~30초) 전에 끝내고 통화를 끊도록 최대 20초(예전 설정 28초도 20초로 제한)
        call_limit = min(float(cap.get("call_limit", 20)), 20.0)
        if auto_like:
            # 월패드가 #201 통화를 약 30초에 끊으므로 그 안에서 끝냄
            hard_limit = call_limit
        else:
            hard_limit = cap["warmup"] + cap["window_sec"] + 15   # 첫 프레임이 영영 안 와도 여기서 끝
        idle = float(cap.get("idle_interval", 1.0))
        if auto_like:
            n = max(n, 200)   # 실사용·테스트는 프레임 수가 아니라 시간(call_limit·판정 창)으로 끝냄

        def pace():
            # 얼굴이 보이기 전엔 천천히(망고·월패드 부담↓), 보이면 최고 속도
            return idle if auto_like and stats["face_at"] is None else 0.0

        async def producer():
            try:
                async for fr in self.s.capturer.frames(n, int(cap["warmup"]), pace=pace):
                    stats[fr["status"]] = stats.get(fr["status"], 0) + 1
                    stats["cap_sum"] = round(stats["cap_sum"] + fr["cap"], 2)
                    if self._cancel or time.time() - t0 > hard_limit:
                        break
                    if fr["jpg"] is None:
                        continue
                    if stats["first_at"] is None:
                        stats["first_at"] = round(time.time() - t0, 2)
                        self._led("ready")
                    if q.full():          # 분석이 밀리면 오래된 프레임 버림
                        q.get_nowait()
                        stats["dropped"] += 1
                    await q.put(fr)
            finally:
                if q.full():
                    q.get_nowait()
                q.put_nowait(None)

        prod = asyncio.create_task(producer())
        door = {"opened": False}
        watch = None
        sensor = (st["door"].get("sensor") or "").strip()
        if mode == "auto" and sensor:
            async def watcher():
                # 스캔 중 문이 열리면(안에서 열어줌·비밀번호 등) 즉시 중지
                while True:
                    await asyncio.sleep(0.5)
                    stt = await ha.state(sensor)
                    if stt and stt.get("state") == "on":
                        door["opened"] = True
                        self._cancel = True
                        log.info("스캔 중 현관문 열림 → 중지")
                        if q.empty():
                            q.put_nowait(None)   # 대기 중인 소비자 깨우기
                        return
            watch = asyncio.create_task(watcher())
        if mode == "auto" and (st.get("snap") or {}).get("enabled"):
            self._snap = snaps.Collector()
        tuning_dir = None
        if mode == "auto" and st.get("tuning_save"):
            tuning_dir = os.path.join(self.s.data_dir, "tuning", time.strftime("%Y%m%d-%H%M%S"))
            os.makedirs(tuning_dir, exist_ok=True)

        # 사람별 연속 일치 횟수 — 가벼운 기준(얼굴+폰용)과 엄격 기준(얼굴 단독용)을 따로 셈
        streak: dict[str, int] = {}     # 가벼운 기준 (thr_phone)
        miss: dict[str, int] = {}       # 연속 불일치 프레임 (1번까지 허용)
        streak_s = Votes(m["consec_strict"], m.get("strict_window", 8))   # 엄격 기준: 최근 N장 중 통과한 장수
        waiting: dict[str, dict] = {}   # 얼굴은 폰 경로 기준을 채웠는데 폰이 아직 안 잡힌 사람
        waited_at = 0.0
        phone_cache: dict[str, tuple[bool, float]] = {}   # 표시등용 폰 확인 캐시 {pid: (ok, 확인 시각)}
        led_last = (0, 1)
        best_seen = {"name": None, "sim": 0.0}
        phone_missing = None
        decision = None
        idx = 0
        faces_max = 0
        det_size = m.get("det_size", 320)
        learning = mode == "auto" and (st["review"]["enabled"] or st["shadow"]["enabled"])

        async def late_phone():
            """얼굴이 먼저 통과한 사람의 폰이 같은 스캔 안에서 뒤늦게 잡혔으면 그 얼굴로 일치."""
            for pid, w in sorted(waiting.items(), key=lambda kv: -kv[1]["sim"]):
                ok, _ = await self._phone_ok(w["person"])
                if not ok:
                    continue
                self._near.add(w["person"]["name"])
                self._dec_i = w["i"]
                if self._snap is not None:
                    self._snap.mark_decision(w["i"], w["t"], w["jpg"])
                return {"result": "match", "person": w["person"]["name"], "person_id": pid,
                        "policy": w["person"].get("policy") or "phone", "via": "phone", "sim": w["sim"],
                        "streak": w["streak"], "faces_max": faces_max, "fast": w["fast"],
                        "late": round(time.time() - t0 - w["t"], 1)}   # 얼굴 통과 뒤 폰이 잡힐 때까지(초)
            return None

        try:
            while True:
                item = await q.get()
                if item is None or self._cancel:
                    break
                # 판정 창: 실사용·테스트는 얼굴이 처음 보인 때부터, 그 전엔 통화 한도(call_limit)까지 기다림
                now_t = time.time() - t0
                if auto_like:
                    if stats["face_at"] is not None and now_t - stats["face_at"] > cap["window_sec"]:
                        break
                    if now_t > call_limit:
                        break
                elif mode != "enroll" and stats["first_at"] is not None and \
                        now_t - stats["first_at"] > cap["window_sec"]:
                    break
                if waiting and time.time() - waited_at >= 0.4:
                    waited_at = time.time()
                    got = await late_phone()
                    if got:
                        decision = got
                        break
                jpg = item["jpg"]
                idx += 1
                img = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
                if img is None:
                    stats["partial"] += 1
                    continue
                ta = time.time()
                faces = await asyncio.to_thread(self.s.engine.analyze, img, det_size, 0.5,
                                                1 if mode == "enroll" else MAX_FACES)
                dark = False
                if mode == "enroll":
                    if idx % 10 == 0:
                        self._led("ready")      # 표시등이 35초 조용하면 꺼지므로 긴 등록 촬영 중 유지
                    if not faces:
                        # 역광 등록: 실사용과 같은 순서로 다시 찾기 (큰 검출 크기 → 강한 대비 보정)
                        try:
                            big = max(int(m.get("retry_det_size", 640)), det_size)
                            if big > det_size:
                                faces = await asyncio.to_thread(self.s.engine.analyze, img, big, 0.5, 1)
                            if not faces and m.get("dark_retry", True):
                                faces = await asyncio.to_thread(self.s.engine.analyze, dark_boost(img), big, 0.5, 1)
                                if faces:
                                    # 위치만 보정본에서 찾고, 등록할 얼굴은 원본 사진에서 다시 잘라 계산
                                    faces = await asyncio.to_thread(self.s.engine.reembed, img, faces)
                                    dark = True
                        except Exception:  # noqa: BLE001 — 다시 찾기 실패는 이 사진만 '얼굴 없음'으로
                            log.exception("등록 촬영 역광 다시 찾기 실패")
                            faces, dark = [], False
                if mode != "enroll":
                    ls = light_stats(img, faces)
                    big = max(int(m.get("retry_det_size", 640)), det_size)
                    if not faces and big > det_size:
                        # 못 찾은 사진만 더 큰 검출 크기로 한 번 더 — 키 작은 아이처럼 화면 아래쪽 작은 얼굴
                        # (12/6 영이 사진 4장: 320에선 0장, 640에선 4장 모두 0.59~0.64로 찾음). 원본이라 판정 기준은 그대로
                        self._light["big"] += 1
                        faces = await asyncio.to_thread(self.s.engine.analyze, img, big, 0.5, MAX_FACES)
                        if faces:
                            self._light["big_found"] += 1
                            ls = light_stats(img, faces)
                    if not faces and m.get("dark_retry", True):
                        # 역광으로 얼굴이 어두워 못 찾은 사진만 강한 대비 보정본으로 한 번 더 (찾은 사진은 그대로 → 평소 속도 영향 없음)
                        self._light["retry"] += 1
                        faces = await asyncio.to_thread(self.s.engine.analyze, dark_boost(img), big, 0.5, MAX_FACES)
                        if faces:
                            dark = True
                            self._light["retry_found"] += 1
                            ls = light_stats(img, faces)
                    self._light["frames"].append(ls["frame"])
                    self._light["blown"].append(ls["blown"])
                    if "face" in ls:
                        self._light["faces"].append(ls["face"])
                fr = {"i": idx, "t": round(time.time() - t0, 2), "face": bool(faces),
                      "cap": item["cap"], "proc": round(time.time() - ta, 2)}
                if dark:
                    fr["dark"] = True
                faces_max = max(faces_max, len(faces))
                if faces and stats["face_at"] is None:
                    stats["face_at"] = round(time.time() - t0, 2)
                if self._snap is not None:
                    try:
                        self._snap.add(idx, fr["t"], jpg, img, faces)
                    except Exception:  # noqa: BLE001 — 사진 저장 오류로 인식이 멈추지 않게 이 스캔은 저장만 끔
                        log.exception("문 앞 사진 후보 처리 실패 (인식은 계속)")
                        self._snap = None
                if tuning_dir:
                    with open(os.path.join(tuning_dir, f"{idx:02d}.jpg"), "wb") as f:
                        f.write(jpg)
                if not faces:
                    if mode in ("test", "enroll"):
                        fr["thumb"] = _data_url(_jpg(img, 320, 80))
                    sess["frames"].append(fr)
                    continue

                if mode == "enroll":
                    f = faces[0]
                    fr["q"] = f.quality
                    fr["quality_ok"] = self._qok(f, m)
                    fr["thumb"] = _data_url(_jpg(img, 320, 80))
                    cid = uuid.uuid4().hex[:8]
                    crop = _jpg(f.aligned, None, 95)
                    self.candidates[cid] = {"emb": f.embedding, "q": f.quality, "crop": crop}
                    fr["cid"] = cid
                    fr["crop"] = _data_url(crop)
                    sess["frames"].append(fr)
                    continue

                persons, M, owner = self.s.people.gallery()
                if not len(M):
                    if mode == "test":
                        fr["thumb"] = _data_url(_jpg(img, 320, 80))
                    sess["frames"].append(fr)
                    decision = decision or {"result": "no_people"}
                    continue

                # 프레임 안의 얼굴을 전부 판정
                judged = [self._judge(f, persons, M, owner, m) for f in faces]
                if dark:
                    # 보정본에서 찾은 얼굴은 더 엄격하게: 폰이 확인되는 경로만, 기준 +dark_margin, 1장 빠른 통과·자동 보강 제외
                    dm = float(m.get("dark_margin", 0.03))
                    for j in judged:
                        j["pass_s"] = False
                        j["pass_l"] = bool(j["pass_l"] and j["sim"] >= m["thr_phone"] + dm)
                        j["pass"] = False if j["policy"] == "strict" else j["pass_l"]
                        j["qok_p"] = False
                        j["dark"] = True
                    if any(j["pass_l"] for j in judged):
                        self._light["retry_pass"] += 1
                passing: dict[str, dict] = {}     # 가벼운 기준 통과
                passing_s: dict[str, dict] = {}   # 엄격 기준 통과
                for j in judged:
                    if j["pass_l"] and (j["pid"] not in passing or j["sim"] > passing[j["pid"]]["sim"]):
                        passing[j["pid"]] = j
                    if j["pass_s"] and (j["pid"] not in passing_s or j["sim"] > passing_s[j["pid"]]["sim"]):
                        passing_s[j["pid"]] = j
                    if j["sim"] > best_seen["sim"] and j["name"]:
                        best_seen = {"name": j["name"], "sim": j["sim"]}
                if learning:
                    for f, j in zip(faces, judged):
                        if len(self._col) < 80:
                            self._col.append(entry(idx, fr["t"], f, j, dark, jpg))
                if mode != "enroll":
                    self._scores.append([judged[0]["sim"], judged[0]["q"]["size"], judged[0]["name"],
                                         *_nose_ratio(faces[0].kps)])
                    if len(faces) == 1 and judged[0]["pass_l"] and judged[0]["qok_p"]:
                        pool = self._pool.setdefault(judged[0]["pid"], [])
                        if len(pool) < 12:
                            pool.append({"sim": judged[0]["sim"], "emb": faces[0].embedding,
                                         "aligned": faces[0].aligned, "q": faces[0].quality, "i": idx})
                    if st.get("ab_enhance") and not dark and judged[0]["qok_l"] and len(self._ab) < 20 \
                            and faces[0].kps is not None:
                        self._ab.append({"pid": judged[0]["pid"], "name": judged[0]["name"],
                                         "sim": judged[0]["sim"], "size": judged[0]["q"]["size"],
                                         "aligned": faces[0].aligned,
                                         "di": align(deinterlace(img), faces[0].kps)})
                _bump(streak, miss, passing, any(j["qok_l"] for j in judged))
                streak_s.add(passing_s)

                j0 = judged[0]   # 가장 큰 얼굴 (화면 표시 호환용)
                fr.update({"q": j0["q"], "quality_ok": j0["qok"], "best": j0["name"], "sim": j0["sim"],
                           "second": j0["second"], "thr": j0["thr"], "pass": any(j["pass"] for j in judged)})
                fr["faces"] = [{"n": k + 1, "best": j["name"], "sim": j["sim"], "thr": j["thr"], "dark": dark,
                                "pass": j["pass"], "qok": j["qok"], "size": j["q"]["size"]}
                               for k, j in enumerate(judged)]
                fr["streaks"] = {}
                for p in persons:
                    lo, st_ = streak.get(p["id"], 0), streak_s.get(p["id"], 0)
                    pol = p.get("policy")
                    if pol == "strict" and st_:
                        fr["streaks"][p["name"]] = st_
                    elif pol == "adaptive" and (lo or st_):
                        fr["streaks"][p["name"]] = f"{lo}·엄격{st_}"
                    elif pol not in ("strict", "adaptive") and lo:
                        fr["streaks"][p["name"]] = lo
                fr["streak"] = max(list(streak.values()) + list(streak_s.values()), default=0)
                if mode != "enroll":
                    # 표시등: 가장 앞선 사람 기준으로 n/need. 폰 경로는 폰이 확인된 사람만(아니면 엄격 기준)
                    best = (0, 1)
                    for p in persons:
                        pol = p.get("policy") or "phone"
                        opts = []
                        if pol in ("strict", "adaptive"):
                            opts.append((streak_s.get(p["id"], 0), int(m["consec_strict"])))
                        if pol == "phone" or (pol == "adaptive" and streak.get(p["id"], 0)):
                            if pol == "phone" or await self._phone_cached(p, phone_cache):
                                opts.append((streak.get(p["id"], 0), int(m["consec_phone"])))
                        for n_, need in opts:
                            if n_ / max(need, 1) > best[0] / max(best[1], 1):
                                best = (min(n_, need), need)
                    if best != led_last:
                        led_last = best
                        self._led("prog", n=best[0], need=best[1])
                if mode == "test":
                    fr["thumb"] = _data_url(_jpg(_annotate(img, faces, judged), 320, 80))
                sess["frames"].append(fr)

                # 기준 연속 횟수를 채운 사람 → 유사도 높은 순으로 정책 확인
                cands = {**passing_s, **passing}
                for pid, j in sorted(cands.items(), key=lambda kv: -kv[1]["sim"]):
                    p = j["person"]
                    pol = p.get("policy") or "phone"
                    # 빠른 통과: 정상 크기 얼굴이 fast_sim 이상이면 폰 확인 후 1장으로 통과
                    fast = (float(m.get("fast_sim") or 0) > 0 and pid in passing and j["qok_p"]
                            and passing[pid]["sim"] >= float(m["fast_sim"]))
                    phone_ready = pol in ("phone", "adaptive") and (
                        streak.get(pid, 0) >= m["consec_phone"] or fast)
                    face_ready = pol in ("strict", "adaptive") and streak_s.get(pid, 0) >= m["consec_strict"]
                    via = None
                    if phone_ready:
                        ok, detail = await self._phone_ok(p)
                        fr["phone"] = detail
                        if ok:
                            via = "phone"
                            self._near.add(p["name"])
                        else:
                            if pid not in waiting or j["sim"] > waiting[pid]["sim"]:
                                waiting[pid] = {"person": p, "sim": j["sim"], "i": idx, "t": fr["t"], "jpg": jpg,
                                                "streak": streak.get(pid, 0), "fast": bool(fast)}
                            waited_at = time.time()
                            if not face_ready:
                                phone_missing = {"person": p["name"], "detail": detail}
                    if via is None and face_ready:
                        if self._phone_only:
                            fr["phone"] = "문 센서 이상 — 얼굴만으로는 열지 않음"
                        else:
                            via = "face"
                    if via is None:
                        continue    # 폰이 아직 안 잡힘 / 엄격 기준 미달 → 창 안에서 계속 시도
                    self._dec_i = idx
                    if self._snap is not None:
                        self._snap.mark_decision(idx, fr["t"], jpg)
                    decision = {"result": "match", "person": p["name"], "person_id": pid,
                                "policy": pol, "via": via, "sim": j["sim"],
                                "streak": streak.get(pid, 0) if via == "phone" else streak_s.get(pid, 0),
                                "faces_max": faces_max,
                                "fast": bool(via == "phone" and fast and streak.get(pid, 0) < m["consec_phone"])}
                    break
                if decision:
                    break
            if waiting and not self._cancel and not door["opened"] and (decision or {}).get("result") != "match":
                decision = await late_phone() or decision     # 창이 끝나는 순간 한 번 더
        finally:
            prod.cancel()
            if watch:
                watch.cancel()
            for t in (prod, watch):
                if t is None:
                    continue
                try:
                    await t
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
            self._cancel = False

        if door["opened"]:
            return {"result": "door_opened", "best": best_seen,
                    **({"matched": decision.get("person")} if decision and decision.get("person") else {})}

        if mode == "enroll":
            return {"result": "enroll", "candidates": len(self.candidates)}
        if decision and decision["result"] == "match":
            opened = False
            if mode == "auto" and st["door"]["auto_open"]:
                ent = st["door"]["script"]
                try:
                    # 판정과 동시에 문이 열렸으면 신호를 보내지 않음
                    if sensor:
                        ds = await ha.state(sensor)
                        if ds and ds.get("state") == "on":
                            decision["result"] = "door_opened"
                            decision["opened"] = False
                            return decision
                except Exception as e:  # noqa: BLE001 — 예전처럼 확인이 안 되면 열지 않음
                    decision["open_error"] = f"문 상태 확인 실패: {e}"
                    decision["opened"] = False
                    log.error("문 열기 보류(문 상태 확인 실패): %s", e)
                    return decision

                async def via_script():
                    # HA는 없는 엔티티 호출도 오류 없이 넘기므로 먼저 존재 확인
                    if not await ha.state(ent):
                        raise RuntimeError(f"{ent} 엔티티가 HA에 없음")
                    await ha.run_script(ent, {"person": decision["person"], "similarity": decision["sim"]})
                    return True

                async def via_wallpad(times=(0.0,)):
                    ok, resp = await self.s.capturer.wallpad_open(times)
                    if not ok:
                        raise RuntimeError(f"월패드 응답 이상: {resp or '없음'}")
                    return True

                wp = bool(st["door"].get("wallpad_open"))
                t_open = time.time()
                if wp:
                    # 월패드(유선)로 먼저 몇 번 연달아(기본 0/0.3/0.8초) 열고, 스크립트(EW11 등)와 재전송은 뒤에서.
                    # 두 경로가 같은 순간 무선 모듈로 나가면 겹쳐 씹힐 수 있어서 스크립트는 따로 늦게 보냄
                    try:
                        await via_wallpad(_times(st["door"].get("open_burst", "0,0.3,0.8")) or (0.0,))
                        opened = True
                        decision["opened_via"] = ["wallpad"]
                    except Exception as e:  # noqa: BLE001
                        decision["open_error"] = f"wallpad: {e}"
                        log.error("문 열기 실패(wallpad): %s", e)
                if not opened:
                    try:   # 월패드를 안 쓰거나 실패하면 스크립트를 바로
                        await via_script()
                        opened = True
                        decision.setdefault("opened_via", []).append("script")
                    except Exception as e:  # noqa: BLE001
                        decision["open_error"] = "; ".join(x for x in (decision.get("open_error"), f"script: {e}") if x)
                        log.error("문 열기 실패(script): %s", e)
                elif wp:
                    asyncio.create_task(self._open_follow(st, sensor, via_script, via_wallpad, t_open))
            decision["opened"] = opened
            return decision
        if decision:
            return decision
        if phone_missing:
            return {"result": "phone_missing", **phone_missing, "best": best_seen}
        faces_seen = sum(1 for x in sess["frames"] if x.get("face"))
        return {"result": "no_match" if faces_seen else "no_face", "best": best_seen}

    async def _door_on(self, sensor) -> bool:
        try:
            ds = await ha.state(sensor)
            return bool(ds and ds.get("state") == "on")
        except Exception:  # noqa: BLE001
            return False

    async def _open_follow(self, st, sensor, via_script, via_wallpad, t0):
        """월패드로 연 뒤 문 열림센서가 열릴 때까지: script_at초에 예비 스크립트(EW11), retry_at초들에 월패드로 다시,
        give_up초까지 안 열리면 경고. 도어락은 이미 열려 있으면 열기 신호를 무시함(소리 없음)."""
        d = st["door"]
        script_at = float(d.get("script_at", 2.0))
        retry = _times(d.get("retry_at", "4,6,8"))
        give_up = float(d.get("give_up", 10.0))

        async def wait_until(t) -> bool:   # t초(시작 기준)까지 0.5초마다 문 확인, 열리면 True
            while True:
                if sensor and await self._door_on(sensor):
                    return True
                left = t0 + t - time.time()
                if left <= 0:
                    return False
                await asyncio.sleep(min(0.5, left))

        sent = []
        try:
            steps = sorted([(script_at, "script")] + [(t, "wallpad") for t in retry])
            for t, kind in steps:
                if await wait_until(t):
                    log.info("문 열림 확인 (%.1f초%s)", time.time() - t0, f", 추가로 보낸 것: {', '.join(sent)}" if sent else "")
                    return
                try:
                    await (via_script() if kind == "script" else via_wallpad())
                    sent.append(f"{'EW11' if kind == 'script' else '월패드'} {t:g}초")
                    log.info("문이 아직 닫혀 있어 %s로 다시 보냄 (%.1f초)", "예비 스크립트" if kind == "script" else "월패드",
                             time.time() - t0)
                except Exception as e:  # noqa: BLE001
                    log.error("다시 보내기 실패(%s): %s", kind, e)
            if not sensor:
                return
            if await wait_until(give_up):
                log.info("문 열림 확인 (%.1f초, 추가로 보낸 것: %s)", time.time() - t0, ", ".join(sent) or "없음")
                return
            log.warning("문 열림이 %g초 안에 확인되지 않음 (추가로 보낸 것: %s) — 사람이 문을 열지 않았거나 도어락이 신호를 못 받음",
                        give_up, ", ".join(sent) or "없음")
        except Exception as e:  # noqa: BLE001
            log.warning("문 열기 후속 처리 오류: %s", e)

    async def _enrich(self, pid, pool, st):
        """폰 확인으로 열린 스캔 뒤 실제로 문이 열리면(문 센서), 기존 사진과 다른 얼굴을 최대 2장 자동 등록."""
        m, sensor = st["match"], st["door"]["sensor"].strip()
        try:
            t_end = time.time() + 30
            while True:
                ds = await ha.state(sensor)
                if ds and ds.get("state") == "on":
                    break
                if time.time() > t_end:
                    log.info("자동 보강 안 함: 30초 안에 현관문이 열리지 않음")
                    return
                await asyncio.sleep(0.5)
            p = self.s.people.get(pid)
            if not p:
                return
            E = np.array([x["emb"] for x in p["samples"]], np.float32)
            dup = float(m.get("enrich_dup", 0.90))
            picks = []
            for c in sorted(pool, key=lambda c: -c["sim"]):
                if c["sim"] < float(m.get("enrich_min_sim", 0.52)):
                    continue
                near = float((E @ c["emb"]).max()) if len(E) else 0.0
                if near > dup or any(float(c["emb"] @ x["emb"]) > dup for x in picks):
                    continue
                picks.append({**c, "near": near})
            picks = sorted(picks, key=lambda c: c["near"])[:2]    # 기존 사진과 가장 다른 것부터
            for c in picks:
                self.s.people.add_sample(pid, _jpg(c["aligned"], None, 95), c["emb"], c["q"], auto=True)
            dropped = self.s.people.prune_auto(pid, int(m.get("enrich_max", 20)))
            if picks:
                log.info("등록 사진 자동 보강: %s +%d장 (유사도 %s, 기존과 최대 %s)%s", p["name"], len(picks),
                         "/".join(f'{c["sim"]:.2f}' for c in picks), "/".join(f'{c["near"]:.2f}' for c in picks),
                         f", 오래된 자동 사진 {dropped}장 정리" if dropped else "")
            else:
                log.info("자동 보강: %s 새로 추가할 만한 사진 없음 (후보 %d장 모두 기존과 비슷하거나 기준 미달)",
                         p["name"], len(pool))
        except Exception as e:  # noqa: BLE001
            log.warning("자동 보강 실패: %s", e)

    async def _ab_eval(self, ev, items):
        """화질 보정 비교: 같은 얼굴을 원본 / 줄무늬 제거(di) / 대비 보정(cl) / 둘 다(dc)로 비교한 점수를 ab.jsonl 에 기록.
        판정에는 쓰지 않음. 다음 스캔이 시작되면 끝날 때까지 기다렸다가 계산(인식 속도에 영향 없게)."""
        try:
            await asyncio.sleep(2)
            while self.lock.locked():
                await asyncio.sleep(1)
            persons, M, owner = self.s.people.gallery()
            # 이 스캔에서 방금 자동 추가된 사진과 비교하면 같은 사진끼리라 점수가 부풀음 → 스캔 시작 전 사진만
            t0 = ev["ts"] - float(ev.get("duration") or 0)
            old = np.array([smp.get("ts", 0) < t0 for p in persons for smp in p["samples"]], bool)
            if not len(M) or not old.any():
                return
            # 대비 보정 갤러리: 저장된 정렬 얼굴에 같은 보정을 해서 임베딩 (샘플별 캐시)
            if getattr(self, "_gcl_eng", None) is not self.s.engine:   # 모델이 바뀌면 예전 임베딩은 못 씀
                self._gcl, self._gcl_eng = {}, self.s.engine
            cache = self._gcl
            rows = [smp["id"] for p in persons for smp in p["samples"]]
            files = [(smp["id"], smp["file"]) for p in persons for smp in p["samples"] if smp["id"] not in cache]

            def load():   # 파일 읽기·보정도 별도 스레드에서 (이벤트 루프를 붙잡지 않게)
                out = []
                for sid, fn in files:
                    im = cv2.imread(os.path.join(self.s.people.dir, fn))
                    if im is not None:
                        out.append((sid, clahe(im)))
                return out
            todo = await asyncio.to_thread(load)
            for k in range(0, len(todo), 4):
                while self.lock.locked():
                    await asyncio.sleep(1)
                part = todo[k:k + 4]
                embs = await asyncio.to_thread(self.s.engine.embed_crops, [c for _, c in part])
                cache.update({sid: e.astype(np.float32) for (sid, _), e in zip(part, embs)})
            self._gcl = cache
            Mcl = np.array([cache.get(r, np.zeros(M.shape[1], np.float32)) for r in rows], np.float32)
            pidx = {p["id"]: i for i, p in enumerate(persons)}
            out = []
            for it in items:
                while self.lock.locked():
                    await asyncio.sleep(1)
                k = pidx.get(it["pid"])
                if k is None:
                    continue
                e = await asyncio.to_thread(lambda it=it: self.s.engine.embed_crops(
                    [it["di"], clahe(it["aligned"]), clahe(it["di"])]))
                sel = (owner == k) & old
                if not sel.any():
                    continue
                out.append([it["sim"], round(float((M[sel] @ e[0]).max()), 3),
                            round(float((Mcl[sel] @ e[1]).max()), 3), round(float((Mcl[sel] @ e[2]).max()), 3),
                            it["size"], it["name"]])
            if out:
                if not hasattr(self, "_abstore"):
                    self._abstore = Events(self.s.data_dir, fname="ab.jsonl")
                self._abstore.add({"ev_ts": ev["ts"], "result": ev.get("result"), "person": ev.get("person"),
                                   "via": ev.get("via"), "rows": out})
        except Exception as e:  # noqa: BLE001
            log.warning("화질 보정 비교 기록 실패: %s", e)

    async def _hangup(self, sess):
        try:
            # 통화 시작(≈스캔 시작) 후 23초가 넘었으면 월패드 자동 종료(25~30초)와 겹칠 수 있어 직접 끊지 않음
            late = time.time() - sess.get("started", time.time()) > 23
            sess["hangup"] = await self.s.capturer.hangup(late=late)
        except Exception as e:  # noqa: BLE001
            sess["hangup"] = f"error: {e}"

    async def _door_guard(self, st):
        """실제 스캔 시작 전: 문이 열려 있거나 최근에 쓰였으면(나가는 사람) 건너뜀. 문제 없으면 None."""
        sensor = (st["door"].get("sensor") or "").strip()
        if not sensor:
            return None
        stt = await ha.state(sensor)
        if not stt or stt.get("state") in ("unavailable", "unknown"):
            # 문 상태를 모르면 나가는 사람인지 판단할 수 없음 → 설정에 따라
            #  skip(기본): 건너뜀 / phone_only: 얼굴+폰 정책인 사람만 열 수 있게 하고 스캔
            if st["door"].get("on_unknown", "skip") == "phone_only":
                self._phone_only = True
                log.warning("%s 상태 확인 불가 → 얼굴+폰 정책만 허용하고 스캔", sensor)
                return None
            return {"result": "door_skip", "detail": f"{sensor} 상태 확인 불가"}
        if stt.get("state") == "on":
            return {"result": "door_skip", "detail": "현관문이 열려 있음"}
        cooldown = int(st["door"].get("cooldown", 180))
        try:
            changed = datetime.fromisoformat(stt["last_changed"]).timestamp()
        except (KeyError, ValueError):
            return None
        ago = time.time() - changed
        if ago < cooldown:
            return {"result": "door_skip", "detail": f"문 사용 {int(ago)}초 전 (기준 {cooldown}초)"}
        return None

    @staticmethod
    def _qok(f, m):
        return (f.quality["size"] >= m["min_face"] and f.quality["yaw"] <= m["max_yaw"]
                and f.quality["pitch"] <= m["max_pitch"])

    def _led(self, state: str, **kw):
        """복도 표시등(8x8 LED 등)용 진행 상황. doorface/progress (보존 안 함)
        state: start(통화 거는 중) ready(카메라 준비) prog(n/need 일치) pass fail skip idle"""
        mq = getattr(self.s, "mqtt", None)
        if mq:
            try:
                mq.pub("progress", {"s": state, **kw, "t": round(time.time(), 2)}, retain=False)
            except Exception:  # noqa: BLE001
                pass

    def _judge(self, f, persons, M, owner, m):
        """얼굴 하나를 등록된 사람들과 비교해 통과 여부 판정."""
        qok = self._qok(f, m)
        # 폰 경로는 조금 더 작은(먼) 얼굴도 허용 — 폰이 두 번째 확인 수단이라서
        qok_l = self._qok(f, {**m, "min_face": min(m["min_face"], m.get("min_face_phone", m["min_face"]))})
        sims = M @ f.embedding
        per = np.full(len(persons), -1.0, np.float32)
        np.maximum.at(per, owner, sims)
        order = np.argsort(-per)
        b = int(order[0])
        bsim = float(per[b])
        ssim = float(per[order[1]]) if len(order) > 1 else -1.0
        p = persons[b]
        pol = p.get("policy") or "phone"
        # 사람별 최소 크기(아이 등): 폰 경로·빠른 통과·자동 보강에만. 얼굴 단독(엄격)은 전체 기준 그대로
        pmin = int(p.get("min_face") or 0)
        qok_p = self._qok(f, {**m, "min_face": pmin}) if pmin else qok
        margin = (bsim - ssim) >= m["min_margin"]
        margin_ok = qok and margin
        pass_l = bool(qok_l and margin and bsim >= m["thr_phone"])    # 가벼운 기준 (폰과 함께)
        pass_s = bool(margin_ok and bsim >= m["thr_strict"])   # 엄격 기준 (얼굴만)
        thr = m["thr_strict"] if pol == "strict" else m["thr_phone"]
        return {"person": p, "pid": p["id"], "name": p["name"], "sim": round(bsim, 3),
                "second": round(ssim, 3), "thr": thr, "policy": pol,
                "pass": pass_s if pol == "strict" else pass_l, "pass_l": pass_l, "pass_s": pass_s,
                "qok": bool(qok), "qok_l": bool(qok_l), "qok_p": bool(qok_p), "q": f.quality}

    async def _phone_cached(self, p, cache):
        ok, at = cache.get(p["id"], (False, 0.0))
        if ok or time.time() - at < 3:
            return ok
        try:
            ok, _ = await self._phone_ok(p)
        except Exception:  # noqa: BLE001
            ok = False
        cache[p["id"]] = (ok, time.time())
        return ok

    async def _phone_ok(self, p):
        ent = (p.get("phone_entity") or "").strip()
        if not ent:
            return False, "폰 엔티티 미지정"
        stt = await ha.state(ent)
        if not stt:
            return False, f"{ent} 조회 실패"
        want = [x.strip().lower() for x in (p.get("phone_states") or "home").split(",") if x.strip()]
        cur = str(stt.get("state", "")).lower()
        return cur in want, f"{ent}={stt.get('state')}"

    # ------------------------------------------------------------------
    async def _snap_save(self, sid, picks, meta):
        try:
            await asyncio.to_thread(self.s.snaps.save, sid, picks, meta)
        except Exception:  # noqa: BLE001
            log.exception("문 앞 사진 저장 실패")

    def clean_snaps(self):
        sn = self.s.settings.get().get("snap") or {}
        return self.s.snaps.clean(float(sn.get("days", 7)), float(sn.get("max_mb", 200)))

    def clean_tuning(self, days=7):
        root = os.path.join(self.s.data_dir, "tuning")
        if not os.path.isdir(root):
            return
        cutoff = time.time() - days * 86400
        for d in os.listdir(root):
            p = os.path.join(root, d)
            if os.path.getmtime(p) < cutoff:
                shutil.rmtree(p, ignore_errors=True)

    def session_view(self, since=0):
        s = self.session
        if not s:
            return None
        v = {k: v for k, v in s.items() if k != "frames"}
        v["frames"] = s["frames"][since:]
        v["total"] = len(s["frames"])
        return json.loads(json.dumps(v, default=float))
