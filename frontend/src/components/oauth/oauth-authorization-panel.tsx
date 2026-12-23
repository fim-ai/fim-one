"use client"

import { useCallback, useEffect, useState } from "react"
import { useFormatter, useTranslations } from "next-intl"
import { Loader2, LogIn, RefreshCw, ShieldCheck, Unplug } from "lucide-react"
import { toast } from "sonner"
import { Button } from "@/components/ui/button"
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
import { oauth2Api } from "@/lib/api"
import { getErrorMessage } from "@/lib/error-utils"
import { startOAuthAuthorization } from "@/lib/oauth-authorize"
import type { OAuthResourceType, OAuthStatus } from "@/types/oauth"

interface OAuthAuthorizationPanelProps {
  resourceType: OAuthResourceType
  resourceId: string
  name: string
  /** Changes when the resource is saved, which can delete the authorization. */
  revision?: string | null
}

/** The current user's OAuth authorization of one resource: authorize, refresh, revoke. */
export function OAuthAuthorizationPanel({ resourceType, resourceId, name, revision }: OAuthAuthorizationPanelProps) {
  const t = useTranslations("oauth")
  const tError = useTranslations("errors")
  const tc = useTranslations("common")
  const format = useFormatter()
  const [status, setStatus] = useState<OAuthStatus | null>(null)
  const [busy, setBusy] = useState(false)
  const [revokeOpen, setRevokeOpen] = useState(false)

  const load = useCallback(async () => {
    try {
      setStatus(await oauth2Api.status(resourceType, resourceId))
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
    }
  }, [resourceType, resourceId, tError])

  useEffect(() => {
    void load()
  }, [load, revision])

  const authorize = async () => {
    setBusy(true)
    try {
      toast.info(t("redirecting"))
      await startOAuthAuthorization(resourceType, resourceId)
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
      setBusy(false)
    }
  }

  const refresh = async () => {
    setBusy(true)
    try {
      setStatus(await oauth2Api.refresh(resourceType, resourceId))
      toast.success(t("refreshed"))
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
    } finally {
      setBusy(false)
    }
  }

  const revoke = async () => {
    setRevokeOpen(false)
    setBusy(true)
    try {
      const result = await oauth2Api.revoke(resourceType, resourceId)
      toast.success(result.provider_revoked ? t("revoked") : t("revokedLocally"))
      await load()
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="mt-4 space-y-3 rounded-md border border-border p-3">
      <p className="flex items-center gap-2 text-sm font-medium">
        <ShieldCheck className="h-4 w-4" />
        {t("statusTitle")}
      </p>
      {status === null ? (
        <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" />
      ) : (
        <p className="text-xs text-muted-foreground">
          {status.authorized
            ? status.expires_at
              ? t("statusAuthorized", {
                  time: format.dateTime(new Date(status.expires_at), {
                    dateStyle: "medium",
                    timeStyle: "short",
                  }),
                })
              : t("statusAuthorizedNoExpiry")
            : t("statusNotAuthorized")}
        </p>
      )}
      <div className="flex flex-wrap gap-2">
        <Button type="button" size="sm" className="gap-1.5" onClick={authorize} disabled={busy}>
          <LogIn className="h-3.5 w-3.5" />
          {status?.authorized ? t("reauthorize") : t("authorize")}
        </Button>
        {status?.authorized && status.has_refresh_token && (
          <Button type="button" size="sm" variant="outline" className="gap-1.5" onClick={refresh} disabled={busy}>
            <RefreshCw className="h-3.5 w-3.5" />
            {t("refresh")}
          </Button>
        )}
        {status?.authorized && (
          <Button
            type="button"
            size="sm"
            variant="outline"
            className="gap-1.5 text-destructive"
            onClick={() => setRevokeOpen(true)}
            disabled={busy}
          >
            <Unplug className="h-3.5 w-3.5" />
            {t("revoke")}
          </Button>
        )}
      </div>

      <AlertDialog open={revokeOpen} onOpenChange={setRevokeOpen}>
        <AlertDialogContent className="sm:max-w-sm">
          <AlertDialogHeader>
            <AlertDialogTitle>{t("revokeTitle")}</AlertDialogTitle>
            <AlertDialogDescription>{t("revokeDescription", { name })}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{tc("cancel")}</AlertDialogCancel>
            <AlertDialogAction
              className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
              onClick={revoke}
            >
              {t("revoke")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}
