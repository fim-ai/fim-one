"use client"

import { useEffect, useState } from "react"
import { useTranslations } from "next-intl"
import { Building2, Loader2 } from "lucide-react"
import { toast } from "sonner"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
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
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { UnitChecklist, UnitsPending, useOrgUnits } from "@/components/settings/org-structure"
import { agentApi, orgApi, orgCan, type UserOrg } from "@/lib/api"
import { MARKET_ORG_ID } from "@/lib/constants"
import { getErrorMessage } from "@/lib/error-utils"
import type { AgentResponse } from "@/types/agent"

interface CopyToOrgDialogProps {
  /** The agent to copy; `null` closes the dialog. */
  agent: AgentResponse | null
  onClose: () => void
  onCopied: (copy: AgentResponse) => void
}

/**
 * The organizations an agent can be copied into: those where the caller may
 * publish, other than the Market and the one the agent is in.
 */
export function copyTargets(orgs: UserOrg[], agent: AgentResponse): UserOrg[] {
  return orgs.filter(
    (o) => o.id !== MARKET_ORG_ID && o.id !== agent.org_id && orgCan(o, "resources.publish"),
  )
}

export function CopyToOrgDialog({ agent, onClose, onCopied }: CopyToOrgDialogProps) {
  const t = useTranslations("agents.copyToOrg")
  const ta = useTranslations("agents")
  const to = useTranslations("organizations")
  const tc = useTranslations("common")
  const tError = useTranslations("errors")
  const [orgs, setOrgs] = useState<UserOrg[]>([])
  const [isLoading, setIsLoading] = useState(false)
  const [orgId, setOrgId] = useState("")
  const [name, setName] = useState("")
  const [isCopying, setIsCopying] = useState(false)
  const [unitIds, setUnitIds] = useState<string[]>([])
  const [confirmDiscard, setConfirmDiscard] = useState(false)
  const {
    units,
    ready: unitsReady,
    failed: unitsFailed,
    reload: reloadUnits,
  } = useOrgUnits(agent && orgId ? orgId : null, agent !== null && orgId !== "")

  // A department choice belongs to one organization.
  useEffect(() => {
    setUnitIds([])
  }, [orgId])

  const dirty = agent !== null && (name !== agent.name || unitIds.length > 0)
  const requestClose = () => {
    if (isCopying) return
    if (dirty) setConfirmDiscard(true)
    else onClose()
  }

  useEffect(() => {
    if (!agent) return
    setName(agent.name)
    setOrgId("")
    setIsLoading(true)
    orgApi
      .list()
      .then((all) => {
        const targets = copyTargets(all, agent)
        setOrgs(targets)
        if (targets.length > 0) setOrgId(targets[0].id)
      })
      .catch((err) => {
        setOrgs([])
        toast.error(getErrorMessage(err, tError))
      })
      .finally(() => setIsLoading(false))
  }, [agent, tError])

  const selected = orgs.find((o) => o.id === orgId)

  const confirm = async () => {
    if (!agent || !orgId) return
    setIsCopying(true)
    try {
      const copy = await agentApi.copyToOrg(agent.id, {
        org_id: orgId,
        ...(name.trim() && name.trim() !== agent.name ? { name: name.trim() } : {}),
        ...(unitIds.length > 0 ? { unit_ids: unitIds } : {}),
      })
      toast.success(t("success", { org: selected?.name ?? "" }))
      onCopied(copy)
      onClose()
    } catch (err) {
      toast.error(t("failed", { message: getErrorMessage(err, tError) }))
    } finally {
      setIsCopying(false)
    }
  }

  return (
    <>
    <Dialog open={agent !== null} onOpenChange={(o) => { if (!o) requestClose() }}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <Building2 className="h-4 w-4" />
            {t("title")}
          </DialogTitle>
          <DialogDescription>{t("description")}</DialogDescription>
        </DialogHeader>
        {isLoading ? (
          <div className="flex justify-center py-4">
            <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" />
          </div>
        ) : orgs.length === 0 ? (
          <p className="text-sm text-muted-foreground">{t("noOrgs")}</p>
        ) : (
          <div className="space-y-3">
            <div className="space-y-1.5">
              <Label>{t("orgLabel")}</Label>
              <Select value={orgId} onValueChange={setOrgId}>
                <SelectTrigger className="w-full">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {orgs.map((o) => (
                    <SelectItem key={o.id} value={o.id}>
                      {o.icon ? `${o.icon} ` : ""}
                      {o.name}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              {selected?.review_agents && (
                <p className="text-xs text-muted-foreground">{t("requiresReview")}</p>
              )}
            </div>
            {orgId && !unitsReady && (
              <UnitsPending failed={unitsFailed} onRetry={() => void reloadUnits()} />
            )}
            {unitsReady && units.length > 0 && (
              <div className="space-y-1.5">
                <Label>{to("publishScopeLabel")}</Label>
                <p className="text-xs text-muted-foreground">
                  {unitIds.length === 0 ? to("publishScopeWholeOrg") : to("publishScopeHint")}
                </p>
                <UnitChecklist units={units} value={unitIds} onChange={setUnitIds} />
              </div>
            )}
            <div className="space-y-1.5">
              <Label htmlFor="copy-agent-name">{t("nameLabel")}</Label>
              <Input
                id="copy-agent-name"
                value={name}
                maxLength={200}
                onChange={(e) => setName(e.target.value)}
              />
            </div>
          </div>
        )}
        <DialogFooter>
          <Button variant="ghost" onClick={requestClose} disabled={isCopying}>
            {tc("cancel")}
          </Button>
          {/* No department chosen means the whole organization, so the choice must be on screen first. */}
          <Button onClick={confirm} disabled={isCopying || !orgId || orgs.length === 0 || !unitsReady}>
            {isCopying && <Loader2 className="h-4 w-4 animate-spin" />}
            {t("confirm")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
    <AlertDialog open={confirmDiscard} onOpenChange={setConfirmDiscard}>
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>{ta("unsavedChangesTitle")}</AlertDialogTitle>
          <AlertDialogDescription>{ta("unsavedChangesDescription")}</AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel>{ta("stay")}</AlertDialogCancel>
          <AlertDialogAction
            onClick={() => {
              setConfirmDiscard(false)
              onClose()
            }}
          >
            {ta("discardAndLeave")}
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
    </>
  )
}
