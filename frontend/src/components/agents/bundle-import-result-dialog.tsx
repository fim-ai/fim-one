"use client"

import Link from "next/link"
import { useTranslations } from "next-intl"

import { Badge } from "@/components/ui/badge"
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
  type BundleImportResult,
  type BundleImportWarning,
  bundleNeedsLabelKey,
  bundleTypeLabelKey,
  bundleWarningKey,
  importedAssetHref,
} from "@/lib/asset-bundle"

interface BundleImportResultDialogProps {
  result: BundleImportResult | null
  onClose: () => void
}

/** What an imported bundle created, and what each asset still needs. */
export function BundleImportResultDialog({ result, onClose }: BundleImportResultDialogProps) {
  const t = useTranslations("assetBundle")
  const tc = useTranslations("common")

  const typeLabel = (type: string): string => {
    const key = bundleTypeLabelKey(type)
    return key ? t(key) : type
  }
  const needsLabel = (name: string): string => {
    const key = bundleNeedsLabelKey(name)
    return key ? t(key) : t("needsOther", { name })
  }
  const warningText = (warning: BundleImportWarning): string => {
    const key = bundleWarningKey(warning)
    if (key === "warningOther") return t(key, { code: warning.code })
    const args = warning.args ?? {}
    return t(key, {
      skill: args.skill ?? "",
      workflow: args.workflow ?? "",
      node: args.node ?? "",
      name: args.name ?? "",
      type: typeLabel(args.type ?? ""),
    })
  }

  return (
    <Dialog open={result !== null} onOpenChange={(next) => { if (!next) onClose() }}>
      <DialogContent className="sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle>{t("resultTitle")}</DialogTitle>
          <DialogDescription>{t("resultDescription")}</DialogDescription>
        </DialogHeader>

        {result && (
          <div className="space-y-4 max-h-[60vh] overflow-y-auto">
            <div className="rounded-md border border-border overflow-x-auto">
              <table className="w-full text-sm">
                <thead>
                  <tr className="border-b border-border bg-muted/40">
                    <th className="px-4 py-2 text-left font-medium text-muted-foreground">{t("colAsset")}</th>
                    <th className="px-4 py-2 text-left font-medium text-muted-foreground">{t("colType")}</th>
                    <th className="px-4 py-2 text-left font-medium text-muted-foreground">{t("colToConfigure")}</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-border">
                  {result.created.map((asset) => (
                    <tr key={`${asset.type}:${asset.id}`}>
                      <td className="px-4 py-2">
                        <Link
                          href={importedAssetHref(asset)}
                          className="font-medium text-foreground underline-offset-4 hover:underline"
                          onClick={onClose}
                        >
                          {asset.name}
                        </Link>
                        {asset.renamed_from && (
                          <p className="text-xs text-muted-foreground">
                            {t("renamedFrom", { name: asset.renamed_from })}
                          </p>
                        )}
                      </td>
                      <td className="px-4 py-2 text-muted-foreground">{typeLabel(asset.type)}</td>
                      <td className="px-4 py-2">
                        {asset.needs_configuration.length === 0 ? (
                          <span className="text-muted-foreground">{t("nothingToConfigure")}</span>
                        ) : (
                          <div className="flex flex-wrap gap-1">
                            {asset.needs_configuration.map((name) => (
                              <Badge
                                key={name}
                                variant="outline"
                                className="border-amber-500/40 text-amber-600 dark:text-amber-400"
                              >
                                {needsLabel(name)}
                              </Badge>
                            ))}
                          </div>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            {result.created.some((asset) => (asset.cut ?? []).length > 0) && (
              <div className="space-y-1">
                <p className="text-sm font-medium">{t("cutTitle")}</p>
                <p className="text-xs text-muted-foreground">{t("cutDescription")}</p>
                <ul className="space-y-2 text-sm">
                  {result.created
                    .filter((asset) => (asset.cut ?? []).length > 0)
                    .map((asset) => (
                      <li key={`cut:${asset.type}:${asset.id}`}>
                        <span className="font-medium">{asset.name}</span>
                        <span className="text-muted-foreground"> · {typeLabel(asset.type)}</span>
                        <ul className="mt-0.5 list-disc pl-5 font-mono text-xs text-muted-foreground break-all">
                          {(asset.cut ?? []).map((path) => (
                            <li key={path}>{path}</li>
                          ))}
                        </ul>
                      </li>
                    ))}
                </ul>
              </div>
            )}

            {result.warnings.length > 0 && (
              <div className="space-y-1">
                <p className="text-sm font-medium">{t("warningsTitle")}</p>
                <ul className="list-disc space-y-1 pl-5 text-sm text-muted-foreground">
                  {result.warnings.map((warning, index) => (
                    <li key={index}>{warningText(warning)}</li>
                  ))}
                </ul>
              </div>
            )}

            {result.omitted.length > 0 && (
              <div className="space-y-1">
                <p className="text-sm font-medium">{t("omittedTitle")}</p>
                <p className="text-xs text-muted-foreground">{t("omittedDescription")}</p>
                <ul className="list-disc space-y-1 pl-5 text-sm text-muted-foreground">
                  {result.omitted.map((asset, index) => (
                    <li key={index}>
                      {asset.name
                        ? t("omittedNamed", { type: typeLabel(asset.type), name: asset.name })
                        : t("omittedUnnamed", { type: typeLabel(asset.type) })}
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </div>
        )}

        <DialogFooter>
          <Button variant="ghost" onClick={onClose}>{tc("close")}</Button>
          {result && (
            <Button asChild>
              <Link href={`/agents/${result.agent_id}`} onClick={onClose}>{t("openAgent")}</Link>
            </Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
