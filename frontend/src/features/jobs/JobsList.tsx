import { useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertCircle,
  ChevronLeft,
  ChevronRight,
  Eye,
  FileAudio,
  Loader2,
  RefreshCw,
  Trash2,
} from "lucide-react";

import { ApiError, mapJobErrorCode } from "../../api/errors";
import { getLanguageLabel } from "../../api/languages";
import {
  NON_TERMINAL_STATUSES,
  type JobStatus,
  type TranscriptionListItem,
} from "../../api/types";
import { useAuth } from "../../auth/authContext";
import { ConfirmModal } from "../../components/ConfirmModal";
import { StatusBadge } from "../../components/StatusBadge";
import { useToast } from "../../components/toastContext";
import { formatBytes, formatDateTimeRu, formatDurationRu } from "../../utils/format";
import { ExportActions } from "./ExportActions";
import { useJobTracker } from "./useJobTracker";

const PAGE_LIMIT = 20;
const BASE_POLL_INTERVAL_MS = 3000;
const MAX_BACKOFF_MS = 60_000;

interface StatusFilterOption {
  value: JobStatus | "all";
  label: string;
}

const STATUS_FILTERS: readonly StatusFilterOption[] = [
  { value: "all", label: "Все" },
  { value: "queued", label: "В очереди" },
  { value: "processing", label: "Распознавание" },
  { value: "completed", label: "Готово" },
  { value: "failed", label: "Ошибка" },
  { value: "pending", label: "Ожидает очереди" },
];

interface JobsListProps {
  onOpenJob: (jobId: string) => void;
}

export function JobsList({ onOpenJob }: JobsListProps) {
  const { apiClient } = useAuth();
  const { addToast } = useToast();
  const queryClient = useQueryClient();

  const [statusFilter, setStatusFilter] = useState<JobStatus | "all">("all");
  const [offset, setOffset] = useState(0);
  const [jobToDelete, setJobToDelete] = useState<TranscriptionListItem | null>(null);

  const consecutive429Ref = useRef(0);
  const [pollIntervalMs, setPollIntervalMs] = useState(BASE_POLL_INTERVAL_MS);

  const { hasTrackedActive, syncWithList, untrackJob } = useJobTracker();

  const listQuery = useQuery({
    queryKey: ["transcriptions", { status: statusFilter, limit: PAGE_LIMIT, offset }],
    queryFn: () =>
      apiClient.listTranscriptions({
        limit: PAGE_LIMIT,
        offset,
        status: statusFilter === "all" ? null : statusFilter,
      }),
    refetchInterval: (query) => {
      const currentItems = query.state.data?.items ?? [];
      const hasVisibleActive = currentItems.some((item) => NON_TERMINAL_STATUSES.has(item.status));
      if (!hasVisibleActive && !hasTrackedActive) {
        return false;
      }
      return pollIntervalMs;
    },
    refetchIntervalInBackground: false,
  });

  // Reset backoff on successful fetch and apply exponential backoff on HTTP 429.
  useEffect(() => {
    if (listQuery.isSuccess) {
      consecutive429Ref.current = 0;
      setPollIntervalMs(BASE_POLL_INTERVAL_MS);
    }
  }, [listQuery.dataUpdatedAt, listQuery.isSuccess]);

  useEffect(() => {
    if (listQuery.isError && listQuery.error instanceof ApiError && listQuery.error.status === 429) {
      consecutive429Ref.current += 1;
      const retryMs = listQuery.error.retryAfterSec
        ? listQuery.error.retryAfterSec * 1000
        : Math.min(MAX_BACKOFF_MS, BASE_POLL_INTERVAL_MS * 2 ** consecutive429Ref.current);
      setPollIntervalMs(Math.min(MAX_BACKOFF_MS, Math.max(BASE_POLL_INTERVAL_MS, retryMs)));
    }
  }, [listQuery.error, listQuery.errorUpdatedAt, listQuery.isError]);

  useEffect(() => {
    if (listQuery.data) {
      syncWithList(listQuery.data.items, listQuery.dataUpdatedAt);
    }
  }, [listQuery.data, listQuery.dataUpdatedAt, syncWithList]);

  const deleteMutation = useMutation({
    mutationFn: (jobId: string) => apiClient.deleteTranscription(jobId),
    onSuccess: (_data, deletedJobId) => {
      untrackJob(deletedJobId);
      setJobToDelete(null);
      addToast({
        type: "success",
        title: "Задача удалена",
      });
      void queryClient.invalidateQueries({ queryKey: ["transcriptions"] });
    },
    onError: (err: unknown) => {
      const message =
        err instanceof ApiError
          ? err.message
          : err instanceof Error && err.message
            ? err.message
            : "Не удалось удалить задачу.";
      addToast({
        type: "error",
        title: "Ошибка удаления",
        description: message,
      });
    },
  });

  const items = useMemo(() => listQuery.data?.items ?? [], [listQuery.data]);
  const total = listQuery.data?.total ?? 0;

  const isPollingActive = useMemo(
    () => hasTrackedActive || items.some((item) => NON_TERMINAL_STATUSES.has(item.status)),
    [hasTrackedActive, items],
  );

  const rangeStart = total === 0 ? 0 : offset + 1;
  const rangeEnd = Math.min(offset + items.length, total);
  const canPrev = offset > 0;
  const canNext = offset + PAGE_LIMIT < total;

  return (
    <section className="rounded-2xl border border-slate-200 bg-white shadow-xs">
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-200 px-5 py-4">
        <div className="flex items-center gap-3">
          <h2 className="text-base font-semibold text-slate-900">
            Задачи транскрибации
            {total > 0 && <span className="ml-2 text-sm font-normal text-slate-500">({total})</span>}
          </h2>
          {isPollingActive && (
            <span className="inline-flex items-center gap-1.5 rounded-full bg-indigo-50 px-2.5 py-0.5 text-xs font-medium text-indigo-700">
              <Loader2 className="h-3 w-3 animate-spin" />
              Автообновление
            </span>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <div className="flex flex-wrap items-center gap-1" role="group" aria-label="Фильтр по статусу">
            {STATUS_FILTERS.map((opt) => (
              <button
                key={opt.value}
                type="button"
                onClick={() => {
                  setStatusFilter(opt.value);
                  setOffset(0);
                }}
                className={`rounded-lg px-2.5 py-1 text-xs font-medium transition ${
                  statusFilter === opt.value
                    ? "bg-indigo-600 text-white"
                    : "bg-slate-100 text-slate-700 hover:bg-slate-200"
                }`}
              >
                {opt.label}
              </button>
            ))}
          </div>

          <button
            type="button"
            disabled={listQuery.isFetching}
            onClick={() => {
              void listQuery.refetch();
            }}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 transition hover:bg-slate-50 disabled:opacity-60"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${listQuery.isFetching ? "animate-spin" : ""}`} />
            Обновить
          </button>
        </div>
      </div>

      {listQuery.isLoading && (
        <div className="flex items-center justify-center gap-2.5 px-6 py-12 text-sm text-slate-600">
          <Loader2 className="h-5 w-5 animate-spin text-indigo-600" />
          Загрузка списка задач…
        </div>
      )}

      {listQuery.isError && !listQuery.data && (
        <div className="p-6">
          <div className="flex items-start gap-2.5 rounded-xl border border-rose-200 bg-rose-50 p-4 text-sm text-rose-800">
            <AlertCircle className="mt-0.5 h-5 w-5 shrink-0 text-rose-600" />
            <div className="flex-1">
              <p className="font-medium">Не удалось загрузить список задач</p>
              <p className="mt-0.5 text-xs">
                {listQuery.error instanceof Error
                  ? listQuery.error.message
                  : "Неизвестная ошибка при обращении к API."}
              </p>
            </div>
            <button
              type="button"
              onClick={() => {
                void listQuery.refetch();
              }}
              className="rounded-lg bg-rose-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-rose-700"
            >
              Повторить
            </button>
          </div>
        </div>
      )}

      {!listQuery.isLoading && listQuery.data && items.length === 0 && (
        <div className="px-6 py-12 text-center">
          <FileAudio className="mx-auto h-10 w-10 text-slate-300" />
          <p className="mt-3 text-sm font-medium text-slate-700">
            {statusFilter === "all"
              ? "У вас пока нет задач транскрибации"
              : "Нет задач с выбранным статусом"}
          </p>
          <p className="mt-1 text-xs text-slate-500">
            {statusFilter === "all"
              ? "Загрузите аудио- или видеофайл выше, чтобы начать распознавание."
              : "Попробуйте сбросить фильтр, чтобы увидеть остальные задачи."}
          </p>
        </div>
      )}

      {items.length > 0 && (
        <ul className="divide-y divide-slate-200">
          {items.map((job) => {
            const isCompleted = job.status === "completed";
            const isFailed = job.status === "failed";
            const isProcessing = job.status === "processing";
            const langLabel = getLanguageLabel(job.detected_language ?? job.language);

            return (
              <li
                key={job.job_id}
                className="flex flex-col gap-3 px-5 py-4 transition hover:bg-slate-50/70 sm:flex-row sm:items-center sm:justify-between"
              >
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2.5">
                    <button
                      type="button"
                      onClick={() => onOpenJob(job.job_id)}
                      className="max-w-full truncate text-left text-sm font-semibold text-slate-900 hover:text-indigo-600"
                    >
                      {job.original_filename}
                    </button>
                    <StatusBadge status={job.status} />
                  </div>

                  <div className="mt-1.5 flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-slate-500">
                    <span>{formatDateTimeRu(job.created_at)}</span>
                    <span>{formatBytes(job.file_size_bytes)}</span>
                    {job.duration_sec !== null && (
                      <span>Длительность: {formatDurationRu(job.duration_sec)}</span>
                    )}
                    {(job.detected_language || job.language) && <span>Язык: {langLabel}</span>}
                    {job.processing_time_sec !== null && (
                      <span>Обработано за {job.processing_time_sec.toFixed(1)} с</span>
                    )}
                  </div>

                  {isFailed && (
                    <div className="mt-2 flex items-start gap-1.5 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-800">
                      <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-rose-600" />
                      <span>{mapJobErrorCode(job.error_code)}</span>
                    </div>
                  )}
                </div>

                <div className="flex shrink-0 flex-wrap items-center gap-2">
                  <button
                    type="button"
                    onClick={() => onOpenJob(job.job_id)}
                    className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-700 transition hover:bg-slate-100"
                  >
                    <Eye className="h-3.5 w-3.5" />
                    {isCompleted ? "Открыть" : "Подробнее"}
                  </button>

                  {isCompleted && <ExportActions jobId={job.job_id} compact />}

                  <button
                    type="button"
                    disabled={isProcessing}
                    title={
                      isProcessing
                        ? "Нельзя удалить задачу во время распознавания"
                        : "Удалить задачу и медиафайл"
                    }
                    onClick={() => setJobToDelete(job)}
                    aria-label={`Удалить задачу ${job.original_filename}`}
                    className="inline-flex items-center justify-center rounded-lg border border-slate-300 bg-white p-1.5 text-slate-500 transition hover:border-rose-300 hover:bg-rose-50 hover:text-rose-600 disabled:cursor-not-allowed disabled:opacity-40"
                  >
                    <Trash2 className="h-4 w-4" />
                  </button>
                </div>
              </li>
            );
          })}
        </ul>
      )}

      {total > PAGE_LIMIT && (
        <div className="flex flex-wrap items-center justify-between gap-3 border-t border-slate-200 px-5 py-3 text-xs text-slate-600">
          <span>
            Показано {rangeStart}–{rangeEnd} из {total}
          </span>
          <div className="flex items-center gap-2">
            <button
              type="button"
              disabled={!canPrev}
              onClick={() => setOffset((prev) => Math.max(0, prev - PAGE_LIMIT))}
              className="inline-flex items-center gap-1 rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 font-medium text-slate-700 transition hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-40"
            >
              <ChevronLeft className="h-4 w-4" />
              Назад
            </button>
            <button
              type="button"
              disabled={!canNext}
              onClick={() => setOffset((prev) => prev + PAGE_LIMIT)}
              className="inline-flex items-center gap-1 rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 font-medium text-slate-700 transition hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-40"
            >
              Вперёд
              <ChevronRight className="h-4 w-4" />
            </button>
          </div>
        </div>
      )}

      <ConfirmModal
        open={jobToDelete !== null}
        title="Удалить задачу транскрибации?"
        description={
          jobToDelete
            ? `Файл «${jobToDelete.original_filename}», текст транскрибации и исходное медиа будут удалены без возможности восстановления.`
            : ""
        }
        confirmLabel="Удалить"
        busy={deleteMutation.isPending}
        onCancel={() => setJobToDelete(null)}
        onConfirm={() => {
          if (jobToDelete) {
            deleteMutation.mutate(jobToDelete.job_id);
          }
        }}
      />
    </section>
  );
}