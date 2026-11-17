import type { OAuthClientInput, OAuthClientView } from "./oauth"

export interface MCPServerResponse {
  id: string
  user_id: string
  name: string
  description: string | null
  transport: "stdio" | "sse" | "streamable_http"
  command: string | null
  args: string[] | null
  env: Record<string, string> | null
  url: string | null
  working_dir: string | null
  headers: Record<string, string> | null
  is_active: boolean
  tool_count: number
  publish_status: string | null
  reviewed_by: string | null
  reviewed_at: string | null
  review_note: string | null
  allow_fallback: boolean
  /** Fallback is off and the URL or launch arguments carry a credential: only the owner can connect. */
  address_private?: boolean
  /** For the owner of a shared server: why others cannot use it as saved. */
  warning?: string | null
  /** With `warning`: which part of the address counted (never its value). */
  warning_reasons?: string[]
  /**
   * Why this stdio server is not started, when it is not:
   * `stdio_mcp_disabled` (stdio is off on the instance) or
   * `stdio_mcp_owner_not_admin` (its owner is not an active system administrator).
   */
  stdio_blocked?: string | null
  my_has_credentials: boolean
  visibility?: string
  org_id?: string | null
  /** "oauth2": each user authorizes with their own account. */
  auth_type?: "none" | "oauth2"
  /** The owner only: the OAuth client and endpoints, never the secret. */
  oauth_config?: OAuthClientView | null
  /** Whether the current user holds an OAuth token for this server. */
  my_oauth_authorized?: boolean
  /** Tools (by their name on the server) that are not offered. */
  disabled_tools?: string[]
  tool_timeout_seconds?: number | null
  /** Connection attempts in a row that failed. */
  connect_failures?: number
  created_at: string
  updated_at: string | null
}

export interface MCPToolInfo {
  name: string
  description: string
  enabled: boolean
}

export interface MCPMyCredentialStatus {
  has_credentials: boolean
  env_keys: string[]
  env: Record<string, string>
  header_keys: string[]
  headers: Record<string, string>
}

export interface MCPServerCreate {
  name: string
  description?: string | null
  transport: "stdio" | "sse" | "streamable_http"
  command?: string | null
  args?: string[] | null
  env?: Record<string, string> | null
  url?: string | null
  working_dir?: string | null
  headers?: Record<string, string> | null
  is_active?: boolean
  allow_fallback?: boolean
  auth_type?: "none" | "oauth2"
  oauth_config?: OAuthClientInput | null
  disabled_tools?: string[] | null
  tool_timeout_seconds?: number | null
}

export interface MCPServerUpdate {
  name?: string
  description?: string | null
  transport?: "stdio" | "sse" | "streamable_http"
  command?: string | null
  args?: string[] | null
  env?: Record<string, string> | null
  url?: string | null
  working_dir?: string | null
  headers?: Record<string, string> | null
  is_active?: boolean
  allow_fallback?: boolean
  auth_type?: "none" | "oauth2"
  oauth_config?: OAuthClientInput | null
  disabled_tools?: string[] | null
  tool_timeout_seconds?: number | null
}
