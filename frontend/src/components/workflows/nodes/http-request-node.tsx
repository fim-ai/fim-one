"use client"

import { Globe } from "lucide-react"
import { makeStepNode } from "./step-node"

export const HttpRequestNode = makeStepNode({
  type: "httpRequest",
  Icon: Globe,
  iconClass: "text-cyan-500",
  handleClass: "!bg-cyan-500 !border-cyan-600/30",
  tag: (data) => (data.url ? String(data.method ?? "GET") : undefined),
  tagClass: "bg-cyan-500/10 text-cyan-600 dark:text-cyan-400",
  summary: (data) => (data.url ? String(data.url) : undefined),
})
