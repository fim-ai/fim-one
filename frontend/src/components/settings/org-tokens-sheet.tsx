"use client"

import { useTranslations } from "next-intl"

import { OrgTokensManager } from "@/components/settings/org-tokens-manager"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"

interface OrgTokensSheetProps {
  open: boolean
  onClose: () => void
  org: { id: string; name: string } | null
}

/** An organization's tokens, for members holding ``org_tokens.manage``. */
export function OrgTokensSheet({ open, onClose, org }: OrgTokensSheetProps) {
  const t = useTranslations("orgTokens")

  return (
    <Sheet open={open} onOpenChange={(next) => { if (!next) onClose() }}>
      <SheetContent side="right" className="w-full sm:max-w-5xl overflow-y-auto">
        <SheetHeader>
          <SheetTitle>{t("sheetTitle", { name: org?.name ?? "" })}</SheetTitle>
          <SheetDescription>{t("subtitle")}</SheetDescription>
        </SheetHeader>
        <div className="px-4 pb-6">{org && <OrgTokensManager orgId={org.id} />}</div>
      </SheetContent>
    </Sheet>
  )
}
