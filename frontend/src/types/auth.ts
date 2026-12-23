import type { Locale } from "@/i18n/locales"

export interface OAuthBindingInfo {
  provider: string
  /** The provider's display name; `provider` is the id of a configured one. */
  name?: string | null
  email?: string | null
  display_name?: string | null
  bound_at: string
}

export interface UserInfo {
  id: string
  username: string | null
  display_name: string | null
  avatar: string | null
  is_admin: boolean
  system_instructions?: string | null
  preferred_language?: "auto" | Locale
  timezone?: string | null
  oauth_provider?: string | null
  email?: string | null
  has_password?: boolean
  oauth_bindings?: OAuthBindingInfo[]
  onboarding_completed: boolean
  has_connector?: boolean
  has_agent?: boolean
  has_conversation?: boolean
  security_notice?: SecurityNotice | null
}

/** One kind of thing switched off when the address was first verified. */
export interface SecurityNoticeItem {
  kind: string
  count: number
  /** `type` and `org_name` are set for shared items and subscriptions. */
  items: { id: string; name: string; role?: string; type?: string; org_name?: string | null }[]
}

/**
 * What was switched off when an emailed code first verified the account's
 * address (`/api/auth/me`), until the account holder dismisses it.
 */
export interface SecurityNotice {
  at: string
  sign_in: {
    password_removed?: boolean
    second_factor_removed?: boolean
    providers_unlinked?: string[]
    organizations_left?: { id: string; name: string }[]
    api_keys?: { id: string; name: string }[]
  }
  items: SecurityNoticeItem[]
  restorable: ("system_instructions" | "default_agent")[]
  /** `type:id` of the shared items that can be shared again from the notice. */
  restorable_shared?: string[]
  /** `type:id` of the subscriptions that can be taken out again from the notice. */
  restorable_subscriptions?: string[]
  /** `kind:id` of the items that are switched on again (read when the notice is loaded). */
  turned_back_on?: string[]
}

export interface ChangePasswordRequest {
  current_password: string
  new_password: string
}

export interface SetPasswordRequest {
  new_password: string
}

export interface TokenResponse {
  access_token: string
  refresh_token: string
  token_type: string
  expires_in: number
  user: UserInfo
}

export interface LoginRequest {
  email: string
  password: string
}

export interface LoginWithCodeRequest {
  email: string
  code: string
}

export interface RegisterRequest {
  password: string
  email: string
  invite_code?: string
  verification_code?: string
  privacy_accepted?: boolean
}

export interface SetupRequest {
  email: string
  password: string
  setup_token: string
}
