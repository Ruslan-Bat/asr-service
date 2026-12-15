"""Transcript exporters (TXT, SRT, VTT, JSON) and RFC 8187 Content-Disposition builder."""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from backend.shared.schemas import ExportFormat, TranscriptSegment

_CONTROL_OR_SLASH_RE = re.compile(r"[\x00-\x1f\x7f/\\]")


@dataclass(frozen=True, slots=True)
class ExportPayload:
    """Serialized transcript export ready to return as an HTTP response."""

    content: bytes
    media_type: str
    content_disposition: str


def format_srt_timestamp(seconds: float) -> str:
    """Format seconds as SRT timestamp HH:MM:SS,mmm without rounding overflow."""
    total_ms = round(max(0.0, seconds) * 1000)
    hours, rem = divmod(total_ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def format_vtt_timestamp(seconds: float) -> str:
    """Format seconds as WebVTT timestamp HH:MM:SS.mmm without rounding overflow."""
    total_ms = round(max(0.0, seconds) * 1000)
    hours, rem = divmod(total_ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{ms:03d}"


def build_content_disposition(original_filename: str, fmt: ExportFormat) -> str:
    """Build RFC 8187 Content-Disposition with ASCII fallback and UTF-8 percent-encoded filename."""
    cleaned = _CONTROL_OR_SLASH_RE.sub("", original_filename).strip()
    stem = Path(cleaned).stem.strip(". ") if cleaned else ""
    if not stem or stem == "[deleted]":
        stem = "transcript"
    utf8_filename = f"{stem}.{fmt}"
    encoded = quote(utf8_filename, safe="")
    return f'attachment; filename="transcript.{fmt}"; filename*=UTF-8\'\'{encoded}'


def render_txt(text: str | None, segments: list[TranscriptSegment]) -> str:
    """Render plain text transcript."""
    if text is not None and text.strip():
        return text.strip() + "\n"
    if not segments:
        return ""
    return " ".join(seg.text.strip() for seg in segments if seg.text.strip()) + "\n"


def render_srt(segments: list[TranscriptSegment]) -> str:
    """Render SubRip (.srt) subtitle file."""
    blocks: list[str] = []
    for idx, seg in enumerate(segments, start=1):
        start_ts = format_srt_timestamp(seg.start)
        end_ts = format_srt_timestamp(max(seg.end, seg.start))
        body = seg.text.strip()
        blocks.append(f"{idx}\n{start_ts} --> {end_ts}\n{body}")
    if not blocks:
        return ""
    return "\n\n".join(blocks) + "\n"


def render_vtt(segments: list[TranscriptSegment]) -> str:
    """Render WebVTT (.vtt) subtitle file."""
    blocks: list[str] = ["WEBVTT"]
    for seg in segments:
        start_ts = format_vtt_timestamp(seg.start)
        end_ts = format_vtt_timestamp(max(seg.end, seg.start))
        body = seg.text.strip()
        blocks.append(f"{start_ts} --> {end_ts}\n{body}")
    return "\n\n".join(blocks) + "\n"


def render_json(
    *,
    job_id: uuid.UUID,
    language: str | None,
    detected_language: str | None,
    language_probability: float | None,
    duration_sec: float | None,
    text: str | None,
    segments: list[TranscriptSegment],
) -> str:
    """Render structured JSON transcript export."""
    payload: dict[str, Any] = {
        "job_id": str(job_id),
        "language": language,
        "detected_language": detected_language,
        "language_probability": language_probability,
        "duration_sec": duration_sec,
        "text": text,
        "segments": [seg.model_dump(mode="json") for seg in segments],
    }
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def export_transcript(
    *,
    fmt: ExportFormat,
    job_id: uuid.UUID,
    original_filename: str,
    language: str | None,
    detected_language: str | None,
    language_probability: float | None,
    duration_sec: float | None,
    text: str | None,
    raw_segments: list[dict[str, Any]] | None,
) -> ExportPayload:
    """Serialize a completed transcription job into the requested export format."""
    segments = [TranscriptSegment.model_validate(item) for item in (raw_segments or [])]
    disposition = build_content_disposition(original_filename, fmt)

    if fmt == "txt":
        body = render_txt(text, segments)
        media_type = "text/plain; charset=utf-8"
    elif fmt == "srt":
        body = render_srt(segments)
        media_type = "application/x-subrip; charset=utf-8"
    elif fmt == "vtt":
        body = render_vtt(segments)
        media_type = "text/vtt; charset=utf-8"
    else:
        body = render_json(
            job_id=job_id,
            language=language,
            detected_language=detected_language,
            language_probability=language_probability,
            duration_sec=duration_sec,
            text=text,
            segments=segments,
        )
        media_type = "application/json; charset=utf-8"

    return ExportPayload(
        content=body.encode("utf-8"),
        media_type=media_type,
        content_disposition=disposition,
    )