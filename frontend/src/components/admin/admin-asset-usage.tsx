"use client"

import { useTranslations } from "next-intl"

import { AssetUsagePanel } from "@/components/usage/asset-usage-panel"

/** Reuse numbers of every shared asset on the platform. */
export function AdminAssetUsage() {
  const t = useTranslations("assetUsage")

  return (
    <div className="space-y-4">
      <div>
        <h2 className="text-base font-semibold">{t("title")}</h2>
        <p className="text-sm text-muted-foreground">{t("subtitle")}</p>
      </div>
      <AssetUsagePanel endpoint="/api/admin/asset-usage" syncToUrl />
    </div>
  )
}
