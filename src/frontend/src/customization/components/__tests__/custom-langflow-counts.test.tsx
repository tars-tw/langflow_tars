import { render } from "@testing-library/react";
import CustomLangflowCounts from "../custom-langflow-counts";

jest.mock(
  "@/components/core/appHeaderComponent/components/langflow-counts",
  () => ({
    LangflowCounts: () => <span data-testid="community-counts" />,
  }),
);

describe("CustomLangflowCounts", () => {
  it("should_render_nothing_while_social_links_are_disabled", () => {
    const { container } = render(<CustomLangflowCounts />);

    expect(container).toBeEmptyDOMElement();
  });
});
