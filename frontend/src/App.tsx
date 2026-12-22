import { useCallback, useEffect, useState } from "react";
import { Loader2 } from "lucide-react";

import { useAuth } from "./auth/authContext";
import { CallbackPage } from "./auth/CallbackPage";
import { LoginPage } from "./auth/LoginPage";
import { Layout, type AppTab } from "./components/Layout";
import { ApiKeysPage } from "./features/api-keys/ApiKeysPage";
import { TranscriptionsPage } from "./features/jobs/TranscriptionsPage";
import { UploadQueueProvider } from "./features/uploads/UploadQueueProvider";

function tabFromPath(pathname: string): AppTab {
  return pathname.startsWith("/api-keys") ? "api-keys" : "transcriptions";
}

function pathFromTab(tab: AppTab): string {
  return tab === "api-keys" ? "/api-keys" : "/";
}

export function App() {
  const { status } = useAuth();
  const [pathname, setPathname] = useState<string>(() => window.location.pathname);

  useEffect(() => {
    const handlePopState = () => {
      setPathname(window.location.pathname);
    };
    window.addEventListener("popstate", handlePopState);
    return () => window.removeEventListener("popstate", handlePopState);
  }, []);

  const navigate = useCallback((nextPath: string) => {
    const normalized = nextPath.startsWith("/") ? nextPath : "/";
    window.history.replaceState(null, "", normalized);
    setPathname(new URL(normalized, window.location.origin).pathname);
  }, []);

  const handleSelectTab = useCallback((tab: AppTab) => {
    const target = pathFromTab(tab);
    if (window.location.pathname !== target) {
      window.history.pushState(null, "", target);
      setPathname(target);
    }
  }, []);

  if (pathname === "/callback") {
    return <CallbackPage onNavigate={navigate} />;
  }

  if (status === "loading") {
    return (
      <div className="flex min-h-screen items-center justify-center bg-slate-50">
        <div className="flex items-center gap-3 rounded-2xl border border-slate-200 bg-white px-6 py-4 shadow-sm">
          <Loader2 className="h-5 w-5 animate-spin text-indigo-600" />
          <span className="text-sm font-medium text-slate-700">Проверка сессии…</span>
        </div>
      </div>
    );
  }

  if (status === "unauthenticated") {
    return <LoginPage />;
  }

  const activeTab = tabFromPath(pathname);

  return (
    <UploadQueueProvider>
      <Layout activeTab={activeTab} onSelectTab={handleSelectTab}>
        {activeTab === "transcriptions" ? <TranscriptionsPage /> : <ApiKeysPage />}
      </Layout>
    </UploadQueueProvider>
  );
}