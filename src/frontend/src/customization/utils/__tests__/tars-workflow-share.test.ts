import {
  embeddingOrigin,
  requestProjectShare,
  TARS_WORKFLOW_MESSAGE_SOURCE,
} from "../tars-workflow-share";

function framed({
  ancestor,
  referrer = "",
}: {
  ancestor?: string;
  referrer?: string;
}) {
  const parent = { postMessage: jest.fn() };
  const win = {
    parent,
    location: { ancestorOrigins: ancestor ? [ancestor] : [] },
    document: { referrer },
  } as unknown as Window;
  return { win, parent };
}

describe("TARS Workflow share request", () => {
  it("does nothing outside a frame", () => {
    const win = { location: {}, document: { referrer: "" } } as Window;
    (win as unknown as { parent: Window }).parent = win;

    expect(embeddingOrigin(win)).toBeNull();
    expect(requestProjectShare("p1", "Project", win)).toBe(false);
  });

  it("posts to the embedding page's origin only", () => {
    const { win, parent } = framed({ ancestor: "https://tars.example" });

    expect(requestProjectShare("p1", "我的專案", win)).toBe(true);
    expect(parent.postMessage).toHaveBeenCalledWith(
      {
        source: TARS_WORKFLOW_MESSAGE_SOURCE,
        type: "share-project",
        projectId: "p1",
        projectName: "我的專案",
      },
      "https://tars.example",
    );
  });

  it("falls back to the referrer's origin", () => {
    const { win } = framed({ referrer: "http://localhost:3090/workflow?x=1" });

    expect(embeddingOrigin(win)).toBe("http://localhost:3090");
  });

  it("gives up without either", () => {
    const { win, parent } = framed({});

    expect(requestProjectShare("p1", "Project", win)).toBe(false);
    expect(parent.postMessage).not.toHaveBeenCalled();
  });
});
