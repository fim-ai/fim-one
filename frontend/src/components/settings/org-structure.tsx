"use client"

import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { useTranslations } from "next-intl"
import {
  ArrowRightLeft,
  FolderPlus,
  Loader2,
  MoreHorizontal,
  Pencil,
  Plus,
  Trash2,
  UserMinus,
  Users,
} from "lucide-react"
import { toast } from "sonner"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import { Input } from "@/components/ui/input"
import { Textarea } from "@/components/ui/textarea"
import { LoadFailed } from "@/components/usage/asset-usage-panel"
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
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"
import {
  ApiError,
  orgApi,
  type OrgModelLimit,
  type OrgPermission,
  type OrgRole,
  type OrgMember,
  type OrgUnit,
  type OrgUnitMember,
  type OrgUnitType,
  type UserOrg,
} from "@/lib/api"

const TOP = "__top__"

function errorMessage(err: unknown, fallback: string): string {
  return err instanceof Error && err.message ? err.message : fallback
}

/** The i18n key of a permission point (``audit.read`` -> ``perm_audit__read``). */
export function permissionKey(point: string): string {
  return `perm_${point.replace(/\./g, "__")}`
}

// ---------------------------------------------------------------------------
// Units as a checklist (publish dialog, model limits): departments indented
// as a tree, then workspaces, then groups
// ---------------------------------------------------------------------------

const UNIT_SECTIONS: { type: OrgUnitType; heading: string }[] = [
  { type: "department", heading: "unitHeadingDepartments" },
  { type: "workspace", heading: "unitHeadingWorkspaces" },
  { type: "group", heading: "unitHeadingGroups" },
]

interface UnitChecklistProps {
  units: OrgUnit[]
  value: string[]
  onChange: (ids: string[]) => void
  disabled?: boolean
}

/** Badges for a unit brought in from a directory, or no longer in it. */
function UnitBadges({ unit }: { unit: OrgUnit }) {
  const t = useTranslations("organizations")
  return (
    <>
      {unit.external_provider_id && (
        <Badge variant="secondary" className="shrink-0 text-[10px] px-1.5 py-0">{t("syncedBadge")}</Badge>
      )}
      {!unit.is_active && (
        <Badge variant="outline" className="shrink-0 text-[10px] px-1.5 py-0" title={t("inactiveHint")}>
          {t("inactiveBadge")}
        </Badge>
      )}
    </>
  )
}

export function UnitChecklist({ units, value, onChange, disabled }: UnitChecklistProps) {
  const t = useTranslations("organizations")
  const selected = new Set(value)
  const sections = UNIT_SECTIONS.map((section) => ({
    ...section,
    units: units.filter((u) => u.unit_type === section.type),
  })).filter((section) => section.units.length > 0)
  const headed = sections.length > 1
  const ordered = sections.flatMap((section) => section.units)
  return (
    <div className="max-h-56 overflow-y-auto rounded-md border p-2 space-y-1">
      {sections.map((section) => (
        <div key={section.type} className="space-y-1">
          {headed && (
            <p className="text-xs font-medium text-muted-foreground pt-1">{t(section.heading)}</p>
          )}
          {section.units.map((unit) => (
            <label
              key={unit.id}
              className="flex items-center gap-2 text-sm py-0.5"
              style={{ paddingLeft: `${unit.unit_type === "department" ? (unit.depth - 1) * 16 : 0}px` }}
            >
              <Checkbox
                checked={selected.has(unit.id)}
                disabled={disabled}
                onCheckedChange={(checked) => {
                  const next = new Set(selected)
                  if (checked) next.add(unit.id)
                  else next.delete(unit.id)
                  onChange(ordered.filter((u) => next.has(u.id)).map((u) => u.id))
                }}
              />
              <span className="truncate">{unit.name}</span>
              <UnitBadges unit={unit} />
            </label>
          ))}
        </div>
      ))}
    </div>
  )
}

const NO_UNITS: OrgUnit[] = []

/**
 * Loads an organization's units (one kind, or all).
 *
 * ``units`` is also empty while loading and after a failure, so a caller for
 * which "no units" means "the whole organization" must wait for ``ready``:
 * the list of this very organization has arrived.
 */
export function useOrgUnits(orgId: string | null, enabled = true, unitType?: OrgUnitType) {
  const [loaded, setLoaded] = useState<{ orgId: string; units: OrgUnit[] } | null>(null)
  const [loading, setLoading] = useState(false)
  const [failed, setFailed] = useState(false)
  // Only the latest request may set the state; an older answer is dropped.
  const requestSeq = useRef(0)
  const reload = useCallback(async () => {
    const seq = ++requestSeq.current
    setFailed(false)
    if (!orgId) {
      setLoaded(null)
      setLoading(false)
      return
    }
    setLoading(true)
    try {
      const units = await orgApi.listUnits(orgId, unitType)
      if (seq === requestSeq.current) setLoaded({ orgId, units })
    } catch {
      if (seq !== requestSeq.current) return
      setLoaded(null)
      setFailed(true)
    } finally {
      if (seq === requestSeq.current) setLoading(false)
    }
  }, [orgId, unitType])
  useEffect(() => {
    if (enabled) void reload()
  }, [enabled, reload])
  const current = loaded !== null && loaded.orgId === orgId
  return {
    units: current ? loaded.units : NO_UNITS,
    loading,
    failed,
    ready: current && !loading,
    reload,
  }
}

/** Shown in place of a unit choice until the list is ready. */
export function UnitsPending({ failed, onRetry }: { failed: boolean; onRetry: () => void }) {
  const t = useTranslations("organizations")
  const tc = useTranslations("common")
  if (failed) {
    return <LoadFailed message={t("departmentLoadFailed")} retryLabel={tc("retry")} onRetry={onRetry} />
  }
  return (
    <div role="status" aria-label={tc("loading")} className="flex items-center py-1 text-muted-foreground">
      <Loader2 className="h-3.5 w-3.5 animate-spin" />
    </div>
  )
}

// ---------------------------------------------------------------------------
// Departments panel
// ---------------------------------------------------------------------------

type UnitDialogState =
  | { mode: "create"; parentId: string | null }
  | { mode: "rename"; unit: OrgUnit }
  | { mode: "move"; unit: OrgUnit }
  | null

interface PanelProps {
  org: UserOrg
  canManage: boolean
}

export function DepartmentsPanel({ org, canManage }: PanelProps) {
  const t = useTranslations("organizations")
  const tc = useTranslations("common")
  const { units, loading, reload } = useOrgUnits(org.id, true, "department")

  const [dialog, setDialog] = useState<UnitDialogState>(null)
  const [name, setName] = useState("")
  const [parentId, setParentId] = useState<string>(TOP)
  const [nameError, setNameError] = useState("")
  const [dirty, setDirty] = useState(false)
  const [saving, setSaving] = useState(false)
  const [discardOpen, setDiscardOpen] = useState(false)
  const [deleteTarget, setDeleteTarget] = useState<OrgUnit | null>(null)

  const openDialog = (next: UnitDialogState) => {
    setDialog(next)
    setNameError("")
    setDirty(false)
    if (next?.mode === "rename") setName(next.unit.name)
    else setName("")
    if (next?.mode === "create") setParentId(next.parentId ?? TOP)
    if (next?.mode === "move") setParentId(next.unit.parent_id ?? TOP)
  }

  const requestClose = () => {
    if (dirty) setDiscardOpen(true)
    else setDialog(null)
  }

  // A department cannot move under itself or its own subtree.
  const moveTargets = useMemo(() => {
    if (dialog?.mode !== "move") return units
    const blocked = new Set<string>([dialog.unit.id])
    for (const u of units) {
      if (u.parent_id && blocked.has(u.parent_id)) blocked.add(u.id)
    }
    return units.filter((u) => !blocked.has(u.id))
  }, [dialog, units])

  const submit = async () => {
    if (!dialog) return
    if (dialog.mode !== "move" && !name.trim()) {
      setNameError(t("departmentNameRequired"))
      return
    }
    setSaving(true)
    try {
      const parent = parentId === TOP ? null : parentId
      if (dialog.mode === "create") {
        await orgApi.createUnit(org.id, { name: name.trim(), parent_id: parent })
        toast.success(t("departmentCreated"))
      } else if (dialog.mode === "rename") {
        await orgApi.renameUnit(org.id, dialog.unit.id, name.trim())
        toast.success(t("departmentRenamed"))
      } else {
        await orgApi.moveUnit(org.id, dialog.unit.id, parent)
        toast.success(t("departmentMoved"))
      }
      setDialog(null)
      await reload()
    } catch (err) {
      toast.error(errorMessage(err, t("departmentSaveFailed")))
    } finally {
      setSaving(false)
    }
  }

  const confirmDelete = async () => {
    if (!deleteTarget) return
    try {
      await orgApi.deleteUnit(org.id, deleteTarget.id)
      toast.success(t("departmentDeleted"))
      await reload()
    } catch (err) {
      if (err instanceof ApiError && err.errorCode === "unit_not_empty") {
        toast.error(t("departmentNotEmpty"))
      } else {
        toast.error(errorMessage(err, t("departmentSaveFailed")))
      }
    } finally {
      setDeleteTarget(null)
    }
  }

  const dialogTitle =
    dialog?.mode === "rename"
      ? t("renameDepartmentTitle")
      : dialog?.mode === "move"
        ? t("moveDepartmentTitle")
        : t("addDepartment")

  return (
    <div className="space-y-3">
      <div className="flex items-start justify-between gap-3">
        <p className="text-xs text-muted-foreground">{t("departmentsDescription")}</p>
        {canManage && (
          <Button size="sm" className="shrink-0" onClick={() => openDialog({ mode: "create", parentId: null })}>
            <Plus className="mr-1 h-4 w-4" />
            {t("addDepartment")}
          </Button>
        )}
      </div>

      {loading ? (
        <p className="text-sm text-muted-foreground py-4 text-center">{tc("loading")}</p>
      ) : units.length === 0 ? (
        <p className="text-sm text-muted-foreground py-4 text-center">{t("noDepartments")}</p>
      ) : (
        <div className="space-y-1">
          {units.map((unit) => (
            <div
              key={unit.id}
              className="flex items-center justify-between gap-2 py-1.5 px-1 rounded-md hover:bg-accent/50"
              style={{ paddingLeft: `${4 + (unit.depth - 1) * 20}px` }}
            >
              <span className="flex items-center gap-1.5 min-w-0">
                <span className="text-sm truncate">{unit.name}</span>
                <UnitBadges unit={unit} />
              </span>
              <div className="flex items-center gap-2 shrink-0">
                <span className="text-xs text-muted-foreground tabular-nums">
                  {t("departmentMemberCount", { count: unit.member_count })}
                </span>
                {canManage && (
                  <DropdownMenu>
                    <DropdownMenuTrigger asChild>
                      <Button variant="ghost" size="icon" className="h-7 w-7 p-0">
                        <MoreHorizontal className="h-4 w-4" />
                        <span className="sr-only">{tc("actions")}</span>
                      </Button>
                    </DropdownMenuTrigger>
                    <DropdownMenuContent align="end">
                      <DropdownMenuItem onClick={() => openDialog({ mode: "rename", unit })}>
                        <Pencil className="mr-2 h-4 w-4" />
                        {t("renameDepartment")}
                      </DropdownMenuItem>
                      <DropdownMenuItem onClick={() => openDialog({ mode: "create", parentId: unit.id })}>
                        <FolderPlus className="mr-2 h-4 w-4" />
                        {t("addSubDepartment")}
                      </DropdownMenuItem>
                      <DropdownMenuItem onClick={() => openDialog({ mode: "move", unit })}>
                        <ArrowRightLeft className="mr-2 h-4 w-4" />
                        {t("moveDepartment")}
                      </DropdownMenuItem>
                      <DropdownMenuSeparator />
                      <DropdownMenuItem variant="destructive" onClick={() => setDeleteTarget(unit)}>
                        <Trash2 className="mr-2 h-4 w-4" />
                        {t("deleteDepartment")}
                      </DropdownMenuItem>
                    </DropdownMenuContent>
                  </DropdownMenu>
                )}
              </div>
            </div>
          ))}
        </div>
      )}

      <Dialog open={dialog !== null} onOpenChange={(v) => { if (!v) requestClose() }}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>{dialogTitle}</DialogTitle>
            <DialogDescription>
              {dialog?.mode === "move" ? t("moveDepartmentDescription", { name: dialog.unit.name }) : t("departmentsDescription")}
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-4 py-2">
            {dialog?.mode !== "move" && (
              <div className="space-y-1.5">
                <label className="text-sm font-medium">{t("departmentName")}</label>
                <Input
                  value={name}
                  maxLength={100}
                  placeholder={t("departmentNamePlaceholder")}
                  aria-invalid={!!nameError}
                  onChange={(e) => { setName(e.target.value); setNameError(""); setDirty(true) }}
                />
                {nameError && <p className="text-sm text-destructive">{nameError}</p>}
              </div>
            )}
            {dialog?.mode !== "rename" && (
              <div className="space-y-1.5">
                <label className="text-sm font-medium">{t("parentDepartment")}</label>
                <Select value={parentId} onValueChange={(v) => { setParentId(v); setDirty(true) }}>
                  <SelectTrigger className="w-full">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value={TOP}>{t("topLevel")}</SelectItem>
                    {moveTargets.map((u) => (
                      <SelectItem key={u.id} value={u.id}>
                        {"  ".repeat(u.depth - 1)}{u.name}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
            )}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={requestClose} disabled={saving}>{tc("cancel")}</Button>
            <Button onClick={submit} disabled={saving}>{saving ? tc("saving") : tc("save")}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <AlertDialog open={discardOpen} onOpenChange={setDiscardOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("discardTitle")}</AlertDialogTitle>
            <AlertDialogDescription>{t("discardDescription")}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{tc("cancel")}</AlertDialogCancel>
            <AlertDialogAction onClick={() => { setDiscardOpen(false); setDialog(null) }}>
              {t("discardConfirm")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      <AlertDialog open={deleteTarget !== null} onOpenChange={(v) => { if (!v) setDeleteTarget(null) }}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("deleteDepartmentTitle")}</AlertDialogTitle>
            <AlertDialogDescription>
              {t("deleteDepartmentDescription", { name: deleteTarget?.name ?? "" })}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{tc("cancel")}</AlertDialogCancel>
            <AlertDialogAction onClick={confirmDelete}>{tc("delete")}</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}

// ---------------------------------------------------------------------------
// Workspaces and groups panel
// ---------------------------------------------------------------------------

type MemberSetDialog =
  | { mode: "create" }
  | { mode: "rename"; unit: OrgUnit }
  | null

interface MemberSetsPanelProps extends PanelProps {
  kind: "workspace" | "group"
}

/** A list of workspaces or user groups, each with its member list. */
export function MemberSetsPanel({ org, canManage, kind }: MemberSetsPanelProps) {
  const t = useTranslations("organizations")
  const tc = useTranslations("common")
  const isGroup = kind === "group"
  const { units, loading, reload } = useOrgUnits(org.id, true, kind)
  const { units: departments } = useOrgUnits(org.id, !isGroup, "department")

  const [dialog, setDialog] = useState<MemberSetDialog>(null)
  const [name, setName] = useState("")
  const [parentId, setParentId] = useState<string>(TOP)
  const [nameError, setNameError] = useState("")
  const [dirty, setDirty] = useState(false)
  const [saving, setSaving] = useState(false)
  const [discardOpen, setDiscardOpen] = useState(false)
  const [deleteTarget, setDeleteTarget] = useState<OrgUnit | null>(null)
  const [membersOf, setMembersOf] = useState<OrgUnit | null>(null)

  const openDialog = (next: MemberSetDialog) => {
    setDialog(next)
    setNameError("")
    setDirty(false)
    setName(next?.mode === "rename" ? next.unit.name : "")
    setParentId(TOP)
  }

  const requestClose = () => {
    if (dirty) setDiscardOpen(true)
    else setDialog(null)
  }

  const submit = async () => {
    if (!dialog) return
    if (!name.trim()) {
      setNameError(t("unitNameRequired"))
      return
    }
    setSaving(true)
    try {
      if (dialog.mode === "create") {
        await orgApi.createUnit(org.id, {
          name: name.trim(),
          unit_type: kind,
          parent_id: !isGroup && parentId !== TOP ? parentId : null,
        })
        toast.success(t(isGroup ? "groupCreated" : "workspaceCreated"))
      } else {
        await orgApi.renameUnit(org.id, dialog.unit.id, name.trim())
        toast.success(t("unitRenamed"))
      }
      setDialog(null)
      await reload()
    } catch (err) {
      toast.error(errorMessage(err, t("unitSaveFailed")))
    } finally {
      setSaving(false)
    }
  }

  const confirmDelete = async () => {
    if (!deleteTarget) return
    try {
      await orgApi.deleteUnit(org.id, deleteTarget.id)
      toast.success(t("unitDeleted"))
      await reload()
    } catch (err) {
      if (err instanceof ApiError && err.errorCode === "unit_not_empty") {
        toast.error(t("memberSetInUse"))
      } else {
        toast.error(errorMessage(err, t("unitSaveFailed")))
      }
    } finally {
      setDeleteTarget(null)
    }
  }

  const parentName = (unit: OrgUnit) => departments.find((d) => d.id === unit.parent_id)?.name

  return (
    <div className="space-y-3">
      <div className="flex items-start justify-between gap-3">
        <p className="text-xs text-muted-foreground">
          {t(isGroup ? "groupsDescription" : "workspacesDescription")}
        </p>
        {canManage && (
          <Button size="sm" className="shrink-0" onClick={() => openDialog({ mode: "create" })}>
            <Plus className="mr-1 h-4 w-4" />
            {t(isGroup ? "addGroup" : "addWorkspace")}
          </Button>
        )}
      </div>

      {loading ? (
        <p className="text-sm text-muted-foreground py-4 text-center">{tc("loading")}</p>
      ) : units.length === 0 ? (
        <p className="text-sm text-muted-foreground py-4 text-center">
          {t(isGroup ? "noGroups" : "noWorkspaces")}
        </p>
      ) : (
        <div className="space-y-1">
          {units.map((unit) => (
            <div
              key={unit.id}
              className="flex items-center justify-between gap-2 py-1.5 px-1 rounded-md hover:bg-accent/50"
            >
              <span className="flex items-center gap-1.5 min-w-0">
                <span className="text-sm truncate">{unit.name}</span>
                {!isGroup && parentName(unit) && (
                  <span className="text-xs text-muted-foreground truncate">{parentName(unit)}</span>
                )}
                <UnitBadges unit={unit} />
              </span>
              <div className="flex items-center gap-2 shrink-0">
                <span className="text-xs text-muted-foreground tabular-nums">
                  {t("departmentMemberCount", { count: unit.member_count })}
                </span>
                <DropdownMenu>
                  <DropdownMenuTrigger asChild>
                    <Button variant="ghost" size="icon" className="h-7 w-7 p-0">
                      <MoreHorizontal className="h-4 w-4" />
                      <span className="sr-only">{tc("actions")}</span>
                    </Button>
                  </DropdownMenuTrigger>
                  <DropdownMenuContent align="end">
                    <DropdownMenuItem onClick={() => setMembersOf(unit)}>
                      <Users className="mr-2 h-4 w-4" />
                      {t("manageListedMembers")}
                    </DropdownMenuItem>
                    {canManage && (
                      <DropdownMenuItem onClick={() => openDialog({ mode: "rename", unit })}>
                        <Pencil className="mr-2 h-4 w-4" />
                        {t("renameDepartment")}
                      </DropdownMenuItem>
                    )}
                    {canManage && <DropdownMenuSeparator />}
                    {canManage && (
                      <DropdownMenuItem variant="destructive" onClick={() => setDeleteTarget(unit)}>
                        <Trash2 className="mr-2 h-4 w-4" />
                        {t(isGroup ? "deleteGroup" : "deleteWorkspace")}
                      </DropdownMenuItem>
                    )}
                  </DropdownMenuContent>
                </DropdownMenu>
              </div>
            </div>
          ))}
        </div>
      )}

      <Dialog open={dialog !== null} onOpenChange={(v) => { if (!v) requestClose() }}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>
              {dialog?.mode === "rename"
                ? t(isGroup ? "renameGroupTitle" : "renameWorkspaceTitle")
                : t(isGroup ? "addGroup" : "addWorkspace")}
            </DialogTitle>
            <DialogDescription>{t(isGroup ? "groupsDescription" : "workspacesDescription")}</DialogDescription>
          </DialogHeader>
          <div className="space-y-4 py-2">
            <div className="space-y-1.5">
              <label className="text-sm font-medium">{t(isGroup ? "groupName" : "workspaceName")}</label>
              <Input
                value={name}
                maxLength={100}
                placeholder={t(isGroup ? "groupNamePlaceholder" : "workspaceNamePlaceholder")}
                aria-invalid={!!nameError}
                onChange={(e) => { setName(e.target.value); setNameError(""); setDirty(true) }}
              />
              {nameError && <p className="text-sm text-destructive">{nameError}</p>}
            </div>
            {!isGroup && dialog?.mode === "create" && (
              <div className="space-y-1.5">
                <label className="text-sm font-medium">{t("workspaceParent")}</label>
                <Select value={parentId} onValueChange={(v) => { setParentId(v); setDirty(true) }}>
                  <SelectTrigger className="w-full">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value={TOP}>{t("topLevel")}</SelectItem>
                    {departments.map((u) => (
                      <SelectItem key={u.id} value={u.id}>
                        {"  ".repeat(u.depth - 1)}{u.name}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
            )}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={requestClose} disabled={saving}>{tc("cancel")}</Button>
            <Button onClick={submit} disabled={saving}>{saving ? tc("saving") : tc("save")}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <AlertDialog open={discardOpen} onOpenChange={setDiscardOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("discardTitle")}</AlertDialogTitle>
            <AlertDialogDescription>{t("discardDescription")}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{tc("cancel")}</AlertDialogCancel>
            <AlertDialogAction onClick={() => { setDiscardOpen(false); setDialog(null) }}>
              {t("discardConfirm")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      <AlertDialog open={deleteTarget !== null} onOpenChange={(v) => { if (!v) setDeleteTarget(null) }}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t(isGroup ? "deleteGroupTitle" : "deleteWorkspaceTitle")}</AlertDialogTitle>
            <AlertDialogDescription>
              {t("deleteMemberSetDescription", { name: deleteTarget?.name ?? "" })}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{tc("cancel")}</AlertDialogCancel>
            <AlertDialogAction onClick={confirmDelete}>{tc("delete")}</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      <UnitMembersDialog
        org={org}
        unit={membersOf}
        canManage={canManage}
        onClose={() => setMembersOf(null)}
        onChanged={reload}
      />
    </div>
  )
}

interface UnitMembersDialogProps {
  org: UserOrg
  unit: OrgUnit | null
  canManage: boolean
  onClose: () => void
  onChanged: () => void
}

const NO_CHOICE = "__none__"

function memberLabel(m: { username: string | null; display_name: string | null; email: string | null; user_id: string }) {
  return m.display_name || m.username || m.email || m.user_id
}

/** Who a workspace or group lists; adding and removing for those who manage it. */
function UnitMembersDialog({ org, unit, canManage, onClose, onChanged }: UnitMembersDialogProps) {
  const t = useTranslations("organizations")
  const tc = useTranslations("common")
  const [listed, setListed] = useState<OrgUnitMember[]>([])
  const [orgMembers, setOrgMembers] = useState<OrgMember[]>([])
  const [loading, setLoading] = useState(false)
  const [choice, setChoice] = useState<string>(NO_CHOICE)
  const [busy, setBusy] = useState(false)

  const load = useCallback(async () => {
    if (!unit) return
    setLoading(true)
    try {
      const [rows, everyone] = await Promise.all([
        orgApi.listUnitMembers(org.id, unit.id),
        canManage ? orgApi.listMembers(org.id) : Promise.resolve([] as OrgMember[]),
      ])
      setListed(rows)
      setOrgMembers(everyone)
    } catch (err) {
      toast.error(errorMessage(err, t("membersLoadFailed")))
    } finally {
      setLoading(false)
    }
  }, [org.id, unit, canManage, t])

  useEffect(() => {
    setChoice(NO_CHOICE)
    if (unit) void load()
  }, [unit, load])

  const listedIds = new Set(listed.map((m) => m.user_id))
  const addable = orgMembers.filter((m) => !listedIds.has(m.user_id))

  const add = async () => {
    if (!unit || choice === NO_CHOICE) return
    setBusy(true)
    try {
      await orgApi.addUnitMember(org.id, unit.id, choice)
      toast.success(t("listedMemberAdded"))
      setChoice(NO_CHOICE)
      await load()
      onChanged()
    } catch (err) {
      toast.error(errorMessage(err, t("listedMemberFailed")))
    } finally {
      setBusy(false)
    }
  }

  const remove = async (userId: string) => {
    if (!unit) return
    setBusy(true)
    try {
      await orgApi.removeUnitMember(org.id, unit.id, userId)
      toast.success(t("listedMemberRemoved"))
      await load()
      onChanged()
    } catch (err) {
      toast.error(errorMessage(err, t("listedMemberFailed")))
    } finally {
      setBusy(false)
    }
  }

  return (
    <Dialog open={unit !== null} onOpenChange={(v) => { if (!v) onClose() }}>
      <DialogContent className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>{t("membersOf", { name: unit?.name ?? "" })}</DialogTitle>
          <DialogDescription>{t("membersOfDescription")}</DialogDescription>
        </DialogHeader>
        {canManage && (
          <div className="flex items-center gap-2">
            <Select value={choice} onValueChange={setChoice}>
              <SelectTrigger className="w-full">
                <SelectValue placeholder={t("chooseMember")} />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value={NO_CHOICE}>{t("chooseMember")}</SelectItem>
                {addable.map((m) => (
                  <SelectItem key={m.user_id} value={m.user_id}>{memberLabel(m)}</SelectItem>
                ))}
              </SelectContent>
            </Select>
            <Button onClick={add} disabled={busy || choice === NO_CHOICE} className="shrink-0">
              <Plus className="mr-1 h-4 w-4" />
              {t("addListedMember")}
            </Button>
          </div>
        )}
        <div className="max-h-80 overflow-y-auto">
          {loading ? (
            <p className="text-sm text-muted-foreground py-4 text-center">{tc("loading")}</p>
          ) : listed.length === 0 ? (
            <p className="text-sm text-muted-foreground py-4 text-center">{t("noListedMembers")}</p>
          ) : (
            <div className="space-y-1">
              {listed.map((m) => (
                <div key={m.user_id} className="flex items-center justify-between gap-2 py-1.5 px-1 rounded-md hover:bg-accent/50">
                  <span className="flex items-center gap-1.5 min-w-0">
                    <span className="text-sm truncate">{memberLabel(m)}</span>
                    {m.email && <span className="text-xs text-muted-foreground truncate">{m.email}</span>}
                    {m.source !== "local" && (
                      <Badge variant="secondary" className="shrink-0 text-[10px] px-1.5 py-0">{t("fromDirectory")}</Badge>
                    )}
                  </span>
                  {canManage && (
                    <DropdownMenu>
                      <DropdownMenuTrigger asChild>
                        <Button variant="ghost" size="icon" className="h-7 w-7 p-0" disabled={busy}>
                          <MoreHorizontal className="h-4 w-4" />
                          <span className="sr-only">{tc("actions")}</span>
                        </Button>
                      </DropdownMenuTrigger>
                      <DropdownMenuContent align="end">
                        <DropdownMenuItem variant="destructive" onClick={() => remove(m.user_id)}>
                          <UserMinus className="mr-2 h-4 w-4" />
                          {t("removeListedMember")}
                        </DropdownMenuItem>
                      </DropdownMenuContent>
                    </DropdownMenu>
                  )}
                </div>
              ))}
            </div>
          )}
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={onClose}>{tc("close")}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

// ---------------------------------------------------------------------------
// Roles panel
// ---------------------------------------------------------------------------

interface RolesPanelProps extends PanelProps {
  onChanged?: () => void
}

export function RolesPanel({ org, canManage, onChanged }: RolesPanelProps) {
  const t = useTranslations("organizations")
  const tc = useTranslations("common")

  const [roles, setRoles] = useState<OrgRole[]>([])
  const [catalog, setCatalog] = useState<OrgPermission[]>([])
  const [mine, setMine] = useState<OrgPermission[]>([])
  const [loading, setLoading] = useState(false)

  const [editing, setEditing] = useState<OrgRole | "new" | null>(null)
  const [name, setName] = useState("")
  const [description, setDescription] = useState("")
  const [points, setPoints] = useState<OrgPermission[]>([])
  const [nameError, setNameError] = useState("")
  const [dirty, setDirty] = useState(false)
  const [saving, setSaving] = useState(false)
  const [discardOpen, setDiscardOpen] = useState(false)
  const [deleteTarget, setDeleteTarget] = useState<OrgRole | null>(null)

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const [list, perms] = await Promise.all([orgApi.listRoles(org.id), orgApi.permissionCatalog(org.id)])
      setRoles(list)
      setCatalog(perms.permissions)
      setMine(perms.mine)
    } catch (err) {
      toast.error(errorMessage(err, t("roleLoadFailed")))
    } finally {
      setLoading(false)
    }
  }, [org.id, t])

  useEffect(() => { void load() }, [load])

  const open = (role: OrgRole | "new") => {
    setEditing(role)
    setName(role === "new" ? "" : role.name)
    setDescription(role === "new" ? "" : role.description ?? "")
    setPoints(role === "new" ? [] : role.permissions)
    setNameError("")
    setDirty(false)
  }

  const requestClose = () => {
    if (dirty) setDiscardOpen(true)
    else setEditing(null)
  }

  const submit = async () => {
    if (!editing) return
    if (!name.trim()) {
      setNameError(t("roleNameRequired"))
      return
    }
    setSaving(true)
    const body = { name: name.trim(), description: description.trim() || null, permissions: points }
    try {
      if (editing === "new") {
        await orgApi.createRole(org.id, body)
        toast.success(t("customRoleCreated"))
      } else {
        await orgApi.updateRole(org.id, editing.id, body)
        toast.success(t("customRoleUpdated"))
      }
      setEditing(null)
      await load()
      onChanged?.()
    } catch (err) {
      if (err instanceof ApiError && err.errorCode === "org_role_name_taken") {
        setNameError(t("roleNameTaken"))
      } else if (err instanceof ApiError && err.errorCode === "org_role_escalation") {
        toast.error(t("roleEscalation"))
      } else {
        toast.error(errorMessage(err, t("roleSaveFailed")))
      }
    } finally {
      setSaving(false)
    }
  }

  const confirmDelete = async () => {
    if (!deleteTarget) return
    try {
      await orgApi.deleteRole(org.id, deleteTarget.id)
      toast.success(t("customRoleDeleted"))
      await load()
      onChanged?.()
    } catch (err) {
      if (err instanceof ApiError && err.errorCode === "org_role_in_use") toast.error(t("roleInUse"))
      else if (err instanceof ApiError && err.errorCode === "org_role_escalation") toast.error(t("roleEscalation"))
      else toast.error(errorMessage(err, t("roleSaveFailed")))
    } finally {
      setDeleteTarget(null)
    }
  }

  const held = new Set(mine)

  return (
    <div className="space-y-3">
      <div className="flex items-start justify-between gap-3">
        <p className="text-xs text-muted-foreground">{t("rolesDescription")}</p>
        {canManage && (
          <Button size="sm" className="shrink-0" onClick={() => open("new")}>
            <Plus className="mr-1 h-4 w-4" />
            {t("addRole")}
          </Button>
        )}
      </div>

      {loading ? (
        <p className="text-sm text-muted-foreground py-4 text-center">{tc("loading")}</p>
      ) : roles.length === 0 ? (
        <p className="text-sm text-muted-foreground py-4 text-center">{t("noRoles")}</p>
      ) : (
        <div className="space-y-2">
          {roles.map((role) => (
            <div key={role.id} className="flex items-start justify-between gap-2 rounded-md border p-2.5">
              <div className="min-w-0 space-y-1">
                <p className="text-sm font-medium truncate">{role.name}</p>
                {role.description && <p className="text-xs text-muted-foreground">{role.description}</p>}
                <div className="flex flex-wrap gap-1">
                  {role.permissions.map((p) => (
                    <Badge key={p} variant="secondary" className="text-[10px] font-normal">
                      {t(permissionKey(p) as never)}
                    </Badge>
                  ))}
                </div>
              </div>
              <div className="flex items-center gap-2 shrink-0">
                <span className="text-xs text-muted-foreground tabular-nums">
                  {t("roleMemberCount", { count: role.member_count })}
                </span>
                {canManage && (
                  <DropdownMenu>
                    <DropdownMenuTrigger asChild>
                      <Button variant="ghost" size="icon" className="h-7 w-7 p-0">
                        <MoreHorizontal className="h-4 w-4" />
                        <span className="sr-only">{tc("actions")}</span>
                      </Button>
                    </DropdownMenuTrigger>
                    <DropdownMenuContent align="end">
                      <DropdownMenuItem onClick={() => open(role)}>
                        <Pencil className="mr-2 h-4 w-4" />
                        {t("editRole")}
                      </DropdownMenuItem>
                      <DropdownMenuSeparator />
                      <DropdownMenuItem variant="destructive" onClick={() => setDeleteTarget(role)}>
                        <Trash2 className="mr-2 h-4 w-4" />
                        {t("deleteRole")}
                      </DropdownMenuItem>
                    </DropdownMenuContent>
                  </DropdownMenu>
                )}
              </div>
            </div>
          ))}
        </div>
      )}

      <Dialog open={editing !== null} onOpenChange={(v) => { if (!v) requestClose() }}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>{editing === "new" ? t("addRole") : t("editRole")}</DialogTitle>
            <DialogDescription>{t("rolesDescription")}</DialogDescription>
          </DialogHeader>
          <div className="space-y-4 py-2 max-h-[60vh] overflow-y-auto">
            <div className="space-y-1.5">
              <label className="text-sm font-medium">{t("roleName")}</label>
              <Input
                value={name}
                maxLength={100}
                placeholder={t("roleNamePlaceholder")}
                aria-invalid={!!nameError}
                onChange={(e) => { setName(e.target.value); setNameError(""); setDirty(true) }}
              />
              {nameError && <p className="text-sm text-destructive">{nameError}</p>}
            </div>
            <div className="space-y-1.5">
              <label className="text-sm font-medium">{t("roleDescription")}</label>
              <Textarea
                value={description}
                rows={2}
                maxLength={1000}
                className="resize-none"
                onChange={(e) => { setDescription(e.target.value); setDirty(true) }}
              />
            </div>
            <div className="space-y-1.5">
              <label className="text-sm font-medium">{t("rolePermissions")}</label>
              <div className="space-y-1.5">
                {catalog.map((p) => {
                  const canGive = held.has(p)
                  return (
                    <label
                      key={p}
                      className="flex items-center gap-2 text-sm"
                      title={canGive ? undefined : t("permissionNotHeld")}
                    >
                      <Checkbox
                        checked={points.includes(p)}
                        disabled={!canGive}
                        onCheckedChange={(checked) => {
                          setDirty(true)
                          setPoints((prev) =>
                            checked ? catalog.filter((c) => c === p || prev.includes(c)) : prev.filter((c) => c !== p),
                          )
                        }}
                      />
                      <span className={canGive ? "" : "text-muted-foreground"}>{t(permissionKey(p) as never)}</span>
                    </label>
                  )
                })}
              </div>
            </div>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={requestClose} disabled={saving}>{tc("cancel")}</Button>
            <Button onClick={submit} disabled={saving}>{saving ? tc("saving") : tc("save")}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <AlertDialog open={discardOpen} onOpenChange={setDiscardOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("discardTitle")}</AlertDialogTitle>
            <AlertDialogDescription>{t("discardDescription")}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{tc("cancel")}</AlertDialogCancel>
            <AlertDialogAction onClick={() => { setDiscardOpen(false); setEditing(null) }}>
              {t("discardConfirm")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      <AlertDialog open={deleteTarget !== null} onOpenChange={(v) => { if (!v) setDeleteTarget(null) }}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("deleteRoleTitle")}</AlertDialogTitle>
            <AlertDialogDescription>{t("deleteRoleDescription", { name: deleteTarget?.name ?? "" })}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{tc("cancel")}</AlertDialogCancel>
            <AlertDialogAction onClick={confirmDelete}>{tc("delete")}</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}

// ---------------------------------------------------------------------------
// Model limits
// ---------------------------------------------------------------------------

interface ModelLimitsSheetProps {
  open: boolean
  onClose: () => void
  org: UserOrg | null
}

export function OrgModelLimitsSheet({ open, onClose, org }: ModelLimitsSheetProps) {
  const t = useTranslations("organizations")
  const tc = useTranslations("common")
  const {
    units,
    ready: unitsReady,
    failed: unitsFailed,
    reload: reloadUnits,
  } = useOrgUnits(org?.id ?? null, open)
  const enabled = !!org?.model_limits_enabled
  const [models, setModels] = useState<OrgModelLimit[]>([])
  const [loading, setLoading] = useState(false)
  const [editing, setEditing] = useState<OrgModelLimit | null>(null)
  const [selection, setSelection] = useState<string[]>([])
  const [dirty, setDirty] = useState(false)
  const [saving, setSaving] = useState(false)
  const [discardOpen, setDiscardOpen] = useState(false)

  const load = useCallback(async () => {
    if (!org) return
    setLoading(true)
    try {
      setModels(await orgApi.listModelLimits(org.id))
    } catch (err) {
      toast.error(errorMessage(err, t("modelLimitsLoadFailed")))
    } finally {
      setLoading(false)
    }
  }, [org, t])

  useEffect(() => { if (open) void load() }, [open, load])

  const requestClose = () => {
    if (dirty) setDiscardOpen(true)
    else setEditing(null)
  }

  const save = async () => {
    if (!org || !editing) return
    setSaving(true)
    try {
      await orgApi.setModelLimit(org.id, editing.model_config_id, selection)
      toast.success(t("modelLimitSaved"))
      setEditing(null)
      await load()
    } catch (err) {
      toast.error(errorMessage(err, t("modelLimitFailed")))
    } finally {
      setSaving(false)
    }
  }

  return (
    <>
      <Sheet open={open} onOpenChange={(v) => { if (!v) onClose() }}>
        <SheetContent className="w-full sm:max-w-lg flex flex-col">
          <SheetHeader className="shrink-0">
            <SheetTitle>{t("modelLimitsTitle")}</SheetTitle>
            <SheetDescription>{t("modelLimitsDescription")}</SheetDescription>
          </SheetHeader>
          <div className="flex-1 overflow-y-auto px-4 pb-6">
            {!enabled && (
              <div className="mb-3 rounded-md border border-amber-400/40 bg-amber-500/5 p-3">
                <p className="text-sm text-amber-600 dark:text-amber-400">{t("modelLimitsOff")}</p>
              </div>
            )}
            {loading ? (
              <p className="text-sm text-muted-foreground py-4 text-center">{tc("loading")}</p>
            ) : models.length === 0 ? (
              <p className="text-sm text-muted-foreground py-4 text-center">{t("noModels")}</p>
            ) : (
              <table className="w-full text-sm">
                <thead>
                  <tr className="border-b">
                    <th className="py-2 text-left font-medium text-muted-foreground">{t("modelLimits")}</th>
                    <th className="py-2 text-left font-medium text-muted-foreground">{t("publishScopeLabel")}</th>
                    <th className="py-2 text-right font-medium text-muted-foreground">{tc("actions")}</th>
                  </tr>
                </thead>
                <tbody>
                  {models.map((m) => (
                    <tr key={m.model_config_id} className="border-b last:border-0">
                      <td className="py-2 pr-2">
                        <p className="truncate">{m.name}</p>
                        <p className="text-xs text-muted-foreground truncate">{m.model_name}</p>
                      </td>
                      <td className="py-2 pr-2 text-muted-foreground">
                        {m.unit_ids.length === 0
                          ? t("modelLimitWholeOrg")
                          : t("modelLimitDepartments", { count: m.unit_ids.length })}
                      </td>
                      <td className="py-2 text-right">
                        {enabled && (
                        <DropdownMenu>
                          <DropdownMenuTrigger asChild>
                            <Button variant="ghost" size="icon" className="h-7 w-7 p-0">
                              <MoreHorizontal className="h-4 w-4" />
                              <span className="sr-only">{tc("actions")}</span>
                            </Button>
                          </DropdownMenuTrigger>
                          <DropdownMenuContent align="end">
                            <DropdownMenuItem
                              onClick={() => { setEditing(m); setSelection(m.unit_ids); setDirty(false) }}
                            >
                              <Pencil className="mr-2 h-4 w-4" />
                              {t("editModelLimit")}
                            </DropdownMenuItem>
                          </DropdownMenuContent>
                        </DropdownMenu>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        </SheetContent>
      </Sheet>

      <Dialog open={editing !== null} onOpenChange={(v) => { if (!v) requestClose() }}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>{t("modelLimitDialogTitle", { name: editing?.name ?? "" })}</DialogTitle>
            <DialogDescription>{t("modelLimitDialogDescription")}</DialogDescription>
          </DialogHeader>
          <div className="py-2">
            {!unitsReady ? (
              <UnitsPending failed={unitsFailed} onRetry={() => void reloadUnits()} />
            ) : units.length === 0 ? (
              <p className="text-sm text-muted-foreground">{t("needDepartmentsFirst")}</p>
            ) : (
              <UnitChecklist units={units} value={selection} onChange={(ids) => { setSelection(ids); setDirty(true) }} />
            )}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={requestClose} disabled={saving}>{tc("cancel")}</Button>
            <Button onClick={save} disabled={saving || !unitsReady}>{saving ? tc("saving") : tc("save")}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <AlertDialog open={discardOpen} onOpenChange={setDiscardOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("discardTitle")}</AlertDialogTitle>
            <AlertDialogDescription>{t("discardDescription")}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{tc("cancel")}</AlertDialogCancel>
            <AlertDialogAction onClick={() => { setDiscardOpen(false); setEditing(null) }}>
              {t("discardConfirm")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  )
}
