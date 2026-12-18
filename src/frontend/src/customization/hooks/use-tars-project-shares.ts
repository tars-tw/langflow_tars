// TARS: who shared which Workflow project with the signed-in user, and who may share a project.
import { useMemo } from "react";
import {
  type TarsSharedProject,
  useGetTarsWorkflowShares,
} from "@/controllers/API/queries/tars/use-get-tars-workflow-shares";
import { embeddingOrigin } from "@/customization/utils/tars-workflow-share";
import type { FolderType } from "@/pages/MainPage/entities";

export interface TarsProjectShares {
  /** Sharing is in force on this Langflow. */
  enabled: boolean;
  /** The shares have been fetched (or failed to): labels can settle. */
  settled: boolean;
  /** The share behind a project someone else created, if it is shared with this user. */
  shareOf: (
    projectId: string | undefined | null,
  ) => TarsSharedProject | undefined;
  /** The creator, or someone the creator made an owner, inside LibreChat's Workflow page. */
  canShare: (project: FolderType | undefined) => boolean;
}

export function useTarsProjectShares(): TarsProjectShares {
  const { data, isFetched } = useGetTarsWorkflowShares();
  return useMemo(() => {
    const byProject = new Map(
      (data?.projects ?? []).map((share) => [share.project_id, share]),
    );
    const enabled = data?.enabled === true;
    const shareOf = (projectId: string | undefined | null) =>
      projectId ? byProject.get(projectId) : undefined;
    return {
      enabled,
      settled: isFetched,
      shareOf,
      canShare: (project) =>
        enabled &&
        !!project?.id &&
        embeddingOrigin() !== null &&
        (project.is_owner !== false || shareOf(project.id)?.role === "owner"),
    };
  }, [data, isFetched]);
}
