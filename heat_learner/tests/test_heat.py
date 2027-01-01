import json
import re
import threading
import urllib.error
import urllib.request
from pathlib import Path

import numpy as np
import pytest

from app import model, planner
from app.engine import Engine
from app.ha import Ha, NotAllowed
from app.main import discovery, summary
from app.report import view
from app.store import Bins, bin_mean
from app.web import serve

from . import sim
from .fake import OPTS, FakeHa

APP = Path(__file__).parent.parent / "app"


# ---------- 관찰 전용 ----------
@pytest.mark.parametrize("m,p", [("POST", "/services/climate/set_temperature"), ("POST", "/services/script/turn_on"),
                                 ("POST", "/services/input_number/set_value"), ("POST", "/states/climate.heater_1"),
                                 ("POST", "/services/weather/get_forecasts/../../climate/set_temperature"),
                                 ("DELETE", "/states/climate.heater_1"), ("GET", "/services"), ("GET", "/states/climate.a/../../services")])
def test_cannot_write(m, p):
    with pytest.raises(NotAllowed):
        Ha("http://127.0.0.1:1", "x")._call(m, p)


def test_only_one_door_to_ha():
    src = {f.name: f.read_text() for f in APP.glob("*.py")}
    assert [n for n, s in src.items() if "urlopen" in s] == ["ha.py", "main.py"] or sorted(n for n, s in src.items() if "urlopen" in s) == ["ha.py", "main.py"]
    assert src["main.py"].count("urlopen") == 1 and "services/mqtt" in src["main.py"]
    assert ".subscribe(" not in src["main.py"]
    topics = re.findall(r"\.publish\((f?\"[^\"]+\"|\w+)", src["main.py"])
    assert set(topics) == {'f"homeassistant/{path}/config"', 'f"{P}/status"', "STATE"}
    assert not any(re.search(r"set_temperature|turn_on|turn_off|set_value", s) for s in src.values())


def test_history_of_unchanged_value(monkeypatch):
    h = Ha("http://x", "x")
    old = {"state": "24.0", "attributes": {}, "last_updated": "2026-12-19T23:39:57+00:00"}
    monkeypatch.setattr(h, "_call", lambda m, p, *a, **k: [] if "history" in p else old)
    t = 1797723597   # 위 시각
    assert h.history("input_number.a", t + 1000, t + 2000) == [(t + 1000, old)]
    assert h.history("input_number.a", t - 2000, t - 1000) == []
    assert h.history("input_number.a", t - 100, t + 100) == [(t, old)]


# ---------- 계산 ----------
def test_bin_mean():
    v = bin_mean([(0, 1.0), (450, 3.0), (600, np.nan), (700, 5.0), (890, np.nan)], 0, 4)
    assert v[0] == 1 and v[1] == pytest.approx(2) and v[2] == pytest.approx(5) and np.isnan(v[3])


def test_run_matches_fine_integration():
    p = model.Params([.4, .03, .25], [3, .5, .2, .1])
    u = np.array([1.] * 12 + [0.] * 60)
    x = p.run([22, 24], u, np.full(72, -5.), np.zeros((72, 2)))[-1]
    a, f = 22., 24.
    for i in range(72):
        for _ in range(300):
            h = 1 / 3600
            a, f = a + h * (.4 * (f - a) + .03 * (-5 - a) + .1), f + h * (3 * u[i] - .25 * (f - a))
    assert x == pytest.approx([a, f], abs=5e-3)


def test_sun():
    ts = np.array([1797865200 + 3600 * h for h in (0, 9.5, 15.5)])   # KST 0시, 9시반, 15시반
    s = model.sun_basis(ts, 37.5, 127, np.zeros(3))
    assert np.allclose(s[0], 0) and s[1, 0] > .7 > s[1, 1] + .3 and s[2, 1] > .7 > s[2, 0] + .3


def test_planner():
    p = model.Params([.45, .03, .25], [2, 0, 0, 0])
    n = 288
    to, sun = np.full(n, -3.), np.zeros((n, 2))
    low = np.full(n, 22.)
    low[120:168] = 23.5
    on = planner.plan(p, [23, 25], to, sun, low)
    T = p.run([23, 25], np.repeat(on.astype(float), 3), to, sun)[1:, 0]
    assert (T >= low - .11).all() and 0 < on.sum() < 60
    run = max(len(s) for s in "".join("1" if q else "0" for q in on).split("0"))
    assert run <= planner.MAX_RUN
    assert planner.plan(p, [30, 32], np.full(n, 20.), sun, np.full(n, 20.)).sum() == 0


def test_learns_and_predicts():
    ts, to, cl = sim.weather(18, 3)
    sun = model.sun_basis(ts, 37.5, 127, cl)
    R, U, T = sim.House(0, 1).run(ts, to, cl, sim.v2(24, 45, 90), seed=5)
    n = 12 * 288
    p = model.fit(R[:n], U[:n], to[:n], sun[:n])
    e, naive = [], []
    for o in range(n, len(R) - 72, 24):
        w = slice(o - 288, o)
        x, d, _ = model.estimate(p, R[w], U[w], to[w], sun[w])
        f = p.run(x, U[o:o + 72], to[o:o + 72], sun[o:o + 72], d)[-1, 0]
        e.append(f - T[o + 71])
        naive.append(T[o - 1] - T[o + 71])
    rms = lambda v: np.sqrt(np.mean(np.square(v)))  # noqa: E731
    assert rms(e) < .45 and rms(e) < .6 * rms(naive)


# ---------- 전체 흐름 ----------
@pytest.fixture(scope="module")
def ran(tmp_path_factory):
    d = str(tmp_path_factory.mktemp("d"))
    h = FakeHa(16)
    e = Engine(h, OPTS, d)
    h.now = h.ts[0] + 10 * 86400
    e.tick(h.now)
    while h.now < h.ts[0] + 12.5 * 86400:
        h.now += 900
        e.tick(h.now)
    return h, e, d


def test_flow(ran):
    _, e, _ = ran
    v = json.loads(json.dumps(view(e), default=lambda o: o.item()))
    assert v["verdict"] == "관찰 중" and len(v["checks"]) == 8 and len(v["rooms"]) == 4
    assert v["rooms"][1]["active"] is False and v["rooms"][1]["cmp"] == {} and v["rooms"][1]["trait"]
    assert v["rooms"][0]["cmp"]["save"]["cf_cold"] < 30
    assert v["acc"]["6"]["err"] < .2 and 1.8 < v["energy"]["per_h"] < 2.6
    s = summary(v)
    assert len(s["temps"]) == 4 and 0 <= s["ready"] <= 100
    assert len(discovery(e.rooms)) == 8


def test_restart_continues(ran):
    h, e, d = ran
    e.save()
    e2 = Engine(h, OPTS, d)
    assert e2.done == e.done and e2.b.n == e.b.n and set(e2.params) == set(e.params)
    h.now += 900
    e2.tick(h.now)
    assert e2.done == e.done + 900 and e2.cf["0"]["save"]["u"] is not None
    assert e2.cf["0"]["save"]["t"] == e2.done


def test_outage(ran):
    h, e, d = ran
    h.down = True
    with pytest.raises(OSError):
        e.tick(h.now + 900)
    n = e.b.n
    h.down = False
    h.now += 6 * 3600
    e.tick(h.now)
    assert e.b.n > n and view(e)["rooms"][0]["temp"] is not None


def test_old_format_is_rebuilt(tmp_path):
    (tmp_path / "state.json").write_text('{"done": 5}')
    (tmp_path / "bins.npz").write_bytes(b"xx")
    e = Engine(None, OPTS, str(tmp_path))
    assert e.done == 0 and e.b.t0 is None and (tmp_path / "bins.npz.old").exists()


def test_broken_file(tmp_path):
    (tmp_path / "bins.npz").write_bytes(b"xx")
    b = Bins(str(tmp_path / "bins.npz"))
    assert b.t0 is None and (tmp_path / "bins.npz.broken").exists()


def test_web(ran):
    _, e, _ = ran
    s = serve(e, 0, {"127.0.0.1"}, "127.0.0.1")
    threading.Thread(target=s.serve_forever, daemon=True).start()
    u = f"http://127.0.0.1:{s.server_port}"
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    assert "학습형 난방" in op.open(u + "/").read().decode()
    assert json.load(op.open(u + "/api/state?hours=24"))["rooms"]
    with pytest.raises(urllib.error.HTTPError):
        op.open(urllib.request.Request(u + "/api/state", data=b"{}"))
    s.shutdown()
    s = serve(e, 0, set(), "127.0.0.1")
    threading.Thread(target=s.serve_forever, daemon=True).start()
    with pytest.raises(urllib.error.HTTPError):
        op.open(f"http://127.0.0.1:{s.server_port}/api/state")
    s.shutdown()
