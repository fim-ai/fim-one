"""A tool its owner switched off is off in chat and in workflows alike.

Run against a real MCP server (a stdio process speaking the protocol) with
``add`` switched off and ``sub`` on:

- ``mcp_tools`` (what chat, agents, sub-agents and workflow steps open a
  server through) leaves ``add`` out in both tool modes;
- the MCP step editor's tool listing leaves it out;
- a workflow MCP step that names ``add`` fails, saying it is switched off,
  whatever ``CONNECTOR_TOOL_MODE`` is, and ``sub`` still runs.
"""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import fim_one.db.models  # noqa: F401
from fim_one.core.assembly.principal import CallContext, provisional_principal
from fim_one.core.assembly.toolset import mcp_tools
from fim_one.core.mcp import MCPClient
from fim_one.core.workflow.nodes import MCPExecutor
from fim_one.core.workflow.types import (
    ExecutionContext,
    NodeResult,
    NodeStatus,
    NodeType,
    WorkflowNodeDef,
)
from fim_one.core.workflow.variable_store import VariableStore
from fim_one.db.base import Base
from fim_one.db.models.mcp_server import MCPServer
from fim_one.db.models.user import User
from tests.assembly import matrix as m

pytestmark = pytest.mark.timeout(120)

_CALCULATOR = '''
from mcp.server.mcpserver import MCPServer

app = MCPServer("calc")


@app.tool()
def add(a: int, b: int) -> int:
    """Add two numbers."""
    return a + b


@app.tool()
def sub(a: int, b: int) -> int:
    """Subtract b from a."""
    return a - b


if __name__ == "__main__":
    app.run()
'''


@pytest.fixture()
async def factory(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'tools.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture()
async def scene(
    factory: async_sessionmaker[AsyncSession], tmp_path: Path
) -> m.Scene:
    """The owner's stdio server is the calculator, with ``add`` switched off."""
    script = tmp_path / "calc.py"
    script.write_text(_CALCULATOR)
    seeded = await m.seed_scene(factory, m.SceneKey("owner", True, True, False))
    async with factory() as s:
        await s.execute(
            update(MCPServer)
            .where(MCPServer.id == seeded.ids["mcp_stdio"])
            .values(command=sys.executable, args=[str(script)], env={}, disabled_tools=["add"])
        )
        await s.commit()
    return seeded


def _real_server(factory: async_sessionmaker[AsyncSession]) -> Any:
    """The seeded world, but with a real MCP client and stdio allowed."""
    from contextlib import ExitStack

    stack = ExitStack()
    stack.enter_context(m.outside_world(factory))
    stack.enter_context(patch("fim_one.core.mcp.MCPClient", MCPClient))
    stack.enter_context(patch.dict("os.environ", {"ALLOW_STDIO_MCP": "true"}))
    return stack


async def _row(factory: async_sessionmaker[AsyncSession], scene: m.Scene) -> MCPServer:
    async with factory() as s:
        return (
            await s.execute(select(MCPServer).where(MCPServer.id == scene.ids["mcp_stdio"]))
        ).scalar_one()


async def _run_step(scene: m.Scene, tool: str) -> NodeResult:
    node = WorkflowNodeDef(
        id="mcp_1",
        type=NodeType.MCP,
        data={
            "server_id": scene.ids["mcp_stdio"],
            "tool_name": tool,
            "parameters": {"a": "5", "b": "3"},
        },
    )
    ctx = ExecutionContext(run_id="run-1", user_id=scene.actor, workflow_id="wf-1")
    return await MCPExecutor().execute(node, VariableStore(), ctx)


class TestTheAssemblyLayer:
    @pytest.mark.parametrize("mode", ["legacy", "progressive"])
    async def test_the_switched_off_tool_is_not_offered(
        self, factory: async_sessionmaker[AsyncSession], scene: m.Scene, mode: Any
    ) -> None:
        server = await _row(factory, scene)
        ctx = CallContext(
            principal=provisional_principal(scene.actor), binding=None, entry="chat_noagent"
        )
        with _real_server(factory):
            tools, client = await mcp_tools(ctx, [server], mode=mode)
            try:
                if mode == "legacy":
                    assert [getattr(t, "original_name", None) for t in tools] == ["sub"]
                else:
                    (meta,) = tools
                    listed = await meta.run(subcommand="discover", server=server.name)
                    assert "sub" in listed and "add" not in listed
                    called = await meta.run(
                        subcommand="call",
                        server=server.name,
                        tool="add",
                        parameters={"a": 5, "b": 3},
                    )
                    assert called.startswith("Unknown tool: 'add'")
            finally:
                assert client is not None
                await client.disconnect_all()


class TestTheWorkflowStep:
    @pytest.mark.parametrize("mode", ["legacy", "progressive"])
    async def test_a_step_naming_the_switched_off_tool_fails_and_says_why(
        self,
        factory: async_sessionmaker[AsyncSession],
        scene: m.Scene,
        mode: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("CONNECTOR_TOOL_MODE", mode)
        with _real_server(factory):
            off = await _run_step(scene, "add")
            on = await _run_step(scene, "sub")

        assert off.status == NodeStatus.FAILED
        assert "switched off" in (off.error or "")
        assert "'add'" in (off.error or "")
        assert on.status == NodeStatus.COMPLETED
        assert "2" in (on.output or "")


class TestTheStepEditorListing:
    async def test_the_listing_leaves_the_tool_out(
        self, factory: async_sessionmaker[AsyncSession], scene: m.Scene
    ) -> None:
        from fim_one.web.api.workflows import list_step_mcp_tools
        from fim_one.web.services.mcp_tool_listing import listings

        async with factory() as s:
            user = (await s.execute(select(User).where(User.id == scene.actor))).scalar_one()
        with _real_server(factory), patch.object(listings, "get", lambda *a: None):
            async with factory() as db:
                answer = await list_step_mcp_tools(scene.ids["mcp_stdio"], user, db)

        assert [tool["name"] for tool in answer.data["tools"]] == ["sub"]
