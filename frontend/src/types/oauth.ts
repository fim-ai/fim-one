/** A stored OAuth client as its owner is shown it. */
export interface OAuthClientView {
  client_id?: string
  authorization_endpoint?: string
  token_endpoint?: string
  revocation_endpoint?: string
  scope?: string
  token_endpoint_auth_method?: string
  resource?: string
  issuer?: string
  registered?: boolean
  iss_supported?: boolean
  /** The issuer was left blank and is the authorization endpoint's origin. */
  issuer_defaulted?: boolean
  has_client_secret?: boolean
}

/** What an owner submits; a left-out `client_secret` keeps the stored one. */
export interface OAuthClientInput {
  client_id?: string | null
  client_secret?: string | null
  authorization_endpoint?: string | null
  token_endpoint?: string | null
  revocation_endpoint?: string | null
  scope?: string | null
  issuer?: string | null
}

/** The current user's authorization of one resource (no token is ever sent). */
export interface OAuthStatus {
  authorized: boolean
  expires_at: string | null
  scope: string | null
  has_refresh_token: boolean
  configured?: boolean
}

export type OAuthResourceType = "connector" | "mcp_server"
