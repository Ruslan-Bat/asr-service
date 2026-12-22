import { useEffect, useMemo, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  AlertCircle,
  AlertTriangle,
  Check,
  Copy,
  Info,
  Loader2,
  Play,
  VolumeX,
  X,
} from "lucide-react";

import { mapJobErrorCode } from "../../api/errors";
import { getLanguageLabel } from "../../api/languages";
import { NON_TERMINAL_STATUSES } from "../../api/types";
import { useAuth } from "../../auth/authContext";
import { StatusBadge } from "../../components/StatusBadge";
import { useToast } from "../../components/toastContext";
import { copyToClipboard } from "../../utils/clipboard";
import { formatBytes, formatDateTimeRu, formatDurationRu } from "../../utils/format";
import {
  formatHmsTimestamp,
  formatParagraphsWithTimestamps,
  groupSegmentsIntoParagraphs,
} from "../../utils/paragraphs";
import { isVideoMedia } from "../uploads/validation";
import { ExportActions } from "./ExportActions";

type TranscriptViewMode = "paragraphs" | "segments";

interface JobDetailModalProps {
  jobId: string | null;
  onClose: () => void;
}

export function JobDetailModal({ jobId, onClose }: JobDetailModalProps) {
  const { apiClient } = useAuth();
  const { addToast } = useToast();

  const [viewMode, setViewMode] = useState<TranscriptViewMode>("paragraphs");
  const [copied, setCopied] = useState(false);
  const [mediaRefreshAttempted, setMediaRefreshAttempted] = useState(false);
  const [mediaUnsupported, setMediaUnsupported] = useState(false);

  const mediaRef = useRef<HTMLMediaElement | null>(null);
  const pendingSeekRef = useRef<number | null>(null);
  const copyTimerRef = useRef<number | null>(null);

  // Reset per-job player/UI flags whenever a different job is opened.
  useEffect(() => {
    setViewMode("paragraphs");
    setCopied(false);
    setMediaRefreshAttempted(false);
    setMediaUnsupported(false);
    pendingSeekRef.current = null;
  }, [jobId]);

  useEffect(() => {
    if (!jobId) {
      return;
    }
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        onClose();
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [jobId, onClose]);

  useEffect(() => {
    return () => {
      if (copyTimerRef.current !== null) {
        window.clearTimeout(copyTimerRef.current);
      }
    };
  }, []);

  const detailQuery = useQuery({
    queryKey: ["transcription-detail", jobId],
    enabled: jobId !== null,
    queryFn: () => apiClient.getTranscription(jobId!, { includeMediaUrl: true }),
    refetchInterval: (query) => {
      const st = query.state.data?.status;
      return st && NON_TERMINAL_STATUSES.has(st) ? 3000 : false;
    },
    refetchIntervalInBackground: false,
  });

  const detail = detailQuery.data ?? null;

  const paragraphs = useMemo(() => {
    if (!detail) {
      return [];
    }
    const grouped = groupSegmentsIntoParagraphs(detail.segments ?? []);
    if (grouped.length > 0) {
      return grouped;
    }
    const trimmed = detail.text?.trim() ?? "";
    if (trimmed) {
      return [{ start: 0, end: 0, text: trimmed }];
    }
    return [];
  }, [detail]);

  const nonEmptySegments = useMemo(() => {
    if (!detail?.segments) {
      return [];
    }
    return detail.segments.filter((seg) => seg.text.trim().length > 0);
  }, [detail]);

  if (!jobId) {
    return null;
  }

  const isCompleted = detail?.status === "completed";
  const isPurged = detail?.transcript_purged_at !== null && detail?.transcript_purged_at !== undefined;
  const isEmptySpeech =
    Boolean(detail && isCompleted && !isPurged && paragraphs.length === 0 && nonEmptySegments.length === 0);

  const canPlayMedia = Boolean(detail?.media_url && !mediaUnsupported);
  const renderAsVideo = detail ? isVideoMedia(detail.content_type, detail.original_filename) : false;

  const handleMediaError = () => {
    if (!mediaRefreshAttempted) {
      const currentPos = mediaRef.current?.currentTime ?? 0;
      if (Number.isFinite(currentPos) && currentPos > 0) {
        pendingSeekRef.current = currentPos;
      }
      setMediaRefreshAttempted(true);
      void detailQuery.refetch();
      return;
    }
    setMediaUnsupported(true);
  };

  const handleLoadedMetadata = () => {
    const mediaEl = mediaRef.current;
    const seekSec = pendingSeekRef.current;
    if (mediaEl && seekSec !== null && Number.isFinite(seekSec)) {
      try {
        mediaEl.currentTime = seekSec;
      } catch {
        // Ignore seek errors on streams without seekable metadata.
      }
      pendingSeekRef.current = null;
    }
  };

  const handleSeekTo = (seconds: number) => {
    const mediaEl = mediaRef.current;
    if (!mediaEl || !canPlayMedia) {
      return;
    }
    try {
      mediaEl.currentTime = Math.max(0, seconds);
      void mediaEl.play().catch(() => undefined);
    } catch {
      // Ignore browser playback restrictions.
    }
  };

  const handleCopyText = async () => {
    if (!detail || isPurged) {
      return;
    }
    const textToCopy =
      viewMode === "paragraphs"
        ? formatParagraphsWithTimestamps(detail.text, detail.segments)
        : nonEmptySegments
            .map(
              (seg) =>
                `[${formatHmsTimestamp(seg.start)} - ${formatHmsTimestamp(seg.end)}] ${seg.text.trim()}`,
            )
            .join("\n");

    const finalText = textToCopy || detail.text?.trim() || "";
    if (!finalText) {
      return;
    }

    const result = await copyToClipboard(finalText);
    if (result.ok) {
      setCopied(true);
      addToast({ type: "success", title: "Текст скопирован в буфер обмена" });
      if (copyTimerRef.current !== null) {
        window.clearTimeout(copyTimerRef.current);
      }
      copyTimerRef.current = window.setTimeout(() => setCopied(false), 2000);
    } else {
      addToast({
        type: "error",
        title: "Не удалось скопировать",
        description: result.error,
      });
    }
  };

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby="job-detail-title"
      onClick={(event) => {
        if (event.target === event.currentTarget) {
          onClose();
        }
      }}
      className="fixed inset-0 z-40 flex items-center justify-center bg-slate-900/50 p-3 backdrop-blur-xs sm:p-6"
    >
      <div className="flex max-h-[90vh] w-full max-w-4xl flex-col overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-2xl">
        <div className="flex items-start justify-between gap-4 border-b border-slate-200 px-5 py-4">
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-center gap-2.5">
              <h2 id="job-detail-title" className="truncate text-base font-semibold text-slate-900">
                {detail?.original_filename ?? "Загрузка задачи…"}
              </h2>
              {detail && <StatusBadge status={detail.status} />}
            </div>
            {detail && (
              <div className="mt-1.5 flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-slate-500">
                <span>Создано: {formatDateTimeRu(detail.created_at)}</span>
                <span>Размер: {formatBytes(detail.file_size_bytes)}</span>
                {detail.duration_sec !== null && (
                  <span>Длительность: {formatDurationRu(detail.duration_sec)}</span>
                )}
                {(detail.detected_language || detail.language) && (
                  <span>
                    Язык: {getLanguageLabel(detail.detected_language ?? detail.language)}
                    {detail.language_probability !== null
                      ? ` (${Math.round(detail.language_probability * 100)}%)`
                      : ""}
                  </span>
                )}
                {detail.processing_time_sec !== null && (
                  <span>Обработка: {detail.processing_time_sec.toFixed(1)} с</span>
                )}
              </div>
            )}
          </div>

          <button
            type="button"
            onClick={onClose}
            aria-label="Закрыть карточку задачи"
            className="rounded-lg p-1.5 text-slate-400 transition hover:bg-slate-100 hover:text-slate-700"
          >
            <X className="h-5 w-5" />
          </button>
        </div>

        <div className="flex-1 space-y-5 overflow-y-auto px-5 py-5">
          {detailQuery.isLoading && (
            <div className="flex items-center justify-center gap-2.5 py-12 text-sm text-slate-600">
              <Loader2 className="h-5 w-5 animate-spin text-indigo-600" />
              Загрузка результатов транскрибации…
            </div>
          )}

          {detailQuery.isError && !detail && (
            <div className="flex items-start gap-2.5 rounded-xl border border-rose-200 bg-rose-50 p-4 text-sm text-rose-800">
              <AlertCircle className="mt-0.5 h-5 w-5 shrink-0 text-rose-600" />
              <div>
                <p className="font-medium">Не удалось загрузить детали задачи</p>
                <p className="mt-0.5 text-xs">
                  {detailQuery.error instanceof Error
                    ? detailQuery.error.message
                    : "Попробуйте открыть задачу снова."}
                </p>
              </div>
            </div>
          )}

          {detail && (
            <>
              {/* Media player section */}
              {detail.media_url ? (
                mediaUnsupported ? (
                  <div className="flex items-start gap-2.5 rounded-xl border border-amber-200 bg-amber-50 p-3.5 text-sm text-amber-900">
                    <VolumeX className="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
                    <span>
                      Воспроизведение этого формата не поддерживается браузером, но текст доступен.
                    </span>
                  </div>
                ) : (
                  <div className="rounded-xl border border-slate-200 bg-slate-50 p-3">
                    {renderAsVideo ? (
                      <video
                        ref={(el) => {
                          mediaRef.current = el;
                        }}
                        src={detail.media_url}
                        controls
                        preload="metadata"
                        onError={handleMediaError}
                        onLoadedMetadata={handleLoadedMetadata}
                        className="max-h-72 w-full rounded-lg bg-black"
                      />
                    ) : (
                      <audio
                        ref={(el) => {
                          mediaRef.current = el;
                        }}
                        src={detail.media_url}
                        controls
                        preload="metadata"
                        onError={handleMediaError}
                        onLoadedMetadata={handleLoadedMetadata}
                        className="w-full"
                      />
                    )}
                    <p className="mt-2 text-xs text-slate-500">
                      Нажмите на любой таймкод ниже, чтобы перейти к нужному моменту записи.
                    </p>
                  </div>
                )
              ) : (
                <div className="flex items-center gap-2 rounded-xl border border-slate-200 bg-slate-50 px-3.5 py-2.5 text-xs text-slate-600">
                  <Info className="h-4 w-4 shrink-0 text-slate-400" />
                  <span>Исходный медиафайл удалён по сроку хранения — воспроизведение недоступно.</span>
                </div>
              )}

              {/* Failed job error block */}
              {detail.status === "failed" && (
                <div className="rounded-xl border border-rose-200 bg-rose-50 p-4 text-sm text-rose-900">
                  <div className="flex items-start gap-2.5">
                    <AlertCircle className="mt-0.5 h-5 w-5 shrink-0 text-rose-600" />
                    <div>
                      <p className="font-semibold">Транскрибация завершилась с ошибкой</p>
                      <p className="mt-1 text-sm">
                        {mapJobErrorCode(detail.error_code, detail.error_message)}
                      </p>
                      {detail.error_code && (
                        <p className="mt-1.5 font-mono text-xs text-rose-700">
                          Код: {detail.error_code}
                          {detail.error_message ? ` — ${detail.error_message}` : ""}
                        </p>
                      )}
                    </div>
                  </div>
                </div>
              )}

              {/* Non-terminal in-progress info */}
              {NON_TERMINAL_STATUSES.has(detail.status) && (
                <div className="flex items-center gap-3 rounded-xl border border-indigo-200 bg-indigo-50 p-4 text-sm text-indigo-900">
                  <Loader2 className="h-5 w-5 shrink-0 animate-spin text-indigo-600" />
                  <span>
                    Задача ещё обрабатывается. Страница обновится автоматически сразу после
                    завершения распознавания.
                  </span>
                </div>
              )}

              {/* Completed transcript states */}
              {isCompleted && isPurged && (
                <div className="flex items-start gap-2.5 rounded-xl border border-amber-200 bg-amber-50 p-4 text-sm text-amber-900">
                  <AlertTriangle className="mt-0.5 h-5 w-5 shrink-0 text-amber-600" />
                  <div>
                    <p className="font-semibold">Текст удалён по политике хранения</p>
                    <p className="mt-0.5 text-xs text-amber-800">
                      Очищено: {formatDateTimeRu(detail.transcript_purged_at)}. Экспорт текста для
                      этой задачи больше недоступен.
                    </p>
                  </div>
                </div>
              )}

              {isCompleted && isEmptySpeech && (
                <div className="flex items-center gap-2.5 rounded-xl border border-slate-200 bg-slate-50 p-4 text-sm text-slate-700">
                  <Info className="h-5 w-5 shrink-0 text-slate-400" />
                  <span>Речь в записи не обнаружена.</span>
                </div>
              )}

              {isCompleted && !isPurged && !isEmptySpeech && (
                <div className="space-y-3">
                  <div className="flex flex-wrap items-center justify-between gap-3">
                    <div
                      role="tablist"
                      aria-label="Режим отображения текста"
                      className="inline-flex rounded-lg border border-slate-200 bg-slate-100 p-0.5"
                    >
                      <button
                        type="button"
                        role="tab"
                        aria-selected={viewMode === "paragraphs"}
                        onClick={() => setViewMode("paragraphs")}
                        className={`rounded-md px-3 py-1.5 text-xs font-medium transition ${
                          viewMode === "paragraphs"
                            ? "bg-white text-slate-900 shadow-xs"
                            : "text-slate-600 hover:text-slate-900"
                        }`}
                      >
                        Абзацы ({paragraphs.length})
                      </button>
                      <button
                        type="button"
                        role="tab"
                        aria-selected={viewMode === "segments"}
                        disabled={nonEmptySegments.length === 0}
                        onClick={() => setViewMode("segments")}
                        className={`rounded-md px-3 py-1.5 text-xs font-medium transition disabled:cursor-not-allowed disabled:opacity-40 ${
                          viewMode === "segments"
                            ? "bg-white text-slate-900 shadow-xs"
                            : "text-slate-600 hover:text-slate-900"
                        }`}
                      >
                        Сегменты ({nonEmptySegments.length})
                      </button>
                    </div>

                    <button
                      type="button"
                      onClick={() => {
                        void handleCopyText();
                      }}
                      className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 transition hover:bg-slate-50"
                    >
                      {copied ? (
                        <>
                          <Check className="h-3.5 w-3.5 text-emerald-600" />
                          Скопировано
                        </>
                      ) : (
                        <>
                          <Copy className="h-3.5 w-3.5" />
                          Копировать текст
                        </>
                      )}
                    </button>
                  </div>

                  {viewMode === "paragraphs" ? (
                    <div className="space-y-3">
                      {paragraphs.map((para, idx) => (
                        <div
                          key={`${para.start}-${para.end}-${idx}`}
                          className="rounded-xl border border-slate-200 bg-slate-50/60 p-3.5"
                        >
                          <button
                            type="button"
                            disabled={!canPlayMedia}
                            onClick={() => handleSeekTo(para.start)}
                            title={
                              canPlayMedia
                                ? "Перейти к этому моменту в плеере"
                                : "Плеер недоступен"
                            }
                            className="inline-flex items-center gap-1.5 rounded-md bg-indigo-50 px-2 py-0.5 font-mono text-xs font-medium text-indigo-700 transition hover:bg-indigo-100 disabled:cursor-default disabled:bg-slate-200/70 disabled:text-slate-600"
                          >
                            {canPlayMedia && <Play className="h-3 w-3" />}
                            [{formatHmsTimestamp(para.start)} - {formatHmsTimestamp(para.end)}]
                          </button>
                          <p className="mt-2 text-sm leading-relaxed text-slate-800">{para.text}</p>
                        </div>
                      ))}
                    </div>
                  ) : (
                    <div className="divide-y divide-slate-200 rounded-xl border border-slate-200 bg-white">
                      {nonEmptySegments.map((seg) => (
                        <div
                          key={`${seg.id}-${seg.start}`}
                          className="flex flex-col gap-2 px-3.5 py-2.5 sm:flex-row sm:items-start"
                        >
                          <button
                            type="button"
                            disabled={!canPlayMedia}
                            onClick={() => handleSeekTo(seg.start)}
                            className="inline-flex shrink-0 items-center gap-1 rounded-md bg-indigo-50 px-2 py-0.5 font-mono text-xs font-medium text-indigo-700 transition hover:bg-indigo-100 disabled:cursor-default disabled:bg-slate-100 disabled:text-slate-600"
                          >
                            {canPlayMedia && <Play className="h-3 w-3" />}
                            {formatHmsTimestamp(seg.start)} – {formatHmsTimestamp(seg.end)}
                          </button>
                          <p className="text-sm leading-relaxed text-slate-800">{seg.text.trim()}</p>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              )}
            </>
          )}
        </div>

        <div className="flex flex-wrap items-center justify-between gap-3 border-t border-slate-200 bg-slate-50 px-5 py-3.5">
          <div className="text-xs text-slate-500">
            {detail ? `ID: ${detail.job_id}` : ""}
          </div>
          <div className="flex flex-wrap items-center gap-2.5">
            {detail && (
              <ExportActions
                jobId={detail.job_id}
                disabled={!isCompleted || isPurged}
              />
            )}
            <button
              type="button"
              onClick={onClose}
              className="rounded-lg border border-slate-300 bg-white px-4 py-2 text-sm font-medium text-slate-700 transition hover:bg-slate-100"
            >
              Закрыть
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}