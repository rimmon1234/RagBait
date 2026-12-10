import type { Session, SupabaseClient } from "@supabase/supabase-js";

export const SESSION_MAX_AGE_MS = 24 * 60 * 60 * 1000;
const MAX_TIMEOUT_MS = 2_147_483_647;

/** Returns remaining milliseconds before the 24-hour login cap elapses, or null if unknown. */
export function getSessionRemainingMs(
  lastSignInAt?: string | null,
  nowMs: number = Date.now()
): number | null {
  if (!lastSignInAt) return null;
  const signedInAtMs = Date.parse(lastSignInAt);
  if (Number.isNaN(signedInAtMs)) return null;
  return Math.max(0, signedInAtMs + SESSION_MAX_AGE_MS - nowMs);
}

/** True when the session's last interactive sign-in occurred at least 24 hours ago. */
export function isSessionMaxAgeExceeded(
  lastSignInAt?: string | null,
  nowMs: number = Date.now()
): boolean {
  const remaining = getSessionRemainingMs(lastSignInAt, nowMs);
  return remaining !== null && remaining <= 0;
}

/** Clamps delay to 32-bit signed setTimeout limits. */
export function clampTimeoutMs(delayMs: number): number {
  return Math.max(0, Math.min(delayMs, MAX_TIMEOUT_MS));
}

/** Fetches the Supabase session and signs out immediately if its 24-hour limit has elapsed. */
export async function getActiveSessionOrSignOut(
  supabase: SupabaseClient
): Promise<Session | null> {
  const {
    data: { session },
  } = await supabase.auth.getSession();

  if (!session) return null;

  if (isSessionMaxAgeExceeded(session.user?.last_sign_in_at)) {
    try {
      await supabase.auth.signOut();
    } catch {
      // ignore client storage cleanup error
    }
    return null;
  }

  return session;
}
