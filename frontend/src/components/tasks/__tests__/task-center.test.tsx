import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { NextIntlClientProvider } from "next-intl"

import common from "../../../../messages/en/common.json"
import errors from "../../../../messages/en/errors.json"
import tasks from "../../../../messages/en/tasks.json"

const nav = vi.hoisted(() => ({ params: new URLSearchParams(""), replace: vi.fn() }))

vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: nav.replace, push: vi.fn() }),
  usePathname: () => "/tasks",
  useSearchParams: () => nav.params,
}))

const api = vi.hoisted(() => ({
  taskApi: { list: vi.fn(), stop: vi.fn(), retry: vi.fn() },
}))

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  taskApi: api.taskApi,
}))

vi.mock("@/hooks/use-date-formatter", () => ({
  useDateFormatter: () => ({
    formatDateTime: (value: string | null | undefined, fallback = "") => value ?? fallback,
  }),
}))

vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }))

import { TaskCenter } from "@/components/tasks/task-center"

const RUNNING = {
  id: "t1",
  kind: "chat_turn",
  trigger: "api",
  name: "Helper",
  workflow_id: null,
  conversation_id: "c1",
  status: "running",
  error_code: null,
  started_at: "2026-11-17T10:00:00Z",
  ended_at: null,
  can_stop: true,
  can_retry: false,
}

function renderCenter() {
  return render(
    <NextIntlClientProvider locale="en" messages={{ common, errors, tasks }}>
      <TaskCenter />
    </NextIntlClientProvider>,
  )
}

describe("TaskCenter", () => {
  beforeEach(() => {
    nav.params = new URLSearchParams("")
    nav.replace.mockReset()
    api.taskApi.list.mockReset()
    api.taskApi.list.mockResolvedValue({ items: [RUNNING], total: 1, page: 1, size: 20, pages: 1 })
    api.taskApi.stop.mockResolvedValue({ data: { id: "t1" } })
  })
  afterEach(cleanup)

  it("lists tasks with their trigger and status", async () => {
    renderCenter()
    expect(await screen.findByText("Helper")).toBeTruthy()
    expect(screen.getByText(tasks.trigger_api)).toBeTruthy()
    expect(screen.getByText(tasks.status_running)).toBeTruthy()
    expect(api.taskApi.list).toHaveBeenCalledWith({ group: undefined, page: 1, size: 20 })
  })

  it("reads the tab from the URL", async () => {
    nav.params = new URLSearchParams("tab=async")
    renderCenter()
    await waitFor(() =>
      expect(api.taskApi.list).toHaveBeenCalledWith({ group: "async", page: 1, size: 20 }),
    )
  })

  it("writes the tab to the URL", async () => {
    renderCenter()
    fireEvent.mouseDown(await screen.findByRole("tab", { name: tasks.tabScheduled }))
    await waitFor(() =>
      expect(nav.replace).toHaveBeenCalledWith("/tasks?tab=scheduled", { scroll: false }),
    )
  })

  it("shows the open tab when an earlier tab's answer arrives last", async () => {
    let answerAll!: (value: unknown) => void
    api.taskApi.list.mockImplementation(({ group }: { group?: string }) =>
      group === undefined
        ? new Promise((resolve) => { answerAll = resolve })
        : Promise.resolve({ items: [{ ...RUNNING, name: "Nightly" }], total: 1, page: 1, size: 20, pages: 1 }),
    )
    const messages = { common, errors, tasks }
    const ui = () => (
      <NextIntlClientProvider locale="en" messages={messages}>
        <TaskCenter />
      </NextIntlClientProvider>
    )
    const { rerender } = render(ui())
    nav.params = new URLSearchParams("tab=scheduled")
    rerender(ui())
    expect(await screen.findByText("Nightly")).toBeTruthy()
    await act(async () => answerAll({ items: [RUNNING], total: 1, page: 1, size: 20, pages: 1 }))
    expect(screen.getByText("Nightly")).toBeTruthy()
    expect(screen.queryByText("Helper")).toBeNull()
  })
})
