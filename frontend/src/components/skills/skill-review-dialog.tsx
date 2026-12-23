"use client"

import { useEffect, useState } from "react"
import { useTranslations } from "next-intl"
import { Download, Loader2 } from "lucide-react"
import { toast } from "sonner"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { skillApi } from "@/lib/api"
import { getErrorMessage } from "@/lib/error-utils"
import type { SkillFile, SkillReviewView } from "@/types/skill"

interface SkillReviewDialogProps {
  skillId: string | null
  onOpenChange: (open: boolean) => void
}

/** A reviewer's view of a skill: instructions, attached files and any rolled-out version. */
export function SkillReviewDialog({ skillId, onOpenChange }: SkillReviewDialogProps) {
  const t = useTranslations("skills.review")
  const tError = useTranslations("errors")
  const [view, setView] = useState<SkillReviewView | null>(null)

  useEffect(() => {
    setView(null)
    if (!skillId) return
    let cancelled = false
    skillApi
      .getForReview(skillId)
      .then((v) => { if (!cancelled) setView(v) })
      .catch((err) => { if (!cancelled) toast.error(getErrorMessage(err, tError)) })
    return () => { cancelled = true }
  }, [skillId, tError])

  const download = async (file: SkillFile, version?: number) => {
    if (!skillId) return
    try {
      const blob = await skillApi.downloadFile(skillId, file.path, version)
      const url = URL.createObjectURL(blob)
      const a = document.createElement("a")
      a.href = url
      a.download = file.path.split("/").pop() || "file"
      document.body.appendChild(a)
      a.click()
      document.body.removeChild(a)
      URL.revokeObjectURL(url)
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
    }
  }

  const canaryFiles = (view?.canary?.snapshot?.files as SkillFile[] | null | undefined) ?? []

  return (
    <Dialog open={skillId !== null} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-3xl max-h-[85vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle>{view ? view.name : t("title")}</DialogTitle>
          <DialogDescription>{view?.description || t("description")}</DialogDescription>
        </DialogHeader>
        {!view ? (
          <div className="flex justify-center py-8">
            <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" />
          </div>
        ) : (
          <div className="space-y-4 text-sm">
            <section className="space-y-1.5">
              <h4 className="font-medium">{t("instructions")}</h4>
              <pre className="whitespace-pre-wrap break-words rounded border border-border bg-muted/30 p-3 text-xs">
                {view.content}
              </pre>
            </section>
            <FileList title={t("files")} empty={t("noFiles")} files={view.files ?? []} onDownload={(f) => download(f)} downloadLabel={t("download")} />
            {view.canary && (
              <section className="space-y-1.5">
                <h4 className="font-medium">
                  {t("canary", { number: view.canary.version_number, percent: view.canary.percent })}
                </h4>
                <pre className="whitespace-pre-wrap break-words rounded border border-border bg-muted/30 p-3 text-xs">
                  {String(view.canary.snapshot.content ?? "")}
                </pre>
                <FileList
                  title={t("files")}
                  empty={t("noFiles")}
                  files={canaryFiles}
                  onDownload={(f) => download(f, view.canary?.version_number)}
                  downloadLabel={t("download")}
                />
              </section>
            )}
          </div>
        )}
      </DialogContent>
    </Dialog>
  )
}

function FileList({
  title,
  empty,
  files,
  onDownload,
  downloadLabel,
}: {
  title: string
  empty: string
  files: SkillFile[]
  onDownload: (file: SkillFile) => void
  downloadLabel: string
}) {
  return (
    <section className="space-y-1.5">
      <h4 className="font-medium">{title}</h4>
      {files.length === 0 ? (
        <p className="text-xs text-muted-foreground">{empty}</p>
      ) : (
        <ul className="divide-y divide-border/60 rounded border border-border">
          {files.map((f) => (
            <li key={f.path} className="flex items-center gap-2 px-3 py-1.5">
              <span className="flex-1 truncate font-mono text-xs">{f.path}</span>
              <span className="text-xs text-muted-foreground tabular-nums">{f.size} B</span>
              <Button size="sm" variant="ghost" className="h-7 gap-1 text-xs" onClick={() => onDownload(f)}>
                <Download className="h-3.5 w-3.5" />
                {downloadLabel}
              </Button>
            </li>
          ))}
        </ul>
      )}
    </section>
  )
}
