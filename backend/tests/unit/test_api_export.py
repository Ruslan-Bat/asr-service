"""Unit tests for transcript exporters (TXT, timestamped TXT, SRT, VTT, JSON) and RFC 8187."""

from __future__ import annotations

import json
import uuid
from urllib.parse import unquote

from backend.api.export import (
    build_content_disposition,
    export_transcript,
    format_hms_timestamp,
    format_srt_timestamp,
    format_vtt_timestamp,
    group_segments_into_paragraphs,
    render_txt_with_timestamps,
)
from backend.shared.schemas import TranscriptSegment


def test_format_hms_timestamp_rounding_and_boundaries() -> None:
    assert format_hms_timestamp(-5.0) == "00:00:00"
    assert format_hms_timestamp(0.0) == "00:00:00"
    assert format_hms_timestamp(59.4) == "00:00:59"
    # 59.9 rounds to 60s -> must roll over cleanly to 00:01:00, never 00:00:60.
    assert format_hms_timestamp(59.9) == "00:01:00"
    assert format_hms_timestamp(3599.6) == "01:00:00"
    assert format_hms_timestamp(3661.2) == "01:01:01"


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

    # timestamps=True applies _timestamps suffix ONLY to txt exports.
    ts_txt = build_content_disposition(cyrillic_name, "txt", timestamps=True)
    assert ts_txt.startswith(
        'attachment; filename="transcript_timestamps.txt"; filename*=UTF-8\'\''
    )
    ts_encoded = ts_txt.split("filename*=UTF-8''", 1)[1]
    assert (
        unquote(ts_encoded)
        == "\u0438\u043d\u0442\u0435\u0440\u0432\u044c\u044e 2026_timestamps.txt"
    )

    plain_txt = build_content_disposition(cyrillic_name, "txt", timestamps=False)
    assert plain_txt.startswith('attachment; filename="transcript.txt"; filename*=UTF-8\'\'')

    ts_srt = build_content_disposition(cyrillic_name, "srt", timestamps=True)
    assert ts_srt == header

    # Scrubbed/control-character filenames fall back safely to "transcript.<ext>".
    deleted_header = build_content_disposition("[deleted]", "vtt")
    assert deleted_header == (
        'attachment; filename="transcript.vtt"; filename*=UTF-8\'\'transcript.vtt'
    )
    ctrl_header = build_content_disposition("\r\n\x00", "txt")
    assert ctrl_header == 'attachment; filename="transcript.txt"; filename*=UTF-8\'\'transcript.txt'


def test_group_segments_into_paragraphs_pause_duration_chars_and_overlaps() -> None:
    # 1. Filters blank segments, merges short pauses, and handles overlapping timestamps.
    overlapping = [
        TranscriptSegment(id=0, start=0.0, end=10.0, text=" First sentence. "),
        TranscriptSegment(id=1, start=10.1, end=10.5, text="   "),
        TranscriptSegment(id=2, start=9.5, end=12.0, text="Overlapping start."),
        TranscriptSegment(id=3, start=11.0, end=11.5, text="Nested inside prev."),
        TranscriptSegment(id=4, start=14.0, end=18.0, text="After 2s pause."),
    ]
    paras = group_segments_into_paragraphs(overlapping)
    assert len(paras) == 2
    assert paras[0].start == 0.0
    assert paras[0].end == 12.0
    assert paras[0].text == "First sentence. Overlapping start. Nested inside prev."
    assert paras[1].start == 14.0
    assert paras[1].end == 18.0
    assert paras[1].text == "After 2s pause."

    # 2. Predictive duration check: adding seg2 would make duration 46s > 45s -> split BEFORE seg2.
    duration_split = [
        TranscriptSegment(id=0, start=0.0, end=30.0, text="Part one."),
        TranscriptSegment(id=1, start=30.5, end=46.0, text="Part two pushes over 45s."),
    ]
    dur_paras = group_segments_into_paragraphs(duration_split)
    assert len(dur_paras) == 2
    assert dur_paras[0].start == 0.0
    assert dur_paras[0].end == 30.0
    assert dur_paras[1].start == 30.5
    assert dur_paras[1].end == 46.0

    # 3. Predictive char-length check: len(para) + 1 + len(seg) > 600 -> split BEFORE seg2.
    chars_split = [
        TranscriptSegment(id=0, start=0.0, end=5.0, text="a" * 400),
        TranscriptSegment(id=1, start=5.5, end=10.0, text="b" * 200),  # 400 + 1 + 200 = 601 > 600
    ]
    char_paras = group_segments_into_paragraphs(chars_split)
    assert len(char_paras) == 2
    assert char_paras[0].text == "a" * 400
    assert char_paras[1].text == "b" * 200

    # 4. Single oversized segment (>600 chars and >45s) stays intact in its own paragraph.
    oversized = [
        TranscriptSegment(id=0, start=0.0, end=60.0, text="x" * 750),
        TranscriptSegment(id=1, start=60.2, end=62.0, text="Next short."),
    ]
    over_paras = group_segments_into_paragraphs(oversized)
    assert len(over_paras) == 2
    assert over_paras[0].start == 0.0
    assert over_paras[0].end == 60.0
    assert over_paras[0].text == "x" * 750
    assert over_paras[1].text == "Next short."


def test_render_txt_with_timestamps_formatting_and_empty_cases() -> None:
    segments = [
        TranscriptSegment(id=0, start=0.0, end=8.2, text="Hello world."),
        TranscriptSegment(id=1, start=8.8, end=18.4, text="Second sentence."),
        TranscriptSegment(id=2, start=21.0, end=59.9, text="New paragraph after pause."),
    ]
    rendered = render_txt_with_timestamps("ignored when segments present", segments)
    expected = (
        "[00:00:00 - 00:00:18]\n"
        "Hello world. Second sentence.\n\n"
        "[00:00:21 - 00:01:00]\n"
        "New paragraph after pause.\n"
    )
    assert rendered == expected

    # Empty segments + non-empty result_text -> single [00:00:00 - 00:00:00] block.
    assert (
        render_txt_with_timestamps("  Fallback transcript text.  ", [])
        == "[00:00:00 - 00:00:00]\nFallback transcript text.\n"
    )

    # Completely empty speech (no segments, empty/None text) -> empty string "".
    assert render_txt_with_timestamps("", []) == ""
    assert render_txt_with_timestamps("   ", []) == ""
    assert render_txt_with_timestamps(None, []) == ""
    assert (
        render_txt_with_timestamps(
            "   ",
            [TranscriptSegment(id=0, start=0.0, end=1.0, text="   ")],
        )
        == ""
    )


def test_export_transcript_txt_srt_vtt_json_and_timestamped_txt() -> None:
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
            "start": 5.0,
            "end": 8.0,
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
        duration_sec=8.0,
        text="Hello world. \u041f\u0440\u0438\u0432\u0435\u0442 \u043c\u0438\u0440!",
        raw_segments=raw_segments,
    )
    assert txt.media_type == "text/plain; charset=utf-8"
    assert 'filename="transcript.txt"' in txt.content_disposition
    assert txt.content.decode("utf-8") == (
        "Hello world. \u041f\u0440\u0438\u0432\u0435\u0442 \u043c\u0438\u0440!\n"
    )

    txt_ts = export_transcript(
        fmt="txt",
        job_id=job_id,
        original_filename="call.wav",
        language="en",
        detected_language="en",
        language_probability=0.99,
        duration_sec=8.0,
        text="Hello world. \u041f\u0440\u0438\u0432\u0435\u0442 \u043c\u0438\u0440!",
        raw_segments=raw_segments,
        timestamps=True,
    )
    assert txt_ts.media_type == "text/plain; charset=utf-8"
    assert 'filename="transcript_timestamps.txt"' in txt_ts.content_disposition
    assert "filename*=UTF-8''call_timestamps.txt" in txt_ts.content_disposition
    assert txt_ts.content.decode("utf-8") == (
        "[00:00:00 - 00:00:02]\n"
        "Hello world.\n\n"
        "[00:00:05 - 00:00:08]\n"
        "\u041f\u0440\u0438\u0432\u0435\u0442 \u043c\u0438\u0440!\n"
    )

    srt = export_transcript(
        fmt="srt",
        job_id=job_id,
        original_filename="call.wav",
        language="en",
        detected_language="en",
        language_probability=0.99,
        duration_sec=8.0,
        text="Hello world.",
        raw_segments=raw_segments,
    )
    assert srt.media_type == "application/x-subrip; charset=utf-8"
    expected_srt = (
        "1\n"
        "00:00:00,000 --> 00:00:02,345\n"
        "Hello world.\n\n"
        "2\n"
        "00:00:05,000 --> 00:00:08,000\n"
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
        duration_sec=8.0,
        text="Hello world.",
        raw_segments=raw_segments,
    )
    assert vtt.media_type == "text/vtt; charset=utf-8"
    expected_vtt = (
        "WEBVTT\n\n"
        "00:00:00.000 --> 00:00:02.345\n"
        "Hello world.\n\n"
        "00:00:05.000 --> 00:00:08.000\n"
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
        duration_sec=8.0,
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