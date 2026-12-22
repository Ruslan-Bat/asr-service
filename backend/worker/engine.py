"""Pluggable ASREngine Protocol with Faster-Whisper (6 GB VRAM-safe) and Mock implementations."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from backend.shared.config import Settings
from backend.shared.logging import get_logger

logger = get_logger(__name__)

_MOCK_SLEEP_RE = re.compile(r"\bmock:sleep=(\d+(?:\.\d+)?)\b")
_OOM_MARKERS = (
    "out of memory",
    "cuda failed with error out of memory",
    "cublas_status_alloc_failed",
    "cudnn_status_alloc_failed",
)
_FP16_FAMILY_TYPES = frozenset({"int8_float16", "float16", "int8_bfloat16", "bfloat16"})
_AUTO_COMPUTE_PREFERENCE: tuple[str, ...] = ("int8_float16", "int8", "float16", "float32")


class CudaOomError(RuntimeError):
    """Raised when GPU inference runs out of CUDA memory."""


class TransientInferenceError(RuntimeError):
    """Raised on retryable runtime errors during inference."""


class PermanentInferenceError(RuntimeError):
    """Raised on non-retryable inference errors."""

    def __init__(self, error_code: str, error_message: str) -> None:
        super().__init__(error_message)
        self.error_code = error_code
        self.error_message = error_message


@dataclass(frozen=True, slots=True)
class TranscriptionResult:
    """Normalized output returned by any ASREngine implementation."""

    text: str
    segments: list[dict[str, Any]]
    detected_language: str | None
    language_probability: float | None


class ASREngine(Protocol):
    """Swappable synchronous inference engine interface (executed inside asyncio.to_thread)."""

    @property
    def is_loaded(self) -> bool: ...

    def load(self) -> None: ...

    def transcribe(
        self,
        wav_path: Path,
        *,
        language: str | None,
        vad_filter: bool,
        word_timestamps: bool,
        initial_prompt: str | None,
    ) -> TranscriptionResult: ...


def _is_cuda_oom_exception(exc: BaseException) -> bool:
    if exc.__class__.__name__ in {"OutOfMemoryError", "CudaOutOfMemoryError"}:
        return True
    msg = str(exc).lower()
    return any(marker in msg for marker in _OOM_MARKERS)


def resolve_cuda_compute_type(
    requested: str,
    supported_types: set[str] | frozenset[str] | None,
) -> str:
    """Resolve an effective CTranslate2 CUDA compute type with safe int8 fallback."""
    req = requested.strip().lower() or "int8_float16"
    if not supported_types:
        return "int8_float16" if req == "auto" else req

    normalized_supported = {item.strip().lower() for item in supported_types}

    if req == "auto":
        for candidate in _AUTO_COMPUTE_PREFERENCE:
            if candidate in normalized_supported:
                return candidate
        return sorted(normalized_supported)[0]

    if req in normalized_supported:
        return req

    if req in _FP16_FAMILY_TYPES and "int8" in normalized_supported:
        logger.warning(
            "asr_compute_type_fallback",
            requested=req,
            effective="int8",
            supported=sorted(normalized_supported),
        )
        return "int8"

    return req


class FasterWhisperEngine:
    """Faster-Whisper engine locked to task='transcribe' and tuned for ~6 GB VRAM GPUs."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._model: Any = None
        self._batched_pipeline: Any = None
        self._effective_compute_type: str = settings.asr_compute_type

    @property
    def is_loaded(self) -> bool:
        return self._model is not None and self._batched_pipeline is not None

    @property
    def effective_compute_type(self) -> str:
        """Compute type selected after probing GPU capabilities."""
        return self._effective_compute_type

    def load(self) -> None:
        """Load Faster-Whisper model and BatchedInferencePipeline into GPU memory."""
        import ctranslate2  # pyright: ignore[reportMissingImports]
        from faster_whisper import BatchedInferencePipeline, WhisperModel  # pyright: ignore[reportMissingImports]

        supported_types: set[str] | None = None
        try:
            supported_types = set(ctranslate2.get_supported_compute_types("cuda"))
        except Exception as exc:
            logger.warning("cuda_supported_compute_types_probe_failed", error=str(exc))

        effective_compute_type = resolve_cuda_compute_type(
            self._settings.asr_compute_type,
            supported_types,
        )
        self._effective_compute_type = effective_compute_type

        logger.info(
            "asr_model_loading",
            model_name=self._settings.asr_model_name,
            requested_compute_type=self._settings.asr_compute_type,
            effective_compute_type=effective_compute_type,
            batch_size=self._settings.asr_batch_size,
            beam_size=self._settings.asr_beam_size,
            cpu_threads=self._settings.asr_cpu_threads,
            offline=self._settings.hf_hub_offline,
        )
        self._model = WhisperModel(
            self._settings.asr_model_name,
            device="cuda",
            compute_type=effective_compute_type,
            cpu_threads=self._settings.asr_cpu_threads,
            num_workers=1,
            local_files_only=self._settings.hf_hub_offline,
        )
        self._batched_pipeline = BatchedInferencePipeline(model=self._model)
        logger.info(
            "asr_model_loaded",
            model_name=self._settings.asr_model_name,
            effective_compute_type=effective_compute_type,
        )

    def transcribe(
        self,
        wav_path: Path,
        *,
        language: str | None,
        vad_filter: bool,
        word_timestamps: bool,
        initial_prompt: str | None,
    ) -> TranscriptionResult:
        """Run inference and fully materialize the segment generator inside one thread call."""
        if not self.is_loaded:
            msg = "FasterWhisperEngine.load() must be called before transcribe()"
            raise RuntimeError(msg)

        try:
            if vad_filter:
                segments_iter, info = self._batched_pipeline.transcribe(
                    str(wav_path),
                    batch_size=self._settings.asr_batch_size,
                    beam_size=self._settings.asr_beam_size,
                    language=language,
                    task="transcribe",
                    vad_filter=True,
                    word_timestamps=word_timestamps,
                    initial_prompt=initial_prompt,
                )
            else:
                segments_iter, info = self._model.transcribe(
                    str(wav_path),
                    beam_size=self._settings.asr_beam_size,
                    condition_on_previous_text=self._settings.asr_condition_on_previous_text,
                    language=language,
                    task="transcribe",
                    vad_filter=False,
                    word_timestamps=word_timestamps,
                    initial_prompt=initial_prompt,
                )

            # Consume the entire generator inside the worker thread.
            raw_segments = list(segments_iter)
        except BaseException as exc:
            if _is_cuda_oom_exception(exc):
                raise CudaOomError(str(exc)) from exc
            raise

        serialized_segments: list[dict[str, Any]] = []
        text_parts: list[str] = []
        for idx, seg in enumerate(raw_segments):
            seg_text = str(getattr(seg, "text", "")).strip()
            if seg_text:
                text_parts.append(seg_text)

            seg_dict: dict[str, Any] = {
                "id": int(getattr(seg, "id", idx)),
                "start": float(getattr(seg, "start", 0.0)),
                "end": float(getattr(seg, "end", 0.0)),
                "text": seg_text,
            }
            if word_timestamps:
                raw_words = getattr(seg, "words", None) or []
                seg_dict["words"] = [
                    {
                        "start": float(getattr(word, "start", 0.0)),
                        "end": float(getattr(word, "end", 0.0)),
                        "word": str(getattr(word, "word", "")).strip(),
                        "probability": (
                            float(word.probability)
                            if getattr(word, "probability", None) is not None
                            else None
                        ),
                    }
                    for word in raw_words
                ]
            serialized_segments.append(seg_dict)

        detected_lang = getattr(info, "language", None)
        lang_prob = getattr(info, "language_probability", None)

        return TranscriptionResult(
            text=" ".join(text_parts).strip(),
            segments=serialized_segments,
            detected_language=str(detected_lang) if detected_lang is not None else language,
            language_probability=float(lang_prob) if lang_prob is not None else None,
        )


class MockASREngine:
    """Deterministic CPU mock engine supporting chaos directives in initial_prompt."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._loaded = False

    @property
    def is_loaded(self) -> bool:
        return self._loaded

    def load(self) -> None:
        self._loaded = True
        logger.info("mock_asr_engine_loaded")

    def transcribe(
        self,
        wav_path: Path,
        *,
        language: str | None,
        vad_filter: bool,
        word_timestamps: bool,
        initial_prompt: str | None,
    ) -> TranscriptionResult:
        if not self._loaded:
            msg = "MockASREngine.load() must be called before transcribe()"
            raise RuntimeError(msg)

        prompt = initial_prompt or ""
        sleep_match = _MOCK_SLEEP_RE.search(prompt)
        if sleep_match is not None:
            delay = float(sleep_match.group(1))
            if delay > 0:
                time.sleep(delay)

        if "mock:hang" in prompt:
            time.sleep(86_400.0)

        if "mock:oom" in prompt:
            raise CudaOomError("Simulated CUDA out of memory")

        if "mock:transient_error" in prompt:
            raise TransientInferenceError("Simulated transient inference error")

        if "mock:permanent_error" in prompt:
            raise PermanentInferenceError(
                "mock_permanent_error",
                "Simulated permanent inference error",
            )

        detected_lang = language or "en"
        sample_text = f"Mock transcript for {wav_path.name}"
        segment: dict[str, Any] = {
            "id": 0,
            "start": 0.0,
            "end": 1.0,
            "text": sample_text,
        }
        if word_timestamps:
            segment["words"] = [
                {"start": 0.0, "end": 0.3, "word": "Mock", "probability": 0.99},
                {"start": 0.3, "end": 0.65, "word": "transcript", "probability": 0.99},
                {"start": 0.65, "end": 1.0, "word": "for", "probability": 0.99},
            ]

        return TranscriptionResult(
            text=sample_text,
            segments=[segment],
            detected_language=detected_lang,
            language_probability=0.99,
        )


def create_asr_engine(settings: Settings) -> ASREngine:
    """Instantiate the configured ASREngine implementation."""
    if settings.asr_engine == "mock":
        return MockASREngine(settings)
    return FasterWhisperEngine(settings)