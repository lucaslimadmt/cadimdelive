"""Conferência offline e reproduzível dos MP4 da Fase Zero."""

import argparse
import io
import json
import subprocess
from fractions import Fraction
from hashlib import file_digest
from pathlib import Path

from PIL import Image, ImageDraw

from src.crawler.curation_media import MediaTools
from src.utils.config import load_configuration
from src.utils.processes import run_bounded


def sample_times(duration: float) -> list[float]:
    return sorted({round(max(0, min(duration - 0.12, time)), 3)
                   for time in (0.5, 3.9, 4.2, duration * .25, duration * .5, duration * .75, duration - .3)})


def profile(tools: MediaTools, path: Path) -> dict:
    output = run_bounded([
        str(tools.ffprobe), "-v", "error", "-protocol_whitelist", "file",
        "-show_entries", "format=duration:stream=codec_type,codec_name,width,height,avg_frame_rate,pix_fmt",
        "-of", "json", str(path),
    ], cwd=path.parent, timeout=20, capture=True)
    payload = json.loads(output)
    streams = payload.get("streams", [])
    video = next((track for track in streams if track["codec_type"] == "video"), {})
    audio = next((track for track in streams if track["codec_type"] == "audio"), {})
    try:
        duration = float(payload["format"]["duration"])
        fps = Fraction(video.get("avg_frame_rate", "0"))
    except (KeyError, ValueError, ZeroDivisionError):
        raise ValueError("O arquivo não informa duração e taxa de quadros válidas.") from None
    if not 0 < duration < 600 or fps <= 0:
        raise ValueError("Informe um clipe de até dez minutos com vídeo decodificável.")
    return {"duration_seconds": duration, "width": video.get("width"), "height": video.get("height"),
            "fps": str(fps), "video_codec": video.get("codec_name"), "audio_codec": audio.get("codec_name"),
            "pixel_format": video.get("pix_fmt"),
            "subtitle_streams": sum(track["codec_type"] == "subtitle" for track in streams)}


def contact_sheet(tools: MediaTools, path: Path, timestamps: list[float], destination: Path) -> None:
    cell_width, cell_height = 198, 358
    columns = 4
    rows = (len(timestamps) + columns - 1) // columns
    sheet = Image.new("RGB", (columns * cell_width, rows * cell_height), "#15181e")
    draw = ImageDraw.Draw(sheet)
    for index, at in enumerate(timestamps):
        frame = run_bounded([
            str(tools.ffmpeg), "-v", "error", "-nostdin", "-protocol_whitelist", "file,pipe",
            "-ss", str(at), "-i", str(path), "-frames:v", "1", "-an",
            "-vf", "scale=180:320:force_original_aspect_ratio=decrease", "-c:v", "png", "-f", "image2pipe", "pipe:1",
        ], cwd=path.parent, timeout=20, capture=True)
        x, y = index % columns * cell_width, index // columns * cell_height
        with Image.open(io.BytesIO(frame)) as image:
            sheet.paste(image, (x + (cell_width - image.width) // 2, y + 28))
        draw.text((x + 10, y + 6), f"{at:.3f} s", fill="white")
    sheet.save(destination)


def check_clip(tools: MediaTools, path: Path, destination: Path) -> dict:
    path = path.resolve(strict=True)
    if not path.is_file() or path.suffix.casefold() != ".mp4":
        raise ValueError("Informe um arquivo MP4 local.")
    media = profile(tools, path)
    expected = {"width": 1080, "height": 1920, "fps": "60", "video_codec": "h264", "audio_codec": "aac"}
    differences = [field for field, value in expected.items() if media[field] != value]
    run_bounded([
        str(tools.ffmpeg), "-v", "error", "-nostdin", "-xerror", "-err_detect", "explode",
        "-protocol_whitelist", "file,pipe", "-i", str(path), "-map", "0:v:0", "-map", "0:a:0?", "-f", "null", "-",
    ], cwd=path.parent, timeout=180, capture=True)
    timestamps = sample_times(media["duration_seconds"])
    contact_sheet(tools, path, timestamps, destination)
    with path.open("rb") as stream:
        sha = file_digest(stream, "sha256").hexdigest()
    return {"clip": path.name, "sha256": sha, "media": media, "format_differences": differences,
            "decode": "pass", "visual_review": "pending", "sample_seconds": timestamps, "contact_sheet": destination.name}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("clips", type=Path, nargs="+")
    parser.add_argument("--output", type=Path, required=True, help="Pasta nova para as folhas de quadros e o JSON de evidência.")
    options = parser.parse_args()
    config, *_ = load_configuration()
    tools = MediaTools.resolve(config.runtime.ffmpeg_location)
    options.output.mkdir(parents=True, exist_ok=False)
    results = []
    for index, path in enumerate(options.clips, 1):
        try:
            results.append(check_clip(tools, path, options.output / f"quadros-{index:02d}.png"))
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            results.append({"clip": path.name, "decode": "fail", "error": type(error).__name__})
    (options.output / "evidencia.json").write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return int(any(result["decode"] != "pass" or result["format_differences"] for result in results))


if __name__ == "__main__":
    raise SystemExit(main())
