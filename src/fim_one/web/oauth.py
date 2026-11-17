"""OAuth provider helpers -- GitHub, Google, Discord, and Feishu."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx

logger = logging.getLogger(__name__)

# Explicit timeout for all provider HTTP calls. The Feishu path makes two
# sequential requests, so a slow provider leg must fail fast instead of holding
# the user's sign-in until the library default expires twice.
_HTTP_TIMEOUT = httpx.Timeout(8.0, connect=3.0)


@dataclass
class OAuthProvider:
    name: str
    client_id: str
    client_secret: str
    authorize_url: str
    token_url: str
    user_info_url: str
    scopes: list[str]


@dataclass
class OAuthUserInfo:
    provider: str
    id: str
    username: str
    email: str | None
    display_name: str | None
    # Whether the provider asserts the email address is verified. Auto-binding a
    # third-party login to an existing local account by email MUST require this
    # — otherwise an attacker could set their provider email to a victim's
    # address and take over the local account. Defaults to False (untrusted).
    email_verified: bool = False
    # A second id of the same person that the provider keeps the same across
    # its applications (a Feishu ``union_id``); ``id`` is known only to the
    # application the person signed in through.
    alt_id: str | None = None


class OAuthEmailRequiredError(Exception):
    """Raised when the OAuth provider does not return an email address."""


_PROVIDERS: dict[str, dict[str, Any]] = {
    "github": {
        "authorize_url": "https://github.com/login/oauth/authorize",
        "token_url": "https://github.com/login/oauth/access_token",
        "user_info_url": "https://api.github.com/user",
        "scopes": ["read:user", "user:email"],
        "env_prefix": "GITHUB",
    },
    "google": {
        "authorize_url": "https://accounts.google.com/o/oauth2/v2/auth",
        "token_url": "https://oauth2.googleapis.com/token",
        "user_info_url": "https://www.googleapis.com/oauth2/v2/userinfo",
        "scopes": ["openid", "email", "profile"],
        "env_prefix": "GOOGLE",
    },
    "discord": {
        "authorize_url": "https://discord.com/oauth2/authorize",
        "token_url": "https://discord.com/api/oauth2/token",
        "user_info_url": "https://discord.com/api/users/@me",
        "scopes": ["identify", "email"],
        "env_prefix": "DISCORD",
    },
    "feishu": {
        # Feishu (Lark) uses app_id/app_secret naming and a two-step token exchange.
        # Scope is configured in the Feishu Open Platform console, not in the URL.
        "authorize_url": "https://open.feishu.cn/open-apis/authen/v1/index",
        "token_url": "https://open.feishu.cn/open-apis/authen/v1/oidc/access_token",
        "user_info_url": "https://open.feishu.cn/open-apis/authen/v1/user_info",
        "scopes": [],
        "env_prefix": "FEISHU",
        # Feishu uses APP_ID/APP_SECRET instead of the standard CLIENT_ID/CLIENT_SECRET.
        "env_client_id": "FEISHU_APP_ID",
        "env_client_secret": "FEISHU_APP_SECRET",
    },
}


def get_provider(name: str) -> OAuthProvider | None:
    """Get provider config if env vars are set, else None."""
    cfg = _PROVIDERS.get(name)
    if not cfg:
        return None
    prefix = cfg["env_prefix"]
    # Providers can override the default {PREFIX}_CLIENT_ID naming (e.g. Feishu uses APP_ID).
    client_id = os.environ.get(cfg.get("env_client_id", f"{prefix}_CLIENT_ID"), "")
    client_secret = os.environ.get(cfg.get("env_client_secret", f"{prefix}_CLIENT_SECRET"), "")
    if not client_id or not client_secret:
        return None
    return OAuthProvider(
        name=name,
        client_id=client_id,
        client_secret=client_secret,
        authorize_url=cfg["authorize_url"],
        token_url=cfg["token_url"],
        user_info_url=cfg["user_info_url"],
        scopes=cfg["scopes"],
    )


def get_configured_providers() -> list[str]:
    """Return names of providers that have credentials configured."""
    return [name for name in _PROVIDERS if get_provider(name) is not None]


def build_authorize_url(provider: OAuthProvider, state: str, redirect_uri: str) -> str:
    """Build the OAuth authorization URL."""
    if provider.name == "feishu":
        # Feishu uses app_id (not client_id) and does not accept a scope param.
        params = {
            "app_id": provider.client_id,
            "redirect_uri": redirect_uri,
            "state": state,
        }
        return f"{provider.authorize_url}?{urlencode(params)}"

    params = {
        "client_id": provider.client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "scope": " ".join(provider.scopes),
    }
    if provider.name in ("google", "discord"):
        params["response_type"] = "code"
    if provider.name == "google":
        params["access_type"] = "offline"
    return f"{provider.authorize_url}?{urlencode(params)}"


async def exchange_code(provider: OAuthProvider, code: str, redirect_uri: str) -> str:
    """Exchange authorization code for access token. Returns the access token."""
    async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
        if provider.name == "feishu":
            # Step 1: Get a short-lived app access token using app credentials.
            app_token_resp = await client.post(
                "https://open.feishu.cn/open-apis/auth/v3/app_access_token/internal",
                json={"app_id": provider.client_id, "app_secret": provider.client_secret},
            )
            app_token_resp.raise_for_status()
            app_access_token = app_token_resp.json().get("app_access_token")
            if not app_access_token:
                raise ValueError(f"No app_access_token in Feishu response: {app_token_resp.json()}")

            # Step 2: Exchange the authorization code for a user access token.
            resp = await client.post(
                provider.token_url,
                json={"grant_type": "authorization_code", "code": code},
                headers={"Authorization": f"Bearer {app_access_token}"},
            )
            resp.raise_for_status()
            body = resp.json()
            token = body.get("data", {}).get("access_token")
            if not token:
                raise ValueError(f"No access_token in Feishu response: {body}")
            return str(token)

        headers = {"Accept": "application/json"}
        data = {
            "client_id": provider.client_id,
            "client_secret": provider.client_secret,
            "code": code,
            "redirect_uri": redirect_uri,
        }
        if provider.name in ("google", "discord"):
            data["grant_type"] = "authorization_code"
        resp = await client.post(provider.token_url, data=data, headers=headers)
        resp.raise_for_status()
        body = resp.json()
        token = body.get("access_token")
        if not token:
            raise ValueError(f"No access_token in response: {body}")
        return str(token)


async def fetch_user_info(provider: OAuthProvider, access_token: str) -> OAuthUserInfo:
    """Fetch user profile from the OAuth provider."""
    async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
        headers = {"Authorization": f"Bearer {access_token}"}
        if provider.name == "github":
            headers["Accept"] = "application/vnd.github+json"
        resp = await client.get(provider.user_info_url, headers=headers)
        resp.raise_for_status()
        data = resp.json()

        if provider.name == "github":
            # Always fetch primary email from /user/emails — the /user
            # endpoint returns the "public profile" email which may differ
            # from the primary (e.g. tony@fim.com.cn vs taotao9229@gmail.com)
            email = None
            email_verified = False
            email_resp = await client.get(
                "https://api.github.com/user/emails", headers=headers
            )
            if email_resp.status_code == 200:
                emails = email_resp.json()
                primary = next((e for e in emails if e.get("primary")), None)
                if primary:
                    email = primary.get("email")
                    email_verified = bool(primary.get("verified"))
            # Fall back to /user profile email if /user/emails failed
            # (verification status unknown → treat as unverified).
            if not email:
                email = data.get("email")
            return OAuthUserInfo(
                provider="github",
                id=str(data["id"]),
                username=data.get("login", ""),
                email=email,
                display_name=data.get("name"),
                email_verified=email_verified,
            )
        elif provider.name == "google":
            # The v2 /userinfo endpoint reports verification as "verified_email".
            return OAuthUserInfo(
                provider="google",
                id=data["id"],
                username=data.get("email", "").split("@")[0],
                email=data.get("email"),
                display_name=data.get("name"),
                email_verified=bool(data.get("verified_email")),
            )
        elif provider.name == "discord":
            # Discord's user object carries a "verified" flag for the email.
            return OAuthUserInfo(
                provider="discord",
                id=data["id"],
                username=data.get("username", ""),
                email=data.get("email"),
                display_name=data.get("global_name") or data.get("username"),
                email_verified=bool(data.get("verified")),
            )
        elif provider.name == "feishu":
            # `data` already holds the full response body from the initial GET above.
            info = data.get("data", {})
            open_id = info.get("open_id", "")
            # Feishu may return enterprise_email or email; personal accounts may have neither.
            # The enterprise_email is set by the admin of the user's own tenant, so
            # it is only as trustworthy as that tenant: any tenant admin controls
            # what it says.  It counts as verified only for tenants the operator
            # lists in FEISHU_TRUSTED_TENANT_KEYS; a self-set personal email never does.
            enterprise_email = info.get("enterprise_email")
            email = info.get("email") or enterprise_email or None
            trusted_tenants = {
                t.strip()
                for t in os.getenv("FEISHU_TRUSTED_TENANT_KEYS", "").split(",")
                if t.strip()
            }
            tenant_trusted = info.get("tenant_key", "") in trusted_tenants
            name = info.get("name") or info.get("en_name") or f"feishu_{open_id[:8]}"
            return OAuthUserInfo(
                provider="feishu",
                id=open_id,
                username=(info.get("en_name") or name).lower().replace(" ", "_"),
                email=email,
                display_name=info.get("name") or info.get("en_name"),
                email_verified=(
                    tenant_trusted and bool(enterprise_email) and email == enterprise_email
                ),
                alt_id=info.get("union_id") or None,
            )
        else:
            raise ValueError(f"Unknown provider: {provider.name}")
