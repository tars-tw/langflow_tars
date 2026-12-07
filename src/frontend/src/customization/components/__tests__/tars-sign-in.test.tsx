import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactElement } from "react";
import { browser } from "@/customization/hooks/use-tars-sign-in";
import CustomLoginFormGate from "../custom-login-form-gate";
import CustomLoginSignupPrompt from "../custom-login-signup-prompt";
import CustomLoginSsoOptions from "../custom-login-sso-options";

const assign = jest.fn();

function renderAt(url: string, ui: ReactElement) {
  window.history.replaceState({}, "", url);
  return render(
    <QueryClientProvider client={new QueryClient()}>{ui}</QueryClientProvider>,
  );
}

function tarsSignIn(enabled: boolean) {
  global.fetch = jest.fn().mockResolvedValue({
    ok: true,
    json: async () => ({ enabled }),
  }) as unknown as typeof fetch;
}

beforeAll(() => {
  jest.spyOn(browser, "assign").mockImplementation(assign);
});

beforeEach(() => {
  assign.mockClear();
  sessionStorage.clear();
});

describe("Langflow signs in through TARS", () => {
  it("sends the login page to TARS by itself, back to the page first asked for", async () => {
    tarsSignIn(true);
    renderAt("/login?redirect=%2Fflow%2Fabc", <CustomLoginSsoOptions />);

    await waitFor(() =>
      expect(assign).toHaveBeenCalledWith(
        "/api/v1/tars/sign-in?next=%2Fflow%2Fabc",
      ),
    );
    expect(screen.getByRole("status")).toBeInTheDocument();
  });

  it("hides the Langflow password form and self-registration", async () => {
    tarsSignIn(true);
    renderAt(
      "/login",
      <>
        <CustomLoginFormGate>
          <p>Password form</p>
        </CustomLoginFormGate>
        <CustomLoginSignupPrompt>
          <p>Sign up</p>
        </CustomLoginSignupPrompt>
        <CustomLoginSsoOptions />
      </>,
    );

    await screen.findByRole("button", { name: /sign in with tars/i });
    expect(screen.queryByText("Password form")).not.toBeInTheDocument();
    expect(screen.queryByText("Sign up")).not.toBeInTheDocument();
  });

  it("keeps the password form and stays put with ?local", async () => {
    tarsSignIn(true);
    renderAt(
      "/login?local",
      <>
        <CustomLoginFormGate>
          <p>Password form</p>
        </CustomLoginFormGate>
        <CustomLoginSsoOptions />
      </>,
    );

    fireEvent.click(
      await screen.findByRole("button", { name: /sign in with tars/i }),
    );
    expect(screen.getByText("Password form")).toBeInTheDocument();
    expect(assign).toHaveBeenCalledTimes(1);
  });

  it("does not loop when a sign-in moments ago did not stick", async () => {
    tarsSignIn(true);
    sessionStorage.setItem("tars_sign_in_bounced_at", String(Date.now()));
    renderAt("/login", <CustomLoginSsoOptions />);

    await screen.findByRole("button", { name: /sign in with tars/i });
    expect(assign).not.toHaveBeenCalled();
  });

  it("asks with headers, which the app's fetch wrapper writes into", async () => {
    tarsSignIn(true);
    renderAt("/login", <CustomLoginSsoOptions />);

    await waitFor(() => expect(global.fetch).toHaveBeenCalled());
    const [, init] = (global.fetch as jest.Mock).mock.calls[0];
    expect(init.headers).toEqual({});
  });

  it("changes nothing while TARS sign-in is off", async () => {
    tarsSignIn(false);
    const { container } = renderAt("/login", <CustomLoginSsoOptions />);

    await waitFor(() => expect(global.fetch).toHaveBeenCalled());
    expect(container).toBeEmptyDOMElement();
    expect(assign).not.toHaveBeenCalled();
  });
});
