"""Coordena descoberta contextual e verificação visual com um motor editorial."""

from collections.abc import Callable
from pathlib import Path
from time import monotonic

from src.crawler.chapters import Window
from src.crawler.chat_replay import ReplayIndex
from src.crawler.collection import CollectionPlan
from src.crawler.curation_media import MediaTools, PreviewDownloader
from src.crawler.engagement import Signal
from src.crawler.video_samples import VideoSamples
from src.intelligence.curator import CuratedClip
from src.intelligence.editorial import CandidateEvent, _editorial_transcript, select_clips
from src.intelligence.editorial_finish import refine_copy
from src.intelligence.editorial_preferences import EditorialPreferences
from src.intelligence.llm_router import LLMRouter, RouterError, VISION_FPS
from src.intelligence.scoring import CalibrationStore
from src.intelligence.transcriber import Transcript
from src.transcriber.speakers import Speakers
from src.utils.curation_window import CurationWindow, WindowElapsed

EDITORIAL_SECONDS_PER_VOD = 20 * 60
VISUAL_RESERVE_SECONDS = 180


def curate_multimodal(
    plan: CollectionPlan, transcript: Transcript, coverage: list[Window], chat: ReplayIndex, speakers: Speakers,
    signals: list[Signal], router: LLMRouter, tools: MediaTools, cache: Path, *,
    window: CurationWindow | None, progress: Callable[[int, float, str], None], theme: str = "",
    record: CandidateEvent | None = None, streamer: str = "",
) -> list[CuratedClip]:
    stage = 3
    latest = 0.0

    def report(number: int, value: float, detail: str) -> None:
        nonlocal stage, latest
        latest = max(latest, value) if stage == number else value
        stage = number
        progress(stage, latest, detail)

    router.heartbeat = lambda text: progress(stage, latest, text)
    _, history = CalibrationStore().load()
    available = EDITORIAL_SECONDS_PER_VOD
    if window:
        try:
            available = window.budget(available, editorial=True)
        except WindowElapsed:
            available = 0
    deadline = monotonic() + available
    reserve = min(VISUAL_RESERVE_SECONDS, available * .2)

    def budget(seconds: float) -> float:
        remaining = min(seconds, deadline - monotonic())
        if remaining <= 0:
            raise RouterError("Limite de 20 min de análise deste VOD atingido. Retome com os blocos salvos.")
        if stage == 3:
            remaining = min(remaining, deadline - monotonic() - reserve)
            if remaining <= 0:
                raise RouterError("Descoberta pausada para reservar tempo à revisão visual. Retome com os blocos salvos.")
        if window:
            try:
                return window.budget(remaining, editorial=True)
            except WindowElapsed as error:
                raise RouterError(str(error)) from None
        return remaining

    transcript = _editorial_transcript(transcript)
    clips = select_clips(router, transcript, coverage, chat, speakers, signals,
                         VideoSamples(plan, tools, window), PreviewDownloader(plan, tools, window, fps=VISION_FPS, budget=budget),
                         history, cache, theme=theme, budget=budget, progress=report, record=record)
    report(5, .6, f"Preparando o texto de {len(clips)} corte(s)")
    clips = refine_copy(clips, transcript, EditorialPreferences(history), router, cache, budget=budget,
                        streamer=streamer,
                        progress=lambda value, detail: report(5, value, detail))
    report(5, 1, f"{len(clips)} corte(s) selecionado(s)")
    return clips
