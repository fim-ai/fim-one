import { afterEach, describe, expect, it, vi } from "vitest"
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { NextIntlClientProvider } from "next-intl"

import securityNotice from "../../../../messages/en/securityNotice.json"
import layout from "../../../../messages/en/layout.json"
import { NoticeBody } from "@/components/layout/security-notice-banner"
import type { SecurityNotice } from "@/types/auth"

const api = vi.hoisted(() => ({
  apiFetch: vi.fn(async () => ({})),
  dismiss: vi.fn(async () => ({})),
  restore: vi.fn(async () => ({})),
  resume: vi.fn(async () => ({})),
}))

vi.mock("@/lib/api", () => ({
  apiFetch: api.apiFetch,
  authApi: { dismissSecurityNotice: api.dismiss, restoreFromSecurityNotice: api.restore },
  workflowApi: { resumeAccess: api.resume },
}))
vi.mock("@/contexts/auth-context", () => ({ useAuth: () => ({ user: null, updateUser: vi.fn() }) }))

const notice: SecurityNotice = {
  at: "2026-11-12T10:00:00+00:00",
  sign_in: { password_removed: true, api_keys: [{ id: "k1", name: "ci" }] },
  items: [
    { kind: "workflow_access", count: 1, items: [{ id: "wf1", name: "Nightly" }] },
    { kind: "connectors", count: 1, items: [{ id: "cn1", name: "CRM" }] },
    { kind: "credentials_removed", count: 1, items: [{ id: "cn2", name: "Shared" }] },
    { kind: "memberships", count: 1, items: [{ id: "o1", name: "Team", role: "admin" }] },
    { kind: "skills", count: 1, items: [{ id: "sk1", name: "Tone" }] },
    { kind: "workflows_inline", count: 1, items: [{ id: "wf2", name: "Report" }] },
    {
      kind: "shared",
      count: 2,
      items: [
        { id: "ag1", name: "Helper", type: "agent", org_name: "Team" },
        { id: "kb1", name: "Docs", type: "knowledge_base", org_name: "Team" },
      ],
    },
    {
      kind: "subscriptions",
      count: 2,
      items: [
        { id: "mcp1", name: "Search", type: "mcp_server", org_name: "Market" },
        { id: "cn9", name: "Gone", type: "connector", org_name: "Team" },
      ],
    },
  ],
  restorable: ["system_instructions"],
  restorable_shared: ["agent:ag1"],
  restorable_subscriptions: ["mcp_server:mcp1", "connector:cn9"],
}

function renderNotice(onDismissed = vi.fn(), shown: SecurityNotice = notice) {
  render(
    <NextIntlClientProvider locale="en" messages={{ securityNotice, layout }} timeZone="UTC">
      <NoticeBody notice={shown} onDismissed={onDismissed} />
    </NextIntlClientProvider>,
  )
  return onDismissed
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe("security notice", () => {
  it("lists what was switched off and turns an item back on", async () => {
    renderNotice()
    fireEvent.click(screen.getByText("Details"))
    expect(screen.getByText(/Password removed/)).toBeTruthy()
    expect(screen.getByText(/credentials for these shared tools were deleted: Shared/)).toBeTruthy()
    expect(screen.getByText(/Team \(admin\)/)).toBeTruthy()

    fireEvent.click(screen.getByText(/Nightly: Turn back on/))
    await waitFor(() => expect(api.resume).toHaveBeenCalledWith("wf1"))
    fireEvent.click(screen.getByText(/CRM: Turn back on/))
    await waitFor(() =>
      expect(api.apiFetch).toHaveBeenCalledWith("/api/connectors/cn1", {
        method: "PUT",
        body: JSON.stringify({ is_active: true }),
      }),
    )
    fireEvent.click(screen.getByText(/ci: Turn back on/))
    await waitFor(() =>
      expect(api.apiFetch).toHaveBeenCalledWith("/api/me/api-keys/k1/active", {
        method: "PATCH",
        body: JSON.stringify({ is_active: true }),
      }),
    )
  })

  it("shows an item the server reports as on again as on, and offers the rest", () => {
    renderNotice(vi.fn(), { ...notice, turned_back_on: ["skills:sk1", "api_keys:k1"] })
    fireEvent.click(screen.getByText("Details"))
    const skill = screen.getByText(/Tone: On/) as HTMLButtonElement
    expect(skill.disabled).toBe(true)
    expect((screen.getByText(/ci: On/) as HTMLButtonElement).disabled).toBe(true)
    expect((screen.getByText(/CRM: Turn back on/) as HTMLButtonElement).disabled).toBe(false)
  })

  it("restores kept settings and can be dismissed", async () => {
    const onDismissed = renderNotice()
    fireEvent.click(screen.getByText("Restore system instructions"))
    await waitFor(() => expect(api.restore).toHaveBeenCalledWith("system_instructions"))
    fireEvent.click(screen.getByLabelText("Dismiss"))
    await waitFor(() => expect(onDismissed).toHaveBeenCalled())
  })

  it("says so when the default agent can no longer be restored", async () => {
    api.restore.mockResolvedValueOnce({
      data: { restored: null, skipped: [{ item: "default_agent", id: "a1", reason: "resource_not_found" }] },
    } as never)
    renderNotice(vi.fn(), { ...notice, restorable: ["default_agent"] })
    fireEvent.click(screen.getByText("Restore default agent"))
    await waitFor(() => expect(screen.getByText(/default agent was not restored/)).toBeTruthy())
    expect(screen.getByText("Restore default agent")).toBeTruthy()
  })

  it("turns skills and inline workflows back on, shares again and subscribes again", async () => {
    renderNotice()
    fireEvent.click(screen.getByText("Details"))
    fireEvent.click(screen.getByText(/Tone: Turn back on/))
    await waitFor(() =>
      expect(api.apiFetch).toHaveBeenCalledWith("/api/skills/sk1", {
        method: "PUT",
        body: JSON.stringify({ is_active: true }),
      }),
    )
    fireEvent.click(screen.getByText(/Report: Turn back on/))
    await waitFor(() =>
      expect(api.apiFetch).toHaveBeenCalledWith("/api/workflows/wf2", {
        method: "PUT",
        body: JSON.stringify({ status: "active" }),
      }),
    )
    // A knowledge base is listed but not offered back.
    expect(screen.getByText(/Helper \(Team\), Docs \(Team\)/)).toBeTruthy()
    expect(screen.queryByText(/Docs: Share again/)).toBeNull()
    fireEvent.click(screen.getByText(/Helper: Share again/))
    await waitFor(() =>
      expect(api.restore).toHaveBeenCalledWith("shared", { resource_type: "agent", resource_id: "ag1" }),
    )
    fireEvent.click(screen.getByText(/Search: Subscribe again/))
    await waitFor(() =>
      expect(api.restore).toHaveBeenCalledWith("subscription", { resource_type: "mcp_server", resource_id: "mcp1" }),
    )
    api.restore.mockResolvedValueOnce({
      data: { restored: null, skipped: [{ item: "subscription", id: "connector:cn9", reason: "resource_not_found" }] },
    } as never)
    fireEvent.click(screen.getByText(/Gone: Subscribe again/))
    await waitFor(() => expect(screen.getByText(/Not put back, as it is no longer available to you: Gone/)).toBeTruthy())
  })
})
