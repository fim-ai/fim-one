"""Agent versions, restore, and copying an agent into another organization.

Every save of an agent's settings keeps a version (at most
``MAX_VERSIONS``); a version can be compared with the current settings and
restored, and the restore is itself kept as a version. Secret values in
the model settings are stored masked. ``copy-to-org`` copies an agent of
the caller's and publishes the copy to an organization the caller belongs
to.
"""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import func, select

import fim_one

from fim_one.db.models import Agent, AgentVersion
from fim_one.web.platform import MARKET_ORG_ID
from fim_one.web.services import agent_versions
from tests.audit.harness import World, backends, world  # noqa: F401


@pytest.fixture(params=backends())
def audit_backend(request: pytest.FixtureRequest) -> str:
    return str(request.param)


async def _create(world: World, user: Any, **fields: Any) -> dict[str, Any]:
    body = {"name": "Helper", "instructions": "v1", **fields}
    r = await world.call("POST", "/api/agents", by=user, json=body)
    data: dict[str, Any] = r.json()["data"]
    return data


async def _versions(world: World, user: Any, agent_id: str) -> dict[str, Any]:
    r = await world.call("GET", f"/api/agents/{agent_id}/versions", by=user)
    data: dict[str, Any] = r.json()["data"]
    return data


async def _count(world: World, agent_id: str) -> int:
    async with world.factory() as db:
        n = await db.scalar(
            select(func.count()).select_from(AgentVersion).where(AgentVersion.agent_id == agent_id)
        )
        return int(n or 0)


class TestVersions:
    async def test_three_versions_then_back_to_the_first(self, world: World) -> None:
        alice = await world.user("alice")
        agent = await _create(world, alice, model_config_json={"temperature": 0.2})
        aid = agent["id"]
        await world.call("PUT", f"/api/agents/{aid}", by=alice, json={"instructions": "v2"})
        await world.call(
            "PUT", f"/api/agents/{aid}", by=alice,
            json={"instructions": "v3", "model_config_json": {"temperature": 1.2}},
        )

        listing = await _versions(world, alice, aid)
        numbers = [v["version_number"] for v in listing["items"]]
        assert numbers == [3, 2, 1]
        assert listing["current_version"] == 3
        assert [v["source"] for v in listing["items"]] == ["update", "update", "create"]
        assert listing["items"][0]["changed_fields"] == ["instructions", "model_config_json"]
        first = listing["items"][-1]

        detail = (
            await world.call("GET", f"/api/agents/{aid}/versions/{first['id']}", by=alice)
        ).json()["data"]
        assert detail["snapshot"]["instructions"] == "v1"
        diff = {d["field"]: d for d in detail["diff"]}
        assert set(diff) == {"instructions", "model_config_json"}
        assert diff["instructions"] == {"field": "instructions", "version": "v1", "current": "v3"}

        restored = (
            await world.call(
                "POST", f"/api/agents/{aid}/versions/{first['id']}/restore", by=alice
            )
        ).json()["data"]
        assert restored["instructions"] == "v1"
        assert restored["model_config_json"] == {"temperature": 0.2}
        assert restored["restored_from"] == 1

        listing = await _versions(world, alice, aid)
        newest = listing["items"][0]
        assert newest["version_number"] == 4
        assert newest["source"] == "restore"
        assert newest["restored_from"] == 1
        assert listing["current_version"] == 4

    async def test_a_restore_that_changes_what_the_agent_may_do_is_audited(
        self, world: World
    ) -> None:
        alice = await world.user("alice")
        aid = (await _create(world, alice))["id"]
        await world.call(
            "PUT", f"/api/agents/{aid}", by=alice, json={"require_confirmation_for_all": True}
        )
        first = (await _versions(world, alice, aid))["items"][-1]
        await world.call("POST", f"/api/agents/{aid}/versions/{first['id']}/restore", by=alice)
        assert (await world.get(Agent, aid)).require_confirmation_for_all is False
        rows = await world.events("agent.update")
        assert [r.detail for r in rows if r.target_id == aid] == [None, "restored version 1"]

    async def test_a_save_that_changes_nothing_keeps_no_version(self, world: World) -> None:
        alice = await world.user("alice")
        aid = (await _create(world, alice))["id"]
        await world.call("PUT", f"/api/agents/{aid}", by=alice, json={"instructions": "v1"})
        await world.call("PUT", f"/api/agents/{aid}", by=alice, json={"is_active": False})
        assert await _count(world, aid) == 1

    async def test_a_change_made_without_a_version_is_kept_before_the_next_save(
        self, world: World
    ) -> None:
        alice = await world.user("alice")
        aid = (await _create(world, alice))["id"]
        # As the builder tool does: the row changes, no version is kept.
        async with world.factory() as db:
            row = await db.get(Agent, aid)
            assert row is not None
            row.instructions = "edited by the builder"
            await db.commit()
        assert (await _versions(world, alice, aid))["current_version"] is None

        await world.call("PUT", f"/api/agents/{aid}", by=alice, json={"instructions": "v2"})
        items = (await _versions(world, alice, aid))["items"]
        assert [(v["version_number"], v["source"]) for v in items] == [
            (3, "update"), (2, "baseline"), (1, "create"),
        ]
        async with world.factory() as db:
            baseline = await db.scalar(
                select(AgentVersion).where(
                    AgentVersion.agent_id == aid, AgentVersion.version_number == 2
                )
            )
            assert baseline is not None
            assert baseline.snapshot["instructions"] == "edited by the builder"

    async def test_only_the_newest_versions_are_kept(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(agent_versions, "MAX_VERSIONS", 3)
        alice = await world.user("alice")
        aid = (await _create(world, alice))["id"]
        for n in range(2, 7):
            await world.call("PUT", f"/api/agents/{aid}", by=alice, json={"instructions": f"v{n}"})
        items = (await _versions(world, alice, aid))["items"]
        assert [v["version_number"] for v in items] == [6, 5, 4]

    async def test_secrets_are_masked_and_carried_back_on_restore(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("fim_one.core.security.validate_url", lambda url: url)
        alice = await world.user("alice")
        endpoint = {
            "model_name": "m-1",
            "base_url": "https://llm.example.com/v1",
            "api_key": "sk-alice-secret-0123456789",
        }
        aid = (await _create(world, alice, model_config_json=endpoint))["id"]
        await world.call("PUT", f"/api/agents/{aid}", by=alice, json={"instructions": "v2"})

        async with world.factory() as db:
            rows = (
                await db.scalars(select(AgentVersion).where(AgentVersion.agent_id == aid))
            ).all()
            for row in rows:
                assert row.snapshot["model_config_json"]["api_key"] == "****"
                World.assert_absent(row, "sk-alice-secret-0123456789")

        first = (await _versions(world, alice, aid))["items"][-1]
        restored = (
            await world.call("POST", f"/api/agents/{aid}/versions/{first['id']}/restore", by=alice)
        ).json()["data"]
        assert restored["model_config_json"]["api_key"] == "sk-alice-secret-0123456789"

    def test_more_secret_shapes_are_masked(self) -> None:
        cfg = {
            "api_key": "sk-1",
            "extra_headers": {"Authorization": "Bearer sk-4"},
            "headers": [{"name": "Authorization", "value": "Bearer sk-6"}, {"name": "X-Trace", "value": "on"}],
            "auth": "sk-7",
            "pwd": "sk-11",
            "base_url": "https://user:sk-8@llm.example.com/v1?key=sk-9&region=eu",
            "fast": {"api_key": "sk-10"},
            "temperature": 0.2,
        }
        masked = agent_versions.mask_config(cfg)
        text = json.dumps(masked)
        for n in (1, 4, 6, 7, 8, 9, 10, 11):
            assert f"sk-{n}\"" not in text and f"sk-{n}@" not in text and f"sk-{n}&" not in text
        assert masked["headers"][1] == {"name": "X-Trace", "value": "on"}
        assert masked["base_url"] == "https://****@llm.example.com/v1?key=****&region=eu"
        assert masked["temperature"] == 0.2

        agent = Agent(name="x", model_config_json=cfg)
        assert agent_versions.restore_values({"model_config_json": masked}, agent)[
            "model_config_json"
        ] == cfg

    def test_a_nested_secret_is_not_carried_to_another_endpoint(self) -> None:
        stored = agent_versions.mask_config(
            {"fast": {"base_url": "https://old.example.com/v1", "api_key": "sk-old"}}
        )
        agent = Agent(
            name="x", model_config_json={"fast": {"base_url": "https://new.example.com/v1", "api_key": "sk-new"}}
        )
        values = agent_versions.restore_values({"model_config_json": stored}, agent)
        assert values["model_config_json"] == {"fast": {"base_url": "https://old.example.com/v1"}}

    async def test_a_secret_is_not_carried_to_another_endpoint(self) -> None:
        stored = {"base_url": "https://old.example.com/v1", "api_key": "****", "model_name": "m"}
        agent = Agent(
            name="x",
            model_config_json={"base_url": "https://new.example.com/v1", "api_key": "sk-new"},
        )
        values = agent_versions.restore_values({"model_config_json": stored}, agent)
        assert "api_key" not in values["model_config_json"]

    async def test_restore_checks_bindings_as_a_save_does(self, world: World) -> None:
        alice = await world.user("alice")
        aid = (await _create(world, alice))["id"]
        async with world.factory() as db:
            await db.execute(
                sa.update(AgentVersion)
                .where(AgentVersion.agent_id == aid)
                .values(snapshot={"name": "Helper", "kb_ids": ["kb-not-there"]})
            )
            await db.commit()
        first = (await _versions(world, alice, aid))["items"][-1]
        await world.call(
            "POST", f"/api/agents/{aid}/versions/{first['id']}/restore", by=alice,
            expect=(400, 403, 404),
        )
        assert (await world.get(Agent, aid)).kb_ids in (None, [])

    async def test_only_the_owner_sees_and_restores_versions(self, world: World) -> None:
        alice = await world.user("alice")
        bob = await world.user("bob")
        aid = (await _create(world, alice))["id"]
        vid = (await _versions(world, alice, aid))["items"][0]["id"]
        await world.call("GET", f"/api/agents/{aid}/versions", by=bob, expect=404)
        await world.call("GET", f"/api/agents/{aid}/versions/{vid}", by=bob, expect=404)
        await world.call(
            "POST", f"/api/agents/{aid}/versions/{vid}/restore", by=bob, expect=404
        )

    async def test_versions_go_with_the_account(self, world: World) -> None:
        from fim_one.web.services.user_deletion import purge_user_data

        alice = await world.user("alice")
        aid = (await _create(world, alice))["id"]
        await world.call("PUT", f"/api/agents/{aid}", by=alice, json={"instructions": "v2"})
        async with world.factory() as db:
            await purge_user_data(db, alice.id)
            await db.commit()
        assert await _count(world, aid) == 0


class TestModelParameters:
    async def test_parameters_are_saved_within_bounds(self, world: World) -> None:
        alice = await world.user("alice")
        cfg = {
            "temperature": 0.3,
            "top_p": 0.9,
            "max_output_tokens": 4096,
            "max_iterations": 12,
            "reasoning_effort": "low",
        }
        agent = await _create(
            world, alice, model_config_json=cfg, grounding_config={"top_k": 8}
        )
        assert agent["model_config_json"] == cfg
        assert agent["grounding_config"] == {"top_k": 8}

    @pytest.mark.parametrize(
        ("cfg", "grounding"),
        [
            ({"top_p": 0}, None),
            ({"top_p": 1.5}, None),
            ({"temperature": 3}, None),
            ({"max_iterations": 21}, None),
            ({"max_output_tokens": 0}, None),
            ({"reasoning_effort": "max"}, None),
            (None, {"top_k": 0}),
            (None, {"top_k": 51}),
        ],
    )
    async def test_a_parameter_out_of_bounds_is_refused(
        self, world: World, cfg: Any, grounding: Any
    ) -> None:
        alice = await world.user("alice")
        body: dict[str, Any] = {"name": "x"}
        if cfg is not None:
            body["model_config_json"] = cfg
        if grounding is not None:
            body["grounding_config"] = grounding
        r = await world.call("POST", "/api/agents", by=alice, json=body, expect=400)
        assert r.json()["error_code"] == "agent_config_error"

    async def test_a_stored_value_out_of_bounds_does_not_block_other_edits(
        self, world: World
    ) -> None:
        alice = await world.user("alice")
        await world.add(
            Agent(id="old", user_id=alice.id, name="old", model_config_json={"temperature": 5})
        )
        await world.call(
            "PUT", "/api/agents/old", by=alice,
            json={"instructions": "x", "model_config_json": {"temperature": 5}},
        )
        r = await world.call(
            "PUT", "/api/agents/old", by=alice,
            json={"model_config_json": {"temperature": 5, "top_p": 2}}, expect=400,
        )
        assert r.json()["error_code"] == "agent_config_error"


class TestCopyToOrg:
    async def test_a_copy_is_published_to_the_other_organization(self, world: World) -> None:
        alice = await world.user("alice")
        first = await world.org("first", alice)
        second = await world.org("second", alice)
        aid = (
            await _create(
                world, alice, confirmation_mode="inline_only", suggest_followups=True,
                model_config_json={"temperature": 0.4},
            )
        )["id"]
        await world.call(
            "POST", f"/api/agents/{aid}/publish", by=alice,
            json={"scope": "org", "org_id": first.id},
        )

        copied = (
            await world.call(
                "POST", f"/api/agents/{aid}/copy-to-org", by=alice,
                json={"org_id": second.id, "name": "Helper (second)"},
            )
        ).json()["data"]
        assert copied["id"] != aid
        assert copied["name"] == "Helper (second)"
        assert copied["org_id"] == second.id
        assert copied["visibility"] == "org"
        assert copied["forked_from"] == aid
        assert copied["confirmation_mode"] == "inline_only"
        assert copied["suggest_followups"] is True
        assert copied["model_config_json"] == {"temperature": 0.4}

        original = await world.get(Agent, aid)
        assert original.org_id == first.id
        assert await _count(world, copied["id"]) == 1
        reviews = await world.reviews()
        assert any(
            r.resource_id == copied["id"] and r.action == "submitted" for r in reviews
        )

    async def test_the_target_must_be_an_organization_of_the_caller(
        self, world: World
    ) -> None:
        alice = await world.user("alice")
        carol = await world.user("carol")
        theirs = await world.org("theirs", carol)
        aid = (await _create(world, alice))["id"]
        await world.call(
            "POST", f"/api/agents/{aid}/copy-to-org", by=alice,
            json={"org_id": theirs.id}, expect=403,
        )
        r = await world.call(
            "POST", f"/api/agents/{aid}/copy-to-org", by=alice,
            json={"org_id": MARKET_ORG_ID}, expect=400,
        )
        assert r.json()["error_code"] == "copy_target_is_market"

    async def test_only_the_owner_copies(self, world: World) -> None:
        alice = await world.user("alice")
        bob = await world.user("bob")
        org = await world.org("acme", alice, member=bob)
        aid = (await _create(world, alice))["id"]
        await world.call(
            "POST", f"/api/agents/{aid}/copy-to-org", by=bob,
            json={"org_id": org.id}, expect=404,
        )

    async def test_the_organization_it_is_in_is_refused(self, world: World) -> None:
        alice = await world.user("alice")
        org = await world.org("acme", alice)
        aid = (await _create(world, alice))["id"]
        await world.call(
            "POST", f"/api/agents/{aid}/publish", by=alice,
            json={"scope": "org", "org_id": org.id},
        )
        r = await world.call(
            "POST", f"/api/agents/{aid}/copy-to-org", by=alice,
            json={"org_id": org.id}, expect=400,
        )
        assert r.json()["error_code"] == "copy_target_same_org"

    async def test_publishing_and_copying_need_the_publish_permission(
        self, world: World
    ) -> None:
        from fim_one.core import org_permissions as perms
        from fim_one.db.models import OrgMembership
        from fim_one.db.models.organization import OrgRole

        alice = await world.user("alice")
        dora = await world.user("dora")
        acme = await world.org("acme", alice)
        role = OrgRole(id=str(uuid.uuid4()), org_id=acme.id, name="Viewer",
                       permissions=[perms.MEMBERS_MANAGE])
        await world.add(role)
        await world.add(OrgMembership(org_id=acme.id, user_id=dora.id, role="member", role_id=role.id))
        aid = (await _create(world, dora))["id"]
        await world.call(
            "POST", f"/api/agents/{aid}/publish", by=dora,
            json={"scope": "org", "org_id": acme.id}, expect=403,
        )
        await world.call(
            "POST", f"/api/agents/{aid}/copy-to-org", by=dora,
            json={"org_id": acme.id}, expect=403,
        )

    async def test_a_copy_takes_the_department_scope_and_drops_foreign_channels(
        self, world: World
    ) -> None:
        from fim_one.db.models.channel import Channel
        from fim_one.db.models.organization import OrgUnitGrant

        alice = await world.user("alice")
        first = await world.org("first", alice)
        second = await world.org("second", alice)
        channel = Channel(id=str(uuid.uuid4()), org_id=first.id, name="ops", type="feishu",
                          config={}, created_by=alice.id)
        await world.add(channel)
        unit_id = (
            await world.call("POST", f"/api/orgs/{second.id}/units", by=alice, json={"name": "Eng"})
        ).json()["data"]["id"]
        await world.add(
            Agent(
                id="src", user_id=alice.id, name="src", visibility="org", org_id=first.id,
                approval_channel_id=channel.id,
                model_config_json={"notifications": {"on_complete": {
                    "enabled": True, "channel_id": channel.id}}},
            )
        )
        copied = (
            await world.call(
                "POST", "/api/agents/src/copy-to-org", by=alice,
                json={"org_id": second.id, "unit_ids": [unit_id]},
            )
        ).json()["data"]
        assert copied["approval_channel_id"] is None
        assert copied["model_config_json"]["notifications"]["on_complete"] == {
            "enabled": False, "channel_id": None,
        }
        async with world.factory() as db:
            grants = (
                await db.scalars(select(OrgUnitGrant).where(OrgUnitGrant.subject_id == copied["id"]))
            ).all()
            assert [(g.org_id, g.unit_id) for g in grants] == [(second.id, unit_id)]
        source = await world.get(Agent, "src")
        assert source.approval_channel_id == channel.id

    async def test_a_fork_keeps_the_approval_settings(self, world: World) -> None:
        alice = await world.user("alice")
        aid = (
            await _create(
                world, alice, confirmation_mode="inline_only",
                require_confirmation_for_all=True, suggest_followups=True,
            )
        )["id"]
        forked = (await world.call("POST", f"/api/agents/{aid}/fork", by=alice)).json()["data"]
        assert forked["confirmation_mode"] == "inline_only"
        assert forked["require_confirmation_for_all"] is True
        assert forked["suggest_followups"] is True
        assert await _count(world, forked["id"]) == 1


# ---------------------------------------------------------------------------
# The migration
# ---------------------------------------------------------------------------

_PG = os.environ.get("FIM_TEST_PG_URL")


@pytest.fixture(params=backends())
def database_url(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Any:
    from sqlalchemy import make_url, text

    if request.param == "sqlite":
        url = f"sqlite:///{tmp_path / 'fim.db'}"
        monkeypatch.setenv("DATABASE_URL", url)
        yield url
        return
    assert _PG is not None
    base = make_url(_PG).set(drivername="postgresql+psycopg2")
    schema = f"m8_{uuid.uuid4().hex[:12]}"
    admin = sa.create_engine(base)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    rendered = base.update_query_dict({"options": f"-csearch_path={schema}"}).render_as_string(
        hide_password=False
    )
    monkeypatch.setenv("DATABASE_URL", rendered)
    try:
        yield rendered
    finally:
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def _alembic(direction: str, revision: str) -> None:
    from alembic import command
    from alembic.config import Config

    config = Config()
    config.set_main_option("script_location", str(Path(fim_one.__file__).parent / "migrations"))
    getattr(command, direction)(config, revision)


def _has_table(url: str) -> bool:
    engine = sa.create_engine(url)
    try:
        return "agent_versions" in sa.inspect(engine).get_table_names()
    finally:
        engine.dispose()


def test_the_migration_runs_up_again_down_and_up(database_url: str) -> None:
    _alembic("upgrade", "head")
    assert _has_table(database_url)
    _alembic("upgrade", "head")
    _alembic("downgrade", "t04m7a1b2c3d")
    assert not _has_table(database_url)
    _alembic("upgrade", "head")
    assert _has_table(database_url)


def test_the_migration_is_on_the_single_line() -> None:
    from alembic.script import ScriptDirectory

    script = ScriptDirectory(str(Path(fim_one.__file__).parent / "migrations"))
    (head,) = script.get_heads()
    revision = script.get_revision("t04m8a1b2c3d")
    assert revision is not None and revision.down_revision == "t04m7a1b2c3d"
    assert "t04m8a1b2c3d" in {r.revision for r in script.iterate_revisions(head, "base")}


def test_the_model_and_the_migration_agree() -> None:
    from fim_one.db.base import Base

    table = Base.metadata.tables["agent_versions"]
    assert {fk.target_fullname: fk.ondelete for fk in table.foreign_keys} == {
        "agents.id": "CASCADE"
    }


class TestBundleCarriesParameters:
    async def test_the_model_parameters_travel_and_the_model_does_not(
        self, world: World
    ) -> None:
        alice = await world.user("alice")
        bob = await world.user("bob")
        cfg = {
            "model_config_id": "alices-model",
            "temperature": 0.3,
            "top_p": 0.8,
            "max_output_tokens": 2000,
            "max_iterations": 9,
            "reasoning_effort": "high",
            "skill_tool_mode": "inline",
        }
        aid = (await _create(world, alice, model_config_json={**cfg, "model_config_id": None}))[
            "id"
        ]
        async with world.factory() as db:
            row = await db.get(Agent, aid)
            assert row is not None
            row.model_config_json = cfg
            await db.commit()
        exported = (
            await world.call("GET", f"/api/agents/{aid}/export-bundle", by=alice)
        ).json()
        carried = {k: v for k, v in cfg.items() if k != "model_config_id"}
        assert exported["agent"]["model_config_json"] == carried

        exported["agent"]["model_config_json"]["top_p"] = 7  # out of bounds: dropped
        result = (
            await world.call("POST", "/api/asset-bundles/import", by=bob, json=exported)
        ).json()["data"]
        imported = await world.get(Agent, result["agent_id"])
        assert imported.model_config_json == {k: v for k, v in carried.items() if k != "top_p"}
