"use client"

import { useTranslations } from "next-intl"

import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"
import { AssetUsagePanel } from "@/components/usage/asset-usage-panel"

interface OrgAssetUsageSheetProps {
  open: boolean
  onClose: () => void
  org: { id: string; name: string } | null
}

/**
 * An organization's asset reuse numbers, for its owner and administrators.
 * The server counts only what carries the organization's id.
 */
export function OrgAssetUsageSheet({ open, onClose, org }: OrgAssetUsageSheetProps) {
  const t = useTranslations("assetUsage")

  return (
    <Sheet open={open} onOpenChange={(next) => { if (!next) onClose() }}>
      <SheetContent side="right" className="w-full sm:max-w-5xl overflow-y-auto">
        <SheetHeader>
          <SheetTitle>{t("orgTitle", { name: org?.name ?? "" })}</SheetTitle>
          <SheetDescription>{t("orgDescription")}</SheetDescription>
        </SheetHeader>
        <div className="px-4 pb-6">
          {org && open && <AssetUsagePanel endpoint={`/api/orgs/${org.id}/asset-usage`} />}
        </div>
      </SheetContent>
    </Sheet>
  )
}
