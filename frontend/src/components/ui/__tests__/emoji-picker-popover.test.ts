import { describe, expect, it } from "vitest"
import { existsSync, readFileSync } from "fs"
import path from "path"
import { EMOJIBASE_URL } from "../emoji-picker-popover"

// The picker loads <url>/<locale>/data.json and messages.json; the files must
// be in public/ so that no CDN is needed (offline installs).
describe("emoji picker data", () => {
  const publicDir = path.resolve(__dirname, "../../../../public")

  it("is served by the portal, not a CDN", () => {
    expect(EMOJIBASE_URL.startsWith("/")).toBe(true)
  })

  it.each(["data.json", "messages.json"])("ships en/%s", (file) => {
    const full = path.join(publicDir, EMOJIBASE_URL, "en", file)
    expect(existsSync(full)).toBe(true)
    expect(() => JSON.parse(readFileSync(full, "utf8"))).not.toThrow()
  })
})
