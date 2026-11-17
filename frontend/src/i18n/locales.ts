/**
 * Supported UI locales. Client-safe (no Node APIs), shared by the request
 * config, the language pickers and their tests.
 *
 * Adding a locale also needs the backend locale patterns in
 * `src/fim_one/web/schemas/auth.py` and `TARGET_LOCALES` in
 * `scripts/translate.py`; see "Adding a new locale" in CLAUDE.md.
 */
export const SUPPORTED_LOCALES = ["en", "zh", "zh-TW", "ja", "ko", "de", "fr"] as const
export type Locale = (typeof SUPPORTED_LOCALES)[number]
export const DEFAULT_LOCALE: Locale = "en"

/** Options for the language pickers ("auto" = follow the browser). */
export const LANGUAGE_OPTIONS: ReadonlyArray<{ value: "auto" | Locale; label: string }> = [
  { value: "auto", label: "Auto" },
  { value: "en", label: "English" },
  { value: "zh", label: "简体中文" },
  { value: "zh-TW", label: "繁體中文" },
  { value: "ja", label: "日本語" },
  { value: "ko", label: "한국어" },
  { value: "de", label: "Deutsch" },
  { value: "fr", label: "Français" },
]

export function isSupportedLocale(v: string): v is Locale {
  return (SUPPORTED_LOCALES as readonly string[]).includes(v)
}

/** Region and script subtags that mean Traditional Chinese. */
const TRADITIONAL_CHINESE_SUBTAGS = new Set(["tw", "hk", "mo", "hant"])

/**
 * Map one BCP 47 tag (any case) to a supported locale.
 * "zh-TW" / "zh-HK" / "zh-Hant-*" → "zh-TW"; "zh-CN" / "zh-Hans" / "zh" → "zh";
 * "en-US" → "en"; unknown → null.
 */
export function matchLocaleTag(tag: string): Locale | null {
  const parts = tag.trim().toLowerCase().split(/[-_]/).filter(Boolean)
  if (parts.length === 0) return null
  const [lang, ...rest] = parts
  if (lang === "zh") {
    return rest.some((p) => TRADITIONAL_CHINESE_SUBTAGS.has(p)) ? "zh-TW" : "zh"
  }
  return isSupportedLocale(lang) ? lang : null
}

/**
 * Parse an Accept-Language header and return the best supported locale.
 * e.g. "zh-CN,zh;q=0.9,en;q=0.8" → "zh", "zh-TW,zh;q=0.9" → "zh-TW"
 */
export function detectFromAcceptLanguage(header: string): Locale | null {
  const entries = header
    .split(",")
    .map((part) => {
      const [tag, qPart] = part.trim().split(";")
      const q = qPart ? parseFloat(qPart.replace(/q=/, "")) : 1
      return { tag: tag.trim(), q: Number.isNaN(q) ? 0 : q }
    })
    .filter((e) => e.tag)
  entries.sort((a, b) => b.q - a.q)

  for (const { tag } of entries) {
    const match = matchLocaleTag(tag)
    if (match) return match
  }
  return null
}

/** What stands in for a locale's missing text, before English. */
const FALLBACKS: Partial<Record<Locale, Locale[]>> = { "zh-TW": ["zh"] }

/**
 * The locales whose messages make up *locale*'s, most specific first:
 * "zh-TW" → ["zh-TW", "zh", "en"], "ja" → ["ja", "en"], "en" → ["en"].
 * Mirrors ``fim_one.web.locales.fallback_chain``.
 */
export function fallbackChain(locale: Locale): Locale[] {
  return [...new Set<Locale>([locale, ...(FALLBACKS[locale] ?? []), DEFAULT_LOCALE])]
}

/** Locale segment for one.fim.ai legal pages, which have no zh-TW variant. */
export function siteLocale(locale: string): string {
  return locale === "zh-TW" ? "zh" : locale
}
