"use client"

import { useCallback, useEffect, useState } from "react"
import { useTranslations } from "next-intl"
import {
  Copy,
  Loader2,
  MoreHorizontal,
  Pencil,
  PlugZap,
  Plus,
  Power,
  PowerOff,
  Network,
  RefreshCw,
  ShieldCheck,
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
  identityProviderApi,
  orgApi,
  type IdentityProvider,
  type IdentityProviderInput,
  type IdentityProviderType,
} from "@/lib/api"
import { getErrorMessage } from "@/lib/error-utils"

/** The settings each protocol takes, in the order the form shows them. */
const FIELDS: Record<
  IdentityProviderType,
  {
    main: { key: string; label: string; hint?: string; required: boolean }[]
    mapping: { key: string; label: string }[]
    // Where departments and groups are read from (directory sync, groups claim).
    directory: { key: string; label: string }[]
  }
> = {
  oidc: {
    main: [
      { key: "issuer", label: "fieldIssuer", hint: "fieldIssuerHint", required: true },
      { key: "client_id", label: "fieldClientId", required: true },
      { key: "scopes", label: "fieldScopes", hint: "fieldScopesHint", required: false },
    ],
    mapping: [
      { key: "username_claim", label: "fieldUsernameClaim" },
      { key: "email_claim", label: "fieldEmailClaim" },
      { key: "name_claim", label: "fieldNameClaim" },
    ],
    directory: [
      { key: "groups_claim", label: "fieldGroupsClaim" },
      { key: "groups_prefix", label: "fieldGroupsPrefix" },
      { key: "groups_auto_create", label: "fieldGroupsAutoCreate" },
    ],
  },
  cas: {
    main: [
      { key: "server_url", label: "fieldServerUrl", hint: "fieldServerUrlHint", required: true },
    ],
    mapping: [
      { key: "email_attr", label: "fieldEmailAttr" },
      { key: "name_attr", label: "fieldNameAttr" },
    ],
    directory: [],
  },
  ldap: {
    main: [
      { key: "server_url", label: "fieldLdapUrl", hint: "fieldLdapUrlHint", required: true },
      { key: "bind_dn", label: "fieldBindDn", hint: "fieldBindDnHint", required: true },
      { key: "user_base_dn", label: "fieldUserBaseDn", required: true },
      { key: "user_filter", label: "fieldUserFilter", hint: "fieldUserFilterHint", required: false },
      { key: "active_filter", label: "fieldActiveFilter", hint: "fieldActiveFilterHint", required: false },
      { key: "start_tls", label: "fieldStartTls", hint: "fieldStartTlsHint", required: false },
    ],
    mapping: [
      { key: "subject_attr", label: "fieldSubjectAttr" },
      { key: "username_attr", label: "fieldUsernameAttr" },
      { key: "email_attr", label: "fieldEmailAttr" },
      { key: "name_attr", label: "fieldNameAttr" },
    ],
    directory: [
      { key: "department_base_dn", label: "fieldDepartmentBaseDn" },
      { key: "group_base_dn", label: "fieldGroupBaseDn" },
      { key: "group_filter", label: "fieldGroupFilter" },
      { key: "group_member_attr", label: "fieldGroupMemberAttr" },
      { key: "group_name_attr", label: "fieldGroupNameAttr" },
      { key: "external_id_attr", label: "fieldExternalIdAttr" },
    ],
  },
}

/** The secret each protocol stores, by the label of its field; `null` for none. */
const SECRET_LABEL: Record<IdentityProviderType, string | null> = {
  oidc: "fieldSecret",
  cas: null,
  // The service account's password: required, there is no lookup without it.
  ldap: "fieldBindPassword",
}

/** Protocols whose sign-in sends the browser to the provider and back. */
const USES_CALLBACK: Record<IdentityProviderType, boolean> = { oidc: true, cas: true, ldap: false }

const TYPE_LABEL: Record<IdentityProviderType, "typeOidc" | "typeCas" | "typeLdap"> = {
  oidc: "typeOidc",
  cas: "typeCas",
  ldap: "typeLdap",
}

/**
 * Whether *url* is plain http to a host other than this machine. The server
 * refuses such an OIDC or CAS address because it does not use https (http is
 * accepted for localhost and loopback addresses only), under the same error
 * code as an address it refuses for where it points; this tells the two apart.
 */
export function plainHttpOffThisMachine(url: string): boolean {
  let parsed: URL
  try {
    parsed = new URL(url)
  } catch {
    return false
  }
  if (parsed.protocol !== "http:") return false
  const host = parsed.hostname.toLowerCase().replace(/\.$/, "").replace(/^\[|\]$/g, "")
  if (host === "localhost" || host.endsWith(".localhost")) return false
  if (/^127\.\d+\.\d+\.\d+$/.test(host) || host === "::1") return false
  return true
}

interface FormState {
  name: string
  type: IdentityProviderType
  config: Record<string, string>
  secret: string
  isActive: boolean
  allowSignup: boolean
  emailTrusted: boolean
}

const EMPTY_FORM: FormState = {
  name: "",
  type: "oidc",
  config: {},
  secret: "",
  isActive: true,
  allowSignup: false,
  emailTrusted: false,
}

interface ProviderFormDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  /** The provider being edited; `null` creates one. */
  initial: IdentityProvider | null
  /** The organization a new provider belongs to; `null` for the instance. */
  orgId: string | null
  platformAdmin: boolean
  onSaved: () => void
}

function ProviderFormDialog({
  open,
  onOpenChange,
  initial,
  orgId,
  platformAdmin,
  onSaved,
}: ProviderFormDialogProps) {
  const t = useTranslations("identityProviders")
  const tc = useTranslations("common")
  const tError = useTranslations("errors")

  const [form, setForm] = useState<FormState>(EMPTY_FORM)
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({})
  const [saving, setSaving] = useState(false)
  const [dirty, setDirty] = useState(false)
  const [discardOpen, setDiscardOpen] = useState(false)

  useEffect(() => {
    if (!open) return
    setForm(
      initial
        ? {
            name: initial.name,
            type: initial.provider_type,
            config: { ...initial.config },
            secret: "",
            isActive: initial.is_active,
            allowSignup: initial.allow_signup,
            emailTrusted: initial.email_trusted,
          }
        : EMPTY_FORM,
    )
    setFieldErrors({})
    setDirty(false)
  }, [open, initial])

  const change = (patch: Partial<FormState>) => {
    setForm((prev) => ({ ...prev, ...patch }))
    setDirty(true)
  }

  const clearFieldError = (key: string) =>
    setFieldErrors((prev) => {
      if (!(key in prev)) return prev
      const next = { ...prev }
      delete next[key]
      return next
    })

  const changeConfig = (key: string, value: string) => {
    change({ config: { ...form.config, [key]: value } })
    clearFieldError(key)
  }

  const handleClose = () => {
    if (dirty) setDiscardOpen(true)
    else onOpenChange(false)
  }

  // Matching accounts by email exists for instance-wide providers only.
  const instanceWide = (initial ? initial.org_id : orgId) === null

  const handleSave = async () => {
    const fields = FIELDS[form.type]
    const errors: Record<string, string> = {}
    if (!form.name.trim()) errors.name = t("required")
    for (const field of fields.main) {
      if (field.required && !(form.config[field.key] ?? "").trim()) {
        errors[field.key] = t("required")
      }
    }
    if (form.type === "ldap" && !form.secret && !initial?.has_secret) {
      errors.secret = t("required")
    }
    if (Object.keys(errors).length > 0) {
      setFieldErrors(errors)
      return
    }

    const config: Record<string, string> = {}
    for (const field of [...fields.main, ...fields.mapping, ...fields.directory]) {
      const value = (form.config[field.key] ?? "").trim()
      if (value) config[field.key] = value
    }
    const body: IdentityProviderInput = {
      name: form.name.trim(),
      config,
      is_active: form.isActive,
    }
    if (form.secret) body.secret = form.secret
    if (platformAdmin) {
      body.allow_signup = form.allowSignup
      // An organization's provider has no such switch: the server refuses it.
      if (instanceWide) body.email_trusted = form.emailTrusted
      // Trust is switched on for the configuration this dialog was opened with.
      if (initial) body.config_fingerprint = initial.config_fingerprint
    }

    setSaving(true)
    try {
      if (initial) {
        const saved = await identityProviderApi.update(initial.id, body)
        toast.success(t("updated"))
        if (saved?.source_approved === false) toast.warning(t("sourceUnapprovedHint"))
      } else {
        await identityProviderApi.create({
          ...body,
          org_id: orgId,
          name: form.name.trim(),
          provider_type: form.type,
        })
        toast.success(t("created"))
      }
      setDirty(false)
      onSaved()
    } catch (err) {
      const field = err instanceof ApiError ? err.errorArgs?.field : undefined
      if (
        err instanceof ApiError &&
        typeof field === "string" &&
        (err.errorCode === "identity_provider_url_blocked" ||
          err.errorCode === "identity_provider_config_invalid")
      ) {
        setFieldErrors({
          [field]:
            err.errorCode !== "identity_provider_url_blocked"
              ? t("configInvalid")
              : form.type === "ldap"
                ? t("urlBlockedLdap")
                : plainHttpOffThisMachine(config[field] ?? "")
                  ? t("urlInsecure")
                  : t("urlBlocked"),
        })
      } else if (
        err instanceof ApiError &&
        err.errorCode === "identity_provider_secret_required"
      ) {
        setFieldErrors({ secret: t("secretAgain") })
      } else if (
        err instanceof ApiError &&
        err.errorCode === "identity_provider_config_changed"
      ) {
        // Someone changed the provider since this dialog read it: show it again.
        toast.error(t("configChanged"))
        setDirty(false)
        onSaved()
      } else {
        toast.error(getErrorMessage(err, tError))
      }
    } finally {
      setSaving(false)
    }
  }

  const fields = FIELDS[form.type]

  const textField = (
    key: string,
    label: string,
    value: string,
    onChange: (value: string) => void,
    options: { hint?: string; type?: string; placeholder?: string } = {},
  ) => (
    <div className="space-y-1.5" key={key}>
      <Label htmlFor={`idp-${key}`}>{label}</Label>
      <Input
        id={`idp-${key}`}
        type={options.type ?? "text"}
        value={value}
        placeholder={options.placeholder}
        autoComplete="off"
        aria-invalid={!!fieldErrors[key]}
        onChange={(e) => onChange(e.target.value)}
      />
      {fieldErrors[key] ? (
        <p className="text-sm text-destructive">{fieldErrors[key]}</p>
      ) : options.hint ? (
        <p className="text-xs text-muted-foreground">{options.hint}</p>
      ) : null}
    </div>
  )

  const switchField = (
    id: string,
    label: string,
    hint: string | null,
    checked: boolean,
    onChange: (checked: boolean) => void,
    disabled = false,
  ) => (
    <div className="flex items-start justify-between gap-4">
      <div className="space-y-0.5">
        <Label htmlFor={id}>{label}</Label>
        {hint && <p className="text-xs text-muted-foreground">{hint}</p>}
      </div>
      <Switch id={id} checked={checked} disabled={disabled} onCheckedChange={onChange} />
    </div>
  )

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
            {textField(
              "name",
              t("fieldName"),
              form.name,
              (value) => {
                change({ name: value })
                clearFieldError("name")
              },
              { hint: t("fieldNameHint") },
            )}

            <div className="space-y-1.5">
              <Label htmlFor="idp-type">{t("fieldType")}</Label>
              <Select
                value={form.type}
                disabled={!!initial}
                onValueChange={(value) => {
                  change({ type: value as IdentityProviderType, config: {}, secret: "" })
                  setFieldErrors({})
                }}
              >
                <SelectTrigger id="idp-type" className="w-full">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="oidc">{t("typeOidc")}</SelectItem>
                  <SelectItem value="cas">{t("typeCas")}</SelectItem>
                  <SelectItem value="ldap">{t("typeLdap")}</SelectItem>
                </SelectContent>
              </Select>
            </div>

            {initial && USES_CALLBACK[form.type] && (
              <div className="space-y-1.5">
                <Label>{t("fieldCallback")}</Label>
                <div className="flex items-center gap-2">
                  <code className="flex-1 truncate rounded-md border border-border bg-muted/40 px-3 py-2 text-xs">
                    {initial.callback_url}
                  </code>
                  <CopyButton text={initial.callback_url} title={t("copyCallback")} />
                </div>
              </div>
            )}

            {fields.main.map((field) =>
              textField(
                field.key,
                t(field.label),
                form.config[field.key] ?? "",
                (value) => changeConfig(field.key, value),
                { hint: field.hint ? t(field.hint) : undefined },
              ),
            )}

            {SECRET_LABEL[form.type] &&
              textField(
                "secret",
                t(SECRET_LABEL[form.type] as string),
                form.secret,
                (value) => {
                  change({ secret: value })
                  clearFieldError("secret")
                },
                {
                  type: "password",
                  hint: initial?.has_secret ? t("fieldSecretKeep") : undefined,
                  placeholder: initial?.has_secret ? "••••••••" : undefined,
                },
              )}

            <div className="space-y-3 rounded-md border border-border p-3">
              <div>
                <p className="text-sm font-medium">{t("mapping")}</p>
                <p className="text-xs text-muted-foreground">{t("mappingHint")}</p>
              </div>
              {fields.mapping.map((field) =>
                textField(field.key, t(field.label), form.config[field.key] ?? "", (value) =>
                  changeConfig(field.key, value),
                ),
              )}
            </div>

            {fields.directory.length > 0 && (
              <div className="space-y-3 rounded-md border border-border p-3">
                <div>
                  <p className="text-sm font-medium">{t("directory")}</p>
                  <p className="text-xs text-muted-foreground">
                    {t(form.type === "oidc" ? "directoryHintOidc" : "directoryHintLdap")}
                  </p>
                </div>
                {fields.directory.map((field) =>
                  field.key === "groups_auto_create"
                    ? switchField(
                        "idp-groups-auto-create",
                        t(field.label),
                        t("fieldGroupsAutoCreateHint"),
                        form.config[field.key] === "true",
                        (checked) => changeConfig(field.key, checked ? "true" : ""),
                      )
                    : textField(field.key, t(field.label), form.config[field.key] ?? "", (value) =>
                        changeConfig(field.key, value),
                      ),
                )}
              </div>
            )}

            <div className="space-y-4 rounded-md border border-border p-3">
              {switchField("idp-active", t("fieldActive"), null, form.isActive, (checked) =>
                change({ isActive: checked }),
              )}
              {switchField(
                "idp-signup",
                t("fieldAllowSignup"),
                t("fieldAllowSignupHint"),
                form.allowSignup,
                (checked) => change({ allowSignup: checked }),
                !platformAdmin,
              )}
              {instanceWide &&
                switchField(
                  "idp-trusted",
                  t("fieldEmailTrusted"),
                  t("fieldEmailTrustedHint"),
                  form.emailTrusted,
                  (checked) => change({ emailTrusted: checked }),
                  !platformAdmin,
                )}
              {!instanceWide && (
                <p className="text-xs text-muted-foreground">{t("orgNoEmailMatch")}</p>
              )}
              {!platformAdmin && (
                <p className="text-xs text-muted-foreground">{t("adminOnlySwitch")}</p>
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

      {/* Discard confirmation: a sibling of the dialog, never nested in it */}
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

interface IdentityProvidersManagerProps {
  /**
   * The organization whose providers are managed. Without one the list is
   * every provider of the instance and new ones are instance-wide; that is
   * for platform administrators.
   */
  orgId?: string | null
  /** The organization's slug, to show where its members sign in. */
  orgSlug?: string | null
  platformAdmin: boolean
  /** Whether the caller may sync the organization's departments and groups from its LDAP providers. */
  canDirectorySync?: boolean
}

export function IdentityProvidersManager({
  orgId = null,
  orgSlug = null,
  platformAdmin,
  canDirectorySync = false,
}: IdentityProvidersManagerProps) {
  const t = useTranslations("identityProviders")
  const tOrg = useTranslations("organizations")
  const tc = useTranslations("common")
  const tError = useTranslations("errors")

  const [providers, setProviders] = useState<IdentityProvider[]>([])
  const [isLoading, setIsLoading] = useState(true)
  const [formOpen, setFormOpen] = useState(false)
  const [editTarget, setEditTarget] = useState<IdentityProvider | null>(null)
  const [deleteTarget, setDeleteTarget] = useState<IdentityProvider | null>(null)
  const [approveTarget, setApproveTarget] = useState<IdentityProvider | null>(null)
  const [busyId, setBusyId] = useState<string | null>(null)
  const [syncTarget, setSyncTarget] = useState<IdentityProvider | null>(null)
  const [directoryTarget, setDirectoryTarget] = useState<IdentityProvider | null>(null)
  const [forceTarget, setForceTarget] = useState<{ provider: IdentityProvider; leaving: number; linked: number } | null>(null)

  const load = useCallback(async () => {
    setIsLoading(true)
    try {
      setProviders(await identityProviderApi.list(orgId))
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
    } finally {
      setIsLoading(false)
    }
  }, [orgId, tError])

  useEffect(() => {
    load()
  }, [load])

  const handleToggle = async (provider: IdentityProvider) => {
    try {
      await identityProviderApi.update(provider.id, { is_active: !provider.is_active })
      toast.success(provider.is_active ? t("disabled") : t("enabled"))
      load()
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
    }
  }

  const handleApproveSource = async () => {
    if (!approveTarget) return
    const target = approveTarget
    setApproveTarget(null)
    try {
      await identityProviderApi.update(target.id, {
        approve_source: true,
        config_fingerprint: target.config_fingerprint,
      })
      toast.success(t("sourceApproved"))
    } catch (err) {
      toast.error(
        err instanceof ApiError && err.errorCode === "identity_provider_config_changed"
          ? t("configChanged")
          : getErrorMessage(err, tError),
      )
    }
    load()
  }

  const handleTest = async (provider: IdentityProvider) => {
    setBusyId(provider.id)
    try {
      const result = await identityProviderApi.test(provider.id)
      if (result.ok) {
        toast.success(
          result.issuer
            ? t("testOkOidc", { issuer: result.issuer })
            : typeof result.entries === "number"
              ? t("testOkLdap", { count: result.entries })
              : t("testOk"),
        )
      } else {
        toast.error(t("testFailed", { detail: result.detail || result.error || "" }))
      }
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
    } finally {
      setBusyId(null)
    }
  }

  const handleSync = async () => {
    if (!syncTarget) return
    const target = syncTarget
    setSyncTarget(null)
    setBusyId(target.id)
    try {
      const result = await identityProviderApi.sync(target.id)
      toast.success(
        t("syncDone", {
          checked: result.checked,
          missing: result.missing,
          disabled: result.disabled,
        }),
      )
      load()
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
    } finally {
      setBusyId(null)
    }
  }

  const runDirectorySync = async (target: IdentityProvider, force: boolean) => {
    if (!orgId) return
    setBusyId(target.id)
    try {
      const result = await orgApi.directorySync(orgId, target.id, force)
      toast.success(
        tOrg("directorySyncDone", {
          created: result.created,
          renamed: result.renamed,
          moved: result.moved,
          deactivated: result.deactivated,
          placed: result.placed,
          added: result.added,
          removed: result.removed,
        }),
      )
      if (result.dn_ids > 0) toast.warning(tOrg("directorySyncDnIds", { count: result.dn_ids }))
      if (result.unmoved.length > 0) {
        toast.warning(tOrg("directorySyncUnmoved", { names: result.unmoved.join(", ") }))
      }
    } catch (err) {
      if (err instanceof ApiError && err.errorCode === "directory_sync_mass_removal") {
        const args = (err.errorArgs ?? {}) as { leaving?: number; linked?: number }
        setForceTarget({ provider: target, leaving: Number(args.leaving ?? 0), linked: Number(args.linked ?? 0) })
      } else {
        toast.error(getErrorMessage(err, tError))
      }
    } finally {
      setBusyId(null)
    }
  }

  const handleDirectorySync = async () => {
    if (!directoryTarget) return
    const target = directoryTarget
    setDirectoryTarget(null)
    await runDirectorySync(target, false)
  }

  const handleCopyCallback = async (provider: IdentityProvider) => {
    try {
      await navigator.clipboard.writeText(provider.callback_url)
      toast.success(t("callbackCopied"))
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
    }
  }

  const handleDelete = async () => {
    if (!deleteTarget) return
    try {
      await identityProviderApi.delete(deleteTarget.id)
      toast.success(t("deleted"))
      setDeleteTarget(null)
      load()
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
    }
  }

  const signInAddress =
    orgSlug && typeof window !== "undefined"
      ? `${window.location.origin}/login?org=${encodeURIComponent(orgSlug)}`
      : null

  return (
    <div className="space-y-4">
      <div className="flex items-start justify-between gap-4">
        <div>
          <h2 className="text-base font-semibold">{t("title")}</h2>
          <p className="text-sm text-muted-foreground">
            {orgId ? t("subtitleOrg") : t("subtitleInstance")}
          </p>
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

      {signInAddress && (
        <div className="space-y-1.5">
          <p className="text-xs text-muted-foreground">{t("signInAddress")}</p>
          <div className="flex items-center gap-2">
            <code className="flex-1 truncate rounded-md border border-border bg-muted/40 px-3 py-2 text-xs">
              {signInAddress}
            </code>
            <CopyButton text={signInAddress} />
          </div>
        </div>
      )}

      {isLoading ? (
        <div className="flex items-center justify-center py-16">
          <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" />
        </div>
      ) : providers.length === 0 ? (
        <div className="rounded-md border border-border bg-muted/30 p-6 text-center text-sm text-muted-foreground">
          {t("empty")}
        </div>
      ) : (
        <div className="rounded-md border border-border overflow-x-auto">
          <table className="w-full min-w-max text-sm">
            <thead>
              <tr className="border-b border-border bg-muted/40">
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colName")}</th>
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colType")}</th>
                {!orgId && (
                  <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colOrg")}</th>
                )}
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colStatus")}</th>
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colSignup")}</th>
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colLinked")}</th>
                <th className="px-4 py-2.5 text-right font-medium text-muted-foreground">{tc("actions")}</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border">
              {providers.map((provider) => (
                <tr key={provider.id} className="hover:bg-muted/20 transition-colors">
                  <td className="px-4 py-3 font-medium text-foreground">{provider.name}</td>
                  <td className="px-4 py-3 text-muted-foreground">
                    {t(TYPE_LABEL[provider.provider_type] ?? "typeOidc")}
                  </td>
                  {!orgId && (
                    <td className="px-4 py-3 text-muted-foreground">
                      {provider.org_id ? (provider.org_name ?? provider.org_id) : t("instanceWide")}
                    </td>
                  )}
                  <td className="px-4 py-3">
                    <Badge variant={provider.is_active ? "default" : "secondary"}>
                      {provider.is_active ? tc("active") : tc("inactive")}
                    </Badge>
                    {provider.source_approved === false && (
                      <Badge
                        variant="destructive"
                        className="ml-1.5"
                        title={t("sourceUnapprovedHint")}
                      >
                        {t("sourceUnapproved")}
                      </Badge>
                    )}
                  </td>
                  <td className="px-4 py-3 text-muted-foreground">
                    {provider.allow_signup ? t("yes") : t("no")}
                  </td>
                  <td className="px-4 py-3 text-muted-foreground tabular-nums">{provider.linked_users}</td>
                  <td className="px-4 py-3 text-right">
                    <DropdownMenu>
                      <DropdownMenuTrigger asChild>
                        <Button
                          variant="ghost"
                          size="sm"
                          className="h-7 w-7 p-0"
                          aria-label={tc("actions")}
                        >
                          {busyId === provider.id ? (
                            <Loader2 className="h-4 w-4 animate-spin" />
                          ) : (
                            <MoreHorizontal className="h-4 w-4" />
                          )}
                        </Button>
                      </DropdownMenuTrigger>
                      <DropdownMenuContent align="end">
                        <DropdownMenuItem
                          onClick={() => {
                            setEditTarget(provider)
                            setFormOpen(true)
                          }}
                        >
                          <Pencil className="mr-2 h-4 w-4" />
                          {tc("edit")}
                        </DropdownMenuItem>
                        <DropdownMenuItem onClick={() => handleTest(provider)}>
                          <PlugZap className="mr-2 h-4 w-4" />
                          {t("testConnection")}
                        </DropdownMenuItem>
                        {USES_CALLBACK[provider.provider_type] && (
                          <DropdownMenuItem onClick={() => handleCopyCallback(provider)}>
                            <Copy className="mr-2 h-4 w-4" />
                            {t("copyCallback")}
                          </DropdownMenuItem>
                        )}
                        {provider.provider_type === "ldap" && platformAdmin && (
                          <DropdownMenuItem onClick={() => setSyncTarget(provider)}>
                            <RefreshCw className="mr-2 h-4 w-4" />
                            {t("sync")}
                          </DropdownMenuItem>
                        )}
                        {provider.provider_type === "ldap" && orgId && (canDirectorySync || platformAdmin) && (
                          <DropdownMenuItem onClick={() => setDirectoryTarget(provider)}>
                            <Network className="mr-2 h-4 w-4" />
                            {tOrg("directorySync")}
                          </DropdownMenuItem>
                        )}
                        {platformAdmin && provider.source_approved === false && (
                          <DropdownMenuItem onClick={() => setApproveTarget(provider)}>
                            <ShieldCheck className="mr-2 h-4 w-4" />
                            {t("approveSource")}
                          </DropdownMenuItem>
                        )}
                        <DropdownMenuItem onClick={() => handleToggle(provider)}>
                          {provider.is_active ? (
                            <PowerOff className="mr-2 h-4 w-4" />
                          ) : (
                            <Power className="mr-2 h-4 w-4" />
                          )}
                          {provider.is_active ? tc("disable") : tc("enable")}
                        </DropdownMenuItem>
                        <DropdownMenuSeparator />
                        <DropdownMenuItem variant="destructive" onClick={() => setDeleteTarget(provider)}>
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

      <ProviderFormDialog
        open={formOpen}
        onOpenChange={setFormOpen}
        initial={editTarget}
        orgId={orgId}
        platformAdmin={platformAdmin}
        onSaved={() => {
          setFormOpen(false)
          load()
        }}
      />

      <AlertDialog open={!!syncTarget} onOpenChange={(open) => !open && setSyncTarget(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("syncTitle")}</AlertDialogTitle>
            <AlertDialogDescription>
              {t("syncDescription", { name: syncTarget?.name ?? "" })}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{tc("cancel")}</AlertDialogCancel>
            <AlertDialogAction onClick={handleSync}>{t("syncConfirm")}</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      <AlertDialog open={!!directoryTarget} onOpenChange={(open) => !open && setDirectoryTarget(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{tOrg("directorySyncTitle")}</AlertDialogTitle>
            <AlertDialogDescription>
              {tOrg("directorySyncDescription", { name: directoryTarget?.name ?? "" })}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{tc("cancel")}</AlertDialogCancel>
            <AlertDialogAction onClick={handleDirectorySync}>{tOrg("directorySyncConfirm")}</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      <AlertDialog open={!!forceTarget} onOpenChange={(open) => !open && setForceTarget(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{tOrg("directorySyncMassTitle")}</AlertDialogTitle>
            <AlertDialogDescription>
              {tOrg("directorySyncMassDescription", {
                leaving: forceTarget?.leaving ?? 0,
                linked: forceTarget?.linked ?? 0,
              })}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{tc("cancel")}</AlertDialogCancel>
            <AlertDialogAction
              onClick={() => {
                const target = forceTarget
                setForceTarget(null)
                if (target) void runDirectorySync(target.provider, true)
              }}
            >
              {tOrg("directorySyncMassConfirm")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      <AlertDialog open={!!approveTarget} onOpenChange={(open) => !open && setApproveTarget(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("approveSourceTitle")}</AlertDialogTitle>
            <AlertDialogDescription>
              {t("approveSourceDescription", {
                name: approveTarget?.name ?? "",
                address: approveTarget?.config.issuer ?? approveTarget?.config.server_url ?? "",
                count: approveTarget?.linked_users ?? 0,
              })}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{tc("cancel")}</AlertDialogCancel>
            <AlertDialogAction onClick={handleApproveSource}>{t("approveSource")}</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      <AlertDialog open={!!deleteTarget} onOpenChange={(open) => !open && setDeleteTarget(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("deleteTitle")}</AlertDialogTitle>
            <AlertDialogDescription>
              {t("deleteDescription", {
                name: deleteTarget?.name ?? "",
                count: deleteTarget?.linked_users ?? 0,
              })}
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
