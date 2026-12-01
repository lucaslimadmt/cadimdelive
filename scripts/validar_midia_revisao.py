"""Recria os dois clipes do corpus congelado em uma pasta de teste."""

import argparse
import json
from datetime import UTC, datetime
from hashlib import file_digest
from pathlib import Path
from uuid import uuid4

from scripts.validar_midia_baseline import check_clip, contact_sheet
from src.crawler.curation_media import MediaTools
from src.editor.curated_processing import CuratedExport, revision_media
from src.editor.curated_renderer import inspect_source, render_cut
from src.utils.config import AppConfig, read_yaml
from src.utils.paths import OUTPUT_DIR, ROOT

CORPUS = (
    ("coringa", "67b6096eb0928e13134557e3", "e94eff293c955c0464c9242decec7b5981a86db02ae580177fe78e147321f047",
     (0.5, 3.9, 4.2, 37.5, 56.25)),
    ("stag", "19427ed00ef6521fe6186dfd", "184f25dffd21e3a5b4d892ae7da0aaf7dadc3ce7e02e8ae668f826504c960393",
     (0.5, 3.9, 4.2, 57.2)),
)


def sha(path: Path) -> str:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="Pasta de saída nova para os ensaios.")
    args = parser.parse_args()
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=False)
    config = read_yaml(ROOT / "config.yaml", AppConfig)
    tools = MediaTools.resolve(config.runtime.ffmpeg_location)
    results = []
    for label, identity, expected_sha, timestamps in CORPUS:
        metadata_path, = OUTPUT_DIR.glob(f"*/curado-{identity}.json")
        original = metadata_path.with_suffix(".mp4")
        original_sha = sha(original)
        if original_sha != expected_sha:
            raise ValueError(f"O MP4 de referência para {label} mudou desde o registro do corpus.")
        metadata = CuratedExport.model_validate_json(metadata_path.read_bytes())
        raw = revision_media(metadata.source)
        if raw is None:
            raise FileNotFoundError(f"O bruto de referência para {label} está ausente.")
        folder = root / label
        folder.mkdir()
        final = folder / "vertical.mp4"
        source = metadata.source
        seconds = source.end_seconds - source.start_seconds
        offset = source.start_seconds - (source.raw_start_seconds or 0)
        info = inspect_source(tools, raw)
        if offset + seconds > info.duration + 0.18:
            raise ValueError(f"O intervalo do corpus {label} está fora da mídia.")
        result = render_cut(tools, raw, final, info.model_copy(update={"duration": seconds}), facecam=metadata.facecam,
                            brand=config.brand, streamer=source.vod.channel, hook=metadata.hook_phrase,
                            title=metadata.title, render_id=uuid4(), rendered_at=datetime.now(UTC), eco=False,
                            hardware=config.runtime.hardware_video, source_offset=offset)
        observed = check_clip(tools, final, folder / "render.png")
        contact_sheet(tools, final, list(timestamps), folder / "timestamps.png")
        if original_sha != sha(original):
            raise RuntimeError(f"O original de {label} mudou durante o teste.")
        results.append({"clip": label, "original_sha256": original_sha, "render": result.model_dump(),
                        "validation": observed})
        print(f"{label} | {result.width} × {result.height} | {result.duration:g}s | {result.fps} fps | {result.encoder}", flush=True)
    (root / "evidencia.json").write_text(json.dumps(results, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
