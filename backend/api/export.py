"""Transcript exporters (TXT, TXT with paragraph timestamps, SRT, VTT, JSON) and RFC 8187."""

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

DEFAULT_PARAGRAPH_PAUSE_THRESHOLD_SEC = 2.0
DEFAULT_MAX_PARAGRAPH_DURATION_SEC = 45.0
DEFAULT_MAX_PARAGRAPH_CHARS = 600


@dataclass(frozen=True, slots=True)
class ExportPayload:
    """Serialized transcript export ready to return as an HTTP response."""

    content: bytes
    media_type: str
    content_disposition: str


@dataclass(frozen=True, slots=True)
class TranscriptParagraph:
    """Grouped sequence of adjacent transcript segments forming one readable paragraph."""

    start: float
    end: float
    text: str


def format_hms_timestamp(seconds: float) -> str:
    """Format seconds as HH:MM:SS using rounded integer seconds and divmod."""
    total_sec = int(max(0, round(seconds)))
    hours, rem = divmod(total_sec, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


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


def build_content_disposition(
    original_filename: str,
    fmt: ExportFormat,
    *,
    timestamps: bool = False,
) -> str:
    """Build RFC 8187 Content-Disposition with ASCII fallback and UTF-8 percent-encoded filename."""
    cleaned = _CONTROL_OR_SLASH_RE.sub("", original_filename).strip()
    stem = Path(cleaned).stem.strip(". ") if cleaned else ""
    if not stem or stem == "[deleted]":
        stem = "transcript"

    suffix = "_timestamps" if (fmt == "txt" and timestamps) else ""
    ascii_fallback = f"transcript{suffix}.{fmt}"
    utf8_filename = f"{stem}{suffix}.{fmt}"
    encoded = quote(utf8_filename, safe="")
    return f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}'


def group_segments_into_paragraphs(
    segments: list[TranscriptSegment],
    *,
    pause_threshold_sec: float = DEFAULT_PARAGRAPH_PAUSE_THRESHOLD_SEC,
    max_paragraph_duration_sec: float = DEFAULT_MAX_PARAGRAPH_DURATION_SEC,
    max_paragraph_chars: int = DEFAULT_MAX_PARAGRAPH_CHARS,
) -> list[TranscriptParagraph]:
    """Group non-empty transcript segments into paragraphs using predictive boundary checks.

    Matches the exact algorithm in frontend/src/utils/paragraphs.ts so on-screen
    paragraph timestamps match downloaded .txt exports.
    """
    paragraphs: list[TranscriptParagraph] = []

    para_start: float | None = None
    para_end: float = 0.0
    para_parts: list[str] = []
    para_chars: int = 0

    for seg in segments:
        seg_text = seg.text.strip()
        if not seg_text:
            continue

        seg_start = max(0.0, seg.start)
        seg_end = max(seg_start, seg.end)

        if para_start is None:
            para_start = seg_start
            para_end = seg_end
            para_parts = [seg_text]
            para_chars = len(seg_text)
            continue

        pause_sec = max(0.0, seg_start - para_end)
        projected_end = max(para_end, seg_end)
        projected_duration = projected_end - para_start
        projected_chars = para_chars + 1 + len(seg_text)

        should_split = (
            pause_sec >= pause_threshold_sec
            or projected_duration > max_paragraph_duration_sec
            or projected_chars > max_paragraph_chars
        )

        if should_split:
            paragraphs.append(
                TranscriptParagraph(
                    start=para_start,
                    end=para_end,
                    text=" ".join(para_parts),
                ),
            )
            para_start = seg_start
            para_end = seg_end
            para_parts = [seg_text]
            para_chars = len(seg_text)
        else:
            para_end = projected_end
            para_parts.append(seg_text)
            para_chars = projected_chars

    if para_start is not None and para_parts:
        paragraphs.append(
            TranscriptParagraph(
                start=para_start,
                end=para_end,
                text=" ".join(para_parts),
            ),
        )

    return paragraphs


def render_txt(text: str | None, segments: list[TranscriptSegment]) -> str:
    """Render plain text transcript without timestamps."""
    if text is not None and text.strip():
        return text.strip() + "\n"
    if not segments:
        return ""
    joined = " ".join(seg.text.strip() for seg in segments if seg.text.strip())
    return f"{joined}\n" if joined else ""


def render_txt_with_timestamps(text: str | None, segments: list[TranscriptSegment]) -> str:
    """Render plain text transcript grouped into timestamped paragraphs."""
    paragraphs = group_segments_into_paragraphs(segments)
    if paragraphs:
        blocks = [
            f"[{format_hms_timestamp(para.start)} - {format_hms_timestamp(para.end)}]\n{para.text}"
            for para in paragraphs
        ]
        return "\n\n".join(blocks) + "\n"

    stripped_text = text.strip() if text is not None else ""
    if stripped_text:
        return f"[00:00:00 - 00:00:00]\n{stripped_text}\n"

    return ""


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
    timestamps: bool = False,
) -> ExportPayload:
    """Serialize a completed transcription job into the requested export format."""
    segments = [TranscriptSegment.model_validate(item) for item in (raw_segments or [])]
    disposition = build_content_disposition(
        original_filename,
        fmt,
        timestamps=timestamps,
    )

    if fmt == "txt":
        body = (
            render_txt_with_timestamps(text, segments)
            if timestamps
            else render_txt(text, segments)
        )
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