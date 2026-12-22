"""Benchmark ASR engine RTF, peak GPU VRAM, and Word Error Rate (WER)."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

from backend.shared.config import Settings
from backend.worker.engine import create_asr_engine
from backend.worker.media import prepare_audio_wav

_WORD_NORMALIZE_RE = re.compile(r"[^\w\s]", flags=re.UNICODE)


@dataclass(frozen=True, slots=True)
class SampleBenchmarkResult:
    """Metrics captured for a single benchmark audio sample."""

    audio_path: str
    audio_duration_sec: float
    inference_sec: float
    rtf: float
    peak_vram_mb: float | None
    wer: float | None
    detected_language: str | None
    hypothesis_chars: int


@dataclass(frozen=True, slots=True)
class BenchmarkSummary:
    """Aggregate benchmark report across all evaluated samples."""

    engine: str
    model_name: str
    compute_type: str
    batch_size: int
    beam_size: int
    vad_filter: bool
    samples_count: int
    total_audio_sec: float
    total_inference_sec: float
    overall_rtf: float
    peak_vram_mb: float | None
    corpus_wer: float | None
    samples: list[SampleBenchmarkResult]


def normalize_for_wer(text: str) -> list[str]:
    """Lowercase, strip punctuation, and split into whitespace tokens for WER."""
    cleaned = _WORD_NORMALIZE_RE.sub(" ", text.lower())
    return [tok for tok in cleaned.split() if tok]


def levenshtein_distance(ref_tokens: list[str], hyp_tokens: list[str]) -> int:
    """Compute word-level Levenshtein edit distance using O(min(N, M)) memory."""
    if not ref_tokens:
        return len(hyp_tokens)
    if not hyp_tokens:
        return len(ref_tokens)

    prev = list(range(len(hyp_tokens) + 1))
    for i, ref_word in enumerate(ref_tokens, start=1):
        curr = [i] + [0] * len(hyp_tokens)
        for j, hyp_word in enumerate(hyp_tokens, start=1):
            cost = 0 if ref_word == hyp_word else 1
            curr[j] = min(
                prev[j] + 1,
                curr[j - 1] + 1,
                prev[j - 1] + cost,
            )
        prev = curr
    return prev[-1]


def compute_wer(reference: str, hypothesis: str) -> tuple[float, int, int]:
    """Return (wer, edit_distance, reference_word_count)."""
    ref_tokens = normalize_for_wer(reference)
    hyp_tokens = normalize_for_wer(hypothesis)
    edits = levenshtein_distance(ref_tokens, hyp_tokens)
    if not ref_tokens:
        return (0.0 if not hyp_tokens else 1.0), edits, 0
    return edits / float(len(ref_tokens)), edits, len(ref_tokens)


class GpuVramSampler:
    """Background nvidia-smi poller that tracks peak VRAM usage in MiB without PyTorch."""

    def __init__(self, *, gpu_index: int = 0, interval_sec: float = 0.1) -> None:
        self._nvidia_smi = shutil.which("nvidia-smi")
        self._gpu_index = gpu_index
        self._interval_sec = interval_sec
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._peak_mb: float | None = None

    def _query_once(self) -> float | None:
        if self._nvidia_smi is None:
            return None
        try:
            proc = subprocess.run(  # noqa: S603
                [
                    self._nvidia_smi,
                    f"--id={self._gpu_index}",
                    "--query-gpu=memory.used",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None

        if proc.returncode != 0:
            return None
        first_line = proc.stdout.strip().splitlines()
        if not first_line:
            return None
        try:
            return float(first_line[0].strip())
        except ValueError:
            return None

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            reading = self._query_once()
            if reading is not None and (self._peak_mb is None or reading > self._peak_mb):
                self._peak_mb = reading
            self._stop_event.wait(self._interval_sec)

    def start(self) -> None:
        """Start background VRAM sampling if nvidia-smi is available."""
        if self._nvidia_smi is None:
            return
        self._stop_event.clear()
        initial = self._query_once()
        if initial is not None:
            self._peak_mb = initial
        self._thread = threading.Thread(target=self._poll_loop, daemon=True)
        self._thread.start()

    def stop(self) -> float | None:
        """Stop polling and return peak observed VRAM in MiB (or None if no GPU)."""
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        return self._peak_mb


def load_benchmark_manifest(manifest_path: Path) -> list[tuple[Path, str | None]]:
    """Load JSONL manifest lines of {'audio': '<path>', 'reference': '<optional text>'}."""
    entries: list[tuple[Path, str | None]] = []
    base_dir = manifest_path.parent
    for line_num, raw_line in enumerate(
        manifest_path.read_text(encoding="utf-8").splitlines(),
        start=1,
    ):
        stripped = raw_line.strip()
        if not stripped:
            continue
        item: dict[str, Any] = json.loads(stripped)
        audio_raw = item.get("audio")
        if not isinstance(audio_raw, str) or not audio_raw:
            msg = f"Manifest line {line_num} missing non-empty 'audio' path"
            raise ValueError(msg)
        audio_path = Path(audio_raw)
        if not audio_path.is_absolute():
            audio_path = (base_dir / audio_path).resolve()
        ref = item.get("reference")
        entries.append((audio_path, str(ref) if ref is not None else None))
    return entries


def discover_audio_files(audio_dir: Path) -> list[tuple[Path, str | None]]:
    """Collect audio/video files from a directory and pair optional sibling .txt references."""
    supported_suffixes = {
        ".wav",
        ".mp3",
        ".flac",
        ".ogg",
        ".m4a",
        ".mp4",
        ".mkv",
        ".webm",
        ".opus",
    }
    entries: list[tuple[Path, str | None]] = []
    for path in sorted(audio_dir.iterdir()):
        if not path.is_file() or path.suffix.lower() not in supported_suffixes:
            continue
        ref_txt = path.with_suffix(".txt")
        reference = ref_txt.read_text(encoding="utf-8").strip() if ref_txt.is_file() else None
        entries.append((path.resolve(), reference))
    return entries


async def run_benchmark(
    *,
    entries: list[tuple[Path, str | None]],
    engine_name: Literal["faster_whisper", "mock"],
    model_name: str,
    compute_type: str,
    batch_size: int,
    beam_size: int,
    condition_on_previous_text: bool,
    vad_filter: bool,
    language: str | None,
    word_timestamps: bool,
    gpu_index: int,
    warmup: bool,
) -> BenchmarkSummary:
    """Transcode and benchmark all entries, measuring RTF, peak VRAM, and corpus WER."""
    if not entries:
        msg = "No audio samples found to benchmark"
        raise ValueError(msg)

    settings = Settings(
        asr_engine=engine_name,
        asr_model_name=model_name,
        asr_compute_type=compute_type,
        asr_batch_size=batch_size,
        asr_beam_size=beam_size,
        asr_condition_on_previous_text=condition_on_previous_text,
    )
    engine = create_asr_engine(settings)
    engine.load()
    effective_compute = str(getattr(engine, "effective_compute_type", compute_type))

    sample_results: list[SampleBenchmarkResult] = []
    total_audio_sec = 0.0
    total_inference_sec = 0.0
    global_peak_vram: float | None = None
    total_wer_edits = 0
    total_wer_ref_words = 0

    with tempfile.TemporaryDirectory(prefix="asr_bench_") as tmp_dir:
        tmp_root = Path(tmp_dir)

        if warmup:
            first_src = entries[0][0]
            warmup_copy = tmp_root / "warmup_src"
            warmup_wav = tmp_root / "warmup.wav"
            shutil.copy2(first_src, warmup_copy)
            await prepare_audio_wav(warmup_copy, warmup_wav, settings=settings)
            engine.transcribe(
                warmup_wav,
                language=language,
                vad_filter=vad_filter,
                word_timestamps=word_timestamps,
                initial_prompt=None,
            )
            warmup_wav.unlink(missing_ok=True)

        for idx, (audio_path, reference) in enumerate(entries):
            src_copy = tmp_root / f"src_{idx}{audio_path.suffix}"
            wav_path = tmp_root / f"sample_{idx}.wav"
            shutil.copy2(audio_path, src_copy)
            audio_duration = await prepare_audio_wav(src_copy, wav_path, settings=settings)

            sampler = GpuVramSampler(gpu_index=gpu_index)
            sampler.start()
            t0 = time.perf_counter()
            result = engine.transcribe(
                wav_path,
                language=language,
                vad_filter=vad_filter,
                word_timestamps=word_timestamps,
                initial_prompt=None,
            )
            infer_sec = time.perf_counter() - t0
            sample_peak_vram = sampler.stop()
            wav_path.unlink(missing_ok=True)

            rtf = infer_sec / audio_duration if audio_duration > 0 else 0.0
            sample_wer: float | None = None
            if reference is not None:
                sample_wer, edits, ref_words = compute_wer(reference, result.text)
                total_wer_edits += edits
                total_wer_ref_words += ref_words

            if sample_peak_vram is not None and (
                global_peak_vram is None or sample_peak_vram > global_peak_vram
            ):
                global_peak_vram = sample_peak_vram

            total_audio_sec += audio_duration
            total_inference_sec += infer_sec

            sample_results.append(
                SampleBenchmarkResult(
                    audio_path=str(audio_path),
                    audio_duration_sec=round(audio_duration, 3),
                    inference_sec=round(infer_sec, 4),
                    rtf=round(rtf, 5),
                    peak_vram_mb=(
                        round(sample_peak_vram, 1) if sample_peak_vram is not None else None
                    ),
                    wer=round(sample_wer, 4) if sample_wer is not None else None,
                    detected_language=result.detected_language,
                    hypothesis_chars=len(result.text),
                ),
            )

    overall_rtf = total_inference_sec / total_audio_sec if total_audio_sec > 0 else 0.0
    corpus_wer = (
        round(total_wer_edits / float(total_wer_ref_words), 4)
        if total_wer_ref_words > 0
        else None
    )

    return BenchmarkSummary(
        engine=engine_name,
        model_name=model_name,
        compute_type=effective_compute,
        batch_size=batch_size,
        beam_size=beam_size,
        vad_filter=vad_filter,
        samples_count=len(sample_results),
        total_audio_sec=round(total_audio_sec, 3),
        total_inference_sec=round(total_inference_sec, 4),
        overall_rtf=round(overall_rtf, 5),
        peak_vram_mb=round(global_peak_vram, 1) if global_peak_vram is not None else None,
        corpus_wer=corpus_wer,
        samples=sample_results,
    )


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Measure ASR RTF, peak VRAM (MiB), and corpus WER.",
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--manifest",
        type=Path,
        help="Path to JSONL manifest with {'audio': ..., 'reference': ...} entries.",
    )
    source.add_argument(
        "--audio-dir",
        type=Path,
        help="Directory with audio/video files (and optional matching .txt reference files).",
    )
    parser.add_argument(
        "--engine",
        choices=("faster_whisper", "mock"),
        default="faster_whisper",
    )
    parser.add_argument("--model", default="large-v3-turbo")
    parser.add_argument("--compute-type", default="int8_float16")
    parser.add_argument("--batch-size", type=int, default=4)
    parser.add_argument("--beam-size", type=int, default=2)
    parser.add_argument("--condition-on-previous-text", action="store_true")
    parser.add_argument("--language", default=None)
    parser.add_argument("--no-vad-filter", action="store_true")
    parser.add_argument("--word-timestamps", action="store_true")
    parser.add_argument("--gpu-index", type=int, default=0)
    parser.add_argument("--warmup", action="store_true")
    parser.add_argument("--output-json", type=Path, default=None)
    return parser.parse_args()


def main() -> None:
    """CLI entry point for scripts/benchmark_asr.py."""
    args = _parse_args()
    entries = (
        load_benchmark_manifest(args.manifest)
        if args.manifest is not None
        else discover_audio_files(args.audio_dir)
    )
    summary = asyncio.run(
        run_benchmark(
            entries=entries,
            engine_name=args.engine,
            model_name=args.model,
            compute_type=args.compute_type,
            batch_size=args.batch_size,
            beam_size=args.beam_size,
            condition_on_previous_text=args.condition_on_previous_text,
            vad_filter=not args.no_vad_filter,
            language=args.language,
            word_timestamps=args.word_timestamps,
            gpu_index=args.gpu_index,
            warmup=args.warmup,
        ),
    )

    payload = json.dumps(asdict(summary), ensure_ascii=False, indent=2)
    if args.output_json is not None:
        args.output_json.write_text(payload + "\n", encoding="utf-8")
    print(payload)


if __name__ == "__main__":
    main()