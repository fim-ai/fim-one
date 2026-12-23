"""The notice written at the first proof of an address names a subscribed
resource only while the subscription still grants something."""

from __future__ import annotations

import json

from sqlalchemy import select

from fim_one.db.models import Agent, User
from fim_one.db.models.organization import Organization
from fim_one.db.models.resource_subscription import ResourceSubscription
from tests.test_unverified_registration_oauth import (  # noqa: F401
    _ADDRESS,
    _Env,
    env,
)
from tests.test_unverified_registration_oauth import (
    TestFirstProofOfAnAddress as _FirstProof,
)

_NAME = "Quarterly forecast desk"


class TestSubscriptionNamesAtFirstProof:
    async def test_a_row_that_grants_nothing_is_not_named(self, env: _Env) -> None:
        unproven = await _FirstProof()._unproven_with_every_way_in(env)
        uid = unproven["id"]
        async with env.sessions() as s:
            admin = (await s.scalars(select(User).where(User.email == "admin@example.com"))).one()
            # An organization the account is not in, and an agent shared there.
            s.add(Organization(id="org-elsewhere", name="Elsewhere", slug="elsewhere", owner_id=admin.id))
            await s.flush()
            s.add(Agent(id="ag-elsewhere", user_id=admin.id, name=_NAME, visibility="org",
                        org_id="org-elsewhere", publish_status="approved", is_active=True))
            s.add(ResourceSubscription(user_id=uid, resource_type="agent", resource_id="ag-elsewhere",
                                       org_id="org-elsewhere"))
            await s.commit()

        await env.add_code("login")
        r = await env.client.post("/api/auth/login-with-code", json={"email": _ADDRESS, "code": "424242"})
        assert r.status_code == 200

        async with env.sessions() as s:
            stored = (await s.scalars(select(User).where(User.id == uid))).one().security_notice
        text = json.dumps(stored, ensure_ascii=False)
        assert "ag-elsewhere" in text
        assert _NAME not in text
        headers = {"Authorization": f"Bearer {r.json()['access_token']}"}
        shown = (await env.client.get("/api/auth/me", headers=headers)).json()["data"]["security_notice"]
        assert _NAME not in json.dumps(shown, ensure_ascii=False)
        # Listed by its id, and not offered back.
        listed = next(i for i in shown["items"] if i["kind"] == "subscriptions")
        assert "ag-elsewhere" in {i["id"] for i in listed["items"]}
        assert "agent:ag-elsewhere" not in shown["restorable_subscriptions"]
        assert "agent:ag-elsewhere" not in (stored["saved"].get("subscriptions") or {})
        restored = await env.client.post(
            "/api/auth/me/security-notice/restore", headers=headers,
            json={"item": "subscription", "resource_type": "agent", "resource_id": "ag-elsewhere"},
        )
        assert restored.status_code == 404
