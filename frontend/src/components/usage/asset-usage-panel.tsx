"use client"

import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { usePathname, useRouter, useSearchParams } from "next/navigation"
import { useTranslations } from "next-intl"
import { Building2, Loader2, MoreHorizontal, RefreshCw, Search } from "lucide-react"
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
  DEFAULT_ASSET_USAGE_FILTERS,
  type AssetUsageFilters,
  type AssetUsageItem,
  type AssetUsagePage,
  type AssetUsagePeriod,
  assetUsageQuery,
  assetUsageTypeLabelKey,
  callsHintKey,
  otherOrgsRow,
  readAssetUsageFilters,
  writeAssetUsageFilters,
} from "@/lib/asset-usage"
import { getErrorMessage } from "@/lib/error-utils"
import { cn } from "@/lib/utils"

const PAGE_SIZE = 20

interface AssetUsagePanelProps {
  /** ``/api/admin/asset-usage`` or ``/api/orgs/{id}/asset-usage``. */
  endpoint: string
  /**
   * Keep type, period, search and page in the URL query. For a page; leave
   * off inside an overlay. Needs a ``<Suspense>`` boundary above it.
   */
  syncToUrl?: boolean
}

/**
 * The reuse numbers of every asset one reader may see, one type at a time.
 * Which assets and which numbers is the server's decision; this renders
 * what comes back.
 */
export function AssetUsagePanel({ endpoint, syncToUrl = false }: AssetUsagePanelProps) {
  return syncToUrl ? <UrlAssetUsagePanel endpoint={endpoint} /> : <LocalAssetUsagePanel endpoint={endpoint} />
}

function LocalAssetUsagePanel({ endpoint }: { endpoint: string }) {
  const [filters, setFilters] = useState<AssetUsageFilters>(DEFAULT_ASSET_USAGE_FILTERS)
  return <AssetUsagePanelView endpoint={endpoint} filters={filters} onFiltersChange={setFilters} />
}

function UrlAssetUsagePanel({ endpoint }: { endpoint: string }) {
  const searchParams = useSearchParams()
  const router = useRouter()
  const pathname = usePathname()
  const filters = useMemo(() => readAssetUsageFilters(searchParams), [searchParams])
  const onFiltersChange = useCallback(
    (next: AssetUsageFilters) => {
      const query = writeAssetUsageFilters(searchParams, next).toString()
      router.replace(query ? `${pathname}?${query}` : pathname, { scroll: false })
    },
    [searchParams, router, pathname],
  )
  return <AssetUsagePanelView endpoint={endpoint} filters={filters} onFiltersChange={onFiltersChange} />
}

interface AssetUsagePanelViewProps {
  endpoint: string
  filters: AssetUsageFilters
  onFiltersChange: (filters: AssetUsageFilters) => void
}

function AssetUsagePanelView({ endpoint, filters, onFiltersChange }: AssetUsagePanelViewProps) {
  const t = useTranslations("assetUsage")
  const tc = useTranslations("common")
  const tError = useTranslations("errors")
  const { formatDate } = useDateFormatter()

  const { type, period, q: search, page } = filters
  // The box shows what is typed; a search set from outside (the URL, going
  // back) replaces it.
  const [searchText, setSearchText] = useState(search)
  const [shownSearch, setShownSearch] = useState(search)
  if (search !== shownSearch) {
    setShownSearch(search)
    setSearchText(search)
  }
  const [data, setData] = useState<AssetUsagePage | null>(null)
  const [isLoading, setIsLoading] = useState(true)
  const [loadFailed, setLoadFailed] = useState(false)
  const [orgsOf, setOrgsOf] = useState<AssetUsageItem | null>(null)
  const debounceRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  // Only the latest request may set the state; an older answer is dropped.
  const requestSeq = useRef(0)
  // The debounced search applies to the filters current when it fires.
  const filtersRef = useRef(filters)
  useEffect(() => { filtersRef.current = filters }, [filters])

  const load = useCallback(async () => {
    const seq = ++requestSeq.current
    setIsLoading(true)
    setLoadFailed(false)
    try {
      const query = assetUsageQuery({ type, period, page, size: PAGE_SIZE, q: search })
      const result = await apiFetch<AssetUsagePage>(`${endpoint}?${query}`)
      if (seq !== requestSeq.current) return
      setData(result)
    } catch (err) {
      if (seq !== requestSeq.current) return
      setData(null)
      setLoadFailed(true)
      toast.error(getErrorMessage(err, tError))
    } finally {
      if (seq === requestSeq.current) setIsLoading(false)
    }
  }, [endpoint, type, period, page, search, tError])

  useEffect(() => { load() }, [load])
  useEffect(() => () => {
    requestSeq.current++
    if (debounceRef.current) clearTimeout(debounceRef.current)
  }, [])

  const handleSearchChange = (value: string) => {
    setSearchText(value)
    if (debounceRef.current) clearTimeout(debounceRef.current)
    debounceRef.current = setTimeout(() => {
      onFiltersChange({ ...filtersRef.current, q: value, page: 1 })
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
            onClick={() => onFiltersChange({ ...filters, type: name, page: 1 })}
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
            value={searchText}
            onChange={(e) => handleSearchChange(e.target.value)}
          />
        </div>
        <Select value={period} onValueChange={(v) => onFiltersChange({ ...filters, period: v as AssetUsagePeriod, page: 1 })}>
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
      ) : loadFailed ? (
        <LoadFailed message={t("loadFailed")} retryLabel={tc("retry")} onRetry={load} />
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
            <Button variant="outline" size="sm" disabled={page <= 1} onClick={() => onFiltersChange({ ...filters, page: Math.max(1, page - 1) })}>
              {tc("previous")}
            </Button>
            <span>{t("pageOf", { page, pages })}</span>
            <Button variant="outline" size="sm" disabled={page >= pages} onClick={() => onFiltersChange({ ...filters, page: Math.min(pages, page + 1) })}>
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

/** A failed load: says so and offers to try again, in place of stale numbers. */
export function LoadFailed({ message, retryLabel, onRetry }: { message: string; retryLabel: string; onRetry: () => void }) {
  return (
    <div className="flex items-center justify-between gap-3 rounded-md border border-destructive/30 bg-destructive/5 p-4 text-sm">
      <span className="text-destructive">{message}</span>
      <Button variant="outline" size="sm" onClick={onRetry}>
        <RefreshCw className="mr-1.5 h-3.5 w-3.5" />
        {retryLabel}
      </Button>
    </div>
  )
}

/** The organizations that subscribe to or call one asset. */
export function AssetUsageOrgTable({ item }: { item: AssetUsageItem }) {
  const t = useTranslations("assetUsage")
  const others = otherOrgsRow(item)

  if (item.orgs.length === 0 && !others) {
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
          {others && (
            <tr>
              <td className="px-4 py-2 text-muted-foreground">{t("otherOrganizations", { count: others.count })}</td>
              <td className="px-4 py-2 text-right tabular-nums">{others.subscribers}</td>
              <td className="px-4 py-2 text-right tabular-nums">{item.calls === null ? "--" : others.calls}</td>
            </tr>
          )}
        </tbody>
      </table>
    </div>
  )
}
