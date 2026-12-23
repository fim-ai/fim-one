import { afterEach, beforeAll, describe, expect, it, vi } from "vitest"
import { act, cleanup, fireEvent, render } from "@testing-library/react"

import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"

beforeAll(() => {
  Element.prototype.scrollIntoView = vi.fn()
  Element.prototype.hasPointerCapture = vi.fn(() => false)
})
afterEach(cleanup)

describe("Select in a form", () => {
  function show(onValueChange: (value: string) => void) {
    return render(
      <form>
        <Select value="none" onValueChange={onValueChange}>
          <SelectTrigger>
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="none">None</SelectItem>
            <SelectItem value="oauth2">OAuth</SelectItem>
          </SelectContent>
        </Select>
      </form>,
    )
  }

  it("does not pass on the empty value the hidden element reports", () => {
    const onValueChange = vi.fn()
    const { container } = show(onValueChange)
    const native = container.querySelector("select")
    expect(native).not.toBeNull()

    // What the browser does when the element has no option for the value.
    act(() => {
      native!.selectedIndex = -1
      fireEvent.change(native!)
    })

    expect(onValueChange).not.toHaveBeenCalledWith("")
  })

  it("passes on a choice", () => {
    const onValueChange = vi.fn()
    const { container } = show(onValueChange)
    const native = container.querySelector("select")!

    fireEvent.change(native, { target: { value: "oauth2" } })

    expect(onValueChange).toHaveBeenCalledWith("oauth2")
  })
})
