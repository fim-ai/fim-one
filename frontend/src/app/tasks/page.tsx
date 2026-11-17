"use client"

import { Suspense } from "react"

import { TaskCenter } from "@/components/tasks/task-center"

export default function TasksPage() {
  return (
    <Suspense>
      <TaskCenter />
    </Suspense>
  )
}
