import { afterEach, describe, expect, it, vi } from "vitest"
import { cleanup, fireEvent, render, screen } from "@testing-library/react"
import { NextIntlClientProvider } from "next-intl"

import common from "../../../../messages/en/common.json"
import organizations from "../../../../messages/en/organizations.json"
import { OrgModelLimitsSheet } from "@/components/settings/org-structure"
import type { UserOrg } from "@/lib/api"

const api = vi.hoisted(() => ({ listUnits: vi.fn(), listModelLimits: vi.fn() }))
vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  orgApi: api,
}))

const org = { id: "o1", name: "o1", role: "owner", model_limits_enabled: true } as UserOrg

afterEach(cleanup)

describe("OrgModelLimitsSheet", () => {
  it("reports units that failed to load instead of asking to create some", async () => {
    api.listUnits.mockRejectedValue(new Error("503"))
    api.listModelLimits.mockResolvedValue([
      { model_config_id: "m1", name: "Model", model_name: "model-1", unit_ids: [] },
    ])
    render(
      <NextIntlClientProvider locale="en" messages={{ common, organizations }}>
        <OrgModelLimitsSheet open onClose={() => {}} org={org} />
      </NextIntlClientProvider>,
    )
    fireEvent.keyDown(await screen.findByRole("button", { name: common.actions }), { key: "Enter" })
    fireEvent.click(await screen.findByRole("menuitem", { name: organizations.editModelLimit }))
    expect(await screen.findByText(organizations.departmentLoadFailed)).toBeTruthy()
    expect(screen.queryByText(organizations.needDepartmentsFirst)).toBeNull()
    expect((screen.getByRole("button", { name: common.save }) as HTMLButtonElement).disabled).toBe(true)
  })
})
