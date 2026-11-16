import fs from "fs"
import os from "os"
import path from "path"
import { afterEach, beforeEach, describe, expect, it } from "vitest"
import {
  LANGUAGE_OPTIONS,
  SUPPORTED_LOCALES,
  detectFromAcceptLanguage,
  fallbackChain,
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

describe("fallbackChain", () => {
  it("puts Simplified Chinese between Traditional Chinese and English", () => {
    expect(fallbackChain("zh-TW")).toEqual(["zh-TW", "zh", "en"])
    expect(fallbackChain("ja")).toEqual(["ja", "en"])
    expect(fallbackChain("en")).toEqual(["en"])
  })
})

describe("buildMessages fallback", () => {
  let root: string

  function write(locale: string, ns: string, body: unknown) {
    fs.mkdirSync(path.join(root, locale), { recursive: true })
    fs.writeFileSync(path.join(root, locale, `${ns}.json`), JSON.stringify(body))
  }

  beforeEach(() => {
    root = fs.mkdtempSync(path.join(os.tmpdir(), "fim-i18n-"))
    write("en", "common", { save: "Save", cancel: "Cancel", menu: { open: "Open", close: "Close" } })
    write("en", "auth", { login: "Log in", logout: "Log out" })
    write("zh", "common", { save: "保存", cancel: "取消", menu: { open: "打开", close: "关闭" } })
    write("zh", "auth", { login: "登录" })
  })

  afterEach(() => {
    fs.rmSync(root, { recursive: true, force: true })
  })

  it("shows Simplified Chinese, then English, when zh-TW has no directory", () => {
    expect(buildMessages("zh-TW", root)).toEqual({
      common: { save: "保存", cancel: "取消", menu: { open: "打开", close: "关闭" } },
      auth: { login: "登录", logout: "Log out" },
    })
  })

  it("uses zh-TW for the namespaces it has and zh for the others", () => {
    write("zh-TW", "auth", { login: "登入", logout: "登出" })
    const messages = buildMessages("zh-TW", root)
    expect(messages.auth).toEqual({ login: "登入", logout: "登出" })
    expect(messages.common).toEqual({
      save: "保存", cancel: "取消", menu: { open: "打开", close: "关闭" },
    })
  })

  it("falls back key by key inside nested objects", () => {
    write("zh-TW", "common", { save: "儲存", menu: { open: "開啟" } })
    expect(buildMessages("zh-TW", root).common).toEqual({
      save: "儲存", cancel: "取消", menu: { open: "開啟", close: "关闭" },
    })
  })

  it("other locales fall back to English only, also inside nested objects", () => {
    write("ja", "common", { menu: { open: "開く" } })
    expect(buildMessages("ja", root).common).toEqual({
      save: "Save", cancel: "Cancel", menu: { open: "開く", close: "Close" },
    })
  })

  it("English is English", () => {
    expect(buildMessages("en", root).auth).toEqual({ login: "Log in", logout: "Log out" })
  })
})
