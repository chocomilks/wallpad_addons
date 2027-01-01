"""5분 칸 기록. HA의 기록은 열흘쯤이면 지워지므로 필요한 숫자만 따로 오래 보관한다."""
from __future__ import annotations

import json
import os

import numpy as np

STEP = 300
KEEP = 400 * 288


def bin_mean(events, t0: int, n: int) -> np.ndarray:
    """계단식으로 변하는 값 [(시각, 값|nan)]의 5분 시간평균. 값이 없던 시간이 절반을 넘으면 nan."""
    out = np.full(n, np.nan)
    if not events:
        return out
    t = np.array([e[0] for e in events], float)
    v = np.array([e[1] for e in events], float)
    edges = t0 + STEP * np.arange(n + 1)
    cuts = np.union1d(edges, t[(t > t0) & (t < edges[-1])])
    k = np.searchsorted(t, cuts[:-1], "right") - 1
    val = np.where(k >= 0, v[np.maximum(k, 0)], np.nan)
    d = np.diff(cuts)
    b = ((cuts[:-1] - t0) // STEP).astype(int)
    ok = np.isfinite(val)
    w = np.bincount(b[ok], d[ok], n)
    s = np.bincount(b[ok], d[ok] * val[ok], n)
    good = w >= STEP / 2
    out[good] = s[good] / w[good]
    return out


class Bins:
    """열 이름 → 길이가 같은 배열. ts[i] = t0 + 300*i"""

    def __init__(self, path: str):
        self.path = path
        self.t0: int | None = None
        self.n = 0
        self.c: dict[str, np.ndarray] = {}
        try:
            with np.load(path) as z:
                self.t0 = int(z["t0"])
                self.c = {k[2:]: z[k].astype(float) for k in z.files if k.startswith("c_")}
                self.n = int(z["n"])
                if any(len(a) != self.n for a in self.c.values()):
                    raise ValueError("길이 불일치")
        except FileNotFoundError:
            pass
        except Exception:  # noqa: BLE001 - 깨진 파일은 옆에 두고 새로 시작
            os.replace(path, path + ".broken")
            self.t0, self.n, self.c = None, 0, {}

    @property
    def end(self) -> int | None:
        return None if self.t0 is None else self.t0 + STEP * self.n

    def ts(self) -> np.ndarray:
        return self.t0 + STEP * np.arange(self.n)

    def idx(self, t: float) -> int:
        return int((t - self.t0) // STEP)

    def get(self, k: str) -> np.ndarray:
        if k not in self.c:
            self.c[k] = np.full(self.n, np.nan)
        return self.c[k]

    def append(self, t0: int, n: int, cols: dict[str, np.ndarray]):
        if self.t0 is None:
            self.t0 = t0
        gap = (t0 - self.end) // STEP
        assert gap >= 0
        for k in set(self.c) | set(cols):
            old = self.get(k)
            self.c[k] = np.concatenate([old, np.full(gap, np.nan), cols.get(k, np.full(n, np.nan))])
        self.n += gap + n
        if self.n > KEEP:
            cut = (self.n - KEEP) // 288 * 288
            self.c = {k: a[cut:] for k, a in self.c.items()}
            self.t0 += cut * STEP
            self.n -= cut

    def save(self):
        if self.t0 is None:
            return
        tmp = self.path + ".tmp.npz"
        np.savez_compressed(tmp, t0=self.t0, n=self.n, **{"c_" + k: a.astype(np.float32) for k, a in self.c.items()})
        os.replace(tmp, self.path)


def load_json(path: str, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path: str, data):
    with open(path + ".tmp", "w") as f:
        json.dump(data, f, ensure_ascii=False, default=lambda o: o.item())
    os.replace(path + ".tmp", path)
