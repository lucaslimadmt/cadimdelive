"""Composição vertical limpa de cortes locais, com gancho temporário."""

import json
import os
import subprocess
from collections import deque
from datetime import datetime
from fractions import Fraction
from math import ceil
from pathlib import Path
from shutil import copyfile
from uuid import UUID

from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel

from src.crawler.curation_media import MediaTools
from src.editor.encoders import VideoEncoder, encoder_args, select_encoder
from src.editor.facecam import FacecamBox
from src.editor.subtitles import write_transcript_overlay
from src.editor.vertical_renderer import HEIGHT, WIDTH, MediaInfo, RenderError
from src.intelligence.transcriber import Transcript
from src.utils.config import BrandConfig
from src.utils.performance import measure
from src.utils.processes import run_bounded
from src.utils.curation_window import CurationWindow
from src.utils.progress import ProgressCallback, media_events

HOOK_DISPLAY = "enable='between(t,0,4)*lt(t,4)'"
TOP_HEIGHT = 730
RENDER_VERSION = 12
ENCODED_BY = "Cadim de Live"


class CleanMedia(MediaInfo):
    fps: int
    pixel_format: str
    encoder: VideoEncoder | None = None
    caption_events: int = 0


def _font_file() -> Path:
    windows = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    for path in (
        windows / "Montserrat-ExtraBold.ttf", windows / "arialbd.ttf", windows / "segoeuib.ttf",
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
        Path("/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf"),
    ):
        if path.is_file():
            return path
    raise RenderError("Instale Montserrat ExtraBold, Arial Bold ou DejaVu Sans Bold para renderizar os textos.")


def _write_hook_card(hook: str, directory: Path) -> None:
    if not hook.strip():
        Image.new("RGBA", (2, 2)).save(directory / "hook.png")
        return
    font = directory / "font.ttf"
    for size in range(56, 23, -2):
        face = ImageFont.truetype(str(font), size)
        measure = face.getlength
        lines: list[str] = []
        current = ""
        for word in hook.upper().split():
            candidate = f"{current} {word}".strip()
            if current and measure(candidate) > 920:
                lines.append(current)
                current = word
            else:
                current = candidate
        lines.append(current)
        if len(lines) <= 2 and all(measure(line) <= 920 for line in lines):
            content = "\n".join(lines)
            draw = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
            left, top, right, bottom = draw.multiline_textbbox((0, 0), content, font=face, spacing=7, align="center")
            width, height = ceil(right - left) + 76, ceil(bottom - top) + 48
            card = Image.new("RGBA", (width + width % 2, height + height % 2))
            draw = ImageDraw.Draw(card)
            draw.rounded_rectangle((0, 0, card.width - 1, card.height - 1), radius=24, fill="#FFFFFF")
            draw.multiline_text((38 - left, 24 - top), content, font=face, spacing=7, align="center", fill="#000000")
            card.save(directory / "hook.png")
            return
    raise RenderError("O gancho ficou largo demais para a tela. Encurte a frase em Gerar Clipes.")


def filter_graph(facecam: FacecamBox | None, brand: BrandConfig, *, fps: int,
                 subject_x: int | None = None, captions: bool = False) -> str:
    accent = brand.highlight_color[1:]
    base = f"[0:v]setpts=PTS-STARTPTS,fps={fps}"
    background = f"0x{brand.banner_bg_color[1:]}"
    content_height = 1450 if captions else HEIGHT

    def fit(height: int, vertical_position: str = "(oh-ih)/2") -> str:
        return (f"scale={WIDTH}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2:"
                f"reset_sar=1,pad={WIDTH}:{height}:(ow-iw)/2:{vertical_position}:color={background}")

    def fill(height: int, horizontal_position: str = "(iw-ow)/2") -> str:
        return (f"scale={WIDTH}:{height}:force_original_aspect_ratio=increase:force_divisible_by=2:reset_sar=1,"
                f"crop={WIDTH}:{height}:x='{horizontal_position}':y='(ih-oh)/2'")

    if facecam is None:
        layout = f"{base},{fit(content_height)}"
        divider = ""
    else:
        box = facecam
        crop = (
            f"crop=w='max(2,trunc(iw*{box.width:.6f}/2)*2)':h='max(2,trunc(ih*{box.height:.6f}/2)*2)':"
            f"x='trunc(iw*{box.x:.6f}/2)*2':y='trunc(ih*{box.y:.6f}/2)*2'"
        )
        bottom = content_height - TOP_HEIGHT
        center = min(.65, max(.35, subject_x / 1000)) if subject_x is not None else .5
        centered = f"iw*{center:.6f}-ow/2"
        if box.x + box.width / 2 < .5:
            centered = f"max({centered},iw*{box.x + box.width:.6f})"
        else:
            centered = f"min({centered},iw*{box.x:.6f}-ow)"
        gameplay_x = f"max(0,min(iw-ow,{centered}))"
        layout = (
            f"{base},split=2[camera][game];"
            f"[camera]{crop},{fill(TOP_HEIGHT)}[top];"
            f"[game]{fill(bottom, gameplay_x)}[bottom];"
            "[top][bottom]vstack=inputs=2"
        )
        divider = f"drawbox=x=0:y={TOP_HEIGHT - 2}:w=iw:h=4:color=0x{accent}@0.65:t=fill,"
    if captions:
        layout += f",pad={WIDTH}:{HEIGHT}:0:0:color={background}"
    layout += "[layout]"
    text = "drawtext=fontfile=font.ttf:expansion=none"
    white = brand.primary_text_color[1:]
    credit_y = f"{TOP_HEIGHT}-th-135" if facecam else "h-th-230"
    card_y = TOP_HEIGHT if facecam else round(HEIGHT * .22)
    return (
        f"{layout};[layout]{divider}"
        f"{text}:textfile=streamer.txt:fontsize=32:fontcolor=0x{white}:borderw=2:bordercolor=black@0.78:"
        f"box=1:boxcolor=black@0.75:boxborderw=8:x=38:y={credit_y},"
        f"{text}:textfile=signature.txt:fontsize=28:fontcolor=white:borderw=2:bordercolor=black:"
        "box=1:boxcolor=black@0.75:boxborderw=8:"
        "shadowx=1:shadowy=2:shadowcolor=black@0.8:x=w-tw-38:y=h-th-230[credited];"
        "movie=hook.png,format=rgba[hook];"
        f"[credited][hook]overlay=x=(W-w)/2:y={card_y}-h/2:{HOOK_DISPLAY},"
        + ("subtitles=filename=captions.ass:fontsdir=.,"
           if captions else "") +
        "scale=out_range=tv,format=yuv420p[final]"
    )


class SourceInfo(BaseModel):
    duration: float
    fps: int
    has_audio: bool


def inspect_render(tools: MediaTools, path: Path, expected: SourceInfo, *,
                   encoder: VideoEncoder | None, caption_events: int, expected_id: UUID | None = None) -> CleanMedia:
    container, video, audio = _probe(tools, path)
    result = CleanMedia(
        duration=container["duration"], width=video["width"], height=video["height"], fps=expected.fps,
        video_codec=video["codec_name"], audio_codec=audio.get("codec_name"), pixel_format=video["pix_fmt"],
        encoder=encoder, caption_events=caption_events,
    )
    if ((result.width, result.height, result.video_codec, result.audio_codec, result.pixel_format)
            != (WIDTH, HEIGHT, "h264", "aac", "yuv420p") or Fraction(video["avg_frame_rate"]) != expected.fps
            or abs(result.duration - expected.duration) > 0.18):
        raise RenderError(
            f"Formato recebido {result.width}x{result.height}, {video['avg_frame_rate']} fps, "
            f"{result.video_codec}/{result.audio_codec}, {result.pixel_format}, {result.duration:.3f}s. "
            f"Esperado 1080x1920, {expected.fps} fps, h264/aac, yuv420p, {expected.duration:.3f}s."
        )
    if expected_id is not None and not container.get("tags", {}).get("comment", "").startswith(f"render_id={expected_id};"):
        raise RenderError("O MP4 retornado pertence a outra revisão.")
    return result


def _probe(tools: MediaTools, media: Path) -> tuple[dict, dict, dict]:
    try:
        command = [
            str(tools.ffprobe), "-v", "error", "-protocol_whitelist", "file",
            "-show_entries", "format=duration:format_tags=comment:stream=codec_type,codec_name,width,height,pix_fmt,avg_frame_rate,r_frame_rate",
            "-of", "json", str(media.resolve()),
        ]
        result = subprocess.run(command, capture_output=True, check=True, timeout=20)
        payload = json.loads(result.stdout)
        streams = payload["streams"]
        video = next(stream for stream in streams if stream["codec_type"] == "video")
        audio = next((stream for stream in streams if stream["codec_type"] == "audio"), {})
        return payload["format"], video, audio
    except (subprocess.SubprocessError, OSError, ValueError, KeyError, StopIteration) as error:
        raise RenderError("FFprobe não conseguiu confirmar as faixas do arquivo local.") from error


def inspect_source(tools: MediaTools, source: Path) -> SourceInfo:
    container, video, audio = _probe(tools, source)
    average = Fraction(video.get("avg_frame_rate", "0/1").replace("0/0", "0/1"))
    fps = average or Fraction(video.get("r_frame_rate", "0/1").replace("0/0", "0/1"))
    media = SourceInfo(duration=container["duration"], fps=60 if fps >= 50 else 30, has_audio=bool(audio))
    if not 0 < media.duration < 86400:
        raise RenderError("O corte local não informa uma duração válida.")
    return media


def render_cut(tools: MediaTools, source: Path, destination: Path, info: SourceInfo, *,
               facecam: FacecamBox | None, brand: BrandConfig, streamer: str, hook: str, title: str,
               render_id: UUID, rendered_at: datetime, eco: bool,
               on_progress: ProgressCallback | None = None, hardware: bool = True,
               window: CurationWindow | None = None, source_offset: float = 0,
               subject_x: int | None = None, transcript: Transcript | None = None,
               transcript_start: float = 0, delegate: bool = True) -> CleanMedia:
    if delegate and os.getenv("CADIM_COORDINATOR_RENDER") == "1":
        from src.coordinator.render_queue import delegate_render

        delegated = delegate_render(
            source, destination, info, window=window, progress=on_progress, facecam=facecam,
            brand=brand, streamer=streamer, hook=hook, title=title, render_id=render_id, rendered_at=rendered_at,
            source_offset=source_offset, subject_x=subject_x, transcript=transcript, transcript_start=transcript_start,
        )
        if delegated is not None:
            return delegated
    directory = destination.parent
    copyfile(_font_file(), directory / "font.ttf")
    for name, line, font_size, max_width in (
        ("streamer", streamer, 32, 540), ("signature", brand.handle, 28, 350),
    ):
        text_width = ImageFont.truetype(str(directory / "font.ttf"), font_size).getlength
        credit = " ".join(line.split())[:100]
        if text_width(credit) > max_width:
            while text_width(credit + "…") > max_width:
                credit = credit[:-1]
            credit += "…"
        (directory / f"{name}.txt").write_text(credit, encoding="utf-8")
    _write_hook_card(hook, directory)
    caption_events = (write_transcript_overlay(directory / "captions.ass", transcript, transcript_start,
                                              transcript_start + info.duration, brand, directory / "font.ttf")
                      if transcript is not None else 0)
    threads = "2" if eco else "4"
    command = [
        str(tools.ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-protocol_whitelist", "file", "-threads", threads,
    ]
    if source_offset > 0:
        command += ["-ss", f"{source_offset:.6f}"]
    command += ["-i", str(source.resolve())]
    if on_progress is not None:
        command[1:1] = ["-progress", "pipe:1", "-nostats"]
    if not info.has_audio:
        command += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
    command += [
        "-filter_complex_threads", threads, "-filter_complex",
        filter_graph(facecam, brand, fps=info.fps, subject_x=subject_x, captions=bool(caption_events)),
        "-map", "[final]", "-map", "0:a:0" if info.has_audio else "1:a:0",
        "-map_metadata", "-1", "-map_metadata:s", "-1", "-map_chapters", "-1",
        "-metadata", f"title={title}",
        "-metadata", f"comment=render_id={render_id}; rendered_at={rendered_at.isoformat()}",
        "-metadata", f"encoded_by={ENCODED_BY}", "-video_track_timescale", "60000",
        "-t", f"{info.duration:.6f}",
    ]
    output_args = [
        "-threads", threads,
        "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2",
        "-movflags", "+faststart+use_metadata_tags", str(destination.resolve()),
    ]
    diagnostics: deque[str] = deque(maxlen=3)
    on_line = media_events(info.duration, on_progress, diagnostics.append) if on_progress else diagnostics.append
    selected = select_encoder(tools.ffmpeg, enabled=hardware)
    encoders = ("libx264",) if selected == "libx264" else (selected, "libx264")
    for encoder in encoders:
        diagnostics.clear()
        try:
            with measure(f"9:16 {encoder}", str(render_id)):
                run_bounded([*command, *encoder_args(encoder, eco=eco),
                             "-pix_fmt", "nv12" if encoder == "h264_qsv" else "yuv420p", *output_args],
                            cwd=directory, on_line=on_line, timeout=window.budget(1800, reserve=8) if window else 1800)
            return inspect_render(tools, destination, info, encoder=encoder, caption_events=caption_events)
        except (RenderError, OSError, subprocess.SubprocessError) as error:
            if encoder == "libx264":
                detail = " | ".join(diagnostics)[:500] or str(error)
                raise RenderError(f"FFmpeg falhou. {detail}") from error
            destination.unlink(missing_ok=True)
    raise RenderError("Nenhum encoder disponível.")
