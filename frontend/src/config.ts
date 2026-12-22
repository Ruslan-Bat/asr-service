/**
 * Runtime frontend configuration.
 *
 * - Production (same-origin behind Nginx): relative /v1 API paths and
 *   `${window.location.origin}/auth/realms/asr` as OIDC authority.
 * - Vite dev (:5173): relative /v1 paths (proxied by Vite to http://localhost) and
 *   direct OIDC authority `http://localhost/auth/realms/asr` so authority matches
 *   Keycloak metadata.issuer when KC_HOSTNAME=http://localhost/auth.
 */

export interface AppConfig {
  apiBaseUrl: string;
  oidcAuthority: string;
  oidcClientId: string;
  oidcRedirectUri: string;
  oidcPostLogoutRedirectUri: string;
  oidcScope: string;
  maxUploadSizeBytes: number;
  maxInitialPromptChars: number;
  maxConcurrentUploads: number;
}

function stripTrailingSlash(url: string): string {
  return url.replace(/\/+$/, "");
}

export function getAppConfig(): AppConfig {
  const origin = window.location.origin;
  const envApiBase = import.meta.env.VITE_API_BASE_URL as string | undefined;
  const envAuthority = import.meta.env.VITE_OIDC_AUTHORITY as string | undefined;
  const envClientId = import.meta.env.VITE_OIDC_CLIENT_ID as string | undefined;

  const defaultAuthority = import.meta.env.DEV
    ? "http://localhost/auth/realms/asr"
    : `${origin}/auth/realms/asr`;

  return {
    apiBaseUrl: envApiBase ? stripTrailingSlash(envApiBase) : "",
    oidcAuthority: stripTrailingSlash(envAuthority || defaultAuthority),
    oidcClientId: envClientId || "asr-web",
    oidcRedirectUri: `${origin}/callback`,
    oidcPostLogoutRedirectUri: `${origin}/`,
    oidcScope: "openid profile email",
    maxUploadSizeBytes: 524_288_000, // 500 MiB matching backend MAX_UPLOAD_SIZE_BYTES
    maxInitialPromptChars: 500,
    maxConcurrentUploads: 2,
  };
}