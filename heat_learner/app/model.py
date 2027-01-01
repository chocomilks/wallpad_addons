"""방 하나의 열 모델과 학습.

상태는 둘: 바닥(F)과 방 공기(A). 온돌은 바닥이 먼저 데워지고 방은 늦게 따라온다.
  dA/dt = a1*(F-A) + a2*(To-A) + s1*해(남동) + s2*해(남서) + g
  dF/dt = q*u - a3*(F-A)
단위는 시간(h)과 °C, u는 밸브 열림(0~1). a1~a3만 비선형이고 나머지는 선형이라,
바깥에서 a1~a3를 찾고 안에서는 최소제곱으로 한 번에 푼다.

온도조절기는 1도 단위로만 알려준다. 그래서 값이 머물러 있을 때는 "±0.5도 안"이라는
범위로만 쓰고, 값이 바뀌는 순간(23↔24)은 "딱 23.5도"라는 정밀한 관측으로 쓴다.
"""
from __future__ import annotations

import math

import numpy as np

DT = 5 / 60          # h
DAY = 288            # 하루 칸 수
STEP_S = 300
# a1, a2, a3 사전값(로그)과 퍼짐
A_MU = np.log([0.25, 0.02, 0.35])
A_SD = np.array([0.7, 0.7, 0.5])
# 선형: q, s1, s2, g
L_MU = np.array([4.0, 0.4, 0.4, 0.1])
L_SD = np.array([2.5, 0.5, 0.5, 0.3])
EFF = 1 / 8          # 5분 간격 오차는 서로 닮아 있으므로 정보량을 줄여서 센다


def sun_basis(ts: np.ndarray, lat: float, lon: float, cloud: np.ndarray) -> np.ndarray:
    """(n,2) 남동·남서 수직창에 드는 해. 1이면 맑은 날 정면."""
    d = ts / 86400.0 + 2440587.5 - 2451545.0
    g = np.radians((357.529 + 0.98560028 * d) % 360)
    lam = np.radians((280.459 + 0.98564736 * d) % 360 + 1.915 * np.sin(g) + 0.020 * np.sin(2 * g))
    eps = np.radians(23.439 - 3.6e-7 * d)
    ra, dec = np.arctan2(np.cos(eps) * np.sin(lam), np.cos(lam)), np.arcsin(np.sin(eps) * np.sin(lam))
    ha = np.radians((280.46062 + 360.98564737 * d + lon) % 360) - ra
    la = math.radians(lat)
    el = np.arcsin(np.sin(la) * np.sin(dec) + np.cos(la) * np.cos(dec) * np.cos(ha))
    az = np.arctan2(-np.sin(ha), np.tan(dec) * np.cos(la) - np.sin(la) * np.cos(ha))
    up = np.clip(el / math.radians(8), 0, 1)
    tr = up * (1 - 0.75 * np.clip(np.nan_to_num(cloud, nan=0.5), 0, 1) ** 3.4)
    return np.stack([tr * np.cos(el) * np.clip(np.cos(az - math.radians(a)), 0, None) for a in (135, 225)], 1)


def step_matrix(a: np.ndarray, dt: float = DT):
    """한 칸 전이행렬 M과 입력행렬 B (입력은 칸 안에서 일정). 입력 순서: 공기쪽, 바닥쪽."""
    a1, a2, a3 = a
    Z = np.zeros((4, 4))
    Z[:2, :2] = [[-(a1 + a2), a1], [a3, -a3]]
    Z[:2, 2:] = np.eye(2)
    X, E = np.eye(4), np.eye(4)
    for k in range(1, 12):
        X = X @ (Z * dt) / k
        E = E + X
    return E[:2, :2], E[:2, 2:]


def observe(r: np.ndarray):
    """5분 평균 읽음값 → (중심, 반폭, 시그마). 반폭 0이면 정밀 관측."""
    lo = np.floor(r + 1e-9)
    f = r - lo
    edge = (f > 0.02) & (f < 0.98)
    c = np.where(edge, lo + 0.5, np.round(r))
    return c, np.where(edge, 0.0, 0.5), np.full(r.shape, 0.15)


class Params:
    def __init__(self, a, lin, ac_off=0.0, heated_h=0.0, days=0.0):
        self.a = np.asarray(a, float)
        self.q, self.s1, self.s2, self.g = (float(x) for x in lin)
        self.ac_off, self.heated_h, self.days = float(ac_off), float(heated_h), float(days)
        self.M, self.B = step_matrix(self.a)

    @classmethod
    def prior(cls):
        return cls(np.exp(A_MU), L_MU)

    def to_dict(self):
        return {"a": [round(float(x), 6) for x in self.a], "lin": [self.q, self.s1, self.s2, self.g],
                "ac_off": self.ac_off, "heated_h": self.heated_h, "days": self.days}

    @classmethod
    def from_dict(cls, d):
        return cls(d["a"], d["lin"], d.get("ac_off", 0), d.get("heated_h", 0), d.get("days", 0))

    def drive(self, to, sun, d=0.0):
        """난방을 뺀 공기쪽 입력."""
        return self.a[1] * to + self.s1 * sun[:, 0] + self.s2 * sun[:, 1] + self.g + d

    def run(self, x0, u, to, sun, d=0.0) -> np.ndarray:
        """(n+1,2): 각 칸 시작의 [공기, 바닥]. 마지막은 끝 상태."""
        n = len(u)
        w = self.B @ np.stack([self.drive(to, sun, d), self.q * np.asarray(u, float)])
        out = np.empty((n + 1, 2))
        x = np.asarray(x0, float)
        out[0] = x
        m00, m01, m10, m11 = self.M.ravel()
        p, f = x
        w0, w1 = w
        for i in range(n):
            p, f = m00 * p + m01 * f + w0[i], m10 * p + m11 * f + w1[i]
            out[i + 1] = p, f
        return out

    def impulse(self, n: int, k: int) -> np.ndarray:
        """k칸 동안 켰을 때 공기 온도가 오르는 모양 (n칸)."""
        u = np.zeros(n)
        u[:k] = 1
        z = np.zeros((n, 2))
        q = Params(self.a, [self.q, 0, 0, 0])
        return q.run([0, 0], u, np.zeros(n), z)[1:, 0]


def _design(a, U, TO, SUN):
    """창(window)별 응답. 반환 (창, 칸, 7): A0, F0, To몫, q, s1, s2, g — 칸 중앙이 아니라 칸 끝 기준."""
    M, B = step_matrix(a)
    D, N = U.shape
    X = np.zeros((D, 2, 7))
    X[:, 0, 0] = 1
    X[:, 1, 1] = 1
    air = np.zeros((D, N, 7))
    air[:, :, 2] = a[1] * TO
    air[:, :, 4:6] = SUN
    air[:, :, 6] = 1
    flo = np.zeros((D, N, 7))
    flo[:, :, 3] = U
    w = np.einsum("s,dnc->dnsc", B[:, 0], air) + np.einsum("s,dnc->dnsc", B[:, 1], flo)
    out = np.empty((D, N, 7))
    for i in range(N):
        prev = X[:, 0]
        X = np.matmul(M, X) + w[:, i]
        out[:, i] = (prev + X[:, 0]) / 2     # 5분 평균 읽음값과 맞추기 위해 칸 평균
    return out


def _solve(Phi, obs, ac, lmu, lsd, iters=6):
    """a가 정해졌을 때 나머지를 푼다. 창마다 A0,F0 / 공통 q,s1,s2,g,(에어컨 차이)."""
    D, N, _ = Phi.shape
    c, hw, sg = obs
    ok = np.isfinite(c)
    G = Phi[:, :, 3:7]
    yb = Phi[:, :, 2]
    use_ac = ac is not None and np.isfinite(ac[0]).sum() > 50
    ng = 5 if use_ac else 4
    nu = ng + 2 * D
    mid = np.where(ok, c, np.nan)
    a0 = np.array([np.nanmean(m[:12]) if np.isfinite(m[:12]).any() else (np.nanmean(m) if np.isfinite(m).any() else 22.0) for m in mid])
    mu = np.concatenate([lmu, [0.0] if use_ac else [], np.stack([a0, a0 + 1.5], 1).ravel()])
    sd = np.concatenate([lsd, [2.0] if use_ac else [], np.tile([1.0, 2.5], D)])
    x = mu.copy()
    sets = [(c, hw, sg, ok, False)]
    if use_ac:
        sets.append((ac[0], ac[1], ac[2], np.isfinite(ac[0]), True))
    cost = 0.0
    for it in range(iters):
        H = np.diag(1 / sd ** 2)
        b = mu / sd ** 2
        cost = float(np.sum(((x - mu) / sd) ** 2))
        gl, ini = x[:ng], x[ng:].reshape(D, 2)
        base = yb + np.einsum("dnk,k->dn", G, gl[:4]) + Phi[:, :, 0] * ini[:, :1] + Phi[:, :, 1] * ini[:, 1:]
        for cc, hh, ss, oo, isac in sets:
            pred = base + (gl[4] if isac else 0)
            e = pred - cc
            over = np.abs(e) - hh
            # 범위 안이면 가운데로 아주 약하게, 벗어나면 경계로 강하게
            if it == 0:
                tgt, w = cc, np.where(hh > 0, 1 / 0.35 ** 2, 1 / ss ** 2)
            else:
                tgt = np.where(over > 0, cc + np.sign(e) * hh, cc)
                z = np.where(over > 0, over, 0) / ss
                w = np.where((over > 0) | (hh == 0), 1 / ss ** 2 / (1 + z / 2), 1 / 1.5 ** 2)
            if isac:
                w = w * 0.35
            w = np.where(oo, w, 0) * EFF
            y = np.where(oo, tgt, 0) - yb
            cost += float(np.sum(w * np.where(oo, pred - tgt, 0) ** 2))
            J = np.concatenate([G, np.full((D, N, 1), 1.0 if isac else 0.0)], 2)[:, :, :ng] if use_ac else G
            WJ = J * w[:, :, None]
            H[:ng, :ng] += np.einsum("dni,dnj->ij", WJ, J)
            b[:ng] += np.einsum("dni,dn->i", WJ, y)
            P = Phi[:, :, :2]
            WP = P * w[:, :, None]
            pp = np.einsum("dni,dnj->dij", WP, P)
            gp = np.einsum("dni,dnj->dij", WJ, P)
            py = np.einsum("dni,dn->di", WP, y)
            for k in range(D):
                s = ng + 2 * k
                H[s:s + 2, s:s + 2] += pp[k]
                H[:ng, s:s + 2] += gp[k]
                H[s:s + 2, :ng] += gp[k].T
                b[s:s + 2] += py[k]
        xn = np.linalg.solve(H, b)
        xn[:3] = np.maximum(xn[:3], [0.2, 0, 0])
        if it and np.max(np.abs(xn - x)) < 1e-3:
            x = xn
            break
        x = xn
    return x, cost, use_ac


def nelder_mead(f, x0, step=0.35, it=90):
    n = len(x0)
    S = [np.array(x0, float)] + [np.array(x0, float) + step * np.eye(n)[i] for i in range(n)]
    v = [f(s) for s in S]
    for _ in range(it):
        o = np.argsort(v)
        S, v = [S[i] for i in o], [v[i] for i in o]
        if v[-1] - v[0] < 1e-2:
            break
        m = np.mean(S[:-1], 0)
        r = m + (m - S[-1])
        fr = f(r)
        if fr < v[0]:
            e = m + 2 * (m - S[-1])
            fe = f(e)
            S[-1], v[-1] = (e, fe) if fe < fr else (r, fr)
        elif fr < v[-2]:
            S[-1], v[-1] = r, fr
        else:
            k = m + 0.5 * (S[-1] - m)
            fk = f(k)
            if fk < v[-1]:
                S[-1], v[-1] = k, fk
            else:
                S = [S[0]] + [S[0] + 0.5 * (s - S[0]) for s in S[1:]]
                v = [v[0]] + [f(s) for s in S[1:]]
    i = int(np.argmin(v))
    return S[i], v[i]


def windows(n: int, size: int = DAY):
    """뒤에서부터 하루씩 자른다 (최근 자료가 빠지지 않게)."""
    k = n // size
    return [(n - (i + 1) * size, n - i * size) for i in range(k)][::-1]


def fit(r, u, to, sun, ac=None, start: Params | None = None, prior: Params | None = None, max_days=45, size=DAY) -> Params | None:
    """기록으로 방의 성질을 배운다. prior는 난방 기록이 없는 방에 다른 방의 값을 빌려줄 때 쓴다."""
    W = [w for w in windows(len(r), size) if np.isfinite(r[w[0]:w[1]]).mean() > 0.6][-max_days * DAY // size:]
    if len(W) * size < 2 * DAY:
        return None
    cut = lambda x: np.stack([x[a:b] for a, b in W])  # noqa: E731
    U, TO, SUN = np.nan_to_num(cut(u)), cut(to), cut(sun)
    obs = observe(cut(r))
    A = None if ac is None else observe(cut(ac))
    amu = A_MU if prior is None else np.log(prior.a)
    lmu = L_MU if prior is None else np.array([prior.q, L_MU[1], L_MU[2], L_MU[3]])
    asd = A_SD if prior is None else A_SD * 0.5

    def f(la):
        if np.any(np.abs(la - A_MU) > 3.5 * A_SD):
            return 1e9
        _, c, _ = _solve(_design(np.exp(la), U, TO, SUN), obs, A, lmu, L_SD, 4)
        return c + float(np.sum(((la - amu) / asd) ** 2))

    best = None
    starts = [np.log(start.a)] if start else [amu, amu + [0.5, 0.4, -0.3], amu + [-0.5, -0.4, 0.3]]
    for s in starts:
        x, c = nelder_mead(f, s)
        if best is None or c < best[1]:
            best = (x, c)
    a = np.exp(best[0])
    x, _, has = _solve(_design(a, U, TO, SUN), obs, A, lmu, L_SD, 8)
    return Params(a, x[:4], x[4] if has else 0.0, float(U.sum() * DT), len(W) * size / DAY)


def estimate(p: Params, r, u, to, sun, ac=None):
    """최근 기록(보통 하루)으로 지금의 [공기, 바닥]과 오늘만의 치우침 d를 구한다."""
    n = len(r)
    if np.isfinite(r).sum() < 6:
        return None
    Phi = _design(p.a, np.nan_to_num(u)[None], to[None], sun[None])
    fixed = Phi[0, :, 2] + Phi[0, :, 3:7] @ np.array([p.q, p.s1, p.s2, p.g])
    c, hw, sg = observe(r)
    J = np.stack([Phi[0, :, 0], Phi[0, :, 1], Phi[0, :, 6]], 1)   # A0, F0, d
    first = c[np.isfinite(c)][0]
    mu, sd = np.array([first, first + 1.5, 0.0]), np.array([1.0, 2.5, 0.08])
    x = mu.copy()
    # 오래된 관측은 조금 덜 믿는다
    age = np.exp(-(n - 1 - np.arange(n)) * DT / 14)
    S = [(c, hw, 1.0)]
    if ac is not None and np.isfinite(ac).sum() > 6:
        q = observe(ac)
        S.append((q[0] - p.ac_off, q[1], 0.35))
    for it in range(8):
        H, b = np.diag(1 / sd ** 2), mu / sd ** 2
        for cc, hh, k in S:
            oo = np.isfinite(cc)
            pred = fixed + J @ x
            e = np.where(oo, pred - cc, 0)
            over = np.abs(e) - hh
            if it == 0:
                tgt, w = cc, np.where(hh > 0, 1 / 0.35 ** 2, 1 / 0.15 ** 2)
            else:
                tgt = np.where(over > 0, cc + np.sign(e) * hh, cc)
                w = np.where((over > 0) | (hh == 0), 1 / 0.15 ** 2, 1 / 1.5 ** 2)
            w = np.where(oo, w, 0) * EFF * k * age
            y = np.where(oo, tgt, 0) - fixed
            H = H + (J * w[:, None]).T @ J
            b = b + J.T @ (w * y)
        x = np.linalg.solve(H, b)
    path = p.run(x[:2], np.nan_to_num(u), to, sun, x[2])
    return path[-1], float(x[2]), path[1:, 0]
