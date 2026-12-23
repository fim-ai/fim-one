/**
 * An agent's model parameters as the settings form edits them.
 *
 * The values are stored in the agent's `model_config_json` (and the
 * knowledge-base `top_k` in `grounding_config`); the server checks the same
 * bounds (`core/agent/tuning.py`). A response-style preset is only a set of
 * sampling values: choosing one fills them in, and the form shows the preset
 * whose values match what is set.
 */

export const TEMPERATURE_MAX = 2
export const MAX_OUTPUT_TOKENS_MAX = 1_000_000
/** The deployment's tool-round limit when the server does not say (REACT_MAX_ITERATIONS default). */
export const MAX_ITERATIONS_DEFAULT_LIMIT = 20
export const KB_TOP_K_MAX = 50

export const REASONING_EFFORTS = ["off", "low", "medium", "high"] as const
export type ReasoningEffort = (typeof REASONING_EFFORTS)[number]

/** What a failed tool call does to the other calls of its step; unset keeps the server's setting. */
export const TOOL_ERROR_POLICIES = ["continue", "cancel"] as const
export type ToolErrorPolicy = (typeof TOOL_ERROR_POLICIES)[number]

export const RESPONSE_STYLES = ["precise", "balanced", "creative"] as const
export type ResponseStyle = (typeof RESPONSE_STYLES)[number]

export interface SamplingValues {
  temperature: number | null
  topP: number | null
}

export const RESPONSE_STYLE_PRESETS: Record<ResponseStyle, { temperature: number; topP: number }> = {
  precise: { temperature: 0.2, topP: 0.8 },
  balanced: { temperature: 0.7, topP: 0.9 },
  creative: { temperature: 1.1, topP: 0.95 },
}

/** The preset the values match, `custom` when set otherwise, `default` when both are unset. */
export function matchResponseStyle(values: SamplingValues): ResponseStyle | "custom" | "default" {
  if (values.temperature == null && values.topP == null) return "default"
  for (const style of RESPONSE_STYLES) {
    const preset = RESPONSE_STYLE_PRESETS[style]
    if (values.temperature === preset.temperature && values.topP === preset.topP) return style
  }
  return "custom"
}

/** A stored number, or null when it is not one (so the form's dirty check stays symmetric). */
export function storedNumber(raw: unknown): number | null {
  return typeof raw === "number" && Number.isFinite(raw) ? raw : null
}

export function storedReasoningEffort(raw: unknown): ReasoningEffort | null {
  return REASONING_EFFORTS.includes(raw as ReasoningEffort) ? (raw as ReasoningEffort) : null
}

export function storedToolErrorPolicy(raw: unknown): ToolErrorPolicy | null {
  return TOOL_ERROR_POLICIES.includes(raw as ToolErrorPolicy) ? (raw as ToolErrorPolicy) : null
}

/**
 * The value of a whole-number field, `null` when empty, or `"invalid"` when
 * it is not a whole number from 1 to `max`.
 */
export function parseWholeNumber(text: string, max: number): number | null | "invalid" {
  const trimmed = text.trim()
  if (!trimmed) return null
  if (!/^\d+$/.test(trimmed)) return "invalid"
  const value = Number(trimmed)
  return value >= 1 && value <= max ? value : "invalid"
}

/** Set or remove *key* in a copy of *config*. */
export function withValue(
  config: Record<string, unknown>,
  key: string,
  value: unknown,
): Record<string, unknown> {
  const next = { ...config }
  if (value === null || value === undefined) delete next[key]
  else next[key] = value
  return next
}
