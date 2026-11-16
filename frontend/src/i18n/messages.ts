import fs from "fs"
import path from "path"
import { fallbackChain, type Locale } from "./locales"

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

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

/** *over* on top of *base*, key by key at every depth; neither is changed. */
export function deepMerge(
  base: Record<string, unknown>,
  over: Record<string, unknown>,
): Record<string, unknown> {
  const merged: Record<string, unknown> = { ...base }
  for (const [key, value] of Object.entries(over)) {
    const under = merged[key]
    merged[key] = isPlainObject(under) && isPlainObject(value) ? deepMerge(under, value) : value
  }
  return merged
}

/**
 * The messages of *locale*, each key taken from the most specific locale of
 * its fallback chain that has it (zh-TW → zh → en), at every nesting depth,
 * so untranslated keys and missing namespaces never show MISSING_MESSAGE.
 */
export function buildMessages(locale: Locale, root: string): Messages {
  let merged: Record<string, unknown> = {}
  for (const layer of [...fallbackChain(locale)].reverse()) {
    merged = deepMerge(merged, loadMessages(layer, root))
  }
  return merged as Messages
}
