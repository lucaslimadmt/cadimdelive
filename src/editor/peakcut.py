"""Técnicas adaptadas de PeakCut (studio/facecam.py e studio/media.py)."""

import numpy as np
from numpy.typing import NDArray

Rectangle = tuple[float, float, float, float]
AUDIO_RATE = 8000
SEARCH_SECONDS = 5


def stable_overlays(frames: list[NDArray[np.uint8]]) -> list[Rectangle]:
    """Encontra molduras em que a imagem se move menos que a cena ao redor."""
    if len(frames) < 7:
        return []
    _, height, width = (video := np.stack(frames).astype(np.float32)).shape
    vertical = np.abs(np.diff(video, axis=2))
    horizontal = np.abs(np.diff(video, axis=1))
    motion = video.std(axis=0)
    scene_motion = float(np.median(motion))
    if scene_motion < 12:
        return []

    def borders(strength: NDArray[np.float32], length: int, limit: int) -> set[int]:
        baseline = float(np.median(strength))
        peaks = [index for index in range(1, length - 2)
                 if strength[index - 1] <= strength[index] > strength[index + 1]
                 and strength[index] > 1.12 * baseline]
        strongest = sorted(peaks, key=lambda index: -strength[index])[:limit]
        return {0, length, *(index + 1 for index in strongest)}

    def spans(edges: list[int], length: int, low: float, high: float) -> list[tuple[int, int]]:
        return [(start, end) for index, start in enumerate(edges) for end in edges[index + 1:]
                if low * length <= end - start <= high * length]

    xs = borders(np.median(vertical.mean(axis=1), axis=0), width, 12)
    for start in (0, height // 4, height // 2):
        band = vertical[:, start:start + height // 2]
        xs.update(borders(np.median(band.mean(axis=1), axis=0), width, 6))
    ys = borders(np.median(horizontal.mean(axis=2), axis=0), height, 12)
    for start in (0, width * 3 // 5):
        band = horizontal[:, :, start:start + width * 2 // 5]
        ys.update(borders(np.median(band.mean(axis=2), axis=0), height, 8))
    candidates = []
    left_half, right_half = width * .42, width * .58
    y_spans = spans(sorted(ys), height, .16, .48)
    for left, right in spans(sorted(xs), width, .14, .38):
        if right > left_half and left < right_half:
            continue
        for top, bottom in y_spans:
            w, h = right - left, bottom - top
            if not .65 <= w / h <= 2.6:
                continue
            inside = motion[top + 2:bottom - 2, left + 2:right - 2]
            stillness = float(np.median(inside)) / scene_motion
            if stillness > .93:
                continue
            sides = [vertical[:, top+2:bottom-2, x-1] for x in (left, right) if 0 < x < width]
            caps = [horizontal[:, y-1, left+2:right-2] for y in (top, bottom) if 0 < y < height]
            strengths = [float(np.percentile(line.mean(axis=1), 25)) for line in sides + caps]
            if min(strengths) < 18 or float(np.median(video[:, top:bottom, left:right])) < 18:
                continue
            score = min(strengths) * (1.15 - stillness) * (w * h / (width * height)) ** .5
            candidates.append((score, (left / width, top / height, w / width, h / height)))
    return [box for _, box in sorted(candidates, reverse=True)[:24]]


def match_audio(full: NDArray[np.int16], excerpt: NDArray[np.int16]) -> float | None:
    """Localiza o começo do excerto no áudio de referência, em segundos."""
    if len(excerpt) < 2 * AUDIO_RATE or len(full) < len(excerpt):
        return None
    # Diferenciar reduz o peso de música grave, ruído constante e ganho desigual.
    signal = np.diff(full.astype(np.float64))
    reference = np.diff(excerpt.astype(np.float64))
    reference -= reference.mean()
    if reference.std() < 12:
        return None
    size = 1 << (len(signal) + len(reference) - 1).bit_length()
    correlations = np.fft.irfft(np.fft.rfft(signal, size) * np.fft.rfft(reference, size).conj(), size)
    n = len(reference)
    cumulative = np.r_[0., np.cumsum(signal)]
    squares = np.r_[0., np.cumsum(signal ** 2)]
    energy = np.maximum(1., squares[n:] - squares[:-n] - (cumulative[n:] - cumulative[:-n]) ** 2 / n)
    scores = correlations[:len(energy)] / np.sqrt(energy * np.dot(reference, reference))
    best = int(scores.argmax())
    quality = float(scores[best])
    width = AUDIO_RATE // 8
    scores[max(0, best - width):best + width + 1] = -1
    if quality < .70 or quality - float(scores.max()) < .16:
        return None
    return best / AUDIO_RATE
