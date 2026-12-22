import { useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertCircle,
  CheckCircle2,
  KeyRound,
  Loader2,
  Plus,
  RefreshCw,
  ShieldOff,
  XCircle,
} from "lucide-react";

import { ApiError } from "../../api/errors";
import type { ApiKeyCreateResponse, ApiKeyListItem } from "../../api/types";
import { useAuth } from "../../auth/authContext";
import { ConfirmModal } from "../../components/ConfirmModal";
import { useToast } from "../../components/toastContext";
import { formatDateTimeRu } from "../../utils/format";
import { ApiKeyCreatedModal } from "./ApiKeyCreatedModal";

const MAX_KEY_NAME_LENGTH = 128;

export function ApiKeysPage() {
  const { apiClient } = useAuth();
  const { addToast } = useToast();
  const queryClient = useQueryClient();

  const [keyName, setKeyName] = useState("");
  const [createdKey, setCreatedKey] = useState<ApiKeyCreateResponse | null>(null);
  const [keyToRevoke, setKeyToRevoke] = useState<ApiKeyListItem | null>(null);

  const keysQuery = useQuery({
    queryKey: ["api-keys"],
    queryFn: () => apiClient.listApiKeys(),
  });

  const createMutation = useMutation({
    mutationFn: (name: string) => apiClient.createApiKey(name),
    onSuccess: (created) => {
      setKeyName("");
      setCreatedKey(created);
      addToast({
        type: "success",
        title: "API-ключ выпущен",
        description: `Сохраните ключ «${created.name}» до закрытия окна.`,
      });
      void queryClient.invalidateQueries({ queryKey: ["api-keys"] });
    },
    onError: (err: unknown) => {
      const message =
        err instanceof ApiError
          ? err.message
          : err instanceof Error && err.message
            ? err.message
            : "Не удалось создать API-ключ.";
      addToast({
        type: "error",
        title: "Ошибка создания ключа",
        description: message,
      });
    },
  });

  const revokeMutation = useMutation({
    mutationFn: (keyId: string) => apiClient.revokeApiKey(keyId),
    onSuccess: () => {
      const revokedName = keyToRevoke?.name ?? "";
      setKeyToRevoke(null);
      addToast({
        type: "success",
        title: "API-ключ отозван",
        description: revokedName ? `Ключ «${revokedName}» больше не действителен.` : undefined,
      });
      void queryClient.invalidateQueries({ queryKey: ["api-keys"] });
    },
    onError: (err: unknown) => {
      const message =
        err instanceof ApiError
          ? err.message
          : err instanceof Error && err.message
            ? err.message
            : "Не удалось отозвать API-ключ.";
      addToast({
        type: "error",
        title: "Ошибка отзыва ключа",
        description: message,
      });
    },
  });

  const trimmedName = keyName.trim();

  const handleCreateSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!trimmedName || createMutation.isPending) {
      return;
    }
    createMutation.mutate(trimmedName);
  };

  const items = keysQuery.data?.items ?? [];

  return (
    <div className="space-y-6">
      {/* Create API key card */}
      <section className="rounded-2xl border border-slate-200 bg-white p-5 shadow-xs sm:p-6">
        <div className="flex items-start gap-3">
          <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-xl bg-indigo-50 text-indigo-600">
            <KeyRound className="h-5 w-5" />
          </div>
          <div>
            <h1 className="text-lg font-semibold text-slate-900">API-ключи</h1>
            <p className="mt-0.5 text-sm text-slate-500">
              Выпускайте ключи для доступа к <code>/v1/transcriptions</code> через заголовок{" "}
              <code>X-API-Key</code> из скриптов и серверных интеграций.
            </p>
          </div>
        </div>

        <form onSubmit={handleCreateSubmit} className="mt-5 flex flex-col gap-3 sm:flex-row sm:items-end">
          <div className="flex-1">
            <div className="flex items-center justify-between">
              <label
                htmlFor="new-api-key-name"
                className="block text-xs font-medium text-slate-700"
              >
                Название нового ключа
              </label>
              <span className="text-xs text-slate-400">
                {keyName.length} / {MAX_KEY_NAME_LENGTH}
              </span>
            </div>
            <input
              id="new-api-key-name"
              type="text"
              maxLength={MAX_KEY_NAME_LENGTH}
              value={keyName}
              onChange={(e) => setKeyName(e.target.value)}
              placeholder="Например: production-backend или local-cli"
              className="mt-1.5 w-full rounded-xl border border-slate-300 bg-white px-3.5 py-2.5 text-sm text-slate-900 placeholder:text-slate-400 focus:border-indigo-500 focus:outline-none"
            />
          </div>

          <button
            type="submit"
            disabled={!trimmedName || createMutation.isPending}
            className="inline-flex items-center justify-center gap-2 rounded-xl bg-indigo-600 px-4 py-2.5 text-sm font-medium text-white shadow-xs transition hover:bg-indigo-700 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {createMutation.isPending ? (
              <>
                <Loader2 className="h-4 w-4 animate-spin" />
                Создание…
              </>
            ) : (
              <>
                <Plus className="h-4 w-4" />
                Выпустить ключ
              </>
            )}
          </button>
        </form>
      </section>

      {/* Keys list table */}
      <section className="rounded-2xl border border-slate-200 bg-white shadow-xs">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-200 px-5 py-4">
          <h2 className="text-base font-semibold text-slate-900">
            Выпущенные ключи
            {items.length > 0 && (
              <span className="ml-2 text-sm font-normal text-slate-500">({items.length})</span>
            )}
          </h2>

          <button
            type="button"
            disabled={keysQuery.isFetching}
            onClick={() => {
              void keysQuery.refetch();
            }}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 transition hover:bg-slate-50 disabled:opacity-60"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${keysQuery.isFetching ? "animate-spin" : ""}`} />
            Обновить
          </button>
        </div>

        {keysQuery.isLoading && (
          <div className="flex items-center justify-center gap-2.5 px-6 py-12 text-sm text-slate-600">
            <Loader2 className="h-5 w-5 animate-spin text-indigo-600" />
            Загрузка списка ключей…
          </div>
        )}

        {keysQuery.isError && !keysQuery.data && (
          <div className="p-6">
            <div className="flex items-start gap-2.5 rounded-xl border border-rose-200 bg-rose-50 p-4 text-sm text-rose-800">
              <AlertCircle className="mt-0.5 h-5 w-5 shrink-0 text-rose-600" />
              <div className="flex-1">
                <p className="font-medium">Не удалось загрузить API-ключи</p>
                <p className="mt-0.5 text-xs">
                  {keysQuery.error instanceof Error
                    ? keysQuery.error.message
                    : "Неизвестная ошибка при обращении к API."}
                </p>
              </div>
              <button
                type="button"
                onClick={() => {
                  void keysQuery.refetch();
                }}
                className="rounded-lg bg-rose-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-rose-700"
              >
                Повторить
              </button>
            </div>
          </div>
        )}

        {!keysQuery.isLoading && keysQuery.data && items.length === 0 && (
          <div className="px-6 py-12 text-center">
            <KeyRound className="mx-auto h-10 w-10 text-slate-300" />
            <p className="mt-3 text-sm font-medium text-slate-700">
              У вас ещё нет выпущенных API-ключей
            </p>
            <p className="mt-1 text-xs text-slate-500">
              Введите название выше и нажмите «Выпустить ключ», чтобы получить токен для REST API.
            </p>
          </div>
        )}

        {items.length > 0 && (
          <div className="overflow-x-auto">
            <table className="min-w-full divide-y divide-slate-200 text-left text-sm">
              <thead className="bg-slate-50 text-xs font-medium text-slate-500 uppercase">
                <tr>
                  <th scope="col" className="px-5 py-3">
                    Название
                  </th>
                  <th scope="col" className="px-5 py-3">
                    Префикс
                  </th>
                  <th scope="col" className="px-5 py-3">
                    Статус
                  </th>
                  <th scope="col" className="px-5 py-3">
                    Создан
                  </th>
                  <th scope="col" className="px-5 py-3">
                    Последнее использование
                  </th>
                  <th scope="col" className="px-5 py-3 text-right">
                    Действие
                  </th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200 bg-white">
                {items.map((item) => (
                  <tr key={item.id} className="transition hover:bg-slate-50/70">
                    <td className="px-5 py-3.5 font-medium text-slate-900">{item.name}</td>
                    <td className="px-5 py-3.5 font-mono text-xs text-slate-600">
                      {item.key_prefix}…
                    </td>
                    <td className="px-5 py-3.5">
                      {item.is_active ? (
                        <span className="inline-flex items-center gap-1.5 rounded-full border border-emerald-200 bg-emerald-50 px-2.5 py-0.5 text-xs font-medium text-emerald-700">
                          <CheckCircle2 className="h-3.5 w-3.5" />
                          Активен
                        </span>
                      ) : (
                        <span
                          title={
                            item.revoked_at
                              ? `Отозван: ${formatDateTimeRu(item.revoked_at)}`
                              : "Ключ отозван"
                          }
                          className="inline-flex items-center gap-1.5 rounded-full border border-slate-200 bg-slate-100 px-2.5 py-0.5 text-xs font-medium text-slate-600"
                        >
                          <XCircle className="h-3.5 w-3.5" />
                          Отозван
                        </span>
                      )}
                    </td>
                    <td className="px-5 py-3.5 text-xs whitespace-nowrap text-slate-600">
                      {formatDateTimeRu(item.created_at)}
                    </td>
                    <td className="px-5 py-3.5 text-xs whitespace-nowrap text-slate-600">
                      {item.last_used_at ? formatDateTimeRu(item.last_used_at) : "Не использовался"}
                    </td>
                    <td className="px-5 py-3.5 text-right">
                      <button
                        type="button"
                        disabled={!item.is_active}
                        onClick={() => setKeyToRevoke(item)}
                        aria-label={`Отозвать ключ ${item.name}`}
                        title={item.is_active ? "Отозвать API-ключ" : "Ключ уже отозван"}
                        className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-700 transition hover:border-rose-300 hover:bg-rose-50 hover:text-rose-700 disabled:cursor-not-allowed disabled:opacity-40"
                      >
                        <ShieldOff className="h-3.5 w-3.5" />
                        Отозвать
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <ApiKeyCreatedModal createdKey={createdKey} onClose={() => setCreatedKey(null)} />

      <ConfirmModal
        open={keyToRevoke !== null}
        title="Отозвать API-ключ?"
        description={
          keyToRevoke
            ? `Ключ «${keyToRevoke.name}» (${keyToRevoke.key_prefix}…) немедленно перестанет приниматься API. Это действие нельзя отменить.`
            : ""
        }
        confirmLabel="Отозвать ключ"
        busy={revokeMutation.isPending}
        onCancel={() => setKeyToRevoke(null)}
        onConfirm={() => {
          if (keyToRevoke) {
            revokeMutation.mutate(keyToRevoke.id);
          }
        }}
      />
    </div>
  );
}