import { createServerClient } from "@supabase/ssr";
import { type NextRequest, NextResponse } from "next/server";
import { isSessionMaxAgeExceeded } from "@/lib/supabase/session";

export async function updateSession(request: NextRequest) {
  let supabaseResponse = NextResponse.next({
    request,
  });

  const supabase = createServerClient(
    process.env.NEXT_PUBLIC_SUPABASE_URL || "http://127.0.0.1:54321",
    process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY || "mock-anon-key-for-local-dev-at-least-32-chars",
    {
      cookies: {
        getAll() {
          return request.cookies.getAll();
        },
        setAll(cookiesToSet: Array<{ name: string; value: string; options?: any }>) {
          cookiesToSet.forEach(({ name, value }) => request.cookies.set(name, value));
          supabaseResponse = NextResponse.next({
            request,
          });
          cookiesToSet.forEach(({ name, value, options }) =>
            supabaseResponse.cookies.set(name, value, options)
          );
        },
      },
    }
  );

  // Refresh auth token and inspect user session
  const {
    data: { user },
  } = await supabase.auth.getUser();

  let effectiveUser = user;
  let expiredByMaxAge = false;
  if (user && isSessionMaxAgeExceeded(user.last_sign_in_at)) {
    expiredByMaxAge = true;
    effectiveUser = null;
    try {
      await supabase.auth.signOut();
    } catch {
      // cookie cleanup below still clears access
    }
  }

  const pathname = request.nextUrl.pathname;
  const isAuthRoute =
    pathname.startsWith("/login") ||
    pathname.startsWith("/register") ||
    pathname.startsWith("/auth");

  const isProtectedRoute =
    pathname.startsWith("/chat") ||
    pathname.startsWith("/local-inference") ||
    pathname.startsWith("/credentials") ||
    pathname.startsWith("/access") ||
    pathname.startsWith("/community-nodes") ||
    pathname.startsWith("/knowledge-base") ||
    pathname.startsWith("/admin");

  if (!effectiveUser && isProtectedRoute) {
    const redirectUrl = request.nextUrl.clone();
    redirectUrl.pathname = "/login";
    redirectUrl.searchParams.set("redirectedFrom", pathname);
    if (expiredByMaxAge) {
      redirectUrl.searchParams.set("reason", "session_expired");
    }
    const redirectRes = NextResponse.redirect(redirectUrl);
    supabaseResponse.cookies.getAll().forEach((cookie) => {
      redirectRes.cookies.set(cookie.name, cookie.value, cookie);
    });
    return redirectRes;
  }

  if (effectiveUser && isAuthRoute && !pathname.startsWith("/auth/callback")) {
    const redirectUrl = request.nextUrl.clone();
    redirectUrl.pathname = "/knowledge-base";
    redirectUrl.searchParams.delete("redirectedFrom");
    return NextResponse.redirect(redirectUrl);
  }

  return supabaseResponse;
}
