// TARS: follow LibreChat's theme and language while the Workflow page is open, without reloading
// the iframe — the canvas keeps its unsaved work. The first values come with the address, see
// `tars-appearance.ts`.
import { queryClient } from "@/contexts";
import i18n, { loadLanguage } from "@/i18n";
import { useDarkStore } from "@/stores/darkStore";
import {
  markAppearanceManaged,
  readAppearanceMessage,
  storeLanguage,
  storeTheme,
} from "./tars-appearance";

let requestedLanguage: string | undefined;

function applyTheme(theme: "light" | "dark"): void {
  storeTheme(theme);
  const dark = theme === "dark";
  if (useDarkStore.getState().dark !== dark) {
    useDarkStore.getState().setDark(dark);
  }
}

async function applyLanguage(language: string): Promise<void> {
  requestedLanguage = language;
  storeLanguage(language);
  await loadLanguage(language);
  // A newer choice may have arrived while this one's texts were loading.
  if (requestedLanguage !== language || i18n.language === language) {
    return;
  }
  await i18n.changeLanguage(language);
  // Component names come translated from the server. An open canvas fetches them again and keeps
  // the old ones until they arrive; what is cached for closed canvases is dropped.
  queryClient.removeQueries({ queryKey: ["useGetTypes"], type: "inactive" });
  await queryClient.invalidateQueries({ queryKey: ["useGetTypes"] });
}

/** Listen from page load, before React renders: LibreChat posts as soon as the iframe has loaded. */
export function followHostAppearance(): void {
  if (window.parent === window) {
    return;
  }
  window.addEventListener("message", (event) => {
    const appearance = readAppearanceMessage(event);
    if (!appearance) {
      return;
    }
    if (appearance.theme) {
      applyTheme(appearance.theme);
    }
    if (appearance.language) {
      void applyLanguage(appearance.language);
    }
    if (appearance.theme || appearance.language) {
      markAppearanceManaged();
    }
  });
}
