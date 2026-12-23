"use client"

import { useState, useEffect, useMemo } from "react"
import { useTranslations } from "next-intl"
import { AlertTriangle, Loader2, Plus, X, ExternalLink, CircleHelp } from "lucide-react"
import { Button } from "@/components/ui/button"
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
import { Input } from "@/components/ui/input"
import { Textarea } from "@/components/ui/textarea"
import { Switch } from "@/components/ui/switch"
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip"
import { mcpServerApi } from "@/lib/api"
import {
  MCP_SERVER_ADDRESS_PRIVATE,
  stdioUnavailableMessageKey,
  type StdioUnavailableReason,
} from "@/lib/mcp-server-notice"
import { useAddressPrivateWarning } from "@/hooks/use-address-private-warning"
import { toast } from "sonner"
import { getErrorMessage } from "@/lib/error-utils"
import {
  EMPTY_OAUTH_FORM,
  OAuthClientFields,
  oauthFormFrom,
  oauthInputFrom,
  type OAuthClientForm,
} from "@/components/oauth/oauth-client-fields"
import type { MCPServerResponse, MCPServerCreate, MCPServerUpdate } from "@/types/mcp-server"

export interface MCPServerInitialValues {
  name?: string
  description?: string
  transport?: "stdio" | "sse" | "streamable_http"
  url?: string
  command?: string
  args?: string
  env?: Record<string, string>
}

interface MCPServerDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  server?: MCPServerResponse | null
  initialValues?: MCPServerInitialValues | null
  onSuccess: (server: MCPServerResponse) => void
  allowStdio?: boolean
  /** Why stdio is not offered, when it is not. */
  stdioReason?: StdioUnavailableReason | null
}

export function MCPServerDialog({
  open,
  onOpenChange,
  server,
  initialValues,
  onSuccess,
  allowStdio = true,
  stdioReason = null,
}: MCPServerDialogProps) {
  const t = useTranslations("tools")
  const to = useTranslations("oauth")
  const tError = useTranslations("errors")
  const addressWarning = useAddressPrivateWarning()
  const tc = useTranslations("common")
  const isEdit = !!server
  const stdioUnavailableKey = stdioUnavailableMessageKey(allowStdio, stdioReason)

  const [name, setName] = useState("")
  const [description, setDescription] = useState("")
  const [transport, setTransport] = useState<"stdio" | "sse" | "streamable_http">("stdio")
  const [command, setCommand] = useState("")
  const [args, setArgs] = useState("")
  const [url, setUrl] = useState("")
  const [workingDir, setWorkingDir] = useState("")
  const [envPairs, setEnvPairs] = useState<Array<{ key: string; value: string }>>([])
  const [headerPairs, setHeaderPairs] = useState<Array<{ key: string; value: string }>>([])
  const [isActive, setIsActive] = useState(false)
  const [allowFallback, setAllowFallback] = useState(false)
  const [useOAuth, setUseOAuth] = useState(false)
  const [oauthForm, setOauthForm] = useState<OAuthClientForm>({ ...EMPTY_OAUTH_FORM })
  const [toolTimeout, setToolTimeout] = useState("")
  const [isSaving, setIsSaving] = useState(false)
  const [showCloseConfirm, setShowCloseConfirm] = useState(false)
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({})

  const clearFieldError = (field: string) => {
    setFieldErrors(prev => {
      if (!prev[field]) return prev
      const next = { ...prev }
      delete next[field]
      return next
    })
  }

  // Detect Smithery-sourced servers and derive the registry URL for guidance
  const smitheryUrl = useMemo(() => {
    // Remote: https://server.smithery.ai/{qualifiedName}/mcp
    const urlMatch = url.match(/^https:\/\/server\.smithery\.ai\/(.+?)\/mcp/)
    if (urlMatch) return `https://smithery.ai/server/${urlMatch[1]}`
    // Local: args = "-y, @smithery/cli@latest, run, qualifiedName"
    if (args.includes("@smithery/cli")) {
      const parts = args.split(",").map((s) => s.trim())
      const runIdx = parts.findIndex((p) => p === "run")
      if (runIdx >= 0 && parts[runIdx + 1]) return `https://smithery.ai/server/${parts[runIdx + 1]}`
    }
    return null
  }, [url, args])

  // Reset form when dialog opens or server changes
  useEffect(() => {
    if (open) {
      setFieldErrors({})
      if (server) {
        setName(server.name)
        setDescription(server.description || "")
        setTransport(!allowStdio && server.transport === "stdio" ? "sse" : server.transport)
        setCommand(server.command || "")
        setArgs(server.args?.join(", ") || "")
        setUrl(server.url || "")
        setEnvPairs(
          server.env
            ? Object.entries(server.env).map(([key, value]) => ({ key, value }))
            : []
        )
        setWorkingDir(server.working_dir || "")
        setHeaderPairs(
          server.headers
            ? Object.entries(server.headers).map(([key, value]) => ({ key, value }))
            : []
        )
        setIsActive(server.is_active)
        setAllowFallback(server.allow_fallback ?? false)
        setUseOAuth(server.auth_type === "oauth2")
        setOauthForm(oauthFormFrom(server.oauth_config))
        setToolTimeout(server.tool_timeout_seconds ? String(server.tool_timeout_seconds) : "")
      } else {
        setName(initialValues?.name ?? "")
        setDescription(initialValues?.description ?? "")
        // A catalog entry that installs locally (stdio) is not offered as
        // stdio to someone who may not configure one; the note under the
        // transport buttons says why.
        const wanted = initialValues?.transport ?? (allowStdio ? "stdio" : "sse")
        setTransport(!allowStdio && wanted === "stdio" ? "sse" : wanted)
        setCommand(initialValues?.command ?? "")
        setArgs(initialValues?.args ?? "")
        setUrl(initialValues?.url ?? "")
        setWorkingDir("")
        setEnvPairs(
          initialValues?.env
            ? Object.entries(initialValues.env).map(([key, value]) => ({ key, value }))
            : []
        )
        setHeaderPairs([])
        setIsActive(true)
        setAllowFallback(false)
        setUseOAuth(false)
        setOauthForm({ ...EMPTY_OAUTH_FORM })
        setToolTimeout("")
      }
    }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, server])

  // isDirty: create mode = any meaningful field has content; edit mode = any field differs from original
  const isDirty = server
    ? name !== server.name ||
      description !== (server.description || "") ||
      transport !== server.transport ||
      command !== (server.command || "") ||
      args !== (server.args?.join(", ") || "") ||
      url !== (server.url || "") ||
      workingDir !== (server.working_dir || "") ||
      isActive !== server.is_active ||
      allowFallback !== (server.allow_fallback ?? false) ||
      JSON.stringify(envPairs) !== JSON.stringify(
        server.env ? Object.entries(server.env).map(([key, value]) => ({ key, value })) : []
      ) ||
      JSON.stringify(headerPairs) !== JSON.stringify(
        server.headers ? Object.entries(server.headers).map(([key, value]) => ({ key, value })) : []
      ) ||
      useOAuth !== (server.auth_type === "oauth2") ||
      JSON.stringify(oauthForm) !== JSON.stringify(oauthFormFrom(server.oauth_config)) ||
      toolTimeout !== (server.tool_timeout_seconds ? String(server.tool_timeout_seconds) : "")
    : name !== (initialValues?.name ?? "") ||
      description !== (initialValues?.description ?? "") ||
      command !== (initialValues?.command ?? "") ||
      args !== (initialValues?.args ?? "") ||
      url !== (initialValues?.url ?? "") ||
      workingDir.trim().length > 0 ||
      JSON.stringify(envPairs) !== JSON.stringify(
        initialValues?.env
          ? Object.entries(initialValues.env).map(([k, v]) => ({ key: k, value: v }))
          : []
      ) ||
      headerPairs.length > 0 ||
      useOAuth ||
      toolTimeout.trim().length > 0

  const handleClose = (open: boolean) => {
    if (!open && isDirty) {
      if (!showCloseConfirm) setShowCloseConfirm(true)
      return  // always block close when dirty
    }
    onOpenChange(open)
  }

  const addEnvPair = () => setEnvPairs((prev) => [...prev, { key: "", value: "" }])

  const removeEnvPair = (index: number) =>
    setEnvPairs((prev) => prev.filter((_, i) => i !== index))

  const updateEnvPair = (index: number, field: "key" | "value", val: string) =>
    setEnvPairs((prev) =>
      prev.map((pair, i) => (i === index ? { ...pair, [field]: val } : pair))
    )

  const addHeaderPair = () => setHeaderPairs((prev) => [...prev, { key: "", value: "" }])

  const removeHeaderPair = (index: number) =>
    setHeaderPairs((prev) => prev.filter((_, i) => i !== index))

  const updateHeaderPair = (index: number, field: "key" | "value", val: string) =>
    setHeaderPairs((prev) =>
      prev.map((pair, i) => (i === index ? { ...pair, [field]: val } : pair))
    )

  const handleSubmit = async () => {
    if (!name.trim()) return

    // Validate transport-specific required fields
    const errors: Record<string, string> = {}
    if (transport === "stdio" && !command.trim()) {
      errors.command = t("commandRequired")
    }
    if ((transport === "sse" || transport === "streamable_http") && !url.trim()) {
      errors.url = t("urlRequired")
    }
    const timeoutValue = toolTimeout.trim() ? Number(toolTimeout.trim()) : null
    if (
      timeoutValue !== null &&
      (!Number.isInteger(timeoutValue) || timeoutValue < 1 || timeoutValue > 3600)
    ) {
      errors.toolTimeout = t("toolTimeoutInvalid")
    }
    if (Object.keys(errors).length > 0) {
      setFieldErrors(prev => ({ ...prev, ...errors }))
      return
    }

    setIsSaving(true)
    try {
      const envObj =
        envPairs.length > 0
          ? Object.fromEntries(
              envPairs
                .filter((p) => p.key.trim())
                .map((p) => [p.key.trim(), p.value])
            )
          : null

      const parsedArgs =
        args.trim()
          ? args.split(",").map((a) => a.trim()).filter(Boolean)
          : null

      const headersObj =
        (transport === "sse" || transport === "streamable_http") && headerPairs.length > 0
          ? Object.fromEntries(
              headerPairs
                .filter((p) => p.key.trim())
                .map((p) => [p.key.trim(), p.value])
            )
          : null

      const oauthOn = useOAuth && transport !== "stdio"
      const authFields = {
        auth_type: oauthOn ? ("oauth2" as const) : ("none" as const),
        oauth_config: oauthOn ? oauthInputFrom(oauthForm) : null,
        tool_timeout_seconds: timeoutValue,
      }

      let saved: MCPServerResponse
      if (isEdit && server) {
        const body: MCPServerUpdate = {
          name: name.trim(),
          description: description.trim() || null,
          transport,
          command: transport === "stdio" ? command.trim() || null : null,
          args: transport === "stdio" ? parsedArgs : null,
          env: transport === "stdio" ? envObj : null,
          working_dir: transport === "stdio" ? workingDir.trim() || null : null,
          url: (transport === "sse" || transport === "streamable_http") ? url.trim() || null : null,
          headers: headersObj,
          is_active: isActive,
          allow_fallback: allowFallback,
          ...authFields,
        }
        const updated = await mcpServerApi.update(server.id, body)
        onSuccess(updated)
        saved = updated
      } else {
        const body: MCPServerCreate = {
          name: name.trim(),
          description: description.trim() || null,
          transport,
          command: transport === "stdio" ? command.trim() || null : null,
          args: transport === "stdio" ? parsedArgs : null,
          env: transport === "stdio" ? envObj : null,
          working_dir: transport === "stdio" ? workingDir.trim() || null : null,
          url: (transport === "sse" || transport === "streamable_http") ? url.trim() || null : null,
          headers: headersObj,
          is_active: isActive,
          allow_fallback: allowFallback,
          ...authFields,
        }
        const created = await mcpServerApi.create(body)
        onSuccess(created)
        saved = created
      }
      toast.success(isEdit ? t("mcpServerUpdated") : t("mcpServerCreated"))
      if (saved.warning === MCP_SERVER_ADDRESS_PRIVATE) {
        // Saved, and shared: say what the save means for everyone else.
        toast.warning(addressWarning(saved), { duration: 15000 })
      }
      onOpenChange(false)
    } catch (err) {
      toast.error(getErrorMessage(err, tError) || t("failedToSaveMcpServer"))
    } finally {
      setIsSaving(false)
    }
  }

  return (
    <>
    <Dialog open={open} onOpenChange={handleClose}>
      <DialogContent
        className="sm:max-w-lg flex flex-col max-h-[85vh]"
        onInteractOutside={(e) => {
          if (isDirty) {
            e.preventDefault()
            if (!showCloseConfirm) setShowCloseConfirm(true)
          }
        }}
      >
        <DialogHeader>
          <DialogTitle>{isEdit ? t("editMcpServer") : t("addMcpServer")}</DialogTitle>
          <DialogDescription>
            {isEdit
              ? t("editMcpServerDescription")
              : t("addMcpServerDescription")}
          </DialogDescription>
        </DialogHeader>

        <div className="flex-1 overflow-y-auto">
        <div className="grid gap-4 py-2">
          {/* Name */}
          <div className="grid gap-1.5">
            <label className="text-sm font-medium">{tc("name")} <span className="text-destructive">*</span></label>
            <Input
              placeholder={t("namePlaceholder")}
              value={name}
              onChange={(e) => setName(e.target.value)}
            />
          </div>

          {/* Description */}
          <div className="grid gap-1.5">
            <label className="text-sm font-medium">{tc("description")}</label>
            <Textarea
              placeholder={t("descriptionPlaceholder")}
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              rows={2}
            />
          </div>

          {/* Transport */}
          <div className="grid gap-1.5">
            <label className="text-sm font-medium">{t("transport")}</label>
            <div className="flex gap-2">
              {allowStdio && (
                <Button
                  type="button"
                  variant={transport === "stdio" ? "default" : "outline"}
                  size="sm"
                  onClick={() => { setTransport("stdio"); setFieldErrors({}) }}
                >
                  STDIO
                </Button>
              )}
              <Button
                type="button"
                variant={transport === "sse" ? "default" : "outline"}
                size="sm"
                onClick={() => { setTransport("sse"); setFieldErrors({}) }}
              >
                SSE
              </Button>
              <Button
                type="button"
                variant={transport === "streamable_http" ? "default" : "outline"}
                size="sm"
                onClick={() => { setTransport("streamable_http"); setFieldErrors({}) }}
              >
                {t("streamableHttp")}
              </Button>
            </div>
            {stdioUnavailableKey && (
              <p className="text-xs text-muted-foreground">{t(stdioUnavailableKey)}</p>
            )}
          </div>

          {/* STDIO fields */}
          {transport === "stdio" && allowStdio && (
            <>
              <div className="grid gap-1.5">
                <label className="text-sm font-medium">{t("command")} <span className="text-destructive">*</span></label>
                <Input
                  placeholder={t("commandPlaceholder")}
                  value={command}
                  onChange={(e) => { setCommand(e.target.value); clearFieldError("command") }}
                  aria-invalid={!!fieldErrors.command}
                />
                {fieldErrors.command && (
                  <p className="text-sm text-destructive">{fieldErrors.command}</p>
                )}
              </div>
              <div className="grid gap-1.5">
                <label className="text-sm font-medium">{t("arguments")}</label>
                <Input
                  placeholder={t("argumentsPlaceholder")}
                  value={args}
                  onChange={(e) => setArgs(e.target.value)}
                />
                <p className="text-xs text-muted-foreground">
                  {t("argumentsHint")}
                </p>
              </div>
              <div className="grid gap-1.5">
                <label className="text-sm font-medium">{t("workingDirectory")} <span className="text-muted-foreground font-normal">({tc("optional")})</span></label>
                <Input
                  placeholder={t("workingDirectoryPlaceholder")}
                  value={workingDir}
                  onChange={(e) => setWorkingDir(e.target.value)}
                />
              </div>
              <div className="grid gap-1.5">
                <div className="flex items-center justify-between">
                  <label className="text-sm font-medium">{t("envVars")}</label>
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    className="h-7 gap-1 text-xs"
                    onClick={addEnvPair}
                  >
                    <Plus className="h-3 w-3" />
                    {tc("add")}
                  </Button>
                </div>
                {envPairs.map((pair, idx) => (
                  <div key={idx} className="flex items-center gap-2">
                    <Input
                      placeholder="KEY"
                      className="flex-1 font-mono text-xs"
                      value={pair.key}
                      onChange={(e) => updateEnvPair(idx, "key", e.target.value)}
                    />
                    <span className="text-muted-foreground text-xs">=</span>
                    <Input
                      placeholder="value"
                      className="flex-1 text-xs"
                      value={pair.value}
                      onChange={(e) => updateEnvPair(idx, "value", e.target.value)}
                    />
                    <Button
                      type="button"
                      variant="ghost"
                      size="icon-xs"
                      onClick={() => removeEnvPair(idx)}
                      className="shrink-0 text-muted-foreground hover:text-destructive"
                    >
                      <X className="h-3.5 w-3.5" />
                    </Button>
                  </div>
                ))}
              </div>
            </>
          )}

          {/* SSE / Streamable HTTP fields */}
          {(transport === "sse" || transport === "streamable_http") && (
            <>
              <div className="grid gap-1.5">
                <label className="text-sm font-medium">{t("serverUrl")} <span className="text-destructive">*</span></label>
                <Input
                  placeholder={transport === "sse" ? "e.g. http://localhost:3001/sse" : "e.g. http://localhost:3001/mcp"}
                  value={url}
                  onChange={(e) => { setUrl(e.target.value); clearFieldError("url") }}
                  aria-invalid={!!fieldErrors.url}
                />
                {fieldErrors.url && (
                  <p className="text-sm text-destructive">{fieldErrors.url}</p>
                )}
              </div>
              <div className="grid gap-1.5">
                <div className="flex items-center justify-between">
                  <label className="text-sm font-medium">{t("httpHeaders")}</label>
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    className="h-7 gap-1 text-xs"
                    onClick={addHeaderPair}
                  >
                    <Plus className="h-3 w-3" />
                    {tc("add")}
                  </Button>
                </div>
                {headerPairs.map((pair, idx) => (
                  <div key={idx} className="flex items-center gap-2">
                    <Input
                      placeholder="Header-Name"
                      className="flex-1 font-mono text-xs"
                      value={pair.key}
                      onChange={(e) => updateHeaderPair(idx, "key", e.target.value)}
                    />
                    <span className="text-muted-foreground text-xs">:</span>
                    <Input
                      placeholder="value"
                      className="flex-1 text-xs"
                      value={pair.value}
                      onChange={(e) => updateHeaderPair(idx, "value", e.target.value)}
                    />
                    <Button
                      type="button"
                      variant="ghost"
                      size="icon-xs"
                      onClick={() => removeHeaderPair(idx)}
                      className="shrink-0 text-muted-foreground hover:text-destructive"
                    >
                      <X className="h-3.5 w-3.5" />
                    </Button>
                  </div>
                ))}
                <p className="text-xs text-muted-foreground">{t("httpHeadersHint")}</p>
              </div>
              <div className="flex items-center justify-between rounded-md border border-border px-3 py-2">
                <div className="space-y-0.5 pr-3">
                  <p className="text-sm font-medium">{to("useOAuth")}</p>
                  <p className="text-xs text-muted-foreground">{to("useOAuthHint")}</p>
                </div>
                <Switch checked={useOAuth} onCheckedChange={setUseOAuth} />
              </div>
              {useOAuth && (
                <OAuthClientFields
                  value={oauthForm}
                  onChange={setOauthForm}
                  stored={server?.oauth_config}
                  discoverable
                />
              )}
            </>
          )}

          {/* Time one tool call may take */}
          <div className="grid gap-1.5">
            <label className="text-sm font-medium" htmlFor="mcp-tool-timeout">
              {t("toolTimeout")} <span className="text-muted-foreground font-normal">({tc("optional")})</span>
            </label>
            <Input
              id="mcp-tool-timeout"
              inputMode="numeric"
              placeholder="120"
              value={toolTimeout}
              onChange={(e) => { setToolTimeout(e.target.value); clearFieldError("toolTimeout") }}
              aria-invalid={!!fieldErrors.toolTimeout}
            />
            {fieldErrors.toolTimeout ? (
              <p className="text-sm text-destructive">{fieldErrors.toolTimeout}</p>
            ) : (
              <p className="text-xs text-muted-foreground">{t("toolTimeoutHint")}</p>
            )}
          </div>

          {/* Smithery docs link */}
          {smitheryUrl && (
            <a
              href={smitheryUrl}
              target="_blank"
              rel="noopener noreferrer"
              className="flex items-center gap-1.5 text-xs text-muted-foreground hover:text-foreground transition-colors"
            >
              <ExternalLink className="h-3.5 w-3.5 shrink-0" />
              {t("viewSmitheryGuide")}
            </a>
          )}

          {/* Active toggle */}
          <div className="flex items-center justify-between rounded-md border border-border px-3 py-2">
            <div>
              <p className="text-sm font-medium">{t("activeToggle")}</p>
              <p className="text-xs text-muted-foreground">
                {t("activeToggleDescription")}
              </p>
            </div>
            <button
              type="button"
              role="switch"
              aria-checked={isActive}
              onClick={() => setIsActive(!isActive)}
              className={`relative inline-flex h-5 w-9 shrink-0 cursor-pointer items-center rounded-full transition-colors ${
                isActive ? "bg-primary" : "bg-muted"
              }`}
            >
              <span
                className={`inline-block h-4 w-4 rounded-full bg-background shadow-sm transition-transform ${
                  isActive ? "translate-x-[18px]" : "translate-x-0.5"
                }`}
              />
            </button>
          </div>

          {/* Allow Fallback — shown on both create and edit */}
          {(
            <div className="flex items-center justify-between rounded-md border border-border px-3 py-2">
              <div className="space-y-0.5">
                <div className="flex items-center gap-1.5">
                  <p className="text-sm font-medium">{t("allowFallback")}</p>
                  <TooltipProvider>
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <CircleHelp className="h-3.5 w-3.5 text-muted-foreground cursor-default" />
                      </TooltipTrigger>
                      <TooltipContent side="top" className="max-w-64">
                        <p>{t("allowFallbackHelp")}</p>
                      </TooltipContent>
                    </Tooltip>
                  </TooltipProvider>
                </div>
              </div>
              <Switch
                checked={allowFallback}
                onCheckedChange={setAllowFallback}
              />
            </div>
          )}

          {/* The saved server is shared, and others cannot use it as it is */}
          {server?.warning === MCP_SERVER_ADDRESS_PRIVATE && !allowFallback && (
            <p
              role="alert"
              className="flex items-start gap-1.5 rounded-md border border-amber-500/20 bg-amber-500/10 px-3 py-2 text-xs text-amber-600 dark:text-amber-400"
            >
              <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
              <span>{addressWarning(server)}</span>
            </p>
          )}
        </div>
        </div>

        <DialogFooter>
          <Button variant="ghost" onClick={() => handleClose(false)} disabled={isSaving}>
            {tc("cancel")}
          </Button>
          <Button onClick={handleSubmit} disabled={!name.trim() || isSaving}>
            {isSaving && <Loader2 className="h-4 w-4 animate-spin mr-1.5" />}
            {isEdit ? t("saveChanges") : t("addServer")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>

    <AlertDialog open={open && showCloseConfirm} onOpenChange={setShowCloseConfirm}>
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>{t("discardUnsavedTitle")}</AlertDialogTitle>
          <AlertDialogDescription>
            {t("discardUnsavedDescription")}
          </AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel>{tc("keepEditing")}</AlertDialogCancel>
          <AlertDialogAction
            onClick={() => { setShowCloseConfirm(false); onOpenChange(false) }}
            className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
          >
            {t("discardAndClose")}
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
    </>
  )
}
