"use client"

import { memo } from "react"
import type { ComponentType } from "react"
import { Handle, Position } from "@xyflow/react"
import type { NodeProps } from "@xyflow/react"
import { useTranslations } from "next-intl"
import { BaseWorkflowNode } from "./base-workflow-node"
import type {
  NodeRunStatus,
  NodeRunOverlayData,
  NodeValidationState,
  WorkflowNodeType,
} from "@/types/workflow"

interface StepNodeConfig {
  type: WorkflowNodeType
  Icon: ComponentType<{ className?: string }>
  /** Icon colour, e.g. `text-cyan-500`. */
  iconClass: string
  /** Handle colours, e.g. `!bg-cyan-500 !border-cyan-600/30`. */
  handleClass: string
  /** One line under the title saying what the step is set to do. */
  summary?: (data: Record<string, unknown>) => string | undefined
  /** A short tag next to the summary (an HTTP method, an operation). */
  tag?: (data: Record<string, unknown>) => string | undefined
  tagClass?: string
}

type CanvasState = {
  runStatus?: NodeRunStatus
  note?: string
  comment?: string
  _runOverlay?: NodeRunOverlayData
  _validationState?: NodeValidationState
}

/**
 * A canvas node with one input and one output: the shape of every step
 * that neither branches nor starts or ends the workflow.
 */
export function makeStepNode(config: StepNodeConfig) {
  const { type, Icon, iconClass, handleClass, summary, tag, tagClass } = config

  function StepNodeComponent({ data, selected }: NodeProps) {
    const t = useTranslations("workflows")
    const nodeData = data as Record<string, unknown> & CanvasState
    const summaryText = summary?.(nodeData)
    const tagText = tag?.(nodeData)

    return (
      <BaseWorkflowNode
        nodeType={type}
        icon={<Icon className={`h-3 w-3 ${iconClass}`} />}
        title={t(`nodeType_${type}`)}
        note={nodeData.note}
        comment={nodeData.comment}
        selected={selected}
        runStatus={nodeData.runStatus}
        runOverlay={nodeData._runOverlay}
        validationState={nodeData._validationState}
      >
        <div className="space-y-0.5">
          {tagText && (
            <span className={`text-[10px] px-1.5 py-0.5 rounded inline-block ${tagClass ?? ""}`}>
              {tagText}
            </span>
          )}
          {summaryText && (
            <p className="text-[10px] text-muted-foreground truncate">{summaryText}</p>
          )}
        </div>
        <Handle
          type="target"
          position={Position.Left}
          id="target"
          className={`!w-2 !h-2 !-left-1 ${handleClass}`}
        />
        <Handle
          type="source"
          position={Position.Right}
          id="source"
          className={`!w-2 !h-2 !-right-1 ${handleClass}`}
        />
      </BaseWorkflowNode>
    )
  }
  StepNodeComponent.displayName = `StepNode(${type})`
  return memo(StepNodeComponent)
}
