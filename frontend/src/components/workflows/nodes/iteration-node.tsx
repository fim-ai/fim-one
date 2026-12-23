"use client"

import { Repeat } from "lucide-react"
import { makeStepNode } from "./step-node"

export const IterationNode = makeStepNode({
  type: "iteration",
  Icon: Repeat,
  iconClass: "text-amber-500",
  handleClass: "!bg-amber-500 !border-amber-600/30",
  tag: (data) => {
    const step = data.step as { type?: string } | null | undefined
    return step?.type
  },
  tagClass: "bg-amber-500/10 text-amber-600 dark:text-amber-400",
  summary: (data) => (data.items ? String(data.items) : undefined),
})
