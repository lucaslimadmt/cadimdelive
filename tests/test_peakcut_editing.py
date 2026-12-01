"""Regressões das técnicas locais de enquadramento e sincronização."""

import subprocess
import wave

import cv2
import numpy as np
import pytest

from src.editor.audio_alignment import measure_alignment
from src.editor.facecam import FacecamBox, FacecamDetector
from src.editor.peakcut import AUDIO_RATE, match_audio, stable_overlays
from test_curated_render import _tools


def test_stable_camera_on_the_side_with_no_face_in_frame(monkeypatch):
    seed = np.random.default_rng(12)
    plate = seed.integers(175, 235, (55, 70), dtype=np.uint8)
    frames = [seed.integers(20, 104, (180, 320), dtype=np.uint8) for _ in range(12)]
    assert not stable_overlays(frames)
    for frame in frames:
        frame[27:82, :70] = plate
    assert stable_overlays(frames)[0] == pytest.approx((0, 27 / 180, 70 / 320, 55 / 180))

    monkeypatch.setattr(FacecamDetector, "_faces", lambda *_: iter(()))
    hint = FacecamBox(x=0, y=27 / 180, width=70 / 320, height=55 / 180)
    detector = FacecamDetector(offline=True)
    detector._haar = object()
    color_frames = [cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR) for frame in frames]
    assert detector._scan(iter(color_frames), eco_mode=True) is None
    selected = detector._scan(iter(color_frames), eco_mode=True, hint=hint)
    assert selected is not None
    assert (selected.x, selected.y, selected.width, selected.height) == pytest.approx(
        (hint.x, hint.y, hint.width, hint.height), abs=.015,
    )


def test_audio_match_recovers_timestamp_and_rejects_repeated_or_silent_audio():
    samples = np.random.default_rng(8).integers(-20000, 20000, 12 * AUDIO_RATE, dtype=np.int16)
    start = round(4.31 * AUDIO_RATE)
    excerpt = samples[start:start + AUDIO_RATE * 3]
    assert match_audio(samples, excerpt // 2) == pytest.approx(4.31, abs=.001)
    assert match_audio(np.tile(excerpt, 4), excerpt) is None
    assert match_audio(samples, np.zeros(3 * AUDIO_RATE, dtype=np.int16)) is None


def test_audio_alignment_checks_the_snapshot_and_measures_local_media(tmp_path):
    try:
        tools = _tools()
    except ValueError as error:
        pytest.skip(str(error))
    full_wav, raw_wav = tmp_path / "vod.wav", tmp_path / "trecho.wav"
    full = np.random.default_rng(15).integers(-21000, 21000, 28 * AUDIO_RATE, dtype=np.int16)
    raw = full[7 * AUDIO_RATE:19 * AUDIO_RATE]
    for path, data in ((full_wav, full), (raw_wav, raw)):
        with wave.open(str(path), "wb") as stream:
            stream.setparams((1, 2, AUDIO_RATE, 0, "NONE", ""))
            stream.writeframes(data.astype("<i2").tobytes())
    audio = tmp_path / "audio.m4a"
    subprocess.run([str(tools.ffmpeg), "-v", "error", "-i", str(full_wav), "-c:a", "alac", str(audio)],
                   check=True, timeout=15)
    (tmp_path / "audio.snapshot").write_text("vod-cache", encoding="utf-8")
    assert measure_alignment(tools, raw_wav, tmp_path, "outra-live", 8.5, 12) is None
    aligned = measure_alignment(tools, raw_wav, tmp_path, "vod-cache", 8.5, 12)
    assert aligned is not None
    assert aligned.shift_seconds == pytest.approx(-1.5, abs=.005)
    stat = raw_wav.stat()
    assert aligned.matches("vod-cache", stat.st_size, stat.st_mtime_ns)
    assert not aligned.matches("vod-cache", stat.st_size, stat.st_mtime_ns + 1)
