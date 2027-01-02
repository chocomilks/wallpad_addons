"""배우기: ① 놓친 얼굴 모으기(사람이 누구인지 지정해야만 등록) ② 큰 모델 관찰용 채점(판정에는 쓰지 않음).

- 놓친 얼굴: 실제 스캔에서 얼굴은 보였는데 열리지 않은 경우, 얼굴을 사람별로 묶어 /data/review/<id>/ 에 둠.
  지정하면 그 얼굴이 등록 사진으로 들어가고, '모르는 사람'을 고르면 사진을 바로 지움. 자동으로 등록하는 일은 없음.
- 큰 모델: 스캔이 끝난 뒤 같은 얼굴을 buffalo_l 인식 모델로 다시 채점해 점수만 shadow.jsonl 에 남김.
- 둘 다 HA 백업에서 빠짐(config.json backup_exclude). 다음 스캔이 시작되면 끝날 때까지 기다렸다가 계산.
"""
from __future__ import annotations

import asyncio
import ctypes
import gc
import json
import logging
import os
import re
import shutil
import threading
import time
import zipfile
import zlib
from collections import deque

import cv2
import numpy as np

from .engine import ArcFace, align, dark_boost
from .store import Events

log = logging.getLogger("doorface.learn")

MISSED = ("no_match", "phone_missing", "door_opened")   # 얼굴이 보였다면 모아 둘 결과
ID_RE = re.compile(r"\d{8}-\d{6}-[0-9a-f]{8}-\d")
MIN_SIZE = 55          # 이보다 작은 얼굴(멀리 지나가는 사람, 잘못 찾은 얼굴)은 모으지 않음
SAME = 0.28            # 한 스캔 안에서 이 이상 비슷하면(묶음 평균과) 같은 사람으로 묶음
SAME_NAME = 0.35       # 서로는 덜 비슷해도(옆모습 등) 같은 등록자와 둘 다 이 이상이면 같은 사람으로 묶음
MAX_FACES = 10         # 한 묶음에 남길 얼굴 수
BIG_FREE_MB = 900      # 여유 메모리가 이보다 적으면 큰 모델을 올리지 않음 (약 340MB 필요. 부족하면 HA 전체가 느려짐)
REVIEW_MAX = 30        # 사람당 '지정해서 배운' 사진 최대(넘으면 오래된 것부터). 직접 등록한 사진은 건드리지 않음


class Votes:
    """최근 window장(얼굴이 있는 사진) 중 통과한 장수. 한두 장 흔들려도 처음부터 다시 세지 않음."""

    def __init__(self, need: int, window: int):
        self.need = max(1, int(need))
        self.h: deque = deque(maxlen=max(self.need, int(window or 0)))

    def add(self, passing) -> None:
        self.h.append(frozenset(passing))

    def get(self, pid, default=0) -> int:
        return sum(pid in s for s in self.h) or default

    def values(self):
        return [self.get(p) for p in set().union(*self.h)] if self.h else []


def free_mb() -> int | None:
    """기기 전체의 여유 메모리(MB)."""
    try:
        with open("/proc/meminfo") as f:
            return next(int(x.split()[1]) // 1024 for x in f if x.startswith("MemAvailable"))
    except (OSError, StopIteration, ValueError):
        return None


def _ts(name: str) -> float:
    return time.mktime(time.strptime(name[:15], "%Y%m%d-%H%M%S"))


def find_faces(engine, img, m: dict, max_faces=4):
    """실사용 스캔과 같은 순서로 얼굴 찾기 → (faces, 보정본에서 찾았는지)."""
    size = int(m.get("det_size", 320))
    big = max(int(m.get("retry_det_size", 640)), size)
    faces = engine.analyze(img, size, 0.5, max_faces)
    if not faces and big > size:
        faces = engine.analyze(img, big, 0.5, max_faces)
    if not faces and m.get("dark_retry", True):
        faces = engine.analyze(dark_boost(img), big, 0.5, max_faces)
        return faces, bool(faces)
    return faces, False


def entry(i, t, f, j, dark, jpg) -> dict:
    """스캔 한 장의 얼굴 하나 (메모리에만)."""
    return {"i": i, "t": t, "emb": f.embedding, "aligned": f.aligned, "kps": f.kps, "q": f.quality,
            "pid": j["pid"], "name": j["name"], "sim": j["sim"], "second": j["second"], "dark": bool(dark), "jpg": jpg}


def undark(engine, entries: list) -> None:
    """보정본에서 찾은 얼굴은 위치만 믿고, 원본 사진에서 다시 잘라 계산 (등록·비교는 원본 조건으로)."""
    for e in entries:
        if e["dark"] and not e.get("fixed"):
            img = cv2.imdecode(np.frombuffer(e["jpg"], np.uint8), cv2.IMREAD_COLOR)
            if img is None:
                continue
            e["aligned"] = align(img, e["kps"])
            e["emb"] = engine.embed_crops([e["aligned"]])[0].astype(np.float32)
            e["fixed"] = True


def group(entries: list) -> list[list]:
    """같은 사람끼리 묶기: 묶음 평균과 SAME 이상이면 합침. 한 장에 함께 찍힌 두 얼굴은 다른 사람."""
    out: list[dict] = []
    for e in sorted(entries, key=lambda e: -e["q"]["size"]):
        best, bs = None, SAME
        for g in out:
            if any(x["i"] == e["i"] for x in g["e"]):
                continue
            c = g["sum"] / max(float(np.linalg.norm(g["sum"])), 1e-6)
            s = float(c @ e["emb"])
            if e.get("sim", 0) >= SAME_NAME and any(x.get("sim", 0) >= SAME_NAME and x["name"] == e["name"] for x in g["e"]):
                s = max(s, SAME)
            if s >= bs:
                best, bs = g, s
        if best is None:
            out.append({"e": [e], "sum": e["emb"].astype(np.float64).copy()})
        else:
            best["e"].append(e)
            best["sum"] += e["emb"]
    return [sorted(g["e"], key=lambda e: e["i"]) for g in out]


def good(q: dict, m: dict) -> bool:
    return (q["size"] >= min(m["min_face"], m.get("min_face_phone", 60)) and q["yaw"] <= m["max_yaw"]
            and q["pitch"] <= m["max_pitch"])


def pick(entries: list, m: dict, n=MAX_FACES) -> list:
    """쓸 만한 얼굴 먼저, 서로 가장 다른 것부터 n장."""
    rest = sorted(entries, key=lambda e: (not good(e["q"], m), e["dark"], e["q"]["yaw"] + e["q"]["pitch"]))
    if not rest:
        return []
    out = [rest.pop(0)]
    while rest and len(out) < n:
        near = [max(float(e["emb"] @ x["emb"]) for x in out) for e in rest]
        k = min(range(len(rest)), key=lambda a: (not good(rest[a]["q"], m), near[a]))
        if near[k] > 0.97:
            rest.pop(k)
            continue
        out.append(rest.pop(k))
    return sorted(out, key=lambda e: e["i"])


class Review:
    """놓친 얼굴 보관함 (/data/review)."""

    def __init__(self, data_dir: str):
        self.root = os.path.join(data_dir, "review")
        self.done_path = os.path.join(data_dir, "review_done.json")
        self.lock = threading.RLock()

    # ---- 만들기 ----
    def save(self, sid: str, entries: list, meta: dict, m: dict, model: str) -> int:
        es = [e for e in entries if e["q"]["size"] >= MIN_SIZE]
        n = 0
        for g in group(es)[:4]:
            if not any(good(e["q"], m) for e in g) and len(g) < 3:
                continue        # 한두 장뿐인 옆얼굴은 배우기에 못 씀
            faces = pick(g, m)
            iid = f"{sid}-{n}"
            d, tmp = os.path.join(self.root, iid), os.path.join(self.root, "." + iid)
            shutil.rmtree(tmp, ignore_errors=True)
            os.makedirs(tmp)
            fl = []
            for k, e in enumerate(faces):
                with open(os.path.join(tmp, f"f{k}.jpg"), "wb") as f:
                    f.write(cv2.imencode(".jpg", e["aligned"], [cv2.IMWRITE_JPEG_QUALITY, 95])[1].tobytes())
                fl.append({"n": k, "q": e["q"], "sim": e["sim"], "best": e["name"], "good": good(e["q"], m),
                           "emb": [round(float(x), 6) for x in e["emb"]]})
            big = max(g, key=lambda e: e["q"]["size"])
            img = cv2.imdecode(np.frombuffer(big["jpg"], np.uint8), cv2.IMREAD_COLOR)
            if img is not None:
                w = min(480, img.shape[1])
                img = cv2.resize(img, (w, int(img.shape[0] * w / img.shape[1])), interpolation=cv2.INTER_AREA)
                cv2.imwrite(os.path.join(tmp, "scene.jpg"), img, [cv2.IMWRITE_JPEG_QUALITY, 85])
            names: dict[str, list] = {}
            for e in g:
                names.setdefault(e["name"], []).append(e["sim"])
            near = max(names, key=lambda k: (len(names[k]), max(names[k])))
            with open(os.path.join(tmp, "meta.json"), "w") as f:
                json.dump({**meta, "id": iid, "model": model, "frames": len(g), "faces": fl,
                           "near": {"name": near, "sim": round(float(np.median(names[near])), 3)}}, f, ensure_ascii=False)
            with self.lock:
                shutil.rmtree(d, ignore_errors=True)
                os.replace(tmp, d)
            n += 1
        return n

    # ---- 보기 ----
    def _dirs(self) -> list[str]:
        if not os.path.isdir(self.root):
            return []
        return sorted((d for d in os.listdir(self.root) if ID_RE.fullmatch(d)), reverse=True)

    def count(self) -> int:
        return len(self._dirs())

    def get(self, iid: str):
        if not ID_RE.fullmatch(iid or ""):
            return None
        try:
            with open(os.path.join(self.root, iid, "meta.json")) as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def items(self) -> list[dict]:
        out = []
        for d in self._dirs():
            m = self.get(d)
            if m:
                m["faces"] = [{k: v for k, v in f.items() if k != "emb"} for f in m["faces"]]
                out.append(m)
        return out

    def path(self, iid: str, fn: str):
        if not ID_RE.fullmatch(iid or "") or not re.fullmatch(r"f\d{1,2}\.jpg|scene\.jpg", fn or ""):
            return None
        p = os.path.join(self.root, iid, fn)
        return p if os.path.exists(p) else None

    # ---- 지우기 ----
    def delete(self, iid: str) -> bool:
        if not ID_RE.fullmatch(iid or ""):
            return False
        with self.lock:
            p = os.path.join(self.root, iid)
            if not os.path.isdir(p):
                return False
            shutil.rmtree(p, ignore_errors=True)
            return True

    def clean(self, days: float, keep: int) -> int:
        """보관 기간이 지났거나(스캔 시각 기준) keep건을 넘은 오래된 것부터 지움."""
        cutoff = time.strftime("%Y%m%d-%H%M%S", time.localtime(time.time() - float(days) * 86400))
        ds = self._dirs()
        drop = [d for k, d in enumerate(ds) if k >= int(keep) or d[:15] < cutoff]
        for d in drop:
            self.delete(d)
        return len(drop)

    # ---- 지난 스캔 가져오기에서 이미 본 것 ----
    def seen(self) -> set:
        try:
            with open(self.done_path) as f:
                return set(json.load(f))
        except (OSError, ValueError):
            return set()

    def mark_seen(self, names) -> None:
        s = sorted(self.seen() | set(names))[-400:]
        with open(self.done_path + ".tmp", "w") as f:
            json.dump(s, f)
        os.replace(self.done_path + ".tmp", self.done_path)


class BigModel:
    """관찰용 큰 인식 모델. 쓸 때만 올리고 다 쓰면 내림(메모리), 1스레드(다른 일 방해 안 하게)."""
    FILE = "w600k_r50.onnx"

    def __init__(self, data_dir: str, download, url: str):
        self.dirs = [os.path.join(data_dir, "models", "buffalo_l"), os.path.join(data_dir, "bigmodel")]
        self.download, self.url = download, url
        self.cache_path = os.path.join(data_dir, "bigmodel", "gallery.npz")
        self.net = None
        self.ms = None
        self.gal: dict[str, np.ndarray] = {}
        self._loaded_cache = False

    def file(self):
        return next((p for p in (os.path.join(d, self.FILE) for d in self.dirs) if os.path.exists(p)), None)

    def fetch(self) -> str:
        p = self.file()
        if p:
            return p
        d = self.dirs[1]
        os.makedirs(d, exist_ok=True)
        zp = os.path.join(d, "pack.zip.part")
        log.info("관찰용 큰 모델을 내려받는 중 (약 280MB)")
        self.download(self.url, zp)
        try:
            with zipfile.ZipFile(zp) as z:
                name = next(n for n in z.namelist() if os.path.basename(n) == self.FILE)
                dst = os.path.join(d, self.FILE)
                with z.open(name) as src, open(dst + ".tmp", "wb") as f:
                    shutil.copyfileobj(src, f, 1 << 20)
                os.replace(dst + ".tmp", dst)
        finally:
            os.remove(zp)
        return dst

    def open(self):
        if self.net is None:
            self.net = ArcFace(self.fetch(), threads=1)
        if not self._loaded_cache:
            self._loaded_cache = True
            try:
                with np.load(self.cache_path) as z:
                    self.gal = {k: z[k] for k in z.files}
            except (OSError, ValueError, zipfile.BadZipFile):
                self.gal = {}

    def close(self):
        if self.net is None:
            return
        self.net = None
        gc.collect()
        try:
            ctypes.CDLL("libc.so.6").malloc_trim(0)     # 내린 모델의 메모리를 바로 돌려줌
        except (OSError, AttributeError):
            pass

    def embed(self, crop) -> np.ndarray:
        t = time.time()
        e = self.net.embed([crop])[0].astype(np.float32)
        self.ms = int((time.time() - t) * 1000)
        return e

    def save_gallery(self, keep: set):
        self.gal = {k: v for k, v in self.gal.items() if k in keep}
        os.makedirs(os.path.dirname(self.cache_path), exist_ok=True)
        tmp = self.cache_path[:-4] + ".tmp.npz"
        np.savez(tmp, **self.gal)
        os.replace(tmp, self.cache_path)


def best2(sims: np.ndarray, owner: np.ndarray, n: int):
    """(1등 사람 번호, 1등 점수, 2등 사람 점수)"""
    per = np.full(n, -1.0, np.float32)
    np.maximum.at(per, owner, sims)
    o = np.argsort(-per)
    return int(o[0]), float(per[o[0]]), float(per[o[1]]) if n > 1 else -1.0


class Learner:
    """스캔 뒤에 도는 배우기 작업 묶음. 한 번에 하나씩, 실제 스캔이 돌면 기다림."""

    def __init__(self, app_state, url: str):
        self.s = app_state
        self.review = Review(app_state.data_dir)
        self.shadow = Events(app_state.data_dir, keep=600, fname="shadow.jsonl")
        self.big = BigModel(app_state.data_dir, app_state._download, url)
        self.lock = asyncio.Lock()
        self.job = {"state": "idle", "done": 0, "total": 0, "found": 0}
        self.checked = None         # 마지막 등록 상태 점검 결과
        self.big_note = None        # 큰 모델을 쉬게 한 이유 (설정 화면에 표시)

    async def _yield(self):
        """실제 스캔이 돌고 있으면 끝날 때까지 기다림 — 인식 속도에 영향 없게."""
        while self.s.scanner.busy:
            await asyncio.sleep(0.5)

    # ---- 스캔이 끝난 뒤 ----
    async def after_scan(self, sid: str, start: float, result: dict, entries: list, near_phone: list, st: dict):
        try:
            await asyncio.sleep(2)
            async with self.lock:
                await self._yield()
                self.review.mark_seen([sid[:15]])       # 나중에 '지난 스캔에서 찾기'가 같은 스캔을 또 가져오지 않게
                await asyncio.to_thread(undark, self.s.engine, entries)
                if (st.get("review") or {}).get("enabled") and result.get("result") in MISSED:
                    phones = await self._phones(near_phone)
                    await self._collect(sid, start, result, entries, phones, st)
                if (st.get("shadow") or {}).get("enabled"):
                    await self._score(sid, start, result, entries, st)
        except Exception:  # noqa: BLE001
            log.exception("배우기 처리 실패 (인식에는 영향 없음)")

    async def _phones(self, seen: list) -> list:
        out = list(seen)
        for p in self.s.people.list():
            if p["name"] in out or not (p.get("phone_entity") or "").strip():
                continue
            try:
                ok, _ = await self.s.scanner._phone_ok(p)
            except Exception:  # noqa: BLE001
                ok = False
            if ok:
                out.append(p["name"])
        return out

    async def _collect(self, sid, start, result, entries, phones, st) -> int:
        meta = {"ts": start, "result": result.get("result"), "phones": phones}
        n = await asyncio.to_thread(self.review.save, sid, entries, meta, st["match"], self.s.pack)
        if n:
            rv = st.get("review") or {}
            self.review.clean(float(rv.get("days", 14)), int(rv.get("max", 60)))
            log.info("놓친 얼굴 %d명 모음 → '확인할 얼굴' 탭에서 지정 (%s)", n, result.get("result"))
            await self.s.publish_review()
        return n

    # ---- 누구인지 지정 ----
    def assign(self, iid: str, pid: str, nums: list) -> dict | None:
        it, p = self.review.get(iid), self.s.people.get(pid)
        if not it or not p:
            return None
        want = {int(x) for x in nums}
        E = np.array([s["emb"] for s in p["samples"]], np.float32) if p["samples"] else None
        added, dup, embs = 0, 0, []
        for f in it["faces"]:
            if f["n"] not in want:
                continue
            path = self.review.path(iid, f"f{f['n']}.jpg")
            if not path:
                continue
            with open(path, "rb") as fh:
                jpg = fh.read()
            if it.get("model") == self.s.pack:
                e = np.array(f["emb"], np.float32)
            else:       # 그 사이 모델을 바꿨으면 지금 모델로 다시 계산
                e = self.s.engine.embed_crops([cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)])[0]
            if (E is not None and float((E @ e).max()) > 0.97) or any(float(x @ e) > 0.97 for x in embs):
                dup += 1
                continue
            self.s.people.add_sample(pid, jpg, e, f["q"], src="review", scan=iid[:15])
            embs.append(e)
            added += 1
        if not added and not dup:
            return {"added": 0, "dup": 0}
        pruned = self.s.people.prune_src(pid, "review", REVIEW_MAX)
        self.review.delete(iid)
        # 다른 사람과 얼마나 닮았는지: 가까우면 '1등-2등 차이' 때문에 둘 다 덜 열릴 수 있어 알려 줌
        near = None
        persons, M, owner = self.s.people.gallery()
        if embs and len(M):
            per = np.array([np.median([float((M[owner == k] @ e).max()) for e in embs]) if x["id"] != pid else -1.0
                            for k, x in enumerate(persons)])
            if len(per) and per.max() > 0:
                near = {"name": persons[int(per.argmax())]["name"], "sim": round(float(per.max()), 3)}
        log.info("지정해서 배움: %s +%d장 (중복 %d장, 가장 닮은 다른 사람 %s)", p["name"], added, dup, near)
        return {"added": added, "dup": dup, "pruned": pruned, "near": near, "person": p["name"]}

    # ---- 큰 모델 관찰 ----
    async def _score(self, sid, start, result, entries, st, extra=None):
        """그 스캔 전에 있던 등록 사진만으로 두 모델을 나란히 채점 (같은 스캔에서 자동 추가된 사진과 비교하면 점수가 부풀어서)."""
        m = st["match"]
        use = [e for e in entries if good(e["q"], m)]
        if len(use) > 20:
            use = [use[int(k)] for k in np.linspace(0, len(use) - 1, 20)]
        if not use:
            return
        persons = [p for p in self.s.people.list(with_emb=True) if p.get("enabled", True)]
        persons = [{**p, "samples": [x for x in p["samples"] if x.get("ts", 0) < start]} for p in persons]
        persons = [p for p in persons if p["samples"]]
        if not persons:
            return
        smp = [(k, x) for k, p in enumerate(persons) for x in p["samples"]]
        owner = np.array([k for k, _ in smp])
        M = np.array([x["emb"] for _, x in smp], np.float32)
        if self.big.net is None:
            mb = free_mb()
            if mb is not None and mb < BIG_FREE_MB:
                if not self.big_note:
                    log.warning("큰 모델 관찰을 쉼: 여유 메모리 %dMB (%dMB 이상 필요)", mb, BIG_FREE_MB)
                self.big_note = f"여유 메모리가 {mb}MB라 쉬는 중입니다 ({BIG_FREE_MB}MB 이상 필요)"
                return
            self.big_note = None
        await asyncio.to_thread(self.big.open)
        try:
            todo = [x for _, x in smp if x["id"] not in self.big.gal]
            for x in todo:
                await self._yield()
                im = await asyncio.to_thread(cv2.imread, os.path.join(self.s.people.dir, x["file"]))
                await asyncio.sleep(0.3)        # 다른 애드온이 쓸 틈
                self.big.gal[x["id"]] = (await asyncio.to_thread(self.big.embed, im) if im is not None
                                         else np.zeros(512, np.float32))
            if todo:
                keep = {x["id"] for p in self.s.people.list() for x in p["samples"]}
                await asyncio.to_thread(self.big.save_gallery, keep)
            B = np.array([self.big.gal[x["id"]] for _, x in smp], np.float32)
            rows = []
            for e in use:
                await self._yield()
                be = await asyncio.to_thread(self.big.embed, e["aligned"])
                a, s1, s2 = best2(M @ e["emb"], owner, len(persons))
                b, b1, b2 = best2(B @ be, owner, len(persons))
                rows.append([persons[a]["name"], round(s1, 3), round(s2, 3), persons[b]["name"], round(b1, 3),
                             round(b2, 3), e["q"]["size"], int(e["dark"])])
            self.shadow.add({"sid": sid, "start": start, "result": result.get("result"), "person": result.get("person"),
                             "via": result.get("via"), "rows": rows, "ms": self.big.ms, **(extra or {})})
        finally:
            if self.job["state"] != "running":
                self.big.close()

    def shadow_summary(self) -> dict:
        """열린 스캔(그 사람 점수)과 안 열린 스캔(1등 점수)에서 두 모델이 얼마나 벌어지는지."""
        ok: dict[str, list] = {}
        no: list = []
        rec = self.shadow.recent(600)
        for r in rec:
            for x in r["rows"]:
                if r["result"] == "match":
                    ok.setdefault(r["person"], []).append((x[1] if x[0] == r["person"] else x[2],
                                                           x[4] if x[3] == r["person"] else x[5]))
                elif r["result"] == "no_match":
                    no.append((x[1], x[4]))

        def q(v, k, p):
            return round(float(np.percentile([a[k] for a in v], p)), 3)
        return {"note": self.big_note, "scans": len(rec), "ms": rec[0]["ms"] if rec else None,
                "people": {n: {"n": len(v), "small": [q(v, 0, 10), q(v, 0, 50)], "big": [q(v, 1, 10), q(v, 1, 50)]}
                           for n, v in ok.items()},
                "others": {"n": len(no), "small": [q(no, 0, 50), q(no, 0, 100)],
                           "big": [q(no, 1, 50), q(no, 1, 100)]} if no else None}

    # ---- 지난 스캔 사진(튜닝용 저장분)에서 가져오기 ----
    def backfill(self) -> bool:
        if self.job["state"] == "running" or self.s.engine is None:
            return False
        self.job = {"state": "running", "done": 0, "total": 0, "found": 0, "compare": []}
        self._task = asyncio.create_task(self._backfill())
        return True

    async def _backfill(self):
        try:
            async with self.lock:
                st = self.s.settings.get()
                m = st["match"]
                root = os.path.join(self.s.data_dir, "tuning")
                seen = self.review.seen()
                dirs = [d for d in (sorted(os.listdir(root)) if os.path.isdir(root) else [])
                        if re.fullmatch(r"\d{8}-\d{6}", d)]
                when = [_ts(x) for x in seen]
                shadow = (st.get("shadow") or {}).get("enabled")
                evs = [e for e in self.s.events.recent(500) if e.get("mode") == "auto"]
                todo = []
                for d in dirs:
                    t0 = _ts(d)
                    if any(abs(t0 - w) < 4 for w in when):      # 폴더 이름이 스캔 시작과 1~2초 다를 수 있음
                        continue
                    ev = min(evs, key=lambda e: abs(e["ts"] - e.get("duration", 0) - t0), default=None)
                    if not ev or abs(ev["ts"] - ev.get("duration", 0) - t0) >= 6:
                        continue
                    # 볼 필요가 있는 것만: 얼굴이 보였는데 안 열린 스캔, 얼굴만으로 열린 스캔(새 판정 방식 비교)
                    if (ev.get("result") in MISSED and ev.get("best", {}).get("name")) or ev.get("via") == "face" \
                            or (shadow and ev.get("result") == "match"):
                        todo.append((d, t0, ev))
                self.job["total"] = len(todo)
                for d, t0, ev in todo:
                    await self._replay(os.path.join(root, d), d, t0, ev, st, m)
                    self.review.mark_seen([d])
                    self.job["done"] += 1
                self.job["state"] = "done"
                await self.s.publish_review()
                log.info("지난 스캔 %d건 확인, 놓친 얼굴 %d명 모음", len(todo), self.job["found"])
        except Exception as e:  # noqa: BLE001
            log.exception("지난 스캔 가져오기 실패")
            self.job.update(state="error", detail=str(e))
        finally:
            self.big.close()

    # ---- 등록 상태 점검: 남아 있는 지난 스캔을 지금 등록 사진·기준으로 다시 판정 (문은 열지 않음, 아무것도 저장·등록하지 않음) ----
    def check(self, skip=()) -> bool:
        """skip: 이 사진들(id)이 없다고 치고 점검 — 지우기 전에 효과를 미리 봄."""
        if self.job["state"] == "running" or self.s.engine is None:
            return False
        self.job = {"state": "running", "kind": "check", "done": 0, "total": 0, "found": 0}
        self.checked = None
        self._task = asyncio.create_task(self._check({str(x) for x in skip}))
        return True

    def pairs(self) -> list:
        """등록된 사람끼리 얼마나 닮았는지: [사람, 다른 사람, 가운데값, 최고]"""
        persons, M, owner = self.s.people.gallery()
        out = []
        for a in range(len(persons)):
            for b in range(len(persons)):
                if a != b:
                    top = (M[owner == a] @ M[owner == b].T).max(axis=1)
                    out.append([persons[a]["name"], persons[b]["name"], round(float(np.median(top)), 3),
                                round(float(top.max()), 3)])
        return out

    async def _check(self, skip: set):
        try:
            async with self.lock:
                m = self.s.settings.get()["match"]
                root = os.path.join(self.s.data_dir, "tuning")
                dirs = [d for d in (sorted(os.listdir(root)) if os.path.isdir(root) else [])
                        if re.fullmatch(r"\d{8}-\d{6}", d)]
                evs = [e for e in self.s.events.recent(500) if e.get("mode") == "auto"]
                todo = []
                for d in dirs:
                    ev = min(evs, key=lambda e: abs(e["ts"] - e.get("duration", 0) - _ts(d)), default=None)
                    if ev and abs(ev["ts"] - ev.get("duration", 0) - _ts(d)) < 6 \
                            and ((ev.get("best") or {}).get("name") or ev.get("result") == "match"):
                        todo.append((d, ev))
                self.job["total"], rows = len(todo), []
                for d, ev in todo:
                    r = await self._check_one(os.path.join(root, d), d, ev, m, skip)
                    if r:
                        rows.append(r)
                    self.job["done"] += 1
                self.checked = {"ts": time.time(), "skip": sorted(skip), "pairs": await asyncio.to_thread(self.pairs), "scans": rows}
                self.job["state"] = "done"
        except Exception as e:  # noqa: BLE001
            log.exception("등록 상태 점검 실패")
            self.job.update(state="error", detail=str(e))

    async def _check_one(self, path, d, ev, m, skip):
        from .scanner import _bump
        seen = []
        for fn in sorted(os.listdir(path)):
            if not fn.endswith(".jpg"):
                continue
            await self._yield()
            t1 = time.time()
            img = await asyncio.to_thread(cv2.imread, os.path.join(path, fn))
            if img is None:
                continue
            faces, dark = await asyncio.to_thread(find_faces, self.s.engine, img, m)
            await asyncio.sleep(min(3.0, 2 * (time.time() - t1)))
            if faces:
                seen.append((int(fn[:-4]), faces, dark))
        if not seen:
            return None
        persons, M, owner = self.s.people.gallery()
        smp = [x for p in persons for x in p["samples"]]
        ts = np.array([x.get("ts", 0) for x in smp])
        F = np.array([f.embedding for _, fs, _ in seen for f in fs], np.float32)
        same = (M @ F.T).max(axis=1) > 0.985        # 이 스캔에서 나온 바로 그 사진
        t0 = _ts(d)
        drop = same | ((ts >= t0 - 5) & (ts <= t0 + 90)) | np.array([x.get("scan") == d for x in smp], bool)
        label = None
        for k in np.flatnonzero(same):              # 같은 스캔에서 함께 배운 사진도 모두 뺌 (한 번에 지정한 묶음)
            if smp[k].get("src") == "review":
                drop |= np.array([x.get("src") == "review" for x in smp]) & (np.abs(ts - ts[k]) < 5) & (owner == owner[k])
                label = persons[int(owner[k])]["name"]
        drop |= np.array([x["id"] in skip for x in smp], bool)
        Mk, ok = M[~drop], owner[~drop]
        ids = [x["id"] for x, k in zip(smp, drop) if not k]
        if not ids:
            return None
        light, miss, strict = {}, {}, Votes(m["consec_strict"], m.get("strict_window", 8))
        name = {p["id"]: p["name"] for p in persons}
        who_l = who_s = None
        rows, tight = [], 0
        for i, faces, dark in seen:
            js = [self.s.scanner._judge(f, persons, Mk, ok, m) for f in faces]
            lo = [j["pid"] for j in js if j["pass_l"] and (not dark or j["sim"] >= m["thr_phone"] + m["dark_margin"])]
            hi = [] if dark else [j["pid"] for j in js if j["pass_s"]]
            fast = [j["pid"] for j in js if j["pass_l"] and j["qok_p"] and not dark and j["sim"] >= (m["fast_sim"] or 9)]
            _bump(light, miss, lo, any(j["qok_l"] for j in js))
            strict.add(hi)
            for p in lo:
                if who_l is None and (light.get(p, 0) >= m["consec_phone"] or p in fast):
                    who_l = [name[p], i]
            for p in hi:
                if who_s is None and strict.get(p) >= strict.need:
                    who_s = [name[p], i]
            tight += any(j["qok_l"] and j["sim"] >= m["thr_phone"] and j["sim"] - j["second"] < m["min_margin"] for j in js)
            rows.append([i, js[0]["name"], js[0]["sim"], js[0]["second"], js[0]["q"]["size"],
                         ids[int(np.argmax(Mk @ faces[0].embedding))]])      # 마지막: 가장 비슷했던 등록 사진
        return {"scan": d, "result": ev["result"], "was": ev.get("person"), "label": label, "left_out": int(drop.sum()),
                "with_phone": who_l, "face_only": who_s, "tight": tight, "faces": rows}

    async def _replay(self, path, d, t0, ev, st, m):
        """저장된 프레임을 실사용과 같은 순서로 다시 판정 → 놓친 얼굴 모으기 + 큰 모델 채점 + 얼굴만 판정의 새/옛 방식 비교."""
        from .scanner import _bump
        persons, M, owner = self.s.people.gallery()
        ts = np.array([x.get("ts", 0) for p in persons for x in p["samples"]])
        keep = ts < t0          # 그때 있던 등록 사진만
        if not keep.any():
            return
        Mk, ok = M[keep], owner[keep]
        entries, old, miss = [], {}, {}
        new = Votes(m["consec_strict"], m.get("strict_window", 8))
        old_i = new_i = None
        for fn in sorted(os.listdir(path)):
            if not fn.endswith(".jpg"):
                continue
            await self._yield()
            t1 = time.time()
            with open(os.path.join(path, fn), "rb") as f:
                jpg = f.read()
            img = await asyncio.to_thread(cv2.imdecode, np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
            if img is None:
                continue
            faces, dark = await asyncio.to_thread(find_faces, self.s.engine, img, m)
            await asyncio.sleep(min(3.0, 2 * (time.time() - t1)))      # 셋 중 하나만 일하고 쉼 — HA가 느려지지 않게
            if not faces:
                continue
            i = int(fn[:-4])
            judged = [self.s.scanner._judge(f, persons, Mk, ok, m) for f in faces]
            ps = [] if dark else [j["pid"] for j in judged if j["pass_s"]]
            _bump(old, miss, ps, any(j["qok"] for j in judged))
            new.add(ps)
            if old_i is None and any(old.get(p, 0) >= m["consec_strict"] for p in ps):
                old_i = i
            if new_i is None and any(new.get(p) >= new.need for p in ps):
                new_i = i
            entries += [entry(i, None, f, j, dark, jpg) for f, j in zip(faces, judged)]
        self.job["compare"].append([d, ev["result"], ev.get("via"), old_i, new_i])
        if not entries:
            return
        await asyncio.to_thread(undark, self.s.engine, entries)
        sid = f"{d}-{zlib.crc32(d.encode()):08x}"
        if ev["result"] in MISSED:
            self.job["found"] += await self._collect(sid, t0, ev, entries, [], st)
        if (st.get("shadow") or {}).get("enabled"):
            await self._score(sid, t0, ev, entries, st, {"replay": True, "old_i": old_i, "new_i": new_i})
