import { describe, expect, it } from "vitest";

import { parseContentDispositionFilename } from "../contentDisposition";
import {
  extractErrorDetail,
  mapHttpStatusToMessage,
  mapJobErrorCode,
  parseRetryAfterHeader,
} from "../errors";
import {
  WHISPER_LANGUAGE_CODES,
  getLanguageLabel,
  getWhisperLanguageOptions,
} from "../languages";

describe("parseContentDispositionFilename", () => {
  it("prioritizes RFC 8187 UTF-8 filename* over ASCII filename=", () => {
    const encoded = encodeURIComponent("интервью 2026_timestamps.txt");
    const header = `attachment; filename="transcript_timestamps.txt"; filename*=UTF-8''${encoded}`;

    expect(parseContentDispositionFilename(header, "fallback.txt")).toBe(
      "интервью 2026_timestamps.txt",
    );
  });

  it("falls back to ASCII filename= when filename* is missing or malformed", () => {
    expect(
      parseContentDispositionFilename('attachment; filename="meeting.srt"', "fallback.srt"),
    ).toBe("meeting.srt");

    expect(
      parseContentDispositionFilename(
        `attachment; filename="safe.txt"; filename*=UTF-8''%E0%A4%A`,
        "fallback.txt",
      ),
    ).toBe("safe.txt");
  });

  it("sanitizes path separators and falls back when header is absent", () => {
    expect(
      parseContentDispositionFilename('attachment; filename="../dir/clip.vtt"', "fallback.vtt"),
    ).toBe(".._dir_clip.vtt");
    expect(parseContentDispositionFilename(null, "fallback.txt")).toBe("fallback.txt");
  });
});

describe("API error parsing and localization", () => {
  it("parses Retry-After seconds and extracts FastAPI detail strings/arrays", () => {
    expect(parseRetryAfterHeader("30")).toBe(30);
    expect(parseRetryAfterHeader(" 12 ")).toBe(12);
    expect(parseRetryAfterHeader("0")).toBeNull();
    expect(parseRetryAfterHeader(null)).toBeNull();

    expect(extractErrorDetail('{"detail":"Unsupported language"}')).toBe("Unsupported language");
    expect(
      extractErrorDetail('{"detail":[{"msg":"field required"},{"msg":"invalid type"}]}'),
    ).toBe("field required; invalid type");
    expect(extractErrorDetail("not json")).toBeNull();
  });

  it("maps HTTP status codes to Russian messages with Retry-After and detail", () => {
    expect(mapHttpStatusToMessage(401, null, null)).toContain("Сессия истекла");
    expect(mapHttpStatusToMessage(413, null, null)).toContain("500 МБ");
    expect(mapHttpStatusToMessage(422, "Invalid language", null)).toContain("Invalid language");
    expect(mapHttpStatusToMessage(429, null, 25)).toContain("25 с");
    expect(mapHttpStatusToMessage(503, null, 30)).toContain("30 с");
    expect(mapHttpStatusToMessage(410, null, null)).toContain("политике хранения");
  });

  it("maps all known backend worker error_codes to Russian messages", () => {
    const knownCodes = [
      "unsupported_media_format",
      "invalid_media",
      "no_audio_stream",
      "audio_too_long",
      "ffprobe_timeout",
      "ffmpeg_timeout",
      "gpu_oom",
      "max_lease_recoveries_exceeded",
      "republish_limit_exceeded",
      "dead_lettered",
      "media_not_found",
      "internal_worker_error",
    ];
    for (const code of knownCodes) {
      const msg = mapJobErrorCode(code);
      expect(msg).not.toContain(code);
      expect(msg.length).toBeGreaterThan(10);
    }

    expect(mapJobErrorCode("custom_err", "details")).toBe("custom_err: details");
  });
});

describe("Whisper languages list", () => {
  it("contains exact 100 unique codes including yue and jw with Russian labels", () => {
    expect(WHISPER_LANGUAGE_CODES).toHaveLength(100);
    expect(new Set(WHISPER_LANGUAGE_CODES).size).toBe(100);
    expect(WHISPER_LANGUAGE_CODES).toContain("yue");
    expect(WHISPER_LANGUAGE_CODES).toContain("jw");

    expect(getLanguageLabel(null)).toBe("Автоопределение");
    expect(getLanguageLabel("yue")).toBe("Кантонский");
    expect(getLanguageLabel("jw")).toBe("Яванский");

    const options = getWhisperLanguageOptions();
    expect(options).toHaveLength(100);
    expect(options[0]?.code).toBe("ru");
    expect(options[1]?.code).toBe("en");
  });
});