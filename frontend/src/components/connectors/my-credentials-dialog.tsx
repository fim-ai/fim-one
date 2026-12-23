"use client"

import { useState } from "react"
import { useTranslations } from "next-intl"
import { MyCredentialsForm } from "@/components/connectors/my-credentials-form"
import { OAuthAuthorizationPanel } from "@/components/oauth/oauth-authorization-panel"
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
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import type { ConnectorResponse } from "@/types/connector"

interface MyCredentialsDialogProps {
  connector: ConnectorResponse
  open: boolean
  onOpenChange: (open: boolean) => void
}

/**
 * Where somebody who subscribes to a connector gives their own credential:
 * its page is the owner's only.
 */
export function MyCredentialsDialog({ connector, open, onOpenChange }: MyCredentialsDialogProps) {
  const t = useTranslations("connectors")
  const tc = useTranslations("common")
  const [dirty, setDirty] = useState(false)
  const [confirmOpen, setConfirmOpen] = useState(false)

  const handleOpenChange = (next: boolean) => {
    if (!next && dirty) {
      setConfirmOpen(true)
      return
    }
    onOpenChange(next)
  }

  return (
    <>
      <Dialog open={open} onOpenChange={handleOpenChange}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>{t("myCredentials")}</DialogTitle>
            <DialogDescription>{connector.name}</DialogDescription>
          </DialogHeader>
          {connector.auth_type === "oauth2" ? (
            <OAuthAuthorizationPanel resourceType="connector" resourceId={connector.id} name={connector.name} />
          ) : (
            <MyCredentialsForm connector={connector} onDirtyChange={setDirty} />
          )}
        </DialogContent>
      </Dialog>

      <AlertDialog open={confirmOpen} onOpenChange={setConfirmOpen}>
        <AlertDialogContent className="sm:max-w-sm">
          <AlertDialogHeader>
            <AlertDialogTitle>{tc("unsavedChangesTitle")}</AlertDialogTitle>
            <AlertDialogDescription>{tc("unsavedChanges")}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{tc("keepEditing")}</AlertDialogCancel>
            <AlertDialogAction
              onClick={() => {
                setDirty(false)
                onOpenChange(false)
              }}
            >
              {tc("discardChanges")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  )
}
