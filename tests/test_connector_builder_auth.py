"""The builder's test tools sign in the way a real call of the connector does.

A secret typed into the connector form is stored apart from ``auth_config``.
``connector_test_connection`` and ``connector_test_action`` looked for it
there, under other names, and sent an empty credential: a connector that
worked in chats answered 401 to the assistant that was asked to test it.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from fim_one.core.oauth2 import store as oauth_store
from fim_one.core.tool.builtin import connector_builder
from fim_one.db.models.connector import Connector, ConnectorAction
from tests.audit.harness import World, world  # noqa: F401

TOOLS = ["connection", "action"]


@pytest.fixture()
async def alice(world: World) -> Any:  # noqa: F811
    return await world.user("alice")


@pytest.fixture()
def sent(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """The requests that left, each answered with 200."""
    requests: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={})

    monkeypatch.setattr(
        connector_builder,
        "get_safe_async_client",
        lambda auth=None, **_kw: httpx.AsyncClient(
            transport=httpx.MockTransport(answer), auth=auth
        ),
    )
    return requests


async def _try(world: World, which: str, connector_id: str, user_id: str) -> str:  # noqa: F811
    """Run one of the two test tools on the connector."""
    args = {"connector_id": connector_id, "user_id": user_id}
    if which == "connection":
        return await connector_builder.ConnectorTestConnectionTool(**args).run()
    await world.add(
        ConnectorAction(
            id="act-1", connector_id=connector_id, name="list", method="GET", path="/customers"
        )
    )
    return await connector_builder.ConnectorTestActionTool(**args).run(action_id="act-1")


@pytest.mark.parametrize("which", TOOLS)
@pytest.mark.parametrize(
    ("auth_type", "form", "header", "expected"),
    [
        ("bearer", {"default_token": "tok-1"}, "Authorization", "Bearer tok-1"),
        (
            "bearer",
            {"token_prefix": "Token", "default_token": "tok-1"},
            "Authorization",
            "Token tok-1",
        ),
        ("api_key", {"default_api_key": "key-1"}, "X-API-Key", "key-1"),
        (
            "api_key",
            {"header_name": "X-CRM-Key", "default_api_key": "key-1"},
            "X-CRM-Key",
            "key-1",
        ),
        (
            "basic",
            {"default_username": "ann", "default_password": "pw"},
            "Authorization",
            "Basic YW5uOnB3",
        ),
    ],
)
async def test_the_credential_saved_in_the_form_is_sent(
    world: World,  # noqa: F811
    alice: Any,
    sent: list[httpx.Request],
    auth_type: str,
    form: dict[str, str],
    header: str,
    expected: str,
    which: str,
) -> None:
    created = await world.call(
        "POST",
        "/api/connectors",
        by=alice,
        json={
            "name": "crm",
            "base_url": "https://crm.example.test",
            "auth_type": auth_type,
            "auth_config": form,
        },
    )

    await _try(world, which, created.json()["data"]["id"], alice.id)

    assert [request.headers.get(header) for request in sent] == [expected]


async def _connector(world: World, owner_id: str, auth_type: str, **fields: Any) -> None:  # noqa: F811
    await world.add(
        Connector(
            id="conn-1",
            user_id=owner_id,
            name="crm",
            base_url="https://crm.example.test",
            auth_type=auth_type,
            **fields,
        )
    )


@pytest.mark.parametrize("which", TOOLS)
@pytest.mark.parametrize(
    ("auth_type", "written", "header", "expected"),
    [
        ("bearer", {"token": "tok-1"}, "Authorization", "Bearer tok-1"),
        ("api_key", {"key": "key-1"}, "X-API-Key", "key-1"),
        ("api_key", {"key": "key-1", "header": "X-CRM-Key"}, "X-CRM-Key", "key-1"),
        ("basic", {"username": "ann", "password": "pw"}, "Authorization", "Basic YW5uOnB3"),
    ],
)
async def test_without_a_saved_one_what_an_assistant_wrote_is_sent(
    world: World,  # noqa: F811
    alice: Any,
    sent: list[httpx.Request],
    auth_type: str,
    written: dict[str, str],
    header: str,
    expected: str,
    which: str,
) -> None:
    await _connector(world, alice.id, auth_type, auth_config=written)

    await _try(world, which, "conn-1", alice.id)

    assert [request.headers.get(header) for request in sent] == [expected]


@pytest.mark.parametrize("which", TOOLS)
@pytest.mark.parametrize("auth_type", ["none", "bearer", "api_key", "basic"])
async def test_with_no_credential_at_all_no_empty_one_is_sent(
    world: World,  # noqa: F811
    alice: Any,
    sent: list[httpx.Request],
    auth_type: str,
    which: str,
) -> None:
    await _connector(world, alice.id, auth_type)

    await _try(world, which, "conn-1", alice.id)

    (request,) = sent
    assert "Authorization" not in request.headers
    assert "X-API-Key" not in request.headers


@pytest.mark.parametrize("which", TOOLS)
async def test_an_oauth_connector_uses_the_access_token(
    world: World,  # noqa: F811
    alice: Any,
    sent: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
    which: str,
) -> None:
    async def token(**_kw: Any) -> str:
        return "access-1"

    monkeypatch.setattr(oauth_store, "valid_access_token", token)
    await _connector(world, alice.id, "oauth2")

    await _try(world, which, "conn-1", alice.id)

    assert [request.headers.get("Authorization") for request in sent] == ["Bearer access-1"]


@pytest.mark.parametrize("which", TOOLS)
async def test_an_oauth_connector_nobody_authorized_is_not_called(
    world: World,  # noqa: F811
    alice: Any,
    sent: list[httpx.Request],
    which: str,
) -> None:
    await _connector(world, alice.id, "oauth2")

    answer = await _try(world, which, "conn-1", alice.id)

    assert answer.startswith("[Error] Connector 'crm' uses OAuth. Authorize it")
    assert sent == []
    assert await world.events("connector.action_test") == []
