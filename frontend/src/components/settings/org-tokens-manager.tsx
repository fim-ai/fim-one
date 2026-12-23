"use client"

import { useCallback, useEffect, useState } from "react"
import { useTranslations } from "next-intl"
import {
  BookOpen,
  KeyRound,
  Loader2,
  MoreHorizontal,
  Pencil,
  Plus,
  Power,
  PowerOff,
  Trash2,
} from "lucide-react"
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
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Switch } from "@/components/ui/switch"
import {
  ApiError,
  orgTokenApi,
  type BindableAgent,
  type OrgToken,
  type OrgTokenOptions,
} from "@/lib/api"
import { useDateFormatter } from "@/hooks/use-date-formatter"
import { getErrorMessage } from "@/lib/error-utils"

// Radix Select treats "" as unset: the sentinel stands for "no department".
const NO_UNIT = "__default__"

interface FormState {
  name: string
  agentIds: string[]
  unitId: string
  rpm: string
  concurrent: string
  isActive: boolean
}

const EMPTY: FormState = { name: "", agentIds: [], unitId: NO_UNIT, rpm: "", concurrent: "", isActive: true }

function frontendOrigin(): string {
  return typeof window !== "undefined" ? window.location.origin : ""
}

/** What a developer of the calling system copies: create a conversation, then send a message. */
export function orgTokenExample(secret: string | null, agentId: string, origin = frontendOrigin()): string {
  const bearer = secret ?? "<organization token>"
  return [
    `curl -X POST ${origin}/api/conversations \\`,
    `  -H "Authorization: Bearer ${bearer}" \\`,
    '  -H "Content-Type: application/json" \\',
    `  -d '{"mode": "react", "agent_id": "${agentId}"}'`,
    "",
    `curl -N -X POST ${origin}/api/react \\`,
    `  -H "Authorization: Bearer ${bearer}" \\`,
    '  -H "Content-Type: application/json" \\',
    `  -d '{"q": "Hello", "agent_id": "${agentId}", "conversation_id": "<conversation id>"}'`,
  ].join("\n")
}

function parseLimit(text: string, max: number): number | null | "invalid" {
  const trimmed = text.trim()
  if (!trimmed) return null
  if (!/^\d+$/.test(trimmed)) return "invalid"
  const value = Number(trimmed)
  return value >= 1 && value <= max ? value : "invalid"
}

interface FormDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  initial: OrgToken | null
  orgId: string
  options: OrgTokenOptions | null
  onSaved: (created: (OrgToken & { secret: string }) | null) => void
}

function TokenFormDialog({ open, onOpenChange, initial, orgId, options, onSaved }: FormDialogProps) {
  const t = useTranslations("orgTokens")
  const tc = useTranslations("common")
  const tError = useTranslations("errors")

  const [form, setForm] = useState<FormState>(EMPTY)
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({})
  const [saving, setSaving] = useState(false)
  const [dirty, setDirty] = useState(false)
  const [discardOpen, setDiscardOpen] = useState(false)

  useEffect(() => {
    if (!open) return
    setForm(
      initial
        ? {
            name: initial.name ?? "",
            agentIds: [...initial.agent_ids],
            unitId: initial.unit_id ?? NO_UNIT,
            rpm: initial.rate_limit_per_minute?.toString() ?? "",
            concurrent: initial.max_concurrent?.toString() ?? "",
            isActive: initial.is_active,
          }
        : EMPTY,
    )
    setFieldErrors({})
    setDirty(false)
  }, [open, initial])

  const bindable: BindableAgent[] = options?.agents ?? []
  // A named agent that is no longer shared stays listed, so it can be unticked.
  const agents: BindableAgent[] = [
    ...bindable,
    ...(initial?.agent_ids ?? [])
      .filter((id) => !bindable.some((a) => a.id === id))
      .map((id) => ({ id, name: t("agentUnavailable", { id }), description: null })),
  ]
  const limits = options?.limits

  const change = (patch: Partial<FormState>, field?: string) => {
    setForm((prev) => ({ ...prev, ...patch }))
    setDirty(true)
    if (field) {
      setFieldErrors((prev) => {
        if (!(field in prev)) return prev
        const next = { ...prev }
        delete next[field]
        return next
      })
    }
  }

  const handleClose = () => {
    if (dirty) setDiscardOpen(true)
    else onOpenChange(false)
  }

  const handleSave = async () => {
    const errors: Record<string, string> = {}
    const rpmMax = limits?.org_rate_limit_per_minute ?? Number.MAX_SAFE_INTEGER
    const concurrentMax = limits?.org_max_concurrent ?? Number.MAX_SAFE_INTEGER
    const rpm = parseLimit(form.rpm, rpmMax)
    const concurrent = parseLimit(form.concurrent, concurrentMax)
    if (!form.name.trim()) errors.name = t("required")
    if (form.agentIds.length === 0) errors.agents = t("agentsRequired")
    if (rpm === "invalid") errors.rpm = t("limitInvalid", { max: rpmMax })
    if (concurrent === "invalid") errors.concurrent = t("limitInvalid", { max: concurrentMax })
    if (Object.keys(errors).length || rpm === "invalid" || concurrent === "invalid") {
      setFieldErrors(errors)
      return
    }
    const body = {
      name: form.name.trim(),
      agent_ids: form.agentIds,
      unit_id: form.unitId === NO_UNIT ? null : form.unitId,
      rate_limit_per_minute: rpm,
      max_concurrent: concurrent,
      is_active: form.isActive,
    }
    setSaving(true)
    try {
      if (initial) {
        await orgTokenApi.update(initial.id, body)
        toast.success(t("updated"))
        setDirty(false)
        onSaved(null)
      } else {
        const created = await orgTokenApi.create({ ...body, org_id: orgId })
        toast.success(t("created"))
        setDirty(false)
        onSaved(created)
      }
    } catch (err) {
      if (err instanceof ApiError && err.errorCode === "org_token_agents_invalid") {
        setFieldErrors({ agents: getErrorMessage(err, tError) })
      } else if (err instanceof ApiError && err.errorCode === "org_token_limit_too_high") {
        const field = err.errorArgs.field === "max_concurrent" ? "concurrent" : "rpm"
        setFieldErrors({ [field]: getErrorMessage(err, tError) })
      } else if (err instanceof ApiError && (err.errorCode === "org_unit_not_found" || err.errorCode === "org_token_unit_out_of_reach")) {
        setFieldErrors({ unit: getErrorMessage(err, tError) })
      } else {
        toast.error(getErrorMessage(err, tError))
      }
    } finally {
      setSaving(false)
    }
  }

  return (
    <>
      <Dialog
        open={open}
        onOpenChange={(next) => {
          if (!next) handleClose()
          else onOpenChange(true)
        }}
      >
        <DialogContent className="sm:max-w-lg max-h-[85vh] overflow-y-auto">
          <DialogHeader>
            <DialogTitle>{initial ? t("editTitle") : t("createTitle")}</DialogTitle>
            <DialogDescription>{t("formDescription")}</DialogDescription>
          </DialogHeader>
          <div className="space-y-4">
            <div className="space-y-1.5">
              <Label htmlFor="ot-name">{t("fieldName")}</Label>
              <Input
                id="ot-name"
                value={form.name}
                aria-invalid={!!fieldErrors.name}
                onChange={(e) => change({ name: e.target.value }, "name")}
              />
              {fieldErrors.name && <p className="text-sm text-destructive">{fieldErrors.name}</p>}
            </div>

            <div className="space-y-1.5">
              <Label>{t("fieldAgents")}</Label>
              {agents.length === 0 ? (
                <p className="text-xs text-muted-foreground">{t("noBindableAgents")}</p>
              ) : (
                <div className="max-h-48 space-y-2 overflow-y-auto rounded-md border border-border p-3">
                  {agents.map((agent) => (
                    <label key={agent.id} className="flex items-start gap-2 text-sm">
                      <Checkbox
                        checked={form.agentIds.includes(agent.id)}
                        aria-label={agent.name}
                        onCheckedChange={(checked) =>
                          change(
                            {
                              agentIds: checked
                                ? [...form.agentIds, agent.id]
                                : form.agentIds.filter((id) => id !== agent.id),
                            },
                            "agents",
                          )
                        }
                      />
                      <span>{agent.name}</span>
                    </label>
                  ))}
                </div>
              )}
              {fieldErrors.agents ? (
                <p className="text-sm text-destructive">{fieldErrors.agents}</p>
              ) : (
                <p className="text-xs text-muted-foreground">{t("fieldAgentsHint")}</p>
              )}
            </div>

            <div className="space-y-1.5">
              <Label>{t("fieldDepartment")}</Label>
              <Select value={form.unitId} onValueChange={(value) => change({ unitId: value }, "unit")}>
                <SelectTrigger className="w-full" aria-invalid={!!fieldErrors.unit}>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value={NO_UNIT}>{t("wholeOrganization")}</SelectItem>
                  {(options?.units ?? []).map((unit) => (
                    <SelectItem key={unit.id} value={unit.id}>
                      {`${"  ".repeat(Math.max(0, unit.depth - 1))}${unit.name}`}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              {fieldErrors.unit ? (
                <p className="text-sm text-destructive">{fieldErrors.unit}</p>
              ) : (
                <p className="text-xs text-muted-foreground">{t("fieldDepartmentHint")}</p>
              )}
            </div>

            <div className="grid gap-4 sm:grid-cols-2">
              <div className="space-y-1.5">
                <Label htmlFor="ot-rpm">{t("fieldRpm")}</Label>
                <Input
                  id="ot-rpm"
                  inputMode="numeric"
                  value={form.rpm}
                  aria-invalid={!!fieldErrors.rpm}
                  onChange={(e) => change({ rpm: e.target.value }, "rpm")}
                />
                {fieldErrors.rpm ? (
                  <p className="text-sm text-destructive">{fieldErrors.rpm}</p>
                ) : (
                  limits && (
                    <p className="text-xs text-muted-foreground">
                      {t("limitHint", {
                        value: limits.default_rate_limit_per_minute,
                        max: limits.org_rate_limit_per_minute,
                      })}
                    </p>
                  )
                )}
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="ot-concurrent">{t("fieldConcurrent")}</Label>
                <Input
                  id="ot-concurrent"
                  inputMode="numeric"
                  value={form.concurrent}
                  aria-invalid={!!fieldErrors.concurrent}
                  onChange={(e) => change({ concurrent: e.target.value }, "concurrent")}
                />
                {fieldErrors.concurrent ? (
                  <p className="text-sm text-destructive">{fieldErrors.concurrent}</p>
                ) : (
                  limits && (
                    <p className="text-xs text-muted-foreground">
                      {t("limitHint", {
                        value: limits.default_max_concurrent,
                        max: limits.org_max_concurrent,
                      })}
                    </p>
                  )
                )}
              </div>
            </div>

            <div className="flex items-start justify-between gap-4 rounded-md border border-border p-3">
              <Label htmlFor="ot-active">{t("fieldActive")}</Label>
              <Switch
                id="ot-active"
                checked={form.isActive}
                onCheckedChange={(checked) => change({ isActive: checked })}
              />
            </div>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={handleClose} disabled={saving}>
              {tc("cancel")}
            </Button>
            <Button onClick={handleSave} disabled={saving}>
              {saving && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
              {tc("save")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <AlertDialog open={discardOpen} onOpenChange={setDiscardOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{tc("unsavedChangesTitle")}</AlertDialogTitle>
            <AlertDialogDescription>{tc("unsavedChanges")}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{tc("keepEditing")}</AlertDialogCancel>
            <AlertDialogAction
              className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
              onClick={() => {
                setDiscardOpen(false)
                onOpenChange(false)
              }}
            >
              {tc("discardChanges")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  )
}

function CallDialog({
  target,
  routes,
  onClose,
}: {
  target: { token: OrgToken; secret: string | null } | null
  routes: OrgTokenOptions["routes"]
  onClose: () => void
}) {
  const t = useTranslations("orgTokens")
  const tc = useTranslations("common")
  const example = target ? orgTokenExample(target.secret, target.token.agent_ids[0] ?? "<agent id>") : ""
  return (
    <Dialog open={!!target} onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="sm:max-w-2xl max-h-[85vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle>{target?.secret ? t("secretTitle") : t("callTitle")}</DialogTitle>
          <DialogDescription>{target?.secret ? t("secretDescription") : t("callDescription")}</DialogDescription>
        </DialogHeader>
        {target?.secret && (
          <div className="space-y-1.5">
            <Label>{t("secret")}</Label>
            <div className="flex items-center gap-2">
              <code className="flex-1 break-all rounded-md border border-border bg-muted/40 px-3 py-2 text-xs">
                {target.secret}
              </code>
              <CopyButton text={target.secret} />
            </div>
          </div>
        )}
        {target && (
          <>
            {target.secret && <p className="text-sm text-muted-foreground">{t("callDescription")}</p>}
            <ul className="space-y-0.5 font-mono text-xs text-muted-foreground">
              {routes.map((r) => (
                <li key={`${r.method} ${r.path}`}>
                  {r.method} {r.path}
                </li>
              ))}
            </ul>
            <div className="space-y-1.5">
              <div className="flex items-center justify-between">
                <Label>{t("callExample")}</Label>
                <CopyButton text={example} />
              </div>
              <pre className="overflow-x-auto rounded-md border border-border bg-muted/40 p-3 text-xs">{example}</pre>
            </div>
          </>
        )}
        <DialogFooter>
          <Button onClick={onClose}>{tc("done")}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

interface OrgTokensManagerProps {
  orgId: string
}

/** An organization's tokens: list, create, edit, switch off, rotate, delete. */
export function OrgTokensManager({ orgId }: OrgTokensManagerProps) {
  const t = useTranslations("orgTokens")
  const tc = useTranslations("common")
  const tError = useTranslations("errors")
  const { formatDateTime } = useDateFormatter()

  const [tokens, setTokens] = useState<OrgToken[]>([])
  const [options, setOptions] = useState<OrgTokenOptions | null>(null)
  const [isLoading, setIsLoading] = useState(true)
  const [formOpen, setFormOpen] = useState(false)
  const [editTarget, setEditTarget] = useState<OrgToken | null>(null)
  const [deleteTarget, setDeleteTarget] = useState<OrgToken | null>(null)
  const [rotateTarget, setRotateTarget] = useState<OrgToken | null>(null)
  const [callTarget, setCallTarget] = useState<{ token: OrgToken; secret: string | null } | null>(null)

  const load = useCallback(async () => {
    setIsLoading(true)
    try {
      const [list, opts] = await Promise.all([orgTokenApi.list(orgId), orgTokenApi.options(orgId)])
      setTokens(list)
      setOptions(opts)
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
    } finally {
      setIsLoading(false)
    }
  }, [orgId, tError])

  useEffect(() => {
    load()
  }, [load])

  const handleToggle = async (token: OrgToken) => {
    try {
      await orgTokenApi.update(token.id, { is_active: !token.is_active })
      toast.success(token.is_active ? t("disabled") : t("enabled"))
      load()
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
    }
  }

  const handleRotate = async () => {
    if (!rotateTarget) return
    try {
      const rotated = await orgTokenApi.rotate(rotateTarget.id)
      toast.success(t("rotated"))
      setRotateTarget(null)
      setCallTarget({ token: rotated, secret: rotated.secret })
      load()
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
    }
  }

  const handleDelete = async () => {
    if (!deleteTarget) return
    try {
      await orgTokenApi.delete(deleteTarget.id)
      toast.success(t("deleted"))
      setDeleteTarget(null)
      load()
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
    }
  }

  return (
    <div className="space-y-4">
      <div className="flex items-start justify-between gap-4">
        <div>
          <h2 className="text-base font-semibold">{t("title")}</h2>
          <p className="text-sm text-muted-foreground">{t("subtitle")}</p>
        </div>
        <Button
          size="sm"
          className="gap-1.5 shrink-0"
          onClick={() => {
            setEditTarget(null)
            setFormOpen(true)
          }}
        >
          <Plus className="h-4 w-4" />
          {t("add")}
        </Button>
      </div>

      {isLoading ? (
        <div className="flex items-center justify-center py-16">
          <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" />
        </div>
      ) : tokens.length === 0 ? (
        <div className="rounded-md border border-border bg-muted/30 p-6 text-center text-sm text-muted-foreground">
          {t("empty")}
        </div>
      ) : (
        <div className="rounded-md border border-border overflow-x-auto">
          <table className="w-full min-w-max text-sm">
            <thead>
              <tr className="border-b border-border bg-muted/40">
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colName")}</th>
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colDepartment")}</th>
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colLimits")}</th>
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colStatus")}</th>
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colRequests")}</th>
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colTokensThisMonth")}</th>
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colLastUsed")}</th>
                <th className="px-4 py-2.5 text-right font-medium text-muted-foreground">{tc("actions")}</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border">
              {tokens.map((token) => (
                <tr key={token.id} className="hover:bg-muted/20 transition-colors">
                  <td className="px-4 py-3">
                    <div className="font-medium text-foreground">{token.name ?? t("nameHidden")}</div>
                    <div className="font-mono text-xs text-muted-foreground">{token.key_prefix}…</div>
                  </td>
                  <td className="px-4 py-3 text-muted-foreground">{token.out_of_reach ? t("departmentHidden") : (token.unit_name ?? t("wholeOrganization"))}</td>
                  <td className="px-4 py-3 text-muted-foreground tabular-nums">
                    {t("limitsValue", {
                      rpm: token.effective_rate_limit_per_minute,
                      concurrent: token.effective_max_concurrent,
                    })}
                  </td>
                  <td className="px-4 py-3">
                    <Badge variant={token.is_active ? "default" : "secondary"}>
                      {token.is_active ? tc("active") : tc("inactive")}
                    </Badge>
                  </td>
                  <td className="px-4 py-3 text-muted-foreground tabular-nums">{token.total_requests}</td>
                  <td className="px-4 py-3 text-muted-foreground tabular-nums">{token.tokens_this_month}</td>
                  <td className="px-4 py-3 text-muted-foreground">
                    {token.last_used_at ? formatDateTime(token.last_used_at) : t("never")}
                  </td>
                  <td className="px-4 py-3 text-right">
                    <DropdownMenu>
                      <DropdownMenuTrigger asChild>
                        <Button variant="ghost" size="sm" className="h-7 w-7 p-0" aria-label={tc("actions")}>
                          <MoreHorizontal className="h-4 w-4" />
                        </Button>
                      </DropdownMenuTrigger>
                      <DropdownMenuContent align="end">
                        <DropdownMenuItem
                          onClick={() => {
                            setEditTarget(token)
                            setFormOpen(true)
                          }}
                        >
                          <Pencil className="mr-2 h-4 w-4" />
                          {tc("edit")}
                        </DropdownMenuItem>
                        <DropdownMenuItem onClick={() => setCallTarget({ token, secret: null })}>
                          <BookOpen className="mr-2 h-4 w-4" />
                          {t("howToCall")}
                        </DropdownMenuItem>
                        <DropdownMenuItem onClick={() => handleToggle(token)}>
                          {token.is_active ? <PowerOff className="mr-2 h-4 w-4" /> : <Power className="mr-2 h-4 w-4" />}
                          {token.is_active ? tc("disable") : tc("enable")}
                        </DropdownMenuItem>
                        <DropdownMenuItem onClick={() => setRotateTarget(token)}>
                          <KeyRound className="mr-2 h-4 w-4" />
                          {t("rotate")}
                        </DropdownMenuItem>
                        <DropdownMenuSeparator />
                        <DropdownMenuItem variant="destructive" onClick={() => setDeleteTarget(token)}>
                          <Trash2 className="mr-2 h-4 w-4" />
                          {tc("delete")}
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

      <TokenFormDialog
        open={formOpen}
        onOpenChange={setFormOpen}
        initial={editTarget}
        orgId={orgId}
        options={options}
        onSaved={(created) => {
          setFormOpen(false)
          if (created) setCallTarget({ token: created, secret: created.secret })
          load()
        }}
      />

      <CallDialog target={callTarget} routes={options?.routes ?? []} onClose={() => setCallTarget(null)} />

      <AlertDialog open={!!rotateTarget} onOpenChange={(open) => !open && setRotateTarget(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("rotateTitle")}</AlertDialogTitle>
            <AlertDialogDescription>
              {t("rotateDescription", { name: rotateTarget?.name ?? rotateTarget?.key_prefix ?? "" })}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{tc("cancel")}</AlertDialogCancel>
            <AlertDialogAction onClick={handleRotate}>{t("rotate")}</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      <AlertDialog open={!!deleteTarget} onOpenChange={(open) => !open && setDeleteTarget(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("deleteTitle")}</AlertDialogTitle>
            <AlertDialogDescription>
              {t("deleteDescription", { name: deleteTarget?.name ?? deleteTarget?.key_prefix ?? "" })}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{tc("cancel")}</AlertDialogCancel>
            <AlertDialogAction
              onClick={handleDelete}
              className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
            >
              {tc("delete")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}
