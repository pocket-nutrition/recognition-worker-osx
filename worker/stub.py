"""Stub mode: deterministic outcomes for App Review and integration tests, no models.

The stub replaces only the slow stages (speech-to-text, extraction, vision). Everything else is the real
worker: claim, progress, the public ingredient search for candidates, sealing, `PUT /v1/drop`, complete.

- a photo's dominant colour picks a case (each pixel counts for the nearest configured colour);
- a clip's duration picks a case (the first bucket whose `max_s` is above it; the last bucket has none).

Colours, thresholds, delays, texts, queries and quantities all come from the YAML file named by
`WORKER_STUB_CONFIG` (`stub/cases.yaml` in the image). Nothing about food is decided in code: candidates
come from the search, like the real worker's.
"""

import asyncio
import logging
import tempfile
import wave
from collections import Counter
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from worker.config import Settings
from worker.pipeline import SafeFailure, Steps
from worker.resolve import resolve
from worker.schemas import Extraction, SpokenItem
from worker.stt import to_wav
from worker.vision import sample_rgb

log = logging.getLogger(__name__)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Case(_Strict):
    # Shown to the user as the transcript (audio) or the photo description.
    text: str = Field(default="", max_length=500)
    items: list[SpokenItem] = Field(default_factory=list, max_length=20)
    # Set for a failure: the ticket ends `failed` with this fixed reason (never user content).
    error: str | None = Field(default=None, min_length=1, max_length=200)

    @model_validator(mode="after")
    def _error_or_result(self) -> "Case":
        if self.error and (self.items or self.text):
            raise ValueError("a failure case has an error only")
        return self


class Colour(_Strict):
    name: str
    rgb: tuple[int, int, int]
    case: str

    @model_validator(mode="after")
    def _channels(self) -> "Colour":
        if not all(0 <= c <= 255 for c in self.rgb):
            raise ValueError("rgb channels are 0 to 255")
        return self


class PhotoRules(_Strict):
    sample_px: int = Field(ge=1, le=256)
    colours: list[Colour] = Field(min_length=1)


class Bucket(_Strict):
    # The clip goes to the first bucket whose max_s is above its duration; the last bucket has no max_s.
    max_s: float | None = Field(default=None, gt=0)
    case: str


class AudioRules(_Strict):
    buckets: list[Bucket] = Field(min_length=1)

    @model_validator(mode="after")
    def _ordered(self) -> "AudioRules":
        bounds = [b.max_s for b in self.buckets]
        if bounds[-1] is not None or None in bounds[:-1]:
            raise ValueError("only the last bucket, and always it, has no max_s")
        if bounds[:-1] != sorted(bounds[:-1]):
            raise ValueError("buckets are ordered by max_s")
        return self


class Delays(_Strict):
    transcribing: float = Field(ge=0, le=60)
    extracting: float = Field(ge=0, le=60)


class StubConfig(_Strict):
    language: Literal["fr", "en"]
    delays_s: Delays
    photo: PhotoRules
    audio: AudioRules
    cases: dict[str, Case]

    @model_validator(mode="after")
    def _cases_exist_and_texts_are_distinct(self) -> "StubConfig":
        named = [c.case for c in self.photo.colours] + [b.case for b in self.audio.buckets]
        missing = sorted(set(named) - set(self.cases))
        if missing:
            raise ValueError(f"unknown cases: {missing}")
        # The extraction stage finds an audio case again by its transcript, so those must differ.
        texts = [self.cases[b.case].text for b in self.audio.buckets if not self.cases[b.case].error]
        if len(set(texts)) != len(set(b.case for b in self.audio.buckets if not self.cases[b.case].error)):
            raise ValueError("audio cases need distinct texts")
        if any(not t.strip() for t in texts):
            raise ValueError("an audio case that is not a failure needs a text (the transcript)")
        return self


def load_config(path: str) -> StubConfig:
    with open(path, encoding="utf-8") as f:
        return StubConfig.model_validate(yaml.safe_load(f))


def dominant_colour(pixels: bytes, colours: list[Colour]) -> Colour:
    """The configured colour that most pixels are nearest to (ties: the first listed)."""
    votes: Counter[int] = Counter()
    for i in range(0, len(pixels) - 2, 3):
        r, g, b = pixels[i], pixels[i + 1], pixels[i + 2]
        nearest = min(
            range(len(colours)),
            key=lambda k: (r - colours[k].rgb[0]) ** 2 + (g - colours[k].rgb[1]) ** 2 + (b - colours[k].rgb[2]) ** 2,
        )
        votes[nearest] += 1
    best = max(range(len(colours)), key=lambda k: (votes[k], -k))
    return colours[best]


def bucket_for(duration_s: float, buckets: list[Bucket]) -> Bucket:
    for bucket in buckets:
        if bucket.max_s is None or duration_s < bucket.max_s:
            return bucket
    return buckets[-1]


async def clip_duration(audio: bytes, settings: Settings) -> float:
    """Seconds of audio, from the decoded WAV (same ffmpeg sandbox as the real transcription)."""
    with tempfile.TemporaryDirectory(prefix="pn-worker-") as tmp:
        wav_path = await to_wav(audio, settings, tmp)
        with wave.open(str(wav_path), "rb") as wav:
            return wav.getnframes() / wav.getframerate()


class StubSteps(Steps):
    """Drop-in for `Steps`: same stages, deterministic answers from the config, real ingredient search."""

    def __init__(self, settings: Settings, config: StubConfig, duration=clip_duration, pixels=sample_rgb):
        self._settings = settings
        self._config = config
        self._by_text = {
            config.cases[b.case].text: config.cases[b.case] for b in config.audio.buckets if not config.cases[b.case].error
        }

        async def transcribe(audio: bytes) -> str:
            seconds = await duration(audio, settings)
            bucket = bucket_for(seconds, config.audio.buckets)
            log.info("stub audio: %.1f s -> %s", seconds, bucket.case)
            await asyncio.sleep(config.delays_s.transcribing)
            case = config.cases[bucket.case]
            if case.error:
                raise SafeFailure(case.error)
            return case.text

        async def extract(transcript: str) -> Extraction:
            await asyncio.sleep(config.delays_s.extracting)
            return self._extraction(self._by_text[transcript])

        async def see(image: bytes) -> tuple[str, Extraction]:
            colour = dominant_colour(await pixels(image, config.photo.sample_px, settings), config.photo.colours)
            log.info("stub photo: %s -> %s", colour.name, colour.case)
            await asyncio.sleep(config.delays_s.extracting)
            case = config.cases[colour.case]
            if case.error:
                raise SafeFailure(case.error)
            return case.text, self._extraction(case)

        self.transcribe = transcribe
        self.extract = extract
        self.see = see
        self.resolve = lambda extraction: resolve(extraction, settings)

    def _extraction(self, case: Case) -> Extraction:
        return Extraction(language=self._config.language, items=list(case.items))

    async def unready(self) -> str | None:
        return None  # no model to wait for


def build_steps(settings: Settings) -> Steps:
    """The steps for this worker's mode: the local models, or the stub and its config file."""
    if settings.mode == "stub":
        if not settings.stub_config or not Path(settings.stub_config).is_file():
            raise SystemExit("WORKER_MODE=stub needs WORKER_STUB_CONFIG, the path of the stub's YAML file")
        return StubSteps(settings, load_config(settings.stub_config))
    return Steps(settings)
