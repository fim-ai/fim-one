"use client"

import { useCallback, useEffect, useState } from "react"
import { useTranslations } from "next-intl"
import { Eye, FlaskConical, History, Loader2, MoreHorizontal, RotateCcw, Square } from "lucide-react"
import { toast } from "sonner"
import { Button } from "@/components/ui/button"
import { Badge } from "@/components/ui/badge"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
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
  DialogFooter,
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
import { skillApi } from "@/lib/api"
import { getErrorMessage } from "@/lib/error-utils"
import { useDateFormatter } from "@/hooks/use-date-formatter"
import type {
  SkillResponse,
  SkillVersionDetail,
  SkillVersionList,
  SkillVersionSummary,
} from "@/types/skill"

interface SkillVersionsSheetProps {
  skillId: string | null
  open: boolean
  onOpenChange: (open: boolean) => void
  onChanged: (skill: SkillResponse) => void
}

function showValue(value: unknown, empty: string): string {
  if (value === null || value === undefined || value === "") return empty
  if (Array.isArray(value) && value.length === 0) return empty
  if (typeof value === "string") return value
  return JSON.stringify(value, null, 2)
}

export function SkillVersionsSheet({ skillId, open, onOpenChange, onChanged }: SkillVersionsSheetProps) {
  const t = useTranslations("skills.versions")
  const tc = useTranslations("common")
  const tError = useTranslations("errors")
  const { formatDateTime } = useDateFormatter()
  const [list, setList] = useState<SkillVersionList | null>(null)
  const [isLoading, setIsLoading] = useState(false)
  const [detail, setDetail] = useState<SkillVersionDetail | null>(null)
  const [pendingRestore, setPendingRestore] = useState<SkillVersionSummary | null>(null)
  const [isRestoring, setIsRestoring] = useState(false)
  const [rolloutVersion, setRolloutVersion] = useState<SkillVersionSummary | null>(null)
  const [percent, setPercent] = useState("10")
  const [percentError, setPercentError] = useState<string | null>(null)
  const [isSavingRollout, setIsSavingRollout] = useState(false)

  const load = useCallback(async () => {
    if (!skillId) return
    setIsLoading(true)
    try {
      setList(await skillApi.listVersions(skillId))
    } catch (err) {
      toast.error(`${t("loadFailed")} ${getErrorMessage(err, tError)}`)
    } finally {
      setIsLoading(false)
    }
  }, [skillId, t, tError])

  useEffect(() => {
    if (open) load()
  }, [open, load])

  const fieldLabel = (field: string) => (t.has(`fields.${field}`) ? t(`fields.${field}`) : field)
  const sourceLabel = (v: SkillVersionSummary) =>
    v.source === "restore"
      ? t("sources.restore", { number: v.restored_from ?? "?" })
      : t.has(`sources.${v.source}`)
        ? t(`sources.${v.source}`)
        : v.source

  const viewChanges = async (v: SkillVersionSummary) => {
    if (!skillId) return
    try {
      setDetail(await skillApi.getVersion(skillId, v.version_number))
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
    }
  }

  const confirmRestore = async () => {
    if (!pendingRestore || !skillId) return
    setIsRestoring(true)
    try {
      const restored = await skillApi.restoreVersion(skillId, pendingRestore.version_number)
      toast.success(t("restoreSuccess", { number: pendingRestore.version_number }))
      setPendingRestore(null)
      onChanged(restored)
      await load()
    } catch (err) {
      toast.error(t("restoreFailed", { message: getErrorMessage(err, tError) }))
    } finally {
      setIsRestoring(false)
    }
  }

  const saveRollout = async (version: number | null, pct: number) => {
    if (!skillId) return
    setIsSavingRollout(true)
    try {
      const updated = await skillApi.setRollout(skillId, { canary_version: version, canary_percent: pct })
      toast.success(version === null ? t("canaryEnded") : t("canarySaved", { number: version, percent: pct }))
      setRolloutVersion(null)
      onChanged(updated)
      await load()
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
    } finally {
      setIsSavingRollout(false)
    }
  }

  const submitRollout = () => {
    const pct = Number(percent)
    if (!Number.isInteger(pct) || pct < 1 || pct > 100) {
      setPercentError(t("percentInvalid"))
      return
    }
    if (rolloutVersion) saveRollout(rolloutVersion.version_number, pct)
  }

  const items = list?.items ?? []
  const canary = list && list.canary_version !== null && list.canary_percent > 0 ? list : null

  return (
    <>
      <Sheet open={open} onOpenChange={onOpenChange}>
        <SheetContent side="right" className="w-full sm:max-w-lg overflow-y-auto">
          <SheetHeader>
            <SheetTitle className="flex items-center gap-2">
              <History className="h-4 w-4" />
              {t("title")}
            </SheetTitle>
            <SheetDescription>{t("description", { max: list?.max_versions ?? 50 })}</SheetDescription>
          </SheetHeader>

          <div className="px-4 pb-4 space-y-3">
            {canary && (
              <div className="flex items-center justify-between gap-2 rounded-md border px-3 py-2 text-sm">
                <span>
                  {t("canaryActive", { number: canary.canary_version ?? 0, percent: canary.canary_percent })}
                </span>
                <Button
                  size="sm"
                  variant="outline"
                  disabled={isSavingRollout}
                  onClick={() => saveRollout(null, 0)}
                >
                  <Square className="h-3.5 w-3.5" />
                  {t("endCanary")}
                </Button>
              </div>
            )}
            {isLoading && !list ? (
              <div className="flex justify-center py-8">
                <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" />
              </div>
            ) : items.length === 0 ? (
              <p className="text-sm text-muted-foreground py-6 text-center">{t("empty")}</p>
            ) : (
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
                          {canary?.canary_version === v.version_number && (
                            <Badge variant="outline" className="text-[10px]">
                              {t("canaryBadge", { percent: canary.canary_percent })}
                            </Badge>
                          )}
                        </div>
                        <div className="text-xs text-muted-foreground">
                          {sourceLabel(v)} · {formatDateTime(v.created_at)}
                          {v.file_count > 0 && ` · ${t("fileCount", { count: v.file_count })}`}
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
                              <MoreHorizontal className="h-4 w-4" />
                            </Button>
                          </DropdownMenuTrigger>
                          <DropdownMenuContent align="end">
                            <DropdownMenuItem onClick={() => viewChanges(v)}>
                              <Eye className="mr-2 h-4 w-4" />
                              {t("viewChanges")}
                            </DropdownMenuItem>
                            <DropdownMenuItem
                              disabled={list?.current_version === v.version_number}
                              onClick={() => {
                                setPercent(String(canary?.canary_percent || 10))
                                setPercentError(null)
                                setRolloutVersion(v)
                              }}
                            >
                              <FlaskConical className="mr-2 h-4 w-4" />
                              {t("rollout")}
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
                      {t("versionNumber", { number: detail.version_number })}
                    </th>
                    <th className="py-2 font-medium text-muted-foreground">{t("current")}</th>
                  </tr>
                </thead>
                <tbody>
                  {detail.diff.map((d) => (
                    <tr key={d.field} className="border-b border-border/40 align-top">
                      <td className="py-2 pr-2 font-medium">{fieldLabel(d.field)}</td>
                      <td className="py-2 pr-2">
                        <pre className="whitespace-pre-wrap break-words font-mono">
                          {showValue(d.version, t("emptyValue"))}
                        </pre>
                      </td>
                      <td className="py-2">
                        <pre className="whitespace-pre-wrap break-words font-mono">
                          {showValue(d.current, t("emptyValue"))}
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

      <Dialog
        open={rolloutVersion !== null}
        onOpenChange={(o) => { if (!o && !isSavingRollout) setRolloutVersion(null) }}
      >
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>
              {rolloutVersion && t("rolloutTitle", { number: rolloutVersion.version_number })}
            </DialogTitle>
            <DialogDescription>{t("rolloutDescription")}</DialogDescription>
          </DialogHeader>
          <div className="space-y-1.5">
            <Label htmlFor="skill-canary-percent">{t("percentLabel")}</Label>
            <Input
              id="skill-canary-percent"
              type="number"
              min={1}
              max={100}
              value={percent}
              aria-invalid={!!percentError}
              onChange={(e) => {
                setPercent(e.target.value)
                setPercentError(null)
              }}
            />
            {percentError && <p className="text-sm text-destructive">{percentError}</p>}
          </div>
          <DialogFooter>
            <Button variant="ghost" disabled={isSavingRollout} onClick={() => setRolloutVersion(null)}>
              {tc("cancel")}
            </Button>
            <Button disabled={isSavingRollout} onClick={submitRollout}>
              {isSavingRollout && <Loader2 className="h-4 w-4 animate-spin" />}
              {t("rolloutSave")}
            </Button>
          </DialogFooter>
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
            <AlertDialogDescription>{t("restoreDescription")}</AlertDialogDescription>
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
