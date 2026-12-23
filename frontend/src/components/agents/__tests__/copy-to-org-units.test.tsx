import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { NextIntlClientProvider } from "next-intl"

import agents from "../../../../messages/en/agents.json"
import common from "../../../../messages/en/common.json"
import errors from "../../../../messages/en/errors.json"
import organizations from "../../../../messages/en/organizations.json"
import { CopyToOrgDialog } from "@/components/agents/copy-to-org-dialog"
import type { AgentResponse } from "@/types/agent"

const api = vi.hoisted(() => ({ list: vi.fn(), listUnits: vi.fn(), copyToOrg: vi.fn() }))
vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  orgApi: { list: api.list, listUnits: api.listUnits },
  agentApi: { copyToOrg: api.copyToOrg },
}))
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }))

const agent = { id: "a1", name: "Helper", org_id: "o1" } as AgentResponse

beforeEach(() => {
  vi.clearAllMocks()
  api.list.mockResolvedValue([{ id: "o2", name: "Other", role: "owner" }])
  api.copyToOrg.mockResolvedValue(agent)
})
afterEach(cleanup)

describe("CopyToOrgDialog department choice", () => {
  it("cannot be confirmed when the units failed to load, until a retry brings them", async () => {
    api.listUnits.mockRejectedValueOnce(new Error("503"))
    api.listUnits.mockResolvedValueOnce([
      { id: "d1", name: "Finance", unit_type: "department", depth: 1, is_active: true },
    ])
    render(
      <NextIntlClientProvider locale="en" messages={{ agents, common, errors, organizations }}>
        <CopyToOrgDialog agent={agent} onClose={() => {}} onCopied={() => {}} />
      </NextIntlClientProvider>,
    )
    expect(await screen.findByText(organizations.departmentLoadFailed)).toBeTruthy()
    const copy = screen.getByRole("button", { name: agents.copyToOrg.confirm }) as HTMLButtonElement
    expect(copy.disabled).toBe(true)

    fireEvent.click(screen.getByRole("button", { name: common.retry }))
    fireEvent.click(await screen.findByLabelText("Finance"))
    fireEvent.click(copy)
    await waitFor(() =>
      expect(api.copyToOrg).toHaveBeenCalledWith("a1", { org_id: "o2", unit_ids: ["d1"] }),
    )
  })
})
