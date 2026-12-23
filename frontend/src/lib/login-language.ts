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
