import { afterEach, describe, expect, it } from "vitest"
import { cleanup, render } from "@testing-library/react"

import { MarkdownContent, isLocalImageSrc } from "@/lib/markdown"

afterEach(cleanup)

describe("images in the embedded chat", () => {
  it("loads only this site's and data: images", () => {
    expect(isLocalImageSrc("data:image/png;base64,AAAA")).toBe(true)
    expect(isLocalImageSrc(`${window.location.origin}/uploads/a.png`)).toBe(true)
    expect(isLocalImageSrc("/uploads/a.png")).toBe(true)
    expect(isLocalImageSrc("https://tracker.example.com/p.gif?u=1")).toBe(false)
    expect(isLocalImageSrc("javascript:alert(1)")).toBe(false)
  })

  it("shows an outside image as a link, and leaves the site's own pages alone", () => {
    const md = "![pixel](https://tracker.example.com/p.gif)"
    const { container, unmount } = render(<MarkdownContent content={md} localImagesOnly />)
    expect(container.querySelector("img")).toBeNull()
    const link = container.querySelector("a")
    expect(link?.getAttribute("href")).toBe("https://tracker.example.com/p.gif")
    expect(link?.textContent).toBe("pixel")
    unmount()
    const site = render(<MarkdownContent content={md} />)
    expect(site.container.querySelector("img")?.getAttribute("src")).toBe("https://tracker.example.com/p.gif")
  })
})
