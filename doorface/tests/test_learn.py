"""가짜 얼굴 엔진으로 판정·배우기 흐름을 처음부터 끝까지 확인 (실제 얼굴 사진 없이)."""
import asyncio
import json
import os
import time

import cv2
import numpy as np
import pytest

from app import ha
from app.engine import Face
from app.learn import Learner, Votes, group
from app.scanner import Scanner
from app.store import Events, People, Settings

rng = np.random.default_rng(3)
V = np.linalg.qr(rng.normal(size=(512, 40)))[0].T.astype(np.float32)   # 서로 직각인 40개 방향
A, B, X, Y = V[0], V[1], V[2], V[3]


def face(base, sim, k=10, size=90, yaw=0.05, det=True):
    """base와 유사도가 sim인 얼굴. k가 다르면 서로 다른 사진."""
    e = sim * base + np.sqrt(1 - sim ** 2) * V[k]
    return dict(emb=e.astype(np.float32), size=size, yaw=yaw)


class FakeEngine:
    def __init__(self):
        self.reg = {}

    def jpg(self, faces):
        n = len(self.reg) + 1
        img = np.full((96, 128, 3), 120, np.uint8)
        for b in range(12):     # 사진 번호를 흰/검은 칸으로 적어 둠
            img[:16, b * 10:b * 10 + 10] = 255 if n >> b & 1 else 0
        self.reg[n] = faces
        return cv2.imencode(".jpg", img)[1].tobytes()

    def analyze(self, img, det_size=320, thr=0.5, max_faces=4):
        g = img[8, 5:125:10, 0]
        n = sum(1 << b for b in range(12) if g[b] > 127)
        out = []
        for f in self.reg.get(n, []):
            kps = np.array([[30, 30], [60, 30], [45, 45], [35, 60], [55, 60]], np.float32)
            out.append(Face(np.array([10, 10, 10 + f["size"], 10 + f["size"]], float), kps, 0.9, f["emb"],
                            np.full((112, 112, 3), 90, np.uint8),
                            {"size": f["size"], "det": .9, "yaw": f["yaw"], "pitch": .05, "sharp": 50.}))
        return out[:max_faces]


class Cap:
    def __init__(self, frames, dt=0.05):
        self.f, self.dt, self.opens = frames, dt, 0

    async def frames(self, n, warmup, pace=None):
        for j in self.f:
            await asyncio.sleep(self.dt)
            yield {"jpg": j, "status": "ok", "cap": .05, "at": 0}

    async def wallpad_open(self, times=(0.0,)):
        self.opens += 1
        return True, "ok"

    async def hangup(self, late=False):
        return "ended"


class App:
    def __init__(self, d):
        self.data_dir, self.pack = str(d), "buffalo_s"
        self.settings, self.people, self.events = Settings(self.data_dir), People(self.data_dir), Events(self.data_dir)
        self.engine, self.mqtt, self.snaps = FakeEngine(), None, None
        self.scanner = Scanner(self)
        self.learner = Learner(self, "x")
        self.settings.update({"door": {"auto_open": True, "wallpad_open": True, "sensor": "door"},
                              "review": {"enabled": True},
                              "match": {"thr_phone": .45, "thr_strict": .53, "consec_strict": 3, "min_face": 65}})

    def _download(self, *a):
        raise AssertionError("내려받으면 안 됨")

    async def notify_scanning(self, on): ...
    async def notify_result(self, r): ...
    async def publish_review(self): ...

    def person(self, name, base, policy="adaptive", phone="ph"):
        p = self.people.add(name, policy)
        self.people.update(p["id"], {"phone_entity": phone, "phone_states": "on"})
        self.people.add_sample(p["id"], b"x", base, {"size": 90})
        self.people.data["people"][-1]["samples"][-1]["ts"] = time.time() - 9999
        self.people._cache = None
        return p["id"]


@pytest.fixture
def app(tmp_path, monkeypatch):
    a = App(tmp_path)
    a.states = {"door": "off", "ph": "off", "ph2": "off"}
    a.t0 = None

    async def state(ent):
        v = a.states.get(ent)
        if callable(v):
            v = v(time.time() - a.t0)
        return {"state": v, "last_changed": "2026-01-01T00:00:00+00:00"} if v else None
    monkeypatch.setattr(ha, "state", state)
    return a


def scan(app, frames, dt=0.05):
    async def go():
        app.capturer = Cap([app.engine.jpg(f) for f in frames], dt)
        app.t0 = time.time()
        r = await app.scanner.run("auto", "ha")
        rest = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and "after_scan" in repr(t)]
        await asyncio.gather(*rest)
        return r
    return asyncio.run(go())


# ---- 판정 ----
def test_late_phone_opens_with_earlier_face(app):
    app.person("가", A)
    app.states["ph"] = lambda t: "on" if t > 0.9 else "off"
    r = scan(app, [[face(A, .5, 10)], [face(A, .48, 11)]] + [[face(A, .30, 12)]] * 20, .1)
    assert r["result"] == "match" and r["via"] == "phone" and r["opened"] and r["late"] > 0
    assert app.capturer.opens >= 1


def test_late_phone_works_when_face_is_gone(app):
    app.person("가", A)
    app.states["ph"] = lambda t: "on" if t > 0.9 else "off"
    r = scan(app, [[face(A, .6)]] + [[]] * 20, .1)
    assert r["result"] == "match" and r["late"] > 0


def test_phone_never_seen_keeps_door_closed_and_collects(app):
    app.person("가", A)
    r = scan(app, [[face(A, .5, 10)], [face(A, .48, 11)]] + [[face(A, .4, 12)]] * 4)
    assert r["result"] == "phone_missing" and app.capturer.opens == 0
    it = app.learner.review.items()
    assert len(it) == 1 and it[0]["near"]["name"] == "가"


def test_other_persons_phone_does_not_open(app):
    app.person("가", A, phone="ph")
    app.person("나", B, phone="ph2")
    app.states["ph2"] = "on"
    r = scan(app, [[face(A, .5, 10)]] * 6)
    assert r["result"] == "phone_missing" and app.capturer.opens == 0
    assert app.learner.review.items()[0]["phones"] == ["나"]


def test_single_face_057_needs_phone(app):
    app.person("가", A)
    fr = [[face(A, .57, 10)]] + [[face(A, .43, 11)]] * 3
    assert scan(app, fr)["result"] in ("no_match", "phone_missing")
    assert app.capturer.opens == 0
    app.states["ph"] = "on"
    r = scan(app, fr)
    assert r["result"] == "match" and r["fast"] and r["frames"] == 1


def test_face_only_three_of_last_eight(app):
    app.person("가", A)
    lo = [face(A, .4, 12)]
    r = scan(app, [[face(A, .6, 10)], lo, lo, [face(A, .58, 11)], lo, lo, [face(A, .6, 13)], lo])
    assert r["result"] == "match" and r["via"] == "face" and r["frames"] == 7
    r = scan(app, [[face(A, .6, 10)], lo, lo, lo, lo, [face(A, .58, 11)], lo, lo, lo, [face(A, .6, 13)], lo])
    assert r["result"] != "match"       # 8장보다 넓게 흩어지면 안 셈


def test_small_or_dark_face_never_counts_for_face_only(app):
    app.person("가", A)
    r = scan(app, [[face(A, .7, 10, size=62)]] * 8)
    assert r["result"] != "match" and app.capturer.opens == 0


def test_door_opened_during_wait_does_not_open(app):
    app.person("가", A)
    app.states["ph"] = lambda t: "on" if t > 1.2 else "off"
    app.states["door"] = lambda t: "on" if t > 0.3 else "off"
    r = scan(app, [[face(A, .5, 10)]] * 2 + [[]] * 20, .1)
    assert r["result"] == "door_opened" and app.capturer.opens == 0


def test_door_sensor_unknown_blocks_face_only(app):
    app.person("가", A)
    app.settings.update({"door": {"on_unknown": "phone_only"}})
    app.states["door"] = "unavailable"
    r = scan(app, [[face(A, .7, 10)]] * 6)
    assert r["result"] != "match" and app.capturer.opens == 0


def test_votes():
    v = Votes(3, 8)
    for p in (["a"], [], ["a", "b"], ["a"]):
        v.add(p)
    assert v.get("a") == 3 and v.get("b") == 1 and v.get("z", 0) == 0 and max(v.values()) == 3
    assert Votes(4, 2).h.maxlen == 4


# ---- 놓친 얼굴 ----
def test_stranger_is_collected_then_learned_only_after_assign(app):
    app.person("가", A)
    fr = [[face(X, .8, k)] for k in (10, 11, 12, 13, 14, 15)]
    r = scan(app, fr)
    assert r["result"] == "no_match"
    it = app.learner.review.items()
    assert len(it) == 1 and len(it[0]["faces"]) == 6 and "emb" not in it[0]["faces"][0]
    assert len(app.people.list()) == 1                       # 스스로 등록하지 않음
    pid = app.people.add("새분", "strict")["id"]
    out = app.learner.assign(it[0]["id"], pid, [0, 1, 2, 3])
    assert out["added"] == 4 and app.learner.review.count() == 0
    assert app.learner.assign(it[0]["id"], pid, [0]) is None  # 두 번은 안 됨
    r = scan(app, [[face(X, .8, k)] for k in (20, 21, 22, 23)])
    assert r["result"] == "match" and r["via"] == "face" and r["person"] == "새분"


def test_two_people_in_one_scan_are_separated(app):
    app.person("가", A)
    r = scan(app, [[face(X, .8, k), face(Y, .8, k + 8, size=80)] for k in (10, 11, 12)])
    assert r["result"] == "no_match"
    its = app.learner.review.items()
    assert len(its) == 2 and all(len(i["faces"]) == 3 for i in its)


def test_far_or_noise_faces_are_ignored_and_match_not_collected(app):
    app.person("가", A)
    scan(app, [[face(X, .8, 10, size=30)]] * 3)
    scan(app, [[face(X, .8, 10, yaw=.8)]])
    app.states["ph"] = "on"
    assert scan(app, [[face(A, .8, 10)]])["result"] == "match"
    assert app.learner.review.count() == 0


def test_review_off_saves_nothing(app):
    app.settings.update({"review": {"enabled": False}})
    app.person("가", A)
    scan(app, [[face(X, .8, 10)]] * 3)
    assert not os.path.exists(app.learner.review.root)


def test_review_paths_and_clean(app):
    app.person("가", A)
    scan(app, [[face(X, .8, k)] for k in (10, 11, 12)])
    rv = app.learner.review
    iid = rv.items()[0]["id"]
    assert rv.path(iid, "f0.jpg") and rv.path(iid, "scene.jpg")
    for bad in ("../x", "..", "", iid + "/.."):
        assert rv.path(bad, "f0.jpg") is None and not rv.delete(bad) and rv.get(bad) is None
    assert rv.path(iid, "meta.json") is None and rv.path(iid, "../meta.json") is None
    assert rv.clean(14, 60) == 0 and rv.clean(14, 0) == 1 and rv.count() == 0


def test_review_samples_are_capped_but_manual_ones_stay(app):
    pid = app.person("가", A)
    for k in range(35):
        app.people.add_sample(pid, b"x", V[k % 40], {"size": 80}, src="review")
    assert app.people.prune_src(pid, "review", 30) == 5
    s = app.people.get(pid)["samples"]
    assert len(s) == 31 and sum("src" not in x for x in s) == 1


def test_group_same_frame_never_merged():
    e = [dict(i=1, emb=A, q={"size": 90}), dict(i=1, emb=A, q={"size": 80}), dict(i=2, emb=A, q={"size": 70})]
    assert sorted(len(g) for g in group(e)) == [1, 2]


# ---- 지난 스캔에서 가져오기, 큰 모델 관찰 ----
class FakeNet:
    def embed(self, crops):
        return np.stack([A for _ in crops])


def test_backfill_once_and_shadow_ignores_later_samples(app):
    pid = app.person("가", A)
    t0 = time.time() - 3600
    name = time.strftime("%Y%m%d-%H%M%S", time.localtime(t0))
    d = os.path.join(app.data_dir, "tuning", name)
    os.makedirs(d)
    lo = [face(A, .4, 12)]
    for i, f in enumerate([[face(A, .6, 10)], lo, lo, [face(A, .6, 11)], lo, lo, [face(A, .6, 13)]], 1):
        with open(os.path.join(d, f"{i:02d}.jpg"), "wb") as fh:
            fh.write(app.engine.jpg(f))
    with open(app.events.path, "w") as f:
        f.write(json.dumps({"ts": t0 + 9, "duration": 9, "mode": "auto", "result": "door_opened", "best": {"name": "가"}}) + "\n")
    app.people.add_sample(pid, b"x", face(A, .6, 10)["emb"], {"size": 90})    # 그 스캔 뒤에 추가된 사진
    app.settings.update({"shadow": {"enabled": True}})
    app.learner.big.open = lambda: setattr(app.learner.big, "net", FakeNet())

    async def go():
        assert app.learner.backfill()
        assert not app.learner.backfill()       # 도는 중엔 또 시작 안 함
        await app.learner._task
    asyncio.run(go())
    j = app.learner.job
    assert (j["state"], j["done"], j["total"], j["found"]) == ("done", 1, 1, 1)
    assert j["compare"] == [[name, "door_opened", None, None, 7]]
    rec = app.learner.shadow.recent(5)[0]
    assert rec["old_i"] is None and rec["new_i"] == 7
    assert max(r[1] for r in rec["rows"]) < .61 and app.learner.big.net is None
    app.learner.shadow_summary()
    app.learner.review.delete(app.learner.review.items()[0]["id"])
    asyncio.run(go())
    assert app.learner.review.count() == 0      # 지운 것은 다시 나오지 않음


def test_big_model_stays_off_when_memory_is_low(app, monkeypatch):
    import app.learn as L
    monkeypatch.setattr(L, "free_mb", lambda: 400)
    app.person("가", A)
    app.states["ph"] = "on"
    app.settings.update({"shadow": {"enabled": True}})
    app.learner.big.open = lambda: pytest.fail("올리면 안 됨")
    assert scan(app, [[face(A, .8, 10)]])["result"] == "match"
    assert "쉬는 중" in app.learner.shadow_summary()["note"]


def test_learning_failure_does_not_break_scan(app, monkeypatch):
    app.person("가", A)
    app.states["ph"] = "on"
    app.settings.update({"shadow": {"enabled": True}})      # 내려받기가 실패해도
    r = scan(app, [[face(A, .8, 10)]])
    assert r["result"] == "match" and r["opened"]


def test_check_leaves_out_the_scan_itself_and_changes_nothing(app):
    app.person("가", A)
    pid = app.people.add("새분", "strict")["id"]
    now = time.time()
    names = []
    for n, (off, ks) in enumerate([(7200, (10, 11, 12, 13)), (3600, (20, 21, 22, 23))]):
        d = time.strftime("%Y%m%d-%H%M%S", time.localtime(now - off))
        names.append(d)
        os.makedirs(os.path.join(app.data_dir, "tuning", d))
        for i, k in enumerate(ks, 1):
            with open(os.path.join(app.data_dir, "tuning", d, f"{i:02d}.jpg"), "wb") as fh:
                fh.write(app.engine.jpg([face(X, .8, k)]))
        with open(app.events.path, "a") as f:
            f.write(json.dumps({"ts": int(now - off) + 9, "duration": 9, "mode": "auto", "result": "no_match",
                                "best": {"name": "가"}}) + "\n")
    # 첫 스캔에서만 배움 → 첫 스캔은 비교할 것이 없어 못 알아보고, 둘째 스캔은 알아봐야 함
    for k in (10, 11, 12, 13):
        app.people.add_sample(pid, b"x", face(X, .8, k)["emb"], {"size": 90}, src="review", scan=names[0])
    app.states["door"] = "off"
    app.capturer = Cap([])

    async def go():
        assert app.learner.check() and not app.learner.check()
        await app.learner._task
    asyncio.run(go())
    a, b = app.learner.checked["scans"]
    assert a["left_out"] == 4 and a["face_only"] is None and a["label"] == "새분"
    assert b["left_out"] == 0 and b["face_only"] == ["새분", 3] and b["with_phone"] == ["새분", 1]
    assert app.capturer.opens == 0 and app.learner.review.count() == 0
    assert len(app.people.get(pid)["samples"]) == 4 and len(app.learner.checked["pairs"]) == 2

    # 둘째 스캔을 알아보게 한 사진들을 뺐다고 치면 못 알아봄 (실제로 지우지는 않음)
    ids = [x["id"] for x in app.people.get(pid)["samples"]]
    assert b["faces"][0][-1] in ids

    async def go2():
        assert app.learner.check(ids)
        await app.learner._task
    asyncio.run(go2())
    assert app.learner.checked["scans"][1]["face_only"] is None and len(app.people.get(pid)["samples"]) == 4
