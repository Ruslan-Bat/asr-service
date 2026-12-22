import { useState } from "react";
import { AlertTriangle, AudioWaveform, LogIn, ShieldAlert } from "lucide-react";

import { useAuth } from "./authContext";
import { isSecureContextForPkce } from "./oidcManager";

export function LoginPage() {
  const { login, sessionExpired } = useAuth();
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const secureContextOk = isSecureContextForPkce();

  const handleLogin = async () => {
    setError(null);
    setSubmitting(true);
    try {
      await login();
    } catch (err) {
      setSubmitting(false);
      setError(
        err instanceof Error && err.message
          ? err.message
          : "Не удалось перенаправить на страницу входа Keycloak.",
      );
    }
  };

  return (
    <div className="flex min-h-screen items-center justify-center bg-slate-50 px-4 py-12">
      <div className="w-full max-w-md rounded-2xl border border-slate-200 bg-white p-8 shadow-sm">
        <div className="flex items-center gap-3">
          <div className="flex h-11 w-11 items-center justify-center rounded-xl bg-indigo-600 text-white">
            <AudioWaveform className="h-6 w-6" />
          </div>
          <div>
            <h1 className="text-xl font-semibold text-slate-900">ASR Service</h1>
            <p className="text-sm text-slate-500">Распознавание речи из аудио и видео</p>
          </div>
        </div>

        <p className="mt-5 text-sm leading-relaxed text-slate-600">
          Войдите в корпоративный аккаунт Keycloak, чтобы загружать медиафайлы на транскрибацию,
          скачивать текст с таймкодами и выпускать API-ключи для интеграций.
        </p>

        {sessionExpired && (
          <div className="mt-4 flex items-start gap-2.5 rounded-lg border border-amber-200 bg-amber-50 p-3 text-sm text-amber-800">
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
            <span>Ваша сессия истекла. Войдите снова — все принятые задачи сохранены.</span>
          </div>
        )}

        {!secureContextOk && (
          <div className="mt-4 flex items-start gap-2.5 rounded-lg border border-rose-200 bg-rose-50 p-3 text-sm text-rose-800">
            <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0" />
            <span>
              Браузер отключил Web Crypto API (PKCE S256) вне защищённого контекста. Откройте
              интерфейс по HTTPS или через SSH-туннель на <code>http://localhost</code>.
            </span>
          </div>
        )}

        {error && (
          <div className="mt-4 rounded-lg border border-rose-200 bg-rose-50 p-3 text-sm text-rose-800">
            {error}
          </div>
        )}

        <button
          type="button"
          disabled={submitting || !secureContextOk}
          onClick={() => {
            void handleLogin();
          }}
          className="mt-6 flex w-full items-center justify-center gap-2 rounded-xl bg-indigo-600 px-4 py-3 text-sm font-medium text-white shadow-sm transition hover:bg-indigo-700 disabled:cursor-not-allowed disabled:opacity-60"
        >
          <LogIn className="h-4 w-4" />
          {submitting ? "Перенаправление в Keycloak…" : "Войти через Keycloak"}
        </button>
      </div>
    </div>
  );
}