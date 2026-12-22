import { useEffect, useState } from "react";
import { AlertCircle, Loader2 } from "lucide-react";

import { useAuth } from "./authContext";
import { consumeReturnToPath } from "./oidcManager";

interface CallbackPageProps {
  onNavigate: (path: string) => void;
}

export function CallbackPage({ onNavigate }: CallbackPageProps) {
  const { completeCallbackLogin, login } = useAuth();
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  useEffect(() => {
    let active = true;

    const params = new URLSearchParams(window.location.search);
    const oidcError = params.get("error");
    if (oidcError) {
      const desc = params.get("error_description");
      setErrorMessage(
        desc ? `Ошибка авторизации Keycloak: ${desc}` : `Ошибка авторизации Keycloak (${oidcError}).`,
      );
      return;
    }

    completeCallbackLogin(window.location.href)
      .then(() => {
        if (!active) {
          return;
        }
        const returnTo = consumeReturnToPath();
        onNavigate(returnTo);
      })
      .catch((err: unknown) => {
        if (!active) {
          return;
        }
        const message =
          err instanceof Error && err.message
            ? err.message
            : "Не удалось завершить вход через Keycloak.";
        setErrorMessage(message);
      });

    return () => {
      active = false;
    };
  }, [completeCallbackLogin, onNavigate]);

  if (errorMessage) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-slate-50 px-4">
        <div className="w-full max-w-md rounded-2xl border border-rose-200 bg-white p-6 shadow-sm">
          <div className="flex items-start gap-3">
            <AlertCircle className="mt-0.5 h-6 w-6 shrink-0 text-rose-600" />
            <div>
              <h1 className="text-lg font-semibold text-slate-900">Не удалось выполнить вход</h1>
              <p className="mt-1 text-sm text-slate-600">{errorMessage}</p>
            </div>
          </div>
          <div className="mt-6 flex flex-wrap gap-3">
            <button
              type="button"
              onClick={() => {
                void login();
              }}
              className="rounded-lg bg-indigo-600 px-4 py-2 text-sm font-medium text-white transition hover:bg-indigo-700"
            >
              Повторить вход
            </button>
            <button
              type="button"
              onClick={() => onNavigate("/")}
              className="rounded-lg border border-slate-300 bg-white px-4 py-2 text-sm font-medium text-slate-700 transition hover:bg-slate-50"
            >
              На главную
            </button>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="flex min-h-screen items-center justify-center bg-slate-50 px-4">
      <div className="flex items-center gap-3 rounded-2xl border border-slate-200 bg-white px-6 py-5 shadow-sm">
        <Loader2 className="h-5 w-5 animate-spin text-indigo-600" />
        <span className="text-sm font-medium text-slate-700">
          Завершаем вход через Keycloak…
        </span>
      </div>
    </div>
  );
}