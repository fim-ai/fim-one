import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { cleanup, fireEvent, render, screen } from "@testing-library/react"
import { NextIntlClientProvider } from "next-intl"

import admin from "../../../../messages/en/admin.json"
import common from "../../../../messages/en/common.json"
import errors from "../../../../messages/en/errors.json"
import { AdminNotifications } from "@/components/admin/admin-notifications"

const nav = vi.hoisted(() => ({ replace: vi.fn(), params: new URLSearchParams() }))
vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: nav.replace }),
  useSearchParams: () => nav.params,
}))
const api = vi.hoisted(() => ({
  listNotificationEvents: vi.fn(),
  getNotificationConfig: vi.fn(),
  listAlertWebhooks: vi.fn(),
}))
vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  adminApi: api,
}))
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }))
vi.mock("@/hooks/use-date-formatter", () => ({
  useDateFormatter: () => ({ formatDateTimeFull: (s: string) => s }),
}))

function renderIt() {
  return render(
    <NextIntlClientProvider locale="en" messages={{ admin, common, errors }}>
      <AdminNotifications />
    </NextIntlClientProvider>,
  )
}

beforeEach(() => {
  api.listNotificationEvents.mockResolvedValue({ items: [], total: 0 })
  api.listAlertWebhooks.mockResolvedValue({ items: [], categories: [], max_webhooks: 20 })
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  nav.params = new URLSearchParams()
})

describe("AdminNotifications sub-views follow the URL", () => {
  it("opens the alert webhooks from ?view=webhooks", async () => {
    nav.params = new URLSearchParams("tab=notifications&view=webhooks")
    renderIt()
    expect(await screen.findByText(admin.alertWebhooks.empty)).toBeTruthy()
    expect(api.listNotificationEvents).not.toHaveBeenCalled()
  })

  it("writes the chosen sub-view to the URL; events is the default without a parameter", async () => {
    renderIt()
    expect(await screen.findByText(admin.notifications.noEvents)).toBeTruthy()
    fireEvent.click(screen.getByRole("button", { name: admin.notifications.webhooksTab }))
    expect(nav.replace).toHaveBeenLastCalledWith("/admin?tab=notifications&view=webhooks")
    fireEvent.click(screen.getByRole("button", { name: admin.notifications.eventsTab }))
    expect(nav.replace).toHaveBeenLastCalledWith("/admin?tab=notifications")
  })

  it("ignores an unknown view", async () => {
    nav.params = new URLSearchParams("tab=notifications&view=nope")
    renderIt()
    expect(await screen.findByText(admin.notifications.noEvents)).toBeTruthy()
  })
})
