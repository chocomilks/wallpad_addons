"""설정·사람·기록 저장 (/data 아래 JSON)."""
from __future__ import annotations

import copy
import json
import os
import threading
import time
import uuid

import numpy as np

DEFAULT_SETTINGS = {
    "mango": {"host": "", "port": 22, "user": "root"},
    "capture": {"warmup": 2,
                "window_sec": 12,     # 얼굴이 처음 보인 뒤 판정 창(초)
                "max_frames": 80,
                "idle_interval": 1.0,  # 얼굴이 아직 안 보일 때 프레임 사이 쉬는 시간(초)
                "call_limit": 20,     # 통화 시작부터 최대 촬영 시간(초) — 월패드가 25~30초에 스스로 끊으므로 그 전에 끝냄(최대 20)
                "hangup": True,       # 스캔 후 #201 통화 끊기 (통화 버튼 신호 2번)
                "persistent": True},  # 스캔 동안 월패드 셸을 열어 두고 사진 요청(장당 약 0.3초 단축). 실패하면 자동으로 예전 방식
    "match": {
        "thr_phone": 0.50,      # 얼굴+폰 정책 유사도 기준
        "consec_phone": 2,
        "thr_strict": 0.62,     # 얼굴 단독(엄격) 정책
        "consec_strict": 4,
        "strict_window": 8,     # 얼굴 단독: 얼굴이 있는 최근 이 장수 안에서 consec_strict장 통과하면 일치 (연속이 아니어도 됨)
        "min_margin": 0.08,     # 1등-2등 사람 유사도 차이
        "min_face": 70,         # 얼굴 최소 크기(px)
        "min_face_phone": 60,   # 폰이 확인되는 경로(얼굴+폰)에서만 허용하는 최소 크기 — 걸어오는 중 먼 얼굴도 판정
        "fast_sim": 0.55,       # 폰 확인 + 이 유사도 이상이면 1장으로 통과 (0 = 끔)
        "max_yaw": 0.35,        # 정면도 한계(0=정면)
        "max_pitch": 0.35,
        "det_size": 320,
        # 등록 사진 자동 보강: 폰으로 확인돼 열리고 실제로 문이 열린(문 센서) 스캔에서, 기존 사진과 다른 얼굴을 골라 추가
        "auto_enrich": False,
        "enrich_max": 20,       # 사람당 자동 추가 사진 최대(넘으면 오래된 자동 사진부터 지움, 직접 등록한 사진은 유지)
        "enrich_min_sim": 0.52, # 이 유사도 이상인 사진만 후보
        "retry_det_size": 640,  # 못 찾은 사진만 이 검출 크기로 다시 (멀리 있거나 아래쪽 작은 얼굴, 0 = 끔)
        "dark_retry": True,     # 얼굴을 못 찾은 사진만 강한 대비 보정본으로 다시 검출 (역광)
        "dark_margin": 0.03,    # 보정본에서 찾은 얼굴: 폰 경로만, 기준 thr_phone + 이 값
        "enrich_dup": 0.90,     # 기존 사진과 이보다 비슷하면 중복이라 건너뜀        # 검출 입력 크기(작을수록 빠름, 문 앞 얼굴엔 320 충분)
    },
    "door": {"auto_open": False, "script": "script.doorface_open",
             "wallpad_open": False,
             # 월패드로 열 때: open_burst초들에 연달아 → 안 열리면 script_at초에 예비 스크립트(EW11) → retry_at초들에 월패드로 다시
             # → give_up초까지 문 열림센서가 안 열리면 경고. 문이 열리면 즉시 멈춤
             "open_burst": "0,0.3,0.8", "script_at": 2.0, "retry_at": "4,6,8", "give_up": 10.0,  # 판정 즉시 월패드(cmxmm reqCheckEvent 33 = 문열림 버튼)로도 열기. 스크립트는 예비로 함께 실행
             "sensor": "",          # 현관문 열림센서(binary_sensor). 비우면 문 검사 안 함
             "cooldown": 180,       # 문이 열리고 닫힌 뒤 이 시간(초) 동안은 실제 스캔 건너뜀(나가는 사람)
             "on_unknown": "skip"}, # 센서 상태 모름: skip=건너뜀 / phone_only=얼굴+폰 정책만 허용하고 스캔
    "tuning_save": False,
    # 문 앞 사진 저장(보안): 실제 스캔에서 얼굴이 잡혔거나 화면이 크게 바뀐 경우만 최대 3장. HA 백업에서는 빠짐
    "snap": {"enabled": False, "days": 7, "max_mb": 200,
             "change": 8},   # 화면 변화 기준(축소 흑백 평균 차이, 0~255). 얼굴이 없을 때 이 이상이면 저장
    # 놓친 얼굴 모으기: 얼굴은 보였는데 안 열린 스캔의 얼굴을 모아 두고, 사용자가 누구인지 지정하면 등록. HA 백업에서는 빠짐
    "review": {"enabled": False, "days": 14, "max": 60},
    # 큰 모델 관찰: 스캔 뒤 같은 얼굴을 buffalo_l 로도 채점해 점수만 남김 (판정에는 쓰지 않음)
    "shadow": {"enabled": False},
    "ab_enhance": False,    # 화질 보정 비교 기록: 판정은 원본, 보정본 점수는 스캔 뒤 따로 계산해 ab.jsonl 에만 남김(사진 없음)
}


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        elif k in out:
            out[k] = v
    return out


class JsonFile:
    def __init__(self, path, default):
        self.path, self.lock = path, threading.RLock()
        try:
            with open(path) as f:
                self.data = json.load(f)
        except (OSError, ValueError):
            self.data = copy.deepcopy(default)

    def save(self):
        with self.lock:
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)


class Settings(JsonFile):
    def __init__(self, data_dir):
        super().__init__(os.path.join(data_dir, "settings.json"), DEFAULT_SETTINGS)
        self.data = _merge(DEFAULT_SETTINGS, self.data)

    def get(self) -> dict:
        return copy.deepcopy(self.data)

    def update(self, patch: dict) -> dict:
        with self.lock:
            self.data = _merge(self.data, patch)
            self.save()
            return self.get()


class People(JsonFile):
    """사람: {id,name,policy('phone'|'strict'),phone_entity,phone_states,enabled,samples:[{id,file,q,emb}]}"""

    def __init__(self, data_dir):
        self.dir = os.path.join(data_dir, "faces")
        os.makedirs(self.dir, exist_ok=True)
        super().__init__(os.path.join(data_dir, "people.json"), {"model": "", "people": []})
        self._cache = None

    def list(self, with_emb=False):
        out = []
        for p in self.data["people"]:
            q = {k: v for k, v in p.items() if k != "samples"}
            q["samples"] = [{k: v for k, v in s.items() if with_emb or k != "emb"} for s in p["samples"]]
            out.append(q)
        return out

    def get(self, pid):
        return next((p for p in self.data["people"] if p["id"] == pid), None)

    def add(self, name, policy="phone"):
        with self.lock:
            p = {"id": uuid.uuid4().hex[:8], "name": name.strip() or "이름없음", "policy": policy,
                 "phone_entity": "", "phone_states": "home", "enabled": True, "samples": []}
            self.data["people"].append(p)
            self.save()
            self._cache = None
            return p

    def update(self, pid, patch):
        with self.lock:
            p = self.get(pid)
            if not p:
                return None
            for k in ("name", "policy", "phone_entity", "phone_states", "enabled"):
                if k in patch:
                    p[k] = patch[k]
            if "min_face" in patch:   # 사람별 최소 얼굴 크기(아이 등). 0 = 전체 설정. 얼굴 단독(엄격) 경로엔 쓰지 않음
                try:
                    p["min_face"] = max(0, min(200, int(patch["min_face"] or 0)))
                except (TypeError, ValueError):
                    p["min_face"] = 0
            self.save()
            self._cache = None
            return p

    def delete(self, pid):
        with self.lock:
            p = self.get(pid)
            if not p:
                return False
            for s in p["samples"]:
                try:
                    os.remove(os.path.join(self.dir, s["file"]))
                except OSError:
                    pass
            self.data["people"].remove(p)
            self.save()
            self._cache = None
            return True

    def add_sample(self, pid, jpg_bytes: bytes, emb: np.ndarray, q: dict, auto: bool = False,
                   src: str | None = None, scan: str | None = None):
        with self.lock:
            p = self.get(pid)
            if not p:
                return None
            sid = uuid.uuid4().hex[:10]
            fn = f"{pid}_{sid}.jpg"
            with open(os.path.join(self.dir, fn), "wb") as f:
                f.write(jpg_bytes)
            s = {"id": sid, "file": fn, "q": q, "emb": [round(float(x), 6) for x in emb], "ts": time.time()}
            if auto:
                s["auto"] = True
            if src:
                s["src"] = src
            if scan:
                s["scan"] = scan        # 어느 스캔에서 배웠는지 (점검할 때 그 스캔 자신과는 비교하지 않으려고)
            p["samples"].append(s)
            self.save()
            self._cache = None
            return s

    def delete_sample(self, pid, sid):
        with self.lock:
            p = self.get(pid)
            if not p:
                return False
            s = next((x for x in p["samples"] if x["id"] == sid), None)
            if not s:
                return False
            try:
                os.remove(os.path.join(self.dir, s["file"]))
            except OSError:
                pass
            p["samples"].remove(s)
            self.save()
            self._cache = None
            return True

    def prune_auto(self, pid, keep: int) -> int:
        """자동 추가 사진이 keep장을 넘으면 오래된 것부터 지움. 지운 수."""
        return self._prune(pid, keep, lambda x: x.get("auto"))

    def prune_src(self, pid, src: str, keep: int) -> int:
        """'놓친 얼굴'에서 지정해 넣은 사진(src)이 keep장을 넘으면 오래된 것부터 지움."""
        return self._prune(pid, keep, lambda x: x.get("src") == src)

    def _prune(self, pid, keep: int, sel) -> int:
        with self.lock:
            p = self.get(pid)
            if not p:
                return 0
            autos = sorted((x for x in p["samples"] if sel(x)), key=lambda x: x.get("ts", 0))
            drop = autos[:max(0, len(autos) - int(keep))]
            for x in drop:
                try:
                    os.remove(os.path.join(self.dir, x["file"]))
                except OSError:
                    pass
                p["samples"].remove(x)
            if drop:
                self.save()
                self._cache = None
            return len(drop)

    def gallery(self):
        """(person 목록, 임베딩 행렬, 행→사람 인덱스) — 활성 사람만."""
        with self.lock:
            if self._cache is None:
                persons, embs, owner = [], [], []
                for p in self.data["people"]:
                    if not p.get("enabled", True) or not p["samples"]:
                        continue
                    persons.append(p)
                    for s in p["samples"]:
                        embs.append(s["emb"])
                        owner.append(len(persons) - 1)
                M = np.array(embs, dtype=np.float32) if embs else np.zeros((0, 512), np.float32)
                self._cache = (persons, M, np.array(owner, dtype=np.int32))
            return self._cache

    def reembed(self, model_name, embed_fn):
        """모델이 바뀌면 저장된 정렬 얼굴(112x112)로 임베딩을 다시 계산."""
        with self.lock:
            if self.data.get("model") == model_name:
                return 0
            n = 0
            for p in self.data["people"]:
                for s in p["samples"]:
                    path = os.path.join(self.dir, s["file"])
                    if os.path.exists(path):
                        s["emb"] = [round(float(x), 6) for x in embed_fn(path)]
                        n += 1
            self.data["model"] = model_name
            self.save()
            self._cache = None
            return n


class Events:
    """기록(사진 없음). 최근 500건 유지."""

    def __init__(self, data_dir, keep=500, fname="events.jsonl"):
        self.path, self.keep, self.lock = os.path.join(data_dir, fname), keep, threading.Lock()

    def add(self, ev: dict):
        ev = {"ts": time.time(), **ev}
        with self.lock:
            lines = []
            if os.path.exists(self.path):
                with open(self.path) as f:
                    lines = f.readlines()[-(self.keep - 1):]
            lines.append(json.dumps(ev, ensure_ascii=False) + "\n")
            with open(self.path, "w") as f:
                f.writelines(lines)
        return ev

    def recent(self, n=100):
        if not os.path.exists(self.path):
            return []
        with open(self.path) as f:
            lines = f.readlines()[-n:]
        return [json.loads(x) for x in reversed(lines)]
