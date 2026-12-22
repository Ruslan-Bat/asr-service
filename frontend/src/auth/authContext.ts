import { createContext, useContext } from "react";
import type { User } from "oidc-client-ts";

import type { ApiClient } from "../api/client";

export type AuthStatus = "loading" | "authenticated" | "unauthenticated";

export interface AuthUserProfile {
  sub: string;
  displayName: string;
  email: string | null;
}

export interface AuthContextValue {
  status: AuthStatus;
  user: User | null;
  profile: AuthUserProfile | null;
  sessionExpired: boolean;
  apiClient: ApiClient;
  login: () => Promise<void>;
  logout: () => Promise<void>;
  getValidAccessToken: () => Promise<string>;
  completeCallbackLogin: (callbackUrl?: string) => Promise<User>;
  markSessionExpired: () => void;
}

export const AuthContext = createContext<AuthContextValue | null>(null);

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) {
    throw new Error("useAuth must be used inside AuthProvider");
  }
  return ctx;
}