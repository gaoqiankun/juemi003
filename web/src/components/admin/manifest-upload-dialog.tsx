import { useCallback, useMemo, useState } from "react";
import { Upload } from "lucide-react";
import { useTranslation } from "react-i18next";
import { toast } from "sonner";

import {
  Button,
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/primitives";
import { uploadManifest } from "@/lib/admin-api";

interface ManifestUploadDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onCreated: () => Promise<void> | void;
}

function getErrorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

export function ManifestUploadDialog({
  open,
  onOpenChange,
  onCreated,
}: ManifestUploadDialogProps) {
  const { t } = useTranslation();
  const [content, setContent] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");

  const trimmedContent = useMemo(() => content.trim(), [content]);
  const canSubmit = Boolean(trimmedContent) && !submitting;

  const reset = useCallback(() => {
    setContent("");
    setError("");
  }, []);

  const handleOpenChange = useCallback((nextOpen: boolean) => {
    if (submitting) return;
    if (!nextOpen) reset();
    onOpenChange(nextOpen);
  }, [onOpenChange, reset, submitting]);

  const handleSubmit = useCallback(async () => {
    if (!canSubmit) return;

    setSubmitting(true);
    setError("");

    try {
      await uploadManifest(trimmedContent);
      toast.success(t("models.manifestUpload.success"));
      reset();
      onOpenChange(false);

      try {
        await onCreated();
      } catch (refreshError) {
        toast.error(getErrorMessage(refreshError));
      }
    } catch (submitError) {
      const message = getErrorMessage(submitError);
      setError(message || t("models.manifestUpload.errorFallback"));
      toast.error(message || t("models.manifestUpload.errorFallback"));
    } finally {
      setSubmitting(false);
    }
  }, [canSubmit, onCreated, onOpenChange, reset, t, trimmedContent]);

  return (
    <Dialog open={open} onOpenChange={handleOpenChange}>
      <DialogContent className="flex max-h-[90vh] w-[min(92vw,720px)] flex-col overflow-hidden p-4">
        <DialogHeader className="shrink-0 pr-8">
          <DialogTitle>{t("models.manifestUpload.title")}</DialogTitle>
        </DialogHeader>

        <div className="flex min-h-0 flex-1 flex-col gap-3">
          <label
            htmlFor="manifest-upload-yaml"
            className="text-xs font-semibold uppercase tracking-wide text-text-secondary"
          >
            {t("models.manifestUpload.fieldLabel")}
          </label>
          <textarea
            id="manifest-upload-yaml"
            value={content}
            onChange={(event) => {
              setContent(event.target.value);
              if (error) setError("");
            }}
            placeholder={t("models.manifestUpload.placeholder")}
            disabled={submitting}
            spellCheck={false}
            className="min-h-[300px] resize-y rounded-xl border border-outline bg-surface-container-low p-3 font-mono text-sm leading-6 text-text-primary outline-none transition placeholder:text-text-muted focus:border-accent focus:ring-2 focus:ring-accent disabled:cursor-not-allowed disabled:opacity-50"
          />

          {error ? (
            <div className="grid gap-1.5 rounded-xl border border-danger/40 bg-danger/10 p-3">
              <p className="text-xs font-semibold uppercase tracking-wide text-danger-text">
                {t("models.manifestUpload.errorTitle")}
              </p>
              <p className="break-words text-sm text-danger-text">{error}</p>
            </div>
          ) : null}
        </div>

        <div className="flex shrink-0 justify-end gap-2 pt-2">
          <Button
            type="button"
            size="sm"
            variant="outline"
            onClick={() => handleOpenChange(false)}
            disabled={submitting}
          >
            {t("models.manifestUpload.cancel")}
          </Button>
          <Button
            type="button"
            size="sm"
            onClick={handleSubmit}
            disabled={!canSubmit}
            loading={submitting}
          >
            <Upload className="h-3.5 w-3.5" />
            {t("models.manifestUpload.submit")}
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}
