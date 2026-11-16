"use client"

import { useTranslations } from "next-intl"
import { Input } from "@/components/ui/input"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { InsertVariableBar, OutputVariableField, SectionHeader } from "./fields"
import { HeldStepSection } from "./held-step"
import { formForNodeType } from "./registry"
import type { NodeFormProps } from "./types"

/** Limits of the step; mirror `core/workflow/limits.py`. */
export const BATCH_MAX_ITEMS = 100
export const BATCH_MAX_CONCURRENCY = 5

export function IterationForm({ nodeId, data, setField, otherNodes }: NodeFormProps<"iteration">) {
  const t = useTranslations("workflows")
  return (
    <div className="space-y-3">
      <SectionHeader label={t("configSectionBatchList")} />
      <div className="space-y-1.5">
        <label className="text-xs font-medium">{t("configBatchItems")}</label>
        <Input
          className="h-7 text-xs"
          placeholder={t("configBatchItemsPlaceholder")}
          value={data.items ?? ""}
          onChange={(e) => setField("items", e.target.value)}
        />
        <InsertVariableBar otherNodes={otherNodes} onInsert={(ref) => setField("items", ref)} />
        <p className="text-[10px] text-muted-foreground/60">
          {t("configBatchItemsHint", { max: BATCH_MAX_ITEMS })}
        </p>
      </div>

      <div className="grid grid-cols-2 gap-2">
        <div className="space-y-1.5">
          <label className="text-xs font-medium">{t("configBatchConcurrency")}</label>
          <Input
            className="h-7 text-xs"
            type="number"
            min={1}
            max={BATCH_MAX_CONCURRENCY}
            placeholder="1"
            value={data.concurrency ?? ""}
            onChange={(e) => {
              const value = Math.floor(Number(e.target.value))
              setField(
                "concurrency",
                e.target.value && value >= 1 ? Math.min(value, BATCH_MAX_CONCURRENCY) : undefined,
              )
            }}
          />
        </div>
        <div className="space-y-1.5">
          <label className="text-xs font-medium">{t("configBatchOnItemError")}</label>
          <Select
            value={data.on_item_error ?? "stop"}
            onValueChange={(v) => setField("on_item_error", v as "stop" | "skip")}
          >
            <SelectTrigger className="w-full h-7 text-xs" data-testid="batch-on-item-error">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="stop">{t("configBatchOnItemError_stop")}</SelectItem>
              <SelectItem value="skip">{t("configBatchOnItemError_skip")}</SelectItem>
            </SelectContent>
          </Select>
        </div>
      </div>
      <p className="text-[10px] text-muted-foreground/60">
        {t("configBatchConcurrencyHint", { max: BATCH_MAX_CONCURRENCY })}
      </p>

      <HeldStepSection
        nodeId={nodeId}
        step={data.step}
        onChange={(step) => setField("step", step)}
        otherNodes={otherNodes}
        hint={t("configBatchStepHint")}
        formFor={formForNodeType}
      />

      <OutputVariableField
        value={data.output_variable}
        onChange={(v) => setField("output_variable", v)}
      />
    </div>
  )
}
