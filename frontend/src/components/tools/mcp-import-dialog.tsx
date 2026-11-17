"use client"

import { useRef, useState } from "react"
import { useTranslations } from "next-intl"
import { FileUp, Loader2 } from "lucide-react"
import { toast } from "sonner"
import { Button } from "@/components/ui/button"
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
import { Textarea } from "@/components/ui/textarea"
import { mcpServerApi } from "@/lib/api"
import { getErrorMessage } from "@/lib/error-utils"
import type { MCPServerResponse } from "@/types/mcp-server"

interface MCPImportDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  onImported: (servers: MCPServerResponse[]) => void
}

/** Paste or upload an MCP server list; the servers are created switched off. */
export function MCPImportDialog({ open, onOpenChange, onImported }: MCPImportDialogProps) {
  const t = useTranslations("tools")
  const tc = useTranslations("common")
  const tError = useTranslations("errors")
  const fileRef = useRef<HTMLInputElement>(null)
  const [text, setText] = useState("")
  const [error, setError] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)
  const [confirmClose, setConfirmClose] = useState(false)
  const [skipped, setSkipped] = useState<Array<{ name: string; reason: string }>>([])

  const reset = () => {
    setText("")
    setError(null)
    setSkipped([])
  }

  const handleOpenChange = (next: boolean) => {
    if (!next && text.trim() && !saving) {
      setConfirmClose(true)
      return
    }
    if (!next) reset()
    onOpenChange(next)
  }

  const onFile = async (event: React.ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0]
    if (!file) return
    setText(await file.text())
    setError(null)
    if (fileRef.current) fileRef.current.value = ""
  }

  const submit = async () => {
    let document: unknown
    try {
      document = JSON.parse(text)
    } catch {
      setError(t("importListInvalid"))
      return
    }
    setSaving(true)
    try {
      const result = await mcpServerApi.importList(document)
      onImported(result.created)
      if (result.created.length > 0) {
        toast.success(t("importListResult", { count: result.created.length }))
      }
      if (result.skipped.length > 0) {
        // Keep the dialog open and say what was left out.
        setSkipped(result.skipped)
        setText("")
      } else {
        reset()
        onOpenChange(false)
      }
      if (result.created.length === 0 && result.skipped.length === 0) {
        toast.error(t("importListNothing"))
      }
    } catch (err) {
      toast.error(getErrorMessage(err, tError))
    } finally {
      setSaving(false)
    }
  }

  return (
    <>
      <Dialog open={open} onOpenChange={handleOpenChange}>
        <DialogContent className="sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>{t("importListTitle")}</DialogTitle>
            <DialogDescription>{t("importListDescription")}</DialogDescription>
          </DialogHeader>
          <div className="grid gap-2">
            <Textarea
              rows={10}
              className="font-mono text-xs"
              placeholder={t("importListPlaceholder")}
              value={text}
              onChange={(e) => {
                setText(e.target.value)
                setError(null)
              }}
              aria-invalid={!!error}
            />
            {error && <p className="text-sm text-destructive">{error}</p>}
            <input
              ref={fileRef}
              type="file"
              accept="application/json,.json"
              className="hidden"
              onChange={onFile}
            />
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="w-fit gap-1.5"
              onClick={() => fileRef.current?.click()}
            >
              <FileUp className="h-3.5 w-3.5" />
              {t("importListFile")}
            </Button>
            {skipped.length > 0 && (
              <div className="rounded-md border border-amber-500/20 bg-amber-500/10 px-3 py-2 text-xs text-amber-700 dark:text-amber-400">
                <p className="font-medium">{t("importListSkipped")}</p>
                <ul className="mt-1 list-disc pl-4">
                  {skipped.map((item, idx) => (
                    <li key={idx}>
                      {item.name || "—"}: <span className="font-mono">{item.reason}</span>
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </div>
          <DialogFooter>
            <Button variant="ghost" onClick={() => handleOpenChange(false)} disabled={saving}>
              {tc("cancel")}
            </Button>
            <Button onClick={submit} disabled={!text.trim() || saving}>
              {saving && <Loader2 className="mr-1.5 h-4 w-4 animate-spin" />}
              {t("importListSubmit")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <AlertDialog open={confirmClose} onOpenChange={setConfirmClose}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("discardUnsavedTitle")}</AlertDialogTitle>
            <AlertDialogDescription>{t("discardUnsavedDescription")}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{tc("keepEditing")}</AlertDialogCancel>
            <AlertDialogAction
              onClick={() => {
                setConfirmClose(false)
                reset()
                onOpenChange(false)
              }}
              className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
            >
              {t("discardAndClose")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  )
}
