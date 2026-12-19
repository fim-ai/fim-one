# ruff: noqa: F811  (the `world` fixture is imported, then requested by name)
"""DB Builder tools act only on a connector the caller owns.

The connector id reaches the tools from the agent's own instructions, which
whoever creates the agent writes, so every tool must check ownership itself,
as the settings and sample-query tools always did.
"""

from __future__ import annotations

from typing import Any

import pytest

from fim_one.core.tool.builtin import db_builder
from fim_one.db.models.connector import Connector
from fim_one.db.models.database_schema import DatabaseSchema, SchemaColumn
from tests.audit.harness import World, world  # noqa: F401


async def _alices_database(world: World, owner_id: str) -> None:
    await world.add(
        Connector(
            id="db-1",
            user_id=owner_id,
            name="warehouse",
            type="database",
            db_config={"driver": "postgresql", "host": "db.test", "read_only": True},
        )
    )
    await world.add(
        DatabaseSchema(
            id="tbl-1",
            connector_id="db-1",
            table_name="payroll",
            description="owner text",
            is_visible=False,
        )
    )
    await world.add(
        SchemaColumn(
            id="col-1",
            schema_id="tbl-1",
            column_name="salary",
            data_type="int",
            description="owner column text",
            is_visible=False,
        )
    )


_CALLS: list[tuple[type[Any], dict[str, Any]]] = [
    (db_builder.DbListTablesTool, {}),
    (db_builder.DbGetTableDetailTool, {"table_name": "payroll"}),
    (
        db_builder.DbAnnotateTableTool,
        {"table_name": "payroll", "display_name": "x", "description": "injected"},
    ),
    (
        db_builder.DbAnnotateColumnTool,
        {
            "table_name": "payroll",
            "column_name": "salary",
            "display_name": "x",
            "description": "injected",
        },
    ),
    (db_builder.DbSetTableVisibilityTool, {"table_name": "payroll", "visible": True}),
    (db_builder.DbBatchSetVisibilityTool, {"prefixes": ["pay"], "visible": True}),
]


class TestDbBuilderOwnership:
    @pytest.mark.parametrize(
        ("tool_cls", "kwargs"), _CALLS, ids=lambda v: getattr(v, "__name__", "")
    )
    async def test_another_users_connector_is_refused_and_left_unchanged(
        self, world: World, tool_cls: type[Any], kwargs: dict[str, Any]
    ) -> None:
        alice = await world.user("alice")
        mallory = await world.user("mallory")
        await _alices_database(world, alice.id)

        answer = await tool_cls(connector_id="db-1", user_id=mallory.id).run(**kwargs)

        assert answer == "[Error] Connector not found or access denied."
        assert "payroll" not in answer
        table = await world.get(DatabaseSchema, "tbl-1")
        column = await world.get(SchemaColumn, "col-1")
        assert (table.is_visible, table.description) == (False, "owner text")
        assert (column.is_visible, column.description) == (False, "owner column text")
        assert await world.events() == []

    async def test_the_owner_can_still_use_every_tool(self, world: World) -> None:
        alice = await world.user("alice")
        await _alices_database(world, alice.id)
        args = {"connector_id": "db-1", "user_id": alice.id}

        listed = await db_builder.DbListTablesTool(**args).run()
        assert "payroll" in listed
        assert "payroll" in await db_builder.DbGetTableDetailTool(**args).run(table_name="payroll")
        await db_builder.DbAnnotateTableTool(**args).run(
            table_name="payroll", display_name="Payroll", description="new"
        )
        await db_builder.DbSetTableVisibilityTool(**args).run(table_name="payroll", visible=True)

        table = await world.get(DatabaseSchema, "tbl-1")
        assert (table.is_visible, table.description) == (True, "new")
