import type { ReactNode } from "react";
import { AlertTriangle, AudioWaveform, KeyRound, LogOut, Mic, User } from "lucide-react";

import { useAuth } from "../auth/authContext";

export type AppTab = "transcriptions" | "api-keys";

interface LayoutProps {
  activeTab: AppTab;
  onSelectTab: (tab: AppTab) => void;
  children: ReactNode;
}

export function Layout({ activeTab, onSelectTab, children }: LayoutProps) {
  const { profile, sessionExpired, login, logout } = useAuth();

  return (
    <div className="flex min-h-screen flex-col bg-slate-50">
      <header className="sticky top-0 z-30 border-b border-slate-200 bg-white/95 backdrop-blur-xs">
        <div className="mx-auto flex max-w-6xl flex-wrap items-center justify-between gap-4 px-4 py-3 sm:px-6">
          <div className="flex items-center gap-6">
            <button
              type="button"
              onClick={() => onSelectTab("transcriptions")}
              className="flex items-center gap-2.5 text-left"
            >
              <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-indigo-600 text-white">
                <AudioWaveform className="h-5 w-5" />
              </div>
              <div>
                <div className="text-sm font-semibold text-slate-900">ASR Service</div>
                <div className="text-xs text-slate-500">Faster-Whisper</div>
              </div>
            </button>

            <nav aria-label="Основная навигация" className="flex items-center gap-1">
              <button
                type="button"
                onClick={() => onSelectTab("transcriptions")}
                className={`inline-flex items-center gap-2 rounded-lg px-3 py-2 text-sm font-medium transition ${
                  activeTab === "transcriptions"
                    ? "bg-indigo-50 text-indigo-700"
                    : "text-slate-600 hover:bg-slate-100 hover:text-slate-900"
                }`}
              >
                <Mic className="h-4 w-4" />
                Транскрибация
              </button>
              <button
                type="button"
                onClick={() => onSelectTab("api-keys")}
                className={`inline-flex items-center gap-2 rounded-lg px-3 py-2 text-sm font-medium transition ${
                  activeTab === "api-keys"
                    ? "bg-indigo-50 text-indigo-700"
                    : "text-slate-600 hover:bg-slate-100 hover:text-slate-900"
                }`}
              >
                <KeyRound className="h-4 w-4" />
                API-ключи
              </button>
            </nav>
          </div>

          <div className="flex items-center gap-3">
            {profile && (
              <div className="hidden items-center gap-2 rounded-lg border border-slate-200 bg-slate-50 px-3 py-1.5 text-xs text-slate-700 sm:flex">
                <User className="h-3.5 w-3.5 text-slate-500" />
                <div className="max-w-48 truncate">
                  <span className="font-medium text-slate-900">{profile.displayName}</span>
                  {profile.email && profile.email !== profile.displayName && (
                    <span className="ml-1.5 text-slate-500">({profile.email})</span>
                  )}
                </div>
              </div>
            )}

            <button
              type="button"
              onClick={() => {
                void logout();
              }}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-sm font-medium text-slate-700 transition hover:bg-slate-100"
            >
              <LogOut className="h-4 w-4" />
              Выйти
            </button>
          </div>
        </div>
      </header>

      {sessionExpired && (
        <div className="border-b border-amber-200 bg-amber-50">
          <div className="mx-auto flex max-w-6xl flex-wrap items-center justify-between gap-3 px-4 py-2.5 text-sm text-amber-900 sm:px-6">
            <div className="flex items-center gap-2">
              <AlertTriangle className="h-4 w-4 shrink-0 text-amber-600" />
              <span>Сессия истекла. Войдите заново, чтобы продолжить загрузку и просмотр задач.</span>
            </div>
            <button
              type="button"
              onClick={() => {
                void login();
              }}
              className="rounded-lg bg-amber-600 px-3 py-1 text-xs font-medium text-white transition hover:bg-amber-700"
            >
              Войти заново
            </button>
          </div>
        </div>
      )}

      <main className="mx-auto w-full max-w-6xl flex-1 px-4 py-6 sm:px-6">{children}</main>
    </div>
  );
}