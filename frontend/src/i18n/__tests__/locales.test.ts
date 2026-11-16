import fs from "fs"
import os from "os"
import path from "path"
import { afterEach, beforeEach, describe, expect, it } from "vitest"
import {
  LANGUAGE_OPTIONS,
  SUPPORTED_LOCALES,
  detectFromAcceptLanguage,
  isSupportedLocale,
  matchLocaleTag,
  siteLocale,
} from "../locales"
import { buildMessages } from "../messages"

describe("SUPPORTED_LOCALES", () => {
  it("includes Traditional Chinese", () => {
    expect(SUPPORTED_LOCALES).toContain("zh-TW")
    expect(isSupportedLocale("zh-TW")).toBe(true)
  })

  it("is case-sensitive for cookie values and rejects unknown codes", () => {
    expect(isSupportedLocale("zh-tw")).toBe(false)
    expect(isSupportedLocale("zh-Hant")).toBe(false)
    expect(isSupportedLocale("xx")).toBe(false)
  })

  it("every locale has a picker option", () => {
    const values = LANGUAGE_OPTIONS.map((o) => o.value)
    for (const loc of SUPPORTED_LOCALES) expect(values).toContain(loc)
    expect(values[0]).toBe("auto")
  })
})

describe("matchLocaleTag", () => {
  it.each([
    ["zh-TW", "zh-TW"],
    ["zh-tw", "zh-TW"],
    ["zh-HK", "zh-TW"],
    ["zh-MO", "zh-TW"],
    ["zh-Hant", "zh-TW"],
    ["zh-Hant-TW", "zh-TW"],
    ["zh_TW", "zh-TW"],
    ["zh-CN", "zh"],
    ["zh-Hans", "zh"],
    ["zh-SG", "zh"],
    ["zh", "zh"],
    ["en-US", "en"],
    ["ja", "ja"],
    ["xx-YY", null],
    ["", null],
  ])("%s -> %s", (tag, expected) => {
    expect(matchLocaleTag(tag)).toBe(expected)
  })
})

describe("detectFromAcceptLanguage", () => {
  it("prefers the highest q value", () => {
    expect(detectFromAcceptLanguage("zh-CN,zh;q=0.9,en;q=0.8")).toBe("zh")
    expect(detectFromAcceptLanguage("zh-TW,zh;q=0.9,en;q=0.8")).toBe("zh-TW")
    expect(detectFromAcceptLanguage("en;q=0.5,zh-HK;q=0.9")).toBe("zh-TW")
  })

  it("skips unsupported tags and returns null when nothing matches", () => {
    expect(detectFromAcceptLanguage("xx,ko;q=0.3")).toBe("ko")
    expect(detectFromAcceptLanguage("xx,yy")).toBeNull()
    expect(detectFromAcceptLanguage("")).toBeNull()
  })
})

describe("siteLocale", () => {
  it("maps zh-TW to zh for one.fim.ai pages and keeps others", () => {
    expect(siteLocale("zh-TW")).toBe("zh")
    expect(siteLocale("ja")).toBe("ja")
  })
})

describe("buildMessages fallback", () => {
  let root: string

  beforeEach(() => {
    root = fs.mkdtempSync(path.join(os.tmpdir(), "fim-i18n-"))
    fs.mkdirSync(path.join(root, "en"))
    fs.writeFileSync(
      path.join(root, "en", "common.json"),
      JSON.stringify({ save: "Save", cancel: "Cancel" }),
    )
    fs.writeFileSync(path.join(root, "en", "auth.json"), JSON.stringify({ login: "Log in" }))
  })

  afterEach(() => {
    fs.rmSync(root, { recursive: true, force: true })
  })

  it("falls back to English when the locale has no directory", () => {
    const messages = buildMessages("zh-TW", root)
    expect(messages).toEqual({
      common: { save: "Save", cancel: "Cancel" },
      auth: { login: "Log in" },
    })
  })

  it("overlays translated keys and keeps English for the rest", () => {
    fs.mkdirSync(path.join(root, "zh-TW"))
    fs.writeFileSync(path.join(root, "zh-TW", "common.json"), JSON.stringify({ save: "儲存" }))
    const messages = buildMessages("zh-TW", root)
    expect(messages.common).toEqual({ save: "儲存", cancel: "Cancel" })
    expect(messages.auth).toEqual({ login: "Log in" })
  })
})
