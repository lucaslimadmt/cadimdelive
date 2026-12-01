"""Detecção de uma câmera estável nos cantos e nas laterais."""

import math
import os
from collections import defaultdict
from collections.abc import Iterator
from hashlib import sha256
from pathlib import Path
from statistics import median
from typing import Annotated, Any
from urllib.request import urlopen

from filelock import FileLock
from loguru import logger
from pydantic import BaseModel, Field

from src.editor.peakcut import stable_overlays
from src.utils.paths import ROOT

MODEL_NAME = "blaze_face_short_range.tflite"
MODEL_URL = (
    "https://storage.googleapis.com/mediapipe-models/face_detector/"
    f"blaze_face_short_range/float16/1/{MODEL_NAME}"
)
MODEL_LIMIT = 2 * 1024 * 1024
MODEL_SHA256 = "b4578f35940bf5a1a655214a1cce5cab13eba73c1297cd78e1a04c2380b0152f"
Corner = tuple[bool, int]
FaceSample = tuple[float, float, float, float]


class FacecamBox(BaseModel):
    x: Annotated[float, Field(ge=0, lt=1)]
    y: Annotated[float, Field(ge=0, lt=1)]
    width: Annotated[float, Field(gt=0, le=1)]
    height: Annotated[float, Field(gt=0, le=1)]


def _overlap(a: FacecamBox, b: FacecamBox) -> float:
    width = max(0, min(a.x + a.width, b.x + b.width) - max(a.x, b.x))
    height = max(0, min(a.y + a.height, b.y + b.height) - max(a.y, b.y))
    shared = width * height
    return shared / (a.width * a.height + b.width * b.height - shared)


def _cached_model(path: Path) -> bytes | None:
    if path.is_file() and path.stat().st_size <= MODEL_LIMIT:
        data = path.read_bytes()
        if sha256(data).hexdigest() == MODEL_SHA256:
            return data
    return None


def _model_bytes(*, offline: bool = False) -> bytes | None:
    path = ROOT / "data" / "models" / MODEL_NAME
    if offline:
        return _cached_model(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(path.with_suffix(".lock")), timeout=18):
        if cached := _cached_model(path):
            return cached
        with urlopen(MODEL_URL, timeout=12) as response:
            data = response.read(MODEL_LIMIT + 1)
        if len(data) > MODEL_LIMIT or sha256(data).hexdigest() != MODEL_SHA256:
            raise ValueError("Modelo BlazeFace inválido.")
        path.write_bytes(data)
        return data


def _consistent_box(
    samples: dict[Corner, list[FaceSample]], frame_count: int,
) -> FacecamBox | None:
    minimum = max(3, math.ceil(frame_count * 0.55))
    for boxes in sorted(samples.values(), key=len, reverse=True):
        if len(boxes) < minimum:
            continue
        cx, cy, width, height = (median(values) for values in zip(*boxes, strict=True))
        agreed = [box for box in boxes if abs(box[0] - cx) <= 0.07 and abs(box[1] - cy) <= 0.09]
        if len(agreed) < minimum:
            continue
        width, height = min(0.38, max(0.14, width * 2.7)), min(0.47, max(0.17, height * 2.4))
        x = min(1 - width, max(0, cx - width * 0.5))
        y = min(1 - height, max(0, cy - height * 0.43))
        return FacecamBox(x=x, y=y, width=width, height=height)
    return None


def _overlay_region(frames: list[Any], estimate: FacecamBox) -> FacecamBox | None:
    """Exige uma junção retangular recorrente perto do rosto, inclusive nas laterais."""
    import numpy as np

    height, width = frames[0].shape
    x0, x1 = round(estimate.x * width), round((estimate.x + estimate.width) * width)
    y0, y1 = round(estimate.y * height), round((estimate.y + estimate.height) * height)
    span_x, span_y = x1 - x0, y1 - y0
    # Votos por linha de borda. Uma quina precisa aparecer nos dois eixos em
    # vários frames; reconhecer um rosto estável por si só não confirma overlay.
    votes = np.mean(np.stack(frames), axis=0)
    xs = votes[y0 + span_y // 4:y1 - span_y // 4].mean(axis=0)
    ys = votes[:, x0 + span_x // 4:x1 - span_x // 4].mean(axis=1)

    def edge(scores: Any, expected: int, margin: int) -> int | None:
        low, high = max(2, expected - margin), min(len(scores) - 2, expected + margin + 1)
        if high <= low:
            return None
        position = low + int(scores[low:high].argmax())
        return position if scores[position] >= 0.43 else None

    left, right = edge(xs, x0, span_x // 3), edge(xs, x1, span_x // 3)
    top, bottom = edge(ys, y0, span_y // 3), edge(ys, y1, span_y // 3)
    if (left is None and right is None) or (top is None and bottom is None):
        return None
    left = left if left is not None else x0
    right = right if right is not None else x1
    top = top if top is not None else y0
    bottom = bottom if bottom is not None else y1
    if right - left < span_x * 0.55 or bottom - top < span_y * 0.55:
        return None
    return FacecamBox(x=left / width, y=top / height, width=(right - left) / width, height=(bottom - top) / height)


def sample_positions(duration: float, start: float = 0) -> list[float]:
    return [start + duration * (0.1 + index * 0.8 / 11) for index in range(12)]


class FacecamDetector:
    def __init__(self, *, offline: bool = False) -> None:
        self.offline = offline
        self._detector: Any = None
        self._haar: Any = None
        self._unavailable = False

    def detect(self, media: Path, start: float, end: float, *, eco_mode: bool,
               hint: FacecamBox | None = None) -> FacecamBox | None:
        if self._unavailable:
            return None
        try:
            return self._sample(media, start, end, eco_mode=eco_mode, hint=hint)
        except Exception as error:
            if self._detector is None:
                self._unavailable = True
            logger.warning("Facecam | usando a cena inteira ({})", type(error).__name__)
            return None

    def _sample(self, media: Path, start: float, end: float, *, eco_mode: bool,
                hint: FacecamBox | None = None) -> FacecamBox | None:
        import cv2

        capture = cv2.VideoCapture(os.fspath(media))
        def frames():
            for at in sample_positions(end - start, start):
                if capture.set(cv2.CAP_PROP_POS_MSEC, at * 1000):
                    success, frame = capture.read()
                    if success:
                        yield frame

        try:
            return self._scan(frames(), eco_mode=eco_mode, hint=hint)
        finally:
            capture.release()

    def detect_frames(self, paths: list[Path], *, eco_mode: bool) -> FacecamBox | None:
        if self._unavailable:
            return None
        import cv2

        return self._scan((frame for path in paths if (frame := cv2.imread(os.fspath(path))) is not None),
                          eco_mode=eco_mode)

    def _scan(self, frames: Iterator[Any], *, eco_mode: bool, hint: FacecamBox | None = None) -> FacecamBox | None:
        import cv2

        if self._detector is None and self._haar is None:
            model = _model_bytes(offline=self.offline)
            if model is not None:
                try:
                    import mediapipe as mp

                    options = mp.tasks.vision.FaceDetectorOptions(
                        base_options=mp.tasks.BaseOptions(model_asset_buffer=model),
                        min_detection_confidence=0.65,
                    )
                    self._detector = mp.tasks.vision.FaceDetector.create_from_options(options)
                except Exception:
                    if not self.offline:
                        raise
            if self._detector is None:
                self._haar = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
        samples: dict[Corner, list[FaceSample]] = defaultdict(list)
        edges = []
        thumbnails = []
        gray_frames = []
        hint_hits = 0
        for frame in frames:
            height, width = frame.shape[:2]
            if hint:
                crop = frame[round(hint.y * height):round((hint.y + hint.height) * height),
                             round(hint.x * width):round((hint.x + hint.width) * width)]
                if crop.size and any(True for _ in self._faces(crop)):
                    hint_hits += 1
            ratio = min(1, (576 if eco_mode else 768) / max(width, height))
            if ratio < 1:
                frame = cv2.resize(frame, (max(1, round(width * ratio)), max(1, round(height * ratio))))
            height, width = frame.shape[:2]
            gray = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (384, 216))
            if width / height >= 1.45:
                thumbnails.append(frame)
                gray_frames.append(cv2.resize(gray, (320, 180)))
            border = cv2.Canny(gray, 65, 140)
            edges.append(cv2.dilate(border, None).astype(bool))
            strip = round(width * 0.45)
            for left, x in ((True, 0), (False, width - strip)):
                seen = set()
                for y in (0, round(height * .28), round(height * .56)):
                    for fx, fy, fw, fh in self._faces(frame[y:y+round(height * .44), x:x+strip]):
                        bw, bh = fw / width, fh / height
                        cx, cy = (x + fx) / width + bw / 2, (y + fy) / height + bh / 2
                        if 0 < bw <= .16 and 0 < bh <= .28 and 0 <= cx <= 1 and 0 <= cy <= 1:
                            bucket = (left, min(2, int(cy * 3)))
                            if bucket not in seen:
                                samples[bucket].append((cx, cy, bw, bh))
                                seen.add(bucket)
        if hint and hint_hits >= max(4, math.ceil(len(edges) * .55)):
            return hint
        estimate = _consistent_box(samples, len(edges))
        checked: list[FacecamBox] = []
        for x, y, width, height in stable_overlays(gray_frames):
            box = FacecamBox(x=x, y=y, width=width, height=height)
            # O contorno de um minimapa ou HUD também pode ficar parado.
            # Confirma a moldura com a região aprendida ou com rosto em mais de uma amostra.
            if hint and _overlap(box, hint) >= .74:
                logger.debug("Facecam | moldura PeakCut coincide com a região salva")
                return box
            if len(checked) >= 4 or any(_overlap(box, previous) >= .82 for previous in checked):
                continue
            checked.append(box)
            hits = 0
            for frame in thumbnails:
                h, w = frame.shape[:2]
                crop = frame[round(y*h):round((y+height)*h), round(x*w):round((x+width)*w)]
                if any(0 < fw <= .16*w and 0 < fh <= .28*h for _, _, fw, fh in self._faces(crop)):
                    hits += 1
                    if hits >= 2:
                        logger.debug("Facecam | moldura PeakCut confirmada em duas amostras")
                        return box
        return _overlay_region(edges, estimate) if estimate is not None and len(edges) >= 7 else None

    def _faces(self, frame: Any) -> Iterator[tuple[int, int, int, int]]:
        import cv2

        if self._haar is not None:
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            boxes = self._haar.detectMultiScale(gray, scaleFactor=1.12, minNeighbors=6, minSize=(22, 22))
            yield from sorted(boxes, key=lambda box: box[2] * box[3], reverse=True)
        else:
            import mediapipe as mp

            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            result = self._detector.detect(mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb))
            for detection in sorted(result.detections, key=lambda item: item.categories[0].score, reverse=True):
                box = detection.bounding_box
                yield box.origin_x, box.origin_y, box.width, box.height

    def close(self) -> None:
        if self._detector is not None:
            self._detector.close()
            self._detector = None
