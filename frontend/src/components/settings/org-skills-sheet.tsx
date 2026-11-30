"use client"

import { useCallback, useEffect, useState } from "react"
import { useTranslations } from "next-intl"
import { Loader2 } from "lucide-react"
import { toast } from "sonner"
import { Badge } from "@/components/ui/badge"
import { Switch } from "@/components/ui/switch"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"
import { orgSkillApi } from "@/lib/api"
import { getErrorMessage } from "@/lib/error-utils"
import type { OrgSkillItem } from "@/types/skill"

interface OrgSkillsSheetProps {
  open: boolean
  onClose: () => void
  org: { id: string; name: string } | null
}

/** Switch skills published to the organization (or from the Market) on or off for its members. */
export function OrgSkillsSheet({ open, onClose, org }: OrgSkillsSheetProps) {
  const t = useTranslations("organizations.skillSwitches")
  const tError = useTranslations("errors")
  const [items, setItems] = useState<OrgSkillItem[] | null>(null)
  const [savingId, setSavingId] = useState<string | null>(null)

  const load = useCallback(async () => {
    if (!org) return
    try {
      setItems(await orgSkillApi.list(org.id))
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
    }
  }, [org, tError])

  useEffect(() => {
    if (open) {
      setItems(null)
      load()
    }
  }, [open, load])

  const toggle = async (item: OrgSkillItem, enabled: boolean) => {
    if (!org) return
    setSavingId(item.id)
    try {
      await orgSkillApi.set(org.id, item.id, enabled)
      setItems((prev) => prev?.map((i) => (i.id === item.id ? { ...i, enabled } : i)) ?? prev)
      toast.success(enabled ? t("enabled", { name: item.name }) : t("disabled", { name: item.name }))
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
    } finally {
      setSavingId(null)
    }
  }

  return (
    <Sheet open={open} onOpenChange={(next) => { if (!next) onClose() }}>
      <SheetContent side="right" className="w-full sm:max-w-xl overflow-y-auto">
        <SheetHeader>
          <SheetTitle>{t("title", { name: org?.name ?? "" })}</SheetTitle>
          <SheetDescription>{t("description")}</SheetDescription>
        </SheetHeader>
        <div className="px-4 pb-6">
          {items === null ? (
            <div className="flex justify-center py-8">
              <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" />
            </div>
          ) : items.length === 0 ? (
            <p className="py-6 text-center text-sm text-muted-foreground">{t("empty")}</p>
          ) : (
            <>
            {items.some((i) => i.switchable === false) && (
              <p className="pt-3 text-sm text-amber-600 dark:text-amber-400">{t("marketLocked")}</p>
            )}
            <ul className="divide-y divide-border/60">
              {items.map((item) => (
                <li key={item.id} className="flex items-center gap-3 py-3">
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-2">
                      <span className="truncate text-sm font-medium">{item.name}</span>
                      <Badge variant="outline" className="text-[10px]">
                        {item.source === "market" ? t("sourceMarket") : t("sourceOrg")}
                      </Badge>
                      {!item.platform_enabled && (
                        <Badge variant="outline" className="text-[10px] border-red-500/40 text-red-600 dark:text-red-400">
                          {t("platformBlocked")}
                        </Badge>
                      )}
                    </div>
                    {item.description && (
                      <p className="truncate text-xs text-muted-foreground">{item.description}</p>
                    )}
                  </div>
                  {savingId === item.id && <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" />}
                  <Switch
                    checked={item.enabled}
                    disabled={savingId === item.id || item.switchable === false}
                    aria-label={t("switchLabel", { name: item.name })}
                    onCheckedChange={(v) => toggle(item, v)}
                  />
                </li>
              ))}
            </ul>
            </>
          )}
        </div>
      </SheetContent>
    </Sheet>
  )
}
