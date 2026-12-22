import { useMemo, useState } from "react";
import { ChevronDown, ChevronUp, Search, SlidersHorizontal } from "lucide-react";

import { getLanguageLabel, getWhisperLanguageOptions } from "../../api/languages";
import type { TranscriptionOptions } from "../../api/types";
import { getAppConfig } from "../../config";

interface UploadOptionsPanelProps {
  options: TranscriptionOptions;
  onChange: (next: TranscriptionOptions) => void;
}

export function UploadOptionsPanel({ options, onChange }: UploadOptionsPanelProps) {
  const [expanded, setExpanded] = useState(false);
  const [langSearch, setLangSearch] = useState("");
  const maxPromptChars = getAppConfig().maxInitialPromptChars;

  const allLanguages = useMemo(() => getWhisperLanguageOptions(), []);
  const filteredLanguages = useMemo(() => {
    const query = langSearch.trim().toLowerCase();
    if (!query) {
      return allLanguages;
    }
    return allLanguages.filter(
      (lang) =>
        lang.label.toLowerCase().includes(query) || lang.code.toLowerCase().includes(query),
    );
  }, [allLanguages, langSearch]);

  const promptValue = options.initial_prompt ?? "";
  const summaryLabel = [
    `Язык: ${getLanguageLabel(options.language)}`,
    options.vad_filter ? "VAD вкл." : "VAD выкл.",
    options.word_timestamps ? "Таймкоды слов" : null,
    promptValue.trim() ? "Промпт задан" : null,
  ]
    .filter(Boolean)
    .join(" · ");

  return (
    <div className="rounded-xl border border-slate-200 bg-slate-50/70">
      <button
        type="button"
        onClick={() => setExpanded((prev) => !prev)}
        aria-expanded={expanded}
        className="flex w-full items-center justify-between gap-3 px-4 py-3 text-left transition hover:bg-slate-100/70"
      >
        <div className="flex min-w-0 items-center gap-2.5">
          <SlidersHorizontal className="h-4 w-4 shrink-0 text-slate-500" />
          <span className="text-sm font-medium text-slate-800">Параметры транскрибации</span>
          <span className="truncate text-xs text-slate-500">{summaryLabel}</span>
        </div>
        {expanded ? (
          <ChevronUp className="h-4 w-4 shrink-0 text-slate-500" />
        ) : (
          <ChevronDown className="h-4 w-4 shrink-0 text-slate-500" />
        )}
      </button>

      {expanded && (
        <div className="grid gap-4 border-t border-slate-200 bg-white p-4 sm:grid-cols-2">
          <div>
            <label
              htmlFor="asr-language-search"
              className="block text-xs font-medium text-slate-700"
            >
              Язык речи (100 языков Whisper)
            </label>
            <div className="relative mt-1.5">
              <Search className="pointer-events-none absolute top-2.5 left-2.5 h-4 w-4 text-slate-400" />
              <input
                id="asr-language-search"
                type="text"
                value={langSearch}
                onChange={(e) => setLangSearch(e.target.value)}
                placeholder="Поиск языка или кода (ru, en, yue…)"
                className="w-full rounded-lg border border-slate-300 bg-white py-1.5 pr-3 pl-8 text-sm text-slate-900 placeholder:text-slate-400 focus:border-indigo-500 focus:outline-none"
              />
            </div>
            <select
              aria-label="Выбор языка распознавания"
              value={options.language ?? ""}
              onChange={(e) => {
                const val = e.target.value;
                onChange({ ...options, language: val ? val : null });
              }}
              className="mt-2 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 focus:border-indigo-500 focus:outline-none"
            >
              <option value="">Автоопределение</option>
              {filteredLanguages.map((lang) => (
                <option key={lang.code} value={lang.code}>
                  {lang.label} ({lang.code})
                </option>
              ))}
            </select>
          </div>

          <div className="flex flex-col justify-between gap-3">
            <div className="space-y-2.5">
              <label className="flex cursor-pointer items-start gap-2.5">
                <input
                  type="checkbox"
                  checked={options.vad_filter}
                  onChange={(e) => onChange({ ...options, vad_filter: e.target.checked })}
                  className="mt-0.5 h-4 w-4 rounded border-slate-300 text-indigo-600 focus:ring-indigo-500"
                />
                <span>
                  <span className="block text-sm font-medium text-slate-800">
                    Фильтр тишины (VAD)
                  </span>
                  <span className="block text-xs text-slate-500">
                    Ускоряет обработку и снижает галлюцинации на паузах (рекомендуется)
                  </span>
                </span>
              </label>

              <label className="flex cursor-pointer items-start gap-2.5">
                <input
                  type="checkbox"
                  checked={options.word_timestamps}
                  onChange={(e) => onChange({ ...options, word_timestamps: e.target.checked })}
                  className="mt-0.5 h-4 w-4 rounded border-slate-300 text-indigo-600 focus:ring-indigo-500"
                />
                <span>
                  <span className="block text-sm font-medium text-slate-800">
                    Пословные таймкоды (word_timestamps)
                  </span>
                  <span className="block text-xs text-slate-500">
                    Сохраняет таймкод каждого слова в JSON-экспорте
                  </span>
                </span>
              </label>
            </div>
          </div>

          <div className="sm:col-span-2">
            <div className="flex items-center justify-between">
              <label
                htmlFor="asr-initial-prompt"
                className="block text-xs font-medium text-slate-700"
              >
                Подсказка контекста / терминология (initial_prompt, опционально)
              </label>
              <span
                className={`text-xs ${
                  promptValue.length >= maxPromptChars ? "font-medium text-amber-700" : "text-slate-500"
                }`}
              >
                {promptValue.length} / {maxPromptChars}
              </span>
            </div>
            <textarea
              id="asr-initial-prompt"
              rows={2}
              maxLength={maxPromptChars}
              value={promptValue}
              onChange={(e) => {
                const next = e.target.value.slice(0, maxPromptChars);
                onChange({ ...options, initial_prompt: next.length > 0 ? next : null });
              }}
              placeholder="Например: имена спикеров, аббревиатуры, профессиональные термины…"
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 placeholder:text-slate-400 focus:border-indigo-500 focus:outline-none"
            />
          </div>
        </div>
      )}
    </div>
  );
}