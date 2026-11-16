import { describe, expect, it } from "vitest"

import {
  type McpHubHealth,
  formatDuration,
  formatFailureRate,
  healthHintKey,
  healthLabelKey,
  mcpHubQuery,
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
    expect(formatFailureRate(null)).toBe("--")
    expect(formatFailureRate(0)).toBe("0%")
    expect(formatFailureRate(12.5)).toBe("12.5%")
  })

  it("durations read in ms below a second and in seconds above", () => {
    expect(formatDuration(null)).toBe("--")
    expect(formatDuration(320.4)).toBe("320 ms")
    expect(formatDuration(1500)).toBe("1.5 s")
  })
})

describe("mcpHubQuery", () => {
  it("sends the search only when there is one", () => {
    expect(mcpHubQuery({ period: "30d", page: 1, size: 20, q: " " })).toBe("period=30d&page=1&size=20")
    expect(mcpHubQuery({ period: "7d", page: 2, size: 20, q: " crm " })).toBe("period=7d&page=2&size=20&q=crm")
  })
})
