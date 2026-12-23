"""The MCP hub: every server's owner, reach, state and call numbers, and who reads which.

Driven through both endpoints on SQLite and (with ``FIM_TEST_PG_URL``)
PostgreSQL.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from fim_one.core.mcp.adapter import CANCELLED_MESSAGE
from fim_one.db.models import User
from fim_one.db.models.connector_call_log import ConnectorCallLog
from fim_one.db.models.mcp_server import MCPServer
from fim_one.db.models.organization import Organization
from tests.audit.harness import World, backends, world  # noqa: F401

pytestmark = pytest.mark.timeout(120)

SECRET = "token-in-an-error-text"


@pytest.fixture(params=backends())
def audit_backend(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@dataclass
class Scene:
    root: User
    olive: User
    ada: User
    gus: User
    mel: User
    acme: Organization
    globex: Organization
    search: MCPServer  # Olive's, published to Acme, called from both organizations
    files: MCPServer  # the administrator's stdio server
    stray: MCPServer  # a stdio server whose owner is not an administrator
    quiet: MCPServer  # Gus's, published to Globex, never called
    off: MCPServer  # switched off


def _call(
    server: MCPServer,
    *,
    org: str | None,
    ok: bool = True,
    error: str = SECRET,
    ms: int = 100,
    at: datetime | None = None,
) -> ConnectorCallLog:
    extra: dict[str, Any] = {"created_at": at} if at is not None else {}
    return ConnectorCallLog(
        id=str(uuid.uuid4()),
        mcp_server_id=server.id,
        resource_kind="mcp",
        connector_name=server.name,
        action_name="lookup",
        request_method="POST",
        request_url="mcp://lookup",
        success=ok,
        error_message=None if ok else error,
        response_time_ms=ms,
        user_id="somebody",
        org_id=org,
        **extra,
    )


@pytest.fixture()
async def scene(world: World, monkeypatch: pytest.MonkeyPatch) -> Scene:  # noqa: F811
    monkeypatch.setenv("ALLOW_STDIO_MCP", "true")
    root = await world.user("root", admin=True)
    olive = await world.user("olive")
    ada = await world.user("ada")
    gus = await world.user("gus")
    mel = await world.user("mel")
    acme = await world.org("Acme", olive, admin=ada, member=mel)
    globex = await world.org("Globex", gus)

    def server(name: str, owner: User, **fields: Any) -> MCPServer:
        return MCPServer(
            id=str(uuid.uuid4()),
            name=name,
            user_id=owner.id,
            **{"transport": "sse", "url": "https://mcp.example.test/sse", **fields},
        )

    search = server("Search", olive, visibility="org", org_id=acme.id, tool_count=4)
    files = server("Files", root, transport="stdio", command="npx", url=None)
    stray = server("Stray", mel, transport="stdio", command="npx", url=None)
    quiet = server("Quiet", gus, visibility="org", org_id=globex.id)
    off = server("Off", olive, is_active=False)
    await world.add(search, files, stray, quiet, off)

    now = datetime.now(UTC)
    await world.add(
        # Search: three calls in the period through Acme (one failed), one
        # through Globex, and the latest of all (Globex's) failed.
        _call(search, org=acme.id, ms=100, at=now - timedelta(hours=5)),
        _call(search, org=acme.id, ms=300, at=now - timedelta(hours=4)),
        _call(search, org=acme.id, ok=False, ms=200, at=now - timedelta(hours=3)),
        _call(search, org=acme.id, at=now - timedelta(hours=2)),
        _call(search, org=globex.id, ok=False, ms=900, at=now - timedelta(hours=1)),
        _call(search, org=acme.id, at=now - timedelta(days=60)),
        _call(files, org=None, at=now - timedelta(hours=1)),
        _call(off, org=None, at=now - timedelta(days=45)),
    )
    return Scene(
        root=root,
        olive=olive,
        ada=ada,
        gus=gus,
        mel=mel,
        acme=acme,
        globex=globex,
        search=search,
        files=files,
        stray=stray,
        quiet=quiet,
        off=off,
    )


async def _servers(world: World, path: str, by: User, **params: Any) -> dict[str, dict[str, Any]]:  # noqa: F811
    body = (await world.call("GET", path, by=by, params=params)).json()
    assert body["total"] == len(body["items"])
    return {item["name"]: item for item in body["items"]}


class TestPlatformAdministrator:
    async def test_every_server_with_owner_reach_and_tools(
        self, world: World, scene: Scene  # noqa: F811
    ) -> None:
        servers = await _servers(world, "/api/admin/mcp-hub", scene.root)

        assert set(servers) == {"Search", "Files", "Stray", "Quiet", "Off"}
        search = servers["Search"]
        assert (search["owner_name"], search["org_name"], search["visibility"]) == (
            "olive",
            "Acme",
            "org",
        )
        assert (search["transport"], search["tool_count"]) == ("sse", 4)
        assert (servers["Files"]["visibility"], servers["Files"]["org_id"]) == ("personal", None)

    async def test_calls_failure_rate_duration_and_the_latest_call(
        self, world: World, scene: Scene  # noqa: F811
    ) -> None:
        servers = await _servers(world, "/api/admin/mcp-hub", scene.root)

        search = servers["Search"]
        assert (search["calls"], search["failures"], search["failure_rate"]) == (5, 2, 40.0)
        assert search["avg_response_time_ms"] == 320.0
        assert search["last_call_ok"] is False and search["last_call_at"]
        assert search["last_error"] == SECRET

        # The period decides the counts; the latest call is the latest ever.
        assert (await _servers(world, "/api/admin/mcp-hub", scene.root, period="90d"))["Search"][
            "calls"
        ] == 6
        off = servers["Off"]
        assert (off["calls"], off["failure_rate"], off["last_call_ok"]) == (0, None, True)

    async def test_an_error_the_server_answered_with_is_not_a_failing_server(
        self, world: World, scene: Scene  # noqa: F811
    ) -> None:
        await world.add(
            _call(
                scene.files,
                org=None,
                ok=False,
                error="[MCP Error] a must be an integer",
                at=datetime.now(UTC) + timedelta(seconds=5),
            )
        )

        files = (await _servers(world, "/api/admin/mcp-hub", scene.root))["Files"]
        assert (files["health"], files["last_call_ok"]) == ("healthy", False)

    async def test_a_call_its_caller_stopped_is_neither_a_failure_nor_the_latest(
        self, world: World, scene: Scene  # noqa: F811
    ) -> None:
        await world.add(
            _call(
                scene.files,
                org=None,
                ok=False,
                error=CANCELLED_MESSAGE,
                at=datetime.now(UTC) + timedelta(seconds=5),
            )
        )

        files = (await _servers(world, "/api/admin/mcp-hub", scene.root))["Files"]
        assert (files["calls"], files["failures"]) == (2, 0)
        assert (files["health"], files["last_call_ok"], files["last_error"]) == (
            "healthy",
            True,
            None,
        )

    async def test_the_state_of_each_server(self, world: World, scene: Scene) -> None:  # noqa: F811
        servers = await _servers(world, "/api/admin/mcp-hub", scene.root)

        assert {name: s["health"] for name, s in servers.items()} == {
            "Search": "failing",  # its latest call failed
            "Files": "healthy",
            "Stray": "blocked",  # stdio, and its owner is not an administrator
            "Quiet": "unknown",  # never called
            "Off": "disabled",
        }
        assert servers["Stray"]["health_code"] == "stdio_mcp_owner_not_admin"
        assert servers["Files"]["health_code"] is None

    async def test_stdio_switched_off_blocks_every_stdio_server(
        self, world: World, scene: Scene, monkeypatch: pytest.MonkeyPatch  # noqa: F811
    ) -> None:
        monkeypatch.delenv("ALLOW_STDIO_MCP")
        servers = await _servers(world, "/api/admin/mcp-hub", scene.root)
        for name in ("Files", "Stray"):
            assert (servers[name]["health"], servers[name]["health_code"]) == (
                "blocked",
                "stdio_mcp_disabled",
            )

    async def test_most_called_first_and_search(self, world: World, scene: Scene) -> None:  # noqa: F811
        body = (await world.call("GET", "/api/admin/mcp-hub", by=scene.root)).json()
        assert [i["name"] for i in body["items"]][:2] == ["Search", "Files"]
        assert set(await _servers(world, "/api/admin/mcp-hub", scene.root, q="qui")) == {"Quiet"}

    async def test_paging(self, world: World, scene: Scene) -> None:  # noqa: F811
        body = (
            await world.call("GET", "/api/admin/mcp-hub", by=scene.root, params={"size": 2})
        ).json()
        assert (body["total"], body["pages"], len(body["items"])) == (5, 3, 2)

    async def test_anybody_else_is_refused(self, world: World, scene: Scene) -> None:  # noqa: F811
        for user in (scene.olive, scene.ada):
            await world.call("GET", "/api/admin/mcp-hub", by=user, expect=403)
        await world.call("GET", "/api/admin/mcp-hub", expect=401)


class TestOrganizationAdministrator:
    async def test_only_the_organizations_servers_and_calls(
        self, world: World, scene: Scene  # noqa: F811
    ) -> None:
        servers = await _servers(world, f"/api/orgs/{scene.acme.id}/mcp-hub", scene.ada)

        assert set(servers) == {"Search"}
        search = servers["Search"]
        # Globex's failed call is neither counted nor the latest one.
        assert (search["calls"], search["failures"], search["failure_rate"]) == (4, 1, 25.0)
        assert (search["health"], search["last_call_ok"]) == ("healthy", True)

    async def test_no_error_text(self, world: World, scene: Scene) -> None:  # noqa: F811
        response = await world.call(
            "GET", f"/api/orgs/{scene.globex.id}/mcp-hub", by=scene.gus
        )
        assert SECRET not in response.text
        assert {i["name"] for i in response.json()["items"]} == {"Quiet"}

        # Even when the failed call is the organization's own.
        await world.add(_call(scene.search, org=scene.acme.id, ok=False))
        acme = await world.call("GET", f"/api/orgs/{scene.acme.id}/mcp-hub", by=scene.ada)
        assert SECRET not in acme.text
        assert acme.json()["items"][0]["health"] == "failing"

    async def test_a_member_an_outsider_and_a_platform_administrator_are_refused(
        self, world: World, scene: Scene  # noqa: F811
    ) -> None:
        path = f"/api/orgs/{scene.acme.id}/mcp-hub"
        for user in (scene.mel, scene.gus, scene.root):
            await world.call("GET", path, by=user, expect=403)
        await world.call("GET", path, expect=401)
