import { describe, expect, it } from "vitest"

import { parseEnumParam, parsePageParam, withFilterParams } from "@/lib/url-filters"

describe("parseEnumParam", () => {
  it("keeps a known value and replaces anything else with the fallback", () => {
    expect(parseEnumParam("7d", ["7d", "30d"] as const, "30d")).toBe("7d")
    expect(parseEnumParam("1y", ["7d", "30d"] as const, "30d")).toBe("30d")
    expect(parseEnumParam(null, ["7d", "30d"] as const, "30d")).toBe("30d")
  })
})

describe("parsePageParam", () => {
  it("reads a whole number of 1 or more and anything else as 1", () => {
    expect(parsePageParam("3")).toBe(3)
    for (const raw of [null, "", "0", "-1", "1.5", "abc", "1e3", "99999999999999999999"]) {
      expect(parsePageParam(raw)).toBe(1)
    }
  })
})

describe("withFilterParams", () => {
  it("sets values, drops defaults and empty values, and leaves other parameters", () => {
    const current = new URLSearchParams({ tab: "x", a: "old", b: "old" })
    const next = withFilterParams(current, [
      { key: "a", value: "new", defaultValue: "d" },
      { key: "b", value: "d", defaultValue: "d" },
      { key: "c", value: "", defaultValue: "d" },
      { key: "p", value: 1, defaultValue: 1 },
    ])
    expect(Object.fromEntries(next)).toEqual({ tab: "x", a: "new" })
    expect(current.get("a")).toBe("old")
  })
})
