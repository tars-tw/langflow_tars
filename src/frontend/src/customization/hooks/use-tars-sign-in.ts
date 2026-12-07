import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { BASE_URL_API } from "@/constants/constants";

/** Where `useSanitizeRedirectUrl` keeps the page asked for before the login page. */
const REDIRECT_SESSION_KEY = "langflow_login_redirect";
/** When this browser was last sent to TARS, so a sign-in that does not stick cannot loop. */
const BOUNCED_AT_KEY = "tars_sign_in_bounced_at";
const BOUNCE_WINDOW_MS = 30_000;

export interface TarsSignIn {
  /** Whether Langflow signs people in through TARS; undefined until the server says. */
  enabled: boolean | undefined;
  /** `?local` on the login page: the Langflow password form, for whoever looks after Langflow. */
  local: boolean;
  /** The TARS sign-in address, bringing the browser back to the page it first asked for. */
  href: string;
}

function readStorage(storage: () => Storage, key: string): string | null {
  try {
    return storage().getItem(key);
  } catch {
    return null;
  }
}

function nextPath(search: string): string {
  const asked =
    new URLSearchParams(search).get("redirect") ??
    readStorage(() => sessionStorage, REDIRECT_SESSION_KEY);
  return asked?.startsWith("/") && !asked.startsWith("//") ? asked : "/";
}

/** Leaves the app for another address; an object so tests can watch it. */
export const browser = {
  assign(href: string): void {
    window.location.assign(href);
  },
};

/** Whether this browser was sent to TARS moments ago (a sign-in that did not stick). */
export function recentlySentToTars(): boolean {
  const at = Number(readStorage(() => sessionStorage, BOUNCED_AT_KEY));
  return Number.isFinite(at) && at > 0 && Date.now() - at < BOUNCE_WINDOW_MS;
}

/** Sends the browser to TARS to sign in, remembering when. */
export function goToTarsSignIn(href: string): void {
  try {
    sessionStorage.setItem(BOUNCED_AT_KEY, String(Date.now()));
  } catch {
    // Storage may be unavailable; the sign-in still proceeds.
  }
  browser.assign(href);
}

async function fetchEnabled(): Promise<boolean> {
  // The app wraps fetch and writes into `headers`, so a call without them throws.
  const response = await fetch(`${BASE_URL_API}tars/sign-in/status`, {
    credentials: "same-origin",
    headers: {},
  });
  if (!response.ok) {
    return false;
  }
  const body = (await response.json()) as { enabled?: boolean };
  return body.enabled === true;
}

/**
 * TARS sign-in for the login page: Langflow opened at its own address signs in through
 * LibreChat, as the Workflow page does, so the session is the person signed in there.
 */
export function useTarsSignIn(): TarsSignIn {
  const [{ local, next }] = useState(() => ({
    local: new URLSearchParams(window.location.search).has("local"),
    next: nextPath(window.location.search),
  }));
  const { data } = useQuery({
    queryKey: ["tars-sign-in-status"],
    queryFn: fetchEnabled,
    staleTime: Number.POSITIVE_INFINITY,
    retry: false,
  });
  return {
    enabled: data,
    local,
    href: `${BASE_URL_API}tars/sign-in?next=${encodeURIComponent(next)}`,
  };
}
