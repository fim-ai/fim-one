import { getRequestConfig } from "next-intl/server"
import { cookies, headers } from "next/headers"
import path from "path"
import {
  DEFAULT_LOCALE,
  detectFromAcceptLanguage,
  isSupportedLocale,
  type Locale,
} from "./locales"
import { buildMessages } from "./messages"

export default getRequestConfig(async () => {
  const cookieStore = await cookies()
  const raw = cookieStore.get("NEXT_LOCALE")?.value ?? ""

  let locale: Locale
  if (isSupportedLocale(raw)) {
    // User explicitly chose a locale
    locale = raw
  } else {
    // Auto: detect from browser Accept-Language header
    const headerStore = await headers()
    const acceptLang = headerStore.get("accept-language") ?? ""
    locale = detectFromAcceptLanguage(acceptLang) ?? DEFAULT_LOCALE
  }

  return {
    locale,
    messages: buildMessages(locale, path.join(process.cwd(), "messages")),
  }
})
