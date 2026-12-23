"use client"

import { useTranslations } from "next-intl"
import { Plus, Trash2 } from "lucide-react"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import type { AggregatorSource } from "@/types/workflow-blueprint.generated"
import { VariablePicker } from "../variable-picker"
import { OutputVariableField, SectionHeader } from "./fields"
import type { NodeFormProps } from "./types"

export const AGGREGATOR_MODES = ["first", "list", "object"] as const
type AggregatorMode = (typeof AGGREGATOR_MODES)[number]

const NAME = /^[A-Za-z_][A-Za-z0-9_]*$/

/** The problem the server would report for this source's name in object mode, if any. */
export function sourceNameProblem(
  sources: AggregatorSource[],
  index: number,
): "invalid" | "duplicate" | null {
  const name = sources[index].name ?? ""
  if (!NAME.test(name)) return "invalid"
  return sources.some((other, i) => i !== index && (other.name ?? "") === name) ? "duplicate" : null
}

export function VariableAggregatorForm({
  data,
  setField,
  otherNodes,
}: NodeFormProps<"variableAggregator">) {
  const t = useTranslations("workflows")
  const mode = (data.mode ?? "first") as AggregatorMode
  const sources = data.sources ?? []

  const setSource = (index: number, patch: Partial<AggregatorSource>) =>
    setField(
      "sources",
      sources.map((source, i) => (i === index ? { ...source, ...patch } : source)),
    )

  return (
    <div className="space-y-3">
      <SectionHeader label={t("configSectionAggregate")} />
      <div className="space-y-1.5">
        <label className="text-xs font-medium">{t("configAggregatorMode")}</label>
        <Select value={mode} onValueChange={(v) => setField("mode", v as AggregatorMode)}>
          <SelectTrigger className="w-full h-7 text-xs" data-testid="aggregator-mode">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {AGGREGATOR_MODES.map((m) => (
              <SelectItem key={m} value={m}>
                {t(`configAggregatorMode_${m}`)}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <p className="text-[10px] text-muted-foreground/60">{t(`configAggregatorModeHint_${mode}`)}</p>
      </div>

      <div className="space-y-1.5">
        <div className="flex items-center justify-between">
          <label className="text-xs font-medium">{t("configAggregatorSources")}</label>
          <Button
            variant="ghost"
            size="sm"
            className="h-6 gap-1 px-1.5 text-[10px]"
            onClick={() => setField("sources", [...sources, { name: "", variable: "" }])}
          >
            <Plus className="h-3 w-3" />
            {t("configAggregatorAddSource")}
          </Button>
        </div>
        {sources.map((source, i) => {
          const problem = mode === "object" ? sourceNameProblem(sources, i) : null
          return (
            <div key={i} className="space-y-1">
              <div className="flex items-center gap-1.5">
                {mode === "object" && (
                  <Input
                    className="h-7 text-xs w-24 shrink-0"
                    placeholder={t("configAggregatorSourceName")}
                    aria-label={t("configAggregatorSourceName")}
                    aria-invalid={problem !== null || undefined}
                    value={source.name ?? ""}
                    onChange={(e) => setSource(i, { name: e.target.value })}
                  />
                )}
                <Input
                  className="h-7 text-xs flex-1"
                  placeholder={t("configAggregatorSourceVariable")}
                  aria-label={t("configAggregatorSourceVariable")}
                  value={source.variable ?? ""}
                  onChange={(e) => setSource(i, { variable: e.target.value })}
                />
                <VariablePicker
                  sourceNodes={otherNodes}
                  onInsert={(ref) => setSource(i, { variable: ref })}
                />
                <Button
                  variant="ghost"
                  size="icon-sm"
                  className="h-7 w-7 shrink-0"
                  aria-label={t("configAggregatorRemoveSource")}
                  onClick={() =>
                    setField(
                      "sources",
                      sources.filter((_, j) => j !== i),
                    )
                  }
                >
                  <Trash2 className="h-3 w-3 text-destructive" />
                </Button>
              </div>
              {problem && (
                <p className="text-xs text-destructive">
                  {t(`configAggregatorNameError_${problem}`)}
                </p>
              )}
            </div>
          )
        })}
      </div>

      <OutputVariableField
        value={data.output_variable}
        onChange={(v) => setField("output_variable", v)}
      />
    </div>
  )
}
