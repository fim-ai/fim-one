import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { NextIntlClientProvider } from "next-intl"

import common from "../../../../messages/en/common.json"
import errors from "../../../../messages/en/errors.json"
import market from "../../../../messages/en/market.json"
import organizations from "../../../../messages/en/organizations.json"
import { PublishDialog } from "@/components/shared/publish-dialog"
import type { OrgUnit, UserOrg } from "@/lib/api"

const api = vi.hoisted(() => ({ listUnits: vi.fn() }))
vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  orgApi: api,
}))

const unit = (id: string, name: string) =>
  ({ id, name, unit_type: "department", depth: 1, is_active: true }) as OrgUnit
const orgs = ["o1", "o2"].map((id) => ({ id, name: id, role: "owner" }) as UserOrg)
const messages = { common, errors, market, organizations }

const ui = (selectedOrgId: string, onConfirm: (ids: string[]) => void) => (
  <NextIntlClientProvider locale="en" messages={messages}>
    <PublishDialog
      open
      onOpenChange={() => {}}
      title="Publish"
      description="d"
      orgs={orgs}
      orgsLoading={false}
      selectedOrgId={selectedOrgId}
      onOrgChange={() => {}}
      requiresReview={false}
      noOrgsText=""
      selectOrgPlaceholder=""
      onConfirm={onConfirm}
    />
  </NextIntlClientProvider>
)

const publish = () => screen.getByRole("button", { name: common.publish }) as HTMLButtonElement

beforeEach(() => {
  api.listUnits.mockReset()
})
afterEach(cleanup)

describe("PublishDialog department choice", () => {
  it("cannot be confirmed when the units failed to load, until a retry brings them", async () => {
    api.listUnits.mockRejectedValueOnce(new Error("503"))
    api.listUnits.mockResolvedValueOnce([unit("d1", "Finance")])
    const onConfirm = vi.fn()
    render(ui("o1", onConfirm))

    expect(await screen.findByText(organizations.departmentLoadFailed)).toBeTruthy()
    expect(publish().disabled).toBe(true)
    fireEvent.click(publish())
    expect(onConfirm).not.toHaveBeenCalled()

    fireEvent.click(screen.getByRole("button", { name: common.retry }))
    fireEvent.click(await screen.findByLabelText("Finance"))
    fireEvent.click(publish())
    expect(onConfirm).toHaveBeenCalledWith(["d1"])
  })

  it("cannot be confirmed while the units load, and can be when there are none", async () => {
    let answer!: (units: OrgUnit[]) => void
    api.listUnits.mockReturnValue(new Promise((resolve) => { answer = resolve }))
    render(ui("o1", vi.fn()))
    expect(publish().disabled).toBe(true)
    expect(screen.getByRole("status", { name: common.loading })).toBeTruthy()
    await act(async () => answer([]))
    expect(publish().disabled).toBe(false)
  })

  it("offers the units of the organization chosen last", async () => {
    let answerFirst!: (units: OrgUnit[]) => void
    api.listUnits.mockImplementation((id: string) =>
      id === "o1"
        ? new Promise((resolve) => { answerFirst = resolve })
        : Promise.resolve([unit("d2", "Sales")]),
    )
    const { rerender } = render(ui("o1", vi.fn()))
    rerender(ui("o2", vi.fn()))
    expect(await screen.findByText("Sales")).toBeTruthy()
    await act(async () => answerFirst([unit("d1", "Finance")]))
    expect(screen.queryByText("Finance")).toBeNull()
    expect(screen.getByText("Sales")).toBeTruthy()
  })

  it("does not wait for units when publishing to the marketplace", async () => {
    api.listUnits.mockRejectedValue(new Error("503"))
    render(ui("o1", vi.fn()))
    fireEvent.click(screen.getByRole("button", { name: market.publishTargetMarketplace }))
    await waitFor(() => expect(publish().disabled).toBe(false))
  })
})
