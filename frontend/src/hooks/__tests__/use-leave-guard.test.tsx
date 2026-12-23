import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react"

import { useLeaveGuard } from "@/hooks/use-leave-guard"
import { mayLeaveFor } from "@/lib/leave-request"

const push = vi.hoisted(() => vi.fn())
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }))

const followed = vi.fn()

function Page({ dirty }: { dirty: boolean }) {
  const guard = useLeaveGuard(dirty)
  const link = (href: string, text: string, target?: string) => (
    <a
      href={href}
      target={target}
      onClick={(e) => {
        e.preventDefault()
        followed(text)
      }}
    >
      {text}
    </a>
  )
  return (
    <>
      {link("/kb?tab=files", "sidebar")}
      {link(window.location.pathname + "?tab=x", "same page")}
      {link("https://example.test/", "outside")}
      {link("/kb", "new tab", "_blank")}
      <output>{guard.pending ?? "none"}</output>
      <button onClick={guard.leave}>leave</button>
      <button onClick={guard.stay}>stay</button>
    </>
  )
}

const pending = () => screen.getByRole("status").textContent
const click = (text: string, init = {}) => fireEvent.click(screen.getByText(text), init)

beforeEach(() => vi.clearAllMocks())
afterEach(cleanup)

describe("useLeaveGuard", () => {
  it("holds a click on another page's link until the reader leaves", () => {
    render(<Page dirty />)
    click("sidebar")
    expect(followed).not.toHaveBeenCalled()
    expect(pending()).toBe("/kb?tab=files")
    click("leave")
    expect(push).toHaveBeenCalledWith("/kb?tab=files")
    expect(pending()).toBe("none")
  })

  it("holds a shortcut that opens another page", () => {
    const { rerender } = render(<Page dirty />)
    act(() => expect(mayLeaveFor("/new")).toBe(false))
    expect(pending()).toBe("/new")
    click("stay")
    rerender(<Page dirty={false} />)
    expect(mayLeaveFor("/new")).toBe(true)
  })

  it("stays on the page when asked to", () => {
    render(<Page dirty />)
    click("sidebar")
    click("stay")
    expect(push).not.toHaveBeenCalled()
    expect(pending()).toBe("none")
  })

  it("lets links pass that keep the page, and every link without edits", () => {
    const { rerender } = render(<Page dirty />)
    for (const text of ["same page", "outside", "new tab"]) click(text)
    click("sidebar", { metaKey: true })
    expect(followed).toHaveBeenCalledTimes(4)
    rerender(<Page dirty={false} />)
    click("sidebar")
    expect(followed).toHaveBeenCalledTimes(5)
    expect(pending()).toBe("none")
  })

  it("has the browser ask before the tab closes, only with edits", () => {
    const leaving = () => {
      const event = new Event("beforeunload", { cancelable: true })
      act(() => void window.dispatchEvent(event))
      return event.defaultPrevented
    }
    const { rerender } = render(<Page dirty />)
    expect(leaving()).toBe(true)
    rerender(<Page dirty={false} />)
    expect(leaving()).toBe(false)
  })
})
