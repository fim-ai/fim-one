"use client"

import { useCallback, useEffect, useState } from "react"
import { useTranslations } from "next-intl"
import { toast } from "sonner"
import {
  Eye,
  Loader2,
  MoreHorizontal,
  Pencil,
  Plus,
  Power,
  PowerOff,
  Send,
  Trash2,
} from "lucide-react"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Badge } from "@/components/ui/badge"
import { Label } from "@/components/ui/label"
import { Switch } from "@/components/ui/switch"
import { Checkbox } from "@/components/ui/checkbox"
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
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import {
  adminApi,
  ApiError,
  type AdminAlertWebhook,
  type AdminAlertWebhookList,
  type AlertCategory,
} from "@/lib/api"
import { getErrorMessage } from "@/lib/error-utils"
import { useDateFormatter } from "@/hooks/use-date-formatter"

interface FormState {
  name: string
  url: string
  secret: string
  clearSecret: boolean
  categories: AlertCategory[]
  isActive: boolean
}

const EMPTY_FORM: FormState = {
  name: "",
  url: "",
  secret: "",
  clearSecret: false,
  categories: [],
  isActive: true,
}

type FieldKey = "name" | "url" | "secret" | "categories"

/** Error codes the backend answers for one field: shown under it. */
const FIELD_ERRORS: Record<string, { field: FieldKey; key: string }> = {
  alert_webhook_url_invalid: { field: "url", key: "errors.urlInvalid" },
  alert_webhook_url_not_allowed: { field: "url", key: "errors.urlNotAllowed" },
  alert_webhook_secret_invalid: { field: "secret", key: "errors.secretInvalid" },
}

const SECRET_MIN_LENGTH = 16

function sameForm(a: FormState, b: FormState): boolean {
  return (
    a.name === b.name &&
    a.url === b.url &&
    a.secret === b.secret &&
    a.clearSecret === b.clearSecret &&
    a.isActive === b.isActive &&
    [...a.categories].sort().join() === [...b.categories].sort().join()
  )
}

export function AdminAlertWebhooks() {
  const t = useTranslations("admin.alertWebhooks")
  const tc = useTranslations("common")
  const tError = useTranslations("errors")
  const { formatDateTimeFull } = useDateFormatter()

  const [data, setData] = useState<AdminAlertWebhookList | null>(null)
  const [isLoading, setIsLoading] = useState(true)
  const [isMutating, setIsMutating] = useState(false)

  const [createOpen, setCreateOpen] = useState(false)
  const [editTarget, setEditTarget] = useState<AdminAlertWebhook | null>(null)
  const [viewTarget, setViewTarget] = useState<AdminAlertWebhook | null>(null)
  const [deleteTarget, setDeleteTarget] = useState<AdminAlertWebhook | null>(null)
  const [dirtyConfirm, setDirtyConfirm] = useState<"create" | "edit" | null>(null)

  const [form, setForm] = useState<FormState>(EMPTY_FORM)
  const [initialForm, setInitialForm] = useState<FormState>(EMPTY_FORM)
  const [fieldErrors, setFieldErrors] = useState<Partial<Record<FieldKey, string>>>({})

  const load = useCallback(async () => {
    try {
      setIsLoading(true)
      setData(await adminApi.listAlertWebhooks())
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
    } finally {
      setIsLoading(false)
    }
  }, [tError])

  useEffect(() => {
    load()
  }, [load])

  const hooks = data?.items ?? []
  const categories = data?.categories ?? []
  const atLimit = data ? hooks.length >= data.max_webhooks : false
  const isDirty = !sameForm(form, initialForm)

  const setField = <K extends keyof FormState>(key: K, value: FormState[K]) => {
    setForm((prev) => ({ ...prev, [key]: value }))
    const field = key as string
    setFieldErrors((prev) => {
      if (!(field in prev)) return prev
      const next = { ...prev }
      delete next[field as FieldKey]
      return next
    })
  }

  const toggleCategory = (key: AlertCategory, on: boolean) => {
    setField(
      "categories",
      on ? [...form.categories.filter((c) => c !== key), key] : form.categories.filter((c) => c !== key),
    )
  }

  const resetForm = () => {
    setForm(EMPTY_FORM)
    setInitialForm(EMPTY_FORM)
    setFieldErrors({})
  }

  const openCreate = () => {
    resetForm()
    setCreateOpen(true)
  }

  const openEdit = (hook: AdminAlertWebhook) => {
    const f: FormState = {
      name: hook.name,
      url: "",
      secret: "",
      clearSecret: false,
      categories: [...hook.categories],
      isActive: hook.is_active,
    }
    setForm(f)
    setInitialForm(f)
    setFieldErrors({})
    setEditTarget(hook)
  }

  const handleCreateClose = (open: boolean) => {
    if (open) return
    if (isDirty) {
      setDirtyConfirm("create")
      return
    }
    setCreateOpen(false)
    resetForm()
  }

  const handleEditClose = (open: boolean) => {
    if (open) return
    if (isDirty) {
      setDirtyConfirm("edit")
      return
    }
    setEditTarget(null)
    resetForm()
  }

  const confirmDiscard = () => {
    if (dirtyConfirm === "create") setCreateOpen(false)
    if (dirtyConfirm === "edit") setEditTarget(null)
    resetForm()
    setDirtyConfirm(null)
  }

  const validate = (creating: boolean): boolean => {
    const errs: Partial<Record<FieldKey, string>> = {}
    if (!form.name.trim()) errs.name = t("errors.nameRequired")
    if (creating && !form.url.trim()) errs.url = t("errors.urlRequired")
    if (form.url.trim() && !form.url.trim().toLowerCase().startsWith("https://")) {
      errs.url = t("errors.urlInvalid")
    }
    if (form.secret && form.secret.length < SECRET_MIN_LENGTH) {
      errs.secret = t("errors.secretInvalid", { min: SECRET_MIN_LENGTH })
    }
    if (form.categories.length === 0) errs.categories = t("errors.categoriesRequired")
    setFieldErrors(errs)
    return Object.keys(errs).length === 0
  }

  /** A field error goes under its field; anything else is a toast. */
  const showError = (err: unknown) => {
    if (err instanceof ApiError && err.errorCode && FIELD_ERRORS[err.errorCode]) {
      const { field, key } = FIELD_ERRORS[err.errorCode]
      setFieldErrors((prev) => ({ ...prev, [field]: t(key, { min: SECRET_MIN_LENGTH }) }))
      return
    }
    toast.error(getErrorMessage(err, tError))
  }

  const handleCreate = async () => {
    if (!validate(true)) return
    setIsMutating(true)
    try {
      await adminApi.createAlertWebhook({
        name: form.name.trim(),
        url: form.url.trim(),
        secret: form.secret || null,
        categories: form.categories,
        is_active: form.isActive,
      })
      toast.success(t("created"))
      setCreateOpen(false)
      resetForm()
      await load()
    } catch (err) {
      showError(err)
    } finally {
      setIsMutating(false)
    }
  }

  const handleEdit = async () => {
    if (!editTarget || !validate(false)) return
    setIsMutating(true)
    try {
      await adminApi.updateAlertWebhook(editTarget.id, {
        name: form.name.trim(),
        ...(form.url.trim() ? { url: form.url.trim() } : {}),
        ...(form.clearSecret ? { clear_secret: true } : form.secret ? { secret: form.secret } : {}),
        categories: form.categories,
        is_active: form.isActive,
      })
      toast.success(t("updated"))
      setEditTarget(null)
      resetForm()
      await load()
    } catch (err) {
      showError(err)
    } finally {
      setIsMutating(false)
    }
  }

  const handleToggle = async (hook: AdminAlertWebhook) => {
    try {
      await adminApi.updateAlertWebhook(hook.id, { is_active: !hook.is_active })
      toast.success(t("updated"))
      await load()
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
    }
  }

  const handleTest = async (hook: AdminAlertWebhook) => {
    try {
      const result = await adminApi.testAlertWebhook(hook.id)
      if (result.ok) toast.success(t("testOk", { status: result.status_code ?? "-" }))
      else toast.error(t("testFailed", { reason: deliveryReason(result.error_code, result.status_code) }))
      await load()
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
    }
  }

  const handleDelete = async () => {
    if (!deleteTarget) return
    setIsMutating(true)
    try {
      await adminApi.deleteAlertWebhook(deleteTarget.id)
      toast.success(t("deleted"))
      setDeleteTarget(null)
      await load()
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
      setDeleteTarget(null)
    } finally {
      setIsMutating(false)
    }
  }

  /** A delivery error code in words; the status is shown when the code carries one. */
  const deliveryReason = (code: string | null, status: number | null): string => {
    if (!code) return "-"
    const key = `deliveryErrors.${code}`
    return t.has(key) ? t(key, { status: status ?? "-" }) : code
  }

  const deliveryBadge = (hook: AdminAlertWebhook) => {
    if (!hook.last_delivery_at) return <span className="text-muted-foreground">{t("never")}</span>
    return (
      <span className="inline-flex items-center gap-1.5">
        <Badge
          variant="outline"
          className={
            hook.last_delivery_ok
              ? "border-green-500/40 text-green-600 dark:text-green-400"
              : "border-red-500/40 text-red-600 dark:text-red-400"
          }
          title={hook.last_delivery_error_code ? deliveryReason(hook.last_delivery_error_code, hook.last_delivery_status_code) : undefined}
        >
          {hook.last_delivery_ok ? t("delivered") : t("failed")}
        </Badge>
        <span className="text-xs text-muted-foreground tabular-nums">
          {formatDateTimeFull(hook.last_delivery_at)}
        </span>
      </span>
    )
  }

  const formFields = (editing: AdminAlertWebhook | null) => (
    <div className="space-y-4 py-2">
      <div className="space-y-1.5">
        <Label htmlFor="alert-webhook-name">
          {t("fields.name")} <span className="text-destructive">*</span>
        </Label>
        <Input
          id="alert-webhook-name"
          value={form.name}
          maxLength={100}
          onChange={(e) => setField("name", e.target.value)}
          aria-invalid={!!fieldErrors.name}
        />
        {fieldErrors.name && <p className="text-sm text-destructive">{fieldErrors.name}</p>}
      </div>

      <div className="space-y-1.5">
        <Label htmlFor="alert-webhook-url">
          {t("fields.url")} {!editing && <span className="text-destructive">*</span>}
        </Label>
        <Input
          id="alert-webhook-url"
          value={form.url}
          maxLength={2000}
          placeholder={t("fields.urlPlaceholder")}
          onChange={(e) => setField("url", e.target.value)}
          aria-invalid={!!fieldErrors.url}
          className="font-mono text-xs"
          autoComplete="off"
        />
        {fieldErrors.url ? (
          <p className="text-sm text-destructive">{fieldErrors.url}</p>
        ) : editing ? (
          <p className="text-xs text-muted-foreground">
            {t("fields.urlKeep", { preview: editing.url_preview })}
          </p>
        ) : null}
      </div>

      <div className="space-y-1.5">
        <Label htmlFor="alert-webhook-secret">{t("fields.secret")}</Label>
        <Input
          id="alert-webhook-secret"
          type="password"
          value={form.secret}
          maxLength={256}
          disabled={form.clearSecret}
          onChange={(e) => setField("secret", e.target.value)}
          aria-invalid={!!fieldErrors.secret}
          autoComplete="new-password"
        />
        {fieldErrors.secret ? (
          <p className="text-sm text-destructive">{fieldErrors.secret}</p>
        ) : (
          <p className="text-xs text-muted-foreground">
            {editing?.has_secret ? `${t("fields.secretKeep")} ` : ""}
            {t("fields.secretHint")}
          </p>
        )}
        {editing?.has_secret && (
          <label className="flex items-center gap-2 text-sm">
            <Checkbox
              checked={form.clearSecret}
              onCheckedChange={(v) => setField("clearSecret", v === true)}
            />
            {t("fields.clearSecret")}
          </label>
        )}
      </div>

      <div className="space-y-2">
        <Label>
          {t("fields.categories")} <span className="text-destructive">*</span>
        </Label>
        <div className="space-y-2">
          {categories.map((c) => (
            <label key={c.key} className="flex items-start gap-2 text-sm">
              <Checkbox
                className="mt-0.5"
                checked={form.categories.includes(c.key)}
                onCheckedChange={(v) => toggleCategory(c.key, v === true)}
              />
              <span>
                <span className="font-medium">{t(`categories.${c.key}`)}</span>
                <span className="block text-xs text-muted-foreground">
                  {t(`categoryHints.${c.key}`)}{" "}
                  {t("window", { hours: Math.round(c.window_seconds / 3600) })}
                </span>
              </span>
            </label>
          ))}
        </div>
        {fieldErrors.categories && (
          <p className="text-sm text-destructive">{fieldErrors.categories}</p>
        )}
      </div>

      <div className="flex items-center justify-between">
        <Label htmlFor="alert-webhook-active">{t("fields.active")}</Label>
        <Switch
          id="alert-webhook-active"
          checked={form.isActive}
          onCheckedChange={(v) => setField("isActive", v)}
        />
      </div>
    </div>
  )

  return (
    <div className="space-y-4">
      <div className="flex items-start justify-between gap-4">
        <div>
          <h3 className="text-sm font-semibold">{t("title")}</h3>
          <p className="text-sm text-muted-foreground">{t("subtitle")}</p>
        </div>
        <Button
          onClick={openCreate}
          className="gap-1.5"
          disabled={atLimit}
          title={atLimit && data ? t("limitReached", { max: data.max_webhooks }) : undefined}
        >
          <Plus className="h-4 w-4" />
          {t("create")}
        </Button>
      </div>

      {isLoading && !data ? (
        <div className="flex items-center justify-center py-16">
          <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" />
        </div>
      ) : hooks.length === 0 ? (
        <div className="rounded-md border border-border bg-muted/30 p-4 text-sm text-muted-foreground">
          {t("empty")}
        </div>
      ) : (
        <div className="rounded-md border border-border overflow-x-auto">
          <table className="w-full min-w-max text-sm">
            <thead>
              <tr className="border-b border-border bg-muted/40">
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("columns.name")}</th>
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("columns.address")}</th>
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("columns.categories")}</th>
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("columns.status")}</th>
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("columns.lastDelivery")}</th>
                <th className="px-4 py-2.5 text-right font-medium text-muted-foreground">{tc("actions")}</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border">
              {hooks.map((hook) => (
                <tr key={hook.id} className="hover:bg-muted/20 transition-colors">
                  <td className="px-4 py-3 text-foreground">{hook.name}</td>
                  <td className="px-4 py-3">
                    <span className="inline-flex items-center gap-1.5">
                      <span className="font-mono text-xs text-muted-foreground">{hook.url_preview}</span>
                      <Badge variant="outline" className="text-[10px]">
                        {hook.has_secret ? t("signed") : t("unsigned")}
                      </Badge>
                    </span>
                  </td>
                  <td className="px-4 py-3 text-muted-foreground">
                    {hook.categories.map((c) => t(`categories.${c}`)).join(", ")}
                  </td>
                  <td className="px-4 py-3">
                    {hook.is_active ? (
                      <Badge variant="outline" className="border-green-500/40 text-green-600 dark:text-green-400">
                        {tc("enabled")}
                      </Badge>
                    ) : (
                      <Badge variant="outline" className="border-red-500/40 text-red-600 dark:text-red-400">
                        {tc("disabled")}
                      </Badge>
                    )}
                  </td>
                  <td className="px-4 py-3">{deliveryBadge(hook)}</td>
                  <td className="px-4 py-3 text-right">
                    <DropdownMenu>
                      <DropdownMenuTrigger asChild>
                        <Button variant="ghost" size="sm" className="h-7 w-7 p-0" aria-label={tc("actions")}>
                          <MoreHorizontal className="h-4 w-4" />
                        </Button>
                      </DropdownMenuTrigger>
                      <DropdownMenuContent align="end">
                        <DropdownMenuItem onClick={() => setViewTarget(hook)}>
                          <Eye className="mr-2 h-4 w-4" />
                          {t("actions.view")}
                        </DropdownMenuItem>
                        <DropdownMenuItem onClick={() => openEdit(hook)}>
                          <Pencil className="mr-2 h-4 w-4" />
                          {t("actions.edit")}
                        </DropdownMenuItem>
                        <DropdownMenuItem onClick={() => handleToggle(hook)}>
                          {hook.is_active ? (
                            <>
                              <PowerOff className="mr-2 h-4 w-4" />
                              {t("actions.disable")}
                            </>
                          ) : (
                            <>
                              <Power className="mr-2 h-4 w-4" />
                              {t("actions.enable")}
                            </>
                          )}
                        </DropdownMenuItem>
                        <DropdownMenuItem onClick={() => handleTest(hook)}>
                          <Send className="mr-2 h-4 w-4" />
                          {t("actions.test")}
                        </DropdownMenuItem>
                        <DropdownMenuSeparator />
                        <DropdownMenuItem variant="destructive" onClick={() => setDeleteTarget(hook)}>
                          <Trash2 className="mr-2 h-4 w-4" />
                          {t("actions.delete")}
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

      {/* Create */}
      <Dialog open={createOpen} onOpenChange={handleCreateClose}>
        <DialogContent className="sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>{t("createTitle")}</DialogTitle>
            <DialogDescription>{t("formDescription")}</DialogDescription>
          </DialogHeader>
          {formFields(null)}
          <DialogFooter>
            <Button variant="outline" onClick={() => handleCreateClose(false)}>
              {tc("cancel")}
            </Button>
            <Button onClick={handleCreate} disabled={isMutating}>
              {isMutating && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
              {tc("create")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Edit */}
      <Dialog open={editTarget !== null} onOpenChange={handleEditClose}>
        <DialogContent className="sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>{t("editTitle")}</DialogTitle>
            <DialogDescription>{t("formDescription")}</DialogDescription>
          </DialogHeader>
          {formFields(editTarget)}
          <DialogFooter>
            <Button variant="outline" onClick={() => handleEditClose(false)}>
              {tc("cancel")}
            </Button>
            <Button onClick={handleEdit} disabled={isMutating}>
              {isMutating && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
              {tc("save")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Unsaved changes (sibling of the dialogs, not nested) */}
      <AlertDialog open={dirtyConfirm !== null} onOpenChange={(open) => { if (!open) setDirtyConfirm(null) }}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{tc("unsavedChangesTitle")}</AlertDialogTitle>
            <AlertDialogDescription>{tc("unsavedChanges")}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{tc("keepEditing")}</AlertDialogCancel>
            <AlertDialogAction onClick={confirmDiscard}>{tc("discardChanges")}</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      {/* Details */}
      <Dialog open={viewTarget !== null} onOpenChange={(open) => { if (!open) setViewTarget(null) }}>
        <DialogContent className="sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>{t("detailsTitle")}</DialogTitle>
            <DialogDescription>{viewTarget?.name}</DialogDescription>
          </DialogHeader>
          {viewTarget && (
            <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-2 text-sm">
              <dt className="text-muted-foreground">{t("columns.address")}</dt>
              <dd className="font-mono text-xs break-all">{viewTarget.url_preview}</dd>
              <dt className="text-muted-foreground">{t("fields.secret")}</dt>
              <dd>{viewTarget.has_secret ? t("signed") : t("unsigned")}</dd>
              <dt className="text-muted-foreground">{t("columns.categories")}</dt>
              <dd>{viewTarget.categories.map((c) => t(`categories.${c}`)).join(", ")}</dd>
              <dt className="text-muted-foreground">{t("columns.status")}</dt>
              <dd>{viewTarget.is_active ? tc("enabled") : tc("disabled")}</dd>
              <dt className="text-muted-foreground">{t("columns.lastDelivery")}</dt>
              <dd>{deliveryBadge(viewTarget)}</dd>
              {viewTarget.last_delivery_error_code && (
                <>
                  <dt className="text-muted-foreground">{t("lastError")}</dt>
                  <dd className="text-destructive">
                    {deliveryReason(viewTarget.last_delivery_error_code, viewTarget.last_delivery_status_code)}
                  </dd>
                </>
              )}
              {viewTarget.created_at && (
                <>
                  <dt className="text-muted-foreground">{t("createdAt")}</dt>
                  <dd className="tabular-nums">{formatDateTimeFull(viewTarget.created_at)}</dd>
                </>
              )}
              {viewTarget.updated_at && (
                <>
                  <dt className="text-muted-foreground">{t("updatedAt")}</dt>
                  <dd className="tabular-nums">{formatDateTimeFull(viewTarget.updated_at)}</dd>
                </>
              )}
            </dl>
          )}
        </DialogContent>
      </Dialog>

      {/* Delete */}
      <AlertDialog open={deleteTarget !== null} onOpenChange={(open) => { if (!open) setDeleteTarget(null) }}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("deleteTitle")}</AlertDialogTitle>
            <AlertDialogDescription>{t("deleteDescription", { name: deleteTarget?.name ?? "" })}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{tc("cancel")}</AlertDialogCancel>
            <AlertDialogAction
              onClick={(e) => {
                e.preventDefault()
                handleDelete()
              }}
              disabled={isMutating}
              className="bg-destructive text-white hover:bg-destructive/90"
            >
              {isMutating && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
              {t("actions.delete")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}
