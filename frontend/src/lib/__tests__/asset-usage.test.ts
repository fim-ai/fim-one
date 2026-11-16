import { describe, expect, it } from "vitest"

import { ASSET_USAGE_TYPES, assetUsageQuery, assetUsageTypeLabelKey, callsHintKey } from "@/lib/asset-usage"
import messages from "../../../messages/en/assetUsage.json"

describe("assetUsageQuery", () => {
  it("always names the type and the period", () => {
    expect(assetUsageQuery({ type: "agent", period: "30d" })).toBe("resource_type=agent&period=30d")
  })

  it("adds paging, a trimmed search and one asset's id only when given", () => {
    const query = new URLSearchParams(
      assetUsageQuery({ type: "mcp_server", period: "7d", page: 2, size: 20, q: "  crm ", resourceId: "abc" }),
    )
    expect(Object.fromEntries(query)).toEqual({
      resource_type: "mcp_server",
      period: "7d",
      page: "2",
      size: "20",
      q: "crm",
      resource_id: "abc",
    })
    expect(assetUsageQuery({ type: "skill", period: "90d", q: "   " })).not.toContain("q=")
  })
})

describe("labels", () => {
  it("every type has a label and an explanation of its call count in the messages", () => {
    for (const type of ASSET_USAGE_TYPES) {
      expect(messages).toHaveProperty(assetUsageTypeLabelKey(type))
      expect(messages).toHaveProperty(callsHintKey(type))
    }
  })

  it("a skill is explained as leaving no record, not as a count", () => {
    expect(callsHintKey("skill")).toBe("notRecordedHint")
    expect(callsHintKey("connector")).toBe("callsHintCall")
    expect(callsHintKey("mcp_server")).toBe("callsHintCall")
  })
})
