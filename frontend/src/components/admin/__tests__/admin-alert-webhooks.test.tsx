import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { NextIntlClientProvider } from "next-intl"

import admin from "../../../../messages/en/admin.json"
import common from "../../../../messages/en/common.json"
import errors from "../../../../messages/en/errors.json"
import { AdminAlertWebhooks } from "@/components/admin/admin-alert-webhooks"
import { ApiError } from "@/lib/api"

const api = vi.hoisted(() => ({
  listAlertWebhooks: vi.fn(),
  createAlertWebhook: vi.fn(),
  updateAlertWebhook: vi.fn(),
  deleteAlertWebhook: vi.fn(),
  testAlertWebhook: vi.fn(),
}))
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }))
vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  adminApi: api,
}))
vi.mock("sonner", () => ({ toast }))
vi.mock("@/hooks/use-date-formatter", () => ({
  useDateFormatter: () => ({ formatDateTimeFull: (s: string) => `at ${s}` }),
}))

const CATEGORIES = [
  { key: "quota_exhausted", window_seconds: 86400 },
  { key: "call_failures", window_seconds: 3600 },
  { key: "login_locked", window_seconds: 3600 },
  { key: "retention_sweep", window_seconds: 72000 },
  { key: "background_task_exited", window_seconds: 3600 },
]

const HOOK = {
  id: "w1",
  name: "Ops pager",
  url_preview: "https://hooks.example.com/…",
  has_secret: true,
  categories: ["quota_exhausted", "login_locked"],
  is_active: true,
  last_delivery_at: "2026-11-17T05:00:00Z",
  last_delivery_ok: false,
  last_delivery_error_code: "http_status",
  last_delivery_status_code: 500,
  created_at: "2026-11-17T04:00:00Z",
  updated_at: null,
}

function renderIt() {
  return render(
    <NextIntlClientProvider locale="en" messages={{ admin, common, errors }}>
      <AdminAlertWebhooks />
    </NextIntlClientProvider>,
  )
}

function openRowMenu() {
  const trigger = screen.getByRole("button", { name: common.actions })
  fireEvent.pointerDown(trigger, { button: 0, ctrlKey: false, pointerType: "mouse" })
}

beforeEach(() => {
  api.listAlertWebhooks.mockResolvedValue({ items: [HOOK], categories: CATEGORIES, max_webhooks: 20 })
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe("AdminAlertWebhooks", () => {
  it("lists the webhook without its address path and with the last delivery", async () => {
    renderIt()
    expect(await screen.findByText("Ops pager")).toBeTruthy()
    expect(screen.getByText("https://hooks.example.com/…")).toBeTruthy()
    expect(screen.getByText(admin.alertWebhooks.signed)).toBeTruthy()
    expect(screen.getByText(admin.alertWebhooks.failed)).toBeTruthy()
    expect(
      screen.getByText(
        `${admin.alertWebhooks.categories.quota_exhausted}, ${admin.alertWebhooks.categories.login_locked}`,
      ),
    ).toBeTruthy()
  })

  it("keeps row actions in a menu: view, edit, disable, test, then delete after a separator", async () => {
    renderIt()
    await screen.findByText("Ops pager")
    openRowMenu()
    const items = await screen.findAllByRole("menuitem")
    const a = admin.alertWebhooks.actions
    expect(items.map((i) => i.textContent)).toEqual([a.view, a.edit, a.disable, a.test, a.delete])
    for (const item of items) expect(item.querySelector("svg")).not.toBeNull()
    const separator = document.querySelector('[role="separator"]')
    expect(separator).not.toBeNull()
    expect(separator!.nextElementSibling?.textContent).toBe(a.delete)
  })

  it("words delivery errors from their codes", async () => {
    api.testAlertWebhook.mockResolvedValue({ ok: false, status_code: null, error_code: "timed_out" })
    renderIt()
    await screen.findByText("Ops pager")
    expect(screen.getByText(admin.alertWebhooks.failed).getAttribute("title")).toBe(
      "the receiver answered HTTP 500",
    )
    openRowMenu()
    fireEvent.click(await screen.findByText(admin.alertWebhooks.actions.test))
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        `Test alert not delivered: ${admin.alertWebhooks.deliveryErrors.timed_out}`,
      ),
    )
  })

  it("shows a refused address under the URL field, not as a toast", async () => {
    api.createAlertWebhook.mockRejectedValue(
      new ApiError(400, "not allowed", "alert_webhook_url_not_allowed"),
    )
    renderIt()
    await screen.findByText("Ops pager")
    fireEvent.click(screen.getByRole("button", { name: admin.alertWebhooks.create }))
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "Pager" } })
    fireEvent.change(screen.getByLabelText(/^URL/), {
      target: { value: "https://internal.example.com/x" },
    })
    fireEvent.click(screen.getByText(admin.alertWebhooks.categories.login_locked))
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: common.create }))
    })
    expect(await screen.findByText(admin.alertWebhooks.errors.urlNotAllowed)).toBeTruthy()
    expect(toast.error).not.toHaveBeenCalled()
    expect(api.createAlertWebhook).toHaveBeenCalledWith({
      name: "Pager",
      url: "https://internal.example.com/x",
      secret: null,
      categories: ["login_locked"],
      is_active: true,
    })
  })

  it("asks before closing a form with changes", async () => {
    renderIt()
    await screen.findByText("Ops pager")
    fireEvent.click(screen.getByRole("button", { name: admin.alertWebhooks.create }))
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "Half done" } })
    fireEvent.click(screen.getByRole("button", { name: common.cancel }))
    expect(await screen.findByText(common.unsavedChangesTitle)).toBeTruthy()
  })

  it("requires a name, an address and at least one alert before sending", async () => {
    renderIt()
    await screen.findByText("Ops pager")
    fireEvent.click(screen.getByRole("button", { name: admin.alertWebhooks.create }))
    fireEvent.click(screen.getByRole("button", { name: common.create }))
    await waitFor(() => {
      expect(screen.getByText(admin.alertWebhooks.errors.nameRequired)).toBeTruthy()
      expect(screen.getByText(admin.alertWebhooks.errors.urlRequired)).toBeTruthy()
      expect(screen.getByText(admin.alertWebhooks.errors.categoriesRequired)).toBeTruthy()
    })
    expect(api.createAlertWebhook).not.toHaveBeenCalled()
  })
})
