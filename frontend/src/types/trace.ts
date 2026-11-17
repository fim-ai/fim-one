/** A chat turn's trace, as `/turns/{turn_id}` and the admin trace endpoints return it. */

export type TraceNodeKind =
  | "model"
  | "tool"
  | "step"
  | "phase"
  | "confirmation"
  | "question"
  | "answer"
  | "compaction"
  | "error"
  | "blocked"
  | "inject"
  | "verification"

export interface TraceNode {
  id: string
  kind: TraceNodeKind | string
  name: string
  /** A plan step's task or a confirmation's title; owner only. */
  label: string | null
  /** ok / error / unfinished / waiting / skipped / rejected / expired … */
  status: string
  started_at: string
  ended_at: string | null
  offset_ms: number
  duration_ms: number
  instant: boolean
  attrs: Record<string, unknown>
  /** Previews; null for anyone but the conversation's owner. */
  input: unknown
  output: unknown
  error: string | null
  children: TraceNode[]
}

export interface TraceUsageRow {
  model: string | null
  entry: string
  prompt_tokens: number | null
  completion_tokens: number | null
  cache_read_tokens: number | null
  cache_creation_tokens: number | null
  total_tokens: number
  estimated: boolean
}

export interface TurnTrace {
  conversation_id: string
  turn_id: string | null
  mode: string | null
  agent_id: string | null
  started_at: string
  ended_at: string | null
  duration_ms: number
  outcome: string | null
  /** Why the platform closed the turn (server stopped, process lost, time limit…). */
  closed_because: string | null
  event_count: number
  events_truncated: boolean
  max_events: number
  content_included: boolean
  query: unknown
  counts: {
    model_steps: number
    plan_steps: number
    tool_calls: number
    tool_errors: number
    errors: number
    waits: number
  }
  breakdown: {
    model_ms: number
    tool_ms: number
    wait_ms: number
    answer_ms: number
  }
  /** null: the usage ledger has no rows that name this turn. */
  usage: { rows: TraceUsageRow[]; total_tokens: number } | null
  nodes: TraceNode[]
}

export interface TurnSummary {
  /** null in an organization's list for a turn of someone outside it: it cannot be opened. */
  conversation_id: string | null
  turn_id: string
  started_at: string
  ended_at: string | null
  duration_ms: number | null
  mode: string | null
  outcome: string | null
  user_id: string | null
  agent_id: string | null
  model_steps: number
  plan_steps: number
  tool_calls: number
  tool_errors: number
  errored: boolean
  total_tokens: number | null
  user_label?: string | null
  agent_name?: string | null
  /** Owner's list only: the assistant messages the turn wrote. */
  message_ids?: string[]
}
