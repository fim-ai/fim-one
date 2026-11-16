"use client"

import { memo } from "react"
import { Handle, Position } from "@xyflow/react"
import type { NodeProps } from "@xyflow/react"
import { Signpost } from "lucide-react"
import { useTranslations } from "next-intl"
import { BaseWorkflowNode } from "./base-workflow-node"
import type { NodeRunStatus, NodeRunOverlayData, NodeValidationState } from "@/types/workflow"
import type { IntentClassifierNodeData } from "@/types/workflow-blueprint.generated"

const HANDLE = "!w-2 !h-2 !bg-pink-500 !border-pink-600/30"

/**
 * One row per intent, each with its own source handle (`intent-{id}`), and
 * a last row for the text that fits none of them (`source-default`).
 */
function IntentClassifierNodeComponent({ data, selected }: NodeProps) {
  const t = useTranslations("workflows")
  const nodeData = data as unknown as IntentClassifierNodeData & {
    runStatus?: NodeRunStatus
    note?: string
    comment?: string
    _runOverlay?: NodeRunOverlayData
    _validationState?: NodeValidationState
  }
  const intents = nodeData.intents ?? []
  const rows = [
    ...intents.map((intent, i) => ({
      handle: `intent-${intent.id}`,
      label: intent.name || t("configIntentUnnamed", { number: i + 1 }),
    })),
    { handle: "source-default", label: t("configIntentOther") },
  ]

  return (
    <BaseWorkflowNode
      nodeType="intentClassifier"
      icon={<Signpost className="h-3 w-3 text-pink-500" />}
      title={t("nodeType_intentClassifier")}
      note={nodeData.note}
      comment={nodeData.comment}
      selected={selected}
      runStatus={nodeData.runStatus}
      runOverlay={nodeData._runOverlay}
      validationState={nodeData._validationState}
    >
      <div className="space-y-0.5">
        {rows.map((row) => (
          <div key={row.handle} className="relative">
            <p className="text-[10px] text-muted-foreground truncate">{row.label}</p>
            <Handle
              type="source"
              position={Position.Right}
              id={row.handle}
              className={`${HANDLE} !-right-3`}
            />
          </div>
        ))}
      </div>
      <Handle type="target" position={Position.Left} id="target" className={`${HANDLE} !-left-1`} />
    </BaseWorkflowNode>
  )
}

export const IntentClassifierNode = memo(IntentClassifierNodeComponent)
