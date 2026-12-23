"""Integration tests for the /api/channels endpoints and Feishu callback."""

from __future__ import annotations

import json
import uuid
from typing import Any, AsyncIterator
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import fim_one.db.models  # noqa: F401
from fim_one.core.channels import ChannelSendResult
from fim_one.db.base import Base
from fim_one.web.auth import create_access_token
from fim_one.db.models.channel import Channel, ConfirmationRequest
from fim_one.db.models.organization import Organization, OrgMembership
from fim_one.db.models.user import User
from tests.identity_links import link_external


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _stable_cred_key(monkeypatch: pytest.MonkeyPatch) -> None:
    import fim_one.core.security.encryption as enc

    monkeypatch.setenv(
        "CREDENTIAL_ENCRYPTION_KEY", "test-api-key-01234567890abcdef"
    )
    enc._CREDENTIAL_KEY_RAW = "test-api-key-01234567890abcdef"
    enc._cred_fernet_instance = None
    monkeypatch.setenv("JWT_SECRET_KEY", "test-jwt-secret-01234567890")


@pytest.fixture()
async def engine() -> AsyncIterator[Any]:
    eng = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
    )
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield eng
    await eng.dispose()


@pytest.fixture()
async def session_factory(engine: Any) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture()
async def client(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncClient]:
    """FastAPI test client with DB dependency overridden.

    The confirmation service opens its own sessions (through
    ``fim_one.db.create_session``), so that is pointed at the same engine.
    """
    from contextlib import asynccontextmanager

    from fim_one.web.api.channels import router
    from fastapi import FastAPI
    from fim_one.db import get_session

    app = FastAPI()
    app.include_router(router)

    async def _override_session() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            yield session

    @asynccontextmanager
    async def _create_session() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_session] = _override_session

    transport = ASGITransport(app=app)
    with patch("fim_one.db.create_session", _create_session):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            yield ac


@pytest.fixture()
async def seed(
    session_factory: async_sessionmaker[AsyncSession],
) -> dict[str, Any]:
    """Create user + org + org-owner membership."""
    async with session_factory() as db:
        user = User(
            id=str(uuid.uuid4()),
            username="admin",
            email="admin@test.com",
            is_admin=False,
        )
        db.add(user)
        org = Organization(
            id=str(uuid.uuid4()),
            name="Acme",
            slug=f"acme-{uuid.uuid4().hex[:6]}",
            owner_id=user.id,
        )
        db.add(org)
        membership = OrgMembership(
            id=str(uuid.uuid4()),
            org_id=org.id,
            user_id=user.id,
            role="owner",
        )
        db.add(membership)
        await db.commit()

    token = create_access_token(user.id, user.email or "")
    return {
        "user_id": user.id,
        "org_id": org.id,
        "token": token,
        "headers": {"Authorization": f"Bearer {token}"},
    }


@pytest.fixture()
async def outsider(
    session_factory: async_sessionmaker[AsyncSession],
) -> dict[str, Any]:
    """A second user NOT in the seed org."""
    async with session_factory() as db:
        user = User(
            id=str(uuid.uuid4()),
            username="outsider",
            email="o@test.com",
            is_admin=False,
        )
        db.add(user)
        await db.commit()
    token = create_access_token(user.id, user.email or "")
    return {
        "user_id": user.id,
        "token": token,
        "headers": {"Authorization": f"Bearer {token}"},
    }


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------


class TestCreateChannel:
    @pytest.mark.asyncio
    async def test_owner_can_create(
        self, client: AsyncClient, seed: dict[str, Any]
    ) -> None:
        payload = {
            "name": "Feishu Ops",
            "type": "feishu",
            "org_id": seed["org_id"],
            "config": {
                "app_id": "cli_x",
                "app_secret": "shh",
                "chat_id": "oc_1",
                "encrypt_key": "sign-me",
            },
            "is_active": True,
        }
        resp = await client.post(
            "/api/channels", json=payload, headers=seed["headers"]
        )
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["name"] == "Feishu Ops"
        assert body["type"] == "feishu"
        # app_secret must be masked in responses.
        assert body["config"]["app_secret"] == "***"
        assert body["config"]["app_id"] == "cli_x"
        assert body["callback_url"].endswith(f"/api/channels/{body['id']}/callback")

    @pytest.mark.asyncio
    async def test_create_without_encrypt_key_rejected(
        self, client: AsyncClient, seed: dict[str, Any]
    ) -> None:
        """Feishu channels require an encrypt_key — callback signature
        verification fails closed without one."""
        payload = {
            "name": "Keyless",
            "type": "feishu",
            "org_id": seed["org_id"],
            "config": {
                "app_id": "cli_x",
                "app_secret": "shh",
                "chat_id": "oc_1",
            },
        }
        resp = await client.post(
            "/api/channels", json=payload, headers=seed["headers"]
        )
        assert resp.status_code == 400
        assert resp.json()["detail"] == "feishu_channel_requires_encrypt_key"

    @pytest.mark.asyncio
    async def test_outsider_cannot_create(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        outsider: dict[str, Any],
    ) -> None:
        payload = {
            "name": "X",
            "type": "feishu",
            "org_id": seed["org_id"],
            "config": {},
        }
        resp = await client.post(
            "/api/channels", json=payload, headers=outsider["headers"]
        )
        assert resp.status_code == 403

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("channel_type", "config"),
        [
            (
                "feishu",
                {"app_id": "cli_x", "app_secret": "shh", "chat_id": "oc_1", "encrypt_key": "k"},
            ),
            ("slack_webhook", {"webhook_url": "https://hooks.slack.com/services/T/B/x"}),
        ],
    )
    async def test_a_plain_member_cannot_create(
        self,
        channel_type: str,
        config: dict[str, Any],
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """Belonging to the organization is not enough: channels are its admins'."""
        async with session_factory() as db:
            member = User(
                id=str(uuid.uuid4()), username="member", email="member@test.com", is_admin=False
            )
            db.add(member)
            db.add(
                OrgMembership(
                    id=str(uuid.uuid4()), org_id=seed["org_id"], user_id=member.id, role="member"
                )
            )
            await db.commit()
        headers = {
            "Authorization": f"Bearer {create_access_token(member.id, member.email or '')}"
        }

        resp = await client.post(
            "/api/channels",
            json={"name": "Mine", "type": channel_type, "org_id": seed["org_id"], "config": config},
            headers=headers,
        )
        assert resp.status_code == 403, resp.text
        async with session_factory() as db:
            assert (await db.execute(select(Channel))).scalars().all() == []
        # The member can still see the organization's channels.
        listing = await client.get(f"/api/channels?org_id={seed['org_id']}", headers=headers)
        assert listing.status_code == 200
        # An admin of the same organization can create it.
        async with session_factory() as db:
            row = (
                await db.execute(select(OrgMembership).where(OrgMembership.user_id == member.id))
            ).scalar_one()
            row.role = "admin"
            await db.commit()
        resp = await client.post(
            "/api/channels",
            json={"name": "Mine", "type": channel_type, "org_id": seed["org_id"], "config": config},
            headers=headers,
        )
        assert resp.status_code == 201, resp.text

    @pytest.mark.asyncio
    async def test_unauthenticated_rejected(
        self, client: AsyncClient, seed: dict[str, Any]
    ) -> None:
        resp = await client.post(
            "/api/channels",
            json={"name": "x", "type": "feishu", "org_id": seed["org_id"]},
        )
        assert resp.status_code in (401, 403)

    @pytest.mark.asyncio
    async def test_invalid_type_rejected(
        self, client: AsyncClient, seed: dict[str, Any]
    ) -> None:
        resp = await client.post(
            "/api/channels",
            json={
                "name": "x",
                "type": "telegram",  # not in enum
                "org_id": seed["org_id"],
            },
            headers=seed["headers"],
        )
        assert resp.status_code == 422


class TestListAndGetChannel:
    @pytest.mark.asyncio
    async def test_list_filters_by_org(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as db:
            db.add(
                Channel(
                    id=str(uuid.uuid4()),
                    name="A",
                    type="feishu",
                    org_id=seed["org_id"],
                    created_by=seed["user_id"],
                    config={"chat_id": "oc_1"},
                )
            )
            await db.commit()

        resp = await client.get(
            f"/api/channels?org_id={seed['org_id']}",
            headers=seed["headers"],
        )
        assert resp.status_code == 200
        body = resp.json()
        assert len(body["items"]) == 1
        assert body["items"][0]["name"] == "A"

    @pytest.mark.asyncio
    async def test_get_returns_callback_url(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as db:
            ch = Channel(
                id=str(uuid.uuid4()),
                name="B",
                type="feishu",
                org_id=seed["org_id"],
                created_by=seed["user_id"],
                config={"chat_id": "oc_b"},
            )
            db.add(ch)
            await db.commit()

        resp = await client.get(
            f"/api/channels/{ch.id}", headers=seed["headers"]
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["callback_url"].endswith(f"/api/channels/{ch.id}/callback")


class TestUpdateAndDelete:
    @pytest.mark.asyncio
    async def test_patch_merges_config(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as db:
            ch = Channel(
                id=str(uuid.uuid4()),
                name="C",
                type="feishu",
                org_id=seed["org_id"],
                created_by=seed["user_id"],
                config={
                    "app_id": "cli_x",
                    "app_secret": "orig-secret",
                    "chat_id": "oc_old",
                    "encrypt_key": "orig-key",
                },
            )
            db.add(ch)
            await db.commit()

        resp = await client.patch(
            f"/api/channels/{ch.id}",
            json={"config": {"chat_id": "oc_new"}},
            headers=seed["headers"],
        )
        assert resp.status_code == 200
        # Re-fetch DB row to check the merged config.
        async with session_factory() as db:
            refreshed = (
                await db.execute(select(Channel).where(Channel.id == ch.id))
            ).scalar_one()
            assert refreshed.config["chat_id"] == "oc_new"
            assert refreshed.config["app_secret"] == "orig-secret"
            assert refreshed.config["app_id"] == "cli_x"
            assert refreshed.config["encrypt_key"] == "orig-key"

    @pytest.mark.asyncio
    async def test_patch_keyless_feishu_requires_encrypt_key(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """A legacy Feishu channel without encrypt_key can't be updated
        without supplying one."""
        async with session_factory() as db:
            ch = Channel(
                id=str(uuid.uuid4()),
                name="Legacy",
                type="feishu",
                org_id=seed["org_id"],
                created_by=seed["user_id"],
                config={"app_id": "cli_x", "app_secret": "s"},
            )
            db.add(ch)
            await db.commit()

        resp = await client.patch(
            f"/api/channels/{ch.id}",
            json={"config": {"chat_id": "oc_new"}},
            headers=seed["headers"],
        )
        assert resp.status_code == 400
        assert resp.json()["detail"] == "feishu_channel_requires_encrypt_key"

        # Supplying the key alongside the change succeeds.
        resp = await client.patch(
            f"/api/channels/{ch.id}",
            json={"config": {"chat_id": "oc_new", "encrypt_key": "k"}},
            headers=seed["headers"],
        )
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_delete(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as db:
            ch = Channel(
                id=str(uuid.uuid4()),
                name="D",
                type="feishu",
                org_id=seed["org_id"],
                created_by=seed["user_id"],
                config={},
            )
            db.add(ch)
            await db.commit()

        resp = await client.delete(
            f"/api/channels/{ch.id}", headers=seed["headers"]
        )
        assert resp.status_code == 204
        async with session_factory() as db:
            row = (
                await db.execute(select(Channel).where(Channel.id == ch.id))
            ).scalar_one_or_none()
            assert row is None


# ---------------------------------------------------------------------------
# Test send
# ---------------------------------------------------------------------------


class TestTestChannel:
    @pytest.mark.asyncio
    async def test_sends_plain_text_no_buttons(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """The /test endpoint is a connectivity sanity check; it must
        deliver a plain text message (no interactive buttons), so users
        who don't use approval hooks aren't confused by Approve/Reject
        CTAs on a supposedly-harmless test."""
        async with session_factory() as db:
            ch = Channel(
                id=str(uuid.uuid4()),
                name="T",
                type="feishu",
                org_id=seed["org_id"],
                created_by=seed["user_id"],
                config={
                    "app_id": "cli_x",
                    "app_secret": "s",
                    "chat_id": "oc_test",
                },
            )
            db.add(ch)
            await db.commit()

        send_mock = AsyncMock(return_value=ChannelSendResult(ok=True))
        with patch(
            "fim_one.core.channels.feishu.FeishuChannel.send_message",
            new=send_mock,
        ):
            resp = await client.post(
                f"/api/channels/{ch.id}/test", headers=seed["headers"]
            )
        assert resp.status_code == 200
        assert resp.json()["ok"] is True
        send_mock.assert_awaited_once()
        args, _ = send_mock.await_args
        payload = args[0]
        assert payload["chat_id"] == "oc_test"
        assert payload["msg_type"] == "text"
        assert "FIM One test message" in payload["content"]


class _Recorder:
    """A loopback HTTP listener that counts requests and answers with a marker."""

    MARKER = "LOOPBACK-ONLY-BANNER"

    def __init__(self) -> None:
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        recorder = self
        self.requests: list[str] = []

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                recorder.requests.append(self.path)
                body = json.dumps({"code": 1, "msg": recorder.MARKER}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: Any) -> None:
                return None

        self._server = HTTPServer(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


@pytest.fixture()
def recorder() -> Any:
    listener = _Recorder()
    yield listener
    listener.close()


class TestFeishuBaseUrl:
    """``config.base_url`` is where the server posts the app secret."""

    _CONFIG = {
        "app_id": "cli_x",
        "app_secret": "shh",
        "chat_id": "oc_1",
        "encrypt_key": "sign-me",
    }

    async def _create(
        self, client: AsyncClient, seed: dict[str, Any], base_url: str | None
    ) -> Any:
        config = dict(self._CONFIG) if base_url is None else {**self._CONFIG, "base_url": base_url}
        return await client.post(
            "/api/channels",
            json={"name": "F", "type": "feishu", "org_id": seed["org_id"], "config": config},
            headers=seed["headers"],
        )

    @pytest.mark.asyncio
    async def test_another_host_is_refused_on_create(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("FEISHU_ALLOWED_BASE_URLS", raising=False)
        for base_url in ("http://127.0.0.1:8080", "https://internal.example"):
            resp = await self._create(client, seed, base_url)
            assert resp.status_code == 400, resp.text
            assert resp.json()["detail"] == "feishu_channel_base_url_not_allowed"
        for official in (None, "https://open.feishu.cn", "https://open.larksuite.com"):
            assert (await self._create(client, seed, official)).status_code == 201

    @pytest.mark.asyncio
    async def test_another_host_is_refused_on_update(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("FEISHU_ALLOWED_BASE_URLS", raising=False)
        channel_id = (await self._create(client, seed, None)).json()["id"]
        resp = await client.patch(
            f"/api/channels/{channel_id}",
            json={"config": {"base_url": "http://127.0.0.1:8080"}},
            headers=seed["headers"],
        )
        assert resp.status_code == 400
        assert resp.json()["detail"] == "feishu_channel_base_url_not_allowed"

    @pytest.mark.asyncio
    async def test_a_host_the_operator_listed_is_accepted(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("FEISHU_ALLOWED_BASE_URLS", "https://open.feishu.corp.example")
        resp = await self._create(client, seed, "https://open.feishu.corp.example")
        assert resp.status_code == 201, resp.text
        assert resp.json()["config"]["base_url"] == "https://open.feishu.corp.example"

    @pytest.mark.asyncio
    async def test_a_stored_row_does_not_make_the_server_call_its_host(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
        recorder: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A member pressing Test on a row saved earlier reaches no internal host.

        The row points at a loopback listener standing in for an internal
        service; before the check, the server posted the app secret to it
        and returned its answer in the error.
        """
        monkeypatch.delenv("FEISHU_ALLOWED_BASE_URLS", raising=False)
        async with session_factory() as db:
            ch = Channel(
                id=str(uuid.uuid4()),
                name="Old row",
                type="feishu",
                org_id=seed["org_id"],
                created_by=seed["user_id"],
                config={**self._CONFIG, "base_url": recorder.url},
            )
            db.add(ch)
            await db.commit()

        resp = await client.post(f"/api/channels/{ch.id}/test", headers=seed["headers"])
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is False
        assert "FEISHU_ALLOWED_BASE_URLS" in body["error"]
        assert recorder.MARKER not in resp.text
        assert recorder.requests == []


class TestWebhookAndEmailChannels:
    """The outbound-only types: a webhook URL per platform, or email recipients."""

    SLACK_URL = "https://hooks.slack.com/services/T000/B000/secret-token"

    async def _create(
        self, client: AsyncClient, seed: dict[str, Any], channel_type: str, config: dict[str, Any]
    ) -> Any:
        return await client.post(
            "/api/channels",
            json={"name": "Ops", "type": channel_type, "org_id": seed["org_id"], "config": config},
            headers=seed["headers"],
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("channel_type", "url"),
        [
            ("slack_webhook", SLACK_URL),
            ("lark_webhook", "https://open.feishu.cn/open-apis/bot/v2/hook/abc"),
            ("wecom_webhook", "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc"),
        ],
    )
    async def test_webhook_channel_is_created_with_its_url_masked(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
        channel_type: str,
        url: str,
    ) -> None:
        resp = await self._create(client, seed, channel_type, {"webhook_url": url})
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["type"] == channel_type
        # The URL carries the token that authorizes posting, so it is not echoed.
        assert body["config"]["webhook_url"] == "***"
        async with session_factory() as db:
            row = await db.get(Channel, body["id"])
            assert row is not None and row.config["webhook_url"] == url

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "url",
        [
            "",
            "http://127.0.0.1:8000/admin",
            "https://example.com/hook",
            "https://open.feishu.cn/open-apis/bot/v2/hook/abc",  # another platform's host
            "***",
            "https://user:pw@hooks.slack.com/services/T/B/x",
            "https://:pw@hooks.slack.com/services/T/B/x",
        ],
    )
    async def test_webhook_url_must_be_on_the_platforms_host(
        self, client: AsyncClient, seed: dict[str, Any], url: str
    ) -> None:
        resp = await self._create(client, seed, "slack_webhook", {"webhook_url": url})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "channel_webhook_url_invalid"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("channel_type", ["wecom", "slack"])
    async def test_types_that_never_had_an_adapter_are_not_offered(
        self, client: AsyncClient, seed: dict[str, Any], channel_type: str
    ) -> None:
        resp = await self._create(client, seed, channel_type, {})
        assert resp.status_code == 422

    @pytest.mark.asyncio
    async def test_patch_keeps_the_stored_url_and_validates_a_new_one(
        self, client: AsyncClient, seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        created = (
            await self._create(client, seed, "slack_webhook", {"webhook_url": self.SLACK_URL})
        ).json()
        renamed = await client.patch(
            f"/api/channels/{created['id']}",
            json={"name": "Renamed", "config": {}},
            headers=seed["headers"],
        )
        assert renamed.status_code == 200, renamed.text
        async with session_factory() as db:
            row = await db.get(Channel, created["id"])
            assert row is not None and row.config["webhook_url"] == self.SLACK_URL

        moved = await client.patch(
            f"/api/channels/{created['id']}",
            json={"config": {"webhook_url": "https://internal.service/hook"}},
            headers=seed["headers"],
        )
        assert moved.status_code == 400
        assert moved.json()["detail"] == "channel_webhook_url_invalid"

    @pytest.mark.asyncio
    async def test_test_endpoint_posts_to_the_webhook(
        self, client: AsyncClient, seed: dict[str, Any]
    ) -> None:
        created = (
            await self._create(client, seed, "slack_webhook", {"webhook_url": self.SLACK_URL})
        ).json()
        send_mock = AsyncMock(return_value=ChannelSendResult(ok=True))
        with patch(
            "fim_one.core.channels.webhook.WebhookChannel.send_message", new=send_mock
        ):
            resp = await client.post(
                f"/api/channels/{created['id']}/test", headers=seed["headers"]
            )
        assert resp.status_code == 200
        assert resp.json()["ok"] is True
        blocks = send_mock.await_args.args[0]["blocks"]
        assert blocks[0]["text"]["text"] == "FIM One test message"
        assert "admin@test.com" in blocks[1]["text"]["text"]

    @pytest.mark.asyncio
    async def test_webhook_channel_accepts_no_callback(
        self, client: AsyncClient, seed: dict[str, Any]
    ) -> None:
        created = (
            await self._create(client, seed, "slack_webhook", {"webhook_url": self.SLACK_URL})
        ).json()
        resp = await client.post(
            f"/api/channels/{created['id']}/callback",
            json={"action": {"value": {"confirmation_id": "x", "decision": "approve"}}},
        )
        assert resp.status_code == 401

    @pytest.mark.asyncio
    async def test_email_channel_needs_the_operators_permission(
        self, client: AsyncClient, seed: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name in ("SMTP_ALLOWED_DOMAINS", "SMTP_ALLOWED_ADDRESSES", "EMAIL_TOOL_ENABLED"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("SMTP_HOST", "smtp.x.io")
        monkeypatch.setenv("SMTP_USER", "bot@x.io")
        monkeypatch.setenv("SMTP_PASS", "p")

        missing = await self._create(client, seed, "email", {"to": ""})
        assert missing.status_code == 400
        assert missing.json()["detail"] == "channel_email_recipients_required"

        # SMTP is set up, but the operator has not opened it to agents.
        refused = await self._create(client, seed, "email", {"to": "ops@corp.internal"})
        assert refused.status_code == 400
        assert refused.json()["detail"] == "channel_email_not_permitted"

        monkeypatch.setenv("SMTP_ALLOWED_DOMAINS", "corp.internal")
        outside = await self._create(client, seed, "email", {"to": "anyone@outside.io"})
        assert outside.status_code == 400
        assert outside.json()["detail"] == "channel_email_not_permitted"

        allowed = await self._create(client, seed, "email", {"to": "ops@corp.internal"})
        assert allowed.status_code == 201, allowed.text
        assert allowed.json()["config"]["to"] == "ops@corp.internal"


# ---------------------------------------------------------------------------
# Hook Playground — test-approval + confirmation polling
# ---------------------------------------------------------------------------


async def _seed_active_feishu_channel(
    session_factory: async_sessionmaker[AsyncSession],
    seed: dict[str, Any],
    *,
    is_active: bool = True,
) -> str:
    async with session_factory() as db:
        ch = Channel(
            id=str(uuid.uuid4()),
            name="Playground",
            type="feishu",
            org_id=seed["org_id"],
            created_by=seed["user_id"],
            is_active=is_active,
            config={
                "app_id": "cli_x",
                "app_secret": "s",
                "chat_id": "oc_playground",
            },
        )
        db.add(ch)
        await db.commit()
        return ch.id


class TestApprovalPlayground:
    @pytest.mark.asyncio
    async def test_creates_real_confirmation_and_sends_card(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        ch_id = await _seed_active_feishu_channel(session_factory, seed)

        send_mock = AsyncMock(return_value=ChannelSendResult(ok=True))
        with patch(
            "fim_one.core.channels.feishu.FeishuChannel.send_interactive_card",
            new=send_mock,
        ):
            resp = await client.post(
                f"/api/channels/{ch_id}/test-approval",
                json={
                    "tool_name": "drop_table",
                    "tool_args": {"table": "orders"},
                },
                headers=seed["headers"],
            )

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["ok"] is True
        assert body["confirmation_id"]
        send_mock.assert_awaited_once()

        # A real DB row was created in pending state.
        async with session_factory() as db:
            row = (
                await db.execute(
                    select(ConfirmationRequest).where(
                        ConfirmationRequest.id == body["confirmation_id"]
                    )
                )
            ).scalar_one_or_none()
            assert row is not None
            assert row.status == "pending"
            assert row.channel_id == ch_id
            assert row.payload["tool_name"] == "drop_table"
            assert row.payload["test_mode"] is True

    @pytest.mark.asyncio
    async def test_fills_defaults_when_body_empty(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        ch_id = await _seed_active_feishu_channel(session_factory, seed)

        send_mock = AsyncMock(return_value=ChannelSendResult(ok=True))
        with patch(
            "fim_one.core.channels.feishu.FeishuChannel.send_interactive_card",
            new=send_mock,
        ):
            resp = await client.post(
                f"/api/channels/{ch_id}/test-approval",
                json={},
                headers=seed["headers"],
            )

        assert resp.status_code == 200
        assert resp.json()["ok"] is True

    @pytest.mark.asyncio
    async def test_rejects_when_channel_disabled(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        ch_id = await _seed_active_feishu_channel(
            session_factory, seed, is_active=False
        )

        resp = await client.post(
            f"/api/channels/{ch_id}/test-approval",
            json={},
            headers=seed["headers"],
        )
        body = resp.json()
        assert resp.status_code == 200
        assert body["ok"] is False
        assert "disabled" in (body.get("error") or "").lower()

    @pytest.mark.asyncio
    async def test_outsider_rejected(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        outsider: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        ch_id = await _seed_active_feishu_channel(session_factory, seed)

        resp = await client.post(
            f"/api/channels/{ch_id}/test-approval",
            json={},
            headers=outsider["headers"],
        )
        assert resp.status_code == 403

    @pytest.mark.asyncio
    async def test_marks_expired_on_send_failure(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        ch_id = await _seed_active_feishu_channel(session_factory, seed)

        send_mock = AsyncMock(
            return_value=ChannelSendResult(ok=False, error="network")
        )
        with patch(
            "fim_one.core.channels.feishu.FeishuChannel.send_interactive_card",
            new=send_mock,
        ):
            resp = await client.post(
                f"/api/channels/{ch_id}/test-approval",
                json={},
                headers=seed["headers"],
            )

        body = resp.json()
        assert body["ok"] is False
        assert body["confirmation_id"]

        async with session_factory() as db:
            row = (
                await db.execute(
                    select(ConfirmationRequest).where(
                        ConfirmationRequest.id == body["confirmation_id"]
                    )
                )
            ).scalar_one_or_none()
            assert row is not None
            assert row.status == "expired"


class TestConfirmationStatus:
    @pytest.mark.asyncio
    async def test_returns_current_status(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        ch_id = await _seed_active_feishu_channel(session_factory, seed)

        send_mock = AsyncMock(return_value=ChannelSendResult(ok=True))
        with patch(
            "fim_one.core.channels.feishu.FeishuChannel.send_interactive_card",
            new=send_mock,
        ):
            create = await client.post(
                f"/api/channels/{ch_id}/test-approval",
                json={"tool_name": "foo", "tool_args": {"a": 1}},
                headers=seed["headers"],
            )
        conf_id = create.json()["confirmation_id"]

        resp = await client.get(
            f"/api/channels/{ch_id}/confirmations/{conf_id}",
            headers=seed["headers"],
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["id"] == conf_id
        assert body["status"] == "pending"
        assert body["tool_name"] == "foo"
        assert body["test_mode"] is True

    @pytest.mark.asyncio
    async def test_reflects_approval_via_callback(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        ch_id = await _seed_active_feishu_channel(session_factory, seed)

        send_mock = AsyncMock(return_value=ChannelSendResult(ok=True))
        with patch(
            "fim_one.core.channels.feishu.FeishuChannel.send_interactive_card",
            new=send_mock,
        ):
            create = await client.post(
                f"/api/channels/{ch_id}/test-approval",
                json={},
                headers=seed["headers"],
            )
        conf_id = create.json()["confirmation_id"]

        # Simulate the Feishu callback flipping the row to approved.
        async with session_factory() as db:
            row = (
                await db.execute(
                    select(ConfirmationRequest).where(
                        ConfirmationRequest.id == conf_id
                    )
                )
            ).scalar_one()
            row.status = "approved"
            row.responded_by_open_id = "ou_operator_123"
            await db.commit()

        resp = await client.get(
            f"/api/channels/{ch_id}/confirmations/{conf_id}",
            headers=seed["headers"],
        )
        body = resp.json()
        assert body["status"] == "approved"
        assert body["responded_by_open_id"] == "ou_operator_123"

    @pytest.mark.asyncio
    async def test_404_when_not_found(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        ch_id = await _seed_active_feishu_channel(session_factory, seed)
        resp = await client.get(
            f"/api/channels/{ch_id}/confirmations/{uuid.uuid4()}",
            headers=seed["headers"],
        )
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_outsider_rejected(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        outsider: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        ch_id = await _seed_active_feishu_channel(session_factory, seed)

        send_mock = AsyncMock(return_value=ChannelSendResult(ok=True))
        with patch(
            "fim_one.core.channels.feishu.FeishuChannel.send_interactive_card",
            new=send_mock,
        ):
            create = await client.post(
                f"/api/channels/{ch_id}/test-approval",
                json={},
                headers=seed["headers"],
            )
        conf_id = create.json()["confirmation_id"]

        resp = await client.get(
            f"/api/channels/{ch_id}/confirmations/{conf_id}",
            headers=outsider["headers"],
        )
        assert resp.status_code == 403


# ---------------------------------------------------------------------------
# Discover chats (Feishu group picker)
# ---------------------------------------------------------------------------


class TestDiscoverChats:
    @pytest.mark.asyncio
    async def test_create_mode_success(
        self, client: AsyncClient, seed: dict[str, Any]
    ) -> None:
        """App ID + secret + org_id (no channel_id) — calls Feishu."""
        fake_items = [
            {
                "chat_id": "oc_1",
                "name": "Ops Team",
                "avatar": "https://img/1.png",
                "description": "Daily ops",
                "external": False,
            },
            {
                "chat_id": "oc_2",
                "name": "External Client",
                "external": True,
                "member_count": 7,
            },
        ]
        list_mock = AsyncMock(return_value=fake_items)
        with patch(
            "fim_one.core.channels.feishu.FeishuChannel.list_chats",
            new=list_mock,
        ):
            resp = await client.post(
                "/api/channels/discover-chats",
                json={
                    "app_id": "cli_x",
                    "app_secret": "shh",
                    "org_id": seed["org_id"],
                },
                headers=seed["headers"],
            )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert len(body["items"]) == 2
        assert body["items"][0]["chat_id"] == "oc_1"
        assert body["items"][0]["name"] == "Ops Team"
        assert body["items"][0]["avatar"] == "https://img/1.png"
        assert body["items"][1]["external"] is True
        assert body["items"][1]["member_count"] == 7
        list_mock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_invalid_credentials_returns_400(
        self, client: AsyncClient, seed: dict[str, Any]
    ) -> None:
        list_mock = AsyncMock(
            side_effect=RuntimeError(
                "Feishu list_chats failed: invalid app_secret"
            )
        )
        with patch(
            "fim_one.core.channels.feishu.FeishuChannel.list_chats",
            new=list_mock,
        ):
            resp = await client.post(
                "/api/channels/discover-chats",
                json={
                    "app_id": "cli_x",
                    "app_secret": "wrong",
                    "org_id": seed["org_id"],
                },
                headers=seed["headers"],
            )
        assert resp.status_code == 400
        assert "invalid app_secret" in resp.json()["detail"]

    @pytest.mark.asyncio
    async def test_edit_mode_uses_stored_secret(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as db:
            ch = Channel(
                id=str(uuid.uuid4()),
                name="E",
                type="feishu",
                org_id=seed["org_id"],
                created_by=seed["user_id"],
                config={
                    "app_id": "cli_x",
                    "app_secret": "stored-secret",
                    "chat_id": "oc_old",
                },
            )
            db.add(ch)
            await db.commit()

        captured: dict[str, Any] = {}

        async def _fake_list_chats(
            self: Any, *args: Any, **kwargs: Any
        ) -> list[dict[str, Any]]:
            captured["app_id"] = self.config.get("app_id")
            captured["app_secret"] = self.config.get("app_secret")
            return []

        with patch(
            "fim_one.core.channels.feishu.FeishuChannel.list_chats",
            _fake_list_chats,
        ):
            resp = await client.post(
                "/api/channels/discover-chats",
                json={"app_id": "cli_x", "channel_id": ch.id},
                headers=seed["headers"],
            )
        assert resp.status_code == 200, resp.text
        # The adapter passed to list_chats must have decrypted secret.
        assert captured["app_secret"] == "stored-secret"
        assert captured["app_id"] == "cli_x"

    @pytest.mark.asyncio
    async def test_outsider_rejected(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        outsider: dict[str, Any],
    ) -> None:
        resp = await client.post(
            "/api/channels/discover-chats",
            json={
                "app_id": "cli_x",
                "app_secret": "s",
                "org_id": seed["org_id"],
            },
            headers=outsider["headers"],
        )
        assert resp.status_code == 403

    @pytest.mark.asyncio
    async def test_missing_secret_in_create_mode_returns_400(
        self, client: AsyncClient, seed: dict[str, Any]
    ) -> None:
        resp = await client.post(
            "/api/channels/discover-chats",
            json={"app_id": "cli_x", "org_id": seed["org_id"]},
            headers=seed["headers"],
        )
        assert resp.status_code == 400
        assert "app_secret" in resp.json()["detail"]

    @pytest.mark.asyncio
    async def test_unauthenticated_rejected(
        self, client: AsyncClient, seed: dict[str, Any]
    ) -> None:
        resp = await client.post(
            "/api/channels/discover-chats",
            json={
                "app_id": "cli_x",
                "app_secret": "s",
                "org_id": seed["org_id"],
            },
        )
        assert resp.status_code in (401, 403)


# ---------------------------------------------------------------------------
# Feishu callback
# ---------------------------------------------------------------------------


SIGNING_KEY = "signing-key"


def _sign_body(payload: dict[str, Any]) -> tuple[bytes, dict[str, str]]:
    """Serialize + sign a callback payload the way Feishu does."""
    import hashlib

    body = json.dumps(payload).encode("utf-8")
    ts, nonce = "1700000000", "n0nce"
    m = hashlib.sha256()
    m.update(ts.encode())
    m.update(nonce.encode())
    m.update(SIGNING_KEY.encode())
    m.update(body)
    return body, {
        "X-Lark-Request-Timestamp": ts,
        "X-Lark-Request-Nonce": nonce,
        "X-Lark-Signature": m.hexdigest(),
        "Content-Type": "application/json",
    }


def _feishu_encrypt(payload: dict[str, Any]) -> str:
    """AES-encrypt a payload into Feishu's ``encrypt`` envelope value."""
    import base64
    import hashlib

    from cryptography.hazmat.primitives.ciphers import (
        Cipher,
        algorithms,
        modes,
    )

    key = hashlib.sha256(SIGNING_KEY.encode("utf-8")).digest()
    iv = b"\x02" * 16
    plaintext = json.dumps(payload).encode("utf-8")
    pad_len = 16 - (len(plaintext) % 16)
    padded = plaintext + bytes([pad_len]) * pad_len
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return base64.b64encode(
        iv + encryptor.update(padded) + encryptor.finalize()
    ).decode("ascii")


class TestFeishuCallback:
    """Callback flow under the hardened rules: signed requests only
    (``encrypt_key`` fails closed) and card clicks authorized against the
    agent's ``confirmation_approver_scope`` via the feishu OAuth binding.
    """

    async def _post(
        self, client: AsyncClient, channel_id: str, payload: dict[str, Any]
    ) -> Any:
        body, headers = _sign_body(payload)
        return await client.post(
            f"/api/channels/{channel_id}/callback",
            content=body,
            headers=headers,
        )

    async def _seed_callback(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        seed: dict[str, Any],
        *,
        name: str,
        approver_scope: str = "initiator",
        bind_open_id: str | None = "ou_operator",
        bind_to_user_id: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> tuple[Channel, ConfirmationRequest]:
        """Channel (with encrypt_key) + agent + pending confirmation, and
        optionally a feishu OAuth binding mapping ``bind_open_id`` to
        ``bind_to_user_id`` (default: the seed user)."""
        from fim_one.db.models.agent import Agent

        async with session_factory() as db:
            ch = Channel(
                id=str(uuid.uuid4()),
                name=name,
                type="feishu",
                org_id=seed["org_id"],
                created_by=seed["user_id"],
                config={
                    "app_id": "cli_x",
                    "app_secret": "s",
                    "encrypt_key": SIGNING_KEY,
                },
            )
            db.add(ch)
            agent = Agent(
                id=str(uuid.uuid4()),
                user_id=seed["user_id"],
                org_id=seed["org_id"],
                name=f"Agent {name}",
                confirmation_approver_scope=approver_scope,
            )
            db.add(agent)
            req = ConfirmationRequest(
                id=str(uuid.uuid4()),
                tool_call_id="tc",
                agent_id=agent.id,
                user_id=seed["user_id"],
                org_id=seed["org_id"],
                channel_id=ch.id,
                status="pending",
                payload=payload or {"tool_name": "x"},
            )
            db.add(req)
            if bind_open_id:
                await link_external(
                    db,
                    user_id=bind_to_user_id or seed["user_id"],
                    provider="feishu",
                    subject=bind_open_id,
                )
            await db.commit()
        return ch, req

    async def _fetch(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        req_id: str,
    ) -> ConfirmationRequest:
        async with session_factory() as db:
            return (
                await db.execute(
                    select(ConfirmationRequest).where(
                        ConfirmationRequest.id == req_id
                    )
                )
            ).scalar_one()

    @pytest.mark.asyncio
    async def test_url_verification_echoes_challenge(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as db:
            ch = Channel(
                id=str(uuid.uuid4()),
                name="CB",
                type="feishu",
                org_id=seed["org_id"],
                created_by=seed["user_id"],
                config={
                    "app_id": "cli_x",
                    "app_secret": "s",
                    "encrypt_key": SIGNING_KEY,
                },
            )
            db.add(ch)
            await db.commit()

        # No auth header — callback is public but must be signed.
        resp = await self._post(
            client, ch.id, {"type": "url_verification", "challenge": "xyz"}
        )
        assert resp.status_code == 200
        assert resp.json() == {"challenge": "xyz"}

    @pytest.mark.asyncio
    async def test_encrypted_envelope_handshake(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """With encryption enabled, Feishu wraps the handshake in an AES
        envelope — it must decrypt and echo the challenge."""
        async with session_factory() as db:
            ch = Channel(
                id=str(uuid.uuid4()),
                name="CB-Enc",
                type="feishu",
                org_id=seed["org_id"],
                created_by=seed["user_id"],
                config={
                    "app_id": "cli_x",
                    "app_secret": "s",
                    "encrypt_key": SIGNING_KEY,
                },
            )
            db.add(ch)
            await db.commit()

        envelope = {
            "encrypt": _feishu_encrypt(
                {"type": "url_verification", "challenge": "enc-xyz"}
            )
        }
        resp = await self._post(client, ch.id, envelope)
        assert resp.status_code == 200
        assert resp.json() == {"challenge": "enc-xyz"}

    @pytest.mark.asyncio
    async def test_keyless_channel_rejects_callbacks(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """Legacy channel row without encrypt_key → signature verification
        fails closed, every callback is 401."""
        async with session_factory() as db:
            ch = Channel(
                id=str(uuid.uuid4()),
                name="Keyless",
                type="feishu",
                org_id=seed["org_id"],
                created_by=seed["user_id"],
                config={"app_id": "cli_x", "app_secret": "s"},
            )
            db.add(ch)
            await db.commit()

        resp = await client.post(
            f"/api/channels/{ch.id}/callback",
            json={"type": "url_verification", "challenge": "xyz"},
        )
        assert resp.status_code == 401

    @pytest.mark.asyncio
    async def test_approve_flips_pending_row(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        ch, req = await self._seed_callback(
            session_factory, seed, name="CB2"
        )
        resp = await self._post(
            client,
            ch.id,
            {
                "action": {
                    "value": {
                        "confirmation_id": req.id,
                        "decision": "approve",
                    }
                },
                "open_id": "ou_operator",
            },
        )
        assert resp.status_code == 200

        row = await self._fetch(session_factory, req.id)
        assert row.status == "approved"
        assert row.responded_by_open_id == "ou_operator"
        assert row.responded_at is not None
        # The mapped FIM user is stamped — Feishu decisions carry the
        # same audit identity as portal decisions.
        assert row.approver_user_id == seed["user_id"]

    @pytest.mark.asyncio
    async def test_reject_flips_pending_row(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        ch, req = await self._seed_callback(
            session_factory, seed, name="CB3"
        )
        resp = await self._post(
            client,
            ch.id,
            {
                "action": {
                    "value": {
                        "confirmation_id": req.id,
                        "decision": "reject",
                    }
                },
                "open_id": "ou_operator",
            },
        )
        assert resp.status_code == 200
        row = await self._fetch(session_factory, req.id)
        assert row.status == "rejected"

    @pytest.mark.asyncio
    async def test_unlinked_clicker_denied(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """An open_id with no feishu OAuth binding cannot decide — the
        row stays pending and no decided card is returned."""
        ch, req = await self._seed_callback(
            session_factory, seed, name="CB-Unlinked", bind_open_id=None
        )
        resp = await self._post(
            client,
            ch.id,
            {
                "action": {
                    "value": {
                        "confirmation_id": req.id,
                        "decision": "approve",
                    }
                },
                "open_id": "ou_stranger",
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["toast"]["type"] == "error"
        assert "card" not in body  # card stays pending / clickable
        row = await self._fetch(session_factory, req.id)
        assert row.status == "pending"
        assert row.approver_user_id is None

    # -- The channel's app is not the app the user signed in through ----------

    @staticmethod
    def _click(req_id: str, *, open_id: str, union_id: str | None) -> dict[str, Any]:
        """A card click in the current callback schema, as another app sees the clicker."""
        operator = {"open_id": open_id, **({"union_id": union_id} if union_id else {})}
        return {
            "schema": "2.0",
            "event": {
                "operator": operator,
                "action": {"value": {"confirmation_id": req_id, "decision": "approve"}},
            },
        }

    @pytest.mark.asyncio
    async def test_a_click_seen_by_another_app_is_matched_by_union_id(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """The user signed in through the login app (``ou_login_app``); the
        approval app knows the same person under another ``open_id`` and the
        same ``union_id``."""
        ch, req = await self._seed_callback(
            session_factory, seed, name="CB-OtherApp", bind_open_id=None
        )
        async with session_factory() as db:
            await link_external(
                db,
                user_id=seed["user_id"],
                provider="feishu",
                subject="ou_login_app",
                alt_subject="on_union_1",
                commit=True,
            )

        resp = await self._post(
            client, ch.id, self._click(req.id, open_id="ou_approval_app", union_id="on_union_1")
        )

        assert resp.status_code == 200
        row = await self._fetch(session_factory, req.id)
        assert row.status == "approved"
        assert row.approver_user_id == seed["user_id"]
        # What is recorded is the id the click actually carried.
        assert row.responded_by_open_id == "ou_approval_app"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("union_id", [None, "on_someone_else"])
    async def test_another_apps_click_without_a_known_union_id_is_denied(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
        union_id: str | None,
    ) -> None:
        ch, req = await self._seed_callback(
            session_factory, seed, name="CB-OtherApp-Unknown", bind_open_id=None
        )
        async with session_factory() as db:
            await link_external(
                db,
                user_id=seed["user_id"],
                provider="feishu",
                subject="ou_login_app",
                alt_subject="on_union_1",
                commit=True,
            )

        resp = await self._post(
            client, ch.id, self._click(req.id, open_id="ou_approval_app", union_id=union_id)
        )

        assert resp.json()["toast"]["type"] == "error"
        assert (await self._fetch(session_factory, req.id)).status == "pending"

    @pytest.mark.asyncio
    async def test_a_union_id_two_accounts_carry_identifies_nobody(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        from fim_one.db.models.user import User

        ch, req = await self._seed_callback(
            session_factory, seed, name="CB-OtherApp-Twice", bind_open_id=None
        )
        async with session_factory() as db:
            other = User(id=str(uuid.uuid4()), username="twin", email="twin@example.test")
            db.add(other)
            await db.flush()
            for user_id, subject in ((seed["user_id"], "ou_a"), (other.id, "ou_b")):
                await link_external(
                    db, user_id=user_id, provider="feishu", subject=subject, alt_subject="on_twice"
                )
            await db.commit()

        resp = await self._post(
            client, ch.id, self._click(req.id, open_id="ou_approval_app", union_id="on_twice")
        )

        assert resp.json()["toast"]["type"] == "error"
        assert (await self._fetch(session_factory, req.id)).status == "pending"

    @pytest.mark.asyncio
    async def test_the_open_id_wins_over_the_union_id(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """A click whose ``open_id`` is linked is that account's, whatever
        ``union_id`` comes with it."""
        from fim_one.db.models.user import User

        ch, req = await self._seed_callback(session_factory, seed, name="CB-Both")
        async with session_factory() as db:
            other = User(id=str(uuid.uuid4()), username="twin2", email="twin2@example.test")
            db.add(other)
            await db.flush()
            await link_external(
                db,
                user_id=other.id,
                provider="feishu",
                subject="ou_twin",
                alt_subject="on_twin",
                commit=True,
            )

        resp = await self._post(
            client, ch.id, self._click(req.id, open_id="ou_operator", union_id="on_twin")
        )

        assert resp.status_code == 200
        row = await self._fetch(session_factory, req.id)
        assert (row.status, row.approver_user_id) == ("approved", seed["user_id"])

    @pytest.mark.asyncio
    async def test_a_disabled_linked_account_is_told_it_is_disabled(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """The account is still there; the toast must not say it no longer exists."""
        from fim_one.db.models.user import User

        ch, req = await self._seed_callback(session_factory, seed, name="CB-Disabled")
        async with session_factory() as db:
            user = await db.get(User, seed["user_id"])
            assert user is not None
            user.is_active = False
            await db.commit()
        resp = await self._post(
            client,
            ch.id,
            {
                "action": {"value": {"confirmation_id": req.id, "decision": "approve"}},
                "open_id": "ou_operator",
            },
        )
        assert resp.status_code == 200
        toast = resp.json()["toast"]
        assert toast["type"] == "error"
        assert "disabled" in toast["content"]
        assert "no longer exists" not in toast["content"]
        row = await self._fetch(session_factory, req.id)
        assert row.status == "pending"

    @pytest.mark.asyncio
    async def test_out_of_scope_user_denied(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        outsider: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """scope=initiator: a mapped user who is NOT the initiator is
        denied even though their Feishu account is linked."""
        ch, req = await self._seed_callback(
            session_factory,
            seed,
            name="CB-Scope",
            bind_open_id="ou_other",
            bind_to_user_id=outsider["user_id"],
        )
        resp = await self._post(
            client,
            ch.id,
            {
                "action": {
                    "value": {
                        "confirmation_id": req.id,
                        "decision": "approve",
                    }
                },
                "open_id": "ou_other",
            },
        )
        assert resp.status_code == 200
        assert resp.json()["toast"]["type"] == "error"
        row = await self._fetch(session_factory, req.id)
        assert row.status == "pending"

    @pytest.mark.asyncio
    async def test_org_member_allowed_under_org_members_scope(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        # A second user who IS an org member, linked to ou_member.
        async with session_factory() as db:
            member = User(
                id=str(uuid.uuid4()),
                username="member",
                email="m@test.com",
                is_admin=False,
            )
            db.add(member)
            db.add(
                OrgMembership(
                    id=str(uuid.uuid4()),
                    org_id=seed["org_id"],
                    user_id=member.id,
                    role="member",
                )
            )
            await db.commit()

        ch, req = await self._seed_callback(
            session_factory,
            seed,
            name="CB-OrgScope",
            approver_scope="org_members",
            bind_open_id="ou_member",
            bind_to_user_id=member.id,
        )
        resp = await self._post(
            client,
            ch.id,
            {
                "action": {
                    "value": {
                        "confirmation_id": req.id,
                        "decision": "approve",
                    }
                },
                "open_id": "ou_member",
            },
        )
        assert resp.status_code == 200
        row = await self._fetch(session_factory, req.id)
        assert row.status == "approved"
        assert row.approver_user_id == member.id

    @pytest.mark.asyncio
    async def test_double_click_is_idempotent(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        ch, req = await self._seed_callback(
            session_factory, seed, name="CB4", payload={}
        )
        # First click: approve.
        await self._post(
            client,
            ch.id,
            {
                "action": {
                    "value": {"confirmation_id": req.id, "decision": "approve"}
                },
                "open_id": "ou_operator",
            },
        )
        # Second click: reject should be ignored (already terminal).
        await self._post(
            client,
            ch.id,
            {
                "action": {
                    "value": {"confirmation_id": req.id, "decision": "reject"}
                },
                "open_id": "ou_operator",
            },
        )
        row = await self._fetch(session_factory, req.id)
        assert row.status == "approved"
        assert row.responded_by_open_id == "ou_operator"

    @pytest.mark.asyncio
    async def test_first_click_returns_decided_card(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """The webhook replaces the confirmation card with a decided
        card on the first approve — this is what disables the buttons
        client-side so the user can't click again.
        """
        ch, req = await self._seed_callback(
            session_factory,
            seed,
            name="CB-Decided-1",
            payload={"tool_name": "send_email"},
        )
        resp = await self._post(
            client,
            ch.id,
            {
                "action": {
                    "value": {"confirmation_id": req.id, "decision": "approve"}
                },
                "open_id": "ou_operator",
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["toast"]["type"] == "success"
        assert body["toast"]["content"] == "Approval recorded."
        assert body["card"]["type"] == "raw"
        new_card = body["card"]["data"]
        assert new_card["schema"] == "2.0"
        assert new_card["header"]["template"] == "green"
        # No buttons in the decided card — this is what prevents
        # further clicks.
        elements = new_card["body"]["elements"]
        serialized = json.dumps(elements)
        assert '"tag": "button"' not in serialized

    @pytest.mark.asyncio
    async def test_second_click_toast_says_already_decided(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """Duplicate click (e.g. stale client) must show a distinct
        toast and still return the decided card — the DB stays
        unchanged.
        """
        ch, req = await self._seed_callback(
            session_factory,
            seed,
            name="CB-Decided-2",
            payload={"tool_name": "ship_it"},
        )
        payload = {
            "action": {
                "value": {"confirmation_id": req.id, "decision": "approve"}
            },
            "open_id": "ou_operator",
        }
        # First click — terminal approved.
        first = await self._post(client, ch.id, payload)
        assert first.status_code == 200
        assert first.json()["toast"]["content"] == "Approval recorded."

        # Second click — must tell the clicker it's already approved.
        second = await self._post(client, ch.id, payload)
        assert second.status_code == 200
        sbody = second.json()
        assert sbody["toast"]["type"] == "success"
        assert sbody["toast"]["content"] == (
            "This request was already approved."
        )
        # Decided card is still returned so a stale client catches up.
        assert sbody["card"]["type"] == "raw"
        assert sbody["card"]["data"]["header"]["template"] == "green"

    @pytest.mark.asyncio
    async def test_invalid_signature_rejected(
        self,
        client: AsyncClient,
        seed: dict[str, Any],
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        async with session_factory() as db:
            ch = Channel(
                id=str(uuid.uuid4()),
                name="CB5",
                type="feishu",
                org_id=seed["org_id"],
                created_by=seed["user_id"],
                config={
                    "app_id": "cli_x",
                    "app_secret": "s",
                    "encrypt_key": SIGNING_KEY,
                },
            )
            db.add(ch)
            await db.commit()

        headers = {
            "X-Lark-Request-Timestamp": "0",
            "X-Lark-Request-Nonce": "n",
            "X-Lark-Signature": "0" * 64,  # wrong
        }
        resp = await client.post(
            f"/api/channels/{ch.id}/callback",
            content=json.dumps({"foo": "bar"}),
            headers={**headers, "Content-Type": "application/json"},
        )
        assert resp.status_code == 401
