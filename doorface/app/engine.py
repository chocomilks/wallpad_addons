"""얼굴 검출(SCRFD) + 정렬 + 임베딩(ArcFace) — insightface 패키지 없이 onnxruntime만 사용."""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass

import cv2
import numpy as np
import onnxruntime as ort

ort.disable_telemetry_events()     # onnxruntime 사용 통계를 밖으로 보내지 않음

# ArcFace 표준 5점 정렬 좌표 (112x112)
ARCFACE_DST = np.array(
    [[38.2946, 51.6963], [73.5318, 51.5014], [56.0252, 71.7366],
     [41.5493, 92.3655], [70.7299, 92.2041]], dtype=np.float32)


@dataclass
class Face:
    bbox: np.ndarray        # x1,y1,x2,y2
    kps: np.ndarray         # 5x2 (왼눈, 오른눈, 코, 입왼, 입오)
    det_score: float
    embedding: np.ndarray | None = None
    aligned: np.ndarray | None = None   # 112x112 BGR
    quality: dict | None = None

    @property
    def size(self) -> int:
        return int(min(self.bbox[2] - self.bbox[0], self.bbox[3] - self.bbox[1]))


def _session(path: str, threads: int = 0) -> ort.InferenceSession:
    so = ort.SessionOptions()
    so.intra_op_num_threads = threads or max(1, os.cpu_count() or 2)
    so.log_severity_level = 3
    if threads:     # 가끔만 쓰는 관찰용 모델: 다 쓴 메모리를 붙잡고 있지 않게
        so.enable_cpu_mem_arena = False
    return ort.InferenceSession(path, so, providers=["CPUExecutionProvider"])


class SCRFD:
    def __init__(self, path: str, input_size=(640, 640)):
        self.sess = _session(path)
        self.input_name = self.sess.get_inputs()[0].name
        self.input_size = input_size
        outs = self.sess.get_outputs()
        n = len(outs)
        # det_10g / det_500m: 9 outputs (score,bbox,kps × 3 strides)
        if n == 9:
            self.fmc, self.strides, self.use_kps = 3, [8, 16, 32], True
        elif n == 6:
            self.fmc, self.strides, self.use_kps = 3, [8, 16, 32], False
        else:
            raise RuntimeError(f"지원하지 않는 SCRFD 출력 수: {n}")
        self.num_anchors = 2
        self._centers: dict = {}

    def _anchor_centers(self, h, w, stride):
        key = (h, w, stride)
        if key not in self._centers:
            c = np.stack(np.mgrid[:h, :w][::-1], axis=-1).astype(np.float32)
            c = (c * stride).reshape(-1, 2)
            c = np.stack([c] * self.num_anchors, axis=1).reshape(-1, 2)
            self._centers[key] = c
        return self._centers[key]

    def detect(self, img: np.ndarray, thresh=0.5, max_num=0) -> list[Face]:
        ih, iw = img.shape[:2]
        W, H = self.input_size
        ratio = min(W / iw, H / ih)
        nw, nh = int(iw * ratio), int(ih * ratio)
        det_img = np.zeros((H, W, 3), dtype=np.uint8)
        det_img[:nh, :nw] = cv2.resize(img, (nw, nh))
        blob = cv2.dnn.blobFromImage(det_img, 1.0 / 128, (W, H), (127.5, 127.5, 127.5), swapRB=True)
        outs = self.sess.run(None, {self.input_name: blob})
        scores_l, boxes_l, kps_l = [], [], []
        for i, s in enumerate(self.strides):
            scores = outs[i].reshape(-1)
            bbox = outs[i + self.fmc].reshape(-1, 4) * s
            centers = self._anchor_centers(H // s, W // s, s)
            keep = np.where(scores >= thresh)[0]
            if not len(keep):
                continue
            c = centers[keep]
            b = bbox[keep]
            boxes = np.stack([c[:, 0] - b[:, 0], c[:, 1] - b[:, 1], c[:, 0] + b[:, 2], c[:, 1] + b[:, 3]], axis=-1)
            scores_l.append(scores[keep])
            boxes_l.append(boxes)
            if self.use_kps:
                k = outs[i + self.fmc * 2].reshape(-1, 10)[keep] * s
                k = k.reshape(-1, 5, 2) + c[:, None, :]
                kps_l.append(k)
        if not scores_l:
            return []
        scores = np.concatenate(scores_l)
        boxes = np.concatenate(boxes_l) / ratio
        kpss = np.concatenate(kps_l) / ratio if kps_l else None
        idx = cv2.dnn.NMSBoxes(
            [[float(x1), float(y1), float(x2 - x1), float(y2 - y1)] for x1, y1, x2, y2 in boxes],
            scores.tolist(), thresh, 0.4)
        idx = np.array(idx).reshape(-1)
        faces = [Face(boxes[j], kpss[j] if kpss is not None else None, float(scores[j])) for j in idx]
        faces.sort(key=lambda f: (f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1]), reverse=True)
        return faces[:max_num] if max_num else faces


class ArcFace:
    def __init__(self, path: str, threads: int = 0):
        self.sess = _session(path, threads)
        self.input_name = self.sess.get_inputs()[0].name

    def embed(self, aligned_bgr: list[np.ndarray]) -> np.ndarray:
        blob = cv2.dnn.blobFromImages(aligned_bgr, 1.0 / 127.5, (112, 112), (127.5, 127.5, 127.5), swapRB=True)
        e = self.sess.run(None, {self.input_name: blob})[0]
        return e / np.linalg.norm(e, axis=1, keepdims=True)


def align(img: np.ndarray, kps: np.ndarray) -> np.ndarray:
    M, _ = cv2.estimateAffinePartial2D(kps.astype(np.float32), ARCFACE_DST, method=cv2.LMEDS)
    return cv2.warpAffine(img, M, (112, 112), borderValue=0.0)


def deinterlace(img: np.ndarray) -> np.ndarray:
    """아날로그(인터레이스) 영상의 줄무늬 제거: 한쪽 필드(짝수 줄)만 써서 세로로 늘림. 좌표는 그대로."""
    h, w = img.shape[:2]
    return cv2.resize(img[::2], (w, h), interpolation=cv2.INTER_LINEAR)


def clahe(bgr: np.ndarray) -> np.ndarray:
    """밝기(L) 채널만 국소 대비 보정."""
    lab = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB)
    l, a, b = cv2.split(lab)
    l = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(4, 4)).apply(l)
    return cv2.cvtColor(cv2.merge((l, a, b)), cv2.COLOR_LAB2BGR)


def dark_boost(bgr: np.ndarray) -> np.ndarray:
    """역광으로 어두운 얼굴 다시 찾기용: 밝기(L) 채널에 강한 국소 대비 보정 (기존 clahe보다 강함).
    12/6 역광 사진(창문이 머리 뒤): 원본 검출 0.27(엉뚱한 위치) → 이 보정 0.53(얼굴 위치)."""
    lab = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB)
    l, a, b = cv2.split(lab)
    l = cv2.createCLAHE(clipLimit=4.0, tileGridSize=(8, 8)).apply(l)
    return cv2.cvtColor(cv2.merge((l, a, b)), cv2.COLOR_LAB2BGR)


def light_stats(img: np.ndarray, faces: list) -> dict:
    """조명 기록: 화면 평균 밝기, 하얗게 날아간 비율(%), 가장 큰 얼굴 영역 평균 밝기 (0~255)."""
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    small = g[::4, ::4]
    out = {"frame": int(small.mean()), "blown": round(float((small >= 225).mean()) * 100, 1)}
    if faces:
        x1, y1, x2, y2 = [int(v) for v in faces[0].bbox]
        h, w = g.shape
        roi = g[max(0, y1):min(h, y2), max(0, x1):min(w, x2)]
        if roi.size:
            out["face"] = int(roi.mean())
    return out


def quality(img: np.ndarray, f: Face) -> dict:
    """정면도·선명도·크기. yaw/pitch는 5점 기반 근사값(0=정면, 1≈심한 측면)."""
    le, re, nose, ml, mr = f.kps
    eye_mid = (le + re) / 2
    eye_dist = max(np.linalg.norm(re - le), 1e-3)
    # 코가 두 눈 중앙에서 좌우로 얼마나 벗어났나 → yaw
    yaw = float(abs(np.dot(nose - eye_mid, (re - le) / eye_dist)) / eye_dist)
    mouth_mid = (ml + mr) / 2
    em = max(np.linalg.norm(mouth_mid - eye_mid), 1e-3)
    # 코가 눈-입 사이 어디쯤인가 (정면이면 ~0.5 부근) → pitch 근사
    t = float(np.dot(nose - eye_mid, mouth_mid - eye_mid) / em ** 2)
    pitch = abs(t - 0.55)
    gray = cv2.cvtColor(f.aligned, cv2.COLOR_BGR2GRAY) if f.aligned is not None else None
    sharp = float(cv2.Laplacian(gray, cv2.CV_64F).var()) if gray is not None else 0.0
    return {"size": f.size, "det": round(f.det_score, 3), "yaw": round(yaw, 3),
            "pitch": round(pitch, 3), "sharp": round(sharp, 1)}


class Engine:
    def __init__(self, model_dir: str, det_name="det_10g.onnx", rec_name="w600k_r50.onnx"):
        self.det = SCRFD(os.path.join(model_dir, det_name))
        self.rec = ArcFace(os.path.join(model_dir, rec_name))
        self.lock = threading.Lock()
        self.bench = {}

    def warmup(self):
        """첫 추론 지연을 미리 소모하고 장당 소요시간을 측정."""
        import time
        img = np.full((480, 720, 3), 128, np.uint8)
        face = np.full((112, 112, 3), 128, np.uint8)
        for _ in range(2):
            for sz in (320, 640):
                self.det.input_size = (sz, sz)
                t = time.time()
                self.det.detect(img)
                self.bench[f"det{sz}"] = int((time.time() - t) * 1000)
            t = time.time()
            self.rec.embed([face])
            self.bench["rec"] = int((time.time() - t) * 1000)
        self.bench["threads"] = os.cpu_count()
        return self.bench

    def embed_crops(self, crops: list[np.ndarray]) -> np.ndarray:
        with self.lock:
            return self.rec.embed(crops)

    def reembed(self, img: np.ndarray, faces: list[Face]) -> list[Face]:
        """다른 사진(보정본)에서 찾은 얼굴 위치로 원본 사진에서 다시 정렬·임베딩·품질 계산 (등록 촬영용)."""
        with self.lock:
            for f in faces:
                f.aligned = align(img, f.kps)
            embs = self.rec.embed([f.aligned for f in faces])
            for f, e in zip(faces, embs):
                f.embedding = e.astype(np.float32)
                f.quality = quality(img, f)
            return faces

    def analyze(self, img: np.ndarray, det_size=320, det_thresh=0.5, max_faces=1) -> list[Face]:
        with self.lock:
            self.det.input_size = (int(det_size), int(det_size))
            faces = self.det.detect(img, det_thresh, max_faces)
            if not faces:
                return []
            for f in faces:
                f.aligned = align(img, f.kps)
            embs = self.rec.embed([f.aligned for f in faces])
            for f, e in zip(faces, embs):
                f.embedding = e.astype(np.float32)
                f.quality = quality(img, f)
            return faces
