import { oauth2Api } from "@/lib/api"
import { isSafeRedirectPath } from "@/lib/safe-redirect"
import type { OAuthResourceType } from "@/types/oauth"

/** Where the callback page returns to: the page the authorization started on. */
const RETURN_KEY = "fim_oauth2_return"

/** The address every provider sends the browser back to (FRONTEND_URL on the server). */
export function oauthRedirectUri(): string {
  if (typeof window === "undefined") return "/oauth2/callback"
  return `${window.location.origin}/oauth2/callback`
}

/**
 * Start an authorization for the current user and send the browser to the
 * provider. Rejects with the API error when the server refuses to start.
 */
export async function startOAuthAuthorization(type: OAuthResourceType, id: string): Promise<void> {
  const { authorize_url } = await oauth2Api.authorize(type, id)
  try {
    sessionStorage.setItem(RETURN_KEY, `${window.location.pathname}${window.location.search}`)
  } catch {
    // Without storage the callback page links back to the resource instead.
  }
  window.location.assign(authorize_url)
}

/** The page to return to after the callback, taken once; `null` when none was kept. */
export function takeOAuthReturnPath(): string | null {
  try {
    const value = sessionStorage.getItem(RETURN_KEY)
    sessionStorage.removeItem(RETURN_KEY)
    return isSafeRedirectPath(value) ? value : null
  } catch {
    return null
  }
}

/** The page a resource is managed on, for when no return path was kept. */
export function resourcePath(type: OAuthResourceType, id: string): string {
  return type === "connector" ? `/connectors/${encodeURIComponent(id)}` : "/connectors?tab=mcp"
}
