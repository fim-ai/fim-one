import { describe, expect, it } from "vitest"

import {
  ASSET_USAGE_TYPES,
  DEFAULT_ASSET_USAGE_FILTERS,
  assetUsageQuery,
  assetUsageTypeLabelKey,
  callsHintKey,
  otherOrgsRow,
  readAssetUsageFilters,
  writeAssetUsageFilters,
} from "@/lib/asset-usage"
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

describe("filters in the URL", () => {
  it("no parameters read as the defaults", () => {
    expect(readAssetUsageFilters(new URLSearchParams())).toEqual(DEFAULT_ASSET_USAGE_FILTERS)
  })

  it("unknown values read as the defaults", () => {
    const params = new URLSearchParams({ usageType: "channel", usagePeriod: "1y", usagePage: "-2" })
    expect(readAssetUsageFilters(params)).toEqual(DEFAULT_ASSET_USAGE_FILTERS)
  })

  it("round-trips through the query and keeps other parameters", () => {
    const filters = { type: "skill", period: "90d", q: "crm", page: 2 } as const
    const next = writeAssetUsageFilters(new URLSearchParams({ tab: "assetUsage" }), filters)
    expect(Object.fromEntries(next)).toEqual({
      tab: "assetUsage",
      usageType: "skill",
      usagePeriod: "90d",
      usageQ: "crm",
      usagePage: "2",
    })
    expect(readAssetUsageFilters(next)).toEqual(filters)
  })

  it("going back to the defaults removes the parameters", () => {
    const current = new URLSearchParams({ tab: "assetUsage", usageType: "skill", usagePage: "4" })
    expect(writeAssetUsageFilters(current, DEFAULT_ASSET_USAGE_FILTERS).toString()).toBe("tab=assetUsage")
  })
})

describe("otherOrgsRow", () => {
  it("is shown only when there is at least one other organization", () => {
    expect(otherOrgsRow({ other_orgs: null })).toBeNull()
    expect(otherOrgsRow({ other_orgs: { count: 0, subscribers: 0, calls: 0 } })).toBeNull()
    expect(otherOrgsRow({ other_orgs: { count: 2, subscribers: 5, calls: 9 } })).toEqual({
      count: 2,
      subscribers: 5,
      calls: 9,
    })
  })
})
