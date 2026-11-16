"use client"

import { useTranslations } from "next-intl"
import type { Node } from "@xyflow/react"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { defaultNodeData } from "@/lib/workflow-blueprint"
import type { IterationNodeData, WorkflowNodeV2Type } from "@/types/workflow-blueprint.generated"
import { SectionHeader } from "./fields"
import { InsideHeldStep } from "./held-step-context"

/** The step another step holds and runs: `{type, data}`. */
export type HeldStep = NonNullable<IterationNodeData["step"]>
export type HeldStepType = HeldStep["type"]

/** Step types that can be held; mirrors `SUB_STEP_TYPES` in core/workflow/blueprint_v2.py. */
export const HELD_STEP_TYPES: readonly HeldStepType[] = [
  "llm",
  "agent",
  "knowledgeRetrieval",
  "connector",
  "mcp",
  "httpRequest",
]

/** A new held step of *type*: that type's defaults, without an output name of its own. */
export function newHeldStep(type: HeldStepType): HeldStep {
  const { output_variable: _unused, ...data } = defaultNodeData(type)
  return { type, data } as HeldStep
}

type AnyForm = React.ComponentType<{
  nodeId?: string
  data: Record<string, unknown>
  setField: (field: string, value: unknown) => void
  setFields: (patch: Record<string, unknown>) => void
  otherNodes: Node[]
}>

/**
 * Choose the held step's type and fill in its settings with that type's own
 * form. `formFor` is the form registry's lookup (passed in: the registry
 * imports the forms that use this section).
 */
export function HeldStepSection({
  nodeId,
  step,
  onChange,
  otherNodes,
  hint,
  formFor,
}: {
  nodeId?: string
  step: HeldStep | null | undefined
  onChange: (step: HeldStep) => void
  otherNodes: Node[]
  hint: string
  formFor: (type: WorkflowNodeV2Type) => unknown
}) {
  const t = useTranslations("workflows")
  const Form = step ? (formFor(step.type) as AnyForm | null) : null
  const data = (step?.data ?? {}) as Record<string, unknown>

  return (
    <>
      <SectionHeader label={t("configSectionHeldStep")} />
      <div className="space-y-1.5">
        <label className="text-xs font-medium">{t("configHeldStepType")}</label>
        <Select
          value={step?.type ?? "__default__"}
          onValueChange={(v) => {
            if (v !== "__default__" && v !== step?.type) onChange(newHeldStep(v as HeldStepType))
          }}
        >
          <SelectTrigger className="w-full h-7 text-xs" data-testid="held-step-type">
            <SelectValue placeholder={t("configHeldStepTypePlaceholder")} />
          </SelectTrigger>
          <SelectContent>
            {!step && (
              <SelectItem value="__default__">{t("configHeldStepTypePlaceholder")}</SelectItem>
            )}
            {HELD_STEP_TYPES.map((type) => (
              <SelectItem key={type} value={type}>
                {t(`nodeType_${type}`)}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <p className="text-[10px] text-muted-foreground/60">{hint}</p>
      </div>
      {step && Form && (
        <div className="space-y-3 rounded-md border border-border p-2" data-testid="held-step-form">
          <InsideHeldStep.Provider value={true}>
            <Form
              nodeId={nodeId}
              data={data}
              setField={(field, value) =>
                onChange({ ...step, data: { ...data, [field]: value } } as HeldStep)
              }
              setFields={(patch) => onChange({ ...step, data: { ...data, ...patch } } as HeldStep)}
              otherNodes={otherNodes}
            />
          </InsideHeldStep.Provider>
        </div>
      )}
    </>
  )
}
