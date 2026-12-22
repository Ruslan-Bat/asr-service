import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import type { User, UserManager } from "oidc-client-ts";

import { ApiClient } from "../api/client";
import { SessionExpiredError } from "../api/errors";
import { useToast } from "../components/toastContext";
import { AuthContext, type AuthStatus, type AuthUserProfile } from "./authContext";
import {
  OidcTokenService,
  createOidcUserManager,
  handleOidcCallbackOnce,
  saveReturnToPath,
} from "./oidcManager";

function extractProfile(user: User | null): AuthUserProfile | null {
  if (!user) {
    return null;
  }
  const p = user.profile;
  const fullName =
    typeof p.name === "string" && p.name.trim()
      ? p.name.trim()
      : [p.given_name, p.family_name].filter((v): v is string => typeof v === "string" && Boolean(v.trim())).join(" ");

  const preferred =
    typeof p.preferred_username === "string" && p.preferred_username.trim()
      ? p.preferred_username.trim()
      : null;

  const email = typeof p.email === "string" && p.email.trim() ? p.email.trim() : null;
  const sub = typeof p.sub === "string" ? p.sub : "";

  return {
    sub,
    displayName: fullName || preferred || email || sub || "Пользователь",
    email,
  };
}

interface AuthProviderProps {
  children: ReactNode;
  userManager?: UserManager;
}

export function AuthProvider({ children, userManager: injectedManager }: AuthProviderProps) {
  const { addToast } = useToast();
  const manager = useMemo(() => injectedManager ?? createOidcUserManager(), [injectedManager]);
  const tokenService = useMemo(() => new OidcTokenService(manager), [manager]);

  const [status, setStatus] = useState<AuthStatus>("loading");
  const [user, setUser] = useState<User | null>(null);
  const [sessionExpired, setSessionExpired] = useState(false);
  const expiredNotifiedRef = useRef(false);

  const markSessionExpired = useCallback(() => {
    setSessionExpired(true);
    if (!expiredNotifiedRef.current) {
      expiredNotifiedRef.current = true;
      addToast({
        type: "warning",
        title: "Сессия истекла",
        description: "Войдите через Keycloak повторно. Все уже отправленные задачи сохранены.",
      });
    }
  }, [addToast]);

  const getValidAccessToken = useCallback(async (): Promise<string> => {
    try {
      const token = await tokenService.getValidAccessToken();
      setSessionExpired(false);
      expiredNotifiedRef.current = false;
      return token;
    } catch (err) {
      if (err instanceof SessionExpiredError) {
        markSessionExpired();
      }
      throw err;
    }
  }, [markSessionExpired, tokenService]);

  const apiClient = useMemo(
    () =>
      new ApiClient({
        getToken: getValidAccessToken,
        onUnauthorized: markSessionExpired,
      }),
    [getValidAccessToken, markSessionExpired],
  );

  useEffect(() => {
    let active = true;

    const handleUserLoaded = (loadedUser: User) => {
      if (!active) {
        return;
      }
      setUser(loadedUser);
      setStatus("authenticated");
      setSessionExpired(false);
      expiredNotifiedRef.current = false;
    };

    const handleUserUnloaded = () => {
      if (!active) {
        return;
      }
      setUser(null);
      setStatus("unauthenticated");
    };

    const handleSilentRenewError = () => {
      if (!active) {
        return;
      }
      markSessionExpired();
    };

    manager.events.addUserLoaded(handleUserLoaded);
    manager.events.addUserUnloaded(handleUserUnloaded);
    manager.events.addSilentRenewError(handleSilentRenewError);

    const bootstrap = async () => {
      // Do not overwrite loading state while /callback is actively exchanging the code.
      if (window.location.pathname === "/callback") {
        return;
      }

      try {
        const existing = await manager.getUser();
        if (!active) {
          return;
        }
        if (!existing || !existing.access_token) {
          setUser(null);
          setStatus("unauthenticated");
          return;
        }

        if (existing.expired) {
          try {
            const refreshed = await manager.signinSilent();
            if (!active) {
              return;
            }
            if (refreshed && refreshed.access_token) {
              setUser(refreshed);
              setStatus("authenticated");
              return;
            }
          } catch {
            if (!active) {
              return;
            }
            setUser(null);
            setStatus("unauthenticated");
            markSessionExpired();
            return;
          }
        }

        setUser(existing);
        setStatus("authenticated");
      } catch {
        if (!active) {
          return;
        }
        setUser(null);
        setStatus("unauthenticated");
      }
    };

    void bootstrap();

    return () => {
      active = false;
      manager.events.removeUserLoaded(handleUserLoaded);
      manager.events.removeUserUnloaded(handleUserUnloaded);
      manager.events.removeSilentRenewError(handleSilentRenewError);
    };
  }, [manager, markSessionExpired]);

  const login = useCallback(async () => {
    saveReturnToPath(window.location.pathname, window.location.search);
    await manager.signinRedirect();
  }, [manager]);

  const logout = useCallback(async () => {
    setSessionExpired(false);
    expiredNotifiedRef.current = false;
    try {
      await manager.signoutRedirect();
    } catch {
      await manager.removeUser();
      setUser(null);
      setStatus("unauthenticated");
    }
  }, [manager]);

  const completeCallbackLogin = useCallback(
    async (callbackUrl?: string): Promise<User> => {
      const signedInUser = await handleOidcCallbackOnce(manager, callbackUrl);
      setUser(signedInUser);
      setStatus("authenticated");
      setSessionExpired(false);
      expiredNotifiedRef.current = false;
      return signedInUser;
    },
    [manager],
  );

  const profile = useMemo(() => extractProfile(user), [user]);

  const value = useMemo(
    () => ({
      status,
      user,
      profile,
      sessionExpired,
      apiClient,
      login,
      logout,
      getValidAccessToken,
      completeCallbackLogin,
      markSessionExpired,
    }),
    [
      apiClient,
      completeCallbackLogin,
      getValidAccessToken,
      login,
      logout,
      markSessionExpired,
      profile,
      sessionExpired,
      status,
      user,
    ],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}