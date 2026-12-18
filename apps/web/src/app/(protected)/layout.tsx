"use client";

import { useEffect, useState } from "react";
import { useRouter, usePathname } from "next/navigation";
import { Loader2 } from "lucide-react";
import { createClient } from "@/lib/supabase/client";
import {
  clampTimeoutMs,
  getActiveSessionOrSignOut,
  getSessionRemainingMs,
  isSessionMaxAgeExceeded,
} from "@/lib/supabase/session";

export default function ProtectedLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  const router = useRouter();
  const pathname = usePathname();
  const [isAuthenticated, setIsAuthenticated] = useState<boolean | null>(null);

  useEffect(() => {
    const supabase = createClient();
    let expiryTimer: ReturnType<typeof setTimeout> | null = null;

    const redirectToLogin = (expired = false) => {
      setIsAuthenticated(false);
      const reasonParam = expired ? "&reason=session_expired" : "";
      const loginUrl = `/login?redirectedFrom=${encodeURIComponent(pathname || "/knowledge-base")}${reasonParam}`;
      router.replace(loginUrl);
    };

    const scheduleAutoSignOut = (lastSignInAt?: string | null) => {
      if (expiryTimer) {
        clearTimeout(expiryTimer);
        expiryTimer = null;
      }
      const remaining = getSessionRemainingMs(lastSignInAt);
      if (remaining === null) return;
      if (remaining <= 0) {
        supabase.auth.signOut().catch(() => undefined).finally(() => redirectToLogin(true));
        return;
      }
      expiryTimer = setTimeout(() => {
        supabase.auth.signOut().catch(() => undefined).finally(() => redirectToLogin(true));
      }, clampTimeoutMs(remaining));
    };

    // 1. Initial active session check (enforces 24h max login lifetime)
    getActiveSessionOrSignOut(supabase).then((session) => {
      if (!session) {
        redirectToLogin();
      } else {
        setIsAuthenticated(true);
        scheduleAutoSignOut(session.user?.last_sign_in_at);
      }
    });

    // 2. Real-time auth state listener: session expiration, token refresh failure, or logout in another tab
    const {
      data: { subscription },
    } = supabase.auth.onAuthStateChange((event, session) => {
      if (event === "SIGNED_OUT" || !session) {
        if (expiryTimer) {
          clearTimeout(expiryTimer);
          expiryTimer = null;
        }
        redirectToLogin();
      } else if (isSessionMaxAgeExceeded(session.user?.last_sign_in_at)) {
        supabase.auth.signOut().catch(() => undefined).finally(() => redirectToLogin(true));
      } else if (session) {
        setIsAuthenticated(true);
        scheduleAutoSignOut(session.user?.last_sign_in_at);
      }
    });

    return () => {
      if (expiryTimer) clearTimeout(expiryTimer);
      subscription.unsubscribe();
    };
  }, [router, pathname]);

  if (isAuthenticated === null) {
    return (
      <div className="flex min-h-[60vh] flex-col items-center justify-center gap-3">
        <Loader2 className="h-8 w-8 animate-spin text-blue-600" />
        <p className="text-xs text-gray-500 font-medium">Verifying active session...</p>
      </div>
    );
  }

  if (!isAuthenticated) {
    return (
      <div className="flex min-h-[60vh] flex-col items-center justify-center gap-3">
        <Loader2 className="h-8 w-8 animate-spin text-gray-400" />
        <p className="text-xs text-gray-500">Session expired. Redirecting to login...</p>
      </div>
    );
  }

  return <>{children}</>;
}
