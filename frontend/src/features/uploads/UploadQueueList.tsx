import { useEffect, useState } from "react";
import {
  AlertCircle,
  AlertTriangle,
  Clock,
  Loader2,
  RotateCcw,
  Trash2,
  X,
} from "lucide-react";

import { formatBytes, formatMegabytesPair, formatSpeedMbPerSec } from "../../utils/format";
import { useUploadQueue, type UploadQueueItem } from "./uploadQueueContext";

function RetryCountdownButton({
  item,
  onRetry,
}: {
  item: UploadQueueItem;
  onRetry: (id: string) => void;
}) {
  const [remainingSec, setRemainingSec] = useState<number>(() => {
    if (!item.retryAvailableAtMs) {
      return 0;
    }
    return Math.max(0, Math.ceil((item.retryAvailableAtMs - Date.now()) / 1000));
  });

  useEffect(() => {
    if (!item.retryAvailableAtMs) {
      setRemainingSec(0);
      return;
    }
    const update = () => {
      const left = Math.max(0, Math.ceil((item.retryAvailableAtMs! - Date.now()) / 1000));
      setRemainingSec(left);
    };
    update();
    const timer = window.setInterval(update, 1000);
    return () => window.clearInterval(timer);
  }, [item.retryAvailableAtMs]);

  return (
    <button
      type="button"
      onClick={() => onRetry(item.id)}
      className="inline-flex items-center gap-1.5 rounded-lg border border-rose-300 bg-white px-2.5 py-1 text-xs font-medium text-rose-700 transition hover:bg-rose-50"
    >
      <RotateCcw className="h-3.5 w-3.5" />
      {remainingSec > 0 ? `Повторить (через ${remainingSec} с)` : "Повторить загрузку"}
    </button>
  );
}

export function UploadQueueList() {
  const { items, cancelItem, retryItem, dismissItem, clearInterruptedAndErrors } = useUploadQueue();

  if (items.length === 0) {
    return null;
  }

  const hasClearable = items.some(
    (item) => item.status === "interrupted" || item.status === "error",
  );

  return (
    <div className="space-y-3">
      <div className="flex items-center justify-between">
        <h3 className="text-sm font-semibold text-slate-800">
          Очередь загрузки ({items.length})
        </h3>
        {hasClearable && (
          <button
            type="button"
            onClick={clearInterruptedAndErrors}
            className="inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1 text-xs font-medium text-slate-600 transition hover:bg-slate-200/70 hover:text-slate-900"
          >
            <Trash2 className="h-3.5 w-3.5" />
            Очистить ошибки и прерванные
          </button>
        )}
      </div>

      <ul className="space-y-2.5">
        {items.map((item) => {
          const isUploading = item.status === "uploading";
          const isSaving = item.status === "saving";
          const isWaiting = item.status === "waiting";
          const isInterrupted = item.status === "interrupted";
          const isError = item.status === "error";

          return (
            <li
              key={item.id}
              className={`rounded-xl border p-3.5 ${
                isError
                  ? "border-rose-200 bg-rose-50/70"
                  : isInterrupted
                    ? "border-amber-200 bg-amber-50/70"
                    : "border-slate-200 bg-white"
              }`}
            >
              <div className="flex items-start justify-between gap-3">
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="truncate text-sm font-medium text-slate-900">
                      {item.filename}
                    </span>
                    <span className="text-xs text-slate-500">{formatBytes(item.sizeBytes)}</span>
                  </div>

                  {isWaiting && (
                    <div className="mt-1.5 flex items-center gap-1.5 text-xs text-slate-600">
                      <Clock className="h-3.5 w-3.5 text-slate-400" />
                      <span>Ожидает свободного слота загрузки…</span>
                    </div>
                  )}

                  {(isUploading || isSaving) && (
                    <div className="mt-2">
                      <div className="h-2 w-full overflow-hidden rounded-full bg-slate-200">
                        <div
                          role="progressbar"
                          aria-valuenow={item.percent}
                          aria-valuemin={0}
                          aria-valuemax={100}
                          aria-label={`Прогресс загрузки ${item.filename}`}
                          style={{ width: `${item.percent}%` }}
                          className={`h-full rounded-full transition-all duration-150 ${
                            isSaving ? "animate-pulse bg-emerald-500" : "bg-indigo-600"
                          }`}
                        />
                      </div>
                      <div className="mt-1.5 flex flex-wrap items-center justify-between gap-2 text-xs text-slate-600">
                        {isSaving ? (
                          <span className="inline-flex items-center gap-1.5 font-medium text-emerald-700">
                            <Loader2 className="h-3.5 w-3.5 animate-spin" />
                            Сохранение на сервере…
                          </span>
                        ) : (
                          <span>
                            {item.percent}% ·{" "}
                            {formatMegabytesPair(item.loadedBytes, item.totalBytes)}
                          </span>
                        )}
                        <span className="text-slate-500">
                          {isSaving ? "100%" : formatSpeedMbPerSec(item.speedBytesPerSec)}
                        </span>
                      </div>
                    </div>
                  )}

                  {isInterrupted && (
                    <div className="mt-1.5 flex items-start gap-1.5 text-xs text-amber-800">
                      <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-600" />
                      <span>
                        {item.errorMessage ??
                          "Загрузка прервана перезагрузкой страницы — добавьте файл повторно."}
                      </span>
                    </div>
                  )}

                  {isError && (
                    <div className="mt-1.5 flex items-start gap-1.5 text-xs text-rose-800">
                      <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-rose-600" />
                      <span>{item.errorMessage ?? "Не удалось загрузить файл."}</span>
                    </div>
                  )}
                </div>

                <div className="flex shrink-0 items-center gap-1.5">
                  {(isWaiting || isUploading || isSaving) && (
                    <button
                      type="button"
                      onClick={() => cancelItem(item.id)}
                      className="inline-flex items-center gap-1 rounded-lg border border-slate-300 bg-white px-2.5 py-1 text-xs font-medium text-slate-700 transition hover:bg-slate-100"
                    >
                      <X className="h-3.5 w-3.5" />
                      Отменить
                    </button>
                  )}

                  {isError && item.canRetry && (
                    <RetryCountdownButton item={item} onRetry={retryItem} />
                  )}

                  {(isError || isInterrupted) && (
                    <button
                      type="button"
                      onClick={() => dismissItem(item.id)}
                      aria-label={`Скрыть запись ${item.filename}`}
                      className="rounded-lg p-1.5 text-slate-500 transition hover:bg-black/5 hover:text-slate-800"
                    >
                      <X className="h-4 w-4" />
                    </button>
                  )}
                </div>
              </div>
            </li>
          );
        })}
      </ul>
    </div>
  );
}