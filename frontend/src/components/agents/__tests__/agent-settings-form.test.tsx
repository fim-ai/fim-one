import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest"
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { NextIntlClientProvider } from "next-intl"

import agents from "../../../../messages/en/agents.json"
import common from "../../../../messages/en/common.json"
import errors from "../../../../messages/en/errors.json"
import { AgentSettingsForm } from "@/components/agents/agent-settings-form"
import type { AgentResponse } from "@/types/agent"

const nav = vi.hoisted(() => ({ search: "", replace: vi.fn() }))
const api = vi.hoisted(() => ({ update: vi.fn(), channels: vi.fn() }))

vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: nav.replace, push: vi.fn() }),
  usePathname: () => "/agents/a1",
  useSearchParams: () => new URLSearchParams(nav.search),
}))
vi.mock("@/lib/api", async (importOriginal) => {
  const none = { list: () => Promise.resolve({ items: [] }) }
  return {
    ...(await importOriginal<typeof import("@/lib/api")>()),
    agentApi: { update: api.update },
    kbApi: none,
    connectorApi: none,
    mcpServerApi: none,
    modelApi: { list: () => Promise.resolve([]) },
  }
})
vi.mock("@/lib/api/channels", () => ({ channelsApi: { list: api.channels } }))
vi.mock("@/hooks/use-tool-catalog", () => ({ useToolCatalog: () => ({ data: undefined }) }))
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }))

const agent = (over: Partial<AgentResponse>) =>
  ({ id: "a1", name: "Helper", org_id: "o1", execution_mode: "react", ...over }) as AgentResponse

function show(value: AgentResponse) {
  const messages = { agents, common, errors }
  const ui = () => (
    <NextIntlClientProvider locale="en" messages={messages}>
      <AgentSettingsForm agent={value} onSaved={() => {}} />
    </NextIntlClientProvider>
  )
  const { rerender, container } = render(ui())
  nav.replace.mockImplementation((url: string) => {
    nav.search = url.split("?")[1] ?? ""
    rerender(ui())
  })
  return () => fireEvent.submit(container.querySelector("form")!)
}

beforeAll(() => {
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} })
})
beforeEach(() => {
  vi.clearAllMocks()
  nav.search = ""
})
afterEach(cleanup)

describe("AgentSettingsForm saved from the Simple view", () => {
  it("opens the Advanced view at an approval without a channel", async () => {
    api.channels.mockResolvedValue({ items: [] })
    const save = show(agent({ confirmation_mode: "channel_only" }))
    await waitFor(() => expect(api.channels).toHaveBeenCalled())
    save()
    expect(await screen.findByText(agents.approval.channelOnlyNoChannelsError)).toBeTruthy()
    expect(api.update).not.toHaveBeenCalled()
  })

  it("opens the Advanced view at a notification without a channel", async () => {
    api.channels.mockResolvedValue({ items: [{ id: "ch1", name: "Team", type: "feishu", is_active: true }] })
    const save = show(agent({ model_config_json: { notifications: { on_complete: { enabled: true } } } }))
    await waitFor(() => expect(api.channels).toHaveBeenCalled())
    await waitFor(() => {
      save()
      expect(screen.getByText(agents.notifications.missingChannelError)).toBeTruthy()
    })
    expect(api.update).not.toHaveBeenCalled()
  })
})
