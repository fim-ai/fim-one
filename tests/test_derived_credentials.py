"""Tokens minted from another credential: the stream ticket and the artifact link.

A stream ticket (``POST /api/chat/ticket``) is accepted by the chat stream
endpoints and by nothing else. One asked for with an API key acts as that
key: it carries the key's scopes and stops with the key. An artifact link
asked for with an API key stops with the key too.
"""

from __future__ import annotations

import hashlib
import os
import uuid
from pathlib import Path
from typing import Any

import jwt
import pytest
from httpx import AsyncClient
from sqlalchemy import update

from fim_one.core.assembly.principal import AuthMethod
from fim_one.db import create_session
from fim_one.db.models import ApiKey, Conversation
from fim_one.web.api.chat import _resolve_user
from fim_one.web.auth import ALGORITHM, SECRET_KEY, create_sse_ticket
from fim_one.web.derived_credentials import create_stream_ticket
from fim_one.web.exceptions import AppError

from .test_org_tokens import _bearer, _user, app, client, db_env  # noqa: F401

pytestmark = pytest.mark.timeout(120)


async def _api_key(user_id: str, scopes: str | None) -> tuple[str, str]:
    """``(raw key, key id)``."""
    raw = "fim_" + uuid.uuid4().hex + uuid.uuid4().hex
    key_id = str(uuid.uuid4())
    async with create_session() as db:
        db.add(
            ApiKey(
                id=key_id,
                user_id=user_id,
                name="k",
                key_hash=hashlib.sha256(raw.encode()).hexdigest(),
                key_prefix=raw[:8],
                scopes=scopes,
                is_active=True,
            )
        )
        await db.commit()
    return raw, key_id


async def _ticket(client: AsyncClient, headers: dict[str, str]) -> str:  # noqa: F811
    resp = await client.post("/api/chat/ticket", headers=headers)
    assert resp.status_code == 200, resp.text
    return str(resp.json()["ticket"])


def _claims(token: str) -> dict[str, Any]:
    return dict(jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM]))


_MCP_LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}


class TestStreamTicketConfinement:
    async def test_a_ticket_is_not_a_bearer_for_the_published_api_or_mcp(
        self, client: AsyncClient  # noqa: F811
    ) -> None:
        from fim_one.db.models import SystemSetting

        user_id, session_h = await _user()
        chat_key, _ = await _api_key(user_id, "chat")
        async with create_session() as db:
            db.add(SystemSetting(key="feature.workflows", value="true"))
            await db.commit()
        for headers in (_bearer(chat_key), session_h):
            ticket = _bearer(await _ticket(client, headers))
            attempts = [
                await client.post("/api/mcp", headers=ticket, json=_MCP_LIST),
                await client.get("/api/mcp", headers=ticket),
                await client.get("/api/v1/runs/nope", headers=ticket),
                await client.post("/api/v1/runs/nope/cancel", headers=ticket),
                await client.post("/api/v1/agents/nope/invoke", headers=ticket, json={"input": "x"}),
                await client.post(
                    "/api/v1/workflows/nope/invoke/async", headers=ticket, json={"inputs": {}}
                ),
                await client.get("/api/auth/me", headers=ticket),
                await client.get("/api/conversations", headers=ticket),
            ]
            for resp in attempts:
                assert resp.status_code == 401, (resp.request.url, resp.text)

    async def test_the_resolver_takes_a_ticket_only_when_asked_to(
        self, client: AsyncClient  # noqa: F811
    ) -> None:
        user_id, session_h = await _user()
        ticket = await _ticket(client, session_h)
        with pytest.raises(AppError) as refused:
            await _resolve_user(ticket)
        assert (refused.value.status_code, refused.value.error_code) == (401, "invalid_token_type")
        with pytest.raises(AppError):
            await _resolve_user(ticket, allow_embed=True)
        principal, *_ = await _resolve_user(ticket, allow_ticket=True)
        assert principal is not None
        assert (principal.user_id, principal.auth) == (user_id, AuthMethod.SESSION)

    async def test_a_ticket_from_a_key_acts_as_the_key(self, client: AsyncClient) -> None:  # noqa: F811
        user_id, _ = await _user()
        chat_key, key_id = await _api_key(user_id, "chat,agents")
        ticket = await _ticket(client, _bearer(chat_key))
        assert _claims(ticket)["kid"] == key_id
        assert chat_key not in ticket
        principal, *_ = await _resolve_user(ticket, allow_ticket=True)
        assert principal is not None
        assert principal.auth is AuthMethod.API_KEY
        assert principal.scopes == frozenset({"chat", "agents"})

        unscoped, _ = await _api_key(user_id, None)
        principal, *_ = await _resolve_user(
            await _ticket(client, _bearer(unscoped)), allow_ticket=True
        )
        assert principal is not None
        assert (principal.auth, principal.scopes) == (AuthMethod.API_KEY, None)

    async def test_a_ticket_stops_with_its_key(self, client: AsyncClient) -> None:  # noqa: F811
        user_id, _ = await _user()
        for change in ({"is_active": False}, {"scopes": "agents"}, None):
            chat_key, key_id = await _api_key(user_id, "chat")
            ticket = await _ticket(client, _bearer(chat_key))
            async with create_session() as db:
                if change is None:
                    row = await db.get(ApiKey, key_id)
                    await db.delete(row)
                else:
                    await db.execute(update(ApiKey).where(ApiKey.id == key_id).values(**change))
                await db.commit()
            with pytest.raises(AppError) as refused:
                await _resolve_user(ticket, allow_ticket=True)
            expected = (403, "api_key_scope_denied") if change and "scopes" in change else (
                401, "api_key_revoked"
            )
            assert (refused.value.status_code, refused.value.error_code) == expected
            # Through the endpoint as well, before anything runs.
            resp = await client.post("/api/react", json={"q": "hi", "token": ticket})
            assert resp.status_code == expected[0], resp.text

    async def test_a_key_ticket_cannot_be_moved_to_another_account(
        self, client: AsyncClient  # noqa: F811
    ) -> None:
        user_id, _ = await _user()
        other_id, _ = await _user()
        _, key_id = await _api_key(user_id, None)
        forged = create_stream_ticket(other_id, api_key_id=key_id)
        with pytest.raises(AppError) as refused:
            await _resolve_user(forged, allow_ticket=True)
        assert refused.value.status_code == 401
        malformed = jwt.encode(
            {**_claims(create_stream_ticket(user_id)), "kid": None}, SECRET_KEY, algorithm=ALGORITHM
        )
        with pytest.raises(AppError) as refused:
            await _resolve_user(malformed, allow_ticket=True)
        assert refused.value.status_code == 401

    async def test_a_ticket_without_a_key_is_a_sessions(self, client: AsyncClient) -> None:  # noqa: F811
        user_id, _ = await _user()
        principal, *_ = await _resolve_user(create_sse_ticket(user_id), allow_ticket=True)
        assert principal is not None and principal.auth is AuthMethod.SESSION


class TestArtifactLinkFollowsItsKey:
    async def _artifact(self, user_id: str) -> str:
        conversation_id = str(uuid.uuid4())
        async with create_session() as db:
            db.add(Conversation(id=conversation_id, user_id=user_id, title="t", mode="react"))
            await db.commit()
        folder = Path(os.environ["UPLOADS_DIR"]) / "conversations" / conversation_id / "artifacts"
        folder.mkdir(parents=True)
        (folder / "a1_note.txt").write_text("hello")
        return f"/api/conversations/{conversation_id}/artifacts/a1"

    @pytest.fixture(autouse=True)
    def _uploads(self, monkeypatch: pytest.MonkeyPatch, db_env: None) -> None:  # noqa: F811
        from fim_one.web.api import artifacts

        monkeypatch.setattr(artifacts, "UPLOAD_ROOT", Path(os.environ["UPLOADS_DIR"]))

    async def test_a_link_from_a_key_stops_when_the_key_is_switched_off(
        self, client: AsyncClient  # noqa: F811
    ) -> None:
        user_id, _ = await _user()
        base = await self._artifact(user_id)
        chat_key, key_id = await _api_key(user_id, "chat")
        resp = await client.post(f"{base}/link", headers=_bearer(chat_key))
        assert resp.status_code == 200, resp.text
        link = resp.json()["data"]
        assert _claims(link["url"].split("token=")[1])["ak"] == key_id
        assert (await client.get(link["url"])).status_code == 200

        async with create_session() as db:
            await db.execute(update(ApiKey).where(ApiKey.id == key_id).values(is_active=False))
            await db.commit()
        for url in (link["url"], link["preview_url"]):
            resp = await client.get(url)
            assert resp.status_code == 401, resp.text
            assert resp.json()["error_code"] == "artifact_link_invalid"

    async def test_a_link_from_a_key_that_lost_the_scope_is_refused(
        self, client: AsyncClient  # noqa: F811
    ) -> None:
        user_id, _ = await _user()
        base = await self._artifact(user_id)
        chat_key, key_id = await _api_key(user_id, "chat")
        link = (await client.post(f"{base}/link", headers=_bearer(chat_key))).json()["data"]
        async with create_session() as db:
            await db.execute(update(ApiKey).where(ApiKey.id == key_id).values(scopes="agents"))
            await db.commit()
        assert (await client.get(link["url"])).status_code == 403

    async def test_a_sessions_link_is_unchanged(self, client: AsyncClient) -> None:  # noqa: F811
        user_id, session_h = await _user()
        base = await self._artifact(user_id)
        link = (await client.post(f"{base}/link", headers=session_h)).json()["data"]
        assert "ak" not in _claims(link["url"].split("token=")[1])
        assert (await client.get(link["url"])).status_code == 200
