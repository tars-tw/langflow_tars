import type { ReactNode } from "react";
import { useTarsSignIn } from "@/customization/hooks/use-tars-sign-in";

export interface CustomLoginFormGateProps {
  children: ReactNode;
}

// TARS: people sign in through TARS (see custom-login-sso-options), so the Langflow password
// form shows only where TARS sign-in is off, or with `?local` for whoever looks after Langflow.
export default function CustomLoginFormGate({
  children,
}: CustomLoginFormGateProps) {
  const { enabled, local } = useTarsSignIn();
  if (enabled && !local) {
    return null;
  }
  return <>{children}</>;
}
