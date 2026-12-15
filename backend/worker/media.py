"""Hardened ffprobe/ffmpeg media inspection, transcoding, and stdlib WAV duration checks."""

from __future__ import annotations

import asyncio
import contextlib
import json
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from backend.shared.config import Settings

SUBPROCESS_SAFE_ENV: dict[str, str] = {"PATH": "/usr/bin:/bin"}

ALLOWED_FFPROBE_FORMATS: frozenset[str] = frozenset(
    {
        "mov",
        "mp4",
        "m4a",
        "3gp",
        "3g2",
        "mj2",
        "matroska",
        "webm",
        "mp3",
        "wav",
        "ogg",
        "flac",
        "aac",
        "asf",
        "avi",
        "mpegts",
        "mpeg",
        "aiff",
        "amr",
        "caf",
        "opus",
    },
)

DURATION_TOLERANCE_SEC = 0.5


class MediaProcessingError(Exception):
    """Permanent media validation or transcoding error."""

    def __init__(self, error_code: str, error_message: str) -> None:
        super().__init__(error_message)
        self.error_code = error_code
        self.error_message = error_message


@dataclass(frozen=True, slots=True)
class ProbedMedia:
    """Validated media metadata returned by ffprobe."""

    demuxer: str
    format_tokens: tuple[str, ...]
    audio_stream_count: int


def validate_ffprobe_format_name(format_name: str) -> tuple[str, tuple[str, ...]]:
    """Split comma-delimited ffprobe format_name and require ALL tokens to be allowlisted."""
    tokens = tuple(token.strip().lower() for token in format_name.split(",") if token.strip())
    if not tokens:
        raise MediaProcessingError(
            "unsupported_media_format",
            "ffprobe returned an empty format_name",
        )

    disallowed = [token for token in tokens if token not in ALLOWED_FFPROBE_FORMATS]
    if disallowed:
        raise MediaProcessingError(
            "unsupported_media_format",
            f"Disallowed container format token(s): {', '.join(disallowed)}",
        )
    return tokens[0], tokens


async def _run_subprocess_with_timeout(
    args: list[str],
    *,
    timeout_sec: int,
    timeout_error_code: str,
    timeout_label: str,
) -> tuple[int, bytes, bytes]:
    """Execute a subprocess with sanitized env and guaranteed proc.kill() on timeout."""
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=dict(SUBPROCESS_SAFE_ENV),
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=float(timeout_sec))
    except TimeoutError as exc:
        try:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        raise MediaProcessingError(
            timeout_error_code,
            f"{timeout_label} timed out after {timeout_sec}s",
        ) from exc

    returncode = proc.returncode if proc.returncode is not None else -1
    return returncode, stdout, stderr


async def probe_media(input_path: Path, *, timeout_sec: int) -> ProbedMedia:
    """Inspect input file with ffprobe using restricted protocols and format allowlist."""
    args = [
        "ffprobe",
        "-v",
        "error",
        "-protocol_whitelist",
        "file,pipe",
        "-show_format",
        "-show_streams",
        "-of",
        "json",
        str(input_path),
    ]
    returncode, stdout, stderr = await _run_subprocess_with_timeout(
        args,
        timeout_sec=timeout_sec,
        timeout_error_code="ffprobe_timeout",
        timeout_label="ffprobe",
    )
    if returncode != 0:
        err_detail = stderr.decode("utf-8", errors="replace").strip()[:300]
        raise MediaProcessingError(
            "invalid_media",
            f"ffprobe failed to inspect media: {err_detail or f'exit code {returncode}'}",
        )

    try:
        payload: dict[str, Any] = json.loads(stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MediaProcessingError("invalid_media", "ffprobe returned malformed JSON") from exc

    fmt_section = payload.get("format")
    if not isinstance(fmt_section, dict):
        raise MediaProcessingError("invalid_media", "ffprobe output missing 'format' section")

    raw_format_name = str(fmt_section.get("format_name", ""))
    demuxer, tokens = validate_ffprobe_format_name(raw_format_name)

    streams = payload.get("streams")
    if not isinstance(streams, list):
        raise MediaProcessingError("no_audio_stream", "Media contains no stream descriptors")

    audio_streams = [
        stream
        for stream in streams
        if isinstance(stream, dict) and stream.get("codec_type") == "audio"
    ]
    if not audio_streams:
        raise MediaProcessingError("no_audio_stream", "Media file contains no audio stream")

    return ProbedMedia(
        demuxer=demuxer,
        format_tokens=tokens,
        audio_stream_count=len(audio_streams),
    )


async def transcode_to_wav(
    input_path: Path,
    output_wav_path: Path,
    *,
    demuxer: str,
    max_audio_duration_sec: int,
    timeout_sec: int,
) -> None:
    """Convert validated media into mono 16kHz PCM s16le WAV using an explicit demuxer."""
    decode_limit = str(max_audio_duration_sec + 1)
    args = [
        "ffmpeg",
        "-nostdin",
        "-protocol_whitelist",
        "file,pipe",
        "-f",
        demuxer,
        "-i",
        str(input_path),
        "-t",
        decode_limit,
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "pcm_s16le",
        str(output_wav_path),
    ]
    returncode, _stdout, stderr = await _run_subprocess_with_timeout(
        args,
        timeout_sec=timeout_sec,
        timeout_error_code="ffmpeg_timeout",
        timeout_label="ffmpeg",
    )
    wav_exists = await asyncio.to_thread(output_wav_path.exists)
    if returncode != 0 or not wav_exists:
        err_detail = stderr.decode("utf-8", errors="replace").strip()[:300]
        raise MediaProcessingError(
            "ffmpeg_failed",
            f"ffmpeg failed to transcode audio: {err_detail or f'exit code {returncode}'}",
        )


def measure_wav_duration_sec(wav_path: Path) -> float:
    """Measure exact WAV duration using stdlib wave.open() (supports >44-byte headers)."""
    try:
        with wave.open(str(wav_path), "rb") as wf:
            framerate = wf.getframerate()
            nframes = wf.getnframes()
    except (wave.Error, OSError) as exc:
        raise MediaProcessingError("invalid_media", f"Invalid WAV output: {exc}") from exc

    if framerate <= 0 or nframes <= 0:
        raise MediaProcessingError("no_audio_stream", "Decoded audio contains zero frames")

    return nframes / float(framerate)


async def prepare_audio_wav(
    input_path: Path,
    output_wav_path: Path,
    *,
    settings: Settings,
) -> float:
    """Probe, transcode to 16kHz mono WAV, remove source immediately, and verify exact duration."""
    probed = await probe_media(input_path, timeout_sec=settings.ffprobe_timeout_sec)
    await transcode_to_wav(
        input_path,
        output_wav_path,
        demuxer=probed.demuxer,
        max_audio_duration_sec=settings.max_audio_duration_sec,
        timeout_sec=settings.ffmpeg_timeout_sec,
    )
    # Free tmpfs space occupied by the original input immediately after conversion.
    await asyncio.to_thread(input_path.unlink, missing_ok=True)

    duration_sec = measure_wav_duration_sec(output_wav_path)
    if duration_sec > settings.max_audio_duration_sec + DURATION_TOLERANCE_SEC:
        raise MediaProcessingError(
            "audio_too_long",
            (
                f"Audio duration ({duration_sec:.1f}s) exceeds maximum allowed "
                f"limit of {settings.max_audio_duration_sec}s"
            ),
        )
    return duration_sec