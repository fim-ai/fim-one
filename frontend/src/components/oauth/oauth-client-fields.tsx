"use client"

import { useTranslations } from "next-intl"
import { Input } from "@/components/ui/input"
import { Checkbox } from "@/components/ui/checkbox"
import { oauthRedirectUri } from "@/lib/oauth-authorize"
import type { OAuthClientInput, OAuthClientView } from "@/types/oauth"

export interface OAuthClientForm {
  client_id: string
  client_secret: string
  /** Remove the saved secret (only offered when one is saved). */
  clear_secret: boolean
  authorization_endpoint: string
  token_endpoint: string
  revocation_endpoint: string
  scope: string
  /** A connector's authorization server identifier (optional, checked against `iss`). */
  issuer: string
}

export const EMPTY_OAUTH_FORM: OAuthClientForm = {
  client_id: "",
  client_secret: "",
  clear_secret: false,
  authorization_endpoint: "",
  token_endpoint: "",
  revocation_endpoint: "",
  scope: "",
  issuer: "",
}

/** The form's starting values for a stored client (the secret is never sent to the browser). */
export function oauthFormFrom(view: OAuthClientView | null | undefined): OAuthClientForm {
  if (!view) return { ...EMPTY_OAUTH_FORM }
  return {
    client_id: view.registered ? "" : view.client_id ?? "",
    client_secret: "",
    clear_secret: false,
    authorization_endpoint: view.authorization_endpoint ?? "",
    token_endpoint: view.token_endpoint ?? "",
    revocation_endpoint: view.revocation_endpoint ?? "",
    scope: view.scope ?? "",
    // An issuer the server filled in from the authorization endpoint stays
    // blank here, so that it keeps following that endpoint.
    issuer: view.issuer_defaulted ? "" : view.issuer ?? "",
  }
}

/**
 * What is sent: a blank secret keeps the stored one unless it is to be cleared.
 * The issuer is sent for a connector only; an MCP server's is discovered.
 */
export function oauthInputFrom(form: OAuthClientForm, withIssuer = false): OAuthClientInput {
  const blank = (v: string) => v.trim() || null
  const input: OAuthClientInput = {
    client_id: blank(form.client_id),
    authorization_endpoint: blank(form.authorization_endpoint),
    token_endpoint: blank(form.token_endpoint),
    revocation_endpoint: blank(form.revocation_endpoint),
    scope: blank(form.scope),
  }
  if (withIssuer) input.issuer = blank(form.issuer)
  if (form.clear_secret) input.client_secret = ""
  else if (form.client_secret.trim()) input.client_secret = form.client_secret.trim()
  return input
}

/** Field errors for a client whose endpoints must be typed in (a connector). */
export function oauthFieldErrors(
  form: OAuthClientForm,
  t: (key: string) => string,
): Record<string, string> {
  const errors: Record<string, string> = {}
  if (!form.client_id.trim()) errors.oauth_client_id = t("clientIdRequired")
  if (!form.authorization_endpoint.trim()) {
    errors.oauth_authorization_endpoint = t("authorizationEndpointRequired")
  }
  if (!form.token_endpoint.trim()) errors.oauth_token_endpoint = t("tokenEndpointRequired")
  return errors
}

interface OAuthClientFieldsProps {
  value: OAuthClientForm
  onChange: (next: OAuthClientForm) => void
  /** The stored client, when editing. */
  stored?: OAuthClientView | null
  /** MCP servers discover their endpoints; connectors are typed in. */
  discoverable: boolean
  errors?: Record<string, string>
  onClearError?: (field: string) => void
}

export function OAuthClientFields({
  value,
  onChange,
  stored,
  discoverable,
  errors = {},
  onClearError,
}: OAuthClientFieldsProps) {
  const t = useTranslations("oauth")
  const set = (field: keyof OAuthClientForm, v: string | boolean) => {
    onChange({ ...value, [field]: v })
    onClearError?.(`oauth_${field}`)
  }
  const required = !discoverable

  const text = (
    field: "client_id" | "authorization_endpoint" | "token_endpoint" | "revocation_endpoint" | "scope" | "issuer",
    label: string,
    placeholder?: string,
  ) => (
    <div className="grid gap-1.5">
      <label className="text-xs font-medium" htmlFor={`oauth-${field}`}>
        {label}
        {required && field !== "revocation_endpoint" && field !== "scope" && field !== "issuer" && (
          <span className="text-destructive"> *</span>
        )}
      </label>
      <Input
        id={`oauth-${field}`}
        className="text-xs font-mono"
        placeholder={placeholder}
        value={value[field]}
        onChange={(e) => set(field, e.target.value)}
        aria-invalid={!!errors[`oauth_${field}`]}
      />
      {errors[`oauth_${field}`] && (
        <p className="text-sm text-destructive">{errors[`oauth_${field}`]}</p>
      )}
    </div>
  )

  return (
    <div className="grid gap-3 rounded-md border border-border px-3 py-3">
      <div className="space-y-1">
        <p className="text-sm font-medium">{t("clientSection")}</p>
        <p className="text-xs text-muted-foreground">
          {discoverable ? t("discoverHint") : t("manualHint")}
        </p>
        <p className="text-xs text-muted-foreground break-all">
          {t("redirectUri", { uri: oauthRedirectUri() })}
        </p>
        {stored?.registered && (
          <p className="text-xs text-muted-foreground">
            {t("registeredClient")}: <span className="font-mono">{stored.client_id}</span>
          </p>
        )}
      </div>
      {text("client_id", t("clientId"))}
      <div className="grid gap-1.5">
        <label className="text-xs font-medium" htmlFor="oauth-client_secret">
          {t("clientSecret")}
        </label>
        <Input
          id="oauth-client_secret"
          type="password"
          autoComplete="new-password"
          className="text-xs font-mono"
          value={value.client_secret}
          disabled={value.clear_secret}
          onChange={(e) => set("client_secret", e.target.value)}
        />
        <p className="text-xs text-muted-foreground">
          {stored?.has_client_secret ? t("clientSecretKeep") : t("clientSecretPublic")}
        </p>
        {stored?.has_client_secret && (
          <label className="flex items-center gap-2 text-xs">
            <Checkbox
              checked={value.clear_secret}
              onCheckedChange={(checked) => set("clear_secret", checked === true)}
            />
            {t("clientSecretClear")}
          </label>
        )}
      </div>
      {text("authorization_endpoint", t("authorizationEndpoint"), "https://")}
      {text("token_endpoint", t("tokenEndpoint"), "https://")}
      {text("revocation_endpoint", t("revocationEndpoint"), "https://")}
      {text("scope", t("scope"), t("scopePlaceholder"))}
      {!discoverable && text("issuer", t("issuer"), "https://")}
      {!discoverable && <p className="-mt-2 text-xs text-muted-foreground">{t("issuerHint")}</p>}
    </div>
  )
}
