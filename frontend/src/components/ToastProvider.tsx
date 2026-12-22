import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { AlertCircle, AlertTriangle, CheckCircle2, Info, X } from "lucide-react";

import { ToastContext, type ToastInput, type ToastItem, type ToastType } from "./toastContext";

const DEFAULT_DURATION_MS: Readonly<Record<ToastType, number>> = {
  success: 5000,
  info: 5000,
  warning: 8000,
  error: 8000,
};

const STYLE_BY_TYPE: Readonly<Record<ToastType, string>> = {
  success: "border-emerald-200 bg-emerald-50 text-emerald-900",
  info: "border-sky-200 bg-sky-50 text-sky-900",
  warning: "border-amber-200 bg-amber-50 text-amber-900",
  error: "border-rose-200 bg-rose-50 text-rose-900",
};

function ToastIcon({ type }: { type: ToastType }) {
  switch (type) {
    case "success":
      return <CheckCircle2 className="mt-0.5 h-5 w-5 shrink-0 text-emerald-600" />;
    case "warning":
      return <AlertTriangle className="mt-0.5 h-5 w-5 shrink-0 text-amber-600" />;
    case "error":
      return <AlertCircle className="mt-0.5 h-5 w-5 shrink-0 text-rose-600" />;
    case "info":
      return <Info className="mt-0.5 h-5 w-5 shrink-0 text-sky-600" />;
  }
}
type TimerMap = Map<string, number>;
export function ToastProvider({ children }: { children: ReactNode }) {
  const [toasts, setToasts] = useState<ToastItem[]>([]);
  const timersRef = useRef(new Map() as TimerMap);

  const dismissToast = useCallback((id: string) => {
    const timer = timersRef.current.get(id);
    if (timer !== undefined) {
      window.clearTimeout(timer);
      timersRef.current.delete(id);
    }
    setToasts((prev) => prev.filter((item) => item.id !== id));
  }, []);

  const addToast = useCallback(
    (input: ToastInput): string => {
      const id =
        typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
          ? crypto.randomUUID()
          : `${Date.now()}-${Math.random().toString(16).slice(2)}`;

      const item: ToastItem = { ...input, id };
      setToasts((prev) => [...prev.slice(-4), item]);

      const duration = input.durationMs ?? DEFAULT_DURATION_MS[input.type];
      if (duration > 0) {
        const timerId = window.setTimeout(() => {
          dismissToast(id);
        }, duration);
        timersRef.current.set(id, timerId);
      }

      return id;
    },
    [dismissToast],
  );

  useEffect(() => {
    const timers = timersRef.current;
    return () => {
      for (const timerId of timers.values()) {
        window.clearTimeout(timerId);
      }
      timers.clear();
    };
  }, []);

  const value = useMemo(
    () => ({ toasts, addToast, dismissToast }),
    [toasts, addToast, dismissToast],
  );

  return (
    <ToastContext.Provider value={value}>
      {children}
      <div
        aria-live="polite"
        aria-label="Уведомления"
        className="pointer-events-none fixed right-4 bottom-4 z-50 flex w-full max-w-sm flex-col gap-2.5"
      >
        {toasts.map((toast) => (
          <div
            key={toast.id}
            role="status"
            className={`pointer-events-auto flex items-start gap-3 rounded-xl border p-3.5 shadow-md ${STYLE_BY_TYPE[toast.type]}`}
          >
            <ToastIcon type={toast.type} />
            <div className="min-w-0 flex-1">
              <p className="text-sm font-semibold">{toast.title}</p>
              {toast.description && (
                <p className="mt-0.5 text-xs leading-relaxed opacity-90">{toast.description}</p>
              )}
            </div>
            <button
              type="button"
              onClick={() => dismissToast(toast.id)}
              aria-label="Закрыть уведомление"
              className="rounded-md p-1 opacity-70 transition hover:bg-black/5 hover:opacity-100"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        ))}
      </div>
    </ToastContext.Provider>
  );
}