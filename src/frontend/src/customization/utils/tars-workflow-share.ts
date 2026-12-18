// TARS: the Workflow page is Langflow inside LibreChat's iframe. Sharing a project is LibreChat's
// dialog (the shares live in pwc_tars), so the project menu only asks the parent page to open it.

export const TARS_WORKFLOW_MESSAGE_SOURCE = "tars-workflow";

export interface TarsShareProjectMessage {
  source: typeof TARS_WORKFLOW_MESSAGE_SOURCE;
  type: "share-project";
  projectId: string;
  projectName: string;
}

/**
 * The origin of the page embedding Langflow, or null when Langflow is not in a frame.
 *
 * Messages go to that origin only, never to "*". `ancestorOrigins` (Chromium, Safari) names it
 * directly; elsewhere the frame's referrer does, since the sign-in redirect keeps it.
 */
export function embeddingOrigin(
  win: Window | undefined = typeof window === "undefined" ? undefined : window,
): string | null {
  if (!win || win.parent === win) {
    return null;
  }
  const ancestor = win.location.ancestorOrigins?.[0];
  if (ancestor) {
    return ancestor;
  }
  try {
    const referrer = win.document.referrer;
    return referrer ? new URL(referrer).origin : null;
  } catch {
    return null;
  }
}

/** Ask LibreChat to open its share dialog for a project; false when there is no LibreChat page. */
export function requestProjectShare(
  projectId: string,
  projectName: string,
  win: Window = window,
): boolean {
  const origin = embeddingOrigin(win);
  if (!origin) {
    return false;
  }
  const message: TarsShareProjectMessage = {
    source: TARS_WORKFLOW_MESSAGE_SOURCE,
    type: "share-project",
    projectId,
    projectName,
  };
  win.parent.postMessage(message, origin);
  return true;
}
