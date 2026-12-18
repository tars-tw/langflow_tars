import { useTranslation } from "react-i18next";
import { FolderSelectItem } from "@/components/core/folderSidebarComponent/components/sideBarFolderButtons/components/folder-select-item";
import { DropdownMenuItem } from "@/components/ui/dropdown-menu";
import { useTarsProjectShares } from "@/customization/hooks/use-tars-project-shares";
import { requestProjectShare } from "@/customization/utils/tars-workflow-share";
import { useFolderStore } from "@/stores/foldersStore";

export type CustomShareResourceType =
  | "deployment"
  | "project"
  | "knowledge_base"
  | "file";

export type CustomShareResourceSubtype = "knowledge_base" | "memory";

export interface CustomResourceShareActionProps {
  resourceId: string;
  resourceType: CustomShareResourceType;
  resourceSubtype?: CustomShareResourceSubtype;
  resourceName?: string;
  /** Compact actions use only an icon; headers may request a text label. */
  display?: "icon" | "label" | "menu";
}

// OSS no-op for everything but the project menu. TARS: a project's creator, or someone they made
// an owner, gets 「分享」, which asks LibreChat (the page around the Workflow iframe) to open
// its share dialog; the shares themselves live in pwc_tars.
export default function CustomResourceShareAction(
  props: CustomResourceShareActionProps,
) {
  if (props.resourceType !== "project" || props.display !== "menu") {
    return null;
  }
  return <TarsProjectShareMenuItem {...props} />;
}

function TarsProjectShareMenuItem({
  resourceId,
  resourceName,
}: CustomResourceShareActionProps) {
  const { t } = useTranslation();
  const { canShare } = useTarsProjectShares();
  const project = useFolderStore((state) =>
    state.folders?.find((folder) => folder.id === resourceId),
  );
  if (!canShare(project)) {
    return null;
  }
  return (
    <DropdownMenuItem
      data-testid="btn-share-project"
      className="text-xs"
      onClick={(e) => {
        e.stopPropagation();
        requestProjectShare(resourceId, project?.name ?? resourceName ?? "");
      }}
    >
      <FolderSelectItem
        name={t("tars.workflowShare.share")}
        iconName="Share2"
      />
    </DropdownMenuItem>
  );
}
