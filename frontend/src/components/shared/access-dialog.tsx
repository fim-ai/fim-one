"use client"

import { useCallback, useEffect, useState } from "react"
import Link from "next/link"
import { usePathname, useRouter, useSearchParams } from "next/navigation"
import { useTranslations } from "next-intl"
import { Loader2 } from "lucide-react"
import { toast } from "sonner"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { CopyButton } from "@/components/ui/copy-button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Label } from "@/components/ui/label"
import { Switch } from "@/components/ui/switch"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { embedSnippets } from "@/components/embed/embed-keys-manager"
import { publishingApi, type PublishableKind, type PublishingSettings } from "@/lib/api"
import { getErrorMessage } from "@/lib/error-utils"

/** The query parameter that opens the dialog and names its tab. */
export const ACCESS_PARAM = "access"

type AccessTab = "api" | "mcp" | "embed"

function origin(): string {
  return typeof window !== "undefined" ? window.location.origin : ""
}

/** The curl calls of the published API for one agent or workflow. */
export function apiSnippets(kind: PublishableKind, id: string, base = origin()) {
  const path = `${base}/api/v1/${kind}/${id}/invoke`
  const body = kind === "agents" ? `'{"input": "Hello"}'` : `'{"inputs": {}}'`
  const call = (suffix: string) =>
    [
      `curl -X POST ${path}${suffix} \\`,
      '  -H "Authorization: Bearer $FIM_API_KEY" \\',
      '  -H "Content-Type: application/json" \\',
      `  -d ${body}`,
    ].join("\n")
  return {
    sync: call(""),
    stream: call("/stream").replace("curl -X POST", "curl -N -X POST"),
    async: call("/async"),
    status: [
      `curl ${base}/api/v1/runs/<run_id> \\`,
      '  -H "Authorization: Bearer $FIM_API_KEY"',
    ].join("\n"),
  }
}

/** The configuration an MCP client needs for this instance's endpoint. */
export function mcpConfig(base = origin()) {
  return JSON.stringify(
    {
      mcpServers: {
        "fim-one": {
          type: "http",
          url: `${base}/api/mcp`,
          headers: { Authorization: "Bearer <API key>" },
        },
      },
    },
    null,
    2,
  )
}

function Snippet({ label, text }: { label: string; text: string }) {
  return (
    <div className="space-y-1.5">
      <div className="flex items-center justify-between">
        <Label>{label}</Label>
        <CopyButton text={text} />
      </div>
      <pre className="overflow-x-auto rounded-md border border-border bg-muted/40 p-3 text-xs">{text}</pre>
    </div>
  )
}

interface AccessDialogProps {
  kind: PublishableKind
  id: string
  name: string
}

/**
 * How other systems reach an agent or workflow: the published API, the MCP
 * endpoint and (agents) the embedded chat. Open while ``?access=<tab>`` is
 * in the URL; the tab is that parameter.
 */
export function AccessDialog({ kind, id, name }: AccessDialogProps) {
  const t = useTranslations("publishing")
  const tError = useTranslations("errors")
  const router = useRouter()
  const pathname = usePathname()
  const searchParams = useSearchParams()
  const param = searchParams.get(ACCESS_PARAM)
  const open = param !== null
  const tabs: AccessTab[] = kind === "agents" ? ["api", "mcp", "embed"] : ["api", "mcp"]
  const tab: AccessTab = tabs.includes(param as AccessTab) ? (param as AccessTab) : "api"

  const [settings, setSettings] = useState<PublishingSettings | null>(null)
  const [saving, setSaving] = useState(false)

  const replaceParam = useCallback(
    (value: string | null) => {
      const next = new URLSearchParams(searchParams.toString())
      if (value === null) next.delete(ACCESS_PARAM)
      else next.set(ACCESS_PARAM, value)
      const qs = next.toString()
      router.replace(qs ? `${pathname}?${qs}` : pathname, { scroll: false })
    },
    [pathname, router, searchParams],
  )

  useEffect(() => {
    if (!open) return
    let cancelled = false
    publishingApi
      .get(kind, id)
      .then((data) => {
        if (!cancelled) setSettings(data)
      })
      .catch((err: unknown) => {
        if (!cancelled) toast.error(getErrorMessage(err, tError))
      })
    return () => {
      cancelled = true
    }
  }, [open, kind, id, tError])

  const toggleMcp = async (enabled: boolean) => {
    setSaving(true)
    try {
      const saved = await publishingApi.setMcp(kind, id, enabled)
      setSettings((prev) => (prev ? { ...prev, mcp_enabled: saved.mcp_enabled } : prev))
      toast.success(saved.mcp_enabled ? t("mcpEnabledToast") : t("mcpDisabledToast"))
    } catch (err: unknown) {
      toast.error(getErrorMessage(err, tError))
    } finally {
      setSaving(false)
    }
  }

  const snippets = apiSnippets(kind, id)
  const kindLabel = kind === "agents" ? t("kindAgent") : t("kindWorkflow")

  return (
    <Dialog open={open} onOpenChange={(next) => { if (!next) replaceParam(null) }}>
      <DialogContent className="sm:max-w-2xl max-h-[85vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle>{t("dialogTitle")}</DialogTitle>
          <DialogDescription>{t("dialogDescription", { name })}</DialogDescription>
        </DialogHeader>
        <Tabs value={tab} onValueChange={(value) => replaceParam(value)}>
          <TabsList>
            <TabsTrigger value="api">{t("tabApi")}</TabsTrigger>
            <TabsTrigger value="mcp">{t("tabMcp")}</TabsTrigger>
            {kind === "agents" && <TabsTrigger value="embed">{t("tabEmbed")}</TabsTrigger>}
          </TabsList>

          <TabsContent value="api" className="space-y-4 pt-2">
            <p className="text-sm text-muted-foreground">{t("apiIntro")}</p>
            <Snippet label={t("apiSync")} text={snippets.sync} />
            <Snippet label={t("apiStream")} text={snippets.stream} />
            <Snippet label={t("apiAsync")} text={snippets.async} />
            <p className="text-xs text-muted-foreground">{t("apiAsyncHint")}</p>
            <Snippet label={t("apiStatus")} text={snippets.status} />
            <p className="text-xs text-muted-foreground">{t("openApiHint")}</p>
          </TabsContent>

          <TabsContent value="mcp" className="space-y-4 pt-2">
            <p className="text-sm text-muted-foreground">{t("mcpIntro")}</p>
            <div className="flex items-start justify-between gap-4 rounded-md border border-border p-3">
              <div className="space-y-1">
                <Label htmlFor="access-mcp-switch">{t("mcpSwitch")}</Label>
                <p className="text-xs text-muted-foreground">{t("mcpSwitchHint", { kind: kindLabel })}</p>
              </div>
              {settings === null ? (
                <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" aria-label={t("loading")} />
              ) : (
                <Switch
                  id="access-mcp-switch"
                  checked={settings.mcp_enabled}
                  disabled={saving}
                  onCheckedChange={toggleMcp}
                />
              )}
            </div>
            <Snippet label={t("mcpEndpoint")} text={`${origin()}/api/mcp`} />
            <Snippet label={t("mcpClientConfig")} text={mcpConfig()} />
          </TabsContent>

          {kind === "agents" && (
            <TabsContent value="embed" className="space-y-4 pt-2">
              <p className="text-sm text-muted-foreground">{t("embedIntro")}</p>
              {settings === null ? (
                <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" aria-label={t("loading")} />
              ) : settings.embed_keys.length === 0 ? (
                <p className="text-sm">{t("embedNone")}</p>
              ) : (
                settings.embed_keys.map((key) => (
                  <div key={key.id} className="space-y-2">
                    <div className="flex items-center gap-2 text-sm font-medium">
                      {key.name}
                      {!key.is_active && <Badge variant="outline">{t("embedKeyInactive")}</Badge>}
                    </div>
                    <Snippet label={key.id} text={embedSnippets(key.id, null).html} />
                  </div>
                ))
              )}
              <Button variant="outline" size="sm" asChild>
                <Link href="/settings?tab=organizations">{t("embedManage")}</Link>
              </Button>
            </TabsContent>
          )}
        </Tabs>
      </DialogContent>
    </Dialog>
  )
}
