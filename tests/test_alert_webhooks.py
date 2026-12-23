"""Alert webhooks: configuration (platform administrators only), delivery and signals."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import socket
import threading
import time
import uuid
from collections.abc import Iterator
from typing import Any, ClassVar, Literal
from unittest.mock import MagicMock

import httpx
import pytest
from sqlalchemy import select, text

from fim_one.core.mcp.adapter import CANCELLED_MESSAGE
from fim_one.db.models import AlertWebhook, ApiKey, AuditLog, User
from fim_one.web import alerts
from tests.audit.harness import World, backends, world  # noqa: F401

URL = "https://hooks.example.com/alerts/abc123token"
SECRET = "s3cret-signing-key-0123456789"


@pytest.fixture(params=backends())
def audit_backend(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture(autouse=True)
def _fresh_alert_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    alerts._reset_for_tests()
    monkeypatch.setattr(alerts, "RETRY_DELAYS", (0.0, 0.0))
    yield
    alerts._reset_for_tests()


def _fake_getaddrinfo(*args: Any, **_kwargs: Any) -> list[Any]:
    host = str(args[0])
    try:
        ip = str(ipaddress.ip_address(host))
    except ValueError:
        ip = "10.0.0.5" if host.startswith("internal.") else "93.184.216.34"
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))]


@pytest.fixture(autouse=True)
def _dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Host names resolve without the network; ``internal.*`` to a private address."""
    monkeypatch.setattr("fim_one.core.security.ssrf.socket.getaddrinfo", _fake_getaddrinfo)


class Receiver:
    """The far end of the webhooks: records requests, answers from a script."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.answers: list[int | Exception] = []
        self.delay = 0.0

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer: int | Exception = self.answers.pop(0) if self.answers else 200
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer, headers={"location": "https://elsewhere.example/"})

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests]


class _Endless(httpx.AsyncByteStream):
    """A body that never ends; counts what is read of it."""

    def __init__(self) -> None:
        self.read = 0

    async def __aiter__(self) -> Any:
        while True:
            self.read += 1
            yield b"x" * 65536


async def test_the_body_of_an_answer_is_not_read(monkeypatch: pytest.MonkeyPatch) -> None:
    body = _Endless()
    monkeypatch.setattr(alerts, "ATTEMPT_TIMEOUT_SECONDS", 2.0)
    monkeypatch.setattr(
        alerts,
        "client_factory",
        lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=body))
        ),
    )

    result = await alerts.deliver_signed(
        "https://hook.example/", None, b"{}", headers={}, user_agent="t", attempts=1
    )

    assert (result.ok, result.status_code, body.read) == (True, 200, 0)


@pytest.fixture()
def receiver(monkeypatch: pytest.MonkeyPatch) -> Receiver:
    rx = Receiver()

    async def _handle(request: httpx.Request) -> httpx.Response:
        if rx.delay:
            await asyncio.sleep(rx.delay)
        return rx.handler(request)

    monkeypatch.setattr(
        alerts,
        "client_factory",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(_handle), follow_redirects=False),
    )
    return rx


async def _settle() -> None:
    """Let the background deliveries finish."""
    from fim_one.core.utils import _BACKGROUND_TASKS

    for _ in range(100):
        pending = [t for t in _BACKGROUND_TASKS if t.get_name().startswith("alert:")]
        if not pending:
            return
        await asyncio.wait(pending, timeout=5)


async def _api_key(world: World, user: User, scopes: str | None) -> dict[str, str]:  # noqa: F811
    raw = f"fim_{uuid.uuid4().hex}"
    await world.add(
        ApiKey(
            id=str(uuid.uuid4()),
            key_hash=hashlib.sha256(raw.encode()).hexdigest(),
            user_id=user.id,
            name="k",
            key_prefix=raw[:8],
            is_active=True,
            total_requests=0,
            scopes=scopes,
        )
    )
    return {"Authorization": f"Bearer {raw}"}


async def _create(world: World, root: User, **fields: Any) -> dict[str, Any]:  # noqa: F811
    body = {"name": "Ops", "url": URL, "secret": SECRET, "categories": ["quota_exhausted"]}
    body.update(fields)
    response = await world.call("POST", "/api/admin/alert-webhooks", by=root, json=body)
    data: dict[str, Any] = response.json()
    return data


async def _audit(world: World, action: str) -> list[AuditLog]:  # noqa: F811
    async with world.factory() as db:
        return list(
            (await db.scalars(select(AuditLog).where(AuditLog.action == action))).all()
        )


# ---------------------------------------------------------------------------
# Who may configure
# ---------------------------------------------------------------------------


class TestOnlyPlatformAdministrators:
    ROUTES: ClassVar[list[tuple[str, str]]] = [
        ("GET", "/api/admin/alert-webhooks"),
        ("POST", "/api/admin/alert-webhooks"),
        ("PATCH", "/api/admin/alert-webhooks/{id}"),
        ("DELETE", "/api/admin/alert-webhooks/{id}"),
        ("POST", "/api/admin/alert-webhooks/{id}/test"),
    ]

    async def _hook_id(self, world: World) -> str:  # noqa: F811
        root = await world.user("root", admin=True)
        return str((await _create(world, root))["id"])

    async def test_users_and_organization_administrators_are_refused(
        self, world: World, receiver: Receiver  # noqa: F811
    ) -> None:
        hook_id = await self._hook_id(world)
        owner = await world.user("owner")
        orgadmin = await world.user("orgadmin")
        member = await world.user("member")
        await world.org("Acme", owner, admin=orgadmin, member=member)
        body = {"name": "x", "url": URL, "categories": ["quota_exhausted"]}
        for user in (owner, orgadmin, member):
            for method, path in self.ROUTES:
                await world.call(
                    method,
                    path.format(id=hook_id),
                    by=user,
                    json=body if method in ("POST", "PATCH") else None,
                    expect=403,
                )
        for method, path in self.ROUTES:
            await world.call(method, path.format(id=hook_id), expect=(401, 403))
        assert receiver.requests == []

    @pytest.mark.parametrize("scopes", [None, "admin", "chat", "agents,kb,connectors"])
    async def test_api_keys_are_refused_whatever_their_scopes(
        self, world: World, receiver: Receiver, scopes: str | None  # noqa: F811
    ) -> None:
        root = await world.user("root", admin=True)
        hook_id = str((await _create(world, root))["id"])
        headers = await _api_key(world, root, scopes)
        for method, path in self.ROUTES:
            response = await world.call(
                method,
                path.format(id=hook_id),
                headers=headers,
                json={"name": "x", "url": URL, "categories": ["login_locked"]}
                if method in ("POST", "PATCH")
                else None,
                expect=403,
            )
            if scopes in (None, "admin"):
                assert response.json()["error_code"] == "session_required"
        async with world.factory() as db:
            hook = await db.get(AlertWebhook, hook_id)
            assert hook is not None and hook.name == "Ops"
        assert receiver.requests == []


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


class TestConfiguration:
    async def test_created_without_echoing_the_address_or_the_key(
        self, world: World  # noqa: F811
    ) -> None:
        root = await world.user("root", admin=True)
        item = await _create(world, root, categories=["login_locked", "quota_exhausted"])

        assert item["url_preview"] == "https://hooks.example.com/…"
        assert item["has_secret"] is True
        assert item["categories"] == ["login_locked", "quota_exhausted"]
        assert "abc123token" not in json.dumps(item) and SECRET not in json.dumps(item)
        listed = (await world.call("GET", "/api/admin/alert-webhooks", by=root)).json()
        assert [i["id"] for i in listed["items"]] == [item["id"]]
        assert "abc123token" not in json.dumps(listed)
        assert {c["key"] for c in listed["categories"]} == set(alerts.CATEGORIES)

        async with world.factory() as db:
            raw = (
                await db.execute(text("SELECT url, secret FROM alert_webhooks"))
            ).one()
        assert URL not in raw[0] and SECRET not in raw[1]

        (row,) = await _audit(world, "alert_webhook.create")
        assert row.actor_id == root.id and row.target_id == item["id"]
        assert row.changes is not None and row.changes["url"] == {"changed": True}
        recorded = json.dumps(row.changes)
        assert "abc123token" not in recorded and SECRET not in recorded

    @pytest.mark.parametrize(
        ("url", "code"),
        [
            ("http://hooks.example.com/a", "alert_webhook_url_invalid"),
            ("ftp://hooks.example.com/a", "alert_webhook_url_invalid"),
            ("https://user:pw@hooks.example.com/a", "alert_webhook_url_invalid"),
            ("https://hooks.example.com:99999/a", "alert_webhook_url_invalid"),
            ("https://internal.example.com/a", "alert_webhook_url_not_allowed"),
            ("https://127.0.0.1/a", "alert_webhook_url_not_allowed"),
            ("https://169.254.169.254/latest", "alert_webhook_url_not_allowed"),
        ],
    )
    async def test_an_address_that_may_not_receive_alerts_is_refused(
        self, world: World, url: str, code: str  # noqa: F811
    ) -> None:
        root = await world.user("root", admin=True)
        response = await world.call(
            "POST",
            "/api/admin/alert-webhooks",
            by=root,
            json={"name": "x", "url": url, "categories": ["quota_exhausted"]},
            expect=400,
        )
        assert response.json()["error_code"] == code
        async with world.factory() as db:
            assert (await db.scalars(select(AlertWebhook))).all() == []

    async def test_a_short_key_and_unknown_or_missing_categories_are_refused(
        self, world: World  # noqa: F811
    ) -> None:
        root = await world.user("root", admin=True)
        short = await world.call(
            "POST", "/api/admin/alert-webhooks", by=root,
            json={"name": "x", "url": URL, "secret": "short", "categories": ["quota_exhausted"]},
            expect=400,
        )  # fmt: skip
        assert short.json()["error_code"] == "alert_webhook_secret_invalid"
        for categories in ([], ["nope"], ["quota_exhausted", "test"]):
            await world.call(
                "POST", "/api/admin/alert-webhooks", by=root,
                json={"name": "x", "url": URL, "categories": categories}, expect=422,
            )  # fmt: skip

    async def test_an_update_keeps_what_is_left_empty_and_is_recorded(
        self, world: World  # noqa: F811
    ) -> None:
        root = await world.user("root", admin=True)
        item = await _create(world, root)
        path = f"/api/admin/alert-webhooks/{item['id']}"

        await world.call("PATCH", path, by=root, json={"name": "Ops 2", "url": "", "secret": ""})
        async with world.factory() as db:
            hook = await db.get(AlertWebhook, item["id"])
            assert hook is not None and (hook.name, hook.url, hook.secret) == ("Ops 2", URL, SECRET)

        updated = (
            await world.call(
                "PATCH", path, by=root,
                json={"clear_secret": True, "is_active": False, "categories": ["call_failures"]},
            )
        ).json()  # fmt: skip
        assert (updated["has_secret"], updated["is_active"], updated["categories"]) == (
            False, False, ["call_failures"],
        )  # fmt: skip
        rows = await _audit(world, "alert_webhook.update")
        assert len(rows) == 2
        assert rows[1].changes is not None and rows[1].changes["secret"] == {"changed": True}
        assert rows[1].changes["is_active"] == {"from": True, "to": False}

        await world.call(
            "PATCH", path, by=root, json={"url": "https://internal.example.com/x"}, expect=400
        )

    async def test_a_new_secret_and_clearing_it_at_once_is_refused(
        self, world: World  # noqa: F811
    ) -> None:
        root = await world.user("root", admin=True)
        item = await _create(world, root)
        await world.call(
            "PATCH", f"/api/admin/alert-webhooks/{item['id']}", by=root,
            json={"clear_secret": True, "secret": "another-secret-0123456789"}, expect=422,
        )  # fmt: skip
        async with world.factory() as db:
            hook = await db.get(AlertWebhook, item["id"])
            assert hook is not None and hook.secret == SECRET
        assert await _audit(world, "alert_webhook.update") == []

    async def test_the_limit_holds_for_requests_arriving_together(
        self, world: World, monkeypatch: pytest.MonkeyPatch  # noqa: F811
    ) -> None:
        monkeypatch.setattr(alerts, "MAX_WEBHOOKS", 3)
        root = await world.user("root", admin=True)
        await _create(world, root)
        body = {"name": "x", "url": URL, "categories": ["quota_exhausted"]}
        responses = await asyncio.gather(
            *(
                world.call("POST", "/api/admin/alert-webhooks", by=root, json=body,
                           expect=(201, 400))
                for _ in range(6)
            )
        )  # fmt: skip
        codes = sorted(r.status_code for r in responses)
        async with world.factory() as db:
            stored = len((await db.scalars(select(AlertWebhook))).all())
        assert stored == 3, codes
        assert codes.count(201) == 2
        assert len(await _audit(world, "alert_webhook.create")) == 3

    async def test_delete_is_recorded(self, world: World) -> None:  # noqa: F811
        root = await world.user("root", admin=True)
        item = await _create(world, root)
        await world.call("DELETE", f"/api/admin/alert-webhooks/{item['id']}", by=root, expect=204)
        await world.call("DELETE", f"/api/admin/alert-webhooks/{item['id']}", by=root, expect=404)
        (row,) = await _audit(world, "alert_webhook.delete")
        assert row.target_label == "Ops"

    async def test_there_is_a_limit(
        self, world: World, monkeypatch: pytest.MonkeyPatch  # noqa: F811
    ) -> None:
        monkeypatch.setattr(alerts, "MAX_WEBHOOKS", 2)
        root = await world.user("root", admin=True)
        await _create(world, root)
        await _create(world, root)
        response = await world.call(
            "POST", "/api/admin/alert-webhooks", by=root,
            json={"name": "x", "url": URL, "categories": ["quota_exhausted"]}, expect=400,
        )  # fmt: skip
        assert response.json()["error_code"] == "alert_webhook_limit_reached"


# ---------------------------------------------------------------------------
# The test action and delivery
# ---------------------------------------------------------------------------


def _verify(request: httpx.Request, secret: str) -> bool:
    timestamp = request.headers[alerts.TIMESTAMP_HEADER]
    expected = hmac.new(
        secret.encode(), timestamp.encode() + b"." + request.content, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(request.headers[alerts.SIGNATURE_HEADER], f"sha256={expected}")


class TestTestAction:
    async def test_it_sends_a_signed_test_alert_and_records_it(
        self, world: World, receiver: Receiver  # noqa: F811
    ) -> None:
        root = await world.user("root", admin=True)
        item = await _create(world, root)
        result = (
            await world.call("POST", f"/api/admin/alert-webhooks/{item['id']}/test", by=root)
        ).json()
        assert result == {"ok": True, "status_code": 200, "error_code": None}

        (request,) = receiver.requests
        assert str(request.url) == URL
        assert _verify(request, SECRET)
        assert abs(int(request.headers[alerts.TIMESTAMP_HEADER]) - time.time()) < 60
        body = json.loads(request.content)
        assert body["test"] is True and body["category"] == "test"
        assert request.headers[alerts.ALERT_ID_HEADER] == body["id"]

        (row,) = await _audit(world, "alert_webhook.test")
        assert row.actor_id == root.id and row.outcome == "success"
        assert "category=test" in (row.detail or "") and "abc123token" not in (row.detail or "")
        listed = (await world.call("GET", "/api/admin/alert-webhooks", by=root)).json()
        assert listed["items"][0]["last_delivery_ok"] is True

    async def test_a_failure_is_one_attempt_and_says_why(
        self, world: World, receiver: Receiver  # noqa: F811
    ) -> None:
        root = await world.user("root", admin=True)
        item = await _create(world, root, secret=None)
        receiver.answers = [503]
        result = (
            await world.call("POST", f"/api/admin/alert-webhooks/{item['id']}/test", by=root)
        ).json()
        assert result == {"ok": False, "status_code": 503, "error_code": "http_status"}
        assert len(receiver.requests) == 1
        assert alerts.SIGNATURE_HEADER not in receiver.requests[0].headers
        (row,) = await _audit(world, "alert_webhook.test")
        assert row.outcome == "failed"
        listed = (await world.call("GET", "/api/admin/alert-webhooks", by=root)).json()
        assert listed["items"][0]["last_delivery_error_code"] == "http_status"
        assert listed["items"][0]["last_delivery_status_code"] == 503


class TestDeliver:
    async def _deliver(self, **kwargs: Any) -> alerts.DeliveryResult:
        return await alerts.deliver(URL, SECRET, b"{}", alert_id="a", category="test", **kwargs)

    async def test_a_server_error_is_retried(self, receiver: Receiver) -> None:
        receiver.answers = [500, 429, 200]
        result = await self._deliver()
        assert (result.ok, result.attempts) == (True, 3)
        ids = {r.headers[alerts.ALERT_ID_HEADER] for r in receiver.requests}
        assert ids == {"a"}

    async def test_retries_are_limited(self, receiver: Receiver) -> None:
        receiver.answers = [httpx.ConnectError("x"), httpx.ReadTimeout("x"), 502, 200]
        result = await self._deliver()
        assert (result.ok, result.attempts, result.error) == (False, 3, "http_status")
        assert len(receiver.requests) == 3

    @pytest.mark.parametrize("status", [400, 401, 404])
    async def test_a_client_error_is_not_retried(self, receiver: Receiver, status: int) -> None:
        receiver.answers = [status]
        result = await self._deliver()
        assert (result.ok, result.attempts, result.status_code) == (False, 1, status)

    async def test_a_redirect_is_not_followed(self, receiver: Receiver) -> None:
        receiver.answers = [302]
        result = await self._deliver()
        assert (result.ok, result.attempts) == (False, 1)
        assert (result.error, result.status_code) == ("redirect_not_followed", 302)
        assert len(receiver.requests) == 1

    async def test_the_real_client_refuses_an_internal_address(self) -> None:
        """A host that resolves inward after it was saved is refused at send time."""
        result = await alerts.deliver(
            "https://internal.example.com/x", None, b"{}", alert_id="a", category="test"
        )
        assert (result.ok, result.attempts, result.error) == (False, 1, "address_not_allowed")

    def test_the_signature(self) -> None:
        assert alerts.sign("k" * 16, "1700000000", b'{"a":1}') == (
            "sha256="
            + hmac.new(b"k" * 16, b'1700000000.{"a":1}', hashlib.sha256).hexdigest()
        )


# ---------------------------------------------------------------------------
# Raising alerts
# ---------------------------------------------------------------------------


class TestDispatch:
    async def test_an_alert_reaches_the_subscribed_webhook_once(
        self, world: World, receiver: Receiver  # noqa: F811
    ) -> None:
        root = await world.user("root", admin=True)
        ann = await world.user("ann")
        item = await _create(world, root)
        await _create(world, root, name="Other", categories=["login_locked"])

        for _ in range(3):
            alerts.emit_alert(
                alerts.QUOTA_EXHAUSTED, subject_type="user", subject_id=ann.id,
                details={"used": 10, "cap": 10},
            )  # fmt: skip
        await _settle()

        (body,) = receiver.bodies()
        assert body["category"] == "quota_exhausted"
        assert body["subject"] == {"type": "user", "id": ann.id, "name": "ann"}
        assert body["details"] == {"used": 10, "cap": 10}
        assert body["test"] is False
        assert "ann@example.test" not in receiver.requests[0].content.decode()
        assert _verify(receiver.requests[0], SECRET)

        (row,) = await _audit(world, "alert_webhook.delivery")
        assert row.actor_kind == "system" and row.target_id == item["id"]
        assert row.outcome == "success" and "category=quota_exhausted" in (row.detail or "")

    async def test_another_process_does_not_send_it_again_within_the_window(
        self, world: World, receiver: Receiver  # noqa: F811
    ) -> None:
        root = await world.user("root", admin=True)
        await _create(world, root)
        alerts._subscriptions.loaded_at = None
        await alerts.refresh_subscriptions()
        alerts.emit_alert(alerts.QUOTA_EXHAUSTED, subject_type="user", subject_id="u1")
        await _settle()
        alerts._recent.clear()  # a second process has no memory of the first
        alerts.emit_alert(alerts.QUOTA_EXHAUSTED, subject_type="user", subject_id="u1")
        alerts.emit_alert(alerts.QUOTA_EXHAUSTED, subject_type="user", subject_id="u2")
        await _settle()
        assert [b["subject"]["id"] for b in receiver.bodies()] == ["u1", "u2"]

    async def test_nothing_is_sent_for_a_category_nobody_receives_or_a_webhook_switched_off(
        self, world: World, receiver: Receiver  # noqa: F811
    ) -> None:
        root = await world.user("root", admin=True)
        item = await _create(world, root, categories=["login_locked"])
        alerts.emit_alert(alerts.QUOTA_EXHAUSTED, subject_type="user", subject_id="u1")
        await world.call(
            "PATCH", f"/api/admin/alert-webhooks/{item['id']}", by=root,
            json={"is_active": False},
        )  # fmt: skip
        alerts.emit_alert(alerts.LOGIN_LOCKED, subject_type="user", subject_id="u1")
        await _settle()
        assert receiver.requests == []
        assert alerts._subscriptions.categories == frozenset()

    async def test_a_failed_delivery_is_retried_then_recorded(
        self, world: World, receiver: Receiver  # noqa: F811
    ) -> None:
        root = await world.user("root", admin=True)
        await _create(world, root)
        receiver.answers = [500, 500, 500, 200]
        alerts.emit_alert(alerts.QUOTA_EXHAUSTED, subject_type="user", subject_id="u1")
        await _settle()
        assert len(receiver.requests) == 3
        (row,) = await _audit(world, "alert_webhook.delivery")
        assert row.outcome == "failed" and "attempts=3" in (row.detail or "")
        async with world.factory() as db:
            (hook,) = (await db.scalars(select(AlertWebhook))).all()
            assert (hook.last_delivery_ok, hook.last_delivery_error) == (False, "http_status:500")

    async def test_raising_does_not_wait_for_the_delivery(
        self, world: World, receiver: Receiver  # noqa: F811
    ) -> None:
        root = await world.user("root", admin=True)
        await _create(world, root)
        receiver.delay = 2.0
        started = time.monotonic()
        alerts.emit_alert(alerts.QUOTA_EXHAUSTED, subject_type="user", subject_id="u1")
        assert time.monotonic() - started < 0.1
        await _settle()
        assert len(receiver.requests) == 1

    async def test_a_delivery_in_its_retry_pause_stops_when_cancelled(
        self, world: World, receiver: Receiver, monkeypatch: pytest.MonkeyPatch  # noqa: F811
    ) -> None:
        from fim_one.core.utils import _BACKGROUND_TASKS

        root = await world.user("root", admin=True)
        await _create(world, root)
        monkeypatch.setattr(alerts, "RETRY_DELAYS", (60.0, 60.0))
        receiver.answers = [500]
        alerts.emit_alert(alerts.QUOTA_EXHAUSTED, subject_type="user", subject_id="u1")
        for _ in range(200):
            if receiver.requests:
                break
            await asyncio.sleep(0.01)
        (task,) = [t for t in _BACKGROUND_TASKS if t.get_name().startswith("alert:")]
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=2)
        assert done and task.cancelled()
        assert alerts._pending == 0

    async def test_a_process_that_never_loaded_the_webhooks_raises_nothing(self) -> None:
        from fim_one.core.utils import _BACKGROUND_TASKS

        alerts.emit_alert(alerts.QUOTA_EXHAUSTED, subject_type="user", subject_id="u1")
        assert not [t for t in _BACKGROUND_TASKS if t.get_name().startswith("alert:")]

    async def test_alerts_past_the_pending_limit_are_dropped(
        self, world: World, receiver: Receiver, monkeypatch: pytest.MonkeyPatch  # noqa: F811
    ) -> None:
        root = await world.user("root", admin=True)
        await _create(world, root)
        monkeypatch.setattr(alerts, "MAX_PENDING", 1)
        receiver.delay = 0.2
        alerts.emit_alert(alerts.QUOTA_EXHAUSTED, subject_type="user", subject_id="u1")
        alerts.emit_alert(alerts.QUOTA_EXHAUSTED, subject_type="user", subject_id="u2")
        await _settle()
        assert [b["subject"]["id"] for b in receiver.bodies()] == ["u1"]

    def test_an_unknown_category_is_a_programming_error(self) -> None:
        with pytest.raises(ValueError):
            alerts.emit_alert("nope", subject_type="x", subject_id="y")


# ---------------------------------------------------------------------------
# Signal sources
# ---------------------------------------------------------------------------


@pytest.fixture()
def raised(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []

    def _emit(category: str, **kwargs: Any) -> None:
        seen.append({"category": category, **kwargs})

    monkeypatch.setattr(alerts, "emit_alert", _emit)
    monkeypatch.setattr("fim_one.web.api.auth.emit_alert", _emit)
    return seen


class TestSignals:
    async def test_a_refused_model_call_raises_quota_exhausted(
        self, raised: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fim_one.core.assembly import quota
        from fim_one.core.assembly.errors import AssemblyRefusal

        backend = MagicMock()

        async def usage_and_cap(_user_id: str) -> tuple[int, int]:
            return 120, 100

        async def unentitled(_user_id: str) -> bool:
            return False

        backend.usage_and_cap = usage_and_cap
        backend.unentitled = unentitled
        monkeypatch.setattr(quota, "get_quota_backend", lambda: backend)
        principal = MagicMock(user_id="u1")
        with pytest.raises(AssemblyRefusal):
            await quota.check_quota(principal)
        assert raised == [
            {
                "category": "quota_exhausted",
                "subject_type": "user",
                "subject_id": "u1",
                "details": {"used": 120, "cap": 100},
            }
        ]

    @staticmethod
    def _recorder(kind: Literal["connector", "database", "mcp"] = "connector") -> Any:
        from fim_one.core.assembly.calls import call_recorder

        ctx = MagicMock()
        ctx.principal.user_id = "u1"
        ctx.binding = None
        ctx.conversation_id = ctx.agent_id = ctx.workflow_run_id = None
        ctx.entry = "chat"
        return call_recorder(ctx, kind=kind)

    CALL: ClassVar[dict[str, Any]] = {
        "connector_id": "c1", "connector_name": "CRM", "action_name": "list",
        "request_method": "GET", "request_url": "https://crm.example/api?token=x",
        "response_status": 500, "error_message": "boom secret",
    }  # fmt: skip

    @staticmethod
    def _count_call_log_reads(world: World) -> list[str]:  # noqa: F811
        from sqlalchemy import event

        engine = world.factory.kw["bind"].sync_engine
        reads: list[str] = []

        def _seen(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
            text_ = statement.lstrip().upper()
            if text_.startswith("SELECT") and "CONNECTOR_CALL_LOGS" in text_:
                reads.append(statement)

        event.listen(engine, "before_cursor_execute", _seen)
        return reads

    async def test_five_failed_calls_in_a_row_raise_call_failures(
        self, world: World, raised: list[dict[str, Any]]  # noqa: F811
    ) -> None:
        alerts._subscriptions.loaded_at = time.monotonic()
        alerts._subscriptions.categories = frozenset({alerts.CALL_FAILURES})
        record = self._recorder()
        call = self.CALL

        await record(**call, success=True)
        for _ in range(alerts.CONSECUTIVE_CALL_FAILURES - 1):
            await record(**call, success=False)
        assert raised == []
        await record(**call, success=False)
        await record(**{**call, "connector_id": "c2"}, success=False)
        assert raised == [
            {
                "category": "call_failures",
                "subject_type": "connector",
                "subject_id": "c1",
                "subject_name": "CRM",
                "details": {"kind": "connector", "consecutive_failures": 5, "last_status": 500},
            }
        ]

    async def test_nobody_subscribed_means_no_query_after_a_failed_call(
        self, world: World, raised: list[dict[str, Any]]  # noqa: F811
    ) -> None:
        alerts._subscriptions.loaded_at = time.monotonic()
        alerts._subscriptions.categories = frozenset({alerts.QUOTA_EXHAUSTED})
        reads = self._count_call_log_reads(world)
        record = self._recorder()
        for _ in range(alerts.CONSECUTIVE_CALL_FAILURES + 2):
            await record(**self.CALL, success=False)
        assert reads == [] and raised == []

    async def test_a_resource_alerted_within_its_window_is_not_queried_again(
        self, world: World, raised: list[dict[str, Any]]  # noqa: F811
    ) -> None:
        alerts._subscriptions.loaded_at = time.monotonic()
        alerts._subscriptions.categories = frozenset({alerts.CALL_FAILURES})
        alerts._recent[(alerts.CALL_FAILURES, "c1")] = time.monotonic()
        reads = self._count_call_log_reads(world)
        record = self._recorder()
        for _ in range(alerts.CONSECUTIVE_CALL_FAILURES):
            await record(**self.CALL, success=False)
        assert reads == [] and raised == []
        # Another resource is still checked.
        for _ in range(alerts.CONSECUTIVE_CALL_FAILURES):
            await record(**{**self.CALL, "connector_id": "c9"}, success=False)
        assert len(reads) == alerts.CONSECUTIVE_CALL_FAILURES
        assert [a["subject_id"] for a in raised] == ["c9"]

    async def test_an_mcp_server_streak_is_found_too(
        self, world: World, raised: list[dict[str, Any]]  # noqa: F811
    ) -> None:
        alerts._subscriptions.loaded_at = time.monotonic()
        alerts._subscriptions.categories = frozenset({alerts.CALL_FAILURES})
        record = self._recorder("mcp")
        call = {**self.CALL, "connector_id": None, "mcp_server_id": "m1"}
        for _ in range(alerts.CONSECUTIVE_CALL_FAILURES):
            await record(**call, success=False)
        assert [(a["subject_type"], a["subject_id"]) for a in raised] == [("mcp_server", "m1")]

    async def test_calls_their_caller_stopped_are_left_out_of_a_streak(
        self, world: World, raised: list[dict[str, Any]]  # noqa: F811
    ) -> None:
        alerts._subscriptions.loaded_at = time.monotonic()
        alerts._subscriptions.categories = frozenset({alerts.CALL_FAILURES})
        record = self._recorder("mcp")
        call = {**self.CALL, "connector_id": None, "mcp_server_id": "m1"}
        stopped = {**call, "error_message": CANCELLED_MESSAGE, "alert_on_failure": False}
        for _ in range(alerts.CONSECUTIVE_CALL_FAILURES):
            await record(**stopped, success=False)
        await record(**call, success=False)
        assert raised == []

    async def test_a_sign_in_lock_raises_login_locked(
        self, world: World, raised: list[dict[str, Any]]  # noqa: F811
    ) -> None:
        ann = await world.user("ann", password="right-password-1")
        for _ in range(5):
            await world.call(
                "POST", "/api/auth/login",
                json={"email": "ann@example.test", "password": "wrong"}, expect=401,
            )  # fmt: skip
        (alert,) = raised
        assert alert["category"] == "login_locked"
        assert (alert["subject_id"], alert["subject_name"]) == (ann.id, "ann")
        assert set(alert["details"]) == {"locked_until", "failed_attempts"}

    async def test_a_retention_sweep_raises_retention_sweep(
        self, world: World, raised: list[dict[str, Any]]  # noqa: F811
    ) -> None:
        from fim_one.core.audit.retention import AuditRetentionSweeper, Retention

        await AuditRetentionSweeper(Retention(audit_days=365)).sweep()
        (alert,) = raised
        assert alert["category"] == "retention_sweep"
        assert alert["details"]["outcome"] == "success"
        assert alert["details"]["failed_tables"] == []
        assert "audit_logs" in alert["details"]["removed"]

    async def test_a_loop_that_ends_raises_background_task_exited(
        self, raised: list[dict[str, Any]]
    ) -> None:
        async def broken() -> None:
            raise RuntimeError("secret detail")

        async def quiet() -> None:
            return None

        task = asyncio.ensure_future(broken())
        alerts.watch_background_loop(task, "workflow_scheduler")
        await asyncio.wait({task})
        await asyncio.sleep(0)
        assert raised == [
            {
                "category": "background_task_exited",
                "subject_type": "background_task",
                "subject_id": "workflow_scheduler",
                "subject_name": "workflow_scheduler",
                "details": {"error": "RuntimeError"},
            }
        ]

        later = asyncio.ensure_future(quiet())
        alerts.watch_background_loop(later, "workflow_run_cleaner")
        alerts.stop_watching()
        await asyncio.wait({later})
        await asyncio.sleep(0)
        assert len(raised) == 1


def test_the_memory_of_recent_alerts_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(alerts, "MAX_REMEMBERED", 3)
    alerts._subscriptions.loaded_at = time.monotonic()
    alerts._subscriptions.categories = frozenset()  # nothing subscribed: nothing is spawned
    for i in range(3):
        alerts._recent[("quota_exhausted", f"old{i}")] = time.monotonic() - 10 * 86400
    monkeypatch.setattr(alerts, "SUBSCRIPTIONS_TTL_SECONDS", -1.0)  # stale: goes on to spawn

    spawned: list[Any] = []

    def _spawn(coro: Any, **_kwargs: Any) -> None:
        spawned.append(coro)
        coro.close()

    monkeypatch.setattr("fim_one.core.utils.spawn_background", _spawn)
    alerts.emit_alert(alerts.QUOTA_EXHAUSTED, subject_type="user", subject_id="new")
    assert list(alerts._recent) == [("quota_exhausted", "new")]
    assert len(spawned) == 1


# ---------------------------------------------------------------------------
# Time limits
# ---------------------------------------------------------------------------


@pytest.fixture()
def slow_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """``slow.example.com`` takes 3 s to resolve; the default thread pool is off limits."""

    def _getaddrinfo(*args: Any, **kwargs: Any) -> list[Any]:
        if str(args[0]).startswith("slow."):
            time.sleep(3)
        return _fake_getaddrinfo(*args, **kwargs)

    async def _no_default_pool(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("an alert lookup used the default thread pool")

    monkeypatch.setattr("fim_one.core.security.ssrf.socket.getaddrinfo", _getaddrinfo)
    monkeypatch.setattr("fim_one.core.security.ssrf.asyncio.to_thread", _no_default_pool)
    monkeypatch.setattr(alerts, "ATTEMPT_TIMEOUT_SECONDS", 0.5)


class TestTimeLimits:
    """Each attempt is bounded as a whole (0.5 s here); 3 s of slowness never gets through."""

    async def test_a_slow_lookup_fails_the_attempt_without_the_default_pool(
        self, slow_dns: None
    ) -> None:
        started = time.monotonic()
        result = await alerts.deliver(
            "https://slow.example.com/x", None, b"{}", alert_id="a", category="test",
            attempts=1,
        )  # fmt: skip
        assert (result.ok, result.error) == (False, "timed_out")
        assert time.monotonic() - started < 2.5
        lookups = [t for t in threading.enumerate() if t.name == "alert-dns"]
        assert lookups and all(t.daemon for t in lookups)

    async def test_a_slow_answer_fails_the_attempt(
        self, receiver: Receiver, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(alerts, "ATTEMPT_TIMEOUT_SECONDS", 0.5)
        receiver.delay = 3.0
        started = time.monotonic()
        result = await alerts.deliver(URL, None, b"{}", alert_id="a", category="test")
        assert (result.ok, result.attempts, result.error) == (False, 3, "timed_out")
        assert time.monotonic() - started < 2.5 + 3 * 0.5

    async def test_send_test_answers_within_the_limit(
        self, world: World, receiver: Receiver, monkeypatch: pytest.MonkeyPatch  # noqa: F811
    ) -> None:
        root = await world.user("root", admin=True)
        item = await _create(world, root)
        monkeypatch.setattr(alerts, "ATTEMPT_TIMEOUT_SECONDS", 0.5)
        receiver.delay = 3.0
        started = time.monotonic()
        result = (
            await world.call("POST", f"/api/admin/alert-webhooks/{item['id']}/test", by=root)
        ).json()
        assert time.monotonic() - started < 2.5
        assert result["ok"] is False and result["error_code"] == "timed_out"

    async def test_saving_an_address_whose_lookup_hangs_is_refused_in_time(
        self, world: World, slow_dns: None  # noqa: F811
    ) -> None:
        root = await world.user("root", admin=True)
        started = time.monotonic()
        response = await world.call(
            "POST", "/api/admin/alert-webhooks", by=root,
            json={"name": "x", "url": "https://slow.example.com/x",
                  "categories": ["quota_exhausted"]},
            expect=400,
        )  # fmt: skip
        assert time.monotonic() - started < 2.5
        assert response.json()["error_code"] == "alert_webhook_url_not_allowed"


# ---------------------------------------------------------------------------
# Addresses httpx cannot send to
# ---------------------------------------------------------------------------


class TestMalformedAddresses:
    @pytest.mark.parametrize(
        "url",
        [
            "https://hooks.example.com/a\r\nX-Injected: 1",
            "https://hooks.example.com/a\nb",
            "https://hooks.example.com/a\x00b",
            "https://hooks.example.com/a b",
            "https://hooks.example.com/a\tb",
            "https://hooks.example.com/a\x7f",
        ],
    )
    async def test_an_address_with_control_characters_is_refused(
        self, world: World, url: str  # noqa: F811
    ) -> None:
        root = await world.user("root", admin=True)
        response = await world.call(
            "POST", "/api/admin/alert-webhooks", by=root,
            json={"name": "x", "url": url, "categories": ["quota_exhausted"]}, expect=400,
        )  # fmt: skip
        assert response.json()["error_code"] == "alert_webhook_url_invalid"
        item = await _create(world, root)
        await world.call(
            "PATCH", f"/api/admin/alert-webhooks/{item['id']}", by=root, json={"url": url},
            expect=400,
        )  # fmt: skip

    async def _stored_bad_address(self, world: World) -> tuple[User, str]:  # noqa: F811
        root = await world.user("root", admin=True)
        item = await _create(world, root)
        async with world.factory() as db:
            hook = await db.get(AlertWebhook, item["id"])
            assert hook is not None
            hook.url = "https://hooks.example.com/a\r\nX-Injected: 1"
            await db.commit()
        return root, str(item["id"])

    async def test_one_stored_before_is_a_recorded_failure_not_a_500(
        self, world: World  # noqa: F811
    ) -> None:
        root, hook_id = await self._stored_bad_address(world)
        result = (
            await world.call("POST", f"/api/admin/alert-webhooks/{hook_id}/test", by=root)
        ).json()
        assert (result["ok"], result["error_code"]) == (False, "invalid_address")
        (row,) = await _audit(world, "alert_webhook.test")
        assert row.outcome == "failed"

    async def test_an_alert_to_it_is_recorded_as_failed(self, world: World) -> None:  # noqa: F811
        _, hook_id = await self._stored_bad_address(world)
        await alerts.refresh_subscriptions()
        alerts.emit_alert(alerts.QUOTA_EXHAUSTED, subject_type="user", subject_id="u1")
        await _settle()
        (row,) = await _audit(world, "alert_webhook.delivery")
        assert row.outcome == "failed" and row.target_id == hook_id
        async with world.factory() as db:
            hook = await db.get(AlertWebhook, hook_id)
            assert hook is not None and hook.last_delivery_ok is False

    async def test_an_unexpected_error_is_a_recorded_failure(
        self, world: World, monkeypatch: pytest.MonkeyPatch  # noqa: F811
    ) -> None:
        root = await world.user("root", admin=True)
        await _create(world, root)

        def _broken() -> httpx.AsyncClient:
            raise KeyError("boom")

        monkeypatch.setattr(alerts, "client_factory", _broken)
        alerts.emit_alert(alerts.QUOTA_EXHAUSTED, subject_type="user", subject_id="u1")
        await _settle()
        (row,) = await _audit(world, "alert_webhook.delivery")
        assert row.outcome == "failed"


class TestRateLimit:
    async def test_alerts_past_the_minute_limit_are_dropped_and_counted(
        self, world: World, receiver: Receiver, monkeypatch: pytest.MonkeyPatch  # noqa: F811
    ) -> None:
        root = await world.user("root", admin=True)
        await _create(world, root)
        await _create(world, root, name="Other")
        monkeypatch.setattr(alerts, "MAX_ALERTS_PER_MINUTE", 2)
        minute = [1000]
        monkeypatch.setattr(alerts, "_current_minute", lambda: minute[0])

        for i in range(5):
            alerts.emit_alert(alerts.QUOTA_EXHAUSTED, subject_type="user", subject_id=f"u{i}")
            await _settle()
        bodies = receiver.bodies()
        assert len(bodies) == 4  # 2 per webhook
        assert {b["dropped_alerts"] for b in bodies} == {0}

        minute[0] += 1
        alerts.emit_alert(alerts.QUOTA_EXHAUSTED, subject_type="user", subject_id="u9")
        await _settle()
        late = receiver.bodies()[4:]
        assert [b["subject"]["id"] for b in late] == ["u9", "u9"]
        assert [b["dropped_alerts"] for b in late] == [3, 3]
        assert len(await _audit(world, "alert_webhook.delivery")) == 6
