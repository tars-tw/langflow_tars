import { useTranslation } from "react-i18next";

export function useCustomApiHeaders() {
  const { i18n } = useTranslation();
  return {
    // TARS: read when a request is sent, not when the hook renders. Component names are fetched
    // again right after the language changes, before the interceptors have re-registered.
    get "Accept-Language"() {
      return i18n.language || "en";
    },
  };
}
