import { createContext, useContext } from "react";

import type { TranscriptionAcceptedResponse, TranscriptionOptions } from "../../api/types";

export type UploadItemStatus = "waiting" | "uploading" | "saving" | "interrupted" | "error";

export interface UploadQueueItem {
  id: string;
  idempotencyKey: string;
  file: File | null;
  filename: string;
  sizeBytes: number;
  optionsSnapshot: TranscriptionOptions;
  status: UploadItemStatus;
  loadedBytes: number;
  totalBytes: number;
  percent: number;
  speedBytesPerSec: number | null;
  errorMessage: string | null;
  retryAfterSec: number | null;
  retryAvailableAtMs: number | null;
  canRetry: boolean;
  createdAt: number;
}

export type JobAcceptedListener = (
  accepted: TranscriptionAcceptedResponse,
  filename: string,
) => void;

export interface UploadQueueContextValue {
  items: readonly UploadQueueItem[];
  hasActiveUploads: boolean;
  addFiles: (files: FileList | readonly File[], options: TranscriptionOptions) => void;
  cancelItem: (id: string) => void;
  retryItem: (id: string) => void;
  dismissItem: (id: string) => void;
  clearInterruptedAndErrors: () => void;
  subscribeJobAccepted: (listener: JobAcceptedListener) => () => void;
}

export const UploadQueueContext = createContext<UploadQueueContextValue | null>(null);

export function useUploadQueue(): UploadQueueContextValue {
  const ctx = useContext(UploadQueueContext);
  if (!ctx) {
    throw new Error("useUploadQueue must be used inside UploadQueueProvider");
  }
  return ctx;
}