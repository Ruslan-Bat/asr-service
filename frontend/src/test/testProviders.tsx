import { render, type RenderResult } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactElement, ReactNode } from "react";
import { vi } from "vitest";

import type { ApiClient } from "../api/client";
import { AuthContext, type AuthContextValue } from "../auth/authContext";
import { ToastProvider } from "../components/ToastProvider";

export interface MockApiClientSpies {
  listTranscriptions: ReturnType<typeof vi.fn>;
  getTranscription: ReturnType<typeof vi.fn>;
  exportTranscription: ReturnType<typeof vi.fn>;
  deleteTranscription: ReturnType<typeof vi.fn>;
  listApiKeys: ReturnType<typeof vi.fn>;
  createApiKey: ReturnType<typeof vi.fn>;
  revokeApiKey: ReturnType<typeof vi.fn>;
}

export function createMockApiClient(
  overrides: Partial<MockApiClientSpies> = {},
): MockApiClientSpies {
  return {
    listTranscriptions: vi.fn().mockResolvedValue({
      items: [],
      total: 0,
      limit: 20,
      offset: 0,
    }),
    getTranscription: vi.fn(),
    exportTranscription: vi.fn(),
    deleteTranscription: vi.fn().mockResolvedValue(undefined),
    listApiKeys: vi.fn().mockResolvedValue({ items: [] }),
    createApiKey: vi.fn(),
    revokeApiKey: vi.fn().mockResolvedValue(undefined),
    ...overrides,
  };
}

export function createMockAuthContext(
  overrides: Partial<AuthContextValue> = {},
): {
  authValue: AuthContextValue;
  apiSpies: MockApiClientSpies;
} {
  const apiSpies = createMockApiClient();
  const authValue: AuthContextValue = {
    status: "authenticated",
    user: null,
    profile: {
      sub: "user-1",
      displayName: "Dev User",
      email: "devuser@local.dev",
    },
    sessionExpired: false,
    apiClient: apiSpies as unknown as ApiClient,
    login: vi.fn().mockResolvedValue(undefined),
    logout: vi.fn().mockResolvedValue(undefined),
    getValidAccessToken: vi.fn().mockResolvedValue("valid-jwt-token"),
    completeCallbackLogin: vi.fn(),
    markSessionExpired: vi.fn(),
    ...overrides,
  };
  return { authValue, apiSpies };
}

export function createTestQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: {
      queries: {
        retry: false,
        gcTime: 0,
      },
      mutations: {
        retry: false,
      },
    },
  });
}

export function renderWithProviders(
  ui: ReactElement,
  options: {
    authValue?: AuthContextValue;
    queryClient?: QueryClient;
  } = {},
): RenderResult & {
  authValue: AuthContextValue;
  apiSpies: MockApiClientSpies;
  queryClient: QueryClient;
} {
  const created = createMockAuthContext();
  const authValue = options.authValue ?? created.authValue;
  const queryClient = options.queryClient ?? createTestQueryClient();

  function Wrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={queryClient}>
        <ToastProvider>
          <AuthContext.Provider value={authValue}>{children}</AuthContext.Provider>
        </ToastProvider>
      </QueryClientProvider>
    );
  }

  const rendered = render(ui, { wrapper: Wrapper });

  return {
    ...rendered,
    authValue,
    apiSpies: created.apiSpies,
    queryClient,
  };
}