"""Feishu (Lark) outbound messaging channel.

Uses Feishu's in-house app model (app_id + app_secret) to obtain a
``tenant_access_token`` (cached for ~5 minutes) and then posts text /
interactive-card messages via the Open Platform APIs.

Callback handling supports:
- ``url_verification`` (echo back the ``challenge`` string).
- ``card.action.trigger`` / legacy ``action`` payloads (Approve / Reject).
- Signature verification via the optional ``encrypt_key`` /
  ``verification_token`` (Feishu's Event Subscription signing scheme).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx

from .base import (
    format_duration as _format_duration,
    format_tools as _format_tools,
    neutralise_lark_mentions as _inert,
    truncate as _truncate,
    ApprovalRequestSummary,
    BaseChannel,
    CarrierDecision,
    ChannelSendResult,
    CompletionSummary,
)

logger = logging.getLogger(__name__)

# Feishu / Lark endpoints.  Feishu uses open.feishu.cn; Lark uses
# open.larksuite.com — both are API-compatible.  A channel picks one with
# the config key ``base_url``.
DEFAULT_BASE_URL = "https://open.feishu.cn"
OFFICIAL_BASE_URLS = (DEFAULT_BASE_URL, "https://open.larksuite.com")

# A privately deployed Feishu has a host of its own. The server makes the
# request (with the app secret in it), so only the operator may add one:
# comma-separated https origins, e.g. ``https://open.feishu.corp.example``.
ALLOWED_BASE_URLS_ENV = "FEISHU_ALLOWED_BASE_URLS"

BASE_URL_NOT_ALLOWED = "feishu_channel_base_url_not_allowed"


def _origin(value: object) -> str | None:
    """*value* as a bare ``https://host[:port]`` origin, or ``None`` if it is not one."""
    if not isinstance(value, str):
        return None
    text = value.strip().rstrip("/")
    if not text or any(ch.isspace() or ord(ch) < 0x20 for ch in text):
        return None
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or not parts.hostname:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    if parts.path or parts.query or parts.fragment or "?" in text or "#" in text:
        return None
    host = parts.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    return f"https://{host}" if port in (None, 443) else f"https://{host}:{port}"


def allowed_base_urls() -> frozenset[str]:
    """The API origins a Feishu channel may use: the two official ones plus the operator's."""
    listed = (_origin(item) for item in os.getenv(ALLOWED_BASE_URLS_ENV, "").split(","))
    return frozenset(OFFICIAL_BASE_URLS) | {origin for origin in listed if origin}


def base_url_allowed(value: object) -> bool:
    """Whether a config's ``base_url`` may be used. Absent means the default."""
    if value is None or value == "":
        return True
    origin = _origin(value)
    return origin is not None and origin in allowed_base_urls()


class FeishuBaseUrlNotAllowed(RuntimeError):
    """The channel's ``base_url`` is not an allowed Feishu API origin."""

    def __init__(self) -> None:
        super().__init__(
            "This Feishu channel's base_url is not an allowed Feishu API address, "
            "so nothing was sent. Remove it to use https://open.feishu.cn, or ask "
            f"the operator to list it in {ALLOWED_BASE_URLS_ENV}."
        )


def _upstream_code(data: object) -> str:
    """The numeric error code of a Feishu response, for an error shown to the caller.

    Only the code: the body is whatever the remote host answered, and is
    logged on the server instead of being repeated to the caller.
    """
    code = data.get("code") if isinstance(data, dict) else None
    return f"code {code}" if isinstance(code, int) and not isinstance(code, bool) else "no code"


TOKEN_CACHE_TTL_SECONDS = 300  # 5 minutes; actual token lives for 2 hours.


class FeishuChannel(BaseChannel):
    """Feishu / Lark channel.

    Expected ``config`` shape::

        {
            "app_id": "cli_xxx",
            "app_secret": "xxx",
            "chat_id": "oc_xxx",            # default target chat (group)
            "verification_token": "...",    # optional
            "encrypt_key": "...",           # optional (enables AES+sign)
            "base_url": "https://...",      # optional: open.feishu.cn (default),
                                            # open.larksuite.com, or an origin in
                                            # FEISHU_ALLOWED_BASE_URLS
        }
    """

    type = "feishu"

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(config)
        self._token: str | None = None
        self._token_expires_at: float = 0.0

    @classmethod
    def config_error(cls, config: dict[str, Any]) -> str | None:
        """A Feishu channel needs an ``encrypt_key`` and an allowed ``base_url``.

        Callback signature verification fails closed without the key, so a
        keyless channel would accept sends but silently reject every card
        click; the config is refused up front instead. A ``base_url`` other
        than the two official origins must be one the operator listed
        (``FEISHU_ALLOWED_BASE_URLS``): the server posts the app secret to it.
        """
        if not str(config.get("encrypt_key") or "").strip():
            return "feishu_channel_requires_encrypt_key"
        if not base_url_allowed(config.get("base_url")):
            return BASE_URL_NOT_ALLOWED
        return None

    # ---- Internal helpers ---------------------------------------------------

    def _base_url(self) -> str:
        """The API origin to call.

        Checked on every use, not only when the channel is saved: a row
        stored before the check existed, or one whose host the operator has
        since removed from the list, must not be called either.

        Raises:
            FeishuBaseUrlNotAllowed: the configured ``base_url`` is not allowed.
        """
        configured = self.config.get("base_url")
        if configured is None or configured == "":
            return DEFAULT_BASE_URL
        origin = _origin(configured)
        if origin is None or origin not in allowed_base_urls():
            raise FeishuBaseUrlNotAllowed
        return origin

    async def _fetch_tenant_access_token(
        self, client: httpx.AsyncClient | None = None
    ) -> str:
        """Return a cached ``tenant_access_token``, refetching if stale."""
        now = time.time()
        if self._token and now < self._token_expires_at:
            return self._token

        app_id = str(self.config.get("app_id", "")).strip()
        app_secret = str(self.config.get("app_secret", "")).strip()
        if not app_id or not app_secret:
            raise RuntimeError(
                "Feishu channel is missing app_id or app_secret in config"
            )

        url = f"{self._base_url()}/open-apis/auth/v3/tenant_access_token/internal"
        payload = {"app_id": app_id, "app_secret": app_secret}

        own_client = client is None
        if client is None:
            client = httpx.AsyncClient(timeout=15)
        try:
            resp = await client.post(url, json=payload)
            data = resp.json()
        finally:
            if own_client:
                await client.aclose()

        if not isinstance(data, dict) or data.get("code") != 0:
            logger.warning("Feishu refused a tenant_access_token: %r", data)
            raise RuntimeError(
                "Failed to obtain tenant_access_token: Feishu refused the app "
                f"credentials ({_upstream_code(data)})"
            )
        token = data.get("tenant_access_token")
        if not isinstance(token, str) or not token:
            raise RuntimeError("tenant_access_token missing from response")

        self._token = token
        self._token_expires_at = now + TOKEN_CACHE_TTL_SECONDS
        return token

    # ---- Public API: discovery ---------------------------------------------

    async def list_chats(
        self,
        *,
        page_size: int = 100,
        client: httpx.AsyncClient | None = None,
    ) -> list[dict[str, Any]]:
        """List the groups (chats) the configured app/bot is a member of.

        Calls Feishu's ``GET /open-apis/im/v1/chats`` endpoint. The bot's app
        must have the ``im:chat:readonly`` or ``im:chat`` scope, and the bot
        must have already been added to the group(s).

        Returns the raw ``items`` array from the response — each item is a
        dict with keys like ``chat_id``, ``name``, ``avatar``, ``description``,
        ``external``, ``tenant_key``, etc.

        Raises ``RuntimeError`` with a human-readable message on any API
        failure (bad credentials, network error, non-zero Feishu code) and
        when the channel's ``base_url`` is not allowed.
        """
        url = f"{self._base_url()}/open-apis/im/v1/chats"
        own_client = client is None
        if client is None:
            client = httpx.AsyncClient(timeout=15)
        try:
            token = await self._fetch_tenant_access_token(client=client)
            resp = await client.get(
                url,
                params={"page_size": page_size},
                headers={"Authorization": f"Bearer {token}"},
            )
            data = resp.json()
        finally:
            if own_client:
                await client.aclose()

        if not isinstance(data, dict) or data.get("code") != 0:
            logger.warning("Feishu list_chats failed: %r", data)
            raise RuntimeError(f"Feishu list_chats failed ({_upstream_code(data)})")

        payload = data.get("data")
        if not isinstance(payload, dict):
            return []
        items = payload.get("items")
        if not isinstance(items, list):
            return []
        return [item for item in items if isinstance(item, dict)]

    # ---- Public API: send ---------------------------------------------------

    async def send_message(self, payload: dict[str, Any]) -> ChannelSendResult:
        """Send a Feishu message.

        ``payload`` must contain ``chat_id`` (or fall back to the
        channel's default ``chat_id``) and either:
        - ``msg_type`` + ``content``, or
        - ``msg_type="interactive"`` + ``card``.
        """
        chat_id = payload.get("chat_id") or self.config.get("chat_id")
        if not chat_id:
            return ChannelSendResult(
                ok=False, error="chat_id is required to send a Feishu message"
            )

        msg_type = str(payload.get("msg_type") or "text")
        if msg_type == "interactive":
            content = payload.get("card")
            if not isinstance(content, dict):
                return ChannelSendResult(
                    ok=False,
                    error="interactive message requires a 'card' dict",
                )
            content_json = json.dumps(content, ensure_ascii=False)
        else:
            raw_content = payload.get("content")
            if isinstance(raw_content, dict):
                content_json = json.dumps(raw_content, ensure_ascii=False)
            elif isinstance(raw_content, str):
                # Feishu expects a JSON string even for plain text msgs.
                content_json = json.dumps(
                    {"text": raw_content}, ensure_ascii=False
                )
            else:
                return ChannelSendResult(
                    ok=False,
                    error="content must be a string or dict",
                )

        body = {
            "receive_id": chat_id,
            "msg_type": msg_type,
            "content": content_json,
        }

        try:
            base_url = self._base_url()
        except FeishuBaseUrlNotAllowed as exc:
            return ChannelSendResult(ok=False, error=str(exc))

        try:
            async with httpx.AsyncClient(timeout=15) as client:
                token = await self._fetch_tenant_access_token(client=client)
                resp = await client.post(
                    f"{base_url}/open-apis/im/v1/messages",
                    params={"receive_id_type": "chat_id"},
                    headers={"Authorization": f"Bearer {token}"},
                    json=body,
                )
                data = resp.json()
        except Exception as exc:  # pragma: no cover - network edge cases
            logger.exception("Feishu send_message failed")
            return ChannelSendResult(ok=False, error=f"{type(exc).__name__}: {exc}")

        if isinstance(data, dict) and data.get("code") == 0:
            return ChannelSendResult(ok=True, raw=data)
        logger.warning("Feishu refused a message: %r", data)
        return ChannelSendResult(
            ok=False,
            error=f"Feishu API error ({_upstream_code(data)})",
            raw=data if isinstance(data, dict) else {},
        )

    async def send_text(self, chat_id: str, text: str) -> ChannelSendResult:
        """Convenience wrapper — send a plain-text message."""
        return await self.send_message(
            {
                "chat_id": chat_id,
                "msg_type": "text",
                "content": {"text": text},
            }
        )

    async def send_notice(self, title: str, body: str) -> ChannelSendResult:
        """Post *title* and *body* as one plain-text message to the channel's chat."""
        chat_id = str(self.config.get("chat_id") or "").strip()
        if not chat_id:
            return ChannelSendResult(ok=False, error="channel has no chat_id configured")
        # A text message reads ``<at user_id="all">`` as a mention.
        text = _inert(f"{title}\n\n{body}" if body else title)
        return await self.send_message(
            {"chat_id": chat_id, "msg_type": "text", "content": text}
        )

    async def send_interactive_card(
        self, chat_id: str, card_spec: dict[str, Any]
    ) -> ChannelSendResult:
        """Convenience wrapper — send an interactive card."""
        return await self.send_message(
            {
                "chat_id": chat_id,
                "msg_type": "interactive",
                "card": card_spec,
            }
        )

    # -- Approvals (``ApprovalCarrier``) --

    def approval_target(self) -> str | None:
        """The group chat approval cards are posted to, if one is configured."""
        chat_id = str(self.config.get("chat_id") or "").strip()
        return chat_id or None

    async def send_approval(
        self, chat_target: str, request: ApprovalRequestSummary
    ) -> ChannelSendResult:
        """Post *request* as an interactive card with Approve / Reject buttons."""
        card = build_confirmation_card(
            confirmation_id=request.confirmation_id,
            title=request.title,
            summary=request.summary,
            approver_hint=request.approver_hint,
            tool_name=request.tool_name,
            tool_args_preview=request.tool_args_preview,
        )
        return await self.send_interactive_card(chat_target, card)

    def parse_decision(self, body: dict[str, Any]) -> CarrierDecision | None:
        """The Approve / Reject click a callback body carries, if it is one."""
        action_value, open_id, union_id = _card_action(body)
        if action_value is None:
            return None

        decision_raw = action_value.get("decision") or action_value.get("action")
        raw = str(decision_raw).lower() if decision_raw else None
        decision: Literal["approve", "reject"] | None = None
        if raw in ("approve", "approved", "yes"):
            decision = "approve"
        elif raw in ("reject", "rejected", "no", "deny"):
            decision = "reject"

        confirmation_id = action_value.get("confirmation_id")
        return CarrierDecision(
            confirmation_id=str(confirmation_id) if confirmation_id else None,
            decision=decision,
            actor=open_id,
            actor_alt=union_id,
        )

    async def send_completion(
        self,
        summary: CompletionSummary,
    ) -> ChannelSendResult:
        """Render a task-completion summary as a Feishu v2.0 card.

        Target chat is taken from ``self.config["chat_id"]`` — the same
        default target used by ``send_message``.  Missing ``chat_id`` is
        surfaced as a non-OK ``ChannelSendResult`` rather than raised.
        """
        chat_id = self.config.get("chat_id")
        if not isinstance(chat_id, str) or not chat_id:
            return ChannelSendResult(
                ok=False,
                error=(
                    "chat_id is required for Feishu completion notification"
                ),
            )
        card = _build_completion_card(summary)
        return await self.send_interactive_card(chat_id, card)

    # ---- Public API: callbacks ---------------------------------------------

    async def verify_signature(
        self,
        body: bytes,
        headers: dict[str, str],
    ) -> bool:
        """Authenticate a Feishu callback.

        Two proofs are accepted, tried in order:

        1. **Header signature.**  When the Event Subscription v2 headers are
           present, verify ``sha256(timestamp + nonce + encrypt_key + body)``
           against ``X-Lark-Signature``.

        2. **Encrypted envelope.**  Feishu does not send those headers on
           every push.  The ``url_verification`` handshake in particular
           arrives carrying nothing but ``Content-Type``, so requiring the
           headers there makes the handshake impossible to pass and the
           channel can never be activated.  Fall back to the other shared
           secrets: the body must be an ``{"encrypt": ...}`` envelope that
           decrypts under our ``encrypt_key``, and, when a
           ``verification_token`` is configured, the token inside it must
           match.

        Both paths require possession of a shared secret, so the fallback is
        no weaker than the signature. What stays refused is an *unsigned and
        unencrypted* body: without ``encrypt_key``, or with plaintext and no
        signature, anyone who learned the channel id could forge card-action
        approvals.

        Header names are matched case-insensitively.
        """
        encrypt_key = str(self.config.get("encrypt_key") or "").strip()
        if not encrypt_key:
            return False

        lower_headers = {k.lower(): v for k, v in headers.items()}
        timestamp = lower_headers.get("x-lark-request-timestamp")
        nonce = lower_headers.get("x-lark-request-nonce")
        provided = lower_headers.get("x-lark-signature")
        if not timestamp or not nonce or not provided:
            return self._verify_encrypted_envelope(body)

        m = hashlib.sha256()
        m.update(timestamp.encode("utf-8"))
        m.update(nonce.encode("utf-8"))
        m.update(encrypt_key.encode("utf-8"))
        m.update(body)
        expected = m.hexdigest()
        return _constant_time_eq(expected, provided)

    def _verify_encrypted_envelope(self, body: bytes) -> bool:
        """Authenticate an unsigned push by decrypting its envelope.

        Producing a payload that decrypts cleanly under ``encrypt_key``
        already proves the sender holds that secret, which is what stands in
        for the absent header signature.  A configured
        ``verification_token`` is then checked as a second factor; Feishu
        carries it at the top level on legacy events and under ``header`` on
        schema 2.0 events.
        """
        try:
            parsed = json.loads(body.decode("utf-8")) if body else None
        except (UnicodeDecodeError, json.JSONDecodeError):
            return False
        if not isinstance(parsed, dict):
            return False
        if not isinstance(parsed.get("encrypt"), str):
            return False

        decrypted = self.decrypt_callback(parsed)
        if not decrypted:
            return False

        expected_token = str(
            self.config.get("verification_token") or ""
        ).strip()
        if not expected_token:
            return True

        header = decrypted.get("header")
        token = decrypted.get("token") or (
            header.get("token") if isinstance(header, dict) else None
        )
        return _constant_time_eq(str(token or ""), expected_token)

    def decrypt_callback(self, body: dict[str, Any]) -> dict[str, Any]:
        """Decrypt Feishu's encrypted event envelope.

        With an Encrypt Key configured in the Feishu console, every push
        (including ``url_verification`` and card actions) arrives as
        ``{"encrypt": "<base64(iv + AES-256-CBC ciphertext)>"}`` where the
        AES key is ``sha256(encrypt_key)``.  Plaintext bodies pass through
        unchanged.  An undecryptable envelope returns ``{}`` so downstream
        parsing treats it as an unknown event rather than acting on
        attacker-shaped plaintext.
        """
        encrypted = body.get("encrypt")
        if not isinstance(encrypted, str) or not encrypted:
            return body

        encrypt_key = str(self.config.get("encrypt_key") or "").strip()
        if not encrypt_key:
            logger.warning(
                "feishu: encrypted callback received but no encrypt_key "
                "configured — dropping event"
            )
            return {}

        try:
            import base64

            from cryptography.hazmat.primitives.ciphers import (
                Cipher,
                algorithms,
                modes,
            )

            data = base64.b64decode(encrypted)
            key = hashlib.sha256(encrypt_key.encode("utf-8")).digest()
            iv, ciphertext = data[:16], data[16:]
            decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
            padded = decryptor.update(ciphertext) + decryptor.finalize()
            pad_len = padded[-1] if padded else 0
            plaintext = (
                padded[:-pad_len] if 0 < pad_len <= 16 else padded
            )
            parsed = json.loads(plaintext.decode("utf-8"))
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            logger.warning(
                "feishu: failed to decrypt callback envelope", exc_info=True
            )
            return {}

    async def handle_callback(
        self,
        body: dict[str, Any],
        headers: dict[str, str],
    ) -> dict[str, Any]:
        """Process a Feishu callback (url_verification or card action).

        For URL verification handshake::

            body = {"type": "url_verification", "challenge": "xxx"}
            -> {"response": {"challenge": "xxx"}, "event": {...}}

        For card interactions (Approve/Reject button click)::

            body = {"action": {"value": {"confirmation_id": "x",
                                          "decision": "approve"}},
                    "open_id": "ou_xxx", ...}
            -> {"response": {}, "event": {...}}
        """
        # 1. URL verification handshake (Feishu sends this once to prove
        #    the callback URL is reachable and owned by the app).
        if body.get("type") == "url_verification":
            challenge = str(body.get("challenge", ""))
            return {
                "response": {"challenge": challenge},
                "event": {
                    "kind": "url_verification",
                    "action": None,
                    "confirmation_id": None,
                    "open_id": None,
                },
            }

        # 2. Card action (Approve / Reject button click).
        decision = self.parse_decision(body)
        if decision is None:
            return {
                "response": {},
                "event": {
                    "kind": "unknown",
                    "action": None,
                    "confirmation_id": None,
                    "open_id": _card_action(body)[1],
                },
            }

        return {
            "response": {},
            "event": {
                "kind": "card_action",
                "action": decision.decision,
                "confirmation_id": decision.confirmation_id,
                "open_id": decision.actor,
            },
        }


def _card_action(
    body: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """The button payload and the clicker's ``open_id`` and ``union_id``.

    Either the new schema ("schema=2.0", nested under ``event.action``) or
    the legacy one (flat ``action.value``). The payload is ``None`` when the
    body is not a card action. The ``open_id`` belongs to the application
    that received the click; the ``union_id`` is the same for every
    application of one developer, and is ``None`` when the callback has none.
    """
    action_value: dict[str, Any] | None = None
    open_id: str | None = None
    union_id: str | None = None

    # Legacy schema.
    if isinstance(body.get("action"), dict):
        legacy_action = body["action"]
        raw_value = legacy_action.get("value")
        if isinstance(raw_value, dict):
            action_value = raw_value
        elif isinstance(raw_value, str):
            try:
                parsed = json.loads(raw_value)
                if isinstance(parsed, dict):
                    action_value = parsed
            except json.JSONDecodeError:
                pass
        open_id = body.get("open_id") or body.get("operator_id")
        union_id = body.get("union_id") or None

    # New schema (event.action.value).
    event_obj = body.get("event") if isinstance(body.get("event"), dict) else None
    if action_value is None and isinstance(event_obj, dict):
        nested_action = event_obj.get("action")
        if isinstance(nested_action, dict):
            raw_value = nested_action.get("value")
            if isinstance(raw_value, dict):
                action_value = raw_value
        operator = event_obj.get("operator")
        if isinstance(operator, dict):
            open_id = operator.get("open_id") or operator.get("union_id")
            union_id = operator.get("union_id") or None

    return (
        action_value,
        open_id,
        union_id if isinstance(union_id, str) and union_id else None,
    )


def build_confirmation_card(
    *,
    confirmation_id: str,
    title: str,
    summary: str,
    tool_name: str,
    tool_args_preview: str,
    approver_hint: str | None = None,
    approve_text: str = "Approve",
    reject_text: str = "Reject",
) -> dict[str, Any]:
    """Build a Feishu **v2.0** interactive card for a confirmation gate.

    Why v2.0 and not the legacy (``config.wide_screen_mode``) schema:
    button clicks on v1 cards are delivered to the bot's **"卡片回传
    交互（旧版）"** URL, which is a separate legacy endpoint that most
    apps no longer configure.  v2.0 cards route button clicks through
    the **"卡片回传交互" (card.action.trigger)** event callback — the
    same endpoint as event subscriptions — so a single Callback URL is
    sufficient.

    Button behaviours use ``type="callback"`` with the ``value`` payload
    that our ``handle_callback`` parses.  Response schema: the webhook
    must return ``{"toast": {...}, "card": ... (optional)}`` — see
    ``fim_one.web.api.channels``.
    """
    # The summary, the tool name and its arguments come from a model's tool
    # call: an ``<at id=all></at>`` in them must not notify the chat.
    summary = _inert(summary[:2000])
    approver_hint = _inert(approver_hint[:300]) if approver_hint else approver_hint
    tool_name = _inert(tool_name)
    tool_args_preview = _inert(tool_args_preview[:800])
    return {
        "schema": "2.0",
        "config": {
            "update_multi": True,
        },
        "header": {
            "title": {"tag": "plain_text", "content": title[:100]},
            "template": "orange",
        },
        "body": {
            "direction": "vertical",
            "padding": "12px 12px 12px 12px",
            "elements": [
                {
                    "tag": "markdown",
                    "content": summary,
                },
                *(
                    [
                        {
                            "tag": "markdown",
                            "content": f"> {approver_hint}",
                        }
                    ]
                    if approver_hint
                    else []
                ),
                {
                    "tag": "column_set",
                    "horizontal_spacing": "8px",
                    "columns": [
                        {
                            "tag": "column",
                            "width": "weighted",
                            "weight": 1,
                            "elements": [
                                {
                                    "tag": "markdown",
                                    "content": f"**Tool**\n{tool_name}",
                                }
                            ],
                        },
                        {
                            "tag": "column",
                            "width": "weighted",
                            "weight": 1,
                            "elements": [
                                {
                                    "tag": "markdown",
                                    "content": (
                                        f"**Request ID**\n`{confirmation_id}`"
                                    ),
                                }
                            ],
                        },
                    ],
                },
                {"tag": "hr"},
                {
                    "tag": "markdown",
                    "content": (
                        f"**Arguments**\n```\n{tool_args_preview}\n```"
                    ),
                },
                {
                    "tag": "column_set",
                    "horizontal_spacing": "8px",
                    "columns": [
                        {
                            "tag": "column",
                            "elements": [
                                {
                                    "tag": "button",
                                    # ``name`` is REQUIRED for Feishu v2
                                    # cards — without it, button clicks
                                    # are NOT routed to the
                                    # ``card.action.trigger`` event
                                    # subscription and silently fail
                                    # with error 200340 on the clicker's
                                    # client.
                                    "name": f"btn_approve_{confirmation_id}",
                                    "text": {
                                        "tag": "plain_text",
                                        "content": approve_text,
                                    },
                                    "type": "primary_filled",
                                    "width": "default",
                                    "size": "medium",
                                    "behaviors": [
                                        {
                                            "type": "callback",
                                            "value": {
                                                "confirmation_id": (
                                                    confirmation_id
                                                ),
                                                "decision": "approve",
                                            },
                                        }
                                    ],
                                }
                            ],
                        },
                        {
                            "tag": "column",
                            "elements": [
                                {
                                    "tag": "button",
                                    "name": f"btn_reject_{confirmation_id}",
                                    "text": {
                                        "tag": "plain_text",
                                        "content": reject_text,
                                    },
                                    "type": "danger_filled",
                                    "width": "default",
                                    "size": "medium",
                                    "behaviors": [
                                        {
                                            "type": "callback",
                                            "value": {
                                                "confirmation_id": (
                                                    confirmation_id
                                                ),
                                                "decision": "reject",
                                            },
                                        }
                                    ],
                                }
                            ],
                        },
                    ],
                },
            ],
        },
    }


def build_decided_card(
    *,
    confirmation_id: str,
    decision: str,
    tool_name: str | None = None,
    decided_by: str | None = None,
    was_already_decided: bool = False,
) -> dict[str, Any]:
    """Render a post-decision v2.0 card with buttons stripped.

    Returned from the ``/callback`` webhook inside
    ``{"card": {"type": "raw", "data": <this>}}``.  Feishu replaces the
    original confirmation card in the chat with this one, which is how
    we prevent further clicks on Approve/Reject — the buttons simply
    no longer exist after the first decision.

    ``decision`` is one of ``approved`` / ``rejected`` / ``expired``.
    """
    if decision == "approved":
        template = "green"
        heading = "Approved"
    elif decision == "rejected":
        template = "red"
        heading = "Rejected"
    else:
        template = "grey"
        heading = "Expired"

    lines: list[str] = []
    if tool_name:
        lines.append(f"**Tool** · {_inert(tool_name)}")
    if decided_by:
        lines.append(f"**Decided by** · {_inert(decided_by)}")
    if was_already_decided:
        lines.append(
            "_This request had already been finalized; the new click "
            "was ignored._"
        )
    lines.append(f"**Request ID** · `{confirmation_id}`")

    return {
        "schema": "2.0",
        "config": {"update_multi": True},
        "header": {
            "title": {"tag": "plain_text", "content": heading},
            "template": template,
        },
        "body": {
            "direction": "vertical",
            "padding": "12px 12px 12px 12px",
            "elements": [
                {"tag": "markdown", "content": "\n\n".join(lines)},
            ],
        },
    }


def _build_completion_card(summary: CompletionSummary) -> dict[str, Any]:
    """Build a Feishu v2.0 interactive card summarizing a finished agent run.

    Green ``template`` header (positive completion), a metadata row with
    duration / tools / conversation link, and body sections for the user
    message and final answer.  Truncation: user message 200 chars, final
    answer 600 chars — Feishu markdown has a generous but not unlimited
    content cap, and previews are meant to be scannable.
    """
    header_title = f"{summary.agent_name or 'Agent'} — Task complete"[:100]

    duration_str = _format_duration(summary.duration_seconds)
    tools_str = _format_tools(summary.tools_used)
    columns: list[dict[str, Any]] = [
        {
            "tag": "column",
            "width": "weighted",
            "weight": 1,
            "elements": [
                {"tag": "markdown", "content": f"**Duration**\n{duration_str}"},
            ],
        },
        {
            "tag": "column",
            "width": "weighted",
            "weight": 2,
            "elements": [
                {"tag": "markdown", "content": f"**Tools**\n{tools_str}"},
            ],
        },
    ]
    if summary.conversation_id:
        short_id = summary.conversation_id[:8]
        if summary.conversation_url:
            conv_md = (
                f"**Conversation**\n[{short_id}…]({summary.conversation_url})"
            )
        else:
            conv_md = f"**Conversation**\n`{short_id}…`"
        columns.append(
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "elements": [{"tag": "markdown", "content": conv_md}],
            }
        )

    # What the user and the agent wrote must not notify the chat's members.
    user_preview = _inert(_truncate(summary.user_message or "", 200))
    answer_preview = _inert(_truncate(summary.final_answer or "", 600))

    return {
        "schema": "2.0",
        "config": {"update_multi": True},
        "header": {
            "title": {"tag": "plain_text", "content": header_title},
            "template": "green",
        },
        "body": {
            "direction": "vertical",
            "padding": "12px 12px 12px 12px",
            "elements": [
                {
                    "tag": "column_set",
                    "horizontal_spacing": "8px",
                    "columns": columns,
                },
                {"tag": "hr"},
                {
                    "tag": "markdown",
                    "content": f"**User message**\n{user_preview}",
                },
                {"tag": "hr"},
                {
                    "tag": "markdown",
                    "content": f"**Final answer**\n{answer_preview}",
                },
            ],
        },
    }


def _constant_time_eq(a: str, b: str) -> bool:
    """Constant-time string comparison (prevents timing attacks)."""
    if len(a) != len(b):
        # Still run the loop to equalize time spent.
        a_b = a.encode("utf-8")
        b_b = b.encode("utf-8")
        # Pad shorter to longer.
        mx = max(len(a_b), len(b_b))
        a_b = a_b.ljust(mx, b"\x00")
        b_b = b_b.ljust(mx, b"\x00")
        result = 1
        for x, y in zip(a_b, b_b):
            result |= x ^ y
        return False
    result = 0
    for x, y in zip(a.encode("utf-8"), b.encode("utf-8")):
        result |= x ^ y
    return result == 0


__all__ = [
    "ALLOWED_BASE_URLS_ENV",
    "BASE_URL_NOT_ALLOWED",
    "FeishuBaseUrlNotAllowed",
    "FeishuChannel",
    "allowed_base_urls",
    "base_url_allowed",
    "build_confirmation_card",
    "build_decided_card",
    "DEFAULT_BASE_URL",
    "OFFICIAL_BASE_URLS",
    "TOKEN_CACHE_TTL_SECONDS",
]
