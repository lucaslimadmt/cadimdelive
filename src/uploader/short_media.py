"""Adaptação local do MP4 ao limite de publicação do YouTube."""

import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from loguru import logger

from src.crawler.curation_media import MediaTools, probe_media
from src.editor.curated_processing import CuratedExport
from src.editor.encoders import encoder_args
from src.uploader.publication import UploadError
from src.utils.processes import run_bounded

if TYPE_CHECKING:
    from src.uploader.scheduler import ReadyClip
    from src.utils.config import AppConfig

INTRO_SECONDS = 4
MAX_TEMPO = 1.3
MUXING_MARGIN = 0.10


@contextmanager
def youtube_media(clip: "ReadyClip", config: "AppConfig") -> Iterator["ReadyClip"]:
    limit = config.publishing.youtube_max_duration_seconds
    if clip.duration_seconds <= limit:
        yield clip
        return

    if (clip.duration_seconds - INTRO_SECONDS) / (limit - MUXING_MARGIN - INTRO_SECONDS) > MAX_TEMPO:
        raise UploadError(f"O clipe excede {limit} s e cortar o excedente perderia o desfecho. "
                          "Ajuste a janela em Aprovação para incluir a virada dentro do limite.")

    with TemporaryDirectory(prefix="cadim-youtube-") as scratch:
        target = Path(scratch).resolve() / "youtube.mp4"
        try:
            tools = MediaTools.resolve(config.runtime.ffmpeg_location)
            duration = _encode(clip, target, tools, limit, eco=config.runtime.notebook_eco_mode)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            logger.warning("YouTube | {} | adaptação de duração falhou ({})", clip.metadata.clip_id, type(error).__name__)
            raise UploadError(f"Não foi possível preparar o Short de até {limit} s. Confira o FFmpeg e o MP4 local.") from error

        original = clip.metadata
        if isinstance(original, CuratedExport):
            metadata = original.model_copy(update={"duration_seconds": duration, "media": original.media.model_copy(
                update={"duration": duration, "video_codec": "h264", "audio_codec": "aac", "encoder": "libx264"},
            )})
        else:
            media = original.render.media.model_copy(update={"duration": duration, "video_codec": "h264", "audio_codec": "aac"})
            metadata = original.model_copy(update={"render": original.render.model_copy(update={"media": media})})
        logger.info("YouTube | {} | edição de {:.2f} s preparada a partir de {:.2f} s (limite de {} s)",
                    original.clip_id, duration, clip.duration_seconds, limit)
        yield replace(clip, media=target, metadata=metadata)


def _encode(clip: "ReadyClip", target: Path, tools: MediaTools, limit: int, *, eco: bool) -> float:
    original = clip.metadata
    info = original.media if isinstance(original, CuratedExport) else original.render.media
    target_duration = limit - MUXING_MARGIN
    tempo = (info.duration - INTRO_SECONDS) / (target_duration - INTRO_SECONDS)
    threads = "2" if eco else "4"
    command = [str(tools.ffmpeg), "-nostdin", "-v", "error", "-y", "-threads", threads,
               "-i", str(clip.media.resolve())]
    audio = "0:a:0"
    if info.audio_codec is None:
        command += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
        audio = "1:a:0"
    intro = INTRO_SECONDS
    speed = f"{tempo:.8f}"
    # Preserva o gancho em tempo real e acelera a história completa.
    graph = (f"[0:v:0]setpts='if(lt(PTS-STARTPTS,{intro}/TB),PTS-STARTPTS,"
             f"{intro}/TB+(PTS-STARTPTS-{intro}/TB)/{speed})'[v];"
             f"[{audio}]asplit[a0][a1];[a0]atrim=end={intro},asetpts=PTS-STARTPTS[head];"
             f"[a1]atrim=start={intro},asetpts=PTS-STARTPTS,atempo={speed}[tail];"
             "[head][tail]concat=n=2:v=0:a=1[a]")
    command += ["-filter_complex_threads", threads, "-filter_complex", graph, "-map", "[v]", "-map", "[a]"]
    command += ["-t", f"{target_duration:.3f}", *encoder_args("libx264", eco=eco), "-threads", threads,
                "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(target)]
    run_bounded(command, cwd=target.parent, timeout=240, capture=True)
    duration = probe_media(target, tools, audio=False)
    if duration > limit:
        raise ValueError("A duração final excedeu o limite configurado.")
    return duration
