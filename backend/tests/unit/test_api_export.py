"""Unit tests for transcript exporters (TXT, SRT, VTT, JSON) and RFC 8187 headers."""

from __future__ import annotations

import json
import uuid
from urllib.parse import unquote

from backend.api.export import (
    build_content_disposition,
    export_transcript,
    format_srt_timestamp,
    format_vtt_timestamp,
)


def test_format_srt_and_vtt_timestamps_handles_boundaries_and_rounding() -> None:
    assert format_srt_timestamp(-1.5) == "00:00:00,000"
    assert format_srt_timestamp(0.0) == "00:00:00,000"
    assert format_srt_timestamp(65.432) == "00:01:05,432"
    # Rounding 59.9996s must roll over cleanly to 00:01:00,000 (not 00:00:59,1000).
    assert format_srt_timestamp(59.9996) == "00:01:00,000"
    assert format_srt_timestamp(3661.005) == "01:01:01,005"

    assert format_vtt_timestamp(-0.1) == "00:00:00.000"
    assert format_vtt_timestamp(59.9996) == "00:01:00.000"
    assert format_vtt_timestamp(3723.75) == "01:02:03.750"


def test_build_content_disposition_rfc8187_utf8_and_sanitization() -> None:
    # Cyrillic filename using Unicode escapes ("интервью 2026.mp4").
    cyrillic_name = "\u0438\u043d\u0442\u0435\u0440\u0432\u044c\u044e 2026.mp4"
    header = build_content_disposition(cyrillic_name, "srt")

    assert header.startswith('attachment; filename="transcript.srt"; filename*=UTF-8\'\'')
    encoded_part = header.split("filename*=UTF-8''", 1)[1]
    assert unquote(encoded_part) == "\u0438\u043d\u0442\u0435\u0440\u0432\u044c\u044e 2026.srt"

    # Scrubbed/control-character filenames fall back safely to "transcript.<ext>".
    deleted_header = build_content_disposition("[deleted]", "vtt")
    expected_vtt = 'attachment; filename="transcript.vtt"; filename*=UTF-8\'\'transcript.vtt'
    assert deleted_header == expected_vtt

    ctrl_header = build_content_disposition("\r\n\x00", "txt")
    assert ctrl_header == 'attachment; filename="transcript.txt"; filename*=UTF-8\'\'transcript.txt'


def test_export_transcript_txt_srt_vtt_json() -> None:
    job_id = uuid.uuid4()
    raw_segments = [
        {
            "id": 0,
            "start": 0.0,
            "end": 2.345,
            "text": " Hello world. ",
            "words": [
                {"start": 0.0, "end": 1.0, "word": "Hello", "probability": 0.98},
                {"start": 1.1, "end": 2.345, "word": "world.", "probability": 0.95},
            ],
        },
        {
            "id": 1,
            "start": 2.5,
            "end": 5.0,
            "text": "\u041f\u0440\u0438\u0432\u0435\u0442 \u043c\u0438\u0440!",
        },
    ]

    txt = export_transcript(
        fmt="txt",
        job_id=job_id,
        original_filename="call.wav",
        language="en",
        detected_language="en",
        language_probability=0.99,
        duration_sec=5.0,
        text="Hello world. \u041f\u0440\u0438\u0432\u0435\u0442 \u043c\u0438\u0440!",
        raw_segments=raw_segments,
    )
    assert txt.media_type == "text/plain; charset=utf-8"
    assert txt.content.decode("utf-8") == (
        "Hello world. \u041f\u0440\u0438\u0432\u0435\u0442 \u043c\u0438\u0440!\n"
    )

    srt = export_transcript(
        fmt="srt",
        job_id=job_id,
        original_filename="call.wav",
        language="en",
        detected_language="en",
        language_probability=0.99,
        duration_sec=5.0,
        text="Hello world.",
        raw_segments=raw_segments,
    )
    assert srt.media_type == "application/x-subrip; charset=utf-8"
    expected_srt = (
        "1\n"
        "00:00:00,000 --> 00:00:02,345\n"
        "Hello world.\n\n"
        "2\n"
        "00:00:02,500 --> 00:00:05,000\n"
        "\u041f\u0440\u0438\u0432\u0435\u0442 \u043c\u0438\u0440!\n"
    )
    assert srt.content.decode("utf-8") == expected_srt

    vtt = export_transcript(
        fmt="vtt",
        job_id=job_id,
        original_filename="call.wav",
        language="en",
        detected_language="en",
        language_probability=0.99,
        duration_sec=5.0,
        text="Hello world.",
        raw_segments=raw_segments,
    )
    assert vtt.media_type == "text/vtt; charset=utf-8"
    expected_vtt = (
        "WEBVTT\n\n"
        "00:00:00.000 --> 00:00:02.345\n"
        "Hello world.\n\n"
        "00:00:02.500 --> 00:00:05.000\n"
        "\u041f\u0440\u0438\u0432\u0435\u0442 \u043c\u0438\u0440!\n"
    )
    assert vtt.content.decode("utf-8") == expected_vtt

    json_export = export_transcript(
        fmt="json",
        job_id=job_id,
        original_filename="call.wav",
        language="en",
        detected_language="en",
        language_probability=0.99,
        duration_sec=5.0,
        text="Hello world.",
        raw_segments=raw_segments,
    )
    assert json_export.media_type == "application/json; charset=utf-8"
    parsed = json.loads(json_export.content.decode("utf-8"))
    assert parsed["job_id"] == str(job_id)
    assert parsed["detected_language"] == "en"
    assert len(parsed["segments"]) == 2
    assert parsed["segments"][0]["words"][0]["word"] == "Hello"


def test_export_txt_falls_back_to_segments_when_text_missing() -> None:
    exported = export_transcript(
        fmt="txt",
        job_id=uuid.uuid4(),
        original_filename="audio.ogg",
        language=None,
        detected_language="en",
        language_probability=0.9,
        duration_sec=3.0,
        text=None,
        raw_segments=[
            {"id": 0, "start": 0.0, "end": 1.5, "text": " First part. "},
            {"id": 1, "start": 1.5, "end": 3.0, "text": " Second part. "},
        ],
    )
    assert exported.content.decode("utf-8") == "First part. Second part.\n"