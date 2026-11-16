/**
 * A path on this site that a `redirect` parameter may send the browser to.
 *
 * One leading slash followed by anything but another slash or a backslash:
 * `//evil.example` is another host to a browser, and so is `/\evil.example`.
 * Control characters are refused too, since browsers drop tabs and newlines
 * from a URL before reading it (`/\t/evil.example`).
 */
export function isSafeRedirectPath(value: string | null | undefined): value is string {
  if (!value || value[0] !== "/") return false
  if (value[1] === "/" || value[1] === "\\") return false
  // eslint-disable-next-line no-control-regex
  return !/[\u0000-\u001f\u007f]/.test(value)
}

/** *value* when it is a path on this site, else *fallback*. */
export function safeRedirectPath(value: string | null | undefined, fallback = "/"): string {
  return isSafeRedirectPath(value) ? value : fallback
}
