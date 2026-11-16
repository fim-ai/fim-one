"use client"

import { useTranslations } from "next-intl"

import { McpHubPanel } from "@/components/mcp-hub/mcp-hub-panel"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"

interface OrgMcpHubSheetProps {
  open: boolean
  onClose: () => void
  org: { id: string; name: string } | null
}

/** The MCP servers published to an organization, for its owner and administrators. */
export function OrgMcpHubSheet({ open, onClose, org }: OrgMcpHubSheetProps) {
  const t = useTranslations("mcpHub")

  return (
    <Sheet open={open} onOpenChange={(next) => { if (!next) onClose() }}>
      <SheetContent side="right" className="w-full sm:max-w-5xl overflow-y-auto">
        <SheetHeader>
          <SheetTitle>{t("orgTitle", { name: org?.name ?? "" })}</SheetTitle>
          <SheetDescription>{t("orgDescription")}</SheetDescription>
        </SheetHeader>
        <div className="px-4 pb-6">
          {org && open && <McpHubPanel endpoint={`/api/orgs/${org.id}/mcp-hub`} />}
        </div>
      </SheetContent>
    </Sheet>
  )
}
