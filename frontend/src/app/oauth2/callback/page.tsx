"use client"

import { Suspense, useEffect, useRef, useState } from "react"
import Link from "next/link"
import { useRouter, useSearchParams } from "next/navigation"
import { useTranslations } from "next-intl"
import { CheckCircle2, Loader2, XCircle } from "lucide-react"
import { Button } from "@/components/ui/button"
import { oauth2Api } from "@/lib/api"
import { getErrorMessage } from "@/lib/error-utils"
import { resourcePath, takeOAuthReturnPath } from "@/lib/oauth-authorize"

type Outcome =
  | { kind: "working" }
  | { kind: "done"; name: string; back: string }
  | { kind: "failed"; message: string; back: string }

/**
 * Where a provider sends the browser after the user decided. The code and
 * state are posted with the user's session; the server accepts the state
 * only from the user who started the authorization.
 */
function OAuthCallback() {
  const t = useTranslations("oauth")
  const tError = useTranslations("errors")
  const params = useSearchParams()
  const router = useRouter()
  const [outcome, setOutcome] = useState<Outcome>({ kind: "working" })
  const sent = useRef(false)

  useEffect(() => {
    if (sent.current) return
    sent.current = true
    const state = params.get("state")
    const code = params.get("code")
    const error = params.get("error")
    const iss = params.get("iss")
    const kept = takeOAuthReturnPath()
    // The code is single-use: take it out of the address bar and history.
    window.history.replaceState(null, "", window.location.pathname)
    if (!state) {
      setOutcome({ kind: "failed", message: t("callbackMissing"), back: kept ?? "/" })
      return
    }
    oauth2Api
      .callback({ state, code, error, iss })
      .then((result) => {
        const back = kept ?? resourcePath(result.resource_type, result.resource_id)
        setOutcome({ kind: "done", name: result.name, back })
        router.replace(back)
      })
      .catch((err) => {
        setOutcome({ kind: "failed", message: getErrorMessage(err, tError), back: kept ?? "/" })
      })
  }, [params, router, t, tError])

  return (
    <div className="flex h-full items-center justify-center px-6">
      <div className="w-full max-w-sm space-y-4 rounded-lg border border-border bg-card p-6 text-center">
        <h1 className="text-base font-semibold">{t("callbackTitle")}</h1>
        {outcome.kind === "working" && (
          <p className="flex items-center justify-center gap-2 text-sm text-muted-foreground">
            <Loader2 className="h-4 w-4 animate-spin" />
            {t("callbackWorking")}
          </p>
        )}
        {outcome.kind === "done" && (
          <p className="flex items-center justify-center gap-2 text-sm text-green-600 dark:text-green-400">
            <CheckCircle2 className="h-4 w-4" />
            {t("callbackSuccess", { name: outcome.name })}
          </p>
        )}
        {outcome.kind === "failed" && (
          <div className="space-y-1">
            <p className="flex items-center justify-center gap-2 text-sm text-destructive">
              <XCircle className="h-4 w-4" />
              {t("callbackFailed")}
            </p>
            <p className="text-xs text-muted-foreground">{outcome.message}</p>
          </div>
        )}
        {outcome.kind !== "working" && (
          <Button asChild variant="outline" size="sm">
            <Link href={outcome.back}>{t("callbackBack")}</Link>
          </Button>
        )}
      </div>
    </div>
  )
}

export default function OAuthCallbackPage() {
  return (
    <Suspense fallback={null}>
      <OAuthCallback />
    </Suspense>
  )
}
