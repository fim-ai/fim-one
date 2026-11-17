/**
 * Who may frame the embedded chat: the `frame-ancestors` directive for one
 * embed key. Used by `src/middleware.ts` on `/embed/*`; every other page is
 * framed by its own origin only (`next.config.ts`).
 */

const ORIGIN = /^https?:\/\/(\[[0-9a-f:.]+\]|[a-z0-9.-]+)(:\d{1,5})?$/

/** The `Content-Security-Policy` value allowing *origins*; `'none'` without any. */
export function frameAncestors(origins: readonly string[]): string {
  // The server checked them; this only refuses anything that would widen
  // the directive (a space, a `*`, a scheme-only source).
  const safe = origins.filter((o) => ORIGIN.test(o))
  // Images only from this site: a picture the model wrote cannot call out.
  return `frame-ancestors ${safe.length ? safe.join(" ") : "'none'"}; img-src 'self' data: blob:`
}

/** The embed key id named by an embedded page's URL (`?key=`), if well formed. */
export function embedKeyParam(search: URLSearchParams): string | null {
  const key = search.get("key")
  return key && /^[A-Za-z0-9-]{1,64}$/.test(key) ? key : null
}
