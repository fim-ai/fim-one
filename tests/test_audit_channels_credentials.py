"""Channels, personal credentials and workflow env vars: recorded, without the secret.

A channel's config holds the app secret or the webhook URL that lets
anyone post to the chat; a personal credential is a token or a password; a
workflow's env vars are stored encrypted. Creating, changing and deleting
any of them was recorded nowhere. Each now leaves one audit event, and no
event holds a value: a config key or a secret says only that it changed.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

from sqlalchemy import select

from fim_one.core.channels.base import ChannelSendResult as SendResult
from fim_one.db.models import ConnectorCredential, MCPServerCredential, ResourceSubscription
from fim_one.db.models.channel import Channel
from fim_one.db.models.connector import Connector
from fim_one.db.models.mcp_server import MCPServer
from fim_one.db.models.oauth_token import OAuthToken
from fim_one.db.models.workflow import Workflow
from tests.audit.harness import World, world  # noqa: F401

WEBHOOK = "https://hooks.slack.com/services/T0AUDIT/B0AUDIT/s3cr3tT0k3nV4lu3XyZ"
WEBHOOK_2 = "https://hooks.slack.com/services/T0AUDIT/B0AUDIT/An0th3rT0k3nV4lu3Abc"
APP_SECRET = "feishu-app-secret-9f8e7d6c5b4a"
ENCRYPT_KEY = "feishu-encrypt-key-1a2b3c4d"


async def _slack_channel(world: World, org_id: str, creator_id: str) -> Channel:
    channel = Channel(
        id="chan-1",
        name="ops",
        type="slack_webhook",
        org_id=org_id,
        config={"webhook_url": WEBHOOK},
        created_by=creator_id,
    )
    await world.add(channel)
    return channel


class TestChannels:
    async def test_creating_one(self, world: World) -> None:
        alice = await world.user("alice")
        acme = await world.org("Acme", alice)

        created = (
            await world.call(
                "POST",
                "/api/channels",
                by=alice,
                json={
                    "name": "ops",
                    "type": "slack_webhook",
                    "org_id": acme.id,
                    "config": {"webhook_url": WEBHOOK},
                },
            )
        ).json()

        row = await world.one(
            "channel.create",
            actor=alice,
            org=acme,
            target=("channel", created["id"]),
            changes={
                "name": {"from": None, "to": "ops"},
                "type": {"from": None, "to": "slack_webhook"},
                "is_active": {"from": None, "to": True},
                "config.webhook_url": {"changed": True},
            },
        )
        assert row.target_label == "ops"
        world.assert_absent(row, WEBHOOK, "s3cr3tT0k3nV4lu3XyZ", "hooks.slack.com")

    async def test_channel_secret_change_audited(self, world: World) -> None:
        alice = await world.user("alice")
        acme = await world.org("Acme", alice)
        await _slack_channel(world, acme.id, alice.id)

        await world.call(
            "PATCH",
            "/api/channels/chan-1",
            by=alice,
            json={"name": "ops-alerts", "is_active": False, "config": {"webhook_url": WEBHOOK_2}},
        )

        row = await world.one(
            "channel.update",
            actor=alice,
            org=acme,
            target=("channel", "chan-1"),
            changes={
                "name": {"from": "ops", "to": "ops-alerts"},
                "is_active": {"from": True, "to": False},
                "config.webhook_url": {"changed": True},
            },
        )
        world.assert_absent(row, WEBHOOK, WEBHOOK_2, "s3cr3tT0k3nV4lu3XyZ", "An0th3rT0k3nV4lu3Abc")

    async def test_a_feishu_app_secret_is_never_in_the_row(self, world: World) -> None:
        alice = await world.user("alice")
        acme = await world.org("Acme", alice)

        created = (
            await world.call(
                "POST",
                "/api/channels",
                by=alice,
                json={
                    "name": "approvals",
                    "type": "feishu",
                    "org_id": acme.id,
                    "config": {
                        "app_id": "cli_a1b2c3",
                        "app_secret": APP_SECRET,
                        "chat_id": "oc_123",
                        "encrypt_key": ENCRYPT_KEY,
                    },
                },
            )
        ).json()

        row = await world.one(
            "channel.create", actor=alice, org=acme, target=("channel", created["id"])
        )
        assert row.changes is not None
        # Every config key says only that it was set: not the chat either.
        assert {k: v for k, v in row.changes.items() if k.startswith("config.")} == {
            "config.app_id": {"changed": True},
            "config.app_secret": {"changed": True},
            "config.chat_id": {"changed": True},
            "config.encrypt_key": {"changed": True},
        }
        world.assert_absent(row, APP_SECRET, ENCRYPT_KEY, "cli_a1b2c3", "oc_123")

    async def test_a_save_that_changes_nothing_still_says_who_saved(self, world: World) -> None:
        alice = await world.user("alice")
        acme = await world.org("Acme", alice)
        await _slack_channel(world, acme.id, alice.id)

        await world.call("PATCH", "/api/channels/chan-1", by=alice, json={"name": "ops"})

        row = await world.one("channel.update", actor=alice, org=acme, target=("channel", "chan-1"))
        assert row.changes is None

    async def test_deleting_one(self, world: World) -> None:
        alice = await world.user("alice")
        acme = await world.org("Acme", alice)
        await _slack_channel(world, acme.id, alice.id)

        await world.call("DELETE", "/api/channels/chan-1", by=alice)

        row = await world.one("channel.delete", actor=alice, org=acme, target=("channel", "chan-1"))
        assert (row.target_label, row.detail) == ("ops", "type=slack_webhook")
        world.assert_absent(row, WEBHOOK)
        assert await world.get(Channel, "chan-1") is None

    async def test_sending_a_test_message(self, world: World) -> None:
        alice = await world.user("alice")
        bob = await world.user("bob")
        acme = await world.org("Acme", alice, member=bob)
        await _slack_channel(world, acme.id, alice.id)

        for outcome in (SendResult(ok=True), SendResult(ok=False, error=f"403 from {WEBHOOK}")):
            with patch(
                "fim_one.core.channels.webhook.SlackWebhookChannel.send_notice",
                AsyncMock(return_value=outcome),
            ):
                await world.call("POST", "/api/channels/chan-1/test", by=bob)

        sent, failed = await world.events("channel.test")
        assert (sent.outcome, failed.outcome) == ("success", "failed")
        for row in (sent, failed):
            assert (row.actor_id, row.org_id, row.target_id) == (bob.id, acme.id, "chan-1")
            assert (row.detail, row.ip_address is not None) == ("type=slack_webhook", True)
            world.assert_absent(row, WEBHOOK, "s3cr3tT0k3nV4lu3XyZ")

    async def test_a_member_who_may_not_manage_channels_records_nothing(
        self, world: World
    ) -> None:
        alice = await world.user("alice")
        bob = await world.user("bob")
        acme = await world.org("Acme", alice, member=bob)
        await _slack_channel(world, acme.id, alice.id)

        await world.call("DELETE", "/api/channels/chan-1", by=bob, expect=403)

        assert await world.events() == []


def _connector(owner_id: str, **fields: Any) -> Connector:
    return Connector(
        id="conn-1",
        user_id=owner_id,
        name="crm",
        base_url="https://crm.example.test",
        auth_type="bearer",
        **fields,
    )


class TestPersonalCredentials:
    async def test_setting_one_for_a_connector(self, world: World) -> None:
        alice = await world.user("alice")
        await world.add(_connector(alice.id))
        token = "crm-personal-token-5a4b3c2d1e"

        for _ in range(2):
            await world.call(
                "PUT", "/api/connectors/conn-1/my-credentials", by=alice, json={"token": token}
            )

        new, replaced = await world.events("connector.credential_set")
        assert (new.detail, replaced.detail) == (
            "auth_type=bearer; new",
            "auth_type=bearer; replaced",
        )
        for row in (new, replaced):
            assert (row.actor_id, row.target_type, row.target_id, row.target_label) == (
                alice.id,
                "connector",
                "conn-1",
                "crm",
            )
            assert row.ip_address is not None
            world.assert_absent(row, token)

    async def test_a_credential_on_an_organizations_connector_belongs_to_it(
        self, world: World
    ) -> None:
        alice = await world.user("alice")
        bob = await world.user("bob")
        acme = await world.org("Acme", alice, member=bob)
        await world.add(
            _connector(alice.id, visibility="org", org_id=acme.id, publish_status="approved")
        )
        await world.add(
            ResourceSubscription(
                user_id=bob.id, resource_type="connector", resource_id="conn-1", org_id=acme.id
            )
        )

        await world.call(
            "PUT", "/api/connectors/conn-1/my-credentials", by=bob, json={"token": "bobs-token"}
        )

        row = await world.one(
            "connector.credential_set", actor=bob, org=acme, target=("connector", "conn-1")
        )
        world.assert_absent(row, "bobs-token")

    async def test_deleting_one_for_a_connector(self, world: World) -> None:
        alice = await world.user("alice")
        await world.add(_connector(alice.id))
        await world.add(
            ConnectorCredential(connector_id="conn-1", user_id=alice.id, credentials_blob="x")
        )

        await world.call("DELETE", "/api/connectors/conn-1/my-credentials", by=alice)
        # Nothing left to delete: nothing more to record.
        await world.call("DELETE", "/api/connectors/conn-1/my-credentials", by=alice)

        await world.one(
            "connector.credential_delete", actor=alice, target=("connector", "conn-1")
        )

    async def test_setting_and_clearing_one_for_an_mcp_server(self, world: World) -> None:
        alice = await world.user("alice")
        await world.add(
            MCPServer(
                id="srv-1",
                user_id=alice.id,
                name="files",
                transport="streamable_http",
                url="https://mcp.example.test/mcp",
            )
        )
        header = "Bearer mcp-personal-0a1b2c3d4e5f"

        await world.call(
            "PUT",
            "/api/mcp-servers/srv-1/my-credentials",
            by=alice,
            json={"headers": {"Authorization": header}},
        )
        await world.call(
            "PUT", "/api/mcp-servers/srv-1/my-credentials", by=alice, json={"headers": {}}
        )

        row = await world.one(
            "mcp_server.credential_set", actor=alice, target=("mcp_server", "srv-1")
        )
        assert (row.target_label, row.detail) == ("files", "headers; new")
        world.assert_absent(row, header, "mcp-personal-0a1b2c3d4e5f", "Authorization")
        await world.one(
            "mcp_server.credential_delete", actor=alice, target=("mcp_server", "srv-1")
        )


class TestRemovingACredentialFromMyCredentials:
    """``DELETE /api/me/credentials/{kind}/{id}``: authorized on the row's owner.

    A credential kept for a resource the user can no longer see is listed on
    "My Credentials" so that it can be removed; the per-resource routes
    answer 404 for such a resource, so this one must not depend on it.
    """

    async def _unreachable(self, world: World) -> tuple[Any, Any, str, str]:
        vera, mallory = await world.user("vera"), await world.user("mallory")
        theirs = await world.org("Theirs", vera)  # mallory is not a member
        await world.add(
            _connector(vera.id, visibility="org", org_id=theirs.id, publish_status="approved"),
            MCPServer(
                id="srv-1", user_id=vera.id, name="Payroll MCP",
                transport="streamable_http", url="https://mcp.example.test/mcp",
                visibility="org", org_id=theirs.id,
            ),
        )
        conn_cred = ConnectorCredential(
            connector_id="conn-1", user_id=mallory.id, credentials_blob="x"
        )
        mcp_cred = MCPServerCredential(
            server_id="srv-1", user_id=mallory.id, headers_blob={"X-Key": "v"}
        )
        await world.add(conn_cred, mcp_cred)
        return vera, mallory, conn_cred.id, mcp_cred.id

    async def test_one_kept_for_an_unreachable_resource_can_be_deleted(
        self, world: World
    ) -> None:
        _vera, mallory, conn_cred, mcp_cred = await self._unreachable(world)
        # The per-resource route does not reach it.
        await world.call(
            "PUT", "/api/mcp-servers/srv-1/my-credentials", by=mallory,
            json={"headers": {}}, expect=404,
        )
        listed = (await world.call("GET", "/api/me/credentials", by=mallory)).json()
        assert [c["available"] for c in listed["connector_credentials"]] == [False]
        assert [c["available"] for c in listed["mcp_credentials"]] == [False]

        r1 = await world.call("DELETE", f"/api/me/credentials/connector/{conn_cred}", by=mallory)
        r2 = await world.call("DELETE", f"/api/me/credentials/mcp/{mcp_cred}", by=mallory)
        for r in (r1, r2):
            assert r.json() == {"deleted": True}
            assert "Payroll" not in r.text and "crm" not in r.text

        listed = (await world.call("GET", "/api/me/credentials", by=mallory)).json()
        assert listed == {"connector_credentials": [], "mcp_credentials": []}
        # Recorded by id; neither the name nor the organization of a
        # resource the user cannot see.
        for action, target in (
            ("connector.credential_delete", ("connector", "conn-1")),
            ("mcp_server.credential_delete", ("mcp_server", "srv-1")),
        ):
            row = await world.one(action, actor=mallory, org=None, target=target)
            assert row.target_label is None

    async def test_one_for_a_visible_resource_is_recorded_with_its_name(
        self, world: World
    ) -> None:
        alice = await world.user("alice")
        await world.add(_connector(alice.id))
        cred = ConnectorCredential(connector_id="conn-1", user_id=alice.id, credentials_blob="x")
        await world.add(cred)

        listed = (await world.call("GET", "/api/me/credentials", by=alice)).json()
        assert [c["available"] for c in listed["connector_credentials"]] == [True]
        await world.call("DELETE", f"/api/me/credentials/connector/{cred.id}", by=alice)

        row = await world.one(
            "connector.credential_delete", actor=alice, target=("connector", "conn-1")
        )
        assert row.target_label == "crm"

    async def test_someone_elses_credential_is_not_found(self, world: World) -> None:
        vera, mallory, conn_cred, mcp_cred = await self._unreachable(world)
        for kind, cred in (("connector", conn_cred), ("mcp", mcp_cred)):
            r = await world.call(
                "DELETE", f"/api/me/credentials/{kind}/{cred}", by=vera, expect=404
            )
            assert r.json()["error_code"] == "credential_not_found"
        await world.call(
            "DELETE", f"/api/me/credentials/skill/{conn_cred}", by=mallory, expect=404
        )
        # Both rows are still there.
        listed = (await world.call("GET", "/api/me/credentials", by=mallory)).json()
        assert len(listed["connector_credentials"]) == len(listed["mcp_credentials"]) == 1
        assert await world.events("connector.credential_delete") == []


class TestRemovingAnOAuthTokenFromMyCredentials:
    """OAuth tokens (``oauth_tokens``) are personal credentials too: listed on
    "My Credentials" and removed by the same route, whether or not the
    resource is still visible."""

    async def _setup(self, world: World) -> tuple[Any, Any, Any]:
        vera, mallory = await world.user("vera"), await world.user("mallory")
        theirs = await world.org("Theirs", vera)  # mallory is not a member
        await world.add(
            _connector(vera.id, visibility="org", org_id=theirs.id, publish_status="approved"),
            MCPServer(
                id="srv-1", user_id=vera.id, name="Payroll MCP",
                transport="streamable_http", url="https://mcp.example.test/mcp",
                visibility="org", org_id=theirs.id,
            ),
        )
        return vera, mallory, theirs

    @staticmethod
    def _token(user_id: str, resource_type: str, resource_id: str) -> OAuthToken:
        return OAuthToken(
            user_id=user_id, resource_type=resource_type, resource_id=resource_id,
            access_token="oauth-access-7f6e5d", refresh_token="oauth-refresh-1a2b3c",
        )

    async def _tokens(self, world: World) -> list[OAuthToken]:
        async with world.factory() as db:
            return list((await db.execute(select(OAuthToken))).scalars().all())

    async def test_a_token_for_an_unreachable_resource_is_listed_unnamed_and_deleted(
        self, world: World
    ) -> None:
        _vera, mallory, _ = await self._setup(world)
        mcp_token = self._token(mallory.id, "mcp_server", "srv-1")
        conn_token = self._token(mallory.id, "connector", "conn-1")
        # A flow that never finished is not a credential: not listed.
        pending = OAuthToken(
            user_id=mallory.id, resource_type="mcp_server", resource_id="srv-other",
            flow_state_hash="h" * 64,
        )
        await world.add(mcp_token, conn_token, pending)

        r = await world.call("GET", "/api/me/credentials", by=mallory)
        listed = r.json()
        assert [(c["id"], c["available"], c["oauth"]) for c in listed["mcp_credentials"]] == [
            (mcp_token.id, False, True)
        ]
        assert [(c["id"], c["available"], c["oauth"]) for c in listed["connector_credentials"]] == [
            (conn_token.id, False, True)
        ]
        assert "Payroll" not in r.text and "crm" not in r.text

        await world.call("DELETE", f"/api/me/credentials/mcp/{mcp_token.id}", by=mallory)
        await world.call("DELETE", f"/api/me/credentials/connector/{conn_token.id}", by=mallory)

        assert [t.id for t in await self._tokens(world)] == [pending.id]
        for row in await world.events("oauth.revoke"):
            assert (row.actor_id, row.org_id, row.target_label) == (mallory.id, None, None)
            world.assert_absent(row, "oauth-access-7f6e5d", "oauth-refresh-1a2b3c")
        assert len(await world.events("oauth.revoke")) == 2

    async def test_deleting_a_saved_credential_also_removes_the_token(
        self, world: World
    ) -> None:
        _vera, mallory, _ = await self._setup(world)
        cred = MCPServerCredential(server_id="srv-1", user_id=mallory.id, headers_blob={"X": "v"})
        token = self._token(mallory.id, "mcp_server", "srv-1")
        await world.add(cred, token)

        listed = (await world.call("GET", "/api/me/credentials", by=mallory)).json()
        # One row per resource.
        assert [(c["id"], c["oauth"]) for c in listed["mcp_credentials"]] == [(cred.id, True)]

        await world.call("DELETE", f"/api/me/credentials/mcp/{cred.id}", by=mallory)

        assert await self._tokens(world) == []
        await world.one("mcp_server.credential_delete", actor=mallory, org=None,
                        target=("mcp_server", "srv-1"))
        await world.one("oauth.revoke", actor=mallory, org=None, target=("mcp_server", "srv-1"))

    async def test_someone_elses_token_is_not_found(self, world: World) -> None:
        vera, mallory, _ = await self._setup(world)
        token = self._token(mallory.id, "mcp_server", "srv-1")
        await world.add(token)

        for by, kind in ((vera, "mcp"), (mallory, "connector")):
            # Another user's token, or the right token under the wrong kind.
            r = await world.call(
                "DELETE", f"/api/me/credentials/{kind}/{token.id}", by=by, expect=404
            )
            assert r.json()["error_code"] == "credential_not_found"
        assert [t.id for t in await self._tokens(world)] == [token.id]
        assert await world.events("oauth.revoke") == []


class TestWorkflowEnvVars:
    async def test_the_names_are_recorded_and_no_value(self, world: World) -> None:
        await world.enable_module("workflows")
        alice = await world.user("alice")
        await world.add(
            Workflow(id="wf-1", user_id=alice.id, name="nightly", blueprint={"nodes": []})
        )
        first, second = "pk_live_0123456789abcdef", "postgres://u:hunter2@db/x"

        await world.call(
            "PUT", "/api/workflows/wf-1/env", by=alice, json={"env_vars": {"STRIPE_KEY": first}}
        )
        await world.call(
            "PUT",
            "/api/workflows/wf-1/env",
            by=alice,
            json={"env_vars": {"STRIPE_KEY": first, "DB_URL": second}},
        )

        created, extended = await world.events("workflow.env_update")
        assert created.changes == {"variables": {"from": [], "to": ["STRIPE_KEY"]}}
        assert extended.changes == {
            "variables": {"from": ["STRIPE_KEY"], "to": ["DB_URL", "STRIPE_KEY"]}
        }
        for row in (created, extended):
            assert (row.actor_id, row.target_type, row.target_id, row.target_label) == (
                alice.id,
                "workflow",
                "wf-1",
                "nightly",
            )
            assert row.ip_address is not None
            world.assert_absent(row, first, second, "hunter2")

    async def test_replacing_a_value_under_the_same_name_is_still_an_event(
        self, world: World
    ) -> None:
        await world.enable_module("workflows")
        alice = await world.user("alice")
        await world.add(
            Workflow(id="wf-1", user_id=alice.id, name="nightly", blueprint={"nodes": []})
        )

        for value in ("first-value", "second-value"):
            await world.call(
                "PUT", "/api/workflows/wf-1/env", by=alice, json={"env_vars": {"TOKEN": value}}
            )

        _, replaced = await world.events("workflow.env_update")
        assert (replaced.changes, replaced.detail) == (None, "1 variable(s) stored")
        world.assert_absent(replaced, "first-value", "second-value")
