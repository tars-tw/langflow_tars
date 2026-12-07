import type { ReactNode } from "react";
import { useTarsSignIn } from "@/customization/hooks/use-tars-sign-in";

export interface CustomLoginSignupPromptProps {
  children: ReactNode;
}

// TARS: accounts come from TARS sign-in, so there is no self-registration to offer while it is on.
export default function CustomLoginSignupPrompt({
  children,
}: CustomLoginSignupPromptProps) {
  const { enabled } = useTarsSignIn();
  if (enabled) {
    return null;
  }
  return <>{children}</>;
}
