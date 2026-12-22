import { useEffect, useRef, useState } from "react";
import { ChevronDown, Download, Loader2 } from "lucide-react";

import { ApiError } from "../../api/errors";
import type { ExportFormat } from "../../api/types";
import { useAuth } from "../../auth/authContext";
import { useToast } from "../../components/toastContext";
import { triggerBlobDownload } from "./downloadBlob";

interface ExportActionsProps {
  jobId: string;
  disabled?: boolean;
  compact?: boolean;
}

interface ExtraFormatOption {
  format: ExportFormat;
  timestamps: boolean;
  label: string;
  description: string;
}

const EXTRA_FORMATS: readonly ExtraFormatOption[] = [
  {
    format: "txt",
    timestamps: false,
    label: "TXT (без таймкодов)",
    description: "Сплошной текст",
  },
  {
    format: "srt",
    timestamps: false,
    label: "SRT (субтитры)",
    description: "SubRip с миллисекундами",
  },
  {
    format: "vtt",
    timestamps: false,
    label: "VTT (WebVTT)",
    description: "Веб-субтитры",
  },
  {
    format: "json",
    timestamps: false,
    label: "JSON (полные данные)",
    description: "Сегменты, слова и метаданные",
  },
];

export function ExportActions({ jobId, disabled = false, compact = false }: ExportActionsProps) {
  const { apiClient } = useAuth();
  const { addToast } = useToast();

  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [menuOpen, setMenuOpen] = useState(false);
  const containerRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!menuOpen) {
      return;
    }
    const handleOutsideClick = (event: MouseEvent) => {
      if (containerRef.current && !containerRef.current.contains(event.target as Node)) {
        setMenuOpen(false);
      }
    };
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        setMenuOpen(false);
      }
    };
    document.addEventListener("mousedown", handleOutsideClick);
    document.addEventListener("keydown", handleKeyDown);
    return () => {
      document.removeEventListener("mousedown", handleOutsideClick);
      document.removeEventListener("keydown", handleKeyDown);
    };
  }, [menuOpen]);

  const handleDownload = async (format: ExportFormat, timestamps: boolean) => {
    const key = `${format}:${timestamps ? "ts" : "plain"}`;
    setMenuOpen(false);
    setBusyKey(key);
    try {
      const { blob, filename } = await apiClient.exportTranscription(jobId, format, {
        timestamps,
      });
      triggerBlobDownload(blob, filename);
    } catch (err) {
      const message =
        err instanceof ApiError
          ? err.message
          : err instanceof Error && err.message
            ? err.message
            : "Не удалось скачать файл экспорта.";
      addToast({
        type: "error",
        title: "Ошибка скачивания",
        description: message,
      });
    } finally {
      setBusyKey(null);
    }
  };

  const isBusy = busyKey !== null;

  return (
    <div ref={containerRef} className="relative inline-flex items-stretch">
      <button
        type="button"
        disabled={disabled || isBusy}
        onClick={() => {
          void handleDownload("txt", true);
        }}
        className={`inline-flex items-center gap-1.5 rounded-l-lg bg-indigo-600 font-medium text-white transition hover:bg-indigo-700 disabled:cursor-not-allowed disabled:opacity-50 ${
          compact ? "px-2.5 py-1.5 text-xs" : "px-3.5 py-2 text-sm"
        }`}
      >
        {busyKey === "txt:ts" ? (
          <Loader2 className={compact ? "h-3.5 w-3.5 animate-spin" : "h-4 w-4 animate-spin"} />
        ) : (
          <Download className={compact ? "h-3.5 w-3.5" : "h-4 w-4"} />
        )}
        <span>{compact ? ".txt (таймкоды)" : "Скачать .txt (с таймкодами)"}</span>
      </button>

      <button
        type="button"
        disabled={disabled || isBusy}
        aria-label="Другие форматы экспорта"
        aria-expanded={menuOpen}
        aria-haspopup="menu"
        onClick={() => setMenuOpen((prev) => !prev)}
        className={`inline-flex items-center justify-center rounded-r-lg border-l border-indigo-500 bg-indigo-600 text-white transition hover:bg-indigo-700 disabled:cursor-not-allowed disabled:opacity-50 ${
          compact ? "px-1.5 py-1.5" : "px-2.5 py-2"
        }`}
      >
        <ChevronDown className={compact ? "h-3.5 w-3.5" : "h-4 w-4"} />
      </button>

      {menuOpen && (
        <div
          role="menu"
          className="absolute top-full right-0 z-30 mt-1.5 w-56 rounded-xl border border-slate-200 bg-white py-1.5 shadow-lg"
        >
          {EXTRA_FORMATS.map((option) => (
            <button
              key={`${option.format}-${option.timestamps}`}
              type="button"
              role="menuitem"
              onClick={() => {
                void handleDownload(option.format, option.timestamps);
              }}
              className="flex w-full flex-col px-3.5 py-2 text-left transition hover:bg-slate-50"
            >
              <span className="text-sm font-medium text-slate-800">{option.label}</span>
              <span className="text-xs text-slate-500">{option.description}</span>
            </button>
          ))}
        </div>
      )}
    </div>
  );
}