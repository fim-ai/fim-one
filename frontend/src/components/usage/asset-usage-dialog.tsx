"use client"

import { useEffect, useState } from "react"
import { useTranslations } from "next-intl"
import { Loader2 } from "lucide-react"
import { toast } from "sonner"

import { AssetUsageOrgTable, LoadFailed } from "@/components/usage/asset-usage-panel"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { useDateFormatter } from "@/hooks/use-date-formatter"
import { apiFetch } from "@/lib/api"
import {
  ASSET_USAGE_PERIODS,
  type AssetUsageItem,
  type AssetUsagePage,
  type AssetUsagePeriod,
  type AssetUsageType,
  assetUsageQuery,
  callsHintKey,
} from "@/lib/asset-usage"
import { getErrorMessage } from "@/lib/error-utils"

interface AssetUsageDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  resourceType: AssetUsageType
  resourceId: string
  name: string
}

/** The reuse numbers of one asset, for its owner. */
export function AssetUsageDialog({ open, onOpenChange, resourceType, resourceId, name }: AssetUsageDialogProps) {
  const t = useTranslations("assetUsage")
  const tc = useTranslations("common")
  const tError = useTranslations("errors")
  const { formatDate } = useDateFormatter()

  const [period, setPeriod] = useState<AssetUsagePeriod>("30d")
  const [item, setItem] = useState<AssetUsageItem | null>(null)
  const [isLoading, setIsLoading] = useState(false)
  const [loadFailed, setLoadFailed] = useState(false)
  const [attempt, setAttempt] = useState(0)

  useEffect(() => {
    if (!open) return
    let cancelled = false
    setIsLoading(true)
    setLoadFailed(false)
    const query = assetUsageQuery({ type: resourceType, period, resourceId })
    apiFetch<AssetUsagePage>(`/api/asset-usage/mine?${query}`)
      .then((page) => { if (!cancelled) setItem(page.items[0] ?? null) })
      .catch((err) => {
        if (cancelled) return
        setItem(null)
        setLoadFailed(true)
        toast.error(getErrorMessage(err, tError))
      })
      .finally(() => { if (!cancelled) setIsLoading(false) })
    return () => { cancelled = true }
  }, [open, resourceType, resourceId, period, attempt, tError])

  const stats: { label: string; value: string | number; hint?: string }[] = item
    ? [
        { label: t("colSubscribers"), value: item.subscribers },
        { label: t("colReferences"), value: item.references, hint: t("referencesHint") },
        {
          label: t("colCalls"),
          value: item.calls ?? t("notRecorded"),
          hint: t(callsHintKey(resourceType)),
        },
        { label: t("colUsers"), value: item.users ?? "--" },
      ]
    : []

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-xl" onClick={(e) => e.stopPropagation()}>
        <DialogHeader>
          <DialogTitle>{t("dialogTitle", { name })}</DialogTitle>
          <DialogDescription>{t("dialogDescription")}</DialogDescription>
        </DialogHeader>

        <div className="space-y-4">
          <Select value={period} onValueChange={(v) => setPeriod(v as AssetUsagePeriod)}>
            <SelectTrigger className="w-full" aria-label={t("period")}>
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {ASSET_USAGE_PERIODS.map((value) => (
                <SelectItem key={value} value={value}>{t(`period${value}`)}</SelectItem>
              ))}
            </SelectContent>
          </Select>

          {isLoading ? (
            <div className="flex items-center justify-center py-10">
              <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" />
            </div>
          ) : loadFailed ? (
            <LoadFailed message={t("loadFailed")} retryLabel={tc("retry")} onRetry={() => setAttempt((n) => n + 1)} />
          ) : item ? (
            <>
              <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
                {stats.map((stat) => (
                  <div key={stat.label} className="rounded-md border border-border bg-muted/30 p-3" title={stat.hint}>
                    <p className="text-xs font-medium text-muted-foreground">{stat.label}</p>
                    <p className="text-xl font-semibold tabular-nums">{stat.value}</p>
                  </div>
                ))}
              </div>
              {item.calls !== null && (
                <p className="text-xs text-muted-foreground">
                  {t("lastUsedLine", { date: formatDate(item.last_used_at, t("never")) })}
                </p>
              )}
              <AssetUsageOrgTable item={item} />
            </>
          ) : (
            <p className="text-sm text-muted-foreground">{t("noAssets")}</p>
          )}
        </div>
      </DialogContent>
    </Dialog>
  )
}
