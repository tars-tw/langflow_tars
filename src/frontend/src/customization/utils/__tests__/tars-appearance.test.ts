import {
  adoptAppearanceFromAddress,
  isAppearanceManaged,
  readAppearanceMessage,
  TARS_HOST_MESSAGE_SOURCE,
} from "../tars-appearance";

const HOST = "https://tars.example";

function framed(hash = "") {
  const parent = {};
  const win = {
    parent,
    location: {
      ancestorOrigins: [HOST],
      hash,
      pathname: "/",
      search: "?a=1",
    },
    document: { referrer: "" },
    history: { state: null, replaceState: jest.fn() },
  } as unknown as Window;
  return { win, parent };
}

describe("TARS appearance from LibreChat", () => {
  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
  });

  describe("in the address", () => {
    it.each([
      ["#tars_theme=dark&tars_lang=zh-Hant", "dark", "true", "zh-Hans"],
      ["#tars_theme=light&tars_lang=en-US", "light", "false", "en"],
      ["#tars_theme=light&tars_lang=ja-JP", "light", "false", "zh-Hans"],
    ])(
      "is stored and dropped from it (%s)",
      (hash, theme, isDark, language) => {
        const { win } = framed(hash);

        adoptAppearanceFromAddress(win);

        expect(localStorage.getItem("themePreference")).toBe(theme);
        expect(localStorage.getItem("isDark")).toBe(isDark);
        expect(localStorage.getItem("languagePreference")).toBe(language);
        expect(win.history.replaceState).toHaveBeenCalledWith(
          null,
          "",
          "/?a=1",
        );
        expect(isAppearanceManaged(win)).toBe(true);
      },
    );

    it.each(["", "#section", "#tars_theme=pink"])(
      "changes nothing without a usable value (%s)",
      (hash) => {
        const { win } = framed(hash);

        adoptAppearanceFromAddress(win);

        expect(localStorage).toHaveLength(0);
        expect(win.history.replaceState).not.toHaveBeenCalled();
        expect(isAppearanceManaged(win)).toBe(false);
      },
    );

    it("is ignored outside a frame, where Langflow keeps its own controls", () => {
      const { win } = framed("#tars_theme=dark&tars_lang=en");
      (win as unknown as { parent: Window }).parent = win;
      sessionStorage.setItem("tarsAppearanceManaged", "true");

      adoptAppearanceFromAddress(win);

      expect(localStorage).toHaveLength(0);
      expect(isAppearanceManaged(win)).toBe(false);
    });
  });

  describe("in a message", () => {
    const data = {
      source: TARS_HOST_MESSAGE_SOURCE,
      type: "appearance",
      theme: "dark",
      language: "en-US",
    };

    it("is read from the page around the iframe", () => {
      const { win, parent } = framed();

      expect(
        readAppearanceMessage(
          { data, origin: HOST, source: parent as Window },
          win,
        ),
      ).toEqual({ theme: "dark", language: "en" });
    });

    it("is refused from any other window, origin or kind", () => {
      const { win, parent } = framed();
      const source = parent as Window;

      for (const event of [
        { data, origin: HOST, source: {} as Window },
        { data, origin: "https://evil.example", source },
        { data: { ...data, source: "other" }, origin: HOST, source },
        { data: { ...data, type: "other" }, origin: HOST, source },
        { data: null, origin: HOST, source },
      ]) {
        expect(readAppearanceMessage(event, win)).toBeNull();
      }
    });

    it("leaves out values it does not know", () => {
      const { win, parent } = framed();

      expect(
        readAppearanceMessage(
          {
            data: { ...data, theme: "pink", language: 1 },
            origin: HOST,
            source: parent as Window,
          },
          win,
        ),
      ).toEqual({ theme: undefined, language: undefined });
    });
  });
});
