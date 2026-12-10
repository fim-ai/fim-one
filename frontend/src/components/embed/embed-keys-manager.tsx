"use client"

import { useCallback, useEffect, useState } from "react"
import { useTranslations } from "next-intl"
import { Code, Loader2, MoreHorizontal, Pencil, Plus, Power, PowerOff, Trash2 } from "lucide-react"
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
import { Switch } from "@/components/ui/switch"
import { Textarea } from "@/components/ui/textarea"
import { ApiError, embedKeyApi, type BindableAgent, type EmbedKey } from "@/lib/api"
import { useDateFormatter } from "@/hooks/use-date-formatter"
import { getErrorMessage } from "@/lib/error-utils"

interface FormState {
  name: string
  agentIds: string[]
  origins: string
  isActive: boolean
  allowSignup: boolean
}

const EMPTY: FormState = { name: "", agentIds: [], origins: "", isActive: true, allowSignup: false }

function frontendOrigin(): string {
  return typeof window !== "undefined" ? window.location.origin : ""
}

/** What a host developer copies: the page snippet and the server-side exchange. */
export function embedSnippets(keyId: string, secret: string | null, origin = frontendOrigin()) {
  const html = [
    `<script src="${origin}/embed/fim-embed-v1.js"></script>`,
    "<script>",
    "  FimEmbed.mount({",
    `    baseUrl: "${origin}",`,
    `    key: "${keyId}",`,
    "    // Your backend exchanges the embed key secret for a token (see below).",
    '    getToken: () => fetch("/your-backend/fim-token").then((r) => r.json()).then((r) => r.token),',
    '    businessRef: "CURRENT-RECORD-ID",',
    "  })",
    "</script>",
  ].join("\n")
  const curl = [
    `curl -X POST ${origin}/api/embed/token \\`,
    `  -H "Authorization: Bearer ${secret ?? "<embed key secret>"}" \\`,
    '  -H "Content-Type: application/json" \\',
    `  -d '{"user_id": "<your user id>", "display_name": "<name>"}'`,
  ].join("\n")
  return { html, curl }
}

interface FormDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  initial: EmbedKey | null
  orgId: string | null
  platformAdmin: boolean
  onSaved: (created: (EmbedKey & { secret: string }) | null) => void
}

function KeyFormDialog({ open, onOpenChange, initial, orgId, platformAdmin, onSaved }: FormDialogProps) {
  const t = useTranslations("embedKeys")
  const tc = useTranslations("common")
  const tError = useTranslations("errors")

  const [form, setForm] = useState<FormState>(EMPTY)
  const [agents, setAgents] = useState<BindableAgent[]>([])
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({})
  const [saving, setSaving] = useState(false)
  const [dirty, setDirty] = useState(false)
  const [discardOpen, setDiscardOpen] = useState(false)

  const keyOrg = initial?.org_id ?? orgId

  useEffect(() => {
    if (!open) return
    setForm(
      initial
        ? {
            name: initial.name ?? "",
            agentIds: [...initial.agent_ids],
            origins: initial.allowed_origins.join("\n"),
            isActive: initial.is_active,
            allowSignup: initial.allow_signup,
          }
        : EMPTY,
    )
    setFieldErrors({})
    setDirty(false)
    if (keyOrg) {
      embedKeyApi
        .agents(keyOrg)
        .then((bindable) => {
          // A bound agent that is no longer shared stays listed, so it can be unticked.
          const gone = (initial?.agent_ids ?? [])
            .filter((id) => !bindable.some((a) => a.id === id))
            .map((id) => ({ id, name: t("agentUnavailable", { id }), description: null }))
          setAgents([...bindable, ...gone])
        })
        .catch((err) => toast.error(getErrorMessage(err, tError)))
    }
  }, [open, initial, keyOrg, t, tError])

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

  const originList = (text: string) => text.split(/\s+/).map((o) => o.trim()).filter(Boolean).sort().join(" ")
  const reconfigured =
    !!initial &&
    ([...form.agentIds].sort().join(" ") !== [...initial.agent_ids].sort().join(" ") ||
      originList(form.origins) !== [...initial.allowed_origins].sort().join(" "))

  const handleClose = () => {
    if (dirty) setDiscardOpen(true)
    else onOpenChange(false)
  }

  const handleSave = async () => {
    const origins = form.origins.split(/\s+/).map((o) => o.trim()).filter(Boolean)
    const errors: Record<string, string> = {}
    if (!form.name.trim()) errors.name = t("required")
    if (form.agentIds.length === 0) errors.agents = t("agentsRequired")
    if (origins.length === 0) errors.origins = t("originsRequired")
    if (Object.keys(errors).length) {
      setFieldErrors(errors)
      return
    }
    const body = {
      name: form.name.trim(),
      agent_ids: form.agentIds,
      allowed_origins: origins,
      is_active: form.isActive,
      ...(platformAdmin || (initial && !form.allowSignup) ? { allow_signup: form.allowSignup } : {}),
      // Approval is given for the key as this dialog read it.
      ...(platformAdmin && initial && form.allowSignup && !initial.allow_signup
        ? { config_fingerprint: initial.config_fingerprint }
        : {}),
    }
    setSaving(true)
    try {
      if (initial) {
        await embedKeyApi.update(initial.id, body)
        toast.success(t("updated"))
        setDirty(false)
        onSaved(null)
      } else if (keyOrg) {
        const created = await embedKeyApi.create({ ...body, org_id: keyOrg })
        toast.success(t("created"))
        setDirty(false)
        onSaved(created)
      }
    } catch (err) {
      if (err instanceof ApiError && err.errorCode === "embed_key_origin_invalid") {
        setFieldErrors({ origins: getErrorMessage(err, tError) })
      } else if (err instanceof ApiError && err.errorCode === "embed_key_config_changed") {
        toast.error(getErrorMessage(err, tError))
        setDirty(false)
        onSaved(null)
      } else if (err instanceof ApiError && err.errorCode === "embed_key_agents_invalid") {
        setFieldErrors({ agents: getErrorMessage(err, tError) })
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
              <Label htmlFor="ek-name">{t("fieldName")}</Label>
              <Input
                id="ek-name"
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
              <Label htmlFor="ek-origins">{t("fieldOrigins")}</Label>
              <Textarea
                id="ek-origins"
                rows={3}
                value={form.origins}
                placeholder="https://app.example.com"
                aria-invalid={!!fieldErrors.origins}
                onChange={(e) => change({ origins: e.target.value }, "origins")}
              />
              {fieldErrors.origins ? (
                <p className="text-sm text-destructive">{fieldErrors.origins}</p>
              ) : (
                <p className="text-xs text-muted-foreground">{t("fieldOriginsHint")}</p>
              )}
            </div>

            <div className="space-y-4 rounded-md border border-border p-3">
              <div className="flex items-start justify-between gap-4">
                <Label htmlFor="ek-active">{t("fieldActive")}</Label>
                <Switch
                  id="ek-active"
                  checked={form.isActive}
                  onCheckedChange={(checked) => change({ isActive: checked })}
                />
              </div>
              <div className="flex items-start justify-between gap-4">
                <div className="space-y-0.5">
                  <Label htmlFor="ek-signup">{t("fieldAllowSignup")}</Label>
                  <p className="text-xs text-muted-foreground">{t("fieldAllowSignupHint")}</p>
                </div>
                <Switch
                  id="ek-signup"
                  checked={form.allowSignup}
                  // Anyone may switch it off; only a platform administrator on.
                  disabled={!platformAdmin && !form.allowSignup}
                  onCheckedChange={(checked) => change({ allowSignup: checked })}
                />
              </div>
              {!platformAdmin && <p className="text-xs text-muted-foreground">{t("adminOnlySwitch")}</p>}
              {!platformAdmin && initial?.allow_signup && reconfigured && (
                <p role="status" className="text-xs text-destructive">{t("approvalRevoked")}</p>
              )}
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

function SnippetDialog({
  target,
  onClose,
}: {
  target: { key: EmbedKey; secret: string | null } | null
  onClose: () => void
}) {
  const t = useTranslations("embedKeys")
  const tc = useTranslations("common")
  const snippets = target ? embedSnippets(target.key.id, target.secret) : null
  return (
    <Dialog open={!!target} onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="sm:max-w-2xl max-h-[85vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle>{target?.secret ? t("secretTitle") : t("snippetTitle")}</DialogTitle>
          <DialogDescription>{target?.secret ? t("secretDescription") : t("snippetDescription")}</DialogDescription>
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
        {snippets && (
          <>
            <div className="space-y-1.5">
              <div className="flex items-center justify-between">
                <Label>{t("snippetPage")}</Label>
                <CopyButton text={snippets.html} />
              </div>
              <pre className="overflow-x-auto rounded-md border border-border bg-muted/40 p-3 text-xs">{snippets.html}</pre>
            </div>
            <div className="space-y-1.5">
              <div className="flex items-center justify-between">
                <Label>{t("snippetServer")}</Label>
                <CopyButton text={snippets.curl} />
              </div>
              <pre className="overflow-x-auto rounded-md border border-border bg-muted/40 p-3 text-xs">{snippets.curl}</pre>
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

interface EmbedKeysManagerProps {
  /** The organization whose keys are managed; without one, every key (platform administrators, no creation). */
  orgId?: string | null
  platformAdmin: boolean
}

export function EmbedKeysManager({ orgId = null, platformAdmin }: EmbedKeysManagerProps) {
  const t = useTranslations("embedKeys")
  const tc = useTranslations("common")
  const tError = useTranslations("errors")
  const { formatDateTime } = useDateFormatter()

  const [keys, setKeys] = useState<EmbedKey[]>([])
  const [isLoading, setIsLoading] = useState(true)
  const [formOpen, setFormOpen] = useState(false)
  const [editTarget, setEditTarget] = useState<EmbedKey | null>(null)
  const [deleteTarget, setDeleteTarget] = useState<EmbedKey | null>(null)
  const [snippetTarget, setSnippetTarget] = useState<{ key: EmbedKey; secret: string | null } | null>(null)

  const load = useCallback(async () => {
    setIsLoading(true)
    try {
      setKeys(await embedKeyApi.list(orgId))
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
    } finally {
      setIsLoading(false)
    }
  }, [orgId, tError])

  useEffect(() => {
    load()
  }, [load])

  const handleToggle = async (key: EmbedKey) => {
    try {
      await embedKeyApi.update(key.id, { is_active: !key.is_active })
      toast.success(key.is_active ? t("disabled") : t("enabled"))
      load()
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
    }
  }

  const handleDelete = async () => {
    if (!deleteTarget) return
    try {
      await embedKeyApi.delete(deleteTarget.id)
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
          <p className="text-sm text-muted-foreground">{orgId ? t("subtitleOrg") : t("subtitleInstance")}</p>
        </div>
        {orgId && (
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
        )}
      </div>

      {isLoading ? (
        <div className="flex items-center justify-center py-16">
          <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" />
        </div>
      ) : keys.length === 0 ? (
        <div className="rounded-md border border-border bg-muted/30 p-6 text-center text-sm text-muted-foreground">
          {t("empty")}
        </div>
      ) : (
        <div className="rounded-md border border-border overflow-x-auto">
          <table className="w-full min-w-max text-sm">
            <thead>
              <tr className="border-b border-border bg-muted/40">
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colName")}</th>
                {!orgId && <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colOrg")}</th>}
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colOrigins")}</th>
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colStatus")}</th>
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colSignup")}</th>
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colLinked")}</th>
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colLastUsed")}</th>
                <th className="px-4 py-2.5 text-right font-medium text-muted-foreground">{tc("actions")}</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border">
              {keys.map((key) => (
                <tr key={key.id} className="hover:bg-muted/20 transition-colors">
                  <td className="px-4 py-3">
                    <div className="font-medium text-foreground">{key.name ?? t("nameHidden")}</div>
                    <div className="font-mono text-xs text-muted-foreground">{key.key_prefix}…</div>
                  </td>
                  {!orgId && <td className="px-4 py-3 text-muted-foreground">{key.org_name ?? key.org_id}</td>}
                  <td className="px-4 py-3 text-muted-foreground">{key.allowed_origins.join(", ")}</td>
                  <td className="px-4 py-3">
                    <Badge variant={key.is_active ? "default" : "secondary"}>
                      {key.is_active ? tc("active") : tc("inactive")}
                    </Badge>
                  </td>
                  <td className="px-4 py-3 text-muted-foreground">{key.allow_signup ? t("yes") : t("no")}</td>
                  <td className="px-4 py-3 text-muted-foreground tabular-nums">{key.linked_users}</td>
                  <td className="px-4 py-3 text-muted-foreground">
                    {key.last_used_at ? formatDateTime(key.last_used_at) : t("never")}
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
                            setEditTarget(key)
                            setFormOpen(true)
                          }}
                        >
                          <Pencil className="mr-2 h-4 w-4" />
                          {tc("edit")}
                        </DropdownMenuItem>
                        <DropdownMenuItem onClick={() => setSnippetTarget({ key, secret: null })}>
                          <Code className="mr-2 h-4 w-4" />
                          {t("embedCode")}
                        </DropdownMenuItem>
                        <DropdownMenuItem onClick={() => handleToggle(key)}>
                          {key.is_active ? <PowerOff className="mr-2 h-4 w-4" /> : <Power className="mr-2 h-4 w-4" />}
                          {key.is_active ? tc("disable") : tc("enable")}
                        </DropdownMenuItem>
                        <DropdownMenuSeparator />
                        <DropdownMenuItem variant="destructive" onClick={() => setDeleteTarget(key)}>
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

      <KeyFormDialog
        open={formOpen}
        onOpenChange={setFormOpen}
        initial={editTarget}
        orgId={orgId}
        platformAdmin={platformAdmin}
        onSaved={(created) => {
          setFormOpen(false)
          if (created) setSnippetTarget({ key: created, secret: created.secret })
          load()
        }}
      />

      <SnippetDialog target={snippetTarget} onClose={() => setSnippetTarget(null)} />

      <AlertDialog open={!!deleteTarget} onOpenChange={(open) => !open && setDeleteTarget(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("deleteTitle")}</AlertDialogTitle>
            <AlertDialogDescription>
              {t("deleteDescription", { name: deleteTarget?.name ?? "", count: deleteTarget?.linked_users ?? 0 })}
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
