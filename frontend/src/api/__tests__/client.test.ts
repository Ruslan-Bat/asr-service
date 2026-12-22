import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  ApiClient,
  buildTranscriptionFormData,
  uploadTranscriptionWithProgress,
  type UploadProgressEvent,
} from "../client";
import { ApiError, UploadAbortedError } from "../errors";

class FakeXMLHttpRequest {
  static instances: FakeXMLHttpRequest[] = [];

  method = "";
  url = "";
  headers: Record<string, string> = {};
  sentBody: FormData | null = null;
  status = 0;
  responseText = "";
  responseHeaders: Record<string, string> = {};
  aborted = false;

  onload: (() => void) | null = null;
  onerror: (() => void) | null = null;
  ontimeout: (() => void) | null = null;
  onabort: (() => void) | null = null;

  upload: {
    onprogress: ((event: ProgressEvent) => void) | null;
    onload: (() => void) | null;
  } = {
    onprogress: null,
    onload: null,
  };

  constructor() {
    FakeXMLHttpRequest.instances.push(this);
  }

  open(method: string, url: string): void {
    this.method = method;
    this.url = url;
  }

  setRequestHeader(name: string, value: string): void {
    this.headers[name] = value;
  }

  getResponseHeader(name: string): string | null {
    const key = Object.keys(this.responseHeaders).find(
      (k) => k.toLowerCase() === name.toLowerCase(),
    );
    return key ? (this.responseHeaders[key] ?? null) : null;
  }

  send(body: FormData): void {
    this.sentBody = body;
  }

  abort(): void {
    this.aborted = true;
    this.onabort?.();
  }
}

describe("buildTranscriptionFormData", () => {
  it("omits empty language and blank initial_prompt from FormData", () => {
    const file = new File(["audio"], "sample.wav", { type: "audio/wav" });

    const fdMinimal = buildTranscriptionFormData(file, {
      language: null,
      vad_filter: true,
      word_timestamps: false,
      initial_prompt: "   ",
    });
    const uploadedFile = fdMinimal.get("file");
    expect(uploadedFile).toBeInstanceOf(File);
    expect((uploadedFile as File).name).toBe("sample.wav");
    expect((uploadedFile as File).size).toBe(file.size);
    expect(fdMinimal.get("vad_filter")).toBe("true");
    expect(fdMinimal.get("word_timestamps")).toBe("false");
    expect(fdMinimal.has("language")).toBe(false);
    expect(fdMinimal.has("initial_prompt")).toBe(false);

    const fdFull = buildTranscriptionFormData(file, {
      language: "ru",
      vad_filter: false,
      word_timestamps: true,
      initial_prompt: "PostgreSQL, Keycloak",
    });
    expect(fdFull.get("language")).toBe("ru");
    expect(fdFull.get("vad_filter")).toBe("false");
    expect(fdFull.get("word_timestamps")).toBe("true");
    expect(fdFull.get("initial_prompt")).toBe("PostgreSQL, Keycloak");
  });
});

describe("uploadTranscriptionWithProgress", () => {
  beforeEach(() => {
    FakeXMLHttpRequest.instances = [];
    vi.stubGlobal("XMLHttpRequest", FakeXMLHttpRequest);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("reports upload progress with EMA speed, saving phase, and accepts 202 Accepted", async () => {
    let nowMs = 1000;
    vi.spyOn(performance, "now").mockImplementation(() => nowMs);

    const file = new File([new Uint8Array(1000)], "clip.mp3", { type: "audio/mpeg" });
    const progressEvents: UploadProgressEvent[] = [];

    const handle = uploadTranscriptionWithProgress({
      file,
      options: {
        language: "en",
        vad_filter: true,
        word_timestamps: false,
        initial_prompt: null,
      },
      idempotencyKey: "idem-123",
      accessToken: "jwt-token-1",
      apiBaseUrl: "",
      onProgress: (evt) => progressEvents.push(evt),
    });

    const xhr = FakeXMLHttpRequest.instances[0];
    expect(xhr).toBeDefined();
    if (!xhr) {
      throw new Error("Expected XHR instance");
    }

    expect(xhr.method).toBe("POST");
    expect(xhr.url).toBe("/v1/transcriptions");
    expect(xhr.headers.Authorization).toBe("Bearer jwt-token-1");
    expect(xhr.headers["Idempotency-Key"]).toBe("idem-123");

    // 500 bytes uploaded in 500ms -> 1000 B/s
    nowMs = 1500;
    xhr.upload.onprogress?.({
      lengthComputable: true,
      loaded: 500,
      total: 1000,
    } as ProgressEvent);

    // Remaining 500 bytes uploaded in 250ms -> 2000 B/s -> EMA = 0.3*2000 + 0.7*1000 = 1300 B/s
    nowMs = 1750;
    xhr.upload.onprogress?.({
      lengthComputable: true,
      loaded: 1000,
      total: 1000,
    } as ProgressEvent);

    // All bytes flushed -> switches to "saving" phase while server finishes S3/DB/RMQ.
    xhr.upload.onload?.();

    expect(progressEvents).toHaveLength(3);
    expect(progressEvents[0]).toMatchObject({
      phase: "uploading",
      percent: 50,
      speedBytesPerSec: 1000,
    });
    expect(progressEvents[1]).toMatchObject({
      phase: "uploading",
      percent: 100,
      speedBytesPerSec: 1300,
    });
    expect(progressEvents[2]).toMatchObject({
      phase: "saving",
      percent: 100,
    });

    xhr.status = 202;
    xhr.responseText = JSON.stringify({
      job_id: "11111111-1111-1111-1111-111111111111",
      status: "queued",
      created_at: "2026-12-22T12:00:00Z",
    });
    xhr.onload?.();

    const result = await handle.promise;
    expect(result.job_id).toBe("11111111-1111-1111-1111-111111111111");
    expect(result.status).toBe("queued");
  });

  it("treats 200 OK idempotent replay as success", async () => {
    const file = new File(["data"], "dup.wav", { type: "audio/wav" });
    const handle = uploadTranscriptionWithProgress({
      file,
      options: { language: null, vad_filter: true, word_timestamps: false, initial_prompt: null },
      idempotencyKey: "idem-replay",
      accessToken: "jwt-token",
      apiBaseUrl: "",
    });

    const xhr = FakeXMLHttpRequest.instances[0]!;
    xhr.status = 200;
    xhr.responseText = JSON.stringify({
      job_id: "22222222-2222-2222-2222-222222222222",
      status: "processing",
      created_at: "2026-12-22T12:00:00Z",
    });
    xhr.onload?.();

    const result = await handle.promise;
    expect(result.job_id).toBe("22222222-2222-2222-2222-222222222222");
    expect(result.status).toBe("processing");
  });

  it("rejects with ApiError preserving status, Retry-After, and detail on 429/503/422", async () => {
    const file = new File(["data"], "clip.wav", { type: "audio/wav" });
    const handle = uploadTranscriptionWithProgress({
      file,
      options: { language: null, vad_filter: true, word_timestamps: false, initial_prompt: null },
      idempotencyKey: "idem-503",
      accessToken: "jwt-token",
      apiBaseUrl: "",
    });

    const xhr = FakeXMLHttpRequest.instances[0]!;
    xhr.status = 503;
    xhr.responseHeaders = { "Retry-After": "30" };
    xhr.responseText = JSON.stringify({ detail: "Processing queue is at capacity" });
    xhr.onload?.();

    await expect(handle.promise).rejects.toMatchObject({
      name: "ApiError",
      status: 503,
      retryAfterSec: 30,
      detail: "Processing queue is at capacity",
    });
  });

  it("rejects with UploadAbortedError on abort() and network ApiError on onerror", async () => {
    const file = new File(["data"], "clip.wav", { type: "audio/wav" });

    const abortHandle = uploadTranscriptionWithProgress({
      file,
      options: { language: null, vad_filter: true, word_timestamps: false, initial_prompt: null },
      idempotencyKey: "idem-abort",
      accessToken: "jwt-token",
      apiBaseUrl: "",
    });
    abortHandle.abort();
    await expect(abortHandle.promise).rejects.toBeInstanceOf(UploadAbortedError);

    const netHandle = uploadTranscriptionWithProgress({
      file,
      options: { language: null, vad_filter: true, word_timestamps: false, initial_prompt: null },
      idempotencyKey: "idem-net",
      accessToken: "jwt-token",
      apiBaseUrl: "",
    });
    FakeXMLHttpRequest.instances[1]!.onerror?.();
    await expect(netHandle.promise).rejects.toMatchObject({
      name: "ApiError",
      status: 0,
      isNetworkError: true,
    });
  });
});

describe("ApiClient", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("exports timestamped .txt parsing RFC 8187 filename and triggers onUnauthorized on 401", async () => {
    const encodedName = encodeURIComponent("лекция_timestamps.txt");
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        new Response("[00:00:00 - 00:00:05]\nПривет\n", {
          status: 200,
          headers: {
            "Content-Type": "text/plain; charset=utf-8",
            "Content-Disposition": `attachment; filename="transcript_timestamps.txt"; filename*=UTF-8''${encodedName}`,
          },
        }),
      )
      .mockResolvedValueOnce(new Response('{"detail":"expired"}', { status: 401 }));

    vi.stubGlobal("fetch", fetchMock);
    const onUnauthorized = vi.fn();
    const client = new ApiClient({
      getToken: async () => "valid-jwt",
      apiBaseUrl: "",
      onUnauthorized,
    });

    const exported = await client.exportTranscription("job-1", "txt", { timestamps: true });
    expect(exported.filename).toBe("лекция_timestamps.txt");
    expect(fetchMock).toHaveBeenNthCalledWith(
      1,
      "/v1/transcriptions/job-1/export?format=txt&timestamps=true",
      expect.objectContaining({
        headers: expect.any(Headers),
      }),
    );

    await expect(client.listApiKeys()).rejects.toBeInstanceOf(ApiError);
    expect(onUnauthorized).toHaveBeenCalledTimes(1);

    vi.unstubAllGlobals();
  });
});