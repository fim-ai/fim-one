"""The first proof of an address deletes the earlier holder's OAuth tokens
for other people's connectors and MCP servers, as it deletes the stored
credentials next to them."""

from __future__ import annotations

from sqlalchemy import select

from fim_one.db.models import User
from fim_one.db.models.connector import Connector
from fim_one.db.models.oauth_token import OAuthToken
from tests.test_unverified_registration_oauth import (  # noqa: F401
    _ADDRESS,
    _Env,
    env,
)
from tests.test_unverified_registration_oauth import (
    TestFirstProofOfAnAddress as _FirstProof,
)


class TestOAuthTokensAtFirstProof:
    async def test_tokens_for_tools_of_others_are_deleted(self, env: _Env) -> None:
        unproven = await _FirstProof()._unproven_with_every_way_in(env)
        uid = unproven["id"]
        async with env.sessions() as s:
            admin = (await s.scalars(select(User).where(User.email == "admin@example.com"))).one()
            s.add(Connector(id="cn-token-only", user_id=admin.id, name="token only",
                            base_url="https://api.example.com"))
            await s.flush()
            for rtype, rid in (
                ("connector", "cn-theirs"),      # another user's, also has a stored credential
                ("connector", "cn-token-only"),  # another user's, token only
                ("mcp_server", "mcp-org"),       # an organization's
                ("connector", "cn-deleted"),     # the tool is gone
                ("connector", "cn-1"),           # the account's own
                ("mcp_server", "mcp-1"),         # the account's own
            ):
                s.add(OAuthToken(user_id=uid, resource_type=rtype, resource_id=rid,
                                 access_token="earlier-access", refresh_token="earlier-refresh"))
            await s.commit()

        await env.add_code("login")
        r = await env.client.post("/api/auth/login-with-code", json={"email": _ADDRESS, "code": "424242"})
        assert r.status_code == 200

        async with env.sessions() as s:
            left = set(
                (await s.execute(
                    select(OAuthToken.resource_type, OAuthToken.resource_id)
                    .where(OAuthToken.user_id == uid)
                )).all()
            )
        assert left == {("connector", "cn-1"), ("mcp_server", "mcp-1")}

        headers = {"Authorization": f"Bearer {r.json()['access_token']}"}
        notice = (await env.client.get("/api/auth/me", headers=headers)).json()["data"]["security_notice"]
        removed = next(i for i in notice["items"] if i["kind"] == "credentials_removed")
        # Each tool once, whether it had a stored credential, a token or both.
        assert sorted(i["id"] for i in removed["items"]) == [
            "cn-deleted", "cn-theirs", "cn-token-only", "mcp-org"]
        assert removed["count"] == 4
