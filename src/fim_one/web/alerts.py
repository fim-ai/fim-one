"""Platform alerts, POSTed to the alert webhooks platform administrators configure.

A signal source calls :func:`emit_alert` (or, from the core packages that
may not import the web layer, :func:`fim_one.core.alerts.emit_alert`, which
forwards here). It returns at once: the alert is
de-duplicated, looked up against the webhooks subscribed to its category
and delivered in a background task, so the request or loop that raised it
is never held up and never fails because of it.

Categories (:data:`CATEGORIES`) and when they fire:

- ``quota_exhausted``: a model call was refused because the user's token
  quota is used up (``core.assembly.quota.check_quota``).
- ``call_failures``: the last :data:`CONSECUTIVE_CALL_FAILURES` recorded
  calls to one connector, database connector or MCP server all failed
  (``core.assembly.calls``).
- ``login_locked``: an account's password sign-in was locked after too many
  wrong passwords (``web.api.auth``).
- ``retention_sweep``: the daily audit retention sweep finished
  (``core.audit.retention``), with what it removed and what failed.
- ``background_task_exited``: one of the service's background loops ended
  while the service was running (:func:`watch_background_loop`).
- ``mcp_unreachable``: connecting to one MCP server failed
  ``MCP_CONNECT_FAILURE_ALERT_THRESHOLD`` times in a row
  (``core.assembly.mcp_health``).

The same category and subject alert at most once per window
(:attr:`Category.window`), across processes: the window is a row of the
shared rate-window table. Windows are aligned to the clock (a 24-hour
window is a UTC day).

Requests are JSON, signed when the webhook has a secret::

    X-FIM-Alert-Id: <alert id, the same on every retry>
    X-FIM-Alert-Category: <category>
    X-FIM-Timestamp: <unix seconds of this attempt>
    X-FIM-Signature: sha256=<hex HMAC-SHA256(secret, "<timestamp>." + raw body)>

Delivery goes through the SSRF-safe client (every connection's address is
checked, DNS pinned), follows no redirect, and is tried
:data:`DELIVERY_ATTEMPTS` times with :data:`RETRY_DELAYS` in between on a
network error, a 429 or a 5xx. Each delivery updates the webhook's
``last_delivery_*`` columns and writes an ``alert_webhook.delivery`` audit
event.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import os
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from fim_one.core.alerts import (
    BACKGROUND_TASK_EXITED,
    CALL_FAILURES,
    CONSECUTIVE_CALL_FAILURES,
    LOGIN_LOCKED,
    MCP_UNREACHABLE,
    QUOTA_EXHAUSTED,
    RETENTION_SWEEP,
    set_alert_sink,
)

__all__ = [
    "BACKGROUND_TASK_EXITED",
    "CALL_FAILURES",
    "CATEGORIES",
    "CONSECUTIVE_CALL_FAILURES",
    "LOGIN_LOCKED",
    "MCP_UNREACHABLE",
    "QUOTA_EXHAUSTED",
    "RETENTION_SWEEP",
    "TEST",
    "DeliveryResult",
    "build_payload",
    "deliver",
    "deliver_signed",
    "emit_alert",
    "refresh_subscriptions",
    "sign",
    "stop_watching",
    "watch_background_loop",
]

logger = logging.getLogger(__name__)

TEST = "test"


@dataclass(frozen=True)
class Category:
    key: str
    title: str
    # The same category and subject alert at most once per window.
    window: timedelta


CATEGORIES: dict[str, Category] = {
    c.key: c
    for c in (
        Category(QUOTA_EXHAUSTED, "Token quota used up", timedelta(hours=24)),
        Category(CALL_FAILURES, "Repeated call failures", timedelta(hours=1)),
        Category(LOGIN_LOCKED, "Account locked after failed sign-ins", timedelta(hours=1)),
        Category(RETENTION_SWEEP, "Retention sweep finished", timedelta(hours=20)),
        Category(BACKGROUND_TASK_EXITED, "Background task stopped", timedelta(hours=1)),
        Category(MCP_UNREACHABLE, "MCP server unreachable", timedelta(hours=1)),
    )
}

#: How long this process trusts its list of subscribed categories.
SUBSCRIPTIONS_TTL_SECONDS = 60.0
#: Alerts waiting to be delivered in this process; more are dropped and logged.
MAX_PENDING = 100
#: Subjects this process remembers having alerted about; older ones are dropped past it.
MAX_REMEMBERED = 5000
#: Alerts one webhook gets per clock minute from one process; more are dropped
#: and the next alert sent says how many (``dropped_alerts``).
MAX_ALERTS_PER_MINUTE = 30
#: Webhooks a deployment may have.
MAX_WEBHOOKS = 20
#: Tries per delivery, and the pause before each retry.
DELIVERY_ATTEMPTS = 3
RETRY_DELAYS: tuple[float, ...] = (2.0, 8.0)
#: Seconds one request may take (connect, send, read), per httpx phase.
DELIVERY_TIMEOUT_SECONDS = 5.0
#: Seconds one attempt may take in all: resolving the host name, connecting,
#: sending and reading the whole answer. Past it the attempt has failed.
ATTEMPT_TIMEOUT_SECONDS = 8.0
#: Host names resolved at once for alerts. Each lookup runs in a daemon thread
#: of its own (not the event loop's default pool, which sign-ins and other
#: requests share), so a hung lookup holds one of these and never the service
#: or its shutdown.
MAX_CONCURRENT_RESOLUTIONS = 4

ALERT_ID_HEADER = "X-FIM-Alert-Id"
CATEGORY_HEADER = "X-FIM-Alert-Category"
TIMESTAMP_HEADER = "X-FIM-Timestamp"
SIGNATURE_HEADER = "X-FIM-Signature"


# ---------------------------------------------------------------------------
# Which categories anyone listens to
# ---------------------------------------------------------------------------


@dataclass
class _Subscriptions:
    categories: frozenset[str] = frozenset()
    # ``None`` until loaded: a process that never loads (a script, a test
    # without the app's startup) raises no alerts.
    loaded_at: float | None = None


_subscriptions = _Subscriptions()
# hook id -> [minute, alerts sent in that minute, alerts dropped since the last sent]
_rate: dict[str, list[int]] = {}
# (category, subject id) -> monotonic time this process last let one through.
_recent: dict[tuple[str, str], float] = {}
_pending = 0


async def refresh_subscriptions() -> None:
    """Reload the categories the active webhooks receive."""
    from sqlalchemy import select

    from fim_one.db import create_session
    from fim_one.db.models import AlertWebhook

    async with create_session() as db:
        rows = (
            await db.scalars(
                select(AlertWebhook.categories).where(AlertWebhook.is_active == True)  # noqa: E712
            )
        ).all()
    found: set[str] = set()
    for categories in rows:
        if isinstance(categories, list):
            found.update(str(c) for c in categories)
    _subscriptions.categories = frozenset(found)
    _subscriptions.loaded_at = time.monotonic()


def _reset_for_tests() -> None:
    global _pending
    _subscriptions.categories = frozenset()
    _subscriptions.loaded_at = None
    _recent.clear()
    _rate.clear()
    _pending = 0


# ---------------------------------------------------------------------------
# Raising an alert
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Alert:
    category: str
    subject_type: str
    subject_id: str
    subject_name: str | None
    details: dict[str, Any]
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    occurred_at: datetime = field(default_factory=lambda: datetime.now(UTC))


def wants(category: str, subject_id: str) -> bool:
    """Whether an alert of *category* about *subject_id* would be raised now.

    False when this process knows nobody receives the category, or it
    alerted about the subject within the window. Lets a signal source skip
    the work of finding out whether the condition holds (no database
    query when nobody listens). Memory only: never touches the database.
    """
    spec = CATEGORIES.get(category)
    loaded_at = _subscriptions.loaded_at
    if spec is None or loaded_at is None:
        return False
    now = time.monotonic()
    stale = now - loaded_at > SUBSCRIPTIONS_TTL_SECONDS
    if not stale and category not in _subscriptions.categories:
        return False
    last = _recent.get((category, subject_id))
    return last is None or now - last >= spec.window.total_seconds()


def emit_alert(
    category: str,
    *,
    subject_type: str,
    subject_id: str,
    subject_name: str | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    """Raise an alert; returns at once and never raises for a known category.

    *details* must hold no secret, token, tool argument or personal data
    beyond a user's id and username (the payload goes to a third party).
    """
    global _pending
    spec = CATEGORIES.get(category)
    if spec is None:
        raise ValueError(f"unknown alert category {category!r}")
    try:
        loaded_at = _subscriptions.loaded_at
        if loaded_at is None:
            return
        now = time.monotonic()
        stale = now - loaded_at > SUBSCRIPTIONS_TTL_SECONDS
        if not stale and category not in _subscriptions.categories:
            return
        key = (category, subject_id)
        last = _recent.get(key)
        if last is not None and now - last < spec.window.total_seconds():
            return
        if _pending >= MAX_PENDING:
            logger.warning("Alert %s dropped: %d alerts already waiting", category, _pending)
            return
        if len(_recent) >= MAX_REMEMBERED:
            _forget_old(now)
        _recent[key] = now
        _pending += 1
        from fim_one.core.utils import spawn_background

        alert = Alert(
            category=category,
            subject_type=subject_type,
            subject_id=subject_id,
            subject_name=subject_name,
            details=dict(details or {}),
        )
        spawn_background(_dispatch(alert, refresh=stale), name=f"alert:{category}")
    except Exception as exc:
        logger.warning("Alert %s not raised: %s", category, type(exc).__name__)


def _forget_old(now: float) -> None:
    """Drop remembered subjects whose window is over (the database still de-duplicates)."""
    longest = max(c.window.total_seconds() for c in CATEGORIES.values())
    for key, seen in list(_recent.items()):
        if now - seen >= longest:
            del _recent[key]
    if len(_recent) >= MAX_REMEMBERED:
        _recent.clear()


async def _dispatch(alert: Alert, *, refresh: bool) -> None:
    """De-duplicate across processes, then deliver to every subscribed webhook."""
    global _pending
    try:
        from sqlalchemy import select

        from fim_one.db import create_session
        from fim_one.db.models import AlertWebhook, User
        from fim_one.web.services.verification_codes import take_from_window

        if refresh:
            await refresh_subscriptions()
        spec = CATEGORIES[alert.category]
        async with create_session() as db:
            hooks = [
                hook
                for hook in (
                    await db.scalars(
                        select(AlertWebhook).where(AlertWebhook.is_active == True)  # noqa: E712
                    )
                ).all()
                if alert.category in (hook.categories or [])
            ]
            if not hooks:
                _recent.pop((alert.category, alert.subject_id), None)
                return
            if not await take_from_window(
                db,
                scope="alert",
                key=f"{alert.category}:{alert.subject_id}",
                limit=1,
                window=spec.window,
            ):
                return
            name = alert.subject_name
            if name is None and alert.subject_type == "user":
                name = await db.scalar(select(User.username).where(User.id == alert.subject_id))
            targets = [(hook.id, hook.name, hook.url, hook.secret) for hook in hooks]
        sends = []
        for hook_id, hook_name, url, secret in targets:
            dropped = _take_rate_slot(hook_id)
            if dropped is None:
                logger.warning(
                    "Alert %s to webhook %s dropped: rate limit", alert.category, hook_id
                )
                continue
            body = build_payload(alert, subject_name=name, dropped=dropped)
            sends.append(_deliver_and_record(hook_id, hook_name, url, secret, body, alert))
        await asyncio.gather(*sends)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Alert %s not delivered: %s", alert.category, type(exc).__name__)
    finally:
        _pending = max(0, _pending - 1)


def _current_minute() -> int:
    return int(time.time() // 60)


def _take_rate_slot(hook_id: str) -> int | None:
    """Count one alert to *hook_id* against this minute's limit.

    ``None`` when the limit (:data:`MAX_ALERTS_PER_MINUTE`) is reached: the
    alert is dropped and counted. Otherwise the number of alerts dropped
    since the last one that went out, which the payload carries.
    """
    minute = _current_minute()
    window = _rate.setdefault(hook_id, [minute, 0, 0])
    if window[0] != minute:
        window[0], window[1] = minute, 0
    if window[1] >= MAX_ALERTS_PER_MINUTE:
        window[2] += 1
        return None
    window[1] += 1
    dropped, window[2] = window[2], 0
    return dropped


def build_payload(
    alert: Alert,
    *,
    subject_name: str | None = None,
    test: bool = False,
    dropped: int = 0,
) -> bytes:
    """The JSON body of *alert*, as the bytes that are signed and sent."""
    spec = CATEGORIES.get(alert.category)
    payload = {
        "id": alert.id,
        "category": alert.category,
        "title": spec.title if spec else "Test alert",
        "occurred_at": alert.occurred_at.isoformat().replace("+00:00", "Z"),
        "source": os.getenv("APP_NAME", "FIM One"),
        "test": test,
        "subject": {
            "type": alert.subject_type,
            "id": alert.subject_id,
            "name": subject_name if subject_name is not None else alert.subject_name,
        },
        "details": alert.details,
        # Alerts to this webhook dropped by the per-minute limit since the
        # previous one that was sent.
        "dropped_alerts": dropped,
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


# ---------------------------------------------------------------------------
# Delivery
# ---------------------------------------------------------------------------


# Why a delivery failed: codes, shown through the portal's translations
# (``admin.alertWebhooks.deliveryErrors``) and written to the audit detail.
ERROR_TIMED_OUT = "timed_out"
ERROR_ADDRESS_NOT_ALLOWED = "address_not_allowed"
ERROR_INVALID_ADDRESS = "invalid_address"
ERROR_CONNECTION_FAILED = "connection_failed"
ERROR_HTTP_STATUS = "http_status"
ERROR_REDIRECT = "redirect_not_followed"
ERROR_UNEXPECTED = "unexpected_error"


@dataclass(frozen=True)
class DeliveryResult:
    ok: bool
    attempts: int
    status_code: int | None = None
    # One of the ERROR_* codes; the status code says more for http_status
    # and redirect_not_followed. Never the response body.
    error: str | None = None


def sign(secret: str, timestamp: str, body: bytes) -> str:
    """The ``X-FIM-Signature`` value: ``sha256=`` + hex HMAC of ``"<timestamp>." + body``."""
    mac = hmac.new(secret.encode("utf-8"), timestamp.encode("ascii") + b"." + body, hashlib.sha256)
    return "sha256=" + mac.hexdigest()


_resolutions = threading.BoundedSemaphore(MAX_CONCURRENT_RESOLUTIONS)


async def resolve_host(host: str) -> str:
    """Resolve and check *host* (:func:`resolve_and_pin`) in a daemon thread.

    Waits for one of :data:`MAX_CONCURRENT_RESOLUTIONS` slots; the caller
    bounds the wait (:data:`ATTEMPT_TIMEOUT_SECONDS`). A lookup that is
    abandoned keeps its slot until it returns, so hung lookups cannot pile up.
    Raises ``ValueError`` for an internal or unresolvable host.
    """
    from fim_one.core.security.ssrf import resolve_and_pin

    loop = asyncio.get_running_loop()
    while not _resolutions.acquire(blocking=False):
        await asyncio.sleep(0.05)
    future: asyncio.Future[str] = loop.create_future()

    def _settle(ip: str | None, error: BaseException | None) -> None:
        if future.done():
            return
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(str(ip))

    def _run() -> None:
        ip: str | None = None
        error: BaseException | None = None
        try:
            ip = resolve_and_pin(host)
        except BaseException as exc:  # handed to the awaiting task
            error = exc
        finally:
            _resolutions.release()
        # RuntimeError: the loop has closed, and nobody is waiting.
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(_settle, ip, error)

    threading.Thread(target=_run, name="alert-dns", daemon=True).start()
    return await future


def _default_client() -> httpx.AsyncClient:
    from fim_one.core.security import get_safe_async_client
    from fim_one.core.security.ssrf import SSRFSafeTransport

    return get_safe_async_client(
        timeout=DELIVERY_TIMEOUT_SECONDS,
        follow_redirects=False,
        transport=SSRFSafeTransport(resolver=resolve_host),
    )


#: Builds the HTTP client of one attempt; tests swap in a mock transport.
client_factory: Callable[[], httpx.AsyncClient] = _default_client


async def deliver(
    url: str,
    secret: str | None,
    body: bytes,
    *,
    alert_id: str,
    category: str,
    attempts: int = DELIVERY_ATTEMPTS,
) -> DeliveryResult:
    """POST *body* to *url*, retrying a network error, a 429 or a 5xx."""
    return await deliver_signed(
        url,
        secret,
        body,
        headers={ALERT_ID_HEADER: alert_id, CATEGORY_HEADER: category},
        user_agent="FIM-One-Alerts/1",
        attempts=attempts,
    )


async def deliver_signed(
    url: str,
    secret: str | None,
    body: bytes,
    *,
    headers: dict[str, str],
    user_agent: str,
    attempts: int = DELIVERY_ATTEMPTS,
) -> DeliveryResult:
    """POST *body* to *url* with *headers*, signed with *secret* when there is one.

    Through the SSRF-guarded client (an internal address is refused, a
    redirect is not followed); a network error, a 429 or a 5xx is retried.
    """
    error: str | None = None
    status: int | None = None
    tries = max(1, attempts)
    for attempt in range(tries):
        if attempt:
            await asyncio.sleep(RETRY_DELAYS[min(attempt - 1, len(RETRY_DELAYS) - 1)])
        timestamp = str(int(time.time()))
        sent_headers = {
            "Content-Type": "application/json",
            "User-Agent": user_agent,
            **headers,
            TIMESTAMP_HEADER: timestamp,
        }
        if secret:
            sent_headers[SIGNATURE_HEADER] = sign(secret, timestamp, body)
        retry = False
        try:
            async with asyncio.timeout(ATTEMPT_TIMEOUT_SECONDS):
                async with (
                    client_factory() as client,
                    # The status is all that is read. The body stays unread: it
                    # is as long as the receiver likes, and longer unpacked.
                    client.stream("POST", url, content=body, headers=sent_headers) as response,
                ):
                    status = response.status_code
        except TimeoutError:
            status, error, retry = None, ERROR_TIMED_OUT, True
        except httpx.InvalidURL:
            return DeliveryResult(False, attempt + 1, None, ERROR_INVALID_ADDRESS)
        except ValueError:
            # The SSRF transport refused the address (or a redirect target).
            return DeliveryResult(False, attempt + 1, None, ERROR_ADDRESS_NOT_ALLOWED)
        except httpx.TimeoutException:
            status, error, retry = None, ERROR_TIMED_OUT, True
        except httpx.HTTPError as exc:
            logger.info("Alert delivery connection failed: %s", type(exc).__name__)
            status, error, retry = None, ERROR_CONNECTION_FAILED, True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Anything else is a failed delivery too, recorded like one.
            logger.warning("Alert delivery failed unexpectedly: %s", type(exc).__name__)
            return DeliveryResult(False, attempt + 1, None, ERROR_UNEXPECTED)
        else:
            if 200 <= status < 300:
                return DeliveryResult(True, attempt + 1, status, None)
            if 300 <= status < 400:
                return DeliveryResult(False, attempt + 1, status, ERROR_REDIRECT)
            error = ERROR_HTTP_STATUS
            retry = status == 429 or status >= 500
        if not retry:
            return DeliveryResult(False, attempt + 1, status, error)
    return DeliveryResult(False, tries, status, error)


async def record_delivery(
    hook_id: str,
    hook_name: str,
    category: str,
    result: DeliveryResult,
    *,
    action: str | None = None,
    actor: Any = None,
) -> None:
    """Store how a delivery went: on the webhook row and as an audit event."""
    from sqlalchemy import update

    from fim_one.core.audit import actions
    from fim_one.core.audit import writer as audit
    from fim_one.db import create_session
    from fim_one.db.models import AlertWebhook

    try:
        async with create_session() as db:
            await db.execute(
                update(AlertWebhook)
                .where(AlertWebhook.id == hook_id)
                .values(
                    last_delivery_at=datetime.now(UTC),
                    last_delivery_ok=result.ok,
                    # "<code>" or "<code>:<status>" (the API splits it).
                    last_delivery_error=(
                        None
                        if not result.error
                        else result.error
                        if result.status_code is None
                        else f"{result.error}:{result.status_code}"
                    ),
                )
                .execution_options(synchronize_session=False)
            )
            await audit.record(
                action or actions.ALERT_WEBHOOK_DELIVERY,
                actor=actor or audit.system_actor("alerts"),
                target_type="alert_webhook",
                target_id=hook_id,
                target_label=hook_name,
                outcome="success" if result.ok else "failed",
                detail=(
                    f"category={category}; attempts={result.attempts}; "
                    f"status={result.status_code if result.status_code is not None else '-'}"
                    + (f"; error={result.error}" if result.error else "")
                ),
                db=db,
            )
            await db.commit()
    except Exception as exc:
        logger.warning("Alert delivery not recorded: %s", type(exc).__name__)


async def _deliver_and_record(
    hook_id: str, hook_name: str, url: str, secret: str | None, body: bytes, alert: Alert
) -> None:
    try:
        result = await deliver(url, secret, body, alert_id=alert.id, category=alert.category)
    except Exception as exc:  # deliver catches what it expects; this is the rest
        logger.warning("Alert delivery failed unexpectedly: %s", type(exc).__name__)
        result = DeliveryResult(False, 1, None, ERROR_UNEXPECTED)
    if not result.ok:
        logger.warning(
            "Alert %s to webhook %s failed after %d attempt(s): %s",
            alert.category, hook_id, result.attempts, result.error,
        )
    await record_delivery(hook_id, hook_name, alert.category, result)


# ---------------------------------------------------------------------------
# Background loops that stop
# ---------------------------------------------------------------------------

_watched: set[asyncio.Task[Any]] = set()


def watch_background_loop(task: asyncio.Task[Any], name: str) -> None:
    """Raise ``background_task_exited`` if *task* ends before :func:`stop_watching`."""
    _watched.add(task)

    def _on_done(t: asyncio.Task[Any]) -> None:
        if t not in _watched:
            return
        _watched.discard(t)
        if t.cancelled():
            error: str | None = "cancelled"
        else:
            exc = t.exception()
            error = type(exc).__name__ if exc is not None else None
        emit_alert(
            BACKGROUND_TASK_EXITED,
            subject_type="background_task",
            subject_id=name,
            subject_name=name,
            details={"error": error},
        )

    task.add_done_callback(_on_done)


def stop_watching() -> None:
    """The service is shutting down: loops that end now are not alerts."""
    _watched.clear()


# Code that may not import the web layer raises alerts through
# ``fim_one.core.alerts``; looked up at call time, so a test can replace
# :func:`emit_alert`.
set_alert_sink(
    lambda category, **fields: emit_alert(category, **fields),
    wants=lambda category, subject_id: wants(category, subject_id),
)
