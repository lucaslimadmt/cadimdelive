"""Mede transcrição, locutores e render em arquivos locais, sem publicar nem usar APIs."""

import argparse
import json
import os
from datetime import UTC, datetime
from difflib import SequenceMatcher
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from uuid import uuid4

from src.crawler.curation_media import MediaTools, probe_media
from src.curation import _extract_wav
from src.editor.curated_processing import CuratedExport, revision_media
from src.editor.curated_renderer import inspect_source, render_cut
from src.intelligence.acoustics import prepare_audio, remap
from src.intelligence.transcriber import Transcript, Transcriber, _cpp_transcript, whisper_threads
from src.intelligence.whisper_cpp import vulkan_transcribe
from src.transcriber.speakers import identify_speakers
from src.utils.atomic_files import atomic_write_text
from src.utils.config import AppConfig, read_yaml
from src.utils.paths import ROOT


def transcript_stats(transcript: Transcript) -> dict:
    return {"language": transcript.language, "segments": len(transcript.segments), "words": len(transcript.words)}


def audio_sample(args: argparse.Namespace, path: Path, directory: Path, tools: MediaTools,
                 cpu: Transcriber) -> dict:
    duration = probe_media(path, tools, audio=True)
    start = max(0, min(duration * args.position, duration - args.seconds))
    seconds = min(args.seconds, duration - start)
    raw, compact = directory / "original.wav", directory / "compact.wav"
    started = perf_counter()
    _extract_wav(path, raw, start, seconds, tools, None)
    extract_wall = perf_counter() - started
    started = perf_counter()
    mapping, _ = prepare_audio(raw, compact, tools, start)
    compact_wall = perf_counter() - started
    if not mapping.duration:
        raise ValueError(f"A janela de {path.parent.name} não contém áudio após compactação.")

    started = perf_counter()
    transcript = cpu.transcribe(compact, mapping.duration)
    cpu_wall = perf_counter() - started
    results = {
        "vod": path.parent.name, "streamer": path.parent.parent.name, "vod_seconds": duration,
        "start_seconds": start, "sample_seconds": seconds, "compact_seconds": mapping.duration,
        "extract_wall_seconds": extract_wall, "compact_wall_seconds": compact_wall,
        "cpu_wall_seconds": cpu_wall, "cpu_transcript": transcript_stats(transcript),
    }
    if args.vulkan:
        started = perf_counter()
        response, backend = vulkan_transcribe(args.vulkan.resolve(), args.vulkan_model.resolve(), str(compact),
                                              mapping.duration, whisper_threads(os.cpu_count(), False))
        gpu_transcript = _cpp_transcript(response, mapping.duration)
        gpu_wall = perf_counter() - started
        cpu_text = " ".join(segment.text for segment in transcript.segments).casefold()
        gpu_text = " ".join(segment.text for segment in gpu_transcript.segments).casefold()
        results.update(vulkan_wall_seconds=gpu_wall, vulkan_backend=backend,
                       vulkan_transcript=transcript_stats(gpu_transcript),
                       text_agreement=SequenceMatcher(None, cpu_text.split(), gpu_text.split(), autojunk=False).ratio())
    if args.locutores:
        original = remap(transcript, mapping)
        started = perf_counter()
        speakers = identify_speakers([(raw, start, seconds)], tools.ffmpeg, directory, transcript=original,
                                     profile=directory / "sem-perfil.npy", timeout=600)
        results["speakers_wall_seconds"] = perf_counter() - started
        results["speakers_backend"] = speakers.backend
        results["speakers_reference"] = speakers.reference
        results["speakers_turns"] = len(speakers.turns)
    return results


def render_sample(manifest: Path, directory: Path, tools: MediaTools, config: AppConfig) -> list[dict]:
    clip = CuratedExport.model_validate_json(manifest.read_bytes())
    raw = revision_media(clip.source)
    if raw is None:
        raise FileNotFoundError("O bruto para o ensaio de renderização está ausente.")
    offset = clip.source.start_seconds - (clip.source.raw_start_seconds or 0)
    duration = min(20, clip.source.end_seconds - clip.source.start_seconds)
    info = inspect_source(tools, raw).model_copy(update={"duration": duration})
    results = []
    for hardware in (True, False):
        started = perf_counter()
        media = render_cut(tools, raw, directory / "vertical.mp4", info, facecam=clip.facecam,
                           brand=config.brand, streamer=clip.source.vod.channel, hook=clip.hook_phrase,
                           title=clip.title, render_id=uuid4(), rendered_at=datetime.now(UTC), eco=False,
                           hardware=hardware, source_offset=offset)
        results.append(dict(media.model_dump(), wall_seconds=perf_counter() - started))
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--audio", action="append", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True, help="Pasta nova para salvar a evidência.")
    parser.add_argument("--seconds", type=int, default=120)
    parser.add_argument("--position", type=float, default=0.15)
    parser.add_argument("--cpu-threads", type=int)
    parser.add_argument("--vulkan", type=Path)
    parser.add_argument("--vulkan-model", type=Path)
    parser.add_argument("--locutores", action="store_true")
    parser.add_argument("--render-manifest", type=Path)
    args = parser.parse_args()
    if bool(args.vulkan) != bool(args.vulkan_model):
        parser.error("--vulkan e --vulkan-model devem ser informados juntos.")
    if args.seconds <= 0 or not 0 <= args.position <= 1:
        parser.error("Informe duração positiva e posição entre 0 e 1.")
    if args.cpu_threads is not None and args.cpu_threads <= 0:
        parser.error("--cpu-threads precisa ser maior que zero.")

    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    config = read_yaml(ROOT / "config.yaml", AppConfig)
    tools = MediaTools.resolve(config.runtime.ffmpeg_location)
    runtime = config.runtime.model_copy(update={
        "whisper_cpp_path": str(output / "cpu-only.exe"), "notebook_eco_mode": False,
        "whisper_cpu_threads": args.cpu_threads if args.cpu_threads is not None else config.runtime.whisper_cpu_threads,
    })
    cpu = Transcriber(eco_mode=True, runtime=runtime)
    report = {"model": cpu.model_name, "threads": cpu.threads, "audio": [], "render": []}
    evidence = output / "evidencia.json"
    with TemporaryDirectory(dir=output) as scratch:
        directory = Path(scratch)
        for path in args.audio:
            result = audio_sample(args, path.resolve(), directory, tools, cpu)
            report["audio"].append(result)
            atomic_write_text(evidence, json.dumps(report, indent=2))
            gpu = f" | Vulkan {result['vulkan_wall_seconds']:.1f}s" if args.vulkan else ""
            print(f"{result['vod']} | CPU {result['cpu_wall_seconds']:.1f}s{gpu}", flush=True)
        if args.render_manifest:
            report["render"] = render_sample(args.render_manifest, directory, tools, config)
            atomic_write_text(evidence, json.dumps(report, indent=2))
            for result in report["render"]:
                print(f"{result['encoder']} | {result['wall_seconds']:.1f}s", flush=True)


if __name__ == "__main__":
    main()
