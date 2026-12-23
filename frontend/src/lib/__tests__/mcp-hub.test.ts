import { describe, expect, it } from "vitest"

import {
  type McpHubHealth,
  DEFAULT_MCP_HUB_FILTERS,
  durationMessage,
  failureRateMessage,
  healthHintKey,
  healthLabelKey,
  mcpHubQuery,
  readMcpHubFilters,
  writeMcpHubFilters,
} from "@/lib/mcp-hub"
import messages from "../../../messages/en/mcpHub.json"

const STATES: McpHubHealth[] = ["healthy", "failing", "unknown", "disabled", "blocked"]

describe("state of a server", () => {
  it("every state has a label and a sentence in the messages", () => {
    for (const health of STATES) {
      expect(messages).toHaveProperty(healthLabelKey(health))
      expect(messages).toHaveProperty(healthHintKey({ health, health_code: null }))
    }
  })

  it("a stdio server that is never started says which rule stops it", () => {
    expect(healthHintKey({ health: "blocked", health_code: "stdio_mcp_disabled" })).toBe("blockedStdioDisabled")
    expect(healthHintKey({ health: "blocked", health_code: "stdio_mcp_owner_not_admin" })).toBe(
      "blockedOwnerNotAdmin",
    )
  })
})

describe("numbers", () => {
  it("no calls is a dash, not zero percent", () => {
    expect(failureRateMessage(null)).toBeNull()
    expect(failureRateMessage(0)).toEqual({ key: "failureRateValue", values: { rate: 0 } })
    expect(failureRateMessage(12.5)).toEqual({ key: "failureRateValue", values: { rate: 12.5 } })
  })

  it("durations read in ms below a second and in seconds above", () => {
    expect(durationMessage(null)).toBeNull()
    expect(durationMessage(320.4)).toEqual({ key: "durationMilliseconds", values: { ms: 320 } })
    expect(durationMessage(1500)).toEqual({ key: "durationSeconds", values: { seconds: 1.5 } })
    expect(durationMessage(1049)).toEqual({ key: "durationSeconds", values: { seconds: 1 } })
  })

  it("every number message exists", () => {
    for (const key of ["failureRateValue", "durationSeconds", "durationMilliseconds"]) {
      expect(messages).toHaveProperty(key)
    }
  })
})

describe("mcpHubQuery", () => {
  it("sends the search only when there is one", () => {
    expect(mcpHubQuery({ period: "30d", page: 1, size: 20, q: " " })).toBe("period=30d&page=1&size=20")
    expect(mcpHubQuery({ period: "7d", page: 2, size: 20, q: " crm " })).toBe("period=7d&page=2&size=20&q=crm")
  })
})

describe("filters in the URL", () => {
  it("no parameters read as the defaults", () => {
    expect(readMcpHubFilters(new URLSearchParams())).toEqual(DEFAULT_MCP_HUB_FILTERS)
  })

  it("an unknown period or a bad page reads as the default", () => {
    const params = new URLSearchParams({ hubPeriod: "1y", hubPage: "0", hubQ: "crm" })
    expect(readMcpHubFilters(params)).toEqual({ period: "30d", q: "crm", page: 1 })
  })

  it("writes only what differs from the defaults and keeps the tab", () => {
    const current = new URLSearchParams({ tab: "mcpHub", hubPage: "3" })
    const next = writeMcpHubFilters(current, { period: "7d", q: "", page: 1 })
    expect(Object.fromEntries(next)).toEqual({ tab: "mcpHub", hubPeriod: "7d" })
    expect(readMcpHubFilters(next)).toEqual({ period: "7d", q: "", page: 1 })
  })
})
