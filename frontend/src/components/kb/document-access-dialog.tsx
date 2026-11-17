"use client"

import { useEffect, useMemo, useState } from "react"
import { useTranslations } from "next-intl"
import { Loader2 } from "lucide-react"
import { toast } from "sonner"

import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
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
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { UnitChecklist } from "@/components/settings/org-structure"
import { useAuth } from "@/contexts/auth-context"
import { kbApi, orgApi, type OrgMember, type OrgUnit, type UserOrg } from "@/lib/api"
import { MARKET_ORG_ID } from "@/lib/constants"
import { getErrorMessage } from "@/lib/error-utils"
import type { KBDocumentResponse } from "@/types/kb"

interface OrgChoices {
  units: OrgUnit[]
  members: OrgMember[]
}

interface DocumentAccessDialogProps {
  kbId: string
  /** The document being edited; `null` closes the dialog. */
  document: KBDocumentResponse | null
  onClose: () => void
  onSaved: (doc: KBDocumentResponse) => void
}

/** Choose the departments and people a document is limited to. */
export function DocumentAccessDialog({ kbId, document, onClose, onSaved }: DocumentAccessDialogProps) {
  const t = useTranslations("kb.documentAccess")
  const tc = useTranslations("common")
  const tk = useTranslations("kb")
  const tError = useTranslations("errors")
  const { user } = useAuth()

  const open = document !== null
  const [orgs, setOrgs] = useState<UserOrg[]>([])
  const [choices, setChoices] = useState<Record<string, OrgChoices>>({})
  const [loading, setLoading] = useState(false)
  const [orgId, setOrgId] = useState("")
  const [unitIds, setUnitIds] = useState<string[]>([])
  const [userIds, setUserIds] = useState<string[]>([])
  const [search, setSearch] = useState("")
  const [dirty, setDirty] = useState(false)
  const [saving, setSaving] = useState(false)
  const [discardOpen, setDiscardOpen] = useState(false)
  const [removeOpen, setRemoveOpen] = useState(false)

  // A new document: start from its stored scope and load what can be chosen.
  useEffect(() => {
    if (!document) return
    setUnitIds(document.access_scope?.unit_ids ?? [])
    setUserIds(document.access_scope?.user_ids ?? [])
    setDirty(false)
    setSearch("")
    let cancelled = false
    setLoading(true)
    ;(async () => {
      try {
        const mine = (await orgApi.list()).filter((o) => o.id !== MARKET_ORG_ID)
        const loaded = await Promise.all(
          mine.map(async (o) => {
            const [allUnits, members] = await Promise.all([
              orgApi.listUnits(o.id).catch(() => [] as OrgUnit[]),
              orgApi.listMembers(o.id).catch(() => [] as OrgMember[]),
            ])
            // A switched-off unit reaches nobody and cannot be chosen.
            const units = allUnits.filter((u) => u.is_active !== false)
            return [o.id, { units, members }] as const
          }),
        )
        if (cancelled) return
        setOrgs(mine)
        setChoices(Object.fromEntries(loaded))
        setOrgId((current) => (mine.some((o) => o.id === current) ? current : mine[0]?.id ?? ""))
      } catch (err) {
        if (!cancelled) toast.error(getErrorMessage(err, tError))
      } finally {
        if (!cancelled) setLoading(false)
      }
    })()
    return () => {
      cancelled = true
    }
  }, [document, tError])

  const current = choices[orgId]
  const members = useMemo(() => {
    const others = (current?.members ?? []).filter((m) => m.user_id !== user?.id)
    const q = search.trim().toLowerCase()
    if (!q) return others
    return others.filter((m) =>
      [m.display_name, m.username, m.email].some((v) => v?.toLowerCase().includes(q)),
    )
  }, [current, search, user?.id])

  // Selected ids no loaded organization knows: kept, admitting nobody.
  const unresolved = useMemo(() => {
    const units = new Set(Object.values(choices).flatMap((c) => c.units.map((u) => u.id)))
    const people = new Set(Object.values(choices).flatMap((c) => c.members.map((m) => m.user_id)))
    if (user) people.add(user.id)
    return unitIds.filter((id) => !units.has(id)).length + userIds.filter((id) => !people.has(id)).length
  }, [choices, unitIds, userIds, user])

  const toggleUser = (id: string, checked: boolean) => {
    setUserIds((prev) => (checked ? [...prev, id] : prev.filter((u) => u !== id)))
    setDirty(true)
  }

  // Departments of the other organizations stay selected while this one is edited.
  const setOrgUnits = (ids: string[]) => {
    const here = new Set((current?.units ?? []).map((u) => u.id))
    setUnitIds((prev) => [...prev.filter((id) => !here.has(id)), ...ids])
    setDirty(true)
  }

  const requestClose = () => {
    if (saving) return
    if (dirty) setDiscardOpen(true)
    else onClose()
  }

  const save = async () => {
    if (!document) return
    setSaving(true)
    try {
      const updated = await kbApi.setDocumentAccess(kbId, document.id, {
        unit_ids: unitIds,
        user_ids: userIds,
      })
      toast.success(t("saved"))
      setDirty(false)
      onSaved(updated)
      onClose()
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
    } finally {
      setSaving(false)
    }
  }

  // Opens the document to everyone who uses the knowledge base: asked first.
  const removeLimit = async () => {
    if (!document) return
    setRemoveOpen(false)
    setSaving(true)
    try {
      const updated = await kbApi.removeDocumentAccess(kbId, document.id)
      toast.success(t("cleared"))
      setDirty(false)
      onSaved(updated)
      onClose()
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
    } finally {
      setSaving(false)
    }
  }

  return (
    <>
      <Dialog open={open} onOpenChange={(v) => { if (!v) requestClose() }}>
        <DialogContent className="sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>{t("title", { filename: document?.filename ?? "" })}</DialogTitle>
            <DialogDescription>{t("description")}</DialogDescription>
          </DialogHeader>

          <div className="space-y-4 py-2">
            {loading ? (
              <div className="flex items-center justify-center py-6 text-muted-foreground">
                <Loader2 className="h-4 w-4 animate-spin" />
              </div>
            ) : orgs.length === 0 ? (
              <p className="text-sm text-muted-foreground">{t("noOrganizations")}</p>
            ) : (
              <>
                {orgs.length > 1 && (
                  <div className="space-y-1.5">
                    <Label className="text-sm font-medium">{t("organization")}</Label>
                    <Select value={orgId} onValueChange={setOrgId}>
                      <SelectTrigger className="w-full">
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        {orgs.map((o) => (
                          <SelectItem key={o.id} value={o.id}>{o.name}</SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                  </div>
                )}

                <div className="space-y-1.5">
                  <Label className="text-sm font-medium">{t("units")}</Label>
                  {(current?.units ?? []).length === 0 ? (
                    <p className="text-xs text-muted-foreground">{t("noDepartments")}</p>
                  ) : (
                    <UnitChecklist
                      units={current?.units ?? []}
                      value={unitIds.filter((id) => current?.units.some((u) => u.id === id))}
                      onChange={setOrgUnits}
                      disabled={saving}
                    />
                  )}
                </div>

                <div className="space-y-1.5">
                  <Label className="text-sm font-medium">{t("people")}</Label>
                  <Input
                    value={search}
                    onChange={(e) => setSearch(e.target.value)}
                    placeholder={t("searchPeople")}
                    aria-label={t("searchPeople")}
                  />
                  {members.length === 0 ? (
                    <p className="text-xs text-muted-foreground">{t("noPeople")}</p>
                  ) : (
                    <div className="max-h-48 overflow-y-auto rounded-md border p-2 space-y-1">
                      {members.map((m) => (
                        <label key={m.user_id} className="flex items-center gap-2 text-sm py-0.5">
                          <Checkbox
                            checked={userIds.includes(m.user_id)}
                            disabled={saving}
                            onCheckedChange={(checked) => toggleUser(m.user_id, checked === true)}
                          />
                          <span className="truncate">{m.display_name || m.username || m.email}</span>
                          {m.email && (m.display_name || m.username) && (
                            <span className="truncate text-xs text-muted-foreground">{m.email}</span>
                          )}
                        </label>
                      ))}
                    </div>
                  )}
                </div>
              </>
            )}

            <p className="text-xs text-muted-foreground">
              {unitIds.length === 0 && userIds.length === 0
                ? t("ownerOnly")
                : t("selected", { units: unitIds.length, users: userIds.length })}
            </p>
            {!loading && unresolved > 0 && (
              <p className="text-xs text-amber-600 dark:text-amber-400">
                {t("unresolved", { count: unresolved })}
              </p>
            )}
          </div>

          <DialogFooter className="gap-2 sm:justify-between">
            {document?.access_scope ? (
              <Button variant="ghost" onClick={() => setRemoveOpen(true)} disabled={saving}>
                {t("clear")}
              </Button>
            ) : (
              <span />
            )}
            <div className="flex gap-2">
              <Button variant="outline" onClick={requestClose} disabled={saving}>{tc("cancel")}</Button>
              <Button onClick={save} disabled={saving || loading}>
                {saving ? tc("saving") : tc("save")}
              </Button>
            </div>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <AlertDialog open={removeOpen} onOpenChange={setRemoveOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("removeTitle")}</AlertDialogTitle>
            <AlertDialogDescription>{t("removeDescription")}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{tc("cancel")}</AlertDialogCancel>
            <AlertDialogAction onClick={removeLimit}>{t("clear")}</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      <AlertDialog open={discardOpen} onOpenChange={setDiscardOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{tk("discardUnsavedTitle")}</AlertDialogTitle>
            <AlertDialogDescription>{tk("discardUnsavedDescription")}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{tc("cancel")}</AlertDialogCancel>
            <AlertDialogAction
              onClick={() => { setDiscardOpen(false); setDirty(false); onClose() }}
            >
              {tk("discardAndClose")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  )
}
