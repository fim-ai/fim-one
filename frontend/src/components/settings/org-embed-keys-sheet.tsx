"use client"

import { useTranslations } from "next-intl"

import { EmbedKeysManager } from "@/components/embed/embed-keys-manager"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"
import { useAuth } from "@/contexts/auth-context"

interface OrgEmbedKeysSheetProps {
  open: boolean
  onClose: () => void
  org: { id: string; name: string } | null
}

/** An organization's embed keys, for its owner and administrators. */
export function OrgEmbedKeysSheet({ open, onClose, org }: OrgEmbedKeysSheetProps) {
  const t = useTranslations("embedKeys")
  const { user } = useAuth()

  return (
    <Sheet open={open} onOpenChange={(next) => { if (!next) onClose() }}>
      <SheetContent side="right" className="w-full sm:max-w-4xl overflow-y-auto">
        <SheetHeader>
          <SheetTitle>{t("sheetTitle", { name: org?.name ?? "" })}</SheetTitle>
          <SheetDescription>{t("subtitleOrg")}</SheetDescription>
        </SheetHeader>
        <div className="px-4 pb-6">
          {org && <EmbedKeysManager orgId={org.id} platformAdmin={!!user?.is_admin} />}
        </div>
      </SheetContent>
    </Sheet>
  )
}
