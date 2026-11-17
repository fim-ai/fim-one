"use client"

import { useEffect, useState } from "react"
import { useTranslations } from "next-intl"
import { Loader2 } from "lucide-react"
import { toast } from "sonner"

import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import { CopyButton } from "@/components/ui/copy-button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"
import { ApiError, reviewWebhookApi, type ReviewWebhookView } from "@/lib/api"
import { getErrorMessage } from "@/lib/error-utils"
import { useDateFormatter } from "@/hooks/use-date-formatter"

interface OrgReviewWebhookSheetProps {
  open: boolean
  onClose: () => void
  org: { id: string; name: string } | null
}

const FIELD_ERRORS = new Set(["review_webhook_url_invalid", "review_webhook_url_not_allowed"])

/** Where an organization's publish reviews are sent to an outside approval system. */
export function OrgReviewWebhookSheet({ open, onClose, org }: OrgReviewWebhookSheetProps) {
  const t = useTranslations("organizations")
  const tc = useTranslations("common")
  const tError = useTranslations("errors")
  const { formatDateTime } = useDateFormatter()

  const [view, setView] = useState<ReviewWebhookView | null>(null)
  const [url, setUrl] = useState("")
  const [rotate, setRotate] = useState(false)
  const [urlError, setUrlError] = useState<string | null>(null)
  const [secret, setSecret] = useState<string | null>(null)
  const [secretByOther, setSecretByOther] = useState(false)
  const [saving, setSaving] = useState(false)
  const [confirmRemove, setConfirmRemove] = useState(false)
  const [confirmDiscard, setConfirmDiscard] = useState(false)

  const dirty = url.trim() !== "" || rotate

  useEffect(() => {
    if (!open || !org) return
    setView(null)
    setUrl("")
    setRotate(false)
    setUrlError(null)
    setSecret(null)
    setSecretByOther(false)
    let cancelled = false
    reviewWebhookApi
      .get(org.id)
      .then((data) => {
        if (!cancelled) setView(data)
      })
      .catch((err: unknown) => {
        if (!cancelled) toast.error(getErrorMessage(err, tError))
      })
    return () => {
      cancelled = true
    }
  }, [open, org, tError])

  const requestClose = () => {
    if (dirty) setConfirmDiscard(true)
    else onClose()
  }

  const save = async () => {
    if (!org) return
    if (!url.trim()) {
      setUrlError(t("reviewWebhookUrlRequired"))
      return
    }
    setSaving(true)
    try {
      const saved = await reviewWebhookApi.save(org.id, { url: url.trim(), rotate_secret: rotate })
      setView(saved)
      setSecret(saved.secret ?? null)
      setSecretByOther(!!saved.secret_made_by_other)
      setUrl("")
      setRotate(false)
      toast.success(t("reviewWebhookSaved"))
    } catch (err: unknown) {
      if (err instanceof ApiError && err.errorCode && FIELD_ERRORS.has(err.errorCode)) {
        setUrlError(getErrorMessage(err, tError))
      } else {
        toast.error(getErrorMessage(err, tError))
      }
    } finally {
      setSaving(false)
    }
  }

  const remove = async () => {
    if (!org) return
    setSaving(true)
    try {
      setView(await reviewWebhookApi.remove(org.id))
      setSecret(null)
      toast.success(t("reviewWebhookRemoved"))
    } catch (err: unknown) {
      toast.error(getErrorMessage(err, tError))
    } finally {
      setSaving(false)
      setConfirmRemove(false)
    }
  }

  return (
    <>
      <Sheet open={open} onOpenChange={(next) => { if (!next) requestClose() }}>
        <SheetContent side="right" className="w-full sm:max-w-xl overflow-y-auto">
          <SheetHeader>
            <SheetTitle>{t("reviewWebhookTitle", { name: org?.name ?? "" })}</SheetTitle>
            <SheetDescription>{t("reviewWebhookDescription")}</SheetDescription>
          </SheetHeader>
          <div className="space-y-5 px-4 pb-6">
            {view === null ? (
              <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" />
            ) : (
              <>
                <div className="flex items-center gap-2 text-sm">
                  <Badge variant={view.configured ? "default" : "outline"}>
                    {view.configured ? t("reviewWebhookOn") : t("reviewWebhookOff")}
                  </Badge>
                </div>

                {view.configured && view.configured_by && (
                  <div className="space-y-1 text-xs text-muted-foreground">
                    <p>
                      {t("reviewWebhookConfiguredBy", {
                        name: view.configured_by,
                        date: formatDateTime(view.configured_at, "—"),
                      })}
                    </p>
                    <p>{t("reviewWebhookRotateHint")}</p>
                  </div>
                )}

                {secretByOther && view.configured_by && (
                  <p className="rounded-md border border-amber-400/40 bg-amber-50/40 p-2 text-xs dark:bg-amber-950/20">
                    {t("reviewWebhookSecretByOther", { name: view.configured_by })}
                  </p>
                )}

                <p className="text-xs text-muted-foreground">{t("reviewWebhookPendingBefore")}</p>

                <div className="space-y-1.5">
                  <Label htmlFor="review-webhook-url">
                    {view.configured ? t("reviewWebhookReplaceUrl") : t("reviewWebhookUrl")}
                  </Label>
                  <Input
                    id="review-webhook-url"
                    value={url}
                    placeholder="https://approvals.example.com/fim"
                    aria-invalid={urlError ? true : undefined}
                    onChange={(e) => {
                      setUrl(e.target.value)
                      setUrlError(null)
                    }}
                  />
                  {urlError && <p className="text-sm text-destructive">{urlError}</p>}
                  <p className="text-xs text-muted-foreground">{t("reviewWebhookUrlHint")}</p>
                </div>

                {view.has_secret && (
                  <label className="flex items-center gap-2 text-sm">
                    <Checkbox checked={rotate} onCheckedChange={(v) => setRotate(v === true)} />
                    {t("reviewWebhookRotate")}
                  </label>
                )}

                <div className="flex gap-2">
                  <Button onClick={save} disabled={saving}>
                    {saving && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
                    {tc("save")}
                  </Button>
                  {view.configured && (
                    <Button variant="outline" onClick={() => setConfirmRemove(true)} disabled={saving}>
                      {t("reviewWebhookRemove")}
                    </Button>
                  )}
                </div>

                {secret && (
                  <div className="space-y-1.5 rounded-md border border-amber-400/40 bg-amber-50/40 p-3 dark:bg-amber-950/20">
                    <div className="flex items-center justify-between">
                      <Label>{t("reviewWebhookSecret")}</Label>
                      <CopyButton text={secret} />
                    </div>
                    <code className="block break-all text-xs">{secret}</code>
                    <p className="text-xs text-muted-foreground">{t("reviewWebhookSecretOnce")}</p>
                  </div>
                )}

                <div className="space-y-1.5">
                  <div className="flex items-center justify-between">
                    <Label>{t("reviewWebhookCallback")}</Label>
                    <CopyButton text={view.callback_url} />
                  </div>
                  <code className="block break-all rounded-md border border-border bg-muted/40 p-2 text-xs">
                    {view.callback_url}
                  </code>
                  <p className="text-xs text-muted-foreground">{t("reviewWebhookCallbackHint")}</p>
                </div>
              </>
            )}
          </div>
        </SheetContent>
      </Sheet>

      <AlertDialog open={confirmRemove} onOpenChange={setConfirmRemove}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("reviewWebhookRemoveTitle")}</AlertDialogTitle>
            <AlertDialogDescription>{t("reviewWebhookRemoveDescription")}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{tc("cancel")}</AlertDialogCancel>
            <AlertDialogAction variant="destructive" onClick={remove}>
              {t("reviewWebhookRemove")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      <AlertDialog open={confirmDiscard} onOpenChange={setConfirmDiscard}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("reviewWebhookDiscardTitle")}</AlertDialogTitle>
            <AlertDialogDescription>{t("reviewWebhookDiscardDescription")}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{t("reviewWebhookKeepEditing")}</AlertDialogCancel>
            <AlertDialogAction
              onClick={() => {
                setConfirmDiscard(false)
                setUrl("")
                setRotate(false)
                onClose()
              }}
            >
              {t("reviewWebhookDiscard")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  )
}
