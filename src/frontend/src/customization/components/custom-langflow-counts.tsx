import { LangflowCounts } from "@/components/core/appHeaderComponent/components/langflow-counts";
import { ENABLE_SOCIAL_LINKS } from "@/customization/feature-flags";

// The header renders this slot unwrapped, so the slot decides what hides on a
// narrow window. A distribution can keep its own items visible there.
export function CustomLangflowCounts() {
  if (!ENABLE_SOCIAL_LINKS) return null;
  return (
    <div className="hidden whitespace-nowrap pr-2 lg:inline-flex lg:items-center">
      <LangflowCounts />
    </div>
  );
}

export default CustomLangflowCounts;
