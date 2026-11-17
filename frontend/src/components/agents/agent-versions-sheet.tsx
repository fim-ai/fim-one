"use client"

import { useCallback, useEffect, useState } from "react"
import { useTranslations } from "next-intl"
import { Eye, History, Loader2, MoreHorizontal, RotateCcw } from "lucide-react"
import { toast } from "sonner"
import { Button } from "@/components/ui/button"
import { Badge } from "@/components/ui/badge"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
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
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { agentApi } from "@/lib/api"
import { getErrorMessage } from "@/lib/error-utils"
import { useDateFormatter } from "@/hooks/use-date-formatter"
import type {
  AgentResponse,
  AgentVersionDetail,
  AgentVersionList,
  AgentVersionSummary,
} from "@/types/agent"

interface AgentVersionsSheetProps {
  agentId: string
  open: boolean
  onOpenChange: (open: boolean) => void
  /** Whether the settings form has unsaved changes a restore would discard. */
  formDirty: boolean
  onRestored: (agent: AgentResponse) => void
}

function showValue(value: unknown, empty: string): string {
  if (value === null || value === undefined || value === "") return empty
  if (Array.isArray(value) && value.length === 0) return empty
  if (typeof value === "string") return value
  return JSON.stringify(value, null, 2)
}

export function AgentVersionsSheet({
  agentId,
  open,
  onOpenChange,
  formDirty,
  onRestored,
}: AgentVersionsSheetProps) {
  const t = useTranslations("agents.versions")
  const tc = useTranslations("common")
  const tError = useTranslations("errors")
  const { formatDateTime } = useDateFormatter()
  const [list, setList] = useState<AgentVersionList | null>(null)
  const [isLoading, setIsLoading] = useState(false)
  const [detail, setDetail] = useState<AgentVersionDetail | null>(null)
  const [loadingDetailId, setLoadingDetailId] = useState<string | null>(null)
  const [pendingRestore, setPendingRestore] = useState<AgentVersionSummary | null>(null)
  const [isRestoring, setIsRestoring] = useState(false)

  const load = useCallback(async () => {
    setIsLoading(true)
    try {
      setList(await agentApi.listVersions(agentId))
    } catch (err) {
      toast.error(`${t("loadFailed")} ${getErrorMessage(err, tError)}`)
    } finally {
      setIsLoading(false)
    }
  }, [agentId, t, tError])

  useEffect(() => {
    if (open) load()
  }, [open, load])

  const fieldLabel = (field: string) => {
    const key = `fields.${field}`
    return t.has(key) ? t(key) : field
  }

  const sourceLabel = (v: AgentVersionSummary) =>
    v.source === "restore"
      ? t("sources.restore", { number: v.restored_from ?? "?" })
      : t.has(`sources.${v.source}`)
        ? t(`sources.${v.source}`)
        : v.source

  const viewChanges = async (v: AgentVersionSummary) => {
    setLoadingDetailId(v.id)
    try {
      setDetail(await agentApi.getVersion(agentId, v.id))
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
    } finally {
      setLoadingDetailId(null)
    }
  }

  const confirmRestore = async () => {
    if (!pendingRestore) return
    const version = pendingRestore
    setIsRestoring(true)
    try {
      const restored = await agentApi.restoreVersion(agentId, version.id)
      setPendingRestore(null)
      onRestored(restored)
      toast.success(t("restoreSuccess", { number: version.version_number }))
      await load()
    } catch (err) {
      toast.error(t("restoreFailed", { message: getErrorMessage(err, tError) }))
    } finally {
      setIsRestoring(false)
    }
  }

  const items = list?.items ?? []

  return (
    <>
      <Sheet open={open} onOpenChange={onOpenChange}>
        <SheetContent side="right" className="w-full sm:max-w-lg overflow-y-auto">
          <SheetHeader>
            <SheetTitle className="flex items-center gap-2">
              <History className="h-4 w-4" />
              {t("title")}
            </SheetTitle>
            <SheetDescription>
              {t("description", { max: list?.max_versions ?? 50 })}
            </SheetDescription>
          </SheetHeader>

          <div className="px-4 pb-4 space-y-3">
            {isLoading && !list ? (
              <div className="flex justify-center py-8">
                <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" />
              </div>
            ) : items.length === 0 ? (
              <p className="text-sm text-muted-foreground py-6 text-center">{t("empty")}</p>
            ) : (
              <>
                {list && list.current_version === null && (
                  <p className="text-xs text-muted-foreground rounded-md border border-dashed px-3 py-2">
                    {t("notKept")}
                  </p>
                )}
                <table className="w-full text-sm">
                  <thead>
                    <tr className="border-b border-border/60 text-left">
                      <th className="py-2 font-medium text-muted-foreground">{t("versionColumn")}</th>
                      <th className="py-2 text-right font-medium text-muted-foreground">{tc("actions")}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {items.map((v) => (
                      <tr key={v.id} className="border-b border-border/40 align-top">
                        <td className="py-2 pr-2">
                          <div className="flex items-center gap-2 font-medium">
                            {t("versionNumber", { number: v.version_number })}
                            {list?.current_version === v.version_number && (
                              <Badge variant="secondary" className="text-[10px]">{t("current")}</Badge>
                            )}
                          </div>
                          <div className="text-xs text-muted-foreground">
                            {sourceLabel(v)} · {formatDateTime(v.created_at)}
                          </div>
                          {v.changed_fields.length > 0 && (
                            <div className="text-xs text-muted-foreground mt-0.5">
                              {t("changed", { fields: v.changed_fields.map(fieldLabel).join(", ") })}
                            </div>
                          )}
                        </td>
                        <td className="py-2 text-right">
                          <DropdownMenu>
                            <DropdownMenuTrigger asChild>
                              <Button variant="ghost" className="h-7 w-7 p-0" aria-label={tc("actions")}>
                                {loadingDetailId === v.id ? (
                                  <Loader2 className="h-4 w-4 animate-spin" />
                                ) : (
                                  <MoreHorizontal className="h-4 w-4" />
                                )}
                              </Button>
                            </DropdownMenuTrigger>
                            <DropdownMenuContent align="end">
                              <DropdownMenuItem onClick={() => viewChanges(v)}>
                                <Eye className="mr-2 h-4 w-4" />
                                {t("viewChanges")}
                              </DropdownMenuItem>
                              <DropdownMenuItem
                                disabled={list?.current_version === v.version_number}
                                onClick={() => setPendingRestore(v)}
                              >
                                <RotateCcw className="mr-2 h-4 w-4" />
                                {t("restore")}
                              </DropdownMenuItem>
                            </DropdownMenuContent>
                          </DropdownMenu>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </>
            )}
          </div>
        </SheetContent>
      </Sheet>

      <Dialog open={detail !== null} onOpenChange={(o) => { if (!o) setDetail(null) }}>
        <DialogContent className="sm:max-w-3xl max-h-[85vh] overflow-y-auto">
          <DialogHeader>
            <DialogTitle>{detail && t("diffTitle", { number: detail.version_number })}</DialogTitle>
            <DialogDescription className="sr-only">
              {detail && t("diffTitle", { number: detail.version_number })}
            </DialogDescription>
          </DialogHeader>
          {detail && detail.diff.length === 0 ? (
            <p className="text-sm text-muted-foreground">{t("diffNone")}</p>
          ) : (
            detail && (
              <table className="w-full text-xs table-fixed">
                <thead>
                  <tr className="border-b border-border/60 text-left">
                    <th className="w-1/5 py-2 font-medium text-muted-foreground">{t("diffField")}</th>
                    <th className="py-2 font-medium text-muted-foreground">
                      {t("diffVersion", { number: detail.version_number })}
                    </th>
                    <th className="py-2 font-medium text-muted-foreground">{t("diffCurrent")}</th>
                  </tr>
                </thead>
                <tbody>
                  {detail.diff.map((d) => (
                    <tr key={d.field} className="border-b border-border/40 align-top">
                      <td className="py-2 pr-2 font-medium">{fieldLabel(d.field)}</td>
                      <td className="py-2 pr-2">
                        <pre className="whitespace-pre-wrap break-words font-mono">
                          {showValue(d.version, t("empty_value"))}
                        </pre>
                      </td>
                      <td className="py-2">
                        <pre className="whitespace-pre-wrap break-words font-mono">
                          {showValue(d.current, t("empty_value"))}
                        </pre>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )
          )}
        </DialogContent>
      </Dialog>

      <AlertDialog
        open={pendingRestore !== null}
        onOpenChange={(o) => { if (!o && !isRestoring) setPendingRestore(null) }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>
              {pendingRestore && t("restoreTitle", { number: pendingRestore.version_number })}
            </AlertDialogTitle>
            <AlertDialogDescription>
              {t("restoreDescription")}
              {formDirty && <span className="block mt-2 text-destructive">{t("restoreDirty")}</span>}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={isRestoring}>{tc("cancel")}</AlertDialogCancel>
            <AlertDialogAction
              disabled={isRestoring}
              onClick={(e) => {
                e.preventDefault()
                confirmRestore()
              }}
            >
              {isRestoring && <Loader2 className="h-4 w-4 animate-spin" />}
              {t("restore")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  )
}
