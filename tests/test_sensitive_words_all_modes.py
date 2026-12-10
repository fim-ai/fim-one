"""The sensitive-word list applies to every way a message reaches a turn.

A ReAct turn, a plan turn and an Auto turn refuse a message holding a
blocked word before any model is asked; so do the published API and the
MCP endpoint, whatever the agent's execution mode.
"""

from __future__ import annotations

import hashlib
import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import update

from fim_one.db import create_session
from fim_one.db.models import Agent, ApiKey, Conversation
from fim_one.db.models.sensitive_word import SensitiveWord

from .test_embed import World, _bearer, app, client, db_env, llm_calls, world  # noqa: F401

pytestmark = pytest.mark.timeout(120)


async def _block(word: str) -> None:
    async with create_session() as db:
        db.add(SensitiveWord(word=word, is_active=True))
        await db.commit()


async def _conversation(user_id: str, agent_id: str, mode: str) -> str:
    conversation_id = str(uuid.uuid4())
    async with create_session() as db:
        db.add(Conversation(id=conversation_id, user_id=user_id, mode=mode, agent_id=agent_id))
        await db.commit()
    return conversation_id


def _no_model_was_asked(seen: dict[str, Any]) -> bool:
    return seen["loops"] == [] and all(not llm.calls for llm in seen["llms"])


class TestSensitiveWordsInEveryMode:
    @pytest.mark.parametrize("endpoint", ["react", "dag", "auto"])
    async def test_a_blocked_word_refuses_the_turn_before_any_model_call(
        self,
        client: AsyncClient,  # noqa: F811
        world: World,  # noqa: F811
        llm_calls: dict[str, Any],  # noqa: F811
        endpoint: str,
    ) -> None:
        await _block("forbiddenword")
        conversation_id = await _conversation(world.owner, world.agent, endpoint)
        token = world.owner_h["Authorization"].split()[1]
        resp = await client.post(
            f"/api/{endpoint}",
            json={
                "q": "tell me about ForbiddenWord please",
                "conversation_id": conversation_id,
                "agent_id": world.agent,
                "token": token,
            },
        )
        assert resp.status_code == 400, resp.text
        assert resp.json()["error_code"] == "sensitive_word_blocked"
        assert _no_model_was_asked(llm_calls)

    @pytest.mark.parametrize("mode", ["react", "dag", "auto"])
    async def test_the_published_api_and_mcp_refuse_it_for_an_agent_of_any_mode(
        self,
        client: AsyncClient,  # noqa: F811
        world: World,  # noqa: F811
        llm_calls: dict[str, Any],  # noqa: F811
        mode: str,
    ) -> None:
        await _block("forbiddenword")
        raw = "fim_" + uuid.uuid4().hex + uuid.uuid4().hex
        async with create_session() as db:
            await db.execute(
                update(Agent)
                .where(Agent.id == world.agent)
                .values(execution_mode=mode, mcp_enabled=True)
            )
            db.add(
                ApiKey(
                    id=str(uuid.uuid4()),
                    user_id=world.owner,
                    name="k",
                    key_hash=hashlib.sha256(raw.encode()).hexdigest(),
                    key_prefix=raw[:8],
                    scopes="agents:invoke",
                    is_active=True,
                )
            )
            await db.commit()
        resp = await client.post(
            f"/api/v1/agents/{world.agent}/invoke",
            headers=_bearer(raw),
            json={"input": "a forbiddenword inside"},
        )
        assert resp.status_code == 400, resp.text
        assert resp.json()["error_code"] == "sensitive_word_blocked"

        listed = await client.post(
            "/api/mcp",
            headers=_bearer(raw),
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        tool = listed.json()["result"]["tools"][0]["name"]
        called = await client.post(
            "/api/mcp",
            headers=_bearer(raw),
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": tool, "arguments": {"input": "a forbiddenword inside"}},
            },
        )
        result = called.json()["result"]
        assert result["isError"] is True
        assert "sensitive_word_blocked" in result["content"][0]["text"]
        assert _no_model_was_asked(llm_calls)


class TestTheWordListIsNotToldToStrangers:
    """Whether a word is on the list is answered to a known caller only."""

    @pytest.mark.parametrize("endpoint", ["react", "dag", "auto"])
    async def test_an_unauthenticated_message_is_refused_as_unauthenticated(
        self,
        client: AsyncClient,  # noqa: F811
        world: World,  # noqa: F811
        llm_calls: dict[str, Any],  # noqa: F811
        endpoint: str,
    ) -> None:
        await _block("secretprojectname")
        blocked = await client.post(
            f"/api/{endpoint}", json={"q": "x SecretProjectName y"}
        )
        harmless = await client.post(f"/api/{endpoint}", json={"q": "harmless"})
        # The same answer with and without the word: nothing to tell apart.
        assert blocked.status_code == 401, blocked.text
        assert harmless.status_code == 401, harmless.text
        assert blocked.json() == harmless.json()
        assert "sensitive_word_blocked" not in blocked.text
        assert _no_model_was_asked(llm_calls)

    @pytest.mark.parametrize("endpoint", ["react", "dag", "auto"])
    async def test_an_invalid_token_is_refused_before_the_word_list_is_asked(
        self,
        client: AsyncClient,  # noqa: F811
        world: World,  # noqa: F811
        endpoint: str,
    ) -> None:
        await _block("secretprojectname")
        resp = await client.post(
            f"/api/{endpoint}",
            json={"q": "x SecretProjectName y", "token": "not-a-token"},
        )
        assert resp.status_code == 401, resp.text
        assert "sensitive_word_blocked" not in resp.text

    @pytest.mark.parametrize("endpoint", ["react", "dag", "auto"])
    async def test_a_bearer_header_authenticates_like_a_token_in_the_body(
        self,
        client: AsyncClient,  # noqa: F811
        world: World,  # noqa: F811
        llm_calls: dict[str, Any],  # noqa: F811
        endpoint: str,
    ) -> None:
        """The caller is known from ``Authorization: Bearer`` on every chat
        endpoint: the word list answers them (and would not answer a stranger)."""
        await _block("forbiddenword")
        conversation_id = await _conversation(world.owner, world.agent, endpoint)
        resp = await client.post(
            f"/api/{endpoint}",
            headers=world.owner_h,
            json={
                "q": "tell me about ForbiddenWord please",
                "conversation_id": conversation_id,
                "agent_id": world.agent,
            },
        )
        assert resp.status_code == 400, resp.text
        assert resp.json()["error_code"] == "sensitive_word_blocked"
        assert _no_model_was_asked(llm_calls)

