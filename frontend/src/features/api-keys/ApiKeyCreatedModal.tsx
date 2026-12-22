import { useEffect, useRef, useState } from "react";
import { AlertTriangle, Check, Copy, KeyRound, Terminal, X } from "lucide-react";

import type { ApiKeyCreateResponse } from "../../api/types";
import { useToast } from "../../components/toastContext";
import { copyToClipboard } from "../../utils/clipboard";

interface ApiKeyCreatedModalProps {
  createdKey: ApiKeyCreateResponse | null;
  onClose: () => void;
}

function buildCurlExample(origin: string, apiKey: string): string {
  const baseUrl = origin.replace(/\/+$/, "");
  return [
    `curl -X POST "${baseUrl}/v1/transcriptions" \\`,
    `  -H "X-API-Key: ${apiKey}" \\`,
    `  -F "file=@sample.wav" \\`,
    `  -F "language=ru"`,
  ].join("\n");
}

export function ApiKeyCreatedModal({ createdKey, onClose }: ApiKeyCreatedModalProps) {
  const { addToast } = useToast();

  const [keyCopied, setKeyCopied] = useState(false);
  const [curlCopied, setCurlCopied] = useState(false);
  const keyTimerRef = useRef<number | null>(null);
  const curlTimerRef = useRef<number | null>(null);

  useEffect(() => {
    setKeyCopied(false);
    setCurlCopied(false);
  }, [createdKey]);

  useEffect(() => {
    if (!createdKey) {
      return;
    }
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        onClose();
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [createdKey, onClose]);

  useEffect(() => {
    return () => {
      if (keyTimerRef.current !== null) {
        window.clearTimeout(keyTimerRef.current);
      }
      if (curlTimerRef.current !== null) {
        window.clearTimeout(curlTimerRef.current);
      }
    };
  }, []);

  if (!createdKey) {
    return null;
  }

  const curlSnippet = buildCurlExample(window.location.origin, createdKey.api_key);

  const handleCopyKey = async () => {
    const result = await copyToClipboard(createdKey.api_key);
    if (result.ok) {
      setKeyCopied(true);
      addToast({
        type: "success",
        title: "API-ключ скопирован",
      });
      if (keyTimerRef.current !== null) {
        window.clearTimeout(keyTimerRef.current);
      }
      keyTimerRef.current = window.setTimeout(() => setKeyCopied(false), 2000);
    } else {
      addToast({
        type: "error",
        title: "Не удалось скопировать ключ",
        description: result.error,
      });
    }
  };

  const handleCopyCurl = async () => {
    const result = await copyToClipboard(curlSnippet);
    if (result.ok) {
      setCurlCopied(true);
      addToast({
        type: "success",
        title: "Команда curl скопирована",
      });
      if (curlTimerRef.current !== null) {
        window.clearTimeout(curlTimerRef.current);
      }
      curlTimerRef.current = window.setTimeout(() => setCurlCopied(false), 2000);
    } else {
      addToast({
        type: "error",
        title: "Не удалось скопировать команду",
        description: result.error,
      });
    }
  };

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby="api-key-created-title"
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4 backdrop-blur-xs"
    >
      <div className="w-full max-w-2xl overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-2xl">
        <div className="flex items-start justify-between gap-3 border-b border-slate-200 px-6 py-4">
          <div className="flex items-center gap-3">
            <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-xl bg-emerald-100 text-emerald-700">
              <KeyRound className="h-5 w-5" />
            </div>
            <div>
              <h2 id="api-key-created-title" className="text-base font-semibold text-slate-900">
                API-ключ «{createdKey.name}» создан
              </h2>
              <p className="text-xs text-slate-500">Префикс: {createdKey.key_prefix}…</p>
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Закрыть окно с новым ключом"
            className="rounded-lg p-1.5 text-slate-400 transition hover:bg-slate-100 hover:text-slate-700"
          >
            <X className="h-5 w-5" />
          </button>
        </div>

        <div className="space-y-5 px-6 py-5">
          <div className="flex items-start gap-2.5 rounded-xl border border-amber-300 bg-amber-50 p-3.5 text-sm text-amber-900">
            <AlertTriangle className="mt-0.5 h-5 w-5 shrink-0 text-amber-600" />
            <div>
              <p className="font-semibold">
                Сохраните ключ сейчас — повторно посмотреть его нельзя.
              </p>
              <p className="mt-0.5 text-xs text-amber-800">
                Сервер хранит только SHA-256 хеш ключа. После закрытия этого окна полный ключ будет
                недоступен, и при утере придётся выпустить новый.
              </p>
            </div>
          </div>

          <div>
            <label
              htmlFor="created-api-key-value"
              className="block text-xs font-medium text-slate-700"
            >
              Ваш секретный API-ключ
            </label>
            <div className="mt-1.5 flex flex-col gap-2 sm:flex-row">
              <input
                id="created-api-key-value"
                type="text"
                readOnly
                value={createdKey.api_key}
                onFocus={(e) => e.currentTarget.select()}
                className="w-full rounded-xl border border-slate-300 bg-slate-50 px-3.5 py-2.5 font-mono text-xs text-slate-900 select-all focus:border-indigo-500 focus:outline-none"
              />
              <button
                type="button"
                onClick={() => {
                  void handleCopyKey();
                }}
                className="inline-flex shrink-0 items-center justify-center gap-1.5 rounded-xl bg-indigo-600 px-4 py-2.5 text-sm font-medium text-white transition hover:bg-indigo-700"
              >
                {keyCopied ? (
                  <>
                    <Check className="h-4 w-4" />
                    Скопировано
                  </>
                ) : (
                  <>
                    <Copy className="h-4 w-4" />
                    Скопировать ключ
                  </>
                )}
              </button>
            </div>
          </div>

          <div>
            <div className="flex items-center justify-between gap-2">
              <span className="inline-flex items-center gap-1.5 text-xs font-medium text-slate-700">
                <Terminal className="h-3.5 w-3.5 text-slate-500" />
                Пример проверки через curl
              </span>
              <button
                type="button"
                onClick={() => {
                  void handleCopyCurl();
                }}
                className="inline-flex items-center gap-1 rounded-lg border border-slate-300 bg-white px-2.5 py-1 text-xs font-medium text-slate-700 transition hover:bg-slate-50"
              >
                {curlCopied ? (
                  <>
                    <Check className="h-3.5 w-3.5 text-emerald-600" />
                    Скопировано
                  </>
                ) : (
                  <>
                    <Copy className="h-3.5 w-3.5" />
                    Копировать curl
                  </>
                )}
              </button>
            </div>
            <pre className="mt-1.5 overflow-x-auto rounded-xl border border-slate-200 bg-slate-900 p-3.5 font-mono text-xs leading-relaxed text-slate-100">
              <code>{curlSnippet}</code>
            </pre>
          </div>
        </div>

        <div className="flex justify-end border-t border-slate-200 bg-slate-50 px-6 py-3.5">
          <button
            type="button"
            onClick={onClose}
            className="rounded-xl bg-slate-900 px-4 py-2 text-sm font-medium text-white transition hover:bg-slate-800"
          >
            Готово, ключ сохранён
          </button>
        </div>
      </div>
    </div>
  );
}