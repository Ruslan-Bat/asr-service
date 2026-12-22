/**
 * Typed REST client and XMLHttpRequest multipart uploader with real progress & EMA speed.
 */

import { getAppConfig } from "../config";
import { parseContentDispositionFilename } from "./contentDisposition";
import {
  ApiError,
  UploadAbortedError,
  buildNetworkErrorMessage,
  extractErrorDetail,
  mapHttpStatusToMessage,
  parseRetryAfterHeader,
} from "./errors";
import type {
  ApiKeyCreateResponse,
  ApiKeyListResponse,
  ExportFormat,
  JobStatus,
  TranscriptionAcceptedResponse,
  TranscriptionDetailResponse,
  TranscriptionListResponse,
  TranscriptionOptions,
} from "./types";

export type UploadTransferPhase = "uploading" | "saving";

export interface UploadProgressEvent {
  phase: UploadTransferPhase;
  loadedBytes: number;
  totalBytes: number;
  percent: number;
  speedBytesPerSec: number | null;
}

export interface UploadHandle {
  promise: Promise<TranscriptionAcceptedResponse>;
  abort: () => void;
}

export interface UploadRequestParams {
  file: File;
  options: TranscriptionOptions;
  idempotencyKey: string;
  accessToken: string;
  onProgress?: (event: UploadProgressEvent) => void;
  apiBaseUrl?: string;
}

export interface ListTranscriptionsParams {
  limit?: number;
  offset?: number;
  status?: JobStatus | null;
}

export interface ExportDownloadResult {
  blob: Blob;
  filename: string;
}

const EMA_ALPHA = 0.3;
const MIN_SPEED_SAMPLE_MS = 100;

export function buildTranscriptionFormData(
  file: File,
  options: TranscriptionOptions,
): FormData {
  const formData = new FormData();
  formData.append("file", file, file.name);
  formData.append("vad_filter", options.vad_filter ? "true" : "false");
  formData.append("word_timestamps", options.word_timestamps ? "true" : "false");

  // Omit optional language and blank initial_prompt from FormData.
  if (options.language && options.language.trim()) {
    formData.append("language", options.language.trim());
  }
  if (options.initial_prompt && options.initial_prompt.trim()) {
    formData.append("initial_prompt", options.initial_prompt.trim());
  }

  return formData;
}

export function uploadTranscriptionWithProgress(params: UploadRequestParams): UploadHandle {
  const baseUrl = params.apiBaseUrl ?? getAppConfig().apiBaseUrl;
  const xhr = new XMLHttpRequest();

  const promise = new Promise<TranscriptionAcceptedResponse>((resolve, reject) => {
    let lastTimestampMs = performance.now();
    let lastLoadedBytes = 0;
    let smoothedSpeed: number | null = null;

    xhr.open("POST", `${baseUrl}/v1/transcriptions`, true);
    xhr.setRequestHeader("Authorization", `Bearer ${params.accessToken}`);
    xhr.setRequestHeader("Idempotency-Key", params.idempotencyKey);

    xhr.upload.onprogress = (event: ProgressEvent) => {
      const total = event.lengthComputable && event.total > 0 ? event.total : params.file.size;
      const loaded = Math.min(event.loaded, total);
      const nowMs = performance.now();
      const dtMs = nowMs - lastTimestampMs;

      if (dtMs >= MIN_SPEED_SAMPLE_MS && loaded >= lastLoadedBytes) {
        const instantBytesPerSec = ((loaded - lastLoadedBytes) * 1000) / dtMs;
        smoothedSpeed =
          smoothedSpeed === null
            ? instantBytesPerSec
            : EMA_ALPHA * instantBytesPerSec + (1 - EMA_ALPHA) * smoothedSpeed;
        lastTimestampMs = nowMs;
        lastLoadedBytes = loaded;
      }

      const percent = total > 0 ? Math.min(100, Math.round((loaded / total) * 100)) : 0;
      params.onProgress?.({
        phase: "uploading",
        loadedBytes: loaded,
        totalBytes: total,
        percent,
        speedBytesPerSec: smoothedSpeed,
      });
    };

    // After all bytes leave the browser socket, server still runs complete_multipart_upload + DB + RMQ.
    xhr.upload.onload = () => {
      params.onProgress?.({
        phase: "saving",
        loadedBytes: params.file.size,
        totalBytes: params.file.size,
        percent: 100,
        speedBytesPerSec: smoothedSpeed,
      });
    };

    xhr.onload = () => {
      if (xhr.status === 202 || xhr.status === 200) {
        try {
          const parsed = JSON.parse(xhr.responseText) as TranscriptionAcceptedResponse;
          resolve(parsed);
        } catch {
          reject(
            new ApiError({
              status: xhr.status,
              message: "Сервер вернул некорректный JSON-ответ.",
            }),
          );
        }
        return;
      }

      const detail = extractErrorDetail(xhr.responseText);
      const retryAfterSec = parseRetryAfterHeader(xhr.getResponseHeader("Retry-After"));
      reject(
        new ApiError({
          status: xhr.status,
          detail,
          retryAfterSec,
          message: mapHttpStatusToMessage(xhr.status, detail, retryAfterSec),
        }),
      );
    };

    xhr.onerror = () => {
      reject(
        new ApiError({
          status: 0,
          isNetworkError: true,
          message: buildNetworkErrorMessage(),
        }),
      );
    };

    xhr.ontimeout = () => {
      reject(
        new ApiError({
          status: 0,
          isNetworkError: true,
          message: "Истекло время ожидания ответа сервера при загрузке файла.",
        }),
      );
    };

    xhr.onabort = () => {
      reject(new UploadAbortedError());
    };

    const formData = buildTranscriptionFormData(params.file, params.options);
    xhr.send(formData);
  });

  return {
    promise,
    abort: () => {
      xhr.abort();
    },
  };
}

export class ApiClient {
  private readonly getToken: () => Promise<string>;
  private readonly apiBaseUrl: string;
  private readonly onUnauthorized?: () => void;

  constructor(params: {
    getToken: () => Promise<string>;
    apiBaseUrl?: string;
    onUnauthorized?: () => void;
  }) {
    this.getToken = params.getToken;
    this.apiBaseUrl = params.apiBaseUrl ?? getAppConfig().apiBaseUrl;
    this.onUnauthorized = params.onUnauthorized;
  }

  private async request(path: string, init: RequestInit = {}): Promise<Response> {
    const token = await this.getToken();
    const headers = new Headers(init.headers);
    headers.set("Authorization", `Bearer ${token}`);

    let response: Response;
    try {
      response = await fetch(`${this.apiBaseUrl}${path}`, {
        ...init,
        headers,
      });
    } catch {
      throw new ApiError({
        status: 0,
        isNetworkError: true,
        message: "Не удалось связаться с сервером. Проверьте подключение к сети.",
      });
    }

    if (response.status === 401) {
      this.onUnauthorized?.();
    }

    if (!response.ok) {
      const rawText = await response.text().catch(() => "");
      const detail = extractErrorDetail(rawText);
      const retryAfterSec = parseRetryAfterHeader(response.headers.get("Retry-After"));
      throw new ApiError({
        status: response.status,
        detail,
        retryAfterSec,
        message: mapHttpStatusToMessage(response.status, detail, retryAfterSec),
      });
    }

    return response;
  }

  async listTranscriptions(
    params: ListTranscriptionsParams = {},
  ): Promise<TranscriptionListResponse> {
    const query = new URLSearchParams();
    if (params.limit !== undefined) {
      query.set("limit", String(params.limit));
    }
    if (params.offset !== undefined) {
      query.set("offset", String(params.offset));
    }
    if (params.status) {
      query.set("status", params.status);
    }
    const qs = query.toString();
    const response = await this.request(`/v1/transcriptions${qs ? `?${qs}` : ""}`);
    return (await response.json()) as TranscriptionListResponse;
  }

  async getTranscription(
    jobId: string,
    options: { includeMediaUrl?: boolean } = {},
  ): Promise<TranscriptionDetailResponse> {
    const qs = options.includeMediaUrl ? "?include_media_url=true" : "";
    const response = await this.request(`/v1/transcriptions/${encodeURIComponent(jobId)}${qs}`);
    return (await response.json()) as TranscriptionDetailResponse;
  }

  async exportTranscription(
    jobId: string,
    format: ExportFormat,
    options: { timestamps?: boolean } = {},
  ): Promise<ExportDownloadResult> {
    const query = new URLSearchParams({ format });
    if (format === "txt" && options.timestamps) {
      query.set("timestamps", "true");
    }
    const response = await this.request(
      `/v1/transcriptions/${encodeURIComponent(jobId)}/export?${query.toString()}`,
    );
    const fallbackName =
      format === "txt" && options.timestamps
        ? "transcript_timestamps.txt"
        : `transcript.${format}`;
    const filename = parseContentDispositionFilename(
      response.headers.get("Content-Disposition"),
      fallbackName,
    );
    const blob = await response.blob();
    return { blob, filename };
  }

  async deleteTranscription(jobId: string): Promise<void> {
    await this.request(`/v1/transcriptions/${encodeURIComponent(jobId)}`, {
      method: "DELETE",
    });
  }

  async listApiKeys(): Promise<ApiKeyListResponse> {
    const response = await this.request("/v1/api-keys");
    return (await response.json()) as ApiKeyListResponse;
  }

  async createApiKey(name: string): Promise<ApiKeyCreateResponse> {
    const response = await this.request("/v1/api-keys", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name }),
    });
    return (await response.json()) as ApiKeyCreateResponse;
  }

  async revokeApiKey(keyId: string): Promise<void> {
    await this.request(`/v1/api-keys/${encodeURIComponent(keyId)}`, {
      method: "DELETE",
    });
  }
}