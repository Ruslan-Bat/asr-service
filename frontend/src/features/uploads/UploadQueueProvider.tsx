import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { useQueryClient } from "@tanstack/react-query";

import {
  uploadTranscriptionWithProgress,
  type UploadHandle,
  type UploadProgressEvent,
} from "../../api/client";
import { ApiError, SessionExpiredError, UploadAbortedError } from "../../api/errors";
import type { TranscriptionAcceptedResponse, TranscriptionOptions } from "../../api/types";
import { useAuth } from "../../auth/authContext";
import { useToast } from "../../components/toastContext";
import { getAppConfig } from "../../config";
import {
  DEFAULT_TRANSCRIPTION_OPTIONS,
  loadPersistedQueueFromSession,
  saveQueueToSession,
  type PersistedUploadEntry,
} from "./storage";
import {
  UploadQueueContext,
  type JobAcceptedListener,
  type UploadQueueItem,
} from "./uploadQueueContext";
import { validateUploadFile } from "./validation";

type UploadHandleMap = Map<string, UploadHandle>;
type IdSet = Set<string>;
type ListenerSet = Set<JobAcceptedListener>;

function generateId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `${Date.now()}-${Math.random().toString(16).slice(2)}-${Math.random().toString(16).slice(2)}`;
}

function restoreInitialItems(): UploadQueueItem[] {
  const persisted = loadPersistedQueueFromSession();
  return persisted.map((entry) => ({
    id: entry.id,
    idempotencyKey: generateId(),
    file: null,
    filename: entry.filename,
    sizeBytes: entry.sizeBytes,
    optionsSnapshot: { ...DEFAULT_TRANSCRIPTION_OPTIONS },
    status: entry.status,
    loadedBytes: 0,
    totalBytes: entry.sizeBytes,
    percent: 0,
    speedBytesPerSec: null,
    errorMessage: entry.errorMessage,
    retryAfterSec: null,
    retryAvailableAtMs: null,
    canRetry: false,
    createdAt: entry.createdAt,
  }));
}

interface UploadQueueProviderProps {
  children: ReactNode;
  maxConcurrent?: number;
  uploadFn?: typeof uploadTranscriptionWithProgress;
}

export function UploadQueueProvider({
  children,
  maxConcurrent,
  uploadFn = uploadTranscriptionWithProgress,
}: UploadQueueProviderProps) {
  const config = useMemo(() => getAppConfig(), []);
  const concurrencyLimit = maxConcurrent ?? config.maxConcurrentUploads;

  const { getValidAccessToken, markSessionExpired } = useAuth();
  const { addToast } = useToast();
  const queryClient = useQueryClient();

  const [items, setItems] = useState<UploadQueueItem[]>(restoreInitialItems);
  const itemsRef = useRef(items);
  itemsRef.current = items;

  const activeHandlesRef = useRef(new Map() as UploadHandleMap);
  const inFlightIdsRef = useRef(new Set() as IdSet);
  const cancelledIdsRef = useRef(new Set() as IdSet);
  const listenersRef = useRef(new Set() as ListenerSet);

  // Persist tab-scoped metadata to sessionStorage so F5 restores interrupted/error records.
  useEffect(() => {
    const persisted: PersistedUploadEntry[] = items.map((item) => ({
      id: item.id,
      filename: item.filename,
      sizeBytes: item.sizeBytes,
      status: item.status,
      errorMessage: item.errorMessage,
      createdAt: item.createdAt,
    }));
    saveQueueToSession(persisted);
  }, [items]);

  const hasActiveUploads = useMemo(
    () =>
      items.some(
        (item) =>
          item.status === "waiting" || item.status === "uploading" || item.status === "saving",
      ),
    [items],
  );

  // Warn user before accidental page reload/close while uploads are in progress.
  useEffect(() => {
    if (!hasActiveUploads) {
      return;
    }
    const handleBeforeUnload = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = "";
    };
    window.addEventListener("beforeunload", handleBeforeUnload);
    return () => window.removeEventListener("beforeunload", handleBeforeUnload);
  }, [hasActiveUploads]);

  const notifyJobAccepted = useCallback(
    (accepted: TranscriptionAcceptedResponse, filename: string) => {
      for (const listener of listenersRef.current) {
        listener(accepted, filename);
      }
    },
    [],
  );

  const subscribeJobAccepted = useCallback((listener: JobAcceptedListener) => {
    listenersRef.current.add(listener);
    return () => {
      listenersRef.current.delete(listener);
    };
  }, []);

  const startSingleUpload = useCallback(
    async (item: UploadQueueItem) => {
      if (!item.file) {
        inFlightIdsRef.current.delete(item.id);
        return;
      }

      setItems((prev) =>
        prev.map((curr) =>
          curr.id === item.id
            ? {
                ...curr,
                status: "uploading",
                loadedBytes: 0,
                totalBytes: item.sizeBytes,
                percent: 0,
                speedBytesPerSec: null,
                errorMessage: null,
                retryAfterSec: null,
                retryAvailableAtMs: null,
              }
            : curr,
        ),
      );

      try {
        // Fetch a fresh, deduplicated access token immediately before opening XHR.
        const accessToken = await getValidAccessToken();

        if (cancelledIdsRef.current.has(item.id)) {
          return;
        }

        const handle = uploadFn({
          file: item.file,
          options: item.optionsSnapshot,
          idempotencyKey: item.idempotencyKey,
          accessToken,
          onProgress: (progress: UploadProgressEvent) => {
            setItems((prev) =>
              prev.map((curr) =>
                curr.id === item.id
                  ? {
                      ...curr,
                      status: progress.phase === "saving" ? "saving" : "uploading",
                      loadedBytes: progress.loadedBytes,
                      totalBytes: progress.totalBytes,
                      percent: progress.percent,
                      speedBytesPerSec: progress.speedBytesPerSec,
                    }
                  : curr,
              ),
            );
          },
        });

        activeHandlesRef.current.set(item.id, handle);
        const accepted = await handle.promise;

        // Accepted (202 or 200 idempotent replay): remove from local queue and refresh server list.
        setItems((prev) => prev.filter((curr) => curr.id !== item.id));
        notifyJobAccepted(accepted, item.filename);
        void queryClient.invalidateQueries({ queryKey: ["transcriptions"] });
      } catch (err) {
        if (err instanceof UploadAbortedError || cancelledIdsRef.current.has(item.id)) {
          setItems((prev) => prev.filter((curr) => curr.id !== item.id));
          return;
        }

        let message = "Не удалось загрузить файл.";
        let retryAfterSec: number | null = null;
        let canRetry = true;

        if (err instanceof SessionExpiredError) {
          message = err.message;
          canRetry = true;
        } else if (err instanceof ApiError) {
          message = err.message;
          retryAfterSec = err.retryAfterSec;
          if (err.status === 401) {
            markSessionExpired();
          }
          // 400 / 413 / 415 / 422 are client payload errors where retrying the exact same file will fail.
          if (
            err.status === 400 ||
            err.status === 413 ||
            err.status === 415 ||
            err.status === 422
          ) {
            canRetry = false;
          }
        } else if (err instanceof Error && err.message) {
          message = err.message;
        }

        const retryAvailableAtMs =
          retryAfterSec !== null ? Date.now() + retryAfterSec * 1000 : null;

        setItems((prev) =>
          prev.map((curr) =>
            curr.id === item.id
              ? {
                  ...curr,
                  status: "error",
                  speedBytesPerSec: null,
                  errorMessage: message,
                  retryAfterSec,
                  retryAvailableAtMs,
                  canRetry: canRetry && curr.file !== null,
                }
              : curr,
          ),
        );

        addToast({
          type: "error",
          title: `Ошибка загрузки: ${item.filename}`,
          description: message,
        });
      } finally {
        activeHandlesRef.current.delete(item.id);
        inFlightIdsRef.current.delete(item.id);
        cancelledIdsRef.current.delete(item.id);
      }
    },
    [addToast, getValidAccessToken, markSessionExpired, notifyJobAccepted, queryClient, uploadFn],
  );

  // Pump waiting items up to concurrencyLimit whenever queue state changes.
  useEffect(() => {
    const waitingItems = items.filter(
      (item) =>
        item.status === "waiting" &&
        item.file !== null &&
        !inFlightIdsRef.current.has(item.id) &&
        !cancelledIdsRef.current.has(item.id),
    );

    const availableSlots = concurrencyLimit - inFlightIdsRef.current.size;
    if (availableSlots <= 0 || waitingItems.length === 0) {
      return;
    }

    const toLaunch = waitingItems.slice(0, availableSlots);
    for (const candidate of toLaunch) {
      inFlightIdsRef.current.add(candidate.id);
      void startSingleUpload(candidate);
    }
  }, [concurrencyLimit, items, startSingleUpload]);

  const addFiles = useCallback(
    (rawFiles: FileList | readonly File[], currentOptions: TranscriptionOptions) => {
      const fileList = Array.from(rawFiles);
      if (fileList.length === 0) {
        return;
      }

      // Freeze an immutable snapshot of form options at enqueue time.
      const snapshot: TranscriptionOptions = {
        language: currentOptions.language ? currentOptions.language.trim() : null,
        vad_filter: currentOptions.vad_filter,
        word_timestamps: currentOptions.word_timestamps,
        initial_prompt:
          currentOptions.initial_prompt && currentOptions.initial_prompt.trim()
            ? currentOptions.initial_prompt.trim()
            : null,
      };

      const now = Date.now();
      const newItems: UploadQueueItem[] = [];

      for (const file of fileList) {
        const check = validateUploadFile(file, config.maxUploadSizeBytes);
        if (!check.valid) {
          const reason = check.error ?? "Файл не прошёл проверку перед загрузкой.";
          newItems.push({
            id: generateId(),
            idempotencyKey: generateId(),
            file: null,
            filename: file.name,
            sizeBytes: file.size,
            optionsSnapshot: snapshot,
            status: "error",
            loadedBytes: 0,
            totalBytes: file.size,
            percent: 0,
            speedBytesPerSec: null,
            errorMessage: reason,
            retryAfterSec: null,
            retryAvailableAtMs: null,
            canRetry: false,
            createdAt: now,
          });
          addToast({
            type: "error",
            title: `Файл отклонён: ${file.name}`,
            description: reason,
          });
          continue;
        }

        newItems.push({
          id: generateId(),
          idempotencyKey: generateId(),
          file,
          filename: file.name,
          sizeBytes: file.size,
          optionsSnapshot: snapshot,
          status: "waiting",
          loadedBytes: 0,
          totalBytes: file.size,
          percent: 0,
          speedBytesPerSec: null,
          errorMessage: null,
          retryAfterSec: null,
          retryAvailableAtMs: null,
          canRetry: true,
          createdAt: now,
        });
      }

      setItems((prev) => [...newItems, ...prev]);
    },
    [addToast, config.maxUploadSizeBytes],
  );

  const cancelItem = useCallback(
    (id: string) => {
      const target = itemsRef.current.find((item) => item.id === id);
      cancelledIdsRef.current.add(id);

      const handle = activeHandlesRef.current.get(id);
      if (handle) {
        handle.abort();
      } else {
        setItems((prev) => prev.filter((item) => item.id !== id));
      }

      if (target) {
        addToast({
          type: "info",
          title: "Загрузка отменена",
          description: target.filename,
        });
      }
    },
    [addToast],
  );

  const retryItem = useCallback((id: string) => {
    cancelledIdsRef.current.delete(id);
    setItems((prev) =>
      prev.map((item) =>
        item.id === id && item.file !== null
          ? {
              ...item,
              status: "waiting",
              loadedBytes: 0,
              percent: 0,
              speedBytesPerSec: null,
              errorMessage: null,
              retryAfterSec: null,
              retryAvailableAtMs: null,
            }
          : item,
      ),
    );
  }, []);

  const dismissItem = useCallback((id: string) => {
    setItems((prev) => prev.filter((item) => item.id !== id));
  }, []);

  const clearInterruptedAndErrors = useCallback(() => {
    setItems((prev) =>
      prev.filter((item) => item.status !== "interrupted" && item.status !== "error"),
    );
  }, []);

  const value = useMemo(
    () => ({
      items,
      hasActiveUploads,
      addFiles,
      cancelItem,
      retryItem,
      dismissItem,
      clearInterruptedAndErrors,
      subscribeJobAccepted,
    }),
    [
      addFiles,
      cancelItem,
      clearInterruptedAndErrors,
      dismissItem,
      hasActiveUploads,
      items,
      retryItem,
      subscribeJobAccepted,
    ],
  );

  return <UploadQueueContext.Provider value={value}>{children}</UploadQueueContext.Provider>;
}