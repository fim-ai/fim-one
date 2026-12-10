"use client"

import { useState, useEffect, useCallback } from "react"
import Link from "next/link"
import { useTranslations } from "next-intl"
import { Loader2, ShieldCheck, ExternalLink, MoreHorizontal, Trash2 } from "lucide-react"
import { useDateFormatter } from "@/hooks/use-date-formatter"
import { toast } from "sonner"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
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
import { apiFetch, ApiError } from "@/lib/api"
import { cn } from "@/lib/utils"

type CredKind = "connector" | "mcp"

interface CredItem {
  id: string
  name: string
  resource_type: string
  resource_id: string
  status: "configured" | "not_configured"
  // False when the user can no longer see the connector or MCP server: the
  // credential is listed only so that it can be deleted.
  available?: boolean
  // True when the row includes an OAuth token the user authorized; deleting
  // the row removes it too.
  oauth?: boolean
  created_at: string | null
  updated_at: string | null
}

interface CredentialsResponse {
  connector_credentials: CredItem[]
  mcp_credentials: CredItem[]
}

interface DeleteTarget {
  kind: CredKind
  item: CredItem
}

export function CredentialsSettings() {
  const t = useTranslations("settings.credentials")
  const tc = useTranslations("common")
  const { formatDate } = useDateFormatter()
  const [data, setData] = useState<CredentialsResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [deleteTarget, setDeleteTarget] = useState<DeleteTarget | null>(null)
  const [deleting, setDeleting] = useState(false)

  const load = useCallback(
    () =>
      apiFetch<CredentialsResponse>("/api/me/credentials")
        .then(setData)
        .catch(() => {
          toast.error(t("loadFailed"))
        }),
    [t],
  )

  useEffect(() => {
    load().finally(() => setLoading(false))
  }, [load])

  const displayName = (kind: CredKind, item: CredItem) => {
    if (item.available === false) {
      return kind === "connector" ? t("unknownConnector") : t("unknownMcpServer")
    }
    return item.name
  }

  const handleDelete = async () => {
    if (!deleteTarget) return
    setDeleting(true)
    try {
      await apiFetch(`/api/me/credentials/${deleteTarget.kind}/${deleteTarget.item.id}`, {
        method: "DELETE",
      })
      toast.success(t("deleteSuccess"))
      setDeleteTarget(null)
      await load()
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : t("deleteFailed"))
    } finally {
      setDeleting(false)
    }
  }

  if (loading) {
    return (
      <div className="flex items-center justify-center py-16">
        <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" />
      </div>
    )
  }

  const section = (kind: CredKind, items: CredItem[] | undefined) => (
    <div className="space-y-3">
      <h3 className="text-sm font-medium text-foreground">
        {kind === "connector" ? t("connectorCredentials") : t("mcpCredentials")}
      </h3>
      {!items || items.length === 0 ? (
        <div className="rounded-md border border-border bg-muted/30 p-6 text-center">
          <ShieldCheck className="mx-auto h-6 w-6 text-muted-foreground/50 mb-2" />
          <p className="text-sm text-muted-foreground">
            {kind === "connector" ? t("noConnectorCredentials") : t("noMcpCredentials")}
          </p>
        </div>
      ) : (
        <div className="rounded-md border border-border overflow-x-auto">
          <table className="w-full min-w-max text-sm">
            <thead>
              <tr className="border-b border-border bg-muted/40">
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">
                  {kind === "connector" ? t("connectorName") : t("mcpName")}
                </th>
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("colStatus")}</th>
                <th className="px-4 py-2.5 text-left font-medium text-muted-foreground">{t("lastUpdated")}</th>
                <th className="px-4 py-2.5 text-right font-medium text-muted-foreground">{tc("actions")}</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border">
              {items.map((cred) => (
                <tr key={cred.id} className="hover:bg-muted/20 transition-colors">
                  <td className="px-4 py-3">
                    <div className={cn("flex items-center gap-2", cred.available === false ? "text-muted-foreground" : "font-medium text-foreground")}>
                      {displayName(kind, cred)}
                      {cred.oauth && (
                        <Badge variant="outline" className="text-xs font-normal">
                          {t("oauthBadge")}
                        </Badge>
                      )}
                    </div>
                    {cred.available === false && (
                      <p className="text-xs text-muted-foreground">{t("unavailableHint")}</p>
                    )}
                  </td>
                  <td className="px-4 py-3">
                    {cred.status === "configured" ? (
                      <Badge variant="outline" className="border-green-500/30 bg-green-50 text-green-700 dark:bg-green-950/20 dark:text-green-400">
                        {t("statusConfigured")}
                      </Badge>
                    ) : (
                      <Badge variant="outline" className="text-muted-foreground">
                        {t("statusNotConfigured")}
                      </Badge>
                    )}
                  </td>
                  <td className="px-4 py-3 text-muted-foreground text-xs">{formatDate(cred.updated_at || cred.created_at, "--")}</td>
                  <td className="px-4 py-3 text-right">
                    <DropdownMenu>
                      <DropdownMenuTrigger asChild>
                        <Button variant="ghost" size="sm" className="h-7 w-7 p-0" aria-label={tc("actions")}>
                          <MoreHorizontal className="h-4 w-4" />
                        </Button>
                      </DropdownMenuTrigger>
                      <DropdownMenuContent align="end">
                        {kind === "connector" && cred.available !== false && (
                          <>
                            <DropdownMenuItem asChild>
                              <Link href={`/connectors/${cred.resource_id}`}>
                                <ExternalLink className="mr-2 h-4 w-4" />
                                {t("manage")}
                              </Link>
                            </DropdownMenuItem>
                            <DropdownMenuSeparator />
                          </>
                        )}
                        <DropdownMenuItem
                          variant="destructive"
                          onClick={() => setDeleteTarget({ kind, item: cred })}
                        >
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
    </div>
  )

  return (
    <div className="space-y-6">
      <div>
        <h2 className="text-base font-semibold">{t("title")}</h2>
        <p className="text-sm text-muted-foreground">{t("description")}</p>
      </div>

      {section("connector", data?.connector_credentials)}
      {section("mcp", data?.mcp_credentials)}

      <AlertDialog
        open={deleteTarget !== null}
        onOpenChange={(open) => {
          if (!open && !deleting) setDeleteTarget(null)
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("deleteConfirmTitle")}</AlertDialogTitle>
            <AlertDialogDescription>
              {deleteTarget
                ? t("deleteConfirmDescription", { name: displayName(deleteTarget.kind, deleteTarget.item) })
                : null}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={deleting}>{tc("cancel")}</AlertDialogCancel>
            <AlertDialogAction
              className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
              onClick={(e) => {
                e.preventDefault()
                void handleDelete()
              }}
              disabled={deleting}
            >
              {deleting && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
              {tc("delete")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}
