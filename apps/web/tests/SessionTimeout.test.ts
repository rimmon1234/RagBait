import { describe, expect, it, vi } from "vitest";
import type { SupabaseClient } from "@supabase/supabase-js";
import {
  SESSION_MAX_AGE_MS,
  getActiveSessionOrSignOut,
  getSessionRemainingMs,
  isSessionMaxAgeExceeded,
} from "@/lib/supabase/session";

describe("24-hour session expiration enforcement", () => {
  it("flags sessions at or past 24 hours since last_sign_in_at", () => {
    const now = Date.UTC(2026, 11, 10, 12, 0, 0);
    const over24h = new Date(now - SESSION_MAX_AGE_MS - 1000).toISOString();
    const exact24h = new Date(now - SESSION_MAX_AGE_MS).toISOString();
    const under24h = new Date(now - 60_000).toISOString();

    expect(isSessionMaxAgeExceeded(over24h, now)).toBe(true);
    expect(isSessionMaxAgeExceeded(exact24h, now)).toBe(true);
    expect(isSessionMaxAgeExceeded(under24h, now)).toBe(false);
    expect(getSessionRemainingMs(under24h, now)).toBe(SESSION_MAX_AGE_MS - 60_000);
  });

  it("signs out and returns null when session exceeded 24 hours", async () => {
    const signOut = vi.fn().mockResolvedValue({ error: null });
    const supabase = {
      auth: {
        getSession: vi.fn().mockResolvedValue({
          data: {
            session: {
              access_token: "tok",
              user: {
                id: "user-1",
                last_sign_in_at: new Date(Date.now() - SESSION_MAX_AGE_MS - 60_000).toISOString(),
              },
            },
          },
        }),
        signOut,
      },
    } as unknown as SupabaseClient;

    const result = await getActiveSessionOrSignOut(supabase);
    expect(result).toBeNull();
    expect(signOut).toHaveBeenCalledTimes(1);
  });

  it("returns active session when last_sign_in_at is within 24 hours", async () => {
    const signOut = vi.fn();
    const activeSession = {
      access_token: "tok",
      user: {
        id: "user-1",
        last_sign_in_at: new Date(Date.now() - 3600_000).toISOString(),
      },
    };
    const supabase = {
      auth: {
        getSession: vi.fn().mockResolvedValue({
          data: { session: activeSession },
        }),
        signOut,
      },
    } as unknown as SupabaseClient;

    const result = await getActiveSessionOrSignOut(supabase);
    expect(result).toEqual(activeSession);
    expect(signOut).not.toHaveBeenCalled();
  });
});
