import fs from "fs"
import path from "path"
import type { Locale } from "./locales"

export type Messages = Record<string, Record<string, unknown>>

/**
 * Auto-discover all namespace JSON files under messages/{locale}/.
 * Workers just drop a .json file — no central registry to update.
 * A locale with no directory yet (e.g. before its first translation run)
 * returns an empty object.
 */
export function loadMessages(locale: Locale, root: string): Messages {
  const dir = path.join(root, locale)
  if (!fs.existsSync(dir)) return {}

  const messages: Messages = {}
  for (const file of fs.readdirSync(dir)) {
    if (!file.endsWith(".json")) continue
    const ns = file.replace(/\.json$/, "")
    const content = fs.readFileSync(path.join(dir, file), "utf-8")
    messages[ns] = JSON.parse(content)
  }
  return messages
}

/**
 * English as the base, the locale's keys on top (shallow per namespace), so
 * untranslated keys and missing namespaces show English instead of
 * MISSING_MESSAGE errors.
 */
export function buildMessages(locale: Locale, root: string): Messages {
  if (locale === "en") return loadMessages("en", root)
  const enMessages = loadMessages("en", root)
  const localeMessages = loadMessages(locale, root)

  const merged: Messages = { ...enMessages }
  for (const [ns, msgs] of Object.entries(localeMessages)) {
    merged[ns] = { ...enMessages[ns], ...msgs }
  }
  return merged
}
