import { render, screen } from "@testing-library/react";
import { TooltipProvider } from "@/components/ui/tooltip";
import AppHeader from "../index";

jest.mock("@/assets/LangflowLogo.svg?react", () => ({
  __esModule: true,
  default: () => null,
}));
jest.mock("@/alerts/alertDropDown", () => ({
  __esModule: true,
  default: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));
jest.mock("@/components/common/modelProviderCountComponent", () => ({
  __esModule: true,
  default: () => null,
}));
jest.mock("@/customization/components/custom-AccountMenu", () => ({
  __esModule: true,
  default: () => null,
}));
jest.mock("@/customization/components/custom-langflow-counts", () => ({
  __esModule: true,
  default: () => <span data-testid="counts-slot" />,
}));
jest.mock("@/customization/components/custom-org-selector", () => ({
  __esModule: true,
  CustomOrgSelector: () => null,
}));
jest.mock("@/customization/hooks/use-custom-navigate", () => ({
  useCustomNavigate: () => jest.fn(),
}));
jest.mock("../components/FlowMenu", () => ({
  __esModule: true,
  default: () => null,
}));

describe("AppHeader counts slot", () => {
  // TARS: the header shows no GitHub or Discord counts.
  it("should_not_render_the_counts_slot", () => {
    render(
      <TooltipProvider>
        <AppHeader />
      </TooltipProvider>,
    );

    expect(screen.getByTestId("app-header")).toBeInTheDocument();
    expect(screen.queryByTestId("counts-slot")).not.toBeInTheDocument();
  });
});
