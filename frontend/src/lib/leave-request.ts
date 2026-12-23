/** Sent on the document before code (a keyboard shortcut) leaves the page. */
export const LEAVE_REQUEST = "fim:leave-request"

/**
 * Whether the page may be left for *href* now. A page with unsaved edits
 * holds the request and asks the reader (see the leave guards), then goes
 * there itself.
 */
export function mayLeaveFor(href: string): boolean {
  return document.dispatchEvent(
    new CustomEvent<string>(LEAVE_REQUEST, { detail: href, cancelable: true }),
  )
}
