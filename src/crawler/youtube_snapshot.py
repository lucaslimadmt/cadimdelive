"""Fallback finito para formatos YouTube cujo DASH nativo não suporta sections."""

import sys
from collections.abc import Iterable, Iterator
from itertools import islice
from math import ceil, floor, isfinite
from typing import Any
from urllib.parse import parse_qs, urlsplit

from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

from src.crawler.yt_options import CURATION_AUDIO_FORMAT, curation_video_format, yt_options
from src.utils.progress import TRANSFER_MARKER, fraction


def finite_fragments(fragments: Iterable[dict[str, Any]], *, end: int,
                     target_duration: float) -> Iterator[dict[str, Any]]:
    """Consome somente o lote inicial, sem procurar fragmentos futuros."""
    if not isfinite(target_duration) or target_duration <= 0:
        raise DownloadError("O YouTube não forneceu a duração dos fragmentos.")
    iterator = iter(fragments)
    first = next(iterator, None)
    if first is None:
        raise DownloadError("Nenhum fragmento disponível desde o início.")
    query = parse_qs(urlsplit(first["url"]).query)
    available = first.get("fragment_count")
    if query.get("sq") != ["0"] or not isinstance(available, int) or available < 1:
        raise DownloadError("O YouTube não confirmou o início ou o tamanho do lote de fragmentos.")
    count = min(available, max(1, ceil(end / target_duration)))
    yield {**first, "fragment_count": count}
    for fragment in islice(iterator, count - 1):
        yield {**fragment, "fragment_count": count}


def ranged_fragments(fragments: Iterable[dict[str, Any]], *, start: float, end: float,
                     target_duration: float) -> Iterator[dict[str, Any]]:
    # Percorre os endereços em memória. O downloader recebe apenas os fragmentos do corte.
    if not isfinite(target_duration) or target_duration <= 0:
        raise DownloadError("Duração de fragmento inválida.")
    first = max(0, floor(start / target_duration) - 1)
    last = ceil(end / target_duration)
    for index, fragment in enumerate(islice(
        finite_fragments(fragments, end=ceil(end), target_duration=target_duration), first, last,
    )):
        sequence = parse_qs(urlsplit(fragment["url"]).query).get("sq")
        if sequence != [str(first + index)]:
            raise DownloadError("Sequência de fragmentos incompleta.")
        yield {**fragment, "fragment_count": last - first}


def _limit_format(format_data: dict[str, Any], end: float, start: float = 0) -> dict[str, Any]:
    source = format_data["fragments"]
    try:
        duration = float(format_data["target_duration"])
    except (KeyError, TypeError, ValueError) as error:
        raise DownloadError("Formato ao vivo sem duração de fragmento conhecida.") from error

    def fragments(context: dict[str, Any]) -> Iterator[dict[str, Any]]:
        return ranged_fragments(source(context), start=start, end=end, target_duration=duration)

    return {**format_data, "fragments": fragments}


def download(url: str, end: float, height: int, output: str, *,
             audio: bool = False, start: float = 0, offset_file: str | None = None,
             ffmpeg_location: str | None = None) -> None:
    options = {
        **yt_options(), "noplaylist": True, "live_from_start": True, "skip_unavailable_fragments": False,
        "outtmpl": output, "concurrent_fragment_downloads": 1, "merge_output_format": "mkv",
    }
    if ffmpeg_location:
        options["ffmpeg_location"] = ffmpeg_location
    if offset_file:
        def report(event: dict[str, Any]) -> None:
            if event.get("status") != "downloading":
                return
            total = event.get("total_bytes") or event.get("total_bytes_estimate")
            if total:
                progress = fraction(event.get("downloaded_bytes") or 0, total)
            else:
                count = event.get("fragment_count")
                if not count:
                    return
                progress = fraction(event.get("fragment_index") or 0, count)
            print(f"{TRANSFER_MARKER} {progress:.2%}", flush=True)

        options["progress_hooks"] = [report]
    with YoutubeDL(options) as client:
        base = client.build_format_selector(CURATION_AUDIO_FORMAT if audio else curation_video_format(height))

        def selector(context: dict[str, Any]):
            formats = [_limit_format(item, end, start) for item in context["formats"]
                       if item.get("protocol") == "http_dash_segments_generator"
                       and callable(item.get("fragments")) and item.get("target_duration")]
            selected = next(base({**context, "formats": formats}), None)
            if selected is None:
                raise DownloadError("O YouTube não oferece formatos apropriados para esta janela.")
            if offset_file:
                from pathlib import Path

                tracks = selected.get("requested_formats") or [selected]
                lead = set()
                for track in tracks:
                    duration = float(track["target_duration"])
                    lead.add(max(0, floor(start / duration) - 1) * duration)
                if len(lead) != 1:
                    raise DownloadError("As faixas não têm o mesmo início de fragmento.")
                Path(offset_file).write_text(str(start - lead.pop()), encoding="utf-8")
            yield selected

        client.format_selector = selector
        client.extract_info(url, download=True)


if __name__ == "__main__":
    url, end, height, output, *options = sys.argv[1:]
    if options:
        kind, start, offset_file, ffmpeg = options
        download(url, float(end), int(height), output, audio=kind == "audio",
                 start=float(start), offset_file=offset_file, ffmpeg_location=ffmpeg)
    else:
        download(url, float(end), int(height), output)
