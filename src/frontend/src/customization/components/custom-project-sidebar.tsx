import { type ReactNode, useMemo } from "react";
import { useTranslation } from "react-i18next";
import { useTarsProjectShares } from "@/customization/hooks/use-tars-project-shares";
import type { FolderType } from "@/pages/MainPage/entities";

export interface CustomProjectSidebarState {
  activeIndicatorClassName?: string;
  className?: string;
  contentClassName?: string;
  footer: ReactNode;
  footerClassName?: string;
  footerContentClassName?: string;
  footerItemClassName?: string;
  headerClassName?: string;
  headerContainerClassName?: string;
  headerRowClassName?: string;
  itemActionClassName?: string;
  itemClassName?: string;
  projects: FolderType[];
  secondaryNavigationState?: "open" | "closed";
  tools: ReactNode;
}

// TARS: projects other people shared through pwc_tars are the ones this user does not own.
const isShared = (project: FolderType) => project.is_owner === false;

// TARS: 「我的」 first, then 「分享給我」, each in the order the API gave.
export function useCustomProjectSidebar(
  projects: FolderType[],
): CustomProjectSidebarState {
  const ordered = useMemo(() => {
    const list = projects ?? [];
    return [
      ...list.filter((project) => !isShared(project)),
      ...list.filter(isShared),
    ];
  }, [projects]);
  return {
    projects: ordered,
    // A shared project has a second line: 擁有者 and the role.
    itemClassName: ordered.some(isShared) ? "h-auto min-h-9 py-1.5" : undefined,
    tools: null,
    footer: null,
  };
}

// TARS: the 「我的」/「分享給我」 heading where a section starts. A list holding only one's own
// projects has no headings.
export function CustomProjectSidebarSectionHeader({
  projects,
  index,
}: {
  projects: FolderType[];
  index: number;
}) {
  const { t } = useTranslation();
  const project = projects[index];
  if (!project || !projects.some(isShared)) {
    return null;
  }
  const shared = isShared(project);
  if (index > 0 && isShared(projects[index - 1]) === shared) {
    return null;
  }
  return (
    <li
      className="px-2 pb-1 pt-3 text-xs font-medium text-muted-foreground first:pt-1"
      data-testid={shared ? "project-section-shared" : "project-section-mine"}
    >
      {t(
        shared ? "tars.workflowShare.sharedWithMe" : "tars.workflowShare.mine",
      )}
    </li>
  );
}

export function CustomProjectSidebarProjectLabel({
  project,
  defaultLabel,
}: {
  project: FolderType;
  defaultLabel: string;
}) {
  const { t } = useTranslation();
  const { settled, shareOf } = useTarsProjectShares();
  if (!isShared(project)) {
    return <span className="block truncate">{defaultLabel}</span>;
  }
  const share = shareOf(project.id);
  const owner = share?.owner_name || project.owner_username || "";
  let detail = "\u00a0"; // keeps the row's height until the shares arrive
  if (share) {
    detail = t("tars.workflowShare.ownerLine", {
      owner,
      role: t(`tars.workflowShare.role.${share.role}`),
    });
  } else if (settled) {
    detail = t("tars.workflowShare.owner", { owner });
  }
  return (
    <span className="block min-w-0">
      <span className="block truncate">{project.name}</span>
      <span
        className="block truncate text-xs text-muted-foreground"
        data-testid="project-share-detail"
      >
        {detail}
      </span>
    </span>
  );
}

export function getCustomProjectSidebarProjectTitle(
  _project: FolderType,
  defaultTitle: string,
): string {
  return defaultTitle;
}
