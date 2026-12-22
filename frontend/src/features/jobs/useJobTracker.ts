/**
 * Tracks non-terminal transcription jobs across filter/page changes and fires toast
 * notifications on any transition from (pending | queued | processing) -> (completed | failed).
 *
 * When a tracked active job disappears from the currently visible filtered/paginated list,
 * queries GET /v1/transcriptions/{id} to detect its real terminal status without missing toasts.
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";

import { ApiError, mapJobErrorCode } from "../../api/errors";
import {
  NON_TERMINAL_STATUSES,
  isTerminalJobStatus,
  type JobStatus,
  type TranscriptionListItem,
} from "../../api/types";
import { useAuth } from "../../auth/authContext";
import { useToast } from "../../components/toastContext";
import { useUploadQueue } from "../uploads/uploadQueueContext";

interface TrackedJobRecord {
  jobId: string;
  filename: string;
  status: JobStatus;
}

type TrackedJobMap = Map<string, TrackedJobRecord>;
type StringSet = Set<string>;

export interface UseJobTrackerResult {
  hasTrackedActive: boolean;
  syncWithList: (items: readonly TranscriptionListItem[], dataUpdatedAt: number) => void;
  untrackJob: (jobId: string) => void;
}

export function useJobTracker(): UseJobTrackerResult {
  const { apiClient } = useAuth();
  const { addToast } = useToast();
  const { subscribeJobAccepted } = useUploadQueue();
  const queryClient = useQueryClient();

  const trackedRef = useRef(new Map() as TrackedJobMap);
  const checkingMissingRef = useRef(new Set() as StringSet);
  const lastSyncTimestampRef = useRef(0);
  const [trackedCount, setTrackedCount] = useState(0);

  const emitTerminalToast = useCallback(
    (
      filename: string,
      status: "completed" | "failed",
      errorCode: string | null,
      errorMessage: string | null = null,
    ) => {
      if (status === "completed") {
        addToast({
          type: "success",
          title: "Транскрибация завершена",
          description: filename,
        });
      } else {
        addToast({
          type: "error",
          title: `Ошибка транскрибации: ${filename}`,
          description: mapJobErrorCode(errorCode, errorMessage),
        });
      }
    },
    [addToast],
  );

  // Immediately track newly accepted uploads (202 / 200) regardless of current filter or page.
  useEffect(() => {
    return subscribeJobAccepted((accepted, filename) => {
      if (NON_TERMINAL_STATUSES.has(accepted.status)) {
        trackedRef.current.set(accepted.job_id, {
          jobId: accepted.job_id,
          filename,
          status: accepted.status,
        });
        setTrackedCount(trackedRef.current.size);
      } else if (accepted.status === "completed" || accepted.status === "failed") {
        emitTerminalToast(filename, accepted.status, null, null);
      }
    });
  }, [emitTerminalToast, subscribeJobAccepted]);

  const untrackJob = useCallback((jobId: string) => {
    if (trackedRef.current.delete(jobId)) {
      setTrackedCount(trackedRef.current.size);
    }
  }, []);

  const syncWithList = useCallback(
    (items: readonly TranscriptionListItem[], dataUpdatedAt: number) => {
      if (dataUpdatedAt <= 0 || dataUpdatedAt === lastSyncTimestampRef.current) {
        return;
      }
      lastSyncTimestampRef.current = dataUpdatedAt;

      const visibleById = new Map<string, TranscriptionListItem>();
      for (const item of items) {
        visibleById.set(item.job_id, item);

        if (NON_TERMINAL_STATUSES.has(item.status)) {
          trackedRef.current.set(item.job_id, {
            jobId: item.job_id,
            filename: item.original_filename,
            status: item.status,
          });
        } else if (isTerminalJobStatus(item.status)) {
          const prev = trackedRef.current.get(item.job_id);
          if (prev && NON_TERMINAL_STATUSES.has(prev.status)) {
            trackedRef.current.delete(item.job_id);
            emitTerminalToast(
              item.original_filename || prev.filename,
              item.status as "completed" | "failed",
              item.error_code,
              null,
            );
          }
        }
      }

      // Check tracked active jobs that disappeared from the filtered or paginated view.
      const missingTracked: TrackedJobRecord[] = [];
      for (const record of trackedRef.current.values()) {
        if (!visibleById.has(record.jobId) && !checkingMissingRef.current.has(record.jobId)) {
          missingTracked.push(record);
        }
      }

      setTrackedCount(trackedRef.current.size);

      if (missingTracked.length === 0) {
        return;
      }

      for (const record of missingTracked) {
        checkingMissingRef.current.add(record.jobId);
        void apiClient
          .getTranscription(record.jobId)
          .then((detail) => {
            if (isTerminalJobStatus(detail.status)) {
              const wasTracked = trackedRef.current.delete(record.jobId);
              if (wasTracked) {
                emitTerminalToast(
                  detail.original_filename || record.filename,
                  detail.status as "completed" | "failed",
                  detail.error_code,
                  detail.error_message,
                );
                void queryClient.invalidateQueries({ queryKey: ["transcriptions"] });
              }
            } else {
              trackedRef.current.set(record.jobId, {
                jobId: detail.job_id,
                filename: detail.original_filename || record.filename,
                status: detail.status,
              });
            }
          })
          .catch((err: unknown) => {
            if (err instanceof ApiError && err.status === 404) {
              trackedRef.current.delete(record.jobId);
            }
          })
          .finally(() => {
            checkingMissingRef.current.delete(record.jobId);
            setTrackedCount(trackedRef.current.size);
          });
      }
    },
    [apiClient, emitTerminalToast, queryClient],
  );

  return {
    hasTrackedActive: trackedCount > 0,
    syncWithList,
    untrackJob,
  };
}