"use client"

import { useState } from "react"
import { useTranslations } from "next-intl"
import { BarChart3 } from "lucide-react"
import { AssetUsageDialog } from "@/components/usage/asset-usage-dialog"
import {
  Building2, Clock, Copy, MoreHorizontal, PackageMinus, Pencil, Trash2, Terminal, Globe, GlobeLock, FlaskConical,
  Loader2, CheckCircle2, XCircle, Key, AlertTriangle, RotateCw, Power, ShoppingBag,
  ListChecks, LogIn, RefreshCw, Unplug, ShieldCheck, ShieldAlert, WifiOff,
} from "lucide-react"
import { toast } from "sonner"
import { Button } from "@/components/ui/button"
import { Badge } from "@/components/ui/badge"
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Switch } from "@/components/ui/switch"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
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
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { mcpServerApi, oauth2Api } from "@/lib/api"
import { startOAuthAuthorization } from "@/lib/oauth-authorize"
import { getErrorMessage, translateErrorCode } from "@/lib/error-utils"
import { MARKET_ORG_ID } from "@/lib/constants"
import { canConfigureOwnKeys, mcpServerNotice, stdioBlockedMessageKey } from "@/lib/mcp-server-notice"
import { useAddressPrivateWarning } from "@/hooks/use-address-private-warning"
import type { MCPServerResponse, MCPToolInfo } from "@/types/mcp-server"

interface MCPServerCardProps {
  server: MCPServerResponse
  currentUserId?: string
  onEdit: () => void
  onDelete: () => void
  onToggleActive: (isActive: boolean) => void
  onTest: () => Promise<{ ok: boolean; tool_count?: number; error?: string; error_code?: string }>
  onPublish?: (id: string) => void
  onUnpublish?: (id: string) => void
  onResubmit?: (id: string) => void
  onFork?: (id: string) => void
  onUninstall?: (id: string) => void
  onCredentialsSaved?: (serverId: string, hasCredentials: boolean) => void
  /** Fields of the server that changed from the card (tool switches, OAuth state). */
  onUpdated?: (changes: Partial<MCPServerResponse>) => void
}

export function MCPServerCard({
  server,
  currentUserId,
  onEdit,
  onDelete,
  onToggleActive,
  onTest,
  onPublish,
  onUnpublish,
  onUninstall,
  onResubmit,
  onFork,
  onCredentialsSaved,
  onUpdated,
}: MCPServerCardProps) {
  const t = useTranslations("tools")
  const toa = useTranslations("oauth")
  const tc = useTranslations("common")
  const tError = useTranslations("errors")
  const to = useTranslations("organizations")

  const endpoint = server.transport === "stdio" ? server.command : server.url
  const isRemoteTransport = server.transport === "sse" || server.transport === "streamable_http"

  const [testing, setTesting] = useState(false)
  const [testResult, setTestResult] = useState<{ ok: boolean; tool_count?: number; error?: string } | null>(null)
  const [deleteOpen, setDeleteOpen] = useState(false)
  const [myKeysOpen, setMyKeysOpen] = useState(false)
  const [myKeysEnv, setMyKeysEnv] = useState<Record<string, string>>({})
  const [myKeysEnvErrors, setMyKeysEnvErrors] = useState<Record<string, string>>({})
  const [myKeysSaving, setMyKeysSaving] = useState(false)
  const [myKeysLoading, setMyKeysLoading] = useState(false)

  const [oauthBusy, setOauthBusy] = useState(false)
  const [revokeOpen, setRevokeOpen] = useState(false)
  const [toolsOpen, setToolsOpen] = useState(false)
  const [toolsLoading, setToolsLoading] = useState(false)
  const [toolsSaving, setToolsSaving] = useState(false)
  const [tools, setTools] = useState<MCPToolInfo[]>([])
  const [toolsOff, setToolsOff] = useState<Set<string>>(new Set())
  const [toolsOffAtOpen, setToolsOffAtOpen] = useState<Set<string>>(new Set())
  const [toolsDiscardOpen, setToolsDiscardOpen] = useState(false)
  const toolsDirty =
    toolsOff.size !== toolsOffAtOpen.size || [...toolsOff].some((name) => !toolsOffAtOpen.has(name))

  const isOwner = !currentUserId || server.user_id === currentUserId
  const offCount = isOwner ? (server.disabled_tools?.length ?? 0) : 0
  const offNote = offCount > 0 ? <> · {t("toolsOffCount", { count: offCount })}</> : null
  const isOAuth = server.auth_type === "oauth2"
  const authorized = !!server.my_oauth_authorized
  const connectFailures = isOwner ? server.connect_failures ?? 0 : 0
  const tu = useTranslations("assetUsage")
  const [usageOpen, setUsageOpen] = useState(false)
  // true for any org-visibility state (pending_review, approved, rejected — visibility already set to "org")
  const isOrgResource = server.visibility === "org" || server.visibility === "global"
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const source = (server as any).source as string | undefined
  const isFromMarket = source === "market"
  const isFromOrg = source === "org"
  const isSubscribed = isFromMarket || isFromOrg
  // What the card says about using the server: keys to configure, or that
  // its address holds a credential and only the owner can connect.
  const notice = mcpServerNotice(server, isOwner)
  const stdioBlockedKey = stdioBlockedMessageKey(server)
  const addressWarning = useAddressPrivateWarning()
  // Keys of one's own do not open a server only its owner can connect to.
  // An OAuth server is opened with each user's own token, not with keys.
  const canConfigureKeys = canConfigureOwnKeys(server, isOwner) && !isOAuth
  // A personal credential must supply what the transport reads: stdio servers
  // read environment variables, SSE / HTTP servers read request headers.
  const usesHeaders = server.transport !== "stdio"

  const handleTest = async () => {
    setTesting(true)
    setTestResult(null)
    try {
      const result = await onTest()
      const known = result.error_code ? translateErrorCode(result.error_code, tError) : null
      setTestResult(known ? { ...result, error: known } : result)
    } catch (err) {
      // A refusal (403 stdio_mcp_owner_not_admin, …) arrives as an ApiError,
      // not as `{ ok: false }`: show it on the same result line.
      setTestResult({ ok: false, error: getErrorMessage(err, tError) })
    } finally {
      setTesting(false)
    }
  }

  const handleAuthorize = async () => {
    setOauthBusy(true)
    try {
      toast.info(toa("redirecting"))
      await startOAuthAuthorization("mcp_server", server.id)
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
      setOauthBusy(false)
    }
  }

  const handleRefreshToken = async () => {
    setOauthBusy(true)
    try {
      await oauth2Api.refresh("mcp_server", server.id)
      toast.success(toa("refreshed"))
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
    } finally {
      setOauthBusy(false)
    }
  }

  const handleRevoke = async () => {
    setRevokeOpen(false)
    setOauthBusy(true)
    try {
      const result = await oauth2Api.revoke("mcp_server", server.id)
      toast.success(result.provider_revoked ? toa("revoked") : toa("revokedLocally"))
      onUpdated?.({ my_oauth_authorized: false })
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
    } finally {
      setOauthBusy(false)
    }
  }

  const handleOpenTools = async () => {
    setToolsOpen(true)
    setToolsLoading(true)
    setTools([])
    try {
      const listed = await mcpServerApi.listTools(server.id)
      setTools(listed)
      const off = new Set(listed.filter((tool) => !tool.enabled).map((tool) => tool.name))
      setToolsOff(off)
      setToolsOffAtOpen(new Set(off))
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
      setToolsOpen(false)
    } finally {
      setToolsLoading(false)
    }
  }

  const handleSaveTools = async () => {
    setToolsSaving(true)
    try {
      // Names the server no longer lists are kept: they may come back.
      const listedNames = new Set(tools.map((tool) => tool.name))
      const kept = (server.disabled_tools ?? []).filter((name) => !listedNames.has(name))
      const disabled = [...kept, ...toolsOff]
      const updated = await mcpServerApi.update(server.id, { disabled_tools: disabled })
      onUpdated?.({ disabled_tools: updated.disabled_tools ?? disabled })
      toast.success(t("toolsSaved"))
      setToolsOpen(false)
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
    } finally {
      setToolsSaving(false)
    }
  }

  const oauthMenuItems = isOAuth ? (
    <>
      <DropdownMenuItem onClick={handleAuthorize} disabled={oauthBusy}>
        <LogIn className="mr-2 h-4 w-4" />
        {authorized ? toa("reauthorize") : toa("authorize")}
      </DropdownMenuItem>
      {authorized && (
        <DropdownMenuItem onClick={handleRefreshToken} disabled={oauthBusy}>
          <RefreshCw className="mr-2 h-4 w-4" />
          {toa("refresh")}
        </DropdownMenuItem>
      )}
      {authorized && (
        <DropdownMenuItem onClick={() => setRevokeOpen(true)} disabled={oauthBusy}>
          <Unplug className="mr-2 h-4 w-4" />
          {toa("revoke")}
        </DropdownMenuItem>
      )}
    </>
  ) : null

  const handleOpenMyKeys = async () => {
    setMyKeysEnv({})
    setMyKeysEnvErrors({})
    setMyKeysLoading(true)
    setMyKeysOpen(true)
    try {
      const status = await mcpServerApi.getMyCredentials(server.id)
      const saved = usesHeaders ? status.headers : status.env
      const keyNames = usesHeaders ? status.header_keys : status.env_keys
      const serverValues = usesHeaders ? server.headers : server.env
      if (status.has_credentials && saved && Object.keys(saved).length > 0) {
        // Show actual saved values so user can see / edit them
        setMyKeysEnv(saved)
      } else if (keyNames && keyNames.length > 0) {
        // First time: pre-fill key names from the server's template, values empty
        const template: Record<string, string> = {}
        for (const k of keyNames) {
          template[k] = ""
        }
        setMyKeysEnv(template)
      } else if (serverValues) {
        // Fallback: use the server's own key names (owner view)
        const template: Record<string, string> = {}
        for (const k of Object.keys(serverValues)) {
          template[k] = ""
        }
        setMyKeysEnv(template)
      }
    } catch {
      // ignore, just open with empty
    } finally {
      setMyKeysLoading(false)
    }
  }

  const handleAddEnvRow = () => {
    setMyKeysEnv((prev) => ({ ...prev, "": "" }))
  }

  const handleEnvKeyChange = (oldKey: string, newKey: string) => {
    setMyKeysEnv((prev) => {
      const entries = Object.entries(prev)
      const idx = entries.findIndex(([k]) => k === oldKey)
      if (idx === -1) return prev
      entries[idx] = [newKey, entries[idx][1]]
      return Object.fromEntries(entries)
    })
  }

  const handleEnvValueChange = (key: string, value: string) => {
    setMyKeysEnv((prev) => ({ ...prev, [key]: value }))
    if (value.trim()) setMyKeysEnvErrors((prev) => { const next = { ...prev }; delete next[key]; return next })
  }

  const handleRemoveEnvRow = (key: string) => {
    setMyKeysEnv((prev) => {
      const next = { ...prev }
      delete next[key]
      return next
    })
  }

  const handleSaveMyKeys = async () => {
    // Rows without a name are skipped. Rows without a value are skipped too
    // (the form is prefilled with every name the owner uses, and a user may
    // fill only some), unless no row has a value: then there is nothing to
    // save and the empty rows are pointed out.
    const errors: Record<string, string> = {}
    const env: Record<string, string> = {}
    for (const [k, v] of Object.entries(myKeysEnv)) {
      if (!k.trim()) continue
      if (!v.trim()) {
        errors[k] = t("myKeysValueRequired")
      } else {
        env[k.trim()] = v
      }
    }
    if (Object.keys(env).length === 0 && Object.keys(errors).length > 0) {
      setMyKeysEnvErrors(errors)
      return
    }
    setMyKeysEnvErrors({})
    setMyKeysSaving(true)
    try {
      await mcpServerApi.upsertMyCredentials(server.id, usesHeaders ? { headers: env } : { env })
      const hasCredentials = Object.keys(env).length > 0
      toast.success(hasCredentials ? t("myCredentialsSaved") : t("myCredentialsCleared"))
      setMyKeysOpen(false)
      onCredentialsSaved?.(server.id, hasCredentials)
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
    } finally {
      setMyKeysSaving(false)
    }
  }

  return (
    <div className="group flex flex-col rounded-lg border border-border bg-card p-4 transition-colors hover:border-ring/40 hover:bg-accent/10">
      {/* Header: status dot + name + dropdown */}
      <div className="flex items-center gap-2 mb-2">
        {/* Status indicator dot */}
        <Tooltip>
          <TooltipTrigger asChild>
            <span
              className={`shrink-0 inline-block h-2 w-2 rounded-full transition-colors ${
                server.is_active ? "bg-green-500" : "bg-muted-foreground/40"
              }`}
            />
          </TooltipTrigger>
          <TooltipContent side="bottom" sideOffset={5}>
            {server.is_active ? tc("enabled") : tc("disabled")}
          </TooltipContent>
        </Tooltip>

        <h3 className="flex-1 min-w-0 text-sm font-medium truncate text-card-foreground">
          {server.name}
        </h3>

        {/* Dropdown menu */}
        {isOwner ? (
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button
                variant="ghost"
                size="icon-sm"
                className="shrink-0 text-muted-foreground hover:text-foreground opacity-0 group-hover:opacity-100 data-[state=open]:opacity-100 transition-opacity"
              >
                <MoreHorizontal className="h-4 w-4" />
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end">
              <DropdownMenuItem onClick={onEdit}>
                <Pencil className="mr-2 h-4 w-4" />
                {tc("edit")}
              </DropdownMenuItem>
              <DropdownMenuItem onClick={handleTest} disabled={testing}>
                {testing
                  ? <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                  : <FlaskConical className="mr-2 h-4 w-4" />
                }
                {t("testConnection")}
              </DropdownMenuItem>
              <DropdownMenuItem onClick={handleOpenTools}>
                <ListChecks className="mr-2 h-4 w-4" />
                {t("manageTools")}
              </DropdownMenuItem>
              {oauthMenuItems}
              {onFork && (
                <DropdownMenuItem onClick={() => onFork(server.id)}>
                  <Copy className="mr-2 h-4 w-4" />
                  {t("forkMcpServer")}
                </DropdownMenuItem>
              )}
              <DropdownMenuItem onClick={() => setUsageOpen(true)}>
                <BarChart3 className="mr-2 h-4 w-4" />
                {tu("menuItem")}
              </DropdownMenuItem>
              <DropdownMenuItem onClick={() => onToggleActive(!server.is_active)}>
                <Power className="mr-2 h-4 w-4" />
                {server.is_active ? tc("disable") : tc("enable")}
              </DropdownMenuItem>
              <DropdownMenuSeparator />
              {/* Publish / Unpublish */}
              {onPublish && onUnpublish && (
                <DropdownMenuItem
                  onClick={() => isOrgResource ? onUnpublish(server.id) : onPublish(server.id)}
                >
                  {isOrgResource
                    ? <GlobeLock className="mr-2 h-4 w-4" />
                    : <Globe className="mr-2 h-4 w-4" />
                  }
                  {isOrgResource ? tc("unpublish") : t("publishToOrg")}
                </DropdownMenuItem>
              )}
              {/* Resubmit — only when rejected (API enforces this; pending_review would return 400) */}
              {onResubmit && server.publish_status === "rejected" && (
                <DropdownMenuItem onClick={() => onResubmit(server.id)}>
                  <RotateCw className="mr-2 h-4 w-4" />
                  {t("resubmit")}
                </DropdownMenuItem>
              )}
              <DropdownMenuSeparator />
              <DropdownMenuItem variant="destructive" onClick={() => setDeleteOpen(true)}>
                <Trash2 className="mr-2 h-4 w-4" />
                {tc("delete")}
              </DropdownMenuItem>
            </DropdownMenuContent>
          </DropdownMenu>
        ) : (isSubscribed && onUninstall) || (isOrgResource && canConfigureKeys) || isOAuth ? (
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button
                variant="ghost"
                size="icon-sm"
                className="shrink-0 text-muted-foreground hover:text-foreground opacity-0 group-hover:opacity-100 data-[state=open]:opacity-100 transition-opacity"
              >
                <MoreHorizontal className="h-4 w-4" />
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end">
              {oauthMenuItems}
              {(isSubscribed || isOrgResource) && canConfigureKeys && (
                <DropdownMenuItem onClick={handleOpenMyKeys}>
                  <Key className="mr-2 h-4 w-4" />
                  {t("configureMyKeys")}
                </DropdownMenuItem>
              )}
              {isSubscribed && onUninstall && (
                <>
                  {(canConfigureKeys || isOAuth) && <DropdownMenuSeparator />}
                  <DropdownMenuItem variant="destructive" onClick={() => onUninstall(server.id)}>
                    <PackageMinus className="mr-2 h-4 w-4" />
                    {tc("uninstall")}
                  </DropdownMenuItem>
                </>
              )}
            </DropdownMenuContent>
          </DropdownMenu>
        ) : null}
      </div>

      {/* Subscriber badge — Market */}
      {isFromMarket && (
        <div className="flex items-center gap-1.5 mb-2">
          <Badge
            variant="secondary"
            className="text-[10px] px-1.5 py-0 h-5 bg-emerald-500/10 text-emerald-600 dark:text-emerald-400 border-emerald-500/20"
          >
            <ShoppingBag className="h-2.5 w-2.5 mr-0.5" />
            {tc("subscribedMarket")}
          </Badge>
        </div>
      )}
      {/* Subscriber badge — Organization */}
      {isFromOrg && (
        <div className="flex items-center gap-1.5 mb-2">
          <Badge
            variant="secondary"
            className="text-[10px] px-1.5 py-0 h-5 bg-blue-500/10 text-blue-500 dark:text-blue-400 border-blue-500/20"
          >
            <Building2 className="h-2.5 w-2.5 mr-0.5" />
            {tc("subscribedOrg")}
          </Badge>
        </div>
      )}

      {/* Owner visibility badge — Market */}
      {isOwner && isOrgResource && server.org_id === MARKET_ORG_ID && (
        <div className="flex items-center gap-1.5 mb-2">
          <Badge
            variant="secondary"
            className="text-[10px] px-1.5 py-0 h-5 bg-emerald-500/10 text-emerald-600 dark:text-emerald-400 border-emerald-500/20"
          >
            <ShoppingBag className="h-2.5 w-2.5 mr-0.5" />
            {tc("publishedMarket")}
          </Badge>
        </div>
      )}

      {/* Owner visibility badge — Organization */}
      {isOwner && isOrgResource && server.org_id && server.org_id !== MARKET_ORG_ID && (
        <div className="flex items-center gap-1.5 mb-2">
          <Badge
            variant="secondary"
            className="text-[10px] px-1.5 py-0 h-5 bg-blue-500/10 text-blue-500 dark:text-blue-400 border-blue-500/20"
          >
            <Building2 className="h-2.5 w-2.5 mr-0.5" />
            {tc("publishedOrg")}
          </Badge>
        </div>
      )}

      {/* Publish review status badges — only visible to owner */}
      {isOwner && (server.publish_status === "pending_review" || server.publish_status === "rejected") && (
        <div className="flex items-center gap-1.5 mb-2 flex-wrap">
          {server.publish_status === "pending_review" && (
            <Badge
              variant="secondary"
              className="text-[10px] px-1.5 py-0 h-5 bg-amber-500/10 text-amber-600 dark:text-amber-400 border-amber-500/20"
            >
              <Clock className="h-2.5 w-2.5 mr-0.5" />
              {to("publishStatusPending")}
            </Badge>
          )}
          {server.publish_status === "rejected" && (
            <TooltipProvider>
              <Tooltip>
                <TooltipTrigger asChild>
                  <Badge
                    variant="secondary"
                    className="text-[10px] px-1.5 py-0 h-5 bg-red-500/10 text-red-500 dark:text-red-400 border-red-500/20 cursor-default"
                  >
                    <XCircle className="h-2.5 w-2.5 mr-0.5" />
                    {to("publishStatusRejected")}
                  </Badge>
                </TooltipTrigger>
                {server.review_note && (
                  <TooltipContent>
                    <p>{to("rejectedNote", { note: server.review_note })}</p>
                  </TooltipContent>
                )}
              </Tooltip>
            </TooltipProvider>
          )}
        </div>
      )}

      {/* A stdio server that is never started: its owner is not an administrator, or stdio is off */}
      {stdioBlockedKey && (
        <div className="flex items-center gap-1 mb-2">
          <Tooltip>
            <TooltipTrigger asChild>
              <Badge
                variant="outline"
                className="text-[10px] px-1.5 py-0 h-5 bg-amber-500/10 text-amber-600 dark:text-amber-400 border-amber-500/20 cursor-default"
              >
                <AlertTriangle className="h-2.5 w-2.5 mr-0.5" />
                {t("stdioBlockedBadge")}
              </Badge>
            </TooltipTrigger>
            <TooltipContent side="bottom" sideOffset={5} className="max-w-72">
              <p>{t(stdioBlockedKey)}</p>
            </TooltipContent>
          </Tooltip>
        </div>
      )}

      {/* The address carries a credential and fallback is off: owner only */}
      {(notice === "addressPrivateOwner" || notice === "addressPrivateMember") && (
        <div className="flex items-center gap-1 mb-2">
          <Tooltip>
            <TooltipTrigger asChild>
              <Badge
                variant="outline"
                className="text-[10px] px-1.5 py-0 h-5 bg-amber-500/10 text-amber-600 dark:text-amber-400 border-amber-500/20 cursor-default"
              >
                <AlertTriangle className="h-2.5 w-2.5 mr-0.5" />
                {notice === "addressPrivateOwner"
                  ? t("addressPrivateOwnerBadge")
                  : t("addressPrivateMemberBadge")}
              </Badge>
            </TooltipTrigger>
            <TooltipContent side="bottom" sideOffset={5} className="max-w-72">
              <p>
                {notice === "addressPrivateOwner"
                  ? addressWarning(server)
                  : t("addressPrivateMemberReason")}
              </p>
            </TooltipContent>
          </Tooltip>
        </div>
      )}

      {/* OAuth: whether this user has authorized */}
      {isOAuth && (
        <div className="flex items-center gap-1 mb-2">
          <Tooltip>
            <TooltipTrigger asChild>
              <Badge
                variant="outline"
                className={`text-[10px] px-1.5 py-0 h-5 cursor-pointer ${
                  authorized
                    ? "bg-green-500/10 text-green-600 dark:text-green-400 border-green-500/20"
                    : "bg-amber-500/10 text-amber-600 dark:text-amber-400 border-amber-500/20"
                }`}
                onClick={authorized ? undefined : handleAuthorize}
              >
                {authorized
                  ? <ShieldCheck className="h-2.5 w-2.5 mr-0.5" />
                  : <ShieldAlert className="h-2.5 w-2.5 mr-0.5" />}
                {authorized ? toa("badgeAuthorized") : toa("badgeNotAuthorized")}
              </Badge>
            </TooltipTrigger>
            <TooltipContent side="bottom" sideOffset={5} className="max-w-72">
              <p>{authorized ? toa("badgeTooltipAuthorized") : toa("badgeTooltipNotAuthorized")}</p>
            </TooltipContent>
          </Tooltip>
        </div>
      )}

      {/* The owner sees connections that have been failing */}
      {connectFailures > 0 && (
        <div className="flex items-center gap-1 mb-2">
          <Tooltip>
            <TooltipTrigger asChild>
              <Badge
                variant="outline"
                className="text-[10px] px-1.5 py-0 h-5 bg-red-500/10 text-red-500 dark:text-red-400 border-red-500/20 cursor-default"
              >
                <WifiOff className="h-2.5 w-2.5 mr-0.5" />
                {t("connectFailuresBadge", { count: connectFailures })}
              </Badge>
            </TooltipTrigger>
            <TooltipContent side="bottom" sideOffset={5} className="max-w-72">
              <p>{t("connectFailuresTooltip")}</p>
            </TooltipContent>
          </Tooltip>
        </div>
      )}

      {/* Key required warning badge */}
      {notice === "keysRequired" && (
        <div className="flex items-center gap-1 mb-2">
          <Badge
            variant="outline"
            className="text-[10px] px-1.5 py-0 h-5 bg-amber-500/10 text-amber-600 dark:text-amber-400 border-amber-500/20 cursor-pointer"
            onClick={handleOpenMyKeys}
          >
            <AlertTriangle className="h-2.5 w-2.5 mr-0.5" />
            {t("keyRequiredWarning")}
          </Badge>
        </div>
      )}

      {/* Transport badge + Endpoint (endpoint visible to owner only — black box for non-owners) */}
      <div className="flex items-center gap-1.5 mb-1">
        <span className="shrink-0 text-[10px] font-mono uppercase tracking-wide text-muted-foreground/70 border border-border rounded px-1 py-0.5 leading-none">
          {server.transport === "streamable_http" ? "HTTP" : server.transport.toUpperCase()}
        </span>
        {isOwner && endpoint && (
          <Tooltip>
            <TooltipTrigger asChild>
              <p className="text-xs text-muted-foreground truncate">
                {isRemoteTransport ? (
                  <Globe className="inline h-3 w-3 mr-1 -mt-0.5" />
                ) : (
                  <Terminal className="inline h-3 w-3 mr-1 -mt-0.5" />
                )}
                {endpoint}
              </p>
            </TooltipTrigger>
            <TooltipContent side="bottom" sideOffset={5}>
              {endpoint}
            </TooltipContent>
          </Tooltip>
        )}
      </div>

      {/* Tool count / test result */}
      {testResult ? (
        <p className={`text-xs mb-1 flex items-center gap-1 ${testResult.ok ? "text-green-600 dark:text-green-400" : "text-destructive"}`}>
          {testResult.ok
            ? <><CheckCircle2 className="h-3 w-3" />{t("toolsFound", { count: testResult.tool_count ?? 0 })}{offNote}</>
            : <><XCircle className="h-3 w-3" /><span className="truncate" title={testResult.error}>{testResult.error}</span></>
          }
        </p>
      ) : server.tool_count > 0 ? (
        <p className="text-xs text-muted-foreground mb-1">
          {t("toolCount", { count: server.tool_count })}
          {offNote}
        </p>
      ) : null}

      {/* Description */}
      <p className="flex-1 text-xs text-muted-foreground line-clamp-2">
        {server.description || t("noDescription")}
      </p>

      {/* Delete confirmation — sibling, not nested in dropdown */}
      <AlertDialog open={deleteOpen} onOpenChange={setDeleteOpen}>
        <AlertDialogContent className="sm:max-w-sm">
          <AlertDialogHeader>
            <AlertDialogTitle className="flex items-center gap-2">
              <Trash2 className="h-4 w-4" />
              {t("deleteMcpServer")}
            </AlertDialogTitle>
            <AlertDialogDescription>
              {t("deleteMcpServerDescription")}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{tc("cancel")}</AlertDialogCancel>
            <AlertDialogAction
              className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
              onClick={onDelete}
            >
              {tc("delete")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      {/* Configure My Keys dialog — sibling, never nested */}
      <Dialog open={myKeysOpen} onOpenChange={setMyKeysOpen}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <Key className="h-4 w-4" />
              {t("myKeysDialogTitle")}
            </DialogTitle>
            <DialogDescription>
              {t("myKeysDialogDescription")}
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-3 py-2">
            <div className="flex items-center justify-between">
              <Label className="text-sm font-medium">{usesHeaders ? t("myKeysHeaders") : t("myKeysEnvVars")}</Label>
              <Button
                type="button"
                variant="outline"
                size="sm"
                className="h-7 text-xs"
                onClick={handleAddEnvRow}
              >
                {t("myKeysAddRow")}
              </Button>
            </div>
            {myKeysLoading ? (
              <div className="flex items-center justify-center py-6">
                <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" />
              </div>
            ) : (
              <div className="space-y-2 max-h-64 overflow-y-auto">
                {Object.entries(myKeysEnv).map(([key, value], idx) => (
                  <div key={idx} className="space-y-1">
                    <div className="flex items-center gap-2">
                      <Input
                        className="h-8 text-xs font-mono flex-1"
                        placeholder={usesHeaders ? "Header-Name" : "KEY_NAME"}
                        value={key}
                        onChange={(e) => handleEnvKeyChange(key, e.target.value)}
                      />
                      <Input
                        className={`h-8 text-xs font-mono flex-1 ${myKeysEnvErrors[key] ? "border-destructive" : ""}`}
                        placeholder="value"
                        value={value}
                        onChange={(e) => handleEnvValueChange(key, e.target.value)}
                        aria-invalid={!!myKeysEnvErrors[key]}
                      />
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon-sm"
                        className="shrink-0 text-muted-foreground hover:text-destructive"
                        onClick={() => handleRemoveEnvRow(key)}
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </Button>
                    </div>
                    {myKeysEnvErrors[key] && (
                      <p className="text-xs text-destructive pl-1">{myKeysEnvErrors[key]}</p>
                    )}
                  </div>
                ))}
                {Object.keys(myKeysEnv).length === 0 && (
                  <p className="text-xs text-muted-foreground text-center py-4">
                    {usesHeaders ? t("myKeysNoHeaders") : t("myKeysNoEnvVars")}
                  </p>
                )}
              </div>
            )}
          </div>
          <DialogFooter>
            <Button variant="ghost" onClick={() => setMyKeysOpen(false)}>
              {tc("cancel")}
            </Button>
            <Button onClick={handleSaveMyKeys} disabled={myKeysSaving}>
              {myKeysSaving && <Loader2 className="h-4 w-4 animate-spin mr-2" />}
              {t("myKeysSave")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      {/* Revoke OAuth confirmation — sibling */}
      <AlertDialog open={revokeOpen} onOpenChange={setRevokeOpen}>
        <AlertDialogContent className="sm:max-w-sm">
          <AlertDialogHeader>
            <AlertDialogTitle>{toa("revokeTitle")}</AlertDialogTitle>
            <AlertDialogDescription>
              {toa("revokeDescription", { name: server.name })}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{tc("cancel")}</AlertDialogCancel>
            <AlertDialogAction
              className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
              onClick={handleRevoke}
            >
              {toa("revoke")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      {/* Tool switches — sibling */}
      <Dialog
        open={toolsOpen}
        onOpenChange={(open) => {
          if (toolsSaving) return
          if (!open && toolsDirty) {
            setToolsDiscardOpen(true)
            return
          }
          setToolsOpen(open)
        }}
      >
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <ListChecks className="h-4 w-4" />
              {t("toolsDialogTitle")}
            </DialogTitle>
            <DialogDescription>{t("toolsDialogDescription")}</DialogDescription>
          </DialogHeader>
          {toolsLoading ? (
            <div className="flex items-center justify-center py-6">
              <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" />
            </div>
          ) : (
            <div className="max-h-80 space-y-2 overflow-y-auto">
              {tools.map((tool) => {
                const on = !toolsOff.has(tool.name)
                return (
                  <div key={tool.name} className="flex items-start justify-between gap-3 rounded-md border border-border px-3 py-2">
                    <div className="min-w-0">
                      <p className="truncate font-mono text-xs">{tool.name}</p>
                      {tool.description && (
                        <p className="line-clamp-2 text-xs text-muted-foreground">{tool.description}</p>
                      )}
                    </div>
                    <Switch
                      checked={on}
                      aria-label={tool.name}
                      onCheckedChange={(checked) => {
                        setToolsOff((prev) => {
                          const next = new Set(prev)
                          if (checked) next.delete(tool.name)
                          else next.add(tool.name)
                          return next
                        })
                      }}
                    />
                  </div>
                )
              })}
              {tools.length === 0 && (
                <p className="py-4 text-center text-xs text-muted-foreground">{t("toolsNone")}</p>
              )}
            </div>
          )}
          <DialogFooter>
            <Button
              variant="ghost"
              onClick={() => (toolsDirty ? setToolsDiscardOpen(true) : setToolsOpen(false))}
              disabled={toolsSaving}
            >
              {tc("cancel")}
            </Button>
            <Button onClick={handleSaveTools} disabled={toolsLoading || toolsSaving}>
              {toolsSaving && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
              {tc("save")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <AlertDialog open={toolsOpen && toolsDiscardOpen} onOpenChange={setToolsDiscardOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("discardUnsavedTitle")}</AlertDialogTitle>
            <AlertDialogDescription>{t("discardUnsavedDescription")}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{tc("keepEditing")}</AlertDialogCancel>
            <AlertDialogAction
              onClick={() => { setToolsDiscardOpen(false); setToolsOpen(false) }}
              className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
            >
              {t("discardAndClose")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      {isOwner && (
        <AssetUsageDialog
          open={usageOpen}
          onOpenChange={setUsageOpen}
          resourceType="mcp_server"
          resourceId={server.id}
          name={server.name}
        />
      )}
    </div>
  )
}
