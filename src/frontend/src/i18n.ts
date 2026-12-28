import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { DEFAULT_LANGUAGE } from "./constants/languages";
import { APP_NAME } from "./customization/config-constants";
import { adoptAppearanceFromAddress } from "./customization/utils/tars-appearance";
import en from "./locales/en.json";

// TARS: 只提供繁體中文與 English
const SUPPORTED_LANGUAGES = ["en", "zh-Hans"] as const;

const normalizeLanguage = (lang?: string | null): string => {
  if (!lang) return DEFAULT_LANGUAGE;

  if (
    SUPPORTED_LANGUAGES.includes(lang as (typeof SUPPORTED_LANGUAGES)[number])
  ) {
    return lang;
  }

  const lowerLang = lang.toLowerCase();

  if (["zh-hans", "zh-cn", "zh-sg"].includes(lowerLang)) {
    return "zh-Hans";
  }

  const baseLang = lang.split("-")[0];

  if (
    SUPPORTED_LANGUAGES.includes(
      baseLang as (typeof SUPPORTED_LANGUAGES)[number],
    )
  ) {
    return baseLang;
  }

  return DEFAULT_LANGUAGE;
};

// TARS: 嵌在 LibreChat 時以網址帶進來的主題與語言為準，要先存好，下面和 darkStore 才讀得到。
adoptAppearanceFromAddress();

// TARS: 使用者選過且仍支援的語言優先；否則看瀏覽器語系，英文系統用 English，
// 其餘一律用預設的繁體中文。
const storedLang = localStorage.getItem("languagePreference");
export const detectedLang =
  storedLang &&
  SUPPORTED_LANGUAGES.includes(
    storedLang as (typeof SUPPORTED_LANGUAGES)[number],
  )
    ? storedLang
    : normalizeLanguage(navigator.language);

const i18n = i18next.createInstance();

// i18next hardcodes a Locize promotional message via console.info during init.
// Suppress it by temporarily replacing console.info for the synchronous init call.
const _consoleInfo = console.info.bind(console);
console.info = () => {};
i18n.use(initReactI18next).init({
  resources: {
    en: { translation: en },
  },
  lng: detectedLang,
  fallbackLng: "en",
  returnNull: false,
  returnEmptyString: false,
  interpolation: {
    escapeValue: false,
    defaultVariables: { appName: APP_NAME },
  },
});
console.info = _consoleInfo;

/**
 * Keeps `<html lang>` in sync with the active locale so assistive technology
 * applies the right pronunciation rules (WCAG 3.1.1 Language of Page).
 * `index.html` only ever ships the hard-coded default.
 */
const syncDocumentLanguage = (lang: string) => {
  document.documentElement.lang = lang;
};

syncDocumentLanguage(detectedLang);
i18n.on("languageChanged", syncDocumentLanguage);

export async function loadLanguage(lang: string): Promise<void> {
  if (lang === "en") return;
  if (i18n.hasResourceBundle(lang, "translation")) return;
  try {
    const messages = await import(`./locales/${lang}.json`);
    i18n.addResourceBundle(lang, "translation", messages.default);
  } catch {
    // Unknown locale — no bundle file exists. i18next's fallbackLng: "en" takes over.
  }
}

export default i18n;
