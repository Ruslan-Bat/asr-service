import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { TranscriptionDetailResponse, TranscriptionListItem } from "../../../api/types";
import { createMockAuthContext, renderWithProviders } from "../../../test/testProviders";
import { UploadQueueProvider } from "../../uploads/UploadQueueProvider";
import { JobsList } from "../JobsList";

function makeListItem(overrides: Partial<TranscriptionListItem> = {}): TranscriptionListItem {
  return {
    job_id: "job-1",
    status: "completed",
    original_filename: "interview.wav",
    content_type: "audio/wav",
    file_size_bytes: 2048,
    language: "ru",
    detected_language: "ru",
    duration_sec: 120,
    processing_time_sec: 4.2,
    error_code: null,
    created_at: "2026-12-22T10:00:00Z",
    started_at: "2026-12-22T10:00:01Z",
    finished_at: "2026-12-22T10:00:05Z",
    updated_at: "2026-12-22T10:00:05Z",
    ...overrides,
  };
}

function makeDetail(overrides: Partial<TranscriptionDetailResponse> = {}): TranscriptionDetailResponse {
  return {
    job_id: "job-active",
    status: "completed",
    original_filename: "meeting_live.mp3",
    content_type: "audio/mpeg",
    file_size_bytes: 4096,
    language: "ru",
    detected_language: "ru",
    language_probability: 0.98,
    duration_sec: 65,
    processing_time_sec: 2.1,
    text: "Готовый текст",
    segments: [{ id: 0, start: 0, end: 5, text: "Готовый текст" }],
    error_code: null,
    error_message: null,
    created_at: "2026-12-22T10:00:00Z",
    started_at: "2026-12-22T10:00:01Z",
    finished_at: "2026-12-22T10:00:03Z",
    updated_at: "2026-12-22T10:00:03Z",
    transcript_purged_at: null,
    media_url: null,
    ...overrides,
  };
}

describe("JobsList, ExportActions, and tracked job toast recovery", () => {
  const originalCreateObjectURL = URL.createObjectURL;
  const originalRevokeObjectURL = URL.revokeObjectURL;

  beforeEach(() => {
    Object.defineProperty(URL, "createObjectURL", {
      value: vi.fn().mockReturnValue("blob:test-url"),
      writable: true,
      configurable: true,
    });
    Object.defineProperty(URL, "revokeObjectURL", {
      value: vi.fn(),
      writable: true,
      configurable: true,
    });
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined);
  });

  afterEach(() => {
    Object.defineProperty(URL, "createObjectURL", {
      value: originalCreateObjectURL,
      writable: true,
      configurable: true,
    });
    Object.defineProperty(URL, "revokeObjectURL", {
      value: originalRevokeObjectURL,
      writable: true,
      configurable: true,
    });
    vi.restoreAllMocks();
  });

  it("renders jobs, disables delete for processing jobs, deletes completed jobs, and exports .txt with timestamps + .srt", async () => {
    const user = userEvent.setup();
    const { authValue, apiSpies } = createMockAuthContext();

    const completedJob = makeListItem({ job_id: "job-done", original_filename: "done.wav" });
    const processingJob = makeListItem({
      job_id: "job-proc",
      status: "processing",
      original_filename: "running.wav",
      finished_at: null,
      processing_time_sec: null,
    });

    apiSpies.listTranscriptions.mockResolvedValue({
      items: [completedJob, processingJob],
      total: 2,
      limit: 20,
      offset: 0,
    });
    apiSpies.exportTranscription.mockResolvedValue({
      blob: new Blob(["[00:00:00 - 00:00:05]\nПривет\n"], { type: "text/plain" }),
      filename: "done_timestamps.txt",
    });

    const onOpenJob = vi.fn();
    renderWithProviders(
      <UploadQueueProvider>
        <JobsList onOpenJob={onOpenJob} />
      </UploadQueueProvider>,
      { authValue },
    );

    await waitFor(() => expect(screen.getByText("done.wav")).toBeInTheDocument());
    expect(screen.getByText("running.wav")).toBeInTheDocument();

    // Processing job delete button is disabled.
    expect(screen.getByLabelText("Удалить задачу running.wav")).toBeDisabled();

    // Primary export button downloads .txt with timestamps=true.
    await user.click(screen.getByRole("button", { name: /\.txt \(таймкоды\)/i }));
    await waitFor(() =>
      expect(apiSpies.exportTranscription).toHaveBeenCalledWith("job-done", "txt", {
        timestamps: true,
      }),
    );

    // Extra format menu downloads SRT.
    await user.click(screen.getByLabelText("Другие форматы экспорта"));
    await user.click(screen.getByRole("menuitem", { name: /SRT \(субтитры\)/i }));
    await waitFor(() =>
      expect(apiSpies.exportTranscription).toHaveBeenCalledWith("job-done", "srt", {
        timestamps: false,
      }),
    );

    // Delete completed job through confirmation modal.
    await user.click(screen.getByLabelText("Удалить задачу done.wav"));
    expect(screen.getByText("Удалить задачу транскрибации?")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Удалить" }));
    await waitFor(() => expect(apiSpies.deleteTranscription).toHaveBeenCalledWith("job-done"));
  });

  it("queries GET /v1/transcriptions/{id} and fires completion toast when a tracked job vanishes from a filtered list", async () => {
    const user = userEvent.setup();
    const { authValue, apiSpies } = createMockAuthContext();

    const activeJob = makeListItem({
      job_id: "job-active",
      status: "processing",
      original_filename: "meeting_live.mp3",
      finished_at: null,
      processing_time_sec: null,
    });

    // Initial "all" query sees job-active in processing; switching filter to "processing"
    // returns empty items (simulating job finishing between ticks and dropping out of filter).
    apiSpies.listTranscriptions.mockImplementation(
      async (params: { status?: string | null }) => {
        if (params.status === "processing") {
          return { items: [], total: 0, limit: 20, offset: 0 };
        }
        return { items: [activeJob], total: 1, limit: 20, offset: 0 };
      },
    );
    apiSpies.getTranscription.mockResolvedValue(
      makeDetail({ job_id: "job-active", status: "completed", original_filename: "meeting_live.mp3" }),
    );

    renderWithProviders(
      <UploadQueueProvider>
        <JobsList onOpenJob={vi.fn()} />
      </UploadQueueProvider>,
      { authValue },
    );

    await waitFor(() => expect(screen.getByText("meeting_live.mp3")).toBeInTheDocument());

    // Ensure distinct dataUpdatedAt timestamp before triggering filtered query.
    await new Promise((resolve) => setTimeout(resolve, 15));

    await user.click(screen.getByRole("button", { name: "Распознавание" }));

    await waitFor(() => expect(apiSpies.getTranscription).toHaveBeenCalledWith("job-active"));
    await waitFor(() => expect(screen.getByText("Транскрибация завершена")).toBeInTheDocument());
    expect(screen.getByText("meeting_live.mp3")).toBeInTheDocument();
  });
});