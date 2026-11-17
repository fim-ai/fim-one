import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest"
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { NextIntlClientProvider } from "next-intl"

import kb from "../../../../messages/en/kb.json"
import common from "../../../../messages/en/common.json"
import errors from "../../../../messages/en/errors.json"
import { TooltipProvider } from "@/components/ui/tooltip"
import { DocumentTable } from "@/components/kb/document-table"
import type { KBDocumentResponse } from "@/types/kb"

const api = vi.hoisted(() => ({
  kb: { retryDocument: vi.fn(), setDocumentAccess: vi.fn(), removeDocumentAccess: vi.fn() },
  org: { list: vi.fn(), listUnits: vi.fn(), listMembers: vi.fn() },
}))
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }))

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  kbApi: api.kb,
  orgApi: api.org,
}))
vi.mock("sonner", () => ({ toast }))
vi.mock("@/contexts/auth-context", () => ({
  useAuth: () => ({ user: { id: "owner", timezone: "UTC" } }),
}))

const doc = (over: Partial<KBDocumentResponse> = {}): KBDocumentResponse => ({
  id: "d1",
  kb_id: "kb1",
  filename: "salaries.md",
  file_size: 10,
  file_type: "md",
  chunk_count: 2,
  status: "ready",
  error_message: null,
  vision_notice: null,
  access_scope: null,
  created_at: "2026-01-01T00:00:00Z",
  ...over,
})

const unit = (id: string, name: string, over: Record<string, unknown> = {}) => ({
  id,
  org_id: "acme",
  parent_id: null,
  name,
  unit_type: "department",
  depth: 1,
  member_count: 0,
  is_active: true,
  external_provider_id: null,
  created_at: "",
  ...over,
})

const member = (user_id: string, display_name: string) => ({
  user_id,
  username: display_name.toLowerCase(),
  display_name,
  email: `${display_name.toLowerCase()}@example.test`,
  avatar: null,
  role: "member" as const,
  joined_at: "",
})

function renderTable(documents: KBDocumentResponse[], onDocumentChanged = vi.fn()) {
  render(
    <NextIntlClientProvider locale="en" messages={{ kb, common, errors }} timeZone="UTC">
      <TooltipProvider>
        <DocumentTable
          kbId="kb1"
          documents={documents}
          onDeleteDocument={vi.fn()}
          onDocumentChanged={onDocumentChanged}
        />
      </TooltipProvider>
    </NextIntlClientProvider>,
  )
  return { onDocumentChanged }
}

beforeAll(() => {
  class ResizeObserverStub {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
  vi.stubGlobal("ResizeObserver", ResizeObserverStub)
})

beforeEach(() => {
  vi.clearAllMocks()
  api.org.list.mockResolvedValue([{ id: "acme", name: "Acme" }])
  api.org.listUnits.mockResolvedValue([
    unit("eng", "Engineering"),
    unit("sales", "Sales"),
    unit("ops", "Ops Group", { unit_type: "group" }),
    unit("old", "Retired", { is_active: false }),
  ])
  api.org.listMembers.mockResolvedValue([member("owner", "Alice"), member("bob", "Bob")])
})
afterEach(cleanup)

async function openDialog() {
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Set who can retrieve" }))
  })
  await waitFor(() => expect(screen.getByText("Engineering")).toBeTruthy())
}

describe("Document retrieval access", () => {
  it("marks only limited documents", () => {
    renderTable([doc(), doc({ id: "d2", access_scope: { unit_ids: ["eng"], user_ids: [] } })])
    expect(screen.getAllByText("Limited")).toHaveLength(1)
  })

  it("saves the departments and people chosen and hands back the document", async () => {
    const saved = doc({ access_scope: { unit_ids: ["eng"], user_ids: ["bob"] } })
    api.kb.setDocumentAccess.mockResolvedValue(saved)
    const { onDocumentChanged } = renderTable([doc()])
    await openDialog()
    // The owner is not offered: they always retrieve their documents.
    expect(screen.queryByText("Alice")).toBeNull()
    fireEvent.click(screen.getByRole("checkbox", { name: "Engineering" }))
    fireEvent.click(screen.getByRole("checkbox", { name: /Bob/ }))
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Save" }))
    })
    expect(api.kb.setDocumentAccess).toHaveBeenCalledWith("kb1", "d1", {
      unit_ids: ["eng"],
      user_ids: ["bob"],
    })
    expect(onDocumentChanged).toHaveBeenCalledWith(saved)
    expect(toast.success).toHaveBeenCalledWith("Retrieval access saved")
  })

  it("offers groups and hides switched-off units", async () => {
    renderTable([doc()])
    await openDialog()
    expect(screen.getByText("Ops Group")).toBeTruthy()
    expect(screen.queryByText("Retired")).toBeNull()
    // With nothing chosen, saving leaves the owner only.
    expect(screen.getByText("Nothing selected: only you retrieve this document.")).toBeTruthy()
    expect(screen.queryByRole("button", { name: "Remove limit" })).toBeNull()
  })

  it("removes the limit only after confirming", async () => {
    api.kb.removeDocumentAccess.mockResolvedValue(doc())
    const { onDocumentChanged } = renderTable([doc({ access_scope: { unit_ids: ["sales"], user_ids: [] } })])
    await openDialog()
    fireEvent.click(screen.getByRole("button", { name: "Remove limit" }))
    expect(screen.getByText("Remove the limit?")).toBeTruthy()
    expect(api.kb.removeDocumentAccess).not.toHaveBeenCalled()
    await act(async () => {
      fireEvent.click(screen.getAllByRole("button", { name: "Remove limit" }).at(-1)!)
    })
    expect(api.kb.removeDocumentAccess).toHaveBeenCalledWith("kb1", "d1")
    expect(api.kb.setDocumentAccess).not.toHaveBeenCalled()
    expect(onDocumentChanged).toHaveBeenCalledWith(doc())
    expect(toast.success).toHaveBeenCalledWith(
      "Limit removed: everyone who uses this knowledge base retrieves the document",
    )
  })

  it("keeps ids it cannot name and says so", async () => {
    api.kb.setDocumentAccess.mockResolvedValue(doc())
    renderTable([doc({ access_scope: { unit_ids: ["gone", "old"], user_ids: [] } })])
    await openDialog()
    expect(screen.getByText(/2 selected entries no longer exist, are switched off/)).toBeTruthy()
    fireEvent.click(screen.getByRole("checkbox", { name: "Sales" }))
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Save" }))
    })
    expect(api.kb.setDocumentAccess).toHaveBeenCalledWith("kb1", "d1", {
      unit_ids: ["gone", "old", "sales"],
      user_ids: [],
    })
  })

  it("asks before discarding a change and shows a refused save as a toast", async () => {
    api.kb.setDocumentAccess.mockRejectedValue(new Error("boom"))
    renderTable([doc()])
    await openDialog()
    fireEvent.click(screen.getByRole("checkbox", { name: "Sales" }))
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Save" }))
    })
    expect(toast.error).toHaveBeenCalledWith("boom")
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }))
    expect(screen.getByText("Discard unsaved changes?")).toBeTruthy()
  })
})
