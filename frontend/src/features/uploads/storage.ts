/**
 * Browser storage helpers:
 * - localStorage: user's transcription form options (shared across tabs)
 * - sessionStorage: tab-scoped local upload queue metadata (survives F5 without cross-tab conflicts)
 */

import type { TranscriptionOptions } from "../../api/types";

const OPTIONS_STORAGE_KEY = "asr_upload_options_v1";
const QUEUE_STORAGE_KEY = "asr_upload_queue_v1";

export const DEFAULT_TRANSCRIPTION_OPTIONS: TranscriptionOptions = {
  language: null,
  vad_filter: true,
  word_timestamps: false,
  initial_prompt: null,
};

export type PersistedQueueStatus = "waiting" | "uploading" | "saving" | "interrupted" | "error";

export interface PersistedUploadEntry {
  id: string;
  filename: string;
  sizeBytes: number;
  status: PersistedQueueStatus;
  errorMessage: string | null;
  createdAt: number;
}

export function loadSavedUploadOptions(): TranscriptionOptions {
  try {
    const raw = window.localStorage.getItem(OPTIONS_STORAGE_KEY);
    if (!raw) {
      return { ...DEFAULT_TRANSCRIPTION_OPTIONS };
    }
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object") {
      return { ...DEFAULT_TRANSCRIPTION_OPTIONS };
    }
    const obj = parsed as Record<string, unknown>;
    return {
      language: typeof obj.language === "string" && obj.language.trim() ? obj.language.trim() : null,
      vad_filter: typeof obj.vad_filter === "boolean" ? obj.vad_filter : true,
      word_timestamps: typeof obj.word_timestamps === "boolean" ? obj.word_timestamps : false,
      initial_prompt:
        typeof obj.initial_prompt === "string" && obj.initial_prompt.length > 0
          ? obj.initial_prompt.slice(0, 500)
          : null,
    };
  } catch {
    return { ...DEFAULT_TRANSCRIPTION_OPTIONS };
  }
}

export function saveUploadOptions(options: TranscriptionOptions): void {
  try {
    window.localStorage.setItem(OPTIONS_STORAGE_KEY, JSON.stringify(options));
  } catch {
    // Ignore storage quota / privacy mode errors.
  }
}

export function loadPersistedQueueFromSession(): PersistedUploadEntry[] {
  try {
    const raw = window.sessionStorage.getItem(QUEUE_STORAGE_KEY);
    if (!raw) {
      return [];
    }
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) {
      return [];
    }
    const restored: PersistedUploadEntry[] = [];
    for (const item of parsed) {
      if (!item || typeof item !== "object") {
        continue;
      }
      const entry = item as Record<string, unknown>;
      if (
        typeof entry.id !== "string" ||
        typeof entry.filename !== "string" ||
        typeof entry.sizeBytes !== "number"
      ) {
        continue;
      }
      const rawStatus = entry.status;
      const wasActive =
        rawStatus === "waiting" || rawStatus === "uploading" || rawStatus === "saving";

      if (wasActive || rawStatus === "interrupted") {
        restored.push({
          id: entry.id,
          filename: entry.filename,
          sizeBytes: entry.sizeBytes,
          status: "interrupted",
          errorMessage: "Загрузка прервана перезагрузкой страницы — добавьте файл повторно.",
          createdAt: typeof entry.createdAt === "number" ? entry.createdAt : Date.now(),
        });
      } else if (rawStatus === "error") {
        restored.push({
          id: entry.id,
          filename: entry.filename,
          sizeBytes: entry.sizeBytes,
          status: "error",
          errorMessage:
            typeof entry.errorMessage === "string"
              ? entry.errorMessage
              : "Ошибка загрузки файла.",
          createdAt: typeof entry.createdAt === "number" ? entry.createdAt : Date.now(),
        });
      }
    }
    return restored;
  } catch {
    return [];
  }
}

export function saveQueueToSession(entries: readonly PersistedUploadEntry[]): void {
  try {
    if (entries.length === 0) {
      window.sessionStorage.removeItem(QUEUE_STORAGE_KEY);
    } else {
      window.sessionStorage.setItem(QUEUE_STORAGE_KEY, JSON.stringify(entries));
    }
  } catch {
    // Ignore storage quota errors.
  }
}