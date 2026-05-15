import { useTranslation } from "react-i18next";

import { Progress } from "@/components/ui/progress";
import type { AdminPendingItem } from "@/hooks/use-models-data";

interface FirstRunWizardProps {
  defaultPendingItem: AdminPendingItem | null;
}

export function FirstRunWizard({ defaultPendingItem }: FirstRunWizardProps) {
  const { t } = useTranslation();

  if (!defaultPendingItem || defaultPendingItem.downloadStatus === "pending") {
    return (
      <div className="flex flex-col items-center gap-2 py-10 text-center">
        <p className="text-sm font-semibold text-text-primary">{t("models.firstRun.title")}</p>
        <p className="text-xs text-text-secondary">{t("models.firstRun.description")}</p>
      </div>
    );
  }

  return (
    <div className="flex flex-col items-center gap-3 py-10 text-center">
      <p className="text-sm font-semibold text-text-primary">{defaultPendingItem.displayName}</p>
      <div className="w-full max-w-xs grid gap-1.5">
        <p className="text-xs text-text-muted">{t("models.firstRun.downloading")}</p>
        <Progress value={defaultPendingItem.downloadProgress} />
      </div>
    </div>
  );
}
