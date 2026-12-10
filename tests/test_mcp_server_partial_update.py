"""An update of an MCP server writes only the fields the request names.

``PUT /api/mcp-servers/{id}`` with one field used to clear the server's
switched-off tools: the update model cleaned ``disabled_tools`` by assigning
it in a model validator, and an assignment counts the field as sent, so an
edit of the call timeout wrote ``disabled_tools = NULL`` and every tool was
offered again. Driven through the HTTP route here, as a client sends it.
"""

from __future__ import annotations

from typing import Any

import pytest

from fim_one.db.models.mcp_server import MCPServer
from fim_one.web.schemas.mcp_server import MCPServerCreate, MCPServerUpdate
from tests.audit.harness import World, world  # noqa: F401

pytestmark = pytest.mark.timeout(60)

HEADER = "Bearer mcp-owner-0123456789abcdef"
ENV_SECRET = "env-owner-secret-0123456789"


def _data(response: Any) -> Any:
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def _server(world: World, owner: Any, **extra: Any) -> str:
    body = {
        "name": "Calculator",
        "transport": "streamable_http",
        "url": "https://mcp.example.test/mcp",
        "headers": {"Authorization": HEADER},
        **extra,
    }
    created = _data(await world.call("POST", "/api/mcp-servers", by=owner, json=body))
    return str(created["id"])


async def _put(world: World, owner: Any, server_id: str, body: dict[str, Any]) -> Any:
    return _data(
        await world.call("PUT", f"/api/mcp-servers/{server_id}", by=owner, json=body)
    )


class TestTheSwitchedOffTools:
    async def test_an_edit_of_another_field_keeps_them(self, world: World) -> None:
        owner = await world.user("owner")
        server_id = await _server(world, owner)
        await _put(world, owner, server_id, {"disabled_tools": ["add"]})

        answer = await _put(world, owner, server_id, {"tool_timeout_seconds": 6})

        assert answer["disabled_tools"] == ["add"]
        row = await world.get(MCPServer, server_id)
        assert row.disabled_tools == ["add"]
        assert row.tool_timeout_seconds == 6

    @pytest.mark.parametrize("cleared", [[], None])
    async def test_naming_them_empty_clears_them(self, world: World, cleared: Any) -> None:
        owner = await world.user("owner")
        server_id = await _server(world, owner)
        await _put(world, owner, server_id, {"disabled_tools": ["add"]})

        answer = await _put(world, owner, server_id, {"disabled_tools": cleared})

        assert answer["disabled_tools"] == []
        assert (await world.get(MCPServer, server_id)).disabled_tools is None


class TestAnUnrelatedEditLeavesEverythingElse:
    async def test_secrets_switches_and_settings_are_kept(self, world: World) -> None:
        owner = await world.user("owner")
        server_id = await _server(
            world,
            owner,
            allow_fallback=True,
            is_active=True,
            tool_timeout_seconds=30,
            disabled_tools=["sub"],
            description="adds numbers",
        )
        before = await world.get(MCPServer, server_id)
        kept = {
            field: getattr(before, field)
            for field in (
                "headers",
                "env",
                "url",
                "allow_fallback",
                "is_active",
                "auth_type",
                "oauth_config",
                "disabled_tools",
                "tool_timeout_seconds",
                "description",
            )
        }

        await _put(world, owner, server_id, {"name": "Calculator 2"})

        after = await world.get(MCPServer, server_id)
        assert after.name == "Calculator 2"
        assert {field: getattr(after, field) for field in kept} == kept
        assert after.headers == {"Authorization": HEADER}


class TestTheModels:
    def test_an_update_counts_only_what_was_sent(self) -> None:
        assert MCPServerUpdate.model_validate({"tool_timeout_seconds": 6}).model_fields_set == {
            "tool_timeout_seconds"
        }
        assert MCPServerUpdate.model_validate({}).model_fields_set == set()

    def test_the_names_are_still_cleaned(self) -> None:
        update = MCPServerUpdate.model_validate({"disabled_tools": ["add", " add ", ""]})
        assert update.disabled_tools == ["add"]
        created = MCPServerCreate.model_validate(
            {"name": "c", "transport": "stdio", "command": "x", "disabled_tools": [" a ", "a"]}
        )
        assert created.disabled_tools == ["a"]


def _update_models() -> list[type]:
    """Every update-shaped request model of the web layer that takes an empty body."""
    import importlib
    import inspect
    import pkgutil

    from pydantic import BaseModel, ValidationError

    import fim_one.web.api as api
    import fim_one.web.schemas as schemas

    found: list[type] = []
    for package in (schemas, api):
        for info in pkgutil.iter_modules(package.__path__):
            module = importlib.import_module(f"{package.__name__}.{info.name}")
            for name, cls in inspect.getmembers(module, inspect.isclass):
                if (
                    issubclass(cls, BaseModel)
                    and cls.__module__ == module.__name__
                    and any(word in name for word in ("Update", "Patch", "Edit"))
                ):
                    try:
                        cls.model_validate({})
                    except ValidationError:
                        continue
                    found.append(cls)
    return found


def test_no_update_model_marks_a_field_sent_that_was_not() -> None:
    """The shape of the defect above, for every update model: an empty body sends nothing."""
    models = _update_models()
    assert MCPServerUpdate in models
    marked = {
        f"{cls.__module__}.{cls.__name__}": sorted(cls.model_validate({}).model_fields_set)
        for cls in models
        if cls.model_validate({}).model_fields_set
    }
    assert marked == {}
