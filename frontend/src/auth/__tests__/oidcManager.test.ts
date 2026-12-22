import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { User } from "oidc-client-ts";

import { SessionExpiredError } from "../../api/errors";
import {
  OidcTokenService,
  consumeReturnToPath,
  handleOidcCallbackOnce,
  resetOidcCallbackCacheForTests,
  saveReturnToPath,
  type OidcUserManagerLike,
} from "../oidcManager";

function makeMockUser(overrides: Partial<User> = {}): User {
  return {
    access_token: "token-initial",
    expired: false,
    expires_at: 2000,
    profile: { sub: "user-1" },
    ...overrides,
  } as unknown as User;
}

function makeMockManager(overrides: Partial<OidcUserManagerLike> = {}): OidcUserManagerLike {
  return {
    getUser: vi.fn().mockResolvedValue(makeMockUser()),
    signinSilent: vi.fn().mockResolvedValue(makeMockUser({ access_token: "token-refreshed" })),
    signinRedirect: vi.fn().mockResolvedValue(undefined),
    signinRedirectCallback: vi.fn().mockResolvedValue(makeMockUser()),
    signoutRedirect: vi.fn().mockResolvedValue(undefined),
    removeUser: vi.fn().mockResolvedValue(undefined),
    ...overrides,
  };
}

describe("OidcTokenService.getValidAccessToken", () => {
  it("returns cached token without silent renew when still valid (>=30s remaining)", async () => {
    const manager = makeMockManager({
      getUser: vi.fn().mockResolvedValue(makeMockUser({ access_token: "fresh", expires_at: 1100 })),
    });
    const service = new OidcTokenService(manager, { nowSecFn: () => 1000 });

    const token = await service.getValidAccessToken();
    expect(token).toBe("fresh");
    expect(manager.signinSilent).not.toHaveBeenCalled();
  });

  it("deduplicates parallel signinSilent() calls when token is expired or within 30s of expiry", async () => {
    let resolveRefresh!: (user: User) => void;
    const refreshPromise = new Promise<User>((resolve) => {
      resolveRefresh = resolve;
    });

    const manager = makeMockManager({
      getUser: vi
        .fn()
        .mockResolvedValue(makeMockUser({ access_token: "near-expiry", expires_at: 1020 })),
      signinSilent: vi.fn().mockReturnValue(refreshPromise),
    });
    const service = new OidcTokenService(manager, { nowSecFn: () => 1000 });

    // Launch 3 concurrent token requests (e.g. 2 XHR uploads + React Query poll).
    const p1 = service.getValidAccessToken();
    const p2 = service.getValidAccessToken();
    const p3 = service.getValidAccessToken();

    // Yield microtasks so getUser() resolves for all 3 callers.
    await Promise.resolve();
    resolveRefresh(makeMockUser({ access_token: "rotated-token", expires_at: 2000 }));

    const [t1, t2, t3] = await Promise.all([p1, p2, p3]);
    expect([t1, t2, t3]).toEqual(["rotated-token", "rotated-token", "rotated-token"]);
    expect(manager.signinSilent).toHaveBeenCalledTimes(1);
  });

  it("throws SessionExpiredError when user is absent or signinSilent fails", async () => {
    const noUserManager = makeMockManager({
      getUser: vi.fn().mockResolvedValue(null),
    });
    const noUserService = new OidcTokenService(noUserManager);
    await expect(noUserService.getValidAccessToken()).rejects.toBeInstanceOf(SessionExpiredError);

    const failedRefreshManager = makeMockManager({
      getUser: vi.fn().mockResolvedValue(makeMockUser({ expired: true })),
      signinSilent: vi.fn().mockRejectedValue(new Error("invalid_grant")),
    });
    const failedService = new OidcTokenService(failedRefreshManager);
    await expect(failedService.getValidAccessToken()).rejects.toBeInstanceOf(SessionExpiredError);
  });
});

describe("handleOidcCallbackOnce (React 19 StrictMode protection)", () => {
  beforeEach(() => {
    resetOidcCallbackCacheForTests();
  });

  afterEach(() => {
    resetOidcCallbackCacheForTests();
  });

  it("deduplicates concurrent/repeated callback invocations for the same OAuth code", async () => {
    const signedUser = makeMockUser({ access_token: "cb-token" });
    const manager = makeMockManager({
      signinRedirectCallback: vi.fn().mockResolvedValue(signedUser),
    });

    const url = "http://localhost:5173/callback?state=abc&code=one-time-code-123";
    const first = handleOidcCallbackOnce(manager, url);
    const second = handleOidcCallbackOnce(manager, url);

    expect(first).toBe(second);
    const [u1, u2] = await Promise.all([first, second]);
    expect(u1).toBe(signedUser);
    expect(u2).toBe(signedUser);
    expect(manager.signinRedirectCallback).toHaveBeenCalledTimes(1);

    // Different OAuth code triggers a new exchange.
    await handleOidcCallbackOnce(
      manager,
      "http://localhost:5173/callback?state=def&code=other-code-456",
    );
    expect(manager.signinRedirectCallback).toHaveBeenCalledTimes(2);
  });
});

describe("saveReturnToPath / consumeReturnToPath", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
  });

  it("persists safe relative paths and ignores /callback or external URLs", () => {
    saveReturnToPath("/api-keys", "?tab=1");
    expect(consumeReturnToPath()).toBe("/api-keys?tab=1");
    expect(consumeReturnToPath()).toBe("/");

    saveReturnToPath("/callback", "?code=123");
    expect(consumeReturnToPath()).toBe("/");

    window.sessionStorage.setItem("asr_oidc_return_to", "//evil.example.com");
    expect(consumeReturnToPath()).toBe("/");
  });
});