// TARS: the Workflow page is Langflow inside LibreChat's iframe, and LibreChat owns the theme and
// language there. It hands both over in the sign-in address, as a `#tars_theme=dark&tars_lang=zh-Hant`
// fragment the browser keeps across the sign-in redirect, so they are in place before the first
// paint; later changes arrive as messages (see `tars-appearance-sync.ts`).
//
// `i18n.ts` imports this file before anything else has loaded, so it must stay free of app imports.
import { DEFAULT_LANGUAGE } from "@/constants/languages";
import { embeddingOrigin } from "./tars-workflow-share";

/** Marks what LibreChat posts into the Workflow iframe. */
export const TARS_HOST_MESSAGE_SOURCE = "tars-librechat";

const THEME_PARAM = "tars_theme";
const LANGUAGE_PARAM = "tars_lang";
/** Set for the tab once LibreChat has handed its settings over; survives a reload of the iframe. */
const MANAGED_KEY = "tarsAppearanceManaged";

export interface TarsAppearance {
  theme?: "light" | "dark";
  /** A language code Langflow offers. */
  language?: string;
}

const isFramed = (win: Window): boolean => win.parent !== win;

/** LibreChat resolves "system" and its high-contrast modes to one of these two. */
const readTheme = (value: unknown): TarsAppearance["theme"] =>
  value === "light" || value === "dark" ? value : undefined;

/** LibreChat's locale as a Langflow language: English stays English, the rest is 繁體中文. */
const readLanguage = (value: unknown): string | undefined => {
  if (typeof value !== "string" || !value) {
    return undefined;
  }
  return /^en\b/i.test(value) ? "en" : DEFAULT_LANGUAGE;
};

/** The settings a message carries, when it comes from the LibreChat page around this iframe. */
export function readAppearanceMessage(
  event: Pick<MessageEvent, "data" | "origin" | "source">,
  win: Window = window,
): TarsAppearance | null {
  if (!isFramed(win) || event.source !== win.parent) {
    return null;
  }
  if (event.origin !== embeddingOrigin(win)) {
    return null;
  }
  const data = (event.data ?? {}) as Record<string, unknown>;
  if (data.source !== TARS_HOST_MESSAGE_SOURCE || data.type !== "appearance") {
    return null;
  }
  return {
    theme: readTheme(data.theme),
    language: readLanguage(data.language),
  };
}

/** Store the theme where Langflow's own controls keep it, so every later reader agrees. */
export function storeTheme(theme: "light" | "dark"): void {
  localStorage.setItem("themePreference", theme);
  localStorage.setItem("isDark", String(theme === "dark"));
}

export function storeLanguage(language: string): void {
  localStorage.setItem("languagePreference", language);
}

export function markAppearanceManaged(): void {
  sessionStorage.setItem(MANAGED_KEY, "true");
}

/**
 * Whether LibreChat sets the theme and language here, which hides Langflow's own controls for
 * them. False when Langflow is opened directly, or inside a LibreChat that does not hand them over.
 */
export function isAppearanceManaged(win: Window = window): boolean {
  return isFramed(win) && sessionStorage.getItem(MANAGED_KEY) === "true";
}

/** Take over the settings in the address, then drop them from it. */
export function adoptAppearanceFromAddress(win: Window = window): void {
  if (!isFramed(win)) {
    return;
  }
  const params = new URLSearchParams(win.location.hash.slice(1));
  const theme = readTheme(params.get(THEME_PARAM));
  const language = readLanguage(params.get(LANGUAGE_PARAM));
  if (!theme && !language) {
    return;
  }
  if (theme) {
    storeTheme(theme);
  }
  if (language) {
    storeLanguage(language);
  }
  markAppearanceManaged();
  win.history.replaceState(
    win.history.state,
    "",
    `${win.location.pathname}${win.location.search}`,
  );
}
