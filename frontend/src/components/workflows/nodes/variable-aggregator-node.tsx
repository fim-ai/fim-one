"use client"

import { Combine } from "lucide-react"
import { makeStepNode } from "./step-node"

export const VariableAggregatorNode = makeStepNode({
  type: "variableAggregator",
  Icon: Combine,
  iconClass: "text-lime-500",
  handleClass: "!bg-lime-500 !border-lime-600/30",
  tag: (data) => (data.mode ? String(data.mode) : undefined),
  tagClass: "bg-lime-500/10 text-lime-600 dark:text-lime-400",
  summary: (data) => {
    const sources = (data.sources ?? []) as Array<{ variable?: string }>
    return sources.length ? sources.map((s) => s.variable ?? "").join(", ") : undefined
  },
})
