"use client"

import { useCallback, useEffect, useRef, useState } from "react"
import Link from "next/link"
import { usePathname, useRouter, useSearchParams } from "next/navigation"
import { useTranslations } from "next-intl"
import { ExternalLink, ListChecks, Loader2, MoreHorizontal, RotateCcw, Square } from "lucide-react"
import { toast } from "sonner"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { useDateFormatter } from "@/hooks/use-date-formatter"
import { taskApi, type TaskGroup, type TaskItem } from "@/lib/api"
import { getErrorMessage } from "@/lib/error-utils"

const PAGE_SIZE = 20
const TABS = ["all", "scheduled", "webhook", "async"] as const
type Tab = (typeof TABS)[number]

const TAB_LABELS: Record<Tab, string> = {
  all: "tabAll",
  scheduled: "tabScheduled",
  webhook: "tabWebhook",
  async: "tabAsync",
}

function statusVariant(status: string): "default" | "secondary" | "destructive" | "outline" {
  if (status === "running" || status === "pending" || status === "waiting") return "default"
  if (status === "completed") return "secondary"
  if (status === "failed") return "destructive"
  return "outline"
}

function openHref(item: TaskItem): string | null {
  if (item.kind === "chat_turn" && item.conversation_id) return `/?c=${item.conversation_id}`
  if (item.kind === "workflow_run" && item.workflow_id) return `/workflows/${item.workflow_id}`
  return null
}

/** The caller's scheduled, webhook-triggered and background runs. */
export function TaskCenter() {
  const t = useTranslations("tasks")
  const tc = useTranslations("common")
  const tError = useTranslations("errors")
  const { formatDateTime } = useDateFormatter()
  const router = useRouter()
  const pathname = usePathname()
  const searchParams = useSearchParams()
  const raw = searchParams.get("tab")
  const tab: Tab = TABS.includes(raw as Tab) ? (raw as Tab) : "all"

  const [items, setItems] = useState<TaskItem[]>([])
  const [page, setPage] = useState(1)
  const [pages, setPages] = useState(1)
  const [isLoading, setIsLoading] = useState(true)
  const [busy, setBusy] = useState<string | null>(null)

  // Only the latest request may set the state; an older answer is dropped.
  const requestSeq = useRef(0)

  const load = useCallback(async () => {
    const seq = ++requestSeq.current
    setIsLoading(true)
    try {
      const group: TaskGroup | undefined = tab === "all" ? undefined : tab
      const data = await taskApi.list({ group, page, size: PAGE_SIZE })
      if (seq !== requestSeq.current) return
      setItems(data.items)
      setPages(Math.max(1, data.pages))
    } catch (err: unknown) {
      if (seq === requestSeq.current) toast.error(getErrorMessage(err, tError))
    } finally {
      if (seq === requestSeq.current) setIsLoading(false)
    }
  }, [tab, page, tError])

  // Stop and Retry reload the tab open when they finish, not the one they began on.
  const loadRef = useRef(load)
  useEffect(() => {
    loadRef.current = load
    load()
  }, [load])

  const changeTab = (value: string) => {
    const next = new URLSearchParams(searchParams.toString())
    if (value === "all") next.delete("tab")
    else next.set("tab", value)
    setPage(1)
    const qs = next.toString()
    router.replace(qs ? `${pathname}?${qs}` : pathname, { scroll: false })
  }

  const act = async (item: TaskItem, action: "stop" | "retry") => {
    setBusy(item.id)
    try {
      if (action === "stop") {
        await taskApi.stop(item.id)
        toast.success(t("stopped"))
      } else {
        await taskApi.retry(item.id)
        toast.success(t("retried"))
      }
      await loadRef.current()
    } catch (err: unknown) {
      toast.error(getErrorMessage(err, tError))
    } finally {
      setBusy(null)
    }
  }

  return (
    <div className="flex h-full flex-col overflow-hidden">
      <div className="flex items-center gap-2 border-b border-border/40 px-6 py-4">
        <ListChecks className="h-5 w-5 text-muted-foreground" />
        <div>
          <h1 className="text-lg font-semibold">{t("title")}</h1>
          <p className="text-sm text-muted-foreground">{t("subtitle")}</p>
        </div>
      </div>
      <div className="flex-1 overflow-y-auto px-6 py-4 space-y-4">
        <Tabs value={tab} onValueChange={changeTab}>
          <TabsList>
            {TABS.map((key) => (
              <TabsTrigger key={key} value={key}>
                {t(TAB_LABELS[key])}
              </TabsTrigger>
            ))}
          </TabsList>
        </Tabs>

        <div className="overflow-x-auto rounded-md border border-border">
          <table className="w-full text-sm">
            <thead className="bg-muted/40">
              <tr className="text-left">
                <th className="px-3 py-2 font-medium text-muted-foreground">{t("colName")}</th>
                <th className="px-3 py-2 font-medium text-muted-foreground">{t("colTrigger")}</th>
                <th className="px-3 py-2 font-medium text-muted-foreground">{t("colStatus")}</th>
                <th className="px-3 py-2 font-medium text-muted-foreground">{t("colStarted")}</th>
                <th className="px-3 py-2 font-medium text-muted-foreground">{t("colEnded")}</th>
                <th className="px-3 py-2 text-right font-medium text-muted-foreground">{tc("actions")}</th>
              </tr>
            </thead>
            <tbody>
              {isLoading ? (
                <tr>
                  <td colSpan={6} className="px-3 py-8 text-center">
                    <Loader2 className="mx-auto h-5 w-5 animate-spin text-muted-foreground" />
                  </td>
                </tr>
              ) : items.length === 0 ? (
                <tr>
                  <td colSpan={6} className="px-3 py-8 text-center text-muted-foreground">
                    {t("empty")}
                  </td>
                </tr>
              ) : (
                items.map((item) => {
                  const href = openHref(item)
                  return (
                    <tr key={item.id} className="border-t border-border">
                      <td className="px-3 py-2">
                        <div className="font-medium truncate max-w-[280px]">{item.name || item.id}</div>
                        <div className="text-xs text-muted-foreground">
                          {item.kind === "workflow_run" ? t("kindWorkflow") : t("kindChat")}
                        </div>
                      </td>
                      <td className="px-3 py-2">{t(`trigger_${item.trigger}`)}</td>
                      <td className="px-3 py-2">
                        <Badge variant={statusVariant(item.status)}>
                          {t.has(`status_${item.status}`) ? t(`status_${item.status}`) : item.status}
                        </Badge>
                      </td>
                      <td className="px-3 py-2 text-muted-foreground">{formatDateTime(item.started_at, "—")}</td>
                      <td className="px-3 py-2 text-muted-foreground">{formatDateTime(item.ended_at, "—")}</td>
                      <td className="px-3 py-2 text-right">
                        <DropdownMenu>
                          <DropdownMenuTrigger asChild>
                            <Button variant="ghost" className="h-7 w-7 p-0" disabled={busy === item.id}>
                              <MoreHorizontal className="h-4 w-4" />
                              <span className="sr-only">{tc("actions")}</span>
                            </Button>
                          </DropdownMenuTrigger>
                          <DropdownMenuContent align="end">
                            {href && (
                              <DropdownMenuItem asChild>
                                <Link href={href}>
                                  <ExternalLink className="mr-2 h-4 w-4" />
                                  {t("open")}
                                </Link>
                              </DropdownMenuItem>
                            )}
                            {item.can_stop && (
                              <DropdownMenuItem onClick={() => act(item, "stop")}>
                                <Square className="mr-2 h-4 w-4" />
                                {t("stop")}
                              </DropdownMenuItem>
                            )}
                            {item.can_retry && (
                              <DropdownMenuItem onClick={() => act(item, "retry")}>
                                <RotateCcw className="mr-2 h-4 w-4" />
                                {t("retry")}
                              </DropdownMenuItem>
                            )}
                          </DropdownMenuContent>
                        </DropdownMenu>
                      </td>
                    </tr>
                  )
                })
              )}
            </tbody>
          </table>
        </div>

        {pages > 1 && (
          <div className="flex items-center justify-end gap-2 text-sm">
            <Button variant="outline" size="sm" disabled={page <= 1} onClick={() => setPage((p) => p - 1)}>
              {t("previous")}
            </Button>
            <span className="text-muted-foreground">{t("pageOf", { page, pages })}</span>
            <Button variant="outline" size="sm" disabled={page >= pages} onClick={() => setPage((p) => p + 1)}>
              {t("next")}
            </Button>
          </div>
        )}
      </div>
    </div>
  )
}
