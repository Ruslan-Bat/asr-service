"""Unit tests for FasterWhisperEngine (compute fallback, beam_size, VAD, OOM) and Mock."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from backend.shared.config import Settings
from backend.worker.engine import (
    CudaOomError,
    FasterWhisperEngine,
    MockASREngine,
    PermanentInferenceError,
    TransientInferenceError,
    create_asr_engine,
    resolve_cuda_compute_type,
)


@dataclass
class _FakeWord:
    start: float
    end: float
    word: str
    probability: float


@dataclass
class _FakeSegment:
    id: int
    start: float
    end: float
    text: str
    words: list[_FakeWord] | None = None


@dataclass
class _FakeInfo:
    language: str
    language_probability: float


class _FakeModel:
    def __init__(self, *, raise_oom: bool = False) -> None:
        self.calls: list[dict[str, Any]] = []
        self.generator_exhausted = False
        self.generator_thread_ids: list[int] = []
        self._raise_oom = raise_oom

    def transcribe(self, audio: str, **kwargs: Any) -> tuple[Iterator[_FakeSegment], _FakeInfo]:
        self.calls.append({"audio": audio, **kwargs})
        if self._raise_oom:
            raise RuntimeError("CUDA failed with error out of memory")

        def _gen() -> Iterator[_FakeSegment]:
            self.generator_thread_ids.append(threading.get_ident())
            yield _FakeSegment(
                id=0,
                start=0.0,
                end=1.2,
                text=" Direct model call ",
                words=[_FakeWord(0.0, 0.5, "Direct", 0.99)],
            )
            self.generator_exhausted = True

        return _gen(), _FakeInfo(language="en", language_probability=0.97)


class _FakeBatchedPipeline:
    def __init__(self, *, raise_oom_mid_stream: bool = False) -> None:
        self.calls: list[dict[str, Any]] = []
        self.generator_exhausted = False
        self.generator_thread_ids: list[int] = []
        self._raise_oom_mid_stream = raise_oom_mid_stream

    def transcribe(self, audio: str, **kwargs: Any) -> tuple[Iterator[_FakeSegment], _FakeInfo]:
        self.calls.append({"audio": audio, **kwargs})

        def _gen() -> Iterator[_FakeSegment]:
            self.generator_thread_ids.append(threading.get_ident())
            yield _FakeSegment(id=0, start=0.0, end=1.0, text=" First ")
            if self._raise_oom_mid_stream:
                raise RuntimeError("CUBLAS_STATUS_ALLOC_FAILED: out of memory")
            yield _FakeSegment(id=1, start=1.0, end=2.0, text=" second. ")
            self.generator_exhausted = True

        return _gen(), _FakeInfo(language="ru", language_probability=0.95)


def test_resolve_cuda_compute_type_supports_modern_and_legacy_gpus() -> None:
    modern_gpu = {"int8", "int8_float16", "float16", "float32"}
    legacy_gpu = {"int8", "float32"}

    assert resolve_cuda_compute_type("int8_float16", modern_gpu) == "int8_float16"
    assert resolve_cuda_compute_type("auto", modern_gpu) == "int8_float16"

    # Older 6 GB GPUs without efficient FP16 fall back automatically to int8.
    assert resolve_cuda_compute_type("int8_float16", legacy_gpu) == "int8"
    assert resolve_cuda_compute_type("float16", legacy_gpu) == "int8"
    assert resolve_cuda_compute_type("auto", legacy_gpu) == "int8"

    # Unknown probe result preserves explicit value and defaults auto -> int8_float16.
    assert resolve_cuda_compute_type("int8", None) == "int8"
    assert resolve_cuda_compute_type("auto", None) == "int8_float16"


async def test_faster_whisper_vad_true_consumes_generator_inside_to_thread(tmp_path: Path) -> None:
    settings = Settings(asr_engine="faster_whisper", asr_batch_size=4, asr_beam_size=2)
    engine = FasterWhisperEngine(settings)
    fake_model = _FakeModel()
    fake_pipeline = _FakeBatchedPipeline()
    engine._model = fake_model
    engine._batched_pipeline = fake_pipeline

    main_thread_id = threading.get_ident()
    wav_path = tmp_path / "audio.wav"
    wav_path.write_bytes(b"wav")

    result = await asyncio.to_thread(
        engine.transcribe,
        wav_path,
        language="ru",
        vad_filter=True,
        word_timestamps=False,
        initial_prompt="domain terms",
    )

    assert fake_pipeline.generator_exhausted is True
    assert fake_pipeline.generator_thread_ids
    assert fake_pipeline.generator_thread_ids[0] != main_thread_id
    assert len(fake_pipeline.calls) == 1
    assert fake_model.calls == []

    call = fake_pipeline.calls[0]
    assert call["batch_size"] == 4
    assert call["beam_size"] == 2
    assert "condition_on_previous_text" not in call
    assert call["task"] == "transcribe"
    assert call["vad_filter"] is True
    assert call["language"] == "ru"
    assert call["initial_prompt"] == "domain terms"
    assert result.text == "First second."
    assert result.detected_language == "ru"
    assert len(result.segments) == 2


def test_faster_whisper_vad_false_uses_direct_model_with_beam_and_no_prev_text(
    tmp_path: Path,
) -> None:
    settings = Settings(
        asr_engine="faster_whisper",
        asr_beam_size=2,
        asr_condition_on_previous_text=False,
    )
    engine = FasterWhisperEngine(settings)
    fake_model = _FakeModel()
    fake_pipeline = _FakeBatchedPipeline()
    engine._model = fake_model
    engine._batched_pipeline = fake_pipeline

    result = engine.transcribe(
        tmp_path / "audio.wav",
        language=None,
        vad_filter=False,
        word_timestamps=True,
        initial_prompt=None,
    )

    assert fake_pipeline.calls == []
    assert len(fake_model.calls) == 1
    assert fake_model.generator_exhausted is True
    assert fake_model.calls[0]["task"] == "transcribe"
    assert fake_model.calls[0]["beam_size"] == 2
    assert fake_model.calls[0]["condition_on_previous_text"] is False
    assert fake_model.calls[0]["vad_filter"] is False
    assert fake_model.calls[0]["word_timestamps"] is True
    assert result.text == "Direct model call"
    assert result.segments[0]["words"][0]["word"] == "Direct"


def test_faster_whisper_converts_cuda_oom_during_generator_consumption(tmp_path: Path) -> None:
    engine = FasterWhisperEngine(Settings(asr_engine="faster_whisper"))
    engine._model = _FakeModel(raise_oom=True)
    engine._batched_pipeline = _FakeBatchedPipeline(raise_oom_mid_stream=True)

    with pytest.raises(CudaOomError):
        engine.transcribe(
            tmp_path / "a.wav",
            language="en",
            vad_filter=True,
            word_timestamps=False,
            initial_prompt=None,
        )

    with pytest.raises(CudaOomError):
        engine.transcribe(
            tmp_path / "a.wav",
            language="en",
            vad_filter=False,
            word_timestamps=False,
            initial_prompt=None,
        )


def test_mock_asr_engine_directives_and_factory(tmp_path: Path) -> None:
    engine = create_asr_engine(Settings(asr_engine="mock"))
    assert isinstance(engine, MockASREngine)
    assert engine.is_loaded is False
    engine.load()
    assert engine.is_loaded is True

    wav_path = tmp_path / "audio.wav"
    wav_path.write_bytes(b"wav")

    start = time.monotonic()
    res = engine.transcribe(
        wav_path,
        language="fr",
        vad_filter=True,
        word_timestamps=True,
        initial_prompt="mock:sleep=0.05",
    )
    assert (time.monotonic() - start) >= 0.04
    assert res.detected_language == "fr"
    assert "audio.wav" in res.text
    assert "words" in res.segments[0]

    with pytest.raises(CudaOomError):
        engine.transcribe(
            wav_path,
            language="en",
            vad_filter=True,
            word_timestamps=False,
            initial_prompt="mock:oom",
        )

    with pytest.raises(TransientInferenceError):
        engine.transcribe(
            wav_path,
            language="en",
            vad_filter=True,
            word_timestamps=False,
            initial_prompt="mock:transient_error",
        )

    with pytest.raises(PermanentInferenceError) as exc_perm:
        engine.transcribe(
            wav_path,
            language="en",
            vad_filter=True,
            word_timestamps=False,
            initial_prompt="mock:permanent_error",
        )
    assert exc_perm.value.error_code == "mock_permanent_error"