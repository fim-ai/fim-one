"use client"

import { useCallback, useEffect, useRef, useState } from "react"
import { useTranslations } from "next-intl"
import { Building2, Loader2, MoreHorizontal, Search } from "lucide-react"
import { toast } from "sonner"

import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { Input } from "@/components/ui/input"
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
  ASSET_USAGE_TYPES,
  type AssetUsageItem,
  type AssetUsagePage,
  type AssetUsagePeriod,
  type AssetUsageType,
  assetUsageQuery,
  assetUsageTypeLabelKey,
  callsHintKey,
} from "@/lib/asset-usage"
import { getErrorMessage } from "@/lib/error-utils"
import { cn } from "@/lib/utils"

const PAGE_SIZE = 20

interface AssetUsagePanelProps {
  /** ``/api/admin/asset-usage`` or ``/api/orgs/{id}/asset-usage``. */
  endpoint: string
}

/**
 * The reuse numbers of every asset one reader may see, one type at a time.
 * Which assets and which numbers is the server's decision; this renders
 * what comes back.
 */
export function AssetUsagePanel({ endpoint }: AssetUsagePanelProps) {
  const t = useTranslations("assetUsage")
  const tc = useTranslations("common")
  const tError = useTranslations("errors")
  const { formatDate } = useDateFormatter()

  const [type, setType] = useState<AssetUsageType>("agent")
  const [period, setPeriod] = useState<AssetUsagePeriod>("30d")
  const [search, setSearch] = useState("")
  const [page, setPage] = useState(1)
  const [data, setData] = useState<AssetUsagePage | null>(null)
  const [isLoading, setIsLoading] = useState(true)
  const [orgsOf, setOrgsOf] = useState<AssetUsageItem | null>(null)
  const debounceRef = useRef<ReturnType<typeof setTimeout> | null>(null)

  const load = useCallback(async () => {
    setIsLoading(true)
    try {
      const query = assetUsageQuery({ type, period, page, size: PAGE_SIZE, q: search })
      setData(await apiFetch<AssetUsagePage>(`${endpoint}?${query}`))
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
    } finally {
      setIsLoading(false)
    }
  }, [endpoint, type, period, page, search, tError])

  useEffect(() => { load() }, [load])
  useEffect(() => () => { if (debounceRef.current) clearTimeout(debounceRef.current) }, [])

  const handleSearchChange = (value: string) => {
    if (debounceRef.current) clearTimeout(debounceRef.current)
    debounceRef.current = setTimeout(() => {
      setSearch(value)
      setPage(1)
    }, 300)
  }

  const items = data?.items ?? []
  const pages = data?.pages ?? 1

  return (
    <div className="space-y-4">
      <div className="inline-flex flex-wrap items-center rounded-md border border-border bg-muted/40 p-0.5 gap-0.5">
        {ASSET_USAGE_TYPES.map((name) => (
          <button
            key={name}
            type="button"
            onClick={() => { setType(name); setPage(1) }}
            className={cn(
              "px-3 py-1.5 text-sm rounded-sm transition-colors font-medium",
              type === name
                ? "bg-background shadow-xs text-foreground"
                : "text-muted-foreground hover:text-foreground",
            )}
          >
            {t(assetUsageTypeLabelKey(name))}
          </button>
        ))}
      </div>

      <div className="flex items-center gap-3">
        <div className="relative flex-1">
          <Search className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
          <Input
            placeholder={t("searchPlaceholder")}
            aria-label={t("searchPlaceholder")}
            className="pl-9"
            onChange={(e) => handleSearchChange(e.target.value)}
          />
        </div>
        <Select value={period} onValueChange={(v) => { setPeriod(v as AssetUsagePeriod); setPage(1) }}>
          <SelectTrigger className="w-40" aria-label={t("period")}>
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {ASSET_USAGE_PERIODS.map((value) => (
              <SelectItem key={value} value={value}>{t(`period${value}`)}</SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>

      {isLoading ? (
        <div className="flex items-center justify-center py-16">
          <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" />
        </div>
      ) : items.length === 0 ? (
        <div className="rounded-md border border-border bg-muted/30 p-4 text-sm text-muted-foreground">
          {t("noAssets")}
        </div>
      ) : (
        <div className="rounded-md border border-border overflow-x-auto">
          <table className="w-full min-w-max text-sm">
            <thead>
              <tr className="border-b border-border bg-muted/40">
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colName")}</th>
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colOwner")}</th>
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colPublishedTo")}</th>
                <th className="px-4 py-2.5 text-right font-medium text-muted-foreground">{t("colSubscribers")}</th>
                <th className="px-4 py-2.5 text-right font-medium text-muted-foreground" title={t("referencesHint")}>{t("colReferences")}</th>
                <th className="px-4 py-2.5 text-right font-medium text-muted-foreground" title={t(callsHintKey(type))}>{t("colCalls")}</th>
                <th className="px-4 py-2.5 text-right font-medium text-muted-foreground">{t("colUsers")}</th>
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colLastUsed")}</th>
                <th className="px-4 py-2.5 text-right font-medium text-muted-foreground">{tc("actions")}</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border">
              {items.map((item) => (
                <tr key={item.id} className="hover:bg-muted/20 transition-colors">
                  <td className="px-4 py-3 font-medium text-foreground">{item.name}</td>
                  <td className="px-4 py-3 text-muted-foreground">{item.owner_name || "--"}</td>
                  <td className="px-4 py-3 text-muted-foreground">
                    {item.org_id ? item.org_name || item.org_id : t("notPublished")}
                  </td>
                  <td className="px-4 py-3 text-right tabular-nums">{item.subscribers}</td>
                  <td className="px-4 py-3 text-right tabular-nums">{item.references}</td>
                  <td className="px-4 py-3 text-right tabular-nums">
                    {item.calls === null ? (
                      <span className="text-muted-foreground" title={t("notRecordedHint")}>{t("notRecorded")}</span>
                    ) : item.calls}
                  </td>
                  <td className="px-4 py-3 text-right tabular-nums">{item.users ?? "--"}</td>
                  <td className="px-4 py-3 text-muted-foreground text-xs">
                    {item.calls === null ? "--" : formatDate(item.last_used_at, t("never"))}
                  </td>
                  <td className="px-4 py-3 text-right">
                    <DropdownMenu>
                      <DropdownMenuTrigger asChild>
                        <Button variant="ghost" size="sm" className="h-7 w-7 p-0" aria-label={tc("actions")}>
                          <MoreHorizontal className="h-4 w-4" />
                        </Button>
                      </DropdownMenuTrigger>
                      <DropdownMenuContent align="end">
                        <DropdownMenuItem onClick={() => setOrgsOf(item)}>
                          <Building2 className="mr-2 h-4 w-4" />
                          {t("viewOrganizations")}
                        </DropdownMenuItem>
                      </DropdownMenuContent>
                    </DropdownMenu>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {!isLoading && items.length > 0 && (
        <div className="flex items-center justify-between text-sm text-muted-foreground">
          <span>{t("totalItems", { count: data?.total ?? 0 })}</span>
          <div className="flex items-center gap-2">
            <Button variant="outline" size="sm" disabled={page <= 1} onClick={() => setPage((p) => Math.max(1, p - 1))}>
              {tc("previous")}
            </Button>
            <span>{t("pageOf", { page, pages })}</span>
            <Button variant="outline" size="sm" disabled={page >= pages} onClick={() => setPage((p) => Math.min(pages, p + 1))}>
              {tc("next")}
            </Button>
          </div>
        </div>
      )}

      <Dialog open={orgsOf !== null} onOpenChange={(next) => { if (!next) setOrgsOf(null) }}>
        <DialogContent className="sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>{t("organizationsTitle", { name: orgsOf?.name ?? "" })}</DialogTitle>
            <DialogDescription>{t(`period${period}`)}</DialogDescription>
          </DialogHeader>
          {orgsOf && <AssetUsageOrgTable item={orgsOf} />}
        </DialogContent>
      </Dialog>
    </div>
  )
}

/** The organizations that subscribe to or call one asset. */
export function AssetUsageOrgTable({ item }: { item: AssetUsageItem }) {
  const t = useTranslations("assetUsage")

  if (item.orgs.length === 0) {
    return <p className="text-sm text-muted-foreground">{t("noOrganizations")}</p>
  }
  return (
    <div className="rounded-md border border-border overflow-x-auto">
      <table className="w-full text-sm">
        <thead>
          <tr className="border-b border-border bg-muted/40">
            <th className="px-4 py-2 text-left font-medium text-muted-foreground">{t("colOrganization")}</th>
            <th className="px-4 py-2 text-right font-medium text-muted-foreground">{t("colSubscribers")}</th>
            <th className="px-4 py-2 text-right font-medium text-muted-foreground">{t("colCalls")}</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-border">
          {item.orgs.map((org) => (
            <tr key={org.org_id}>
              <td className="px-4 py-2 text-foreground">{org.org_name || org.org_id}</td>
              <td className="px-4 py-2 text-right tabular-nums">{org.subscribers}</td>
              <td className="px-4 py-2 text-right tabular-nums">{item.calls === null ? "--" : org.calls}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}
