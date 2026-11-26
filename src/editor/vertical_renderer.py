"""Composição e codificação do clipe final com FFmpeg e libass."""

import json
import subprocess
from pathlib import Path
from shutil import which
from typing import Annotated, Any

from pydantic import BaseModel, Field

from src.editor.facecam import FacecamBox, FacecamDetector
from src.editor.subtitles import write_brand_overlay
from src.intelligence.chief_editor import EditDecision, valid_duration
from src.utils.config import AppConfig

WIDTH, HEIGHT = 1080, 1920
TOP_HEIGHT = 660
FPS = 30


class RenderError(RuntimeError):
    """Falha ao ler, renderizar ou conferir a mídia."""


class MediaInfo(BaseModel):
    duration: Annotated[float, Field(gt=0, allow_inf_nan=False)]
    width: Annotated[int, Field(gt=0)]
    height: Annotated[int, Field(gt=0)]
    video_codec: str
    audio_codec: str | None


class RenderResult(BaseModel):
    media: MediaInfo
    facecam: FacecamBox | None


def _probe(ffprobe: str, media: Path) -> MediaInfo:
    try:
        raw = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration:stream=codec_type,codec_name,width,height",
             "-of", "json", str(media)],
            capture_output=True, encoding="utf-8", errors="replace", timeout=25, check=True,
        )
        data: dict[str, Any] = json.loads(raw.stdout)
        video = next(stream for stream in data["streams"] if stream["codec_type"] == "video")
        audio = next((stream for stream in data["streams"] if stream["codec_type"] == "audio"), {})
        return MediaInfo(
            duration=data["format"]["duration"], width=video["width"], height=video["height"],
            video_codec=video["codec_name"], audio_codec=audio.get("codec_name"),
        )
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, StopIteration) as error:
        raise RenderError("FFprobe não conseguiu ler a duração e as faixas da mídia.") from error


def _contain(width: int, height: int) -> str:
    return (
        f"scale={width}:{height}:force_original_aspect_ratio=decrease:"
        "force_divisible_by=2:reset_sar=1"
    )


def _blur_fill(source: str, output: str, height: int, *, dim: bool = False) -> str:
    small_height = 2 * round(height / 8)
    shading = ",eq=brightness=-0.16" if dim else ""
    return (
        f"[{source}]split[bg][fg];"
        f"[bg]scale=270:{small_height}:force_original_aspect_ratio=increase:reset_sar=1,"
        f"crop=270:{small_height},gblur=sigma=13{shading},scale={WIDTH}:{height}[blur];"
        f"[fg]{_contain(WIDTH, height)}[fit];"
        f"[blur][fit]overlay=(W-w)/2:(H-h)/2[{output}]"
    )


def _filter_graph(facecam: FacecamBox | None, banner_height: int, color: str) -> str:
    if facecam is None:
        layout = f"[0:v]fps={FPS}[base];{_blur_fill('base', 'layout', HEIGHT)}"
    else:
        x, y, w, h = facecam.x, facecam.y, facecam.width, facecam.height
        crop = (
            f"crop=w='max(2,trunc(iw*{w:.6f}/2)*2)':h='max(2,trunc(ih*{h:.6f}/2)*2)':"
            f"x='trunc(iw*{x:.6f}/2)*2':y='trunc(ih*{y:.6f}/2)*2'"
        )
        layout = (
            f"[0:v]fps={FPS},split[face][game];"
            f"[face]{crop},{_contain(WIDTH, TOP_HEIGHT)},"
            f"pad={WIDTH}:{TOP_HEIGHT}:(ow-iw)/2:(oh-ih)/2:color=0x{color}[top];"
            f"{_blur_fill('game', 'bottom', HEIGHT - TOP_HEIGHT)};"
            "[top][bottom]vstack=inputs=2[layout]"
        )
    return (
        f"{layout};[layout]setsar=1,drawbox=x=72:y=88:w=936:h={banner_height}:"
        f"color=0x{color}@0.88:t=fill,ass=overlay.ass,format=yuv420p[final]"
    )


class VerticalRenderer:
    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.face_detector = FacecamDetector()
        self.ffmpeg = which("ffmpeg")
        self.ffprobe = which("ffprobe")
        if not self.ffmpeg or not self.ffprobe:
            raise RenderError("Instale FFmpeg com libass, libx264 e FFprobe e adicione a pasta bin ao Path.")

    def inspect(self, media: Path) -> MediaInfo:
        assert self.ffprobe is not None
        return _probe(self.ffprobe, media)

    def render(
        self, source: Path, destination: Path, decision: EditDecision,
        source_info: MediaInfo,
    ) -> RenderResult:
        start, end = decision.start_offset, decision.end_offset
        if not decision.approved or not valid_duration(start, end, source_info.duration, self.config.clips):
            raise RenderError("O intervalo editorial é inválido para a mídia.")
        assert self.ffmpeg is not None
        eco = self.config.runtime.notebook_eco_mode
        box = self.face_detector.detect(source, start, end, eco_mode=eco)
        banner_height = write_brand_overlay(destination.parent / "overlay.ass", decision, self.config.brand)
        graph = _filter_graph(box, banner_height, self.config.brand.banner_bg_color[1:])
        length = end - start
        threads = "2" if eco else "4"
        command = [
            self.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
            "-threads", threads, "-ss", f"{start:.6f}", "-i", str(source.resolve()),
            "-filter_complex_threads", threads, "-filter_complex", graph,
            "-map", "[final]", "-map", "0:a:0?", "-t", f"{length:.6f}",
            "-c:v", "libx264", "-preset", "superfast" if eco else "veryfast", "-crf", "21",
            "-threads", threads, "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2",
            "-movflags", "+faststart", str(destination.resolve()),
        ]
        try:
            subprocess.run(
                command, cwd=destination.parent, check=True, capture_output=True,
                encoding="utf-8", errors="replace", timeout=1800,
            )
        except subprocess.CalledProcessError as error:
            detail = (error.stderr or "").strip().splitlines()
            raise RenderError(f"FFmpeg falhou: {' | '.join(detail[-3:])[:500]}") from error
        except (OSError, subprocess.TimeoutExpired) as error:
            raise RenderError(f"FFmpeg não concluiu a renderização ({type(error).__name__}).") from error

        media = self.inspect(destination)
        if (
            (media.width, media.height, media.video_codec) != (WIDTH, HEIGHT, "h264")
            or (source_info.audio_codec and media.audio_codec != "aac")
            or not valid_duration(0, media.duration, media.duration, self.config.clips)
            or abs(media.duration - length) > 0.12
        ):
            raise RenderError("Formato ou duração do MP4 final fora dos parâmetros da edição.")
        return RenderResult(media=media, facecam=box)

    def close(self) -> None:
        self.face_detector.close()
