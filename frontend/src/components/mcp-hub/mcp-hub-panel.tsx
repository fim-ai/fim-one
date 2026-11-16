"use client"

import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { usePathname, useRouter, useSearchParams } from "next/navigation"
import { useTranslations } from "next-intl"
import { Eye, Loader2, MoreHorizontal, RefreshCw, Search } from "lucide-react"
import { toast } from "sonner"

import { Badge } from "@/components/ui/badge"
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
import { LoadFailed } from "@/components/usage/asset-usage-panel"
import { apiFetch } from "@/lib/api"
import { getErrorMessage } from "@/lib/error-utils"
import {
  DEFAULT_MCP_HUB_FILTERS,
  MCP_HUB_PERIODS,
  type McpHubFilters,
  type McpHubItem,
  type McpHubNumberMessage,
  type McpHubPage,
  type McpHubPeriod,
  durationMessage,
  failureRateMessage,
  healthBadgeClass,
  healthHintKey,
  healthLabelKey,
  mcpHubQuery,
  readMcpHubFilters,
  writeMcpHubFilters,
} from "@/lib/mcp-hub"
import { cn } from "@/lib/utils"

const PAGE_SIZE = 20

interface McpHubPanelProps {
  /** ``/api/admin/mcp-hub`` or ``/api/orgs/{id}/mcp-hub``. */
  endpoint: string
  /**
   * Keep period, search and page in the URL query. For a page; leave off
   * inside an overlay. Needs a ``<Suspense>`` boundary above it.
   */
  syncToUrl?: boolean
}

/** MCP servers with their state and call numbers; the server decides which. */
export function McpHubPanel({ endpoint, syncToUrl = false }: McpHubPanelProps) {
  return syncToUrl ? <UrlMcpHubPanel endpoint={endpoint} /> : <LocalMcpHubPanel endpoint={endpoint} />
}

function LocalMcpHubPanel({ endpoint }: { endpoint: string }) {
  const [filters, setFilters] = useState<McpHubFilters>(DEFAULT_MCP_HUB_FILTERS)
  return <McpHubPanelView endpoint={endpoint} filters={filters} onFiltersChange={setFilters} />
}

function UrlMcpHubPanel({ endpoint }: { endpoint: string }) {
  const searchParams = useSearchParams()
  const router = useRouter()
  const pathname = usePathname()
  const filters = useMemo(() => readMcpHubFilters(searchParams), [searchParams])
  const onFiltersChange = useCallback(
    (next: McpHubFilters) => {
      const query = writeMcpHubFilters(searchParams, next).toString()
      router.replace(query ? `${pathname}?${query}` : pathname, { scroll: false })
    },
    [searchParams, router, pathname],
  )
  return <McpHubPanelView endpoint={endpoint} filters={filters} onFiltersChange={onFiltersChange} />
}

interface McpHubPanelViewProps {
  endpoint: string
  filters: McpHubFilters
  onFiltersChange: (filters: McpHubFilters) => void
}

function McpHubPanelView({ endpoint, filters, onFiltersChange }: McpHubPanelViewProps) {
  const t = useTranslations("mcpHub")
  const tc = useTranslations("common")
  const tError = useTranslations("errors")
  const { formatDateTime } = useDateFormatter()

  const { period, q: search, page } = filters
  // The box shows what is typed; a search set from outside (the URL, going
  // back) replaces it.
  const [searchText, setSearchText] = useState(search)
  const [shownSearch, setShownSearch] = useState(search)
  if (search !== shownSearch) {
    setShownSearch(search)
    setSearchText(search)
  }
  const [data, setData] = useState<McpHubPage | null>(null)
  const [isLoading, setIsLoading] = useState(true)
  const [loadFailed, setLoadFailed] = useState(false)
  const [detail, setDetail] = useState<McpHubItem | null>(null)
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
      const query = mcpHubQuery({ period, page, size: PAGE_SIZE, q: search })
      const result = await apiFetch<McpHubPage>(`${endpoint}?${query}`)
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
  }, [endpoint, period, page, search, tError])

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

  const numberText = (message: McpHubNumberMessage | null): string =>
    message ? t(message.key, message.values) : "--"

  const publishedTo = (item: McpHubItem): string => {
    if (!item.org_id) return t("notPublished")
    const name = item.org_name || item.org_id
    if (item.publish_status === "pending_review") return t("publishedPendingReview", { name })
    if (item.publish_status === "rejected") return t("publishedRejected", { name })
    return name
  }

  const items = data?.items ?? []
  const pages = data?.pages ?? 1

  return (
    <div className="space-y-4">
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
        <Select value={period} onValueChange={(v) => onFiltersChange({ ...filters, period: v as McpHubPeriod, page: 1 })}>
          <SelectTrigger className="w-40" aria-label={t("period")}>
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {MCP_HUB_PERIODS.map((value) => (
              <SelectItem key={value} value={value}>{t(`period${value}`)}</SelectItem>
            ))}
          </SelectContent>
        </Select>
        <Button variant="outline" size="sm" onClick={load} disabled={isLoading} className="h-9">
          <RefreshCw className={cn("h-3.5 w-3.5 mr-1.5", isLoading && "animate-spin")} />
          {tc("refresh")}
        </Button>
      </div>

      {isLoading ? (
        <div className="flex items-center justify-center py-16">
          <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" />
        </div>
      ) : loadFailed ? (
        <LoadFailed message={t("loadFailed")} retryLabel={tc("retry")} onRetry={load} />
      ) : items.length === 0 ? (
        <div className="rounded-md border border-border bg-muted/30 p-4 text-sm text-muted-foreground">
          {t("noServers")}
        </div>
      ) : (
        <div className="rounded-md border border-border overflow-x-auto">
          <table className="w-full min-w-max text-sm">
            <thead>
              <tr className="border-b border-border bg-muted/40">
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colName")}</th>
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colOwner")}</th>
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colPublishedTo")}</th>
                <th className="px-4 py-2.5 text-right font-medium text-muted-foreground">{t("colTools")}</th>
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colHealth")}</th>
                <th className="px-4 py-2.5 text-right font-medium text-muted-foreground">{t("colCalls")}</th>
                <th className="px-4 py-2.5 text-right font-medium text-muted-foreground">{t("colFailureRate")}</th>
                <th className="px-4 py-2.5 text-right font-medium text-muted-foreground">{t("colAvgDuration")}</th>
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colLastCall")}</th>
                <th className="px-4 py-2.5 text-right font-medium text-muted-foreground">{tc("actions")}</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border">
              {items.map((item) => (
                <tr key={item.id} className="hover:bg-muted/20 transition-colors">
                  <td className="px-4 py-3">
                    <div className="flex items-center gap-2">
                      <span className="font-medium text-foreground">{item.name}</span>
                      <Badge variant="secondary" className="font-mono text-[10px]">{item.transport}</Badge>
                    </div>
                  </td>
                  <td className="px-4 py-3 text-muted-foreground">{item.owner_name || "--"}</td>
                  <td className="px-4 py-3 text-muted-foreground">{publishedTo(item)}</td>
                  <td className="px-4 py-3 text-right tabular-nums">{item.tool_count}</td>
                  <td className="px-4 py-3">
                    <Badge variant="outline" className={healthBadgeClass(item.health)} title={t(healthHintKey(item))}>
                      {t(healthLabelKey(item.health))}
                    </Badge>
                  </td>
                  <td className="px-4 py-3 text-right tabular-nums">{item.calls}</td>
                  <td className="px-4 py-3 text-right tabular-nums">{numberText(failureRateMessage(item.failure_rate))}</td>
                  <td className="px-4 py-3 text-right tabular-nums">{numberText(durationMessage(item.avg_response_time_ms))}</td>
                  <td className="px-4 py-3 text-muted-foreground text-xs">
                    {formatDateTime(item.last_call_at, t("never"))}
                  </td>
                  <td className="px-4 py-3 text-right">
                    <DropdownMenu>
                      <DropdownMenuTrigger asChild>
                        <Button variant="ghost" size="sm" className="h-7 w-7 p-0" aria-label={tc("actions")}>
                          <MoreHorizontal className="h-4 w-4" />
                        </Button>
                      </DropdownMenuTrigger>
                      <DropdownMenuContent align="end">
                        <DropdownMenuItem onClick={() => setDetail(item)}>
                          <Eye className="mr-2 h-4 w-4" />
                          {t("viewDetails")}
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

      <Dialog open={detail !== null} onOpenChange={(next) => { if (!next) setDetail(null) }}>
        <DialogContent className="sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>{t("detailsTitle", { name: detail?.name ?? "" })}</DialogTitle>
            <DialogDescription>{detail ? t(healthHintKey(detail)) : ""}</DialogDescription>
          </DialogHeader>
          {detail && (
            <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-2 text-sm">
              <dt className="text-muted-foreground">{t("colHealth")}</dt>
              <dd>
                <Badge variant="outline" className={healthBadgeClass(detail.health)}>
                  {t(healthLabelKey(detail.health))}
                </Badge>
              </dd>
              <dt className="text-muted-foreground">{t("detailTransport")}</dt>
              <dd className="font-mono text-xs">{detail.transport}</dd>
              <dt className="text-muted-foreground">{t("colOwner")}</dt>
              <dd>{detail.owner_name || "--"}</dd>
              <dt className="text-muted-foreground">{t("colPublishedTo")}</dt>
              <dd>{publishedTo(detail)}</dd>
              <dt className="text-muted-foreground">{t("colTools")}</dt>
              <dd className="tabular-nums">{detail.tool_count}</dd>
              {detail.description && (
                <>
                  <dt className="text-muted-foreground">{t("detailDescription")}</dt>
                  <dd className="break-words">{detail.description}</dd>
                </>
              )}
              <dt className="text-muted-foreground">{t("colCalls")}</dt>
              <dd className="tabular-nums">{detail.calls}</dd>
              <dt className="text-muted-foreground">{t("detailFailures")}</dt>
              <dd className="tabular-nums">
                {t("detailFailuresValue", {
                  count: detail.failures,
                  rate: numberText(failureRateMessage(detail.failure_rate)),
                })}
              </dd>
              <dt className="text-muted-foreground">{t("colAvgDuration")}</dt>
              <dd className="tabular-nums">{numberText(durationMessage(detail.avg_response_time_ms))}</dd>
              <dt className="text-muted-foreground">{t("colLastCall")}</dt>
              <dd>{formatDateTime(detail.last_call_at, t("never"))}</dd>
              {detail.last_call_ok !== null && (
                <>
                  <dt className="text-muted-foreground">{t("detailLastCallResult")}</dt>
                  <dd>{detail.last_call_ok ? t("detailLastCallOk") : t("detailLastCallFailed")}</dd>
                </>
              )}
              {detail.last_error && (
                <>
                  <dt className="text-muted-foreground">{t("detailLastError")}</dt>
                  <dd className="break-all font-mono text-xs text-destructive">{detail.last_error}</dd>
                </>
              )}
            </dl>
          )}
        </DialogContent>
      </Dialog>
    </div>
  )
}
