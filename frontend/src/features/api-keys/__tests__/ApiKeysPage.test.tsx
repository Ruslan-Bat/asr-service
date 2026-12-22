import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "../../../api/errors";
import type { ApiKeyCreateResponse, ApiKeyListItem } from "../../../api/types";
import { createMockAuthContext, renderWithProviders } from "../../../test/testProviders";
import { ApiKeysPage } from "../ApiKeysPage";

function makeKeyItem(overrides: Partial<ApiKeyListItem> = {}): ApiKeyListItem {
  return {
    id: "key-1",
    name: "prod-worker",
    key_prefix: "asr_live_abcd1234",
    is_active: true,
    last_used_at: "2026-12-22T11:30:00Z",
    revoked_at: null,
    created_at: "2026-12-20T09:00:00Z",
    ...overrides,
  };
}

describe("ApiKeysPage", () => {
  const originalClipboard = navigator.clipboard;
  const originalExecCommand = document.execCommand;

  afterEach(() => {
    Object.defineProperty(navigator, "clipboard", {
      value: originalClipboard,
      configurable: true,
    });
    document.execCommand = originalExecCommand;
    vi.restoreAllMocks();
  });

  it("lists active and revoked keys, disables revoke on revoked keys, and revokes an active key after confirmation", async () => {
    const user = userEvent.setup();
    const { authValue, apiSpies } = createMockAuthContext();

    const activeKey = makeKeyItem({
      id: "key-active",
      name: "backend-integration",
      key_prefix: "asr_live_1111aaaa",
      is_active: true,
    });
    const revokedKey = makeKeyItem({
      id: "key-revoked",
      name: "old-cli",
      key_prefix: "asr_live_2222bbbb",
      is_active: false,
      last_used_at: null,
      revoked_at: "2026-12-21T15:00:00Z",
    });

    apiSpies.listApiKeys.mockResolvedValue({
      items: [activeKey, revokedKey],
    });

    renderWithProviders(<ApiKeysPage />, { authValue });

    await waitFor(() => expect(screen.getByText("backend-integration")).toBeInTheDocument());
    expect(screen.getByText("old-cli")).toBeInTheDocument();
    expect(screen.getByText("asr_live_1111aaaa…")).toBeInTheDocument();
    expect(screen.getByText("Активен")).toBeInTheDocument();
    expect(screen.getByText("Отозван")).toBeInTheDocument();
    expect(screen.getByText("Не использовался")).toBeInTheDocument();

    // Revoked key button is disabled; active key button opens ConfirmModal.
    expect(screen.getByLabelText("Отозвать ключ old-cli")).toBeDisabled();
    const revokeBtn = screen.getByLabelText("Отозвать ключ backend-integration");
    expect(revokeBtn).not.toBeDisabled();

    await user.click(revokeBtn);
    expect(screen.getByText("Отозвать API-ключ?")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Отозвать ключ" }));

    await waitFor(() => expect(apiSpies.revokeApiKey).toHaveBeenCalledWith("key-active"));
    await waitFor(() => expect(screen.getByText("API-ключ отозван")).toBeInTheDocument());
  });

  it("creates a key, shows plaintext secret once with curl snippet, copies via fallback, and clears secret on close", async () => {
    const user = userEvent.setup();
    const { authValue, apiSpies } = createMockAuthContext();

    const createdResponse: ApiKeyCreateResponse = {
      id: "key-new",
      name: "ci-runner",
      key_prefix: "asr_live_9999ffff",
      api_key: "asr_live_9999ffff_super_secret_token_value",
      created_at: "2026-12-22T12:00:00Z",
    };

    apiSpies.listApiKeys.mockResolvedValue({ items: [] });
    apiSpies.createApiKey.mockResolvedValue(createdResponse);

    // Simulate non-Secure Context where Clipboard API is absent and execCommand fallback is used.
    Object.defineProperty(navigator, "clipboard", {
      value: undefined,
      configurable: true,
    });
    const execMock = vi.fn().mockReturnValue(true);
    document.execCommand = execMock;

    renderWithProviders(<ApiKeysPage />, { authValue });

    await waitFor(() =>
      expect(screen.getByText("У вас ещё нет выпущенных API-ключей")).toBeInTheDocument(),
    );

    const submitBtn = screen.getByRole("button", { name: /Выпустить ключ/i });
    expect(submitBtn).toBeDisabled();

    await user.type(screen.getByLabelText("Название нового ключа"), "  ci-runner  ");
    expect(submitBtn).not.toBeDisabled();

    await user.click(submitBtn);

    await waitFor(() => expect(apiSpies.createApiKey).toHaveBeenCalledWith("ci-runner"));

    // One-time modal renders warning, plaintext key, and curl command with window.location.origin.
    expect(
      screen.getByText("Сохраните ключ сейчас — повторно посмотреть его нельзя."),
    ).toBeInTheDocument();
    const keyInput = screen.getByLabelText("Ваш секретный API-ключ") as HTMLInputElement;
    expect(keyInput.value).toBe("asr_live_9999ffff_super_secret_token_value");

    const expectedOrigin = window.location.origin;
    expect(screen.getByText(new RegExp(`${expectedOrigin}/v1/transcriptions`))).toBeInTheDocument();
    expect(
      screen.getByText(/X-API-Key: asr_live_9999ffff_super_secret_token_value/),
    ).toBeInTheDocument();

    // Copy plaintext key and curl command via fallback.
    await user.click(screen.getByRole("button", { name: /Скопировать ключ/i }));
    await waitFor(() => expect(screen.getByText("API-ключ скопирован")).toBeInTheDocument());

    await user.click(screen.getByRole("button", { name: /Копировать curl/i }));
    await waitFor(() => expect(screen.getByText("Команда curl скопирована")).toBeInTheDocument());
    expect(execMock).toHaveBeenCalledWith("copy");

    // Closing modal removes the plaintext secret from the DOM.
    await user.click(screen.getByRole("button", { name: "Готово, ключ сохранён" }));
    expect(screen.queryByLabelText("Ваш секретный API-ключ")).not.toBeInTheDocument();
  });

  it("shows error toast when key creation fails or clipboard copy is blocked", async () => {
    const user = userEvent.setup();
    const { authValue, apiSpies } = createMockAuthContext();

    apiSpies.listApiKeys.mockResolvedValue({ items: [] });
    apiSpies.createApiKey
      .mockRejectedValueOnce(
        new ApiError({
          status: 401,
          message: "Сессия истекла. Войдите заново.",
        }),
      )
      .mockResolvedValueOnce({
        id: "key-2",
        name: "retry-key",
        key_prefix: "asr_live_5555",
        api_key: "asr_live_5555_secret",
        created_at: "2026-12-22T12:00:00Z",
      });

    Object.defineProperty(navigator, "clipboard", {
      value: { writeText: vi.fn().mockRejectedValue(new Error("Denied")) },
      configurable: true,
    });
    document.execCommand = vi.fn().mockReturnValue(false);

    renderWithProviders(<ApiKeysPage />, { authValue });

    await user.type(screen.getByLabelText("Название нового ключа"), "retry-key");
    await user.click(screen.getByRole("button", { name: /Выпустить ключ/i }));

    await waitFor(() => expect(screen.getByText("Ошибка создания ключа")).toBeInTheDocument());
    expect(screen.getByText("Сессия истекла. Войдите заново.")).toBeInTheDocument();

    // Retry succeeds -> copy fails cleanly with user-facing toast.
    await user.click(screen.getByRole("button", { name: /Выпустить ключ/i }));
    await waitFor(() => expect(screen.getByLabelText("Ваш секретный API-ключ")).toBeInTheDocument());

    await user.click(screen.getByRole("button", { name: /Скопировать ключ/i }));
    await waitFor(() => expect(screen.getByText("Не удалось скопировать ключ")).toBeInTheDocument());
  });
});