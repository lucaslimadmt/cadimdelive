"""Pesos de curadoria e histórico local de decisões editoriais."""

import re
from datetime import UTC, datetime
from math import exp
from pathlib import Path
from typing import Annotated, Literal

from filelock import FileLock
from pydantic import AwareDatetime, BaseModel, Field, model_validator

from src.intelligence.transcriber import Transcript
from src.transcriber.speakers import Speakers, VoiceContext
from src.utils.atomic_files import atomic_write_text
from src.utils.paths import ROOT

CALIBRATION_DIR = ROOT / "data" / "calibration"
TAGS = ("sem graça", "vazio/andando", "corte seco", "repetido")
SignalValue = Annotated[float, Field(ge=0, le=1)]
FeedbackTag = Literal["sem graça", "vazio/andando", "corte seco", "repetido"]


class Features(BaseModel):
    community_signal: SignalValue | None = None
    chat_dynamics: SignalValue | None = None
    streamer_voice_emotion: SignalValue | None = None
    narrative_score: SignalValue


_VOCAL_REACTION = re.compile(
    r"\b(?:k{3,}|(?:ha){3,}|risadas?|que susto|meu deus|não acredito|que absurdo|que raiva)\b", re.IGNORECASE,
)


def voice_emotion(
    speakers: Speakers, start: float, end: float, *,
    context: VoiceContext = "incerto", irl: bool = False, phase_window: tuple[float, float] | None = None,
    transcript: Transcript | None = None,
) -> float | None:
    strength = speakers.strength(start, end, context=context, include_present=irl, present_window=phase_window)
    if strength is None or transcript is None:
        return strength
    for span in transcript.segments:
        if span.start >= end or span.end <= start or not _VOCAL_REACTION.search(span.text):
            continue
        label = speakers.label(max(span.start, start), min(span.end, end), context)
        guest_inside_phase = (irl and label == "PESSOA_PRESENTE"
                              and (phase_window is None or phase_window[0] <= span.start < phase_window[1]))
        if label == "STREAMER" or guest_inside_phase:
            return min(1.0, strength + .15)
    return strength


class Weights(BaseModel):
    community_signal: SignalValue = 0.30
    chat_dynamics: SignalValue = 0.25
    streamer_voice_emotion: SignalValue = 0.20
    narrative_score: SignalValue = 0.25

    @model_validator(mode="after")
    def normalized(self):
        if abs(sum(self.model_dump().values()) - 1) > 1e-6:
            raise ValueError("Os pesos devem somar 1.")
        return self

    def score(self, features: Features) -> float:
        weights = self.model_dump()
        active = [(weights[name], value) for name, value in features.model_dump().items() if value is not None]
        scale = sum(weight for weight, _ in active)
        return sum(weight * value for weight, value in active) / scale if scale else features.narrative_score


class Feedback(BaseModel):
    clip_id: str
    title: Annotated[str, Field(max_length=140)]
    phase: Annotated[str, Field(max_length=100)] = ""
    approved: bool
    tags: list[FeedbackTag] = Field(default_factory=list, max_length=4)
    observation: str = Field(default="", max_length=1500)
    features: Features | None = None
    at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))


class History(BaseModel):
    choices: list[Feedback] = Field(default_factory=list)

    def editorial_notes(self) -> dict[str, list[dict[str, str]]]:
        return {
            label: [{"fase": item.phase, "título": item.title, "observação": item.observation.strip()[:600]}
                    for item in [choice for choice in self.choices
                                 if choice.approved == approved and choice.observation.strip()][-4:]]
            for label, approved in (("aceitos", True), ("rejeitados", False))
        }


def calibrate(weights: Weights, feedback: Feedback) -> Weights:
    if feedback.features is None:
        return weights
    values = feedback.features.model_dump()
    direction = 1 if feedback.approved else -1
    adjusted = {}
    for name, weight in weights.model_dump().items():
        value = values[name]
        # Rejeições de repetição/corte seco não são evidência contra intensidade da comunidade.
        factor = 0.5 if not feedback.approved and set(feedback.tags) & {"corte seco", "repetido"} else 1
        adjusted[name] = max(0.06, weight * exp(direction * 0.18 * factor * value)) if value is not None else weight
    total = sum(adjusted.values())
    return Weights(**{name: value / total for name, value in adjusted.items()})


class CalibrationStore:
    def __init__(self, directory: Path = CALIBRATION_DIR) -> None:
        self.directory = directory

    def _read(self) -> History:
        path = self.directory / "history.json"
        return History.model_validate_json(path.read_bytes()) if path.is_file() else History()

    def _weights(self, history: History) -> Weights:
        path = self.directory / "weights.json"
        weights = Weights()
        for item in history.choices:
            weights = calibrate(weights, item)
        encoded = weights.model_dump_json(indent=2) + "\n"
        if not path.is_file() or path.read_text(encoding="utf-8") != encoded:
            atomic_write_text(path, encoded)
        return weights

    def load(self) -> tuple[Weights, History]:
        self.directory.mkdir(parents=True, exist_ok=True)
        with FileLock(str(self.directory / "feedback.lock"), timeout=4):
            history = self._read()
            return self._weights(history), history

    def record(self, item: Feedback) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        with FileLock(str(self.directory / "feedback.lock"), timeout=4):
            history = self._read()
            history.choices = [old for old in history.choices if old.clip_id != item.clip_id] + [item]
            atomic_write_text(self.directory / "history.json", history.model_dump_json(indent=2) + "\n")
            self._weights(history)

    def remove_rejection(self, clip_id: str) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        with FileLock(str(self.directory / "feedback.lock"), timeout=4):
            history = self._read()
            history.choices = [item for item in history.choices if item.clip_id != clip_id or item.approved]
            atomic_write_text(self.directory / "history.json", history.model_dump_json(indent=2) + "\n")
            self._weights(history)
