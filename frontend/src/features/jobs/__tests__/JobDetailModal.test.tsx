import { fireEvent, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { TranscriptionDetailResponse } from "../../../api/types";
import { createMockAuthContext, renderWithProviders } from "../../../test/testProviders";
import { JobDetailModal } from "../JobDetailModal";

function makeDetail(
  overrides: Partial<TranscriptionDetailResponse> = {},
): TranscriptionDetailResponse {
  return {
    job_id: "job-1",
    status: "completed",
    original_filename: "demo.mp4",
    content_type: "application/octet-stream",
    file_size_bytes: 5_000_000,
    language: "ru",
    detected_language: "ru",
    language_probability: 0.96,
    duration_sec: 180,
    processing_time_sec: 5.5,
    text: "Первый сегмент. Второй сегмент.",
    segments: [
      { id: 0, start: 0.0, end: 5.0, text: "Первый сегмент." },
      { id: 1, start: 10.0, end: 18.0, text: "Второй сегмент." },
    ],
    error_code: null,
    error_message: null,
    created_at: "2026-12-22T10:00:00Z",
    started_at: "2026-12-22T10:00:01Z",
    finished_at: "2026-12-22T10:00:07Z",
    updated_at: "2026-12-22T10:00:07Z",
    transcript_purged_at: null,
    media_url: "http://localhost:8333/asr-media/raw/2026/12/22/job-1/source?v=1",
    ...overrides,
  };
}

describe("JobDetailModal", () => {
  beforeEach(() => {
    vi.spyOn(HTMLMediaElement.prototype, "play").mockResolvedValue(undefined);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("uses <video> fallback by extension, seeks on timestamp click, refreshes expired media_url once keeping currentTime, and resets on jobId change", async () => {
    const user = userEvent.setup();
    const { authValue, apiSpies } = createMockAuthContext();

    apiSpies.getTranscription
      .mockResolvedValueOnce(makeDetail())
      .mockResolvedValueOnce(
        makeDetail({
          media_url: "http://localhost:8333/asr-media/raw/2026/12/22/job-1/source?v=2",
        }),
      )
      .mockResolvedValueOnce(
        makeDetail({
          job_id: "job-2",
          original_filename: "voice.ogg",
          content_type: "audio/ogg",
          media_url: "http://localhost:8333/asr-media/raw/2026/12/22/job-2/source?v=1",
        }),
      )
      .mockResolvedValueOnce(
        makeDetail({
          job_id: "job-2",
          original_filename: "voice.ogg",
          content_type: "audio/ogg",
          media_url: "http://localhost:8333/asr-media/raw/2026/12/22/job-2/source?v=2",
        }),
      );

    const view = renderWithProviders(<JobDetailModal jobId="job-1" onClose={vi.fn()} />, {
      authValue,
    });

    await waitFor(() => expect(screen.getByText("demo.mp4")).toBeInTheDocument());

    // content_type is application/octet-stream, but .mp4 triggers <video>.
    const videoEl = view.container.querySelector("video");
    expect(videoEl).not.toBeNull();
    if (!videoEl) {
      throw new Error("Expected <video> element");
    }

    // Clicking second paragraph timestamp seeks player to 10s.
    await user.click(screen.getByRole("button", { name: /\[00:00:10 - 00:00:18\]/ }));
    expect(videoEl.currentTime).toBe(10);

    // Switch to Segments view and verify both segments render.
    await user.click(screen.getByRole("tab", { name: /Сегменты \(2\)/ }));
    expect(screen.getByText("Первый сегмент.")).toBeInTheDocument();
    expect(screen.getByText("Второй сегмент.")).toBeInTheDocument();

    // First media error refreshes presigned media_url and restores saved currentTime on loadedmetadata.
    videoEl.currentTime = 42.5;
    fireEvent.error(videoEl);

    await waitFor(() => expect(apiSpies.getTranscription).toHaveBeenCalledTimes(2));
    await waitFor(() =>
      expect(videoEl.getAttribute("src")).toBe(
        "http://localhost:8333/asr-media/raw/2026/12/22/job-1/source?v=2",
      ),
    );

    videoEl.currentTime = 0;
    fireEvent.loadedMetadata(videoEl);
    expect(videoEl.currentTime).toBe(42.5);

    // Second media error marks format unsupported without triggering another refetch.
    fireEvent.error(videoEl);
    expect(
      screen.getByText(
        "Воспроизведение этого формата не поддерживается браузером, но текст доступен.",
      ),
    ).toBeInTheDocument();
    expect(apiSpies.getTranscription).toHaveBeenCalledTimes(2);

    // Opening a different job resets mediaUnsupported & mediaRefreshAttempted flags and uses <audio>.
    view.rerender(<JobDetailModal jobId="job-2" onClose={vi.fn()} />);

    await waitFor(() => expect(screen.getByText("voice.ogg")).toBeInTheDocument());
    const audioEl = view.container.querySelector("audio");
    expect(audioEl).not.toBeNull();
    fireEvent.error(audioEl!);
    await waitFor(() => expect(apiSpies.getTranscription).toHaveBeenCalledTimes(4));
  });

  it("distinguishes purged transcript (transcript_purged_at != null) from empty speech", async () => {
    const { authValue, apiSpies } = createMockAuthContext();

    apiSpies.getTranscription
      .mockResolvedValueOnce(
        makeDetail({
          job_id: "job-purged",
          original_filename: "old_record.wav",
          text: null,
          segments: null,
          transcript_purged_at: "2026-12-20T00:00:00Z",
          media_url: null,
        }),
      )
      .mockResolvedValueOnce(
        makeDetail({
          job_id: "job-silent",
          original_filename: "silence.wav",
          text: "",
          segments: [],
          transcript_purged_at: null,
          media_url: null,
        }),
      );

    const view = renderWithProviders(<JobDetailModal jobId="job-purged" onClose={vi.fn()} />, {
      authValue,
    });

    await waitFor(() =>
      expect(screen.getByText("Текст удалён по политике хранения")).toBeInTheDocument(),
    );
    expect(
      screen.getByRole("button", { name: /Скачать \.txt \(с таймкодами\)/i }),
    ).toBeDisabled();

    view.rerender(<JobDetailModal jobId="job-silent" onClose={vi.fn()} />);
    await waitFor(() =>
      expect(screen.getByText("Речь в записи не обнаружена.")).toBeInTheDocument(),
    );
    expect(
      screen.getByRole("button", { name: /Скачать \.txt \(с таймкодами\)/i }),
    ).not.toBeDisabled();
  });
});