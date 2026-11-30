"""What an approval click arriving through a channel can decide.

A channel's callback is signed with a key its managers entered, so the body,
the clicker's id included, is as trustworthy as they are. A click therefore
decides only a request of the channel's own organization, and never by a
platform administrator's right to decide any request."""

from __future__ import annotations

import pytest

from typing import Any

from fim_one.db.models import User
from fim_one.db.models.channel import Channel, ConfirmationRequest
from fim_one.db.models.organization import Organization
from fim_one.web.api.channels import _decide_from_click
from tests.audit.harness import World, backends, world  # noqa: F401
from tests.identity_links import link_external
from tests.test_audit_confirmations import _request


@pytest.fixture(params=backends())
def audit_backend(request: pytest.FixtureRequest) -> str:
    """Also on PostgreSQL when ``FIM_TEST_PG_URL`` is set."""
    return str(request.param)


class _Scene:
    owner: User
    root: User
    acme: Organization
    channel: Channel


async def _scene(world: World) -> _Scene:  # noqa: F811
    scene = _Scene()
    scene.owner = await world.user("owner")
    scene.root = await world.user("root", admin=True)
    manager = await world.user("manager")
    scene.acme = await world.org("Acme", scene.owner, admin=manager)
    scene.channel = Channel(
        id="chan-1", name="approvals", type="feishu", org_id=scene.acme.id,
        config={"app_id": "cli_x", "app_secret": "s", "encrypt_key": "k"}, created_by=manager.id,
    )
    await world.add(scene.channel)
    async with world.factory() as db:
        for user, name in ((scene.owner, "owner"), (scene.root, "root")):
            await link_external(db, user_id=user.id, provider="feishu", subject=f"ou_{name}",
                                alt_subject=f"on_{name}", commit=True)
    return scene


async def _click(world: World, scene: _Scene, confirmation_id: str, *, union_id: str) -> dict[str, Any]:  # noqa: F811
    async with world.factory() as db:
        return await _decide_from_click(
            db, channel=scene.channel, confirmation_id=confirmation_id, decision="approve",
            open_id="ou_of_the_channels_app", union_id=union_id,
        )


async def _status(world: World, confirmation_id: str) -> tuple[str, str | None]:  # noqa: F811
    row = await world.get(ConfirmationRequest, confirmation_id)
    return row.status, row.decided_by_user_id


class TestAClickThroughAChannel:
    async def test_does_not_decide_a_request_of_another_organization(self, world: World) -> None:  # noqa: F811
        scene = await _scene(world)
        other = await world.org("Other", scene.owner)
        await world.add(
            _request(scene.owner.id, org_id=other.id, channel_id="chan-1", mode="channel")
        )

        answer = await _click(world, scene, "cnf-1", union_id="on_owner")

        assert answer == {"toast": {"type": "error", "content": "Confirmation request not found."}}
        assert await _status(world, "cnf-1") == ("pending", None)
        (denied,) = await world.events("confirmation.decision_denied")
        assert denied.org_id == scene.acme.id
        assert denied.detail == "card click; request of another organization; via=channel"

    async def test_does_not_decide_a_personal_request_of_someone_outside(self, world: World) -> None:  # noqa: F811
        scene = await _scene(world)
        stranger = await world.user("stranger")
        async with world.factory() as db:
            await link_external(db, user_id=stranger.id, provider="feishu", subject="ou_stranger",
                                alt_subject="on_stranger", commit=True)
        await world.add(_request(stranger.id, channel_id="chan-1", mode="channel"))

        await _click(world, scene, "cnf-1", union_id="on_stranger")

        assert await _status(world, "cnf-1") == ("pending", None)

    async def test_is_not_a_platform_administrators_override(self, world: World) -> None:  # noqa: F811
        scene = await _scene(world)
        await world.add(
            _request(scene.owner.id, org_id=scene.acme.id, channel_id="chan-1", mode="channel")
        )

        answer = await _click(world, scene, "cnf-1", union_id="on_root")

        assert answer["toast"]["type"] == "error" and "card" not in answer
        assert await _status(world, "cnf-1") == ("pending", None)
        # The same administrator decides it in the portal.
        await world.call(
            "POST", "/api/confirmations/cnf-1/respond", by=scene.root, json={"decision": "approve"}
        )
        assert await _status(world, "cnf-1") == ("approved", scene.root.id)

    async def test_still_decides_for_the_person_the_request_names(self, world: World) -> None:  # noqa: F811
        """One-tap approval: the request's own approver, in its own organization
        or on a personal request of a member."""
        scene = await _scene(world)
        await world.add(
            _request(scene.owner.id, org_id=scene.acme.id, channel_id="chan-1", mode="channel"),
            _request(scene.owner.id, id="cnf-2", channel_id="chan-1", mode="channel"),
        )

        for confirmation_id in ("cnf-1", "cnf-2"):
            answer = await _click(world, scene, confirmation_id, union_id="on_owner")
            assert "card" in answer
            assert await _status(world, confirmation_id) == ("approved", scene.owner.id)
