"use client"

import { useTranslations } from "next-intl"
import { Input } from "@/components/ui/input"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Textarea } from "@/components/ui/textarea"
import { InsertVariableBar, OutputVariableField, SectionHeader } from "./fields"
import type { NodeFormProps } from "./types"

export const TEXT_OPERATIONS = [
  "template",
  "split",
  "join",
  "replace",
  "truncate",
  "json_parse",
] as const
type TextOperation = (typeof TEXT_OPERATIONS)[number]

/** Longest text the step handles; mirrors `TEXT_MAX_CHARS` in core/workflow/limits.py. */
export const TEXT_MAX_CHARS = 1_000_000

export function TextProcessForm({ data, setField, otherNodes }: NodeFormProps<"textProcess">) {
  const t = useTranslations("workflows")
  const operation = (data.operation ?? "template") as TextOperation

  return (
    <div className="space-y-3">
      <SectionHeader label={t("configSectionText")} />
      <div className="space-y-1.5">
        <label className="text-xs font-medium">{t("configTextOperation")}</label>
        <Select value={operation} onValueChange={(v) => setField("operation", v as TextOperation)}>
          <SelectTrigger className="w-full h-7 text-xs" data-testid="text-operation">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {TEXT_OPERATIONS.map((op) => (
              <SelectItem key={op} value={op}>
                {t(`configTextOperation_${op}`)}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <p className="text-[10px] text-muted-foreground/60">
          {t(`configTextOperationHint_${operation}`)}
        </p>
      </div>

      <div className="space-y-1.5">
        <label className="text-xs font-medium">{t("configTextInput")}</label>
        <Textarea
          className="text-xs resize-none"
          rows={operation === "template" ? 6 : 3}
          placeholder={t("configTextInputPlaceholder")}
          value={data.input ?? ""}
          onChange={(e) => setField("input", e.target.value)}
        />
        <InsertVariableBar
          otherNodes={otherNodes}
          onInsert={(ref) => setField("input", (data.input ?? "") + ref)}
        />
      </div>

      {(operation === "split" || operation === "join") && (
        <div className="space-y-1.5">
          <label className="text-xs font-medium">{t("configTextSeparator")}</label>
          <Input
            className="h-7 text-xs font-mono"
            placeholder="\n"
            value={data.separator ?? ""}
            onChange={(e) => setField("separator", e.target.value)}
          />
          <p className="text-[10px] text-muted-foreground/60">{t("configTextSeparatorHint")}</p>
        </div>
      )}

      {operation === "replace" && (
        <div className="grid grid-cols-2 gap-2">
          <div className="space-y-1.5">
            <label className="text-xs font-medium">{t("configTextSearch")}</label>
            <Input
              className="h-7 text-xs"
              aria-label={t("configTextSearch")}
              value={data.search ?? ""}
              onChange={(e) => setField("search", e.target.value)}
            />
          </div>
          <div className="space-y-1.5">
            <label className="text-xs font-medium">{t("configTextReplacement")}</label>
            <Input
              className="h-7 text-xs"
              aria-label={t("configTextReplacement")}
              value={data.replacement ?? ""}
              onChange={(e) => setField("replacement", e.target.value)}
            />
          </div>
        </div>
      )}

      {operation === "truncate" && (
        <div className="space-y-1.5">
          <label className="text-xs font-medium">{t("configTextMaxLength")}</label>
          <Input
            className="h-7 text-xs"
            type="number"
            min={1}
            max={TEXT_MAX_CHARS}
            placeholder="1000"
            value={data.max_length ?? ""}
            onChange={(e) => {
              const value = Math.floor(Number(e.target.value))
              setField(
                "max_length",
                e.target.value && value >= 1 ? Math.min(value, TEXT_MAX_CHARS) : undefined,
              )
            }}
          />
        </div>
      )}

      <OutputVariableField
        value={data.output_variable}
        onChange={(v) => setField("output_variable", v)}
      />
    </div>
  )
}
