"use client"

import { useTranslations } from "next-intl"

import { IdentityProvidersManager } from "@/components/identity/identity-providers-manager"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"
import { useAuth } from "@/contexts/auth-context"

interface OrgIdentityProvidersSheetProps {
  open: boolean
  onClose: () => void
  org: { id: string; name: string; slug: string } | null
  /** Whether the caller may sync departments and groups from the organization's LDAP providers. */
  canDirectorySync?: boolean
}

/** An organization's single sign-on providers, for its owner and administrators. */
export function OrgIdentityProvidersSheet({ open, onClose, org, canDirectorySync = false }: OrgIdentityProvidersSheetProps) {
  const t = useTranslations("identityProviders")
  const { user } = useAuth()

  return (
    <Sheet open={open} onOpenChange={(next) => { if (!next) onClose() }}>
      <SheetContent side="right" className="w-full sm:max-w-4xl overflow-y-auto">
        <SheetHeader>
          <SheetTitle>{t("sheetTitle", { name: org?.name ?? "" })}</SheetTitle>
          <SheetDescription>{t("subtitleOrg")}</SheetDescription>
        </SheetHeader>
        <div className="px-4 pb-6">
          {org && (
            <IdentityProvidersManager
              orgId={org.id}
              orgSlug={org.slug}
              platformAdmin={!!user?.is_admin}
              canDirectorySync={canDirectorySync}
            />
          )}
        </div>
      </SheetContent>
    </Sheet>
  )
}
