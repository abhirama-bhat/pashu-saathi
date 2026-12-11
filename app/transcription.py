from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
import unicodedata

from app.config import settings


class UnsupportedTranscriptionScriptError(ValueError):
    """Raised when transcription contains no letters in the requested script."""


@dataclass(frozen=True)
class VoiceTranscript:
    text: str
    review_reasons: tuple[str, ...] = ()


def _contains_kannada_letters(text: str) -> bool:
    return any(
        "\u0c80" <= char <= "\u0cff" and unicodedata.category(char).startswith("L")
        for char in text
    )


@lru_cache(maxsize=1)
def _whisper_model():
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise RuntimeError("Install the project requirements to enable local Whisper.") from exc

    settings.model_cache_path.mkdir(parents=True, exist_ok=True)
    return WhisperModel(
        settings.whisper_model,
        device=settings.whisper_device,
        compute_type=settings.whisper_compute_type,
        download_root=str(settings.model_cache_path),
        cpu_threads=8,
    )


def _transcribe(audio_path: Path, language: str, *, allow_count: bool) -> VoiceTranscript:
    """Transcribe locally. No speech API request is made."""
    model = _whisper_model()
    segments, info = model.transcribe(
        str(audio_path),
        language=language,
        task="transcribe",
        beam_size=3,
        vad_filter=True,
    )
    # A forced language makes language_probability 1.0. It says nothing
    # about the words. Use the decoder's own review thresholds instead.
    options = getattr(info, "transcription_options", None)
    parts = []
    reasons = set()
    for segment in segments:
        part = segment.text.strip()
        if not part:
            continue
        parts.append(part)
        if options is None:
            continue
        if options.log_prob_threshold is not None and segment.avg_logprob < options.log_prob_threshold:
            reasons.add("low_decoder_score")
        if options.compression_ratio_threshold is not None and segment.compression_ratio > options.compression_ratio_threshold:
            reasons.add("repetitive_output")
    transcript = " ".join(parts)
    review_reasons = tuple(sorted(reasons))
    if not transcript:
        raise ValueError("Whisper did not detect speech in this clip.")
    if allow_count:
        count = transcript.strip(" .,!?")
        if count and all(char in "0123456789೦೧೨೩೪೫೬೭೮೯" for char in count):
            return VoiceTranscript(count, review_reasons)
    if language == "kn":
        script_valid = _contains_kannada_letters(transcript)
    else:
        script_valid = any(char.isalpha() and unicodedata.name(char, "").startswith("LATIN ") for char in transcript)
    if not script_valid:
        raise UnsupportedTranscriptionScriptError(f"Whisper did not return text in the script for {language}.")
    return VoiceTranscript(transcript, review_reasons)


def transcribe_kannada(audio_path: Path, *, allow_count: bool = False) -> VoiceTranscript:
    return _transcribe(audio_path, "kn", allow_count=allow_count)


def transcribe_english(audio_path: Path, *, allow_count: bool = False) -> VoiceTranscript:
    return _transcribe(audio_path, "en", allow_count=allow_count)
