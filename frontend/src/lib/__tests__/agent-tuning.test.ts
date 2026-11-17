import { describe, expect, it } from "vitest"

import {
  RESPONSE_STYLE_PRESETS,
  matchResponseStyle,
  parseWholeNumber,
  storedNumber,
  storedReasoningEffort,
  storedToolErrorPolicy,
  withValue,
} from "@/lib/agent-tuning"
import messages from "../../../messages/en/agents.json"

describe("matchResponseStyle", () => {
  it("names the preset whose values are set", () => {
    const { temperature, topP } = RESPONSE_STYLE_PRESETS.precise
    expect(matchResponseStyle({ temperature, topP })).toBe("precise")
  })

  it("is custom once a value is changed, default when nothing is set", () => {
    const { temperature } = RESPONSE_STYLE_PRESETS.balanced
    expect(matchResponseStyle({ temperature, topP: 0.5 })).toBe("custom")
    expect(matchResponseStyle({ temperature: null, topP: null })).toBe("default")
  })

  it("has a label for every choice", () => {
    for (const key of ["precise", "balanced", "creative", "custom", "default"]) {
      expect(messages.tuning.styles).toHaveProperty(key)
    }
  })
})

describe("parseWholeNumber", () => {
  it("reads empty as unset and refuses what is out of bounds", () => {
    expect(parseWholeNumber("", 100)).toBeNull()
    expect(parseWholeNumber(" 12 ", 100)).toBe(12)
    expect(parseWholeNumber("0", 100)).toBe("invalid")
    expect(parseWholeNumber("101", 100)).toBe("invalid")
    expect(parseWholeNumber("1.5", 100)).toBe("invalid")
  })
})

describe("stored values", () => {
  it("treats anything but a number or a known effort as unset", () => {
    expect(storedNumber("0.5")).toBeNull()
    expect(storedNumber(0.5)).toBe(0.5)
    expect(storedReasoningEffort("max")).toBeNull()
    expect(storedReasoningEffort("off")).toBe("off")
    expect(storedToolErrorPolicy("stop")).toBeNull()
    expect(storedToolErrorPolicy("cancel")).toBe("cancel")
  })

  it("withValue removes a key set to null and leaves the original", () => {
    const original = { a: 1, b: 2 }
    expect(withValue(original, "a", null)).toEqual({ b: 2 })
    expect(withValue(original, "c", 3)).toEqual({ a: 1, b: 2, c: 3 })
    expect(original).toEqual({ a: 1, b: 2 })
  })
})
