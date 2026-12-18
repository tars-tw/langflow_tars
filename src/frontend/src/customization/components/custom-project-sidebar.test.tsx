import { render, screen } from "@testing-library/react";
import type { FolderType } from "@/pages/MainPage/entities";
import {
  CustomProjectSidebarProjectLabel,
  CustomProjectSidebarSectionHeader,
  getCustomProjectSidebarProjectTitle,
  useCustomProjectSidebar,
} from "./custom-project-sidebar";

const mockShares = new Map<
  string,
  { project_id: string; role: string; owner_name: string }
>();

jest.mock("@/customization/hooks/use-tars-project-shares", () => ({
  useTarsProjectShares: () => ({
    enabled: true,
    settled: true,
    shareOf: (id: string) => mockShares.get(id),
    canShare: () => false,
  }),
}));

const project = (id: string, is_owner: boolean): FolderType => ({
  id,
  name: `Project ${id}`,
  description: "",
  parent_id: "",
  flows: [],
  components: [],
  owner_username: is_owner ? "me" : "amy",
  is_owner,
});

function Sidebar({ projects }: { projects: FolderType[] }) {
  const sidebar = useCustomProjectSidebar(projects);
  return (
    <ul>
      <li data-testid="item-class">{sidebar.itemClassName ?? ""}</li>
      <li data-testid="tools">{sidebar.tools}</li>
      {sidebar.projects.map((item, index) => (
        <div key={item.id}>
          <CustomProjectSidebarSectionHeader
            projects={sidebar.projects}
            index={index}
          />
          <li data-testid="row">
            <CustomProjectSidebarProjectLabel
              project={item}
              defaultLabel={item.name}
            />
          </li>
        </div>
      ))}
    </ul>
  );
}

describe("TARS project sidebar", () => {
  beforeEach(() => mockShares.clear());

  it("leaves a list of one's own projects as it was", () => {
    render(<Sidebar projects={[project("a", true), project("b", true)]} />);

    expect(screen.queryByTestId("project-section-mine")).toBeNull();
    expect(screen.queryByTestId("project-section-shared")).toBeNull();
    expect(screen.getAllByTestId("row").map((row) => row.textContent)).toEqual([
      "Project a",
      "Project b",
    ]);
    expect(screen.getByTestId("item-class")).toBeEmptyDOMElement();
    expect(screen.getByTestId("tools")).toBeEmptyDOMElement();
  });

  it("puts one's own projects first under headings, shared ones with owner and role", () => {
    mockShares.set("s1", {
      project_id: "s1",
      role: "editor",
      owner_name: "Amy Lin",
    });
    render(
      <Sidebar
        projects={[
          project("s1", false),
          project("a", true),
          project("s2", false),
        ]}
      />,
    );

    expect(screen.getByTestId("project-section-mine")).toHaveTextContent(
      "Mine",
    );
    expect(screen.getByTestId("project-section-shared")).toHaveTextContent(
      "Shared with me",
    );
    expect(screen.getAllByTestId("row").map((row) => row.textContent)).toEqual([
      "Project a",
      "Project s1Owner: Amy Lin · Editor",
      // Not in the shares answer yet: the owner from the project list, no role.
      "Project s2Owner: amy",
    ]);
    expect(screen.getByTestId("item-class")).not.toBeEmptyDOMElement();
  });

  it("keeps the default title", () => {
    expect(
      getCustomProjectSidebarProjectTitle(project("a", false), "title"),
    ).toBe("title");
  });
});
