import type { UserInfo } from "@/types/auth"
import { markSignInStarted } from "@/lib/sign-in-marker"

/** Sign-in providers configured through the environment; every other one is a configured identity provider. */
export const BUILT_IN_PROVIDERS: readonly string[] = ["github", "google", "discord", "feishu"]

/**
 * Whether the account is linked to a configured identity provider (OIDC, CAS).
 * Signing such an account out also asks the server where the provider's own
 * session ends.
 */
export function usesIdentityProvider(user: Pick<UserInfo, "oauth_bindings"> | null | undefined): boolean {
  return (user?.oauth_bindings ?? []).some((binding) => !BUILT_IN_PROVIDERS.includes(binding.provider))
}

/**
 * Whether a configured identity provider holds the account: it has no
 * password and every sign-in linked to it is such a provider. The server
 * refuses to set a password for a held account, to connect a social sign-in
 * to it and to let it remove the provider's link (403
 * `account_held_by_provider`), so the page does not offer those.
 */
export function heldByIdentityProvider(
  user: Pick<UserInfo, "oauth_bindings" | "has_password"> | null | undefined,
): boolean {
  const bindings = user?.oauth_bindings ?? []
  if (!user || user.has_password || bindings.length === 0) return false
  return bindings.every((binding) => !BUILT_IN_PROVIDERS.includes(binding.provider))
}

/**
 * Whether a session started through a configured identity provider: its
 * refresh token says `sso:<type>`. The server does not renew such a session
 * (401 `sso_session_ended`); when its access token runs out the user signs in
 * through the provider again, so the page does not ask for a renewal ahead of
 * time, which would only end the session early.
 */
export function sessionIsNotRenewed(refreshToken: string | null | undefined): boolean {
  try {
    const part = (refreshToken ?? "").split(".")[1]
    if (!part) return false
    const payload = JSON.parse(atob(part.replace(/-/g, "+").replace(/_/g, "/"))) as { method?: unknown }
    return typeof payload.method === "string" && payload.method.startsWith("sso:")
  } catch {
    return false
  }
}

/** The provider's logout address from the server's answer, if it is an http(s) address. */
export function providerLogoutUrl(answer: unknown): string | null {
  if (typeof answer !== "object" || answer === null) return null
  const url = (answer as { logout_url?: unknown }).logout_url
  if (typeof url !== "string") return null
  try {
    const parsed = new URL(url)
    return parsed.protocol === "https:" || parsed.protocol === "http:" ? url : null
  } catch {
    return null
  }
}

/**
 * Start a single sign-on: post an empty form to the provider's `authorize`
 * address and let the browser follow where the server sends it.
 *
 * A form, not a link and not `fetch`: the server starts a sign-in only for a
 * POST that comes from this site, and the cookie it sets has to land in a
 * top-level navigation to be there when the provider sends the browser back.
 */
export function startSsoSignIn(apiBaseUrl: string, providerId: string): void {
  markSignInStarted()
  const form = document.createElement("form")
  form.method = "POST"
  form.action = `${apiBaseUrl}/api/auth/sso/${encodeURIComponent(providerId)}/authorize`
  form.style.display = "none"
  document.body.appendChild(form)
  form.submit()
}
