"use client"

import { useTranslations } from "next-intl"
import { Input } from "@/components/ui/input"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import type { LoopCondition } from "@/types/workflow-blueprint.generated"
import { OutputVariableField, SectionHeader } from "./fields"
import { HeldStepSection } from "./held-step"
import { formForNodeType } from "./registry"
import type { NodeFormProps } from "./types"

/** Limits of the step; mirror `core/workflow/limits.py`. */
export const LOOP_MAX_ITERATIONS = 20
const LOOP_DEFAULT_ITERATIONS = 5

export const LOOP_OPERATORS = [
  "==",
  "!=",
  ">",
  "<",
  ">=",
  "<=",
  "contains",
  "not_contains",
  "is_empty",
  "is_not_empty",
] as const
type LoopOperator = (typeof LOOP_OPERATORS)[number]

const NO_CONDITION = "__default__"

export function LoopForm({ nodeId, data, setField, otherNodes }: NodeFormProps<"loop">) {
  const t = useTranslations("workflows")
  const until = data.until ?? null
  const needsValue = until !== null && until.operator !== "is_empty" && until.operator !== "is_not_empty"

  const setUntil = (patch: Partial<LoopCondition>) =>
    setField("until", { variable: "output", operator: "==", value: "", ...until, ...patch })

  return (
    <div className="space-y-3">
      <SectionHeader label={t("configSectionLoop")} />
      <div className="space-y-1.5">
        <label className="text-xs font-medium">{t("configLoopRounds")}</label>
        <Input
          className="h-7 text-xs"
          type="number"
          min={1}
          max={LOOP_MAX_ITERATIONS}
          placeholder={String(LOOP_DEFAULT_ITERATIONS)}
          value={data.max_iterations ?? ""}
          onChange={(e) => {
            const value = Math.floor(Number(e.target.value))
            setField(
              "max_iterations",
              e.target.value && value >= 1 ? Math.min(value, LOOP_MAX_ITERATIONS) : undefined,
            )
          }}
        />
        <p className="text-[10px] text-muted-foreground/60">
          {t("configLoopRoundsHint", { max: LOOP_MAX_ITERATIONS })}
        </p>
      </div>

      <div className="space-y-1.5">
        <label className="text-xs font-medium">{t("configLoopUntil")}</label>
        <Select
          value={until?.operator ?? NO_CONDITION}
          onValueChange={(v) => {
            if (v === NO_CONDITION) setField("until", null)
            else setUntil({ operator: v as LoopOperator })
          }}
        >
          <SelectTrigger className="w-full h-7 text-xs" data-testid="loop-until-operator">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={NO_CONDITION}>{t("configLoopUntilNone")}</SelectItem>
            {LOOP_OPERATORS.map((op) => (
              <SelectItem key={op} value={op}>
                {t(`configLoopOperator_${op}`)}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        {until !== null && (
          <div className="grid grid-cols-2 gap-2">
            <Input
              className="h-7 text-xs"
              placeholder="output"
              aria-label={t("configLoopUntilVariable")}
              value={until.variable ?? ""}
              onChange={(e) => setUntil({ variable: e.target.value })}
            />
            {needsValue && (
              <Input
                className="h-7 text-xs"
                placeholder={t("configLoopUntilValue")}
                aria-label={t("configLoopUntilValue")}
                value={String(until.value ?? "")}
                onChange={(e) => setUntil({ value: e.target.value })}
              />
            )}
          </div>
        )}
        <p className="text-[10px] text-muted-foreground/60">{t("configLoopUntilHint")}</p>
      </div>

      <HeldStepSection
        nodeId={nodeId}
        step={data.step}
        onChange={(step) => setField("step", step)}
        otherNodes={otherNodes}
        hint={t("configLoopStepHint")}
        formFor={formForNodeType}
      />

      <OutputVariableField
        value={data.output_variable}
        onChange={(v) => setField("output_variable", v)}
      />
    </div>
  )
}
