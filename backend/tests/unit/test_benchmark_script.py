"""Unit tests for WER calculation and manifest/directory loaders in scripts/benchmark_asr.py."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.benchmark_asr import (
    compute_wer,
    discover_audio_files,
    levenshtein_distance,
    load_benchmark_manifest,
    normalize_for_wer,
)


def test_wer_normalization_and_levenshtein() -> None:
    assert normalize_for_wer("Hello, World!  2026.") == ["hello", "world", "2026"]
    assert levenshtein_distance(["a", "b", "c"], ["a", "x", "c"]) == 1

    wer_exact, edits_exact, ref_len_exact = compute_wer("Hello, world!", "hello world")
    assert wer_exact == 0.0
    assert edits_exact == 0
    assert ref_len_exact == 2

    wer_half, edits_half, ref_len_half = compute_wer("one two three four", "one two five six")
    assert wer_half == pytest.approx(0.5)
    assert edits_half == 2
    assert ref_len_half == 4


def test_load_benchmark_manifest_and_discover_audio_files(tmp_path: Path) -> None:
    wav_1 = tmp_path / "01.wav"
    wav_1.write_bytes(b"RIFF")
    (tmp_path / "01.txt").write_text("reference one", encoding="utf-8")

    mp3_2 = tmp_path / "02.mp3"
    mp3_2.write_bytes(b"ID3")

    ignored = tmp_path / "notes.md"
    ignored.write_text("ignore me", encoding="utf-8")

    discovered = discover_audio_files(tmp_path)
    assert discovered == [
        (wav_1.resolve(), "reference one"),
        (mp3_2.resolve(), None),
    ]

    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text(
        "\n".join(
            [
                json.dumps({"audio": "01.wav", "reference": "hello"}),
                json.dumps({"audio": str(mp3_2)}),
            ],
        )
        + "\n",
        encoding="utf-8",
    )
    loaded = load_benchmark_manifest(manifest)
    assert loaded == [
        (wav_1.resolve(), "hello"),
        (mp3_2.resolve(), None),
    ]