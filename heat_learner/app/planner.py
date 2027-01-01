"""앞으로 하루를 내다보고, 온도 하한을 지키면서 켜는 시간을 가장 적게 쓰는 계획을 짠다.

열은 늦게 넣을수록 덜 새므로, 모자라는 첫 시점을 가장 잘 메우는 칸부터 채우고
마지막에 없어도 되는 칸을 뺀다. 요금이 시간대별로 같아서 '켜는 시간 최소 = 요금 최소'다.
"""
from __future__ import annotations

import numpy as np

from .model import DT, Params

BLOCK = 3            # 15분 = 5분 칸 3개
MAX_RUN = 4          # 이어서 최대 60분 (바닥 과열 방지)
HORIZON = 288        # 24시간


def plan(p: Params, x0, to, sun, low, d=0.0, tol=0.05, before=0) -> np.ndarray:
    """low: 5분 칸별 온도 하한(nan이면 상관없음). before: 지금까지 이어서 켠 15분 칸 수. 반환: 15분 칸별 0/1."""
    n = min(len(low), len(to)) // BLOCK * BLOCK
    nb = n // BLOCK
    free = p.run(x0, np.zeros(n), to[:n], sun[:n], d)[1:, 0]
    h = p.impulse(n, BLOCK)
    R = np.zeros((nb, n))
    for j in range(nb):
        R[j, j * BLOCK:] = h[:n - j * BLOCK]
    T = free.copy()
    need = np.where(np.isfinite(low[:n]), low[:n], -99.0)
    on = np.zeros(nb, bool)
    dead = np.zeros(n, bool)
    eff = R / max(h.max(), 1e-9)

    def run_len(j):
        a = j
        while a > 0 and on[a - 1]:
            a -= 1
        b = j
        while b + 1 < nb and on[b + 1]:
            b += 1
        return b - a + 1 + (before if a == 0 else 0)

    for _ in range(nb):
        bad = np.nonzero((T < need - tol) & ~dead)[0]
        if not len(bad):
            break
        t = bad[0]
        cand = [j for j in range(min(nb, t // BLOCK + 1)) if not on[j] and run_len(j) <= MAX_RUN]
        cand = [j for j in cand if eff[j, t] > 0.1]
        if not cand:
            dead[t] = True           # 지금 켜도 늦은 시점은 넘긴다
            continue
        # 모자란 구간 전체(앞으로 2시간)를 얼마나 메우는지로 고른다
        e = min(n, t + 24)
        lack = np.clip(need[t:e] - T[t:e], 0, None)
        gain = [float(np.minimum(R[j, t:e], lack + 0.05).sum()) + 1e-3 * j / nb for j in cand]
        j = cand[int(np.argmax(gain))]
        on[j] = True
        T = T + R[j]
    lim = need - tol
    short = float(np.clip(lim - T, 0, None).sum()) + 1e-6

    def prune(T):
        for j in np.nonzero(on)[0]:
            T2 = T - R[j]
            if np.clip(lim - T2, 0, None).sum() <= short:
                on[j] = False
                T = T2
        return T

    T = prune(T)
    # 이른 칸부터 가능한 한 뒤로 미룬다: 늦게 데울수록 덜 샌다
    for _ in range(2):
        moved = False
        for j in np.nonzero(on)[0]:
            base = T - R[j]
            on[j] = False
            later = [i for i in range(j + 1, nb) if not on[i] and run_len(i) <= MAX_RUN]
            if later:
                miss = np.clip(lim - (base + R[later]), 0, None).sum(1)
                good = np.nonzero(miss <= short)[0]
                if len(good):
                    i = later[int(good[-1])]
                    on[i] = True
                    T = base + R[i]
                    moved = True
                    continue
            on[j] = True
        T = prune(T)
        if not moved:
            break
    return on


def minutes(on) -> float:
    return float(np.sum(on)) * BLOCK * DT * 60
