/**
 * OIDC PKCE (S256) UserManager wrapper with:
 * - sessionStorage token persistence (survives F5, isolated per tab)
 * - deduplicated getValidAccessToken() preventing concurrent refresh_token races
 * - idempotent /callback exchange preventing React 19 StrictMode double-POST of one-time OAuth code
 */

import { UserManager, WebStorageStateStore, type User } from "oidc-client-ts";

import { SessionExpiredError } from "../api/errors";
import { getAppConfig, type AppConfig } from "../config";

const DEFAULT_TOKEN_MIN_VALIDITY_SEC = 30;
const RETURN_TO_STORAGE_KEY = "asr_oidc_return_to";

export interface OidcUserManagerLike {
  getUser(): Promise<User | null>;
  signinSilent(): Promise<User | null>;
  signinRedirect(args?: Record<string, unknown>): Promise<void>;
  signinRedirectCallback(url?: string): Promise<User>;
  signoutRedirect(args?: Record<string, unknown>): Promise<void>;
  removeUser(): Promise<void>;
}

export function createOidcUserManager(config: AppConfig = getAppConfig()): UserManager {
  return new UserManager({
    authority: config.oidcAuthority,
    client_id: config.oidcClientId,
    redirect_uri: config.oidcRedirectUri,
    post_logout_redirect_uri: config.oidcPostLogoutRedirectUri,
    response_type: "code",
    scope: config.oidcScope,
    userStore: new WebStorageStateStore({ store: window.sessionStorage }),
    automaticSilentRenew: true,
    includeIdTokenInSilentRenew: true,
    monitorSession: false,
    loadUserInfo: false,
  });
}

export class OidcTokenService {
  private readonly manager: OidcUserManagerLike;
  private readonly minValiditySec: number;
  private readonly nowSecFn: () => number;
  private inFlightRefresh: Promise<string> | null = null;

  constructor(
    manager: OidcUserManagerLike,
    options: {
      minValiditySec?: number;
      nowSecFn?: () => number;
    } = {},
  ) {
    this.manager = manager;
    this.minValiditySec = options.minValiditySec ?? DEFAULT_TOKEN_MIN_VALIDITY_SEC;
    this.nowSecFn = options.nowSecFn ?? (() => Math.floor(Date.now() / 1000));
  }

  private needsRefresh(user: User): boolean {
    if (user.expired === true) {
      return true;
    }
    if (typeof user.expires_at === "number") {
      return user.expires_at - this.nowSecFn() < this.minValiditySec;
    }
    return false;
  }

  async getValidAccessToken(): Promise<string> {
    const user = await this.manager.getUser();
    if (!user || !user.access_token) {
      throw new SessionExpiredError();
    }

    if (!this.needsRefresh(user)) {
      return user.access_token;
    }

    if (this.inFlightRefresh) {
      return this.inFlightRefresh;
    }

    this.inFlightRefresh = (async (): Promise<string> => {
      try {
        const refreshed = await this.manager.signinSilent();
        if (!refreshed || !refreshed.access_token) {
          throw new SessionExpiredError();
        }
        return refreshed.access_token;
      } catch (err) {
        if (err instanceof SessionExpiredError) {
          throw err;
        }
        throw new SessionExpiredError();
      }
    })().finally(() => {
      this.inFlightRefresh = null;
    });

    return this.inFlightRefresh;
  }
}

// Module-level deduplication cache keyed by OAuth code/search string for React 19 StrictMode safety.
const callbackInFlightByKey = new Map<string, Promise<User>>();

function getCallbackDedupKey(urlOrSearch: string): string {
  let searchPart = urlOrSearch;
  try {
    if (urlOrSearch.includes("://")) {
      searchPart = new URL(urlOrSearch).search;
    } else if (urlOrSearch.includes("?")) {
      searchPart = urlOrSearch.slice(urlOrSearch.indexOf("?"));
    }
  } catch {
    searchPart = urlOrSearch;
  }
  const params = new URLSearchParams(searchPart);
  const code = params.get("code");
  if (code) {
    return `code:${code}`;
  }
  return `search:${searchPart}`;
}

export function handleOidcCallbackOnce(
  manager: OidcUserManagerLike,
  callbackUrl: string = window.location.href,
): Promise<User> {
  const key = getCallbackDedupKey(callbackUrl);
  const existing = callbackInFlightByKey.get(key);
  if (existing) {
    return existing;
  }

  const promise = manager.signinRedirectCallback(callbackUrl);
  callbackInFlightByKey.set(key, promise);
  return promise;
}

export function resetOidcCallbackCacheForTests(): void {
  callbackInFlightByKey.clear();
}

export function saveReturnToPath(pathname: string, search: string): void {
  const target = `${pathname}${search}`;
  if (!target.startsWith("/") || target.startsWith("//") || pathname === "/callback") {
    return;
  }
  try {
    window.sessionStorage.setItem(RETURN_TO_STORAGE_KEY, target);
  } catch {
    // Ignore storage quota errors.
  }
}

export function consumeReturnToPath(): string {
  try {
    const saved = window.sessionStorage.getItem(RETURN_TO_STORAGE_KEY);
    window.sessionStorage.removeItem(RETURN_TO_STORAGE_KEY);
    if (saved && saved.startsWith("/") && !saved.startsWith("//") && !saved.startsWith("/callback")) {
      return saved;
    }
  } catch {
    // Ignore storage access errors.
  }
  return "/";
}

export function isSecureContextForPkce(): boolean {
  if (typeof window === "undefined") {
    return true;
  }
  return Boolean(window.isSecureContext && window.crypto && window.crypto.subtle);
}