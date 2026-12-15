"""Unit tests for hardened ffprobe/ffmpeg media inspection, transcoding, and WAV duration."""

from __future__ import annotations

import asyncio
import json
import struct
import wave
from pathlib import Path
from typing import Any

import pytest

from backend.shared.config import Settings
from backend.worker.media import (
    SUBPROCESS_SAFE_ENV,
    MediaProcessingError,
    measure_wav_duration_sec,
    prepare_audio_wav,
    probe_media,
    transcode_to_wav,
    validate_ffprobe_format_name,
)


def _write_pcm_wav(
    path: Path,
    *,
    num_frames: int,
    sample_rate: int = 16000,
    extra_list_info_chunk: bool = False,
) -> None:
    """Create either a standard 44-byte WAV or one with an extra >44-byte LIST/INFO chunk."""
    pcm_bytes = b"\x00\x00" * num_frames
    if not extra_list_info_chunk:
        with wave.open(str(path), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(pcm_bytes)
        return

    # Manually construct a valid RIFF/WAVE file with a large LIST/INFO metadata chunk
    # before the 'data' chunk so the header exceeds 44 bytes (here: 120+ bytes).
    fmt_payload = struct.pack("<HHIIHH", 1, 1, sample_rate, sample_rate * 2, 2, 16)
    fmt_chunk = b"fmt " + struct.pack("<I", len(fmt_payload)) + fmt_payload

    info_text = b"ASR Test Recording With Extended Metadata Header\x00\x00"
    inam_subchunk = b"INAM" + struct.pack("<I", len(info_text)) + info_text
    list_payload = b"INFO" + inam_subchunk
    list_chunk = b"LIST" + struct.pack("<I", len(list_payload)) + list_payload

    data_chunk = b"data" + struct.pack("<I", len(pcm_bytes)) + pcm_bytes
    riff_body = b"WAVE" + fmt_chunk + list_chunk + data_chunk
    raw = b"RIFF" + struct.pack("<I", len(riff_body)) + riff_body
    path.write_bytes(raw)


def test_validate_ffprobe_format_name_allowlist_and_rejection() -> None:
    demuxer, tokens = validate_ffprobe_format_name("mov,mp4,m4a,3gp,3g2,mj2")
    assert demuxer == "mov"
    assert tokens == ("mov", "mp4", "m4a", "3gp", "3g2", "mj2")

    demuxer_webm, tokens_webm = validate_ffprobe_format_name("matroska,webm")
    assert demuxer_webm == "matroska"
    assert tokens_webm == ("matroska", "webm")

    for forbidden in ("hls", "applehttp", "concat", "sdp", "rtsp", "rtp", "image2", "mov,hls", ""):
        with pytest.raises(MediaProcessingError) as exc_info:
            validate_ffprobe_format_name(forbidden)
        assert exc_info.value.error_code == "unsupported_media_format"


def test_measure_wav_duration_handles_standard_and_extended_header_wav(tmp_path: Path) -> None:
    std_wav = tmp_path / "std.wav"
    _write_pcm_wav(std_wav, num_frames=24_000, sample_rate=16_000, extra_list_info_chunk=False)
    assert measure_wav_duration_sec(std_wav) == pytest.approx(1.5, abs=1e-6)

    ext_wav = tmp_path / "extended_header.wav"
    _write_pcm_wav(ext_wav, num_frames=24_000, sample_rate=16_000, extra_list_info_chunk=True)
    # Confirm raw file has >44 bytes of header overhead before PCM payload.
    assert ext_wav.stat().st_size > 44 + 24_000 * 2
    assert measure_wav_duration_sec(ext_wav) == pytest.approx(1.5, abs=1e-6)

    empty_wav = tmp_path / "empty.wav"
    _write_pcm_wav(empty_wav, num_frames=0, sample_rate=16_000)
    with pytest.raises(MediaProcessingError) as exc_empty:
        measure_wav_duration_sec(empty_wav)
    assert exc_empty.value.error_code == "no_audio_stream"

    corrupt = tmp_path / "corrupt.wav"
    corrupt.write_bytes(b"not a wav file")
    with pytest.raises(MediaProcessingError) as exc_corrupt:
        measure_wav_duration_sec(corrupt)
    assert exc_corrupt.value.error_code == "invalid_media"


class _FakeSubprocess:
    def __init__(
        self,
        *,
        returncode: int = 0,
        stdout: bytes = b"",
        stderr: bytes = b"",
        delay_sec: float = 0.0,
        on_run: Any = None,
    ) -> None:
        self.returncode: int | None = returncode
        self._stdout = stdout
        self._stderr = stderr
        self._delay_sec = delay_sec
        self._on_run = on_run
        self.killed = False
        self.waited = False

    async def communicate(self) -> tuple[bytes, bytes]:
        if self._delay_sec > 0:
            await asyncio.sleep(self._delay_sec)
        if self._on_run is not None:
            self._on_run()
        return self._stdout, self._stderr

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    async def wait(self) -> int:
        self.waited = True
        return -9 if self.killed else 0


async def test_probe_media_uses_sanitized_env_and_rejects_disallowed_or_video_only(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    captured_calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []
    valid_json = json.dumps(
        {
            "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2"},
            "streams": [{"codec_type": "video"}, {"codec_type": "audio"}],
        },
    ).encode("utf-8")

    async def fake_exec(*args: str, **kwargs: Any) -> _FakeSubprocess:
        captured_calls.append((args, kwargs))
        return _FakeSubprocess(returncode=0, stdout=valid_json)

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec)
    src = tmp_path / "clip.mp4"
    src.write_bytes(b"fake")

    probed = await probe_media(src, timeout_sec=10)
    assert probed.demuxer == "mov"
    assert probed.audio_stream_count == 1
    assert len(captured_calls) == 1
    args, kwargs = captured_calls[0]
    assert args[0] == "ffprobe"
    assert "-protocol_whitelist" in args
    assert args[args.index("-protocol_whitelist") + 1] == "file,pipe"
    assert kwargs["env"] == SUBPROCESS_SAFE_ENV

    # Reject media with no audio stream.
    no_audio_json = json.dumps(
        {
            "format": {"format_name": "mp4"},
            "streams": [{"codec_type": "video"}],
        },
    ).encode("utf-8")

    async def fake_exec_no_audio(*args: str, **kwargs: Any) -> _FakeSubprocess:
        return _FakeSubprocess(returncode=0, stdout=no_audio_json)

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec_no_audio)
    with pytest.raises(MediaProcessingError) as exc_no_audio:
        await probe_media(src, timeout_sec=10)
    assert exc_no_audio.value.error_code == "no_audio_stream"

    # Reject disallowed hls format returned by ffprobe.
    hls_json = json.dumps(
        {
            "format": {"format_name": "hls,applehttp"},
            "streams": [{"codec_type": "audio"}],
        },
    ).encode("utf-8")

    async def fake_exec_hls(*args: str, **kwargs: Any) -> _FakeSubprocess:
        return _FakeSubprocess(returncode=0, stdout=hls_json)

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec_hls)
    with pytest.raises(MediaProcessingError) as exc_hls:
        await probe_media(src, timeout_sec=10)
    assert exc_hls.value.error_code == "unsupported_media_format"


async def test_transcode_to_wav_passes_explicit_demuxer_limit_and_sanitized_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    captured_calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []
    src = tmp_path / "source"
    src.write_bytes(b"raw")
    out_wav = tmp_path / "audio.wav"

    async def fake_exec(*args: str, **kwargs: Any) -> _FakeSubprocess:
        captured_calls.append((args, kwargs))
        return _FakeSubprocess(
            returncode=0,
            on_run=lambda: _write_pcm_wav(out_wav, num_frames=16_000, sample_rate=16_000),
        )

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec)
    await transcode_to_wav(
        src,
        out_wav,
        demuxer="matroska",
        max_audio_duration_sec=120,
        timeout_sec=30,
    )

    assert len(captured_calls) == 1
    args, kwargs = captured_calls[0]
    assert args[0] == "ffmpeg"
    assert "-nostdin" in args
    assert args[args.index("-protocol_whitelist") + 1] == "file,pipe"
    assert args[args.index("-f") + 1] == "matroska"
    assert args[args.index("-t") + 1] == "121"
    assert args[args.index("-ac") + 1] == "1"
    assert args[args.index("-ar") + 1] == "16000"
    assert args[args.index("-c:a") + 1] == "pcm_s16le"
    assert kwargs["env"] == SUBPROCESS_SAFE_ENV


async def test_subprocess_timeout_kills_process_and_raises_media_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    slow_proc = _FakeSubprocess(delay_sec=5.0)

    async def fake_exec(*args: str, **kwargs: Any) -> _FakeSubprocess:
        return slow_proc

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec)
    src = tmp_path / "hang.mp4"
    src.write_bytes(b"raw")

    with pytest.raises(MediaProcessingError) as exc_info:
        await probe_media(src, timeout_sec=0)
    assert exc_info.value.error_code == "ffprobe_timeout"
    assert slow_proc.killed is True
    assert slow_proc.waited is True


async def test_prepare_audio_wav_deletes_source_and_enforces_duration_limit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    probe_json = json.dumps(
        {
            "format": {"format_name": "wav"},
            "streams": [{"codec_type": "audio"}],
        },
    ).encode("utf-8")

    # Case 1: within limit -> source deleted, duration returned.
    src_ok = tmp_path / "ok.wav"
    src_ok.write_bytes(b"raw")
    out_ok = tmp_path / "out_ok.wav"

    async def fake_exec_ok(*args: str, **kwargs: Any) -> _FakeSubprocess:
        if args[0] == "ffprobe":
            return _FakeSubprocess(returncode=0, stdout=probe_json)
        return _FakeSubprocess(
            returncode=0,
            on_run=lambda: _write_pcm_wav(
                out_ok,
                num_frames=32_000,
                sample_rate=16_000,
                extra_list_info_chunk=True,
            ),
        )

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec_ok)
    duration = await prepare_audio_wav(
        src_ok,
        out_ok,
        settings=Settings(max_audio_duration_sec=10),
    )
    assert duration == pytest.approx(2.0, abs=1e-6)
    assert not src_ok.exists()
    assert out_ok.exists()

    # Case 2: exceeds MAX_AUDIO_DURATION_SEC + 0.5 -> raises audio_too_long (source still deleted).
    src_long = tmp_path / "long.wav"
    src_long.write_bytes(b"raw")
    out_long = tmp_path / "out_long.wav"

    async def fake_exec_long(*args: str, **kwargs: Any) -> _FakeSubprocess:
        if args[0] == "ffprobe":
            return _FakeSubprocess(returncode=0, stdout=probe_json)
        return _FakeSubprocess(
            returncode=0,
            on_run=lambda: _write_pcm_wav(out_long, num_frames=16_000 * 11, sample_rate=16_000),
        )

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec_long)
    with pytest.raises(MediaProcessingError) as exc_long:
        await prepare_audio_wav(
            src_long,
            out_long,
            settings=Settings(max_audio_duration_sec=10),
        )
    assert exc_long.value.error_code == "audio_too_long"
    assert not src_long.exists()