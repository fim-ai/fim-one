import { authApi } from "@/lib/api"
import { USER_KEY } from "@/lib/constants"
import type { UserInfo } from "@/types/auth"

/**
 * The language picked on the sign-in page, kept for this tab until the
 * sign-in it was picked for is done and the account can take it over.
 */
const KEY = "fim_login_language"

export function keepLoginLanguage(lang: string): void {
  try {
    if (lang === "auto") sessionStorage.removeItem(KEY)
    else sessionStorage.setItem(KEY, lang)
  } catch {
    // Without storage the account keeps its setting.
  }
}

/** The kept language, once. */
export function takeLoginLanguage(): string | null {
  try {
    const lang = sessionStorage.getItem(KEY)
    sessionStorage.removeItem(KEY)
    return lang
  } catch {
    return null
  }
}

/**
 * Hand the language picked on the sign-in page to an account that has none.
 * Its tokens must be stored already. True when the page to go to is
 * rendered in that language; the kept choice is used up either way.
 */
export async function giveLoginLanguage(user: Pick<UserInfo, "preferred_language">): Promise<boolean> {
  const picked = takeLoginLanguage()
  if (!picked || (user.preferred_language && user.preferred_language !== "auto")) return false
  try {
    const saved = await authApi.updateProfile({ preferred_language: picked })
    localStorage.setItem(USER_KEY, JSON.stringify(saved))
  } catch {
    // The page still follows the choice; the account keeps "auto".
  }
  // Signing in cleared the cookie; the next page is rendered by it.
  document.cookie = `NEXT_LOCALE=${picked}; path=/; max-age=${60 * 60 * 24 * 365}`
  return true
}
