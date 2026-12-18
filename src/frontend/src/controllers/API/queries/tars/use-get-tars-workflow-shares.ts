// TARS: Workflow projects shared through pwc_tars (Langflow /api/v1/tars/workflow-shares/mine).
import useAuthStore from "@/stores/authStore";
import type { useQueryFunctionType } from "@/types/api";
import { api } from "../../api";
import { getURL } from "../../helpers/constants";
import { UseRequestProcessor } from "../../services/request-processor";

export type TarsWorkflowShareRole = "viewer" | "editor" | "owner";

export interface TarsSharedProject {
  project_id: string;
  role: TarsWorkflowShareRole;
  /** The creator's pwc_tars display name. */
  owner_name: string;
}

export interface TarsWorkflowShares {
  /** Sharing is in force: the TARS plugin is installed and authorization is on. */
  enabled: boolean;
  projects: TarsSharedProject[];
}

/** Roles change in pwc_tars, and Langflow caches them for 30 seconds. */
const STALE_MS = 30_000;

export const useGetTarsWorkflowShares: useQueryFunctionType<
  undefined,
  TarsWorkflowShares
> = (options) => {
  const { query } = UseRequestProcessor();
  const isAuthenticated = useAuthStore((state) => state.isAuthenticated);

  const getSharesFn = async (): Promise<TarsWorkflowShares> => {
    const { data } = await api.get<TarsWorkflowShares>(
      getURL("TARS_WORKFLOW_SHARES"),
    );
    return data;
  };

  return query(["useGetTarsWorkflowShares"], getSharesFn, {
    staleTime: STALE_MS,
    refetchOnWindowFocus: true,
    ...options,
    enabled: isAuthenticated && (options?.enabled ?? true),
  });
};
