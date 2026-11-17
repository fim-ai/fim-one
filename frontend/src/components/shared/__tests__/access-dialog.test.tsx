import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { NextIntlClientProvider } from "next-intl"

import common from "../../../../messages/en/common.json"
import errors from "../../../../messages/en/errors.json"
import publishing from "../../../../messages/en/publishing.json"

const nav = vi.hoisted(() => ({
  params: new URLSearchParams("access=mcp"),
  replace: vi.fn(),
}))

vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: nav.replace, push: vi.fn() }),
  usePathname: () => "/agents/a1",
  useSearchParams: () => nav.params,
}))

const api = vi.hoisted(() => ({
  publishingApi: { get: vi.fn(), setMcp: vi.fn() },
}))

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  publishingApi: api.publishingApi,
}))

vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }))

import { AccessDialog, apiSnippets, mcpConfig } from "@/components/shared/access-dialog"

function renderDialog() {
  return render(
    <NextIntlClientProvider locale="en" messages={{ common, errors, publishing }}>
      <AccessDialog kind="agents" id="a1" name="Helper" />
    </NextIntlClientProvider>,
  )
}

describe("access snippets", () => {
  it("names the agent's invoke endpoints and the run status", () => {
    const s = apiSnippets("agents", "a1", "https://fim.example.com")
    expect(s.sync).toContain("https://fim.example.com/api/v1/agents/a1/invoke \\")
    expect(s.stream).toContain("/api/v1/agents/a1/invoke/stream")
    expect(s.stream.startsWith("curl -N")).toBe(true)
    expect(s.async).toContain("/invoke/async")
    expect(s.status).toContain("/api/v1/runs/<run_id>")
    expect(s.sync).toContain('{"input": "Hello"}')
    expect(apiSnippets("workflows", "w1", "").sync).toContain('{"inputs": {}}')
  })

  it("gives an MCP client the endpoint with a bearer header", () => {
    const config = JSON.parse(mcpConfig("https://fim.example.com"))
    expect(config.mcpServers["fim-one"].url).toBe("https://fim.example.com/api/mcp")
    expect(config.mcpServers["fim-one"].headers.Authorization).toMatch(/^Bearer /)
  })
})

describe("AccessDialog", () => {
  beforeEach(() => {
    nav.params = new URLSearchParams("access=mcp")
    nav.replace.mockReset()
    api.publishingApi.get.mockReset()
    api.publishingApi.setMcp.mockReset()
    api.publishingApi.get.mockResolvedValue({ mcp_enabled: false, embed_keys: [] })
    api.publishingApi.setMcp.mockResolvedValue({ mcp_enabled: true })
  })
  afterEach(cleanup)

  it("switches the agent on for MCP", async () => {
    renderDialog()
    const toggle = await screen.findByRole("switch")
    fireEvent.click(toggle)
    await waitFor(() => expect(api.publishingApi.setMcp).toHaveBeenCalledWith("agents", "a1", true))
    await waitFor(() => expect(screen.getByRole("switch").getAttribute("aria-checked")).toBe("true"))
  })

  it("keeps the tab in the URL", async () => {
    renderDialog()
    fireEvent.mouseDown(await screen.findByRole("tab", { name: publishing.tabApi }))
    await waitFor(() =>
      expect(nav.replace).toHaveBeenCalledWith("/agents/a1?access=api", { scroll: false }),
    )
  })

  it("is closed without the parameter", () => {
    nav.params = new URLSearchParams("")
    renderDialog()
    expect(screen.queryByRole("dialog")).toBeNull()
    expect(api.publishingApi.get).not.toHaveBeenCalled()
  })
})
