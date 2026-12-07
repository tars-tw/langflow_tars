import { useEffect } from "react";
import { useTranslation } from "react-i18next";
import { Button } from "@/components/ui/button";
import {
  goToTarsSignIn,
  recentlySentToTars,
  useTarsSignIn,
} from "@/customization/hooks/use-tars-sign-in";

// TARS: Langflow opened at its own address signs in through LibreChat (the person signed in
// there), as the Workflow page does. The login page goes there by itself, unless `?local` asks
// for the Langflow password form or a sign-in moments ago did not stick.
export default function CustomLoginSsoOptions() {
  const { t } = useTranslation();
  const { enabled, local, href } = useTarsSignIn();
  const sendOnItsOwn = enabled === true && !local && !recentlySentToTars();

  useEffect(() => {
    if (sendOnItsOwn) {
      goToTarsSignIn(href);
    }
  }, [sendOnItsOwn, href]);

  if (!enabled) {
    return null;
  }
  return (
    <div className="flex flex-col gap-2">
      <Button className="w-full" onClick={() => goToTarsSignIn(href)}>
        {t("auth.tarsSignIn")}
      </Button>
      {sendOnItsOwn && (
        <p className="text-center text-sm text-muted-foreground" role="status">
          {t("auth.tarsRedirecting")}
        </p>
      )}
    </div>
  );
}
