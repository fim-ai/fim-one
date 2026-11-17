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
