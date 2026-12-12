"""문 앞 사진 저장 (보안, 켰을 때만).

실제 스캔(auto)에서 얼굴이 잡혔거나 화면이 크게 바뀐 경우에만, 스캔 한 번에 최대 3장을 /data/snaps/<id>/ 에 저장.
- 얼굴이 있으면: 처음 얼굴이 잡힌 사진, 얼굴이 가장 크게 나온 사진, 판정(문 연) 사진
- 얼굴이 없으면: 첫 사진과 가장 많이 달라진 사진 (허리 숙여 택배 가져가기 등 얼굴을 안 보이는 경우)
- 엘리베이터 쪽으로 지나가기만 하면 화면이 그대로라 저장하지 않음
- 스캔 중에는 메모리에 후보 몇 장(JPEG 그대로)만 들고 있다가, 문 열기 신호를 다 보낸 뒤 디스크에 씀 → 인식·문 열기 시간 영향 없음
- days일이 지나거나 전체가 max_mb를 넘으면 오래된 것부터 지움. HA 백업에서는 빠짐(config.json backup_exclude)
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time

import cv2
import numpy as np

SNAP_W, SNAP_H = 80, 54        # 화면 변화 비교용 축소 크기 (흑백)
ID_RE = re.compile(r"\d{8}-\d{6}-[0-9a-f]{8}")


def _small(img) -> np.ndarray:
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    s = cv2.resize(g, (SNAP_W, SNAP_H), interpolation=cv2.INTER_AREA).astype(np.int16)
    return s - int(s.mean())   # 카메라 자동 노출로 전체 밝기만 바뀐 건 변화로 안 봄


def _diff(a, b) -> float:
    return float(np.abs(a - b).mean())


class Collector:
    """스캔 한 번 동안 저장할 후보를 고름 (메모리에만)."""

    def __init__(self):
        self.base = None
        self.prev = None
        self.max_chg = 0.0
        self.first_face = None     # (i, t, jpg)
        self.big_face = None       # (size, i, t, jpg)
        self.decision = None       # (i, t, jpg)
        self.moves: list = []      # [(chg, i, t, jpg)] 화면 변화 큰 순 최대 3장 (서로 2장 이상 떨어진 것)

    def add(self, i: int, t: float, jpg: bytes, img, faces) -> None:
        if faces:
            if self.first_face is None:
                self.first_face = (i, t, jpg)
            size = max(int(f.size) for f in faces)
            if self.big_face is None or size > self.big_face[0]:
                self.big_face = (size, i, t, jpg)
        s = _small(img)
        if self.base is None:
            self.base = s
            self.prev = s
            return
        chg = max(_diff(s, self.base), _diff(s, self.prev))
        self.prev = s
        self.max_chg = max(self.max_chg, chg)
        near = [m for m in self.moves if abs(m[1] - i) < 2]
        if near:
            if chg > near[0][0]:
                self.moves.remove(near[0])
                self.moves.append((chg, i, t, jpg))
        else:
            self.moves.append((chg, i, t, jpg))
        self.moves = sorted(self.moves, key=lambda m: -m[0])[:3]

    def mark_decision(self, i: int, t: float, jpg: bytes) -> None:
        self.decision = (i, t, jpg)

    def pick(self, change_thr: float) -> list:
        """[(label, i, t, jpg)] 최대 3장, 시간순. 저장할 게 없으면 빈 목록."""
        out: dict[int, tuple] = {}
        if self.first_face:
            i, t, j = self.first_face
            out[i] = ("첫 얼굴", i, t, j)
        if self.big_face:
            _, i, t, j = self.big_face
            out.setdefault(i, ("가장 큰 얼굴", i, t, j))
        if self.decision:
            i, t, j = self.decision
            out[i] = ("판정", i, t, j)
        if not out and self.max_chg >= change_thr:
            for chg, i, t, j in self.moves:
                if chg >= change_thr * 0.6:
                    out[i] = ("움직임", i, t, j)
        elif out and len(out) < 3:
            # 얼굴 사진이 적으면 화면 변화가 큰 장면으로 채움 (얼굴을 돌린 뒤 행동)
            for chg, i, t, j in self.moves:
                if len(out) >= 3:
                    break
                if chg >= change_thr and i not in out:
                    out[i] = ("움직임", i, t, j)
        return sorted(out.values(), key=lambda x: x[1])[:3]


class Snaps:
    def __init__(self, data_dir):
        self.root = os.path.join(data_dir, "snaps")

    def save(self, sid: str, picks: list, meta: dict) -> None:
        d = os.path.join(self.root, sid)
        os.makedirs(d, exist_ok=True)
        files = []
        for k, (label, i, t, jpg) in enumerate(picks, 1):
            fn = f"{k}.jpg"
            with open(os.path.join(d, fn), "wb") as f:
                f.write(jpg)
            files.append({"file": fn, "label": label, "t": t, "i": i})
        with open(os.path.join(d, "meta.json"), "w") as f:
            json.dump({**meta, "files": files}, f, ensure_ascii=False)

    def path(self, sid: str, fn: str | None = None):
        if not ID_RE.fullmatch(sid or ""):
            return None
        if fn is not None and not re.fullmatch(r"[1-9]\.jpg|meta\.json", fn):
            return None
        p = os.path.join(self.root, sid, *( [fn] if fn else [] ))
        return p if os.path.exists(p) else None

    def meta(self, sid: str):
        p = self.path(sid, "meta.json")
        if not p:
            return None
        try:
            with open(p) as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def delete(self, sid: str) -> bool:
        p = self.path(sid)
        if not p:
            return False
        shutil.rmtree(p, ignore_errors=True)
        return True

    def _dirs(self):
        if not os.path.isdir(self.root):
            return []
        out = []
        for d in os.listdir(self.root):
            p = os.path.join(self.root, d)
            if ID_RE.fullmatch(d) and os.path.isdir(p):
                size = sum(os.path.getsize(os.path.join(p, f)) for f in os.listdir(p))
                out.append((d, os.path.getmtime(p), size))
        return sorted(out, key=lambda x: x[1])

    def summary(self) -> dict:
        ds = self._dirs()
        return {"count": len(ds), "mb": round(sum(x[2] for x in ds) / 1e6, 1)}

    def clean(self, days: float, max_mb: float) -> int:
        ds = self._dirs()
        cutoff = time.time() - float(days) * 86400
        total = sum(x[2] for x in ds)
        n = 0
        for d, mt, size in ds:
            if mt < cutoff or total > float(max_mb) * 1e6:
                shutil.rmtree(os.path.join(self.root, d), ignore_errors=True)
                total -= size
                n += 1
        return n

    def clear(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)
