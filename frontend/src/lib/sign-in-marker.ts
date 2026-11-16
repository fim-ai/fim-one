/**
 * A sign-in this tab started, so that `/auth/callback` takes tokens only
 * from a sign-in it is expecting.
 *
 * The page that sends the browser to a provider (the sign-in page's provider
 * and SSO buttons) writes a random marker to `sessionStorage` just before it
 * leaves. The callback page takes tokens from the URL fragment only while a
 * fresh marker is there, and removes it either way. A link from somewhere
 * else to `/auth/callback#access_token=…` finds no marker: another site
 * cannot write this site's `sessionStorage`, and a new tab starts without it.
 */

const KEY = "fim_sign_in_pending"

/** How long after leaving a sign-in may come back: the server's flow lasts 10 minutes. */
export const SIGN_IN_MARKER_TTL_MS = 10 * 60 * 1000

function randomId(): string {
  const bytes = new Uint8Array(16)
  crypto.getRandomValues(bytes)
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("")
}

/** Record that this tab is leaving for a provider's sign-in. */
export function markSignInStarted(now: number = Date.now()): void {
  try {
    sessionStorage.setItem(KEY, `${randomId()}.${now}`)
  } catch {
    // Storage refused: the callback will ask the person to sign in again.
  }
}

/**
 * Whether this tab started the sign-in that is coming back, within the
 * marker's lifetime. The marker is removed: it answers once.
 */
export function takeSignInMarker(now: number = Date.now()): boolean {
  let value: string | null = null
  try {
    value = sessionStorage.getItem(KEY)
    sessionStorage.removeItem(KEY)
  } catch {
    return false
  }
  if (!value) return false
  const match = /^[0-9a-f]{32}\.(\d+)$/.exec(value)
  if (!match) return false
  const startedAt = Number(match[1])
  return now >= startedAt && now - startedAt <= SIGN_IN_MARKER_TTL_MS
}
