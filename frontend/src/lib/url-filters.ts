/**
 * Filter state kept in the URL query: reading a value back safely and
 * writing a set of values without touching the other parameters.
 */

/** Anything with `get`, such as `URLSearchParams` or `ReadonlyURLSearchParams`. */
export interface QueryReader {
  get(name: string): string | null
}

/** `raw` when it is one of `allowed`, otherwise `fallback`. */
export function parseEnumParam<T extends string>(
  raw: string | null,
  allowed: readonly T[],
  fallback: T,
): T {
  return raw !== null && (allowed as readonly string[]).includes(raw) ? (raw as T) : fallback
}

/** A page number of 1 or more; anything else reads as 1. */
export function parsePageParam(raw: string | null): number {
  if (raw === null || !/^\d+$/.test(raw)) return 1
  const page = Number(raw)
  return Number.isSafeInteger(page) && page >= 1 ? page : 1
}

/**
 * A copy of `current` with each entry set, or removed when its value equals
 * its default (a default value is no parameter). Other parameters are kept.
 */
export function withFilterParams(
  current: QueryReader & { toString(): string },
  entries: { key: string; value: string | number; defaultValue: string | number }[],
): URLSearchParams {
  const next = new URLSearchParams(current.toString())
  for (const { key, value, defaultValue } of entries) {
    const text = String(value)
    if (text === "" || text === String(defaultValue)) next.delete(key)
    else next.set(key, text)
  }
  return next
}
