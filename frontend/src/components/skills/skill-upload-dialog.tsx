"use client"

import { useState } from "react"
import { useTranslations } from "next-intl"
import { Loader2, Upload } from "lucide-react"
import { toast } from "sonner"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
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
import { ApiError, skillApi } from "@/lib/api"
import { getErrorMessage } from "@/lib/error-utils"
import type { SkillResponse } from "@/types/skill"

interface SkillUploadDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  /** Set: upload a new version of this skill; unset: create a skill. */
  skill?: SkillResponse | null
  onUploaded: (skill: SkillResponse) => void
}

/** Upload a zip package (SKILL.md with name and description, plus files). */
export function SkillUploadDialog({ open, onOpenChange, skill, onUploaded }: SkillUploadDialogProps) {
  const t = useTranslations("skills.upload")
  const tc = useTranslations("common")
  const tError = useTranslations("errors")
  const [file, setFile] = useState<File | null>(null)
  const [activate, setActivate] = useState(true)
  const [fileError, setFileError] = useState<string | null>(null)
  const [isUploading, setIsUploading] = useState(false)
  const [confirmClose, setConfirmClose] = useState(false)

  const reset = () => {
    setFile(null)
    setActivate(true)
    setFileError(null)
  }

  const close = () => {
    reset()
    onOpenChange(false)
  }

  const requestClose = (next: boolean) => {
    if (next) return onOpenChange(true)
    if (isUploading) return
    if (file) setConfirmClose(true)
    else close()
  }

  const submit = async () => {
    if (!file) {
      setFileError(t("fileRequired"))
      return
    }
    setIsUploading(true)
    try {
      const result = skill
        ? await skillApi.uploadVersion(skill.id, file, activate)
        : await skillApi.uploadPackage(file)
      toast.success(skill ? t("versionUploaded") : t("skillUploaded", { name: result.name }))
      onUploaded(result)
      close()
    } catch (err) {
      // A refused package is about the chosen file: shown under it.
      if (err instanceof ApiError && err.status === 400) {
        setFileError(t("invalid", { reason: err.message }))
      } else {
        toast.error(getErrorMessage(err, tError))
      }
    } finally {
      setIsUploading(false)
    }
  }

  return (
    <>
      <Dialog open={open} onOpenChange={requestClose}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>{skill ? t("versionTitle", { name: skill.name }) : t("title")}</DialogTitle>
            <DialogDescription>{t("description")}</DialogDescription>
          </DialogHeader>
          <div className="space-y-4">
            <div className="space-y-1.5">
              <Label htmlFor="skill-package-file">{t("fileLabel")}</Label>
              <Input
                id="skill-package-file"
                type="file"
                accept=".zip,application/zip"
                aria-invalid={!!fileError}
                onChange={(e) => {
                  setFile(e.target.files?.[0] ?? null)
                  setFileError(null)
                }}
              />
              {fileError ? (
                <p className="text-sm text-destructive">{fileError}</p>
              ) : (
                <p className="text-xs text-muted-foreground">{t("fileHint")}</p>
              )}
            </div>
            {skill && (
              <div className="flex items-start gap-2">
                <Checkbox
                  id="skill-package-activate"
                  checked={activate}
                  onCheckedChange={(v) => setActivate(v === true)}
                />
                <div className="space-y-0.5">
                  <Label htmlFor="skill-package-activate">{t("activate")}</Label>
                  <p className="text-xs text-muted-foreground">{t("activateHint")}</p>
                </div>
              </div>
            )}
          </div>
          <DialogFooter>
            <Button variant="ghost" disabled={isUploading} onClick={() => requestClose(false)}>
              {tc("cancel")}
            </Button>
            <Button disabled={isUploading} onClick={submit} className="gap-1.5">
              {isUploading ? <Loader2 className="h-4 w-4 animate-spin" /> : <Upload className="h-4 w-4" />}
              {t("submit")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <AlertDialog open={confirmClose} onOpenChange={setConfirmClose}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("discardTitle")}</AlertDialogTitle>
            <AlertDialogDescription>{t("discardDescription")}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{tc("cancel")}</AlertDialogCancel>
            <AlertDialogAction
              onClick={() => {
                setConfirmClose(false)
                close()
              }}
            >
              {t("discard")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  )
}
