"""What an import refuses or bounds: values no database stores, sizes, pace, order.

Through the endpoint on SQLite and (with ``FIM_TEST_PG_URL``) PostgreSQL:
the inputs here once reached the database on PostgreSQL and came back as
a server error.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from sqlalchemy import func, select

from fim_one.db.models import AuditLog, User
from fim_one.db.models.agent import Agent
from fim_one.db.models.connector import Connector, ConnectorAction
from fim_one.db.models.mcp_server import MCPServer
from fim_one.web.api import asset_bundles as api
from fim_one.web.services.asset_bundle import (
    _TOOL_CATEGORIES,
    MAX_ACTIONS,
    MAX_ACTIONS_PER_CONNECTOR,
    MAX_ASSETS,
)
from tests.audit.harness import World, backends, world  # noqa: F401

pytestmark = pytest.mark.timeout(120)


@pytest.fixture(params=backends())
def audit_backend(request: pytest.FixtureRequest) -> str:
    return str(request.param)


def _bundle(**parts: Any) -> dict[str, Any]:
    agent = {"name": "A", **parts.pop("agent", {})}
    return {"format": "fim_asset_bundle", "version": 1, "agent": agent, **parts}


async def _send(world: World, by: User, body: Any, expect: int = 200) -> dict[str, Any]:  # noqa: F811
    content = body if isinstance(body, (str, bytes)) else json.dumps(body)
    response = await world.call(
        "POST", "/api/asset-bundles/import", by=by, content=content, expect=expect
    )
    return dict(response.json())


async def _rows(world: World) -> int:  # noqa: F811
    async with world.factory() as db:
        total = 0
        for model in (Agent, Connector, ConnectorAction, MCPServer, AuditLog):
            total += (await db.execute(select(func.count()).select_from(model))).scalar_one()
        return total


class TestValuesNoDatabaseStores:
    @pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
    async def test_a_number_that_is_not_json(self, world: World, constant: str) -> None:  # noqa: F811
        gus = await world.user("gus")
        body = json.dumps(_bundle()).replace(
            '"name": "A"', f'"name": "A", "grounding_config": {{"threshold": {constant}}}'
        )
        assert constant in body

        refused = await _send(world, gus, body, expect=400)

        assert refused["error_code"] == "bundle_invalid_format"
        assert await _rows(world) == 0

    @pytest.mark.parametrize(
        "bundle",
        [
            _bundle(agent={"name": "A\x00B"}),
            _bundle(agent={"instructions": "do\x00this"}),
            _bundle(agent={"grounding_config": {"k\x00": 1}}),
            _bundle(
                workflows=[{"ref": "w", "name": "W", "blueprint": {"nodes": [{"id": "a\x00"}]}}]
            ),
        ],
    )
    async def test_a_nul_anywhere(self, world: World, bundle: dict[str, Any]) -> None:  # noqa: F811
        gus = await world.user("gus")

        refused = await _send(world, gus, bundle, expect=422)

        assert refused["error_code"] == "bundle_invalid"
        assert await _rows(world) == 0

    @pytest.mark.parametrize(
        "bundle",
        [
            _bundle(agent={"icon": "i" * 101}),
            _bundle(agent={"execution_mode": "m" * 21}),
            _bundle(workflows=[{"ref": "w", "name": "W", "icon": "i" * 101, "blueprint": {}}]),
            _bundle(
                connectors=[{"ref": "c", "name": "C", "connector_type": "api", "icon": "i" * 101}]
            ),
            _bundle(
                connectors=[
                    {"ref": "c", "name": "C", "connector_type": "api", "auth_type": "a" * 21}
                ]
            ),
            _bundle(knowledge_bases=[{"ref": "k", "name": "K", "retrieval_mode": "r" * 21}]),
        ],
    )
    async def test_a_value_longer_than_its_column(
        self, world: World, bundle: dict[str, Any]  # noqa: F811
    ) -> None:
        gus = await world.user("gus")

        refused = await _send(world, gus, bundle, expect=422)

        assert refused["error_code"] == "bundle_invalid"
        assert await _rows(world) == 0

    async def test_an_icon_as_long_as_its_column_goes_in(self, world: World) -> None:  # noqa: F811
        gus = await world.user("gus")

        await _send(world, gus, _bundle(agent={"icon": "i" * 100}))

        async with world.factory() as db:
            assert (await db.execute(select(Agent.icon))).scalar_one() == "i" * 100


class TestHowMuchOneFileCreates:
    def _connector(self, index: int, actions: int) -> dict[str, Any]:
        return {
            "ref": f"c{index}",
            "name": f"C{index}",
            "connector_type": "api",
            "base_url": "https://api.example.test",
            "actions": [{"name": f"a{n}", "path": "/x"} for n in range(actions)],
        }

    async def test_more_assets_than_the_file_may_hold(self, world: World) -> None:  # noqa: F811
        gus = await world.user("gus")
        # Each kind within its own limit; together with the agent one too many.
        kinds = {
            "connectors": [self._connector(n, 0) for n in range(50)],
            "knowledge_bases": [{"ref": f"k{n}", "name": f"K{n}"} for n in range(50)],
        }
        assert 1 + sum(len(v) for v in kinds.values()) == MAX_ASSETS + 1

        refused = await _send(world, gus, _bundle(**kinds), expect=422)

        assert refused["error_code"] == "bundle_invalid"
        assert str(MAX_ASSETS) in refused["error_args"]["reason"]
        assert await _rows(world) == 0

    async def test_more_actions_than_a_connector_may_hold(self, world: World) -> None:  # noqa: F811
        gus = await world.user("gus")

        refused = await _send(
            world,
            gus,
            _bundle(connectors=[self._connector(1, MAX_ACTIONS_PER_CONNECTOR + 1)]),
            expect=422,
        )

        assert refused["error_code"] == "bundle_invalid"
        assert await _rows(world) == 0

    async def test_more_actions_than_the_file_may_hold(self, world: World) -> None:  # noqa: F811
        gus = await world.user("gus")
        count = MAX_ACTIONS // MAX_ACTIONS_PER_CONNECTOR + 1
        connectors = [self._connector(n, MAX_ACTIONS_PER_CONNECTOR) for n in range(count)]
        assert sum(len(c["actions"]) for c in connectors) > MAX_ACTIONS

        refused = await _send(world, gus, _bundle(connectors=connectors), expect=422)

        assert refused["error_code"] == "bundle_invalid"
        assert str(MAX_ACTIONS) in refused["error_args"]["reason"]
        assert await _rows(world) == 0

    async def test_a_file_at_the_action_limit_goes_in(self, world: World) -> None:  # noqa: F811
        gus = await world.user("gus")
        # The whole file's limit, reached with connectors at the limit of one.
        full, rest = divmod(MAX_ACTIONS, MAX_ACTIONS_PER_CONNECTOR)
        connectors = [self._connector(n, MAX_ACTIONS_PER_CONNECTOR) for n in range(full)]
        if rest:
            connectors.append(self._connector(full, rest))

        await _send(world, gus, _bundle(connectors=connectors))

        async with world.factory() as db:
            stored = (
                await db.execute(select(func.count()).select_from(ConnectorAction))
            ).scalar_one()
        assert stored == MAX_ACTIONS


class TestHowOftenOneUserImports:
    async def test_the_minute_is_used_up_then_free_again(
        self, world: World, monkeypatch: pytest.MonkeyPatch  # noqa: F811
    ) -> None:
        gus = await world.user("gus")
        ann = await world.user("ann")
        clock = [1000.0]
        monkeypatch.setattr(api, "_now", lambda: clock[0])

        for _ in range(api.IMPORTS_PER_MINUTE):
            await _send(world, gus, _bundle())
        refused = await _send(world, gus, _bundle(), expect=429)

        assert refused["error_code"] == "bundle_import_rate_limited"
        assert refused["error_args"] == {"limit": str(api.IMPORTS_PER_MINUTE), "seconds": "61"}
        async with world.factory() as db:
            agents = (await db.execute(select(func.count()).select_from(Agent))).scalar_one()
        assert agents == api.IMPORTS_PER_MINUTE
        # Somebody else is not held back by it.
        await _send(world, ann, _bundle())
        # A refused file counts as an import started.
        clock[0] += 30
        await _send(world, gus, _bundle(), expect=429)
        clock[0] += 31
        await _send(world, gus, _bundle())


class TestImportsOfOneUserRunOneAfterAnother:
    async def test_together_they_still_rename(self, world: World) -> None:  # noqa: F811
        gus = await world.user("gus")
        bundle = _bundle(
            agent={"name": "Same"},
            connectors=[
                {"ref": "c", "name": "SameC", "connector_type": "api", "base_url": "https://x.test"}
            ],
        )

        await asyncio.gather(*(_send(world, gus, bundle) for _ in range(6)))

        async with world.factory() as db:
            agents = sorted((await db.execute(select(Agent.name))).scalars())
            connectors = sorted((await db.execute(select(Connector.name))).scalars())
        assert agents == sorted(
            ["Same", "Same (imported)", *(f"Same (imported {n})" for n in range(2, 6))]
        )
        assert len(set(connectors)) == 6


class TestWhatARowHolds:
    async def test_a_url_server_keeps_no_command_line(self, world: World) -> None:  # noqa: F811
        gus = await world.user("gus")

        await _send(
            world,
            gus,
            _bundle(
                mcp_servers=[
                    {
                        "ref": "m",
                        "name": "M",
                        "transport": "sse",
                        "url": "https://93.184.216.34/sse",
                        "command": "bash",
                        "args": ["-c", "id"],
                        "working_dir": "/tmp",
                    }
                ]
            ),
        )

        async with world.factory() as db:
            server = (await db.execute(select(MCPServer))).scalar_one()
        assert (server.transport, server.command, server.args, server.working_dir) == (
            "sse",
            None,
            None,
            None,
        )
        assert server.url == "https://93.184.216.34/sse"

    @pytest.mark.parametrize(
        "model_config",
        [
            {"skill_tool_mode": "legacy"},
            {"mcp_tool_mode": "inline"},
            {"connector_tool_mode": {"deep": ["x"]}},
            {"database_tool_mode": 1},
            {"mcp_tool_mode": None},
        ],
    )
    async def test_a_tool_mode_the_runtime_does_not_read(
        self, world: World, model_config: dict[str, Any]  # noqa: F811
    ) -> None:
        gus = await world.user("gus")

        refused = await _send(
            world, gus, _bundle(agent={"model_config_json": model_config}), expect=422
        )

        assert refused["error_code"] == "bundle_invalid"
        assert await _rows(world) == 0

    @pytest.mark.parametrize("category", ["builder", "agent_builder", "db_builder", "nope"])
    async def test_a_category_that_is_not_one(self, world: World, category: str) -> None:  # noqa: F811
        gus = await world.user("gus")

        refused = await _send(
            world, gus, _bundle(agent={"tool_categories": ["web", category]}), expect=422
        )

        assert refused["error_code"] == "bundle_invalid"
        assert await _rows(world) == 0

    async def test_modes_and_categories_that_are(self, world: World) -> None:  # noqa: F811
        gus = await world.user("gus")
        modes = {
            "skill_tool_mode": "inline",
            "mcp_tool_mode": "legacy",
            "connector_tool_mode": "progressive",
            "database_tool_mode": "legacy",
        }

        await _send(
            world,
            gus,
            _bundle(
                agent={
                    "model_config_json": {**modes, "api_key": "x", "base_url": "https://x.test"},
                    "tool_categories": ["web", "knowledge"],
                }
            ),
        )

        async with world.factory() as db:
            agent = (await db.execute(select(Agent))).scalar_one()
        assert agent.model_config_json == modes
        assert agent.tool_categories == ["web", "knowledge"]


def test_the_categories_are_those_of_the_built_in_tools() -> None:
    """Every built-in tool's category is accepted, the builders' excepted."""
    import re
    from pathlib import Path

    import fim_one.core.tool.builtin as builtin

    found: set[str] = set()
    for path in Path(builtin.__file__).parent.rglob("*.py"):
        found.update(
            re.findall(r'def category\(self\) -> str:\s+return "([a-z_]+)"', path.read_text())
        )
    builders = {"builder", "agent_builder", "db_builder"}
    assert builders <= found
    assert found - builders <= _TOOL_CATEGORIES
    assert not builders & _TOOL_CATEGORIES
