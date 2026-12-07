import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render as renderOnly, screen } from "@testing-library/react";
import type { AxiosError } from "axios";
import type { ReactElement } from "react";
import { APP_NAME } from "@/customization/config-constants";
import { customShouldSkipAuthRefresh } from "../../utils/custom-should-skip-auth-refresh";
import { CustomAdminPageMenuItem } from "../custom-admin-page-menu-item";
import { CustomHeaderMenuItemsTitle } from "../custom-header-menu-items-title";
import CustomLoginBrandTitle from "../custom-login-brand-title";
import CustomLoginSignupPrompt from "../custom-login-signup-prompt";
import CustomLoginSsoOptions from "../custom-login-sso-options";
import CustomResourceShareAction from "../custom-resource-share-action";
import CustomSettingsPasswordFormGate from "../custom-settings-password-form-gate";

/** TARS sign-in is off here (the server says so), which keeps the OSS seams as they were. */
const render = (ui: ReactElement) =>
  renderOnly(
    <QueryClientProvider client={new QueryClient()}>{ui}</QueryClientProvider>,
  );

describe("OSS auth customization seams", () => {
  beforeEach(() => {
    global.fetch = jest.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ enabled: false }),
    }) as unknown as typeof fetch;
  });

  it("does not render admin navigation", () => {
    const { container } = render(
      <CustomAdminPageMenuItem onNavigate={jest.fn()} />,
    );

    expect(container).toBeEmptyDOMElement();
  });

  it("does not render an account-menu identity header", () => {
    const { container } = render(<CustomHeaderMenuItemsTitle />);

    expect(container).toBeEmptyDOMElement();
  });

  it("renders the OSS product name as the login brand", () => {
    render(<CustomLoginBrandTitle />);

    expect(screen.getByText(APP_NAME)).toBeInTheDocument();
  });

  it("passes signup prompt children through", async () => {
    render(
      <CustomLoginSignupPrompt>
        <p>Don't have an account? Sign Up</p>
      </CustomLoginSignupPrompt>,
    );

    expect(
      await screen.findByText("Don't have an account? Sign Up"),
    ).toBeInTheDocument();
  });

  // TARS: 密碼由 LibreChat > pwc_tars 管理，設定頁不顯示密碼表單
  it("hides the settings password form", () => {
    render(
      <CustomSettingsPasswordFormGate>
        <p>Password settings</p>
      </CustomSettingsPasswordFormGate>,
    );

    expect(screen.queryByText("Password settings")).not.toBeInTheDocument();
  });

  it("renders no SSO login options", () => {
    const { container } = render(<CustomLoginSsoOptions />);

    expect(container).toBeEmptyDOMElement();
  });

  it("keeps non-flow share entry points inert in OSS", () => {
    const { container } = render(
      <CustomResourceShareAction
        resourceId="resource-1"
        resourceType="project"
        resourceName="Project one"
      />,
    );

    expect(container).toBeEmptyDOMElement();
  });

  it("does not skip auth refresh for an ordinary 403", () => {
    const error = {
      response: { status: 403, data: { detail: "must_change_password" } },
    } as AxiosError;

    expect(customShouldSkipAuthRefresh(error)).toBe(false);
  });

  it("skips auth refresh for a tier denial carried on the error-code header", () => {
    const error = {
      response: {
        status: 403,
        headers: { "x-langflow-error-code": "tier_limit_reached" },
        data: { detail: { error_code: "tier_limit_reached", message: "nope" } },
      },
    } as unknown as AxiosError;

    expect(customShouldSkipAuthRefresh(error)).toBe(true);
  });

  it("skips auth refresh for a feature gate carried only in the body", () => {
    const error = {
      response: {
        status: 403,
        data: {
          detail: { error_code: "feature_not_in_tier", message: "upgrade" },
        },
      },
    } as unknown as AxiosError;

    expect(customShouldSkipAuthRefresh(error)).toBe(true);
  });

  it("skips auth refresh for a tier denial readable only through headers.get", () => {
    // Axios v1 hands the interceptor an AxiosHeaders instance, where the header
    // is reachable through get() and not as a plain own property. The body here
    // carries no error code, so only the get() fallback can answer.
    const error = {
      response: {
        status: 403,
        headers: {
          get: (name: string) =>
            name === "x-langflow-error-code" ? "tier_limit_reached" : undefined,
        },
        data: { detail: { message: "nope" } },
      },
    } as unknown as AxiosError;

    expect(customShouldSkipAuthRefresh(error)).toBe(true);
  });

  it("does not skip auth refresh for an unrelated error code", () => {
    const error = {
      response: {
        status: 403,
        headers: { "x-langflow-error-code": "superuser_required" },
      },
    } as unknown as AxiosError;

    expect(customShouldSkipAuthRefresh(error)).toBe(false);
  });
});
