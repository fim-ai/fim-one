"use client"

import { RefreshCw } from "lucide-react"
import { makeStepNode } from "./step-node"

export const LoopNode = makeStepNode({
  type: "loop",
  Icon: RefreshCw,
  iconClass: "text-rose-500",
  handleClass: "!bg-rose-500 !border-rose-600/30",
  tag: (data) => {
    const step = data.step as { type?: string } | null | undefined
    return step?.type
  },
  tagClass: "bg-rose-500/10 text-rose-600 dark:text-rose-400",
  summary: (data) => (data.max_iterations ? `× ${String(data.max_iterations)}` : undefined),
})
