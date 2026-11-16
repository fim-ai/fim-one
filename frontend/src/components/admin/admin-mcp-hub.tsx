"use client"

import { useTranslations } from "next-intl"

import { McpHubPanel } from "@/components/mcp-hub/mcp-hub-panel"

/** Every MCP server on the platform with its state and call numbers. */
export function AdminMcpHub() {
  const t = useTranslations("mcpHub")

  return (
    <div className="space-y-4">
      <div>
        <h2 className="text-base font-semibold">{t("title")}</h2>
        <p className="text-sm text-muted-foreground">{t("subtitle")}</p>
      </div>
      <McpHubPanel endpoint="/api/admin/mcp-hub" syncToUrl />
    </div>
  )
}
