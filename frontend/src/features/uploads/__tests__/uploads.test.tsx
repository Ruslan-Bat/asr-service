import { useState } from "react";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { UploadHandle, UploadRequestParams } from "../../../api/client";
import { ApiError } from "../../../api/errors";
import type { TranscriptionAcceptedResponse, TranscriptionOptions } from "../../../api/types";
import { createMockAuthContext, renderWithProviders } from "../../../test/testProviders";
import { UploadDropzone } from "../UploadDropzone";
import { UploadOptionsPanel } from "../UploadOptionsPanel";
import { UploadQueueList } from "../UploadQueueList";
import { UploadQueueProvider } from "../UploadQueueProvider";
import { DEFAULT_TRANSCRIPTION_OPTIONS, saveQueueToSession } from "../storage";
import { useUploadQueue } from "../uploadQueueContext";
import { isVideoMedia, validateUploadFile } from "../validation";

interface DeferredUpload {
  params: UploadRequestParams;
  resolve: (value: TranscriptionAcceptedResponse) => void;
  reject: (reason?: unknown) => void;
  abort: ReturnType<typeof vi.fn>;
}

function UploadHarness() {
  const { addFiles } = useUploadQueue();
  const [options, setOptions] = useState<TranscriptionOptions>({
    ...DEFAULT_TRANSCRIPTION_OPTIONS,
    language: "ru",
  });

  return (
    <div>
      <UploadDropzone onFilesSelected={(files) => addFiles(files, options)} />
      <UploadOptionsPanel options={options} onChange={setOptions} />
      <UploadQueueList />
    </div>
  );
}

describe("validateUploadFile and isVideoMedia", () => {
  const maxBytes = 524_288_000;

  it("allows Windows files with empty MIME for valid media extensions and rejects non-media", () => {
    const mkvEmptyMime = new File(["data"], "lecture.mkv", { type: "" });
    const flacEmptyMime = new File(["data"], "track.flac", { type: "" });
    const opusEmptyMime = new File(["data"], "voice.opus", { type: "" });
    const pdfEmptyMime = new File(["data"], "report.pdf", { type: "" });
    const emptyFile = new File([], "empty.wav", { type: "audio/wav" });

    expect(validateUploadFile(mkvEmptyMime, maxBytes)).toEqual({ valid: true });
    expect(validateUploadFile(flacEmptyMime, maxBytes)).toEqual({ valid: true });
    expect(validateUploadFile(opusEmptyMime, maxBytes)).toEqual({ valid: true });

    expect(validateUploadFile(pdfEmptyMime, maxBytes).valid).toBe(false);
    expect(validateUploadFile(emptyFile, maxBytes).valid).toBe(false);

    const oversized = new File(["x"], "huge.mp4", { type: "video/mp4" });
    Object.defineProperty(oversized, "size", { value: maxBytes + 1 });
    expect(validateUploadFile(oversized, maxBytes)).toEqual({
      valid: false,
      error: "Файл превышает допустимый лимит 500 МБ.",
    });
  });

  it("detects video by content_type or filename extension fallback", () => {
    expect(isVideoMedia("video/mp4", "blob")).toBe(true);
    expect(isVideoMedia("application/octet-stream", "meeting.mkv")).toBe(true);
    expect(isVideoMedia("application/octet-stream", "call.mp4")).toBe(true);
    expect(isVideoMedia("audio/mpeg", "podcast.mp3")).toBe(false);
    expect(isVideoMedia("application/octet-stream", "voice.ogg")).toBe(false);
  });
});

describe("UploadQueueProvider + Dropzone + QueueList", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
    window.localStorage.clear();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("enforces max 2 concurrent uploads, freezes options snapshot, shows saving state, and guards beforeunload", async () => {
    const user = userEvent.setup();
    const deferreds: DeferredUpload[] = [];

    const uploadFn = vi.fn((params: UploadRequestParams): UploadHandle => {
      let resolve!: (val: TranscriptionAcceptedResponse) => void;
      let reject!: (err?: unknown) => void;
      const promise = new Promise<TranscriptionAcceptedResponse>((res, rej) => {
        resolve = res;
        reject = rej;
      });
      const abort = vi.fn();
      deferreds.push({ params, resolve, reject, abort });
      return { promise, abort };
    });

    const getValidAccessToken = vi.fn().mockResolvedValue("fresh-token-1");
    const { authValue } = createMockAuthContext({ getValidAccessToken });

    renderWithProviders(
      <UploadQueueProvider maxConcurrent={2} uploadFn={uploadFn}>
        <UploadHarness />
      </UploadQueueProvider>,
      { authValue },
    );

    const fileInput = screen.getByLabelText("Выбрать аудио- или видеофайлы") as HTMLInputElement;
    const f1 = new File(["1111"], "clip1.wav", { type: "audio/wav" });
    const f2 = new File(["2222"], "clip2.wav", { type: "audio/wav" });
    const f3 = new File(["3333"], "clip3.wav", { type: "audio/wav" });

    fireEvent.change(fileInput, { target: { files: [f1, f2, f3] } });

    // Only 2 uploads start immediately; 3rd waits in queue.
    await waitFor(() => expect(uploadFn).toHaveBeenCalledTimes(2));
    expect(screen.getByText("Ожидает свободного слота загрузки…")).toBeInTheDocument();

    // Changing language in the form now must NOT mutate the already queued 3rd file's snapshot.
    await user.click(screen.getByRole("button", { name: /Параметры транскрибации/i }));
    await user.selectOptions(screen.getByLabelText("Выбор языка распознавания"), "en");

    // beforeunload warning is active while uploads are in progress.
    const unloadEvent = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(unloadEvent);
    expect(unloadEvent.defaultPrevented).toBe(true);

    // Report upload progress and switch first file to "saving" phase after xhr.upload.onload.
    act(() => {
      deferreds[0]?.params.onProgress?.({
        phase: "uploading",
        loadedBytes: 2,
        totalBytes: 4,
        percent: 50,
        speedBytesPerSec: 1_048_576,
      });
    });
    expect(screen.getByText(/50%/)).toBeInTheDocument();

    act(() => {
      deferreds[0]?.params.onProgress?.({
        phase: "saving",
        loadedBytes: 4,
        totalBytes: 4,
        percent: 100,
        speedBytesPerSec: 1_048_576,
      });
    });
    expect(screen.getByText("Сохранение на сервере…")).toBeInTheDocument();

    // Finish first upload with 202 -> 3rd upload launches with original "ru" snapshot.
    await act(async () => {
      deferreds[0]?.resolve({
        job_id: "job-1",
        status: "queued",
        created_at: "2026-12-22T12:00:00Z",
      });
    });

    await waitFor(() => expect(uploadFn).toHaveBeenCalledTimes(3));
    expect(deferreds[2]?.params.file.name).toBe("clip3.wav");
    expect(deferreds[2]?.params.options.language).toBe("ru");

    // Finish remaining uploads -> queue empties and beforeunload is detached.
    await act(async () => {
      deferreds[1]?.resolve({
        job_id: "job-2",
        status: "queued",
        created_at: "2026-12-22T12:00:01Z",
      });
      deferreds[2]?.resolve({
        job_id: "job-3",
        status: "queued",
        created_at: "2026-12-22T12:00:02Z",
      });
    });

    await waitFor(() => expect(screen.queryByText(/Очередь загрузки/)).not.toBeInTheDocument());

    const unloadAfter = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(unloadAfter);
    expect(unloadAfter.defaultPrevented).toBe(false);
  });

  it("retries failed 503 upload with the same Idempotency-Key and a fresh access token", async () => {
    const user = userEvent.setup();
    const calls: UploadRequestParams[] = [];

    const uploadFn = vi.fn((params: UploadRequestParams): UploadHandle => {
      calls.push(params);
      if (calls.length === 1) {
        return {
          promise: Promise.reject(
            new ApiError({
              status: 503,
              retryAfterSec: 10,
              message: "Сервер перегружен. Повторите через 10 с.",
            }),
          ),
          abort: vi.fn(),
        };
      }
      return {
        promise: Promise.resolve({
          job_id: "job-retried",
          status: "queued",
          created_at: "2026-12-22T12:00:00Z",
        }),
        abort: vi.fn(),
      };
    });

    const getValidAccessToken = vi
      .fn()
      .mockResolvedValueOnce("token-attempt-1")
      .mockResolvedValueOnce("token-attempt-2");
    const { authValue } = createMockAuthContext({ getValidAccessToken });

    renderWithProviders(
      <UploadQueueProvider maxConcurrent={2} uploadFn={uploadFn}>
        <UploadHarness />
      </UploadQueueProvider>,
      { authValue },
    );

    const fileInput = screen.getByLabelText("Выбрать аудио- или видеофайлы") as HTMLInputElement;
    fireEvent.change(fileInput, {
      target: { files: [new File(["abc"], "retry_me.mp3", { type: "audio/mpeg" })] },
    });

    await waitFor(() =>
      expect(screen.getAllByText("Сервер перегружен. Повторите через 10 с.").length).toBeGreaterThan(
        0,
      ),
    );

    await user.click(screen.getByRole("button", { name: /Повторить/i }));

    await waitFor(() => expect(calls).toHaveLength(2));
    expect(calls[0]?.idempotencyKey).toBe(calls[1]?.idempotencyKey);
    expect(calls[0]?.accessToken).toBe("token-attempt-1");
    expect(calls[1]?.accessToken).toBe("token-attempt-2");
    await waitFor(() => expect(screen.queryByText("retry_me.mp3")).not.toBeInTheDocument());
  });

  it("restores interrupted uploads from sessionStorage after F5 and lets user clear them", async () => {
    const user = userEvent.setup();
    saveQueueToSession([
      {
        id: "old-upload-1",
        filename: "interrupted_call.mp4",
        sizeBytes: 10_485_760,
        status: "uploading",
        errorMessage: null,
        createdAt: Date.now() - 5000,
      },
    ]);

    renderWithProviders(
      <UploadQueueProvider>
        <UploadQueueList />
      </UploadQueueProvider>,
    );

    expect(screen.getByText("interrupted_call.mp4")).toBeInTheDocument();
    expect(
      screen.getByText("Загрузка прервана перезагрузкой страницы — добавьте файл повторно."),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /Очистить ошибки и прерванные/i }));
    expect(screen.queryByText("interrupted_call.mp4")).not.toBeInTheDocument();
    expect(window.sessionStorage.getItem("asr_upload_queue_v1")).toBeNull();
  });
});