"use client"

import { Type } from "lucide-react"
import { makeStepNode } from "./step-node"

export const TextProcessNode = makeStepNode({
  type: "textProcess",
  Icon: Type,
  iconClass: "text-slate-500",
  handleClass: "!bg-slate-500 !border-slate-600/30",
  tag: (data) => String(data.operation ?? "template"),
  tagClass: "bg-slate-500/10 text-slate-600 dark:text-slate-400",
  summary: (data) => (data.input ? String(data.input) : undefined),
})
