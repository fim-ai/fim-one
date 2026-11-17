import { readFileSync } from "fs"
import path from "path"
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest"

const FIM = "https://fim.example.com"

interface Mounted {
  open: () => void
  close: () => void
  setPageContext: (ctx: unknown) => void
  setBusinessRef: (ref: string | null) => void
  destroy: () => void
}
type FimEmbed = { mount: (options: Record<string, unknown>) => Mounted; version: string }

beforeAll(() => {
  const code = readFileSync(path.resolve(__dirname, "../../../../public/embed/fim-embed-v1.js"), "utf-8")
  new Function(code)()
})

afterEach(() => {
  document.body.innerHTML = ""
})

function setup(options: Record<string, unknown> = {}) {
  const container = document.createElement("div")
  document.body.appendChild(container)
  const getToken = vi.fn(async () => "tok-1")
  const chat = (window as unknown as { FimEmbed: FimEmbed }).FimEmbed.mount({
    baseUrl: `${FIM}/`,
    key: "key-1",
    getToken,
    businessRef: "HT-1",
    container,
    ...options,
  })
  const iframe = (options.container === undefined ? container : document.body).querySelector("iframe") ??
    document.querySelector("iframe")
  if (!iframe || !iframe.contentWindow) throw new Error("no iframe")
  const posted = vi.spyOn(iframe.contentWindow, "postMessage").mockImplementation(() => undefined)
  const fromFrame = (data: unknown, origin = FIM, source: unknown = iframe.contentWindow) =>
    window.dispatchEvent(new MessageEvent("message", { data, origin, source: source as Window }))
  return { chat, iframe, getToken, posted, fromFrame }
}

const ready = { source: "fim-embed", v: 1, type: "ready" }
const flush = () => new Promise((r) => setTimeout(r, 0))

describe("the bootstrap script", () => {
  it("frames the key's chat page and answers its ready with a token, to its origin only", async () => {
    const { chat, iframe, getToken, posted, fromFrame } = setup()
    expect(iframe.src).toBe(`${FIM}/embed/chat?key=key-1`)
    fromFrame(ready)
    await flush()
    expect(getToken).toHaveBeenCalledTimes(1)
    expect(posted).toHaveBeenCalledWith(
      { type: "init", token: "tok-1", businessRef: "HT-1", pageContext: null, source: "fim-embed-host", v: 1 },
      FIM,
    )
    chat.setBusinessRef("HT-2")
    chat.setPageContext({ fields: { s: "draft" } })
    expect(posted).toHaveBeenCalledWith(expect.objectContaining({ type: "business_ref", businessRef: "HT-2" }), FIM)
    expect(posted).toHaveBeenCalledWith(expect.objectContaining({ type: "context", pageContext: { fields: { s: "draft" } } }), FIM)
    for (const call of posted.mock.calls) expect(call[1]).toBe(FIM)
    chat.destroy()
  })

  it("ignores messages from another origin, another window or another protocol", async () => {
    const { chat, getToken, fromFrame } = setup()
    fromFrame(ready, "https://evil.example.com")
    fromFrame(ready, FIM, window)
    fromFrame({ ...ready, v: 2 })
    fromFrame({ ...ready, source: "other" })
    await flush()
    expect(getToken).not.toHaveBeenCalled()
    chat.destroy()
  })

  it("renews the token when the frame asks", async () => {
    const { chat, getToken, posted, fromFrame } = setup()
    getToken.mockResolvedValueOnce("tok-2")
    fromFrame({ source: "fim-embed", v: 1, type: "token_request" })
    await flush()
    expect(posted).toHaveBeenCalledWith(expect.objectContaining({ type: "token", token: "tok-2" }), FIM)
    chat.destroy()
  })

  it("without a container, opens and closes a floating panel", () => {
    const getToken = vi.fn(async () => "t")
    const chat = (window as unknown as { FimEmbed: FimEmbed }).FimEmbed.mount({ baseUrl: FIM, key: "k", getToken })
    const button = document.querySelector("button") as HTMLButtonElement
    const panel = document.querySelector("iframe")?.parentElement as HTMLElement
    expect(panel.style.display).toBe("none")
    button.click()
    expect(panel.style.display).toBe("block")
    const iframe = document.querySelector("iframe") as HTMLIFrameElement
    window.dispatchEvent(
      new MessageEvent("message", {
        data: { source: "fim-embed", v: 1, type: "close" },
        origin: FIM,
        source: iframe.contentWindow as Window,
      }),
    )
    expect(panel.style.display).toBe("none")
    chat.destroy()
    expect(document.querySelector("iframe")).toBeNull()
  })

  it("refuses to mount without what it needs", () => {
    const mount = (window as unknown as { FimEmbed: FimEmbed }).FimEmbed.mount
    expect(() => mount({ key: "k", getToken: () => "t" })).toThrow()
    expect(() => mount({ baseUrl: FIM, key: "k" })).toThrow()
  })
})
