"""Publish review through an outside approval system.

An organization's reviewer names a webhook; a member's publish that needs
review is POSTed there, signed, once committed; the outside system answers
on the callback, signed with the same secret, and the decision is applied
to the resource still pending. The outbound request goes through the
alert webhooks' client, replaced here by a transport that records it.
"""

from __future__ import annotations

import json
import time
from typing import Any

import httpx
import pytest
from sqlalchemy import select, update

from fim_one.db import create_session
from fim_one.db.models import Agent, User
from fim_one.db.models.organization import Organization, OrgMembership
from fim_one.db.models.review_log import ReviewLog
from fim_one.web import alerts, review_webhook
from fim_one.web.alerts import sign

from .test_chat_turns import usage  # noqa: F401
from .usage.harness import Usage

pytestmark = pytest.mark.timeout(120)

HOOK = "https://reviews.example.test/hook"


@pytest.fixture
def outbox(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """What the platform sends out, answered 200; host names resolve to a public address."""
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"ok": True})

    async def resolve(host: str) -> str:
        if host.endswith(".internal"):
            raise ValueError("internal")
        return "93.184.216.34"

    monkeypatch.setattr(alerts, "resolve_host", resolve)
    monkeypatch.setattr(
        alerts, "client_factory", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    monkeypatch.setenv("API_BASE_URL", "https://fim.example.test")
    return sent


async def _setup(usage: Usage) -> tuple[User, User, Organization, Agent]:  # noqa: F811
    alice = await usage.user("alice")
    bob = await usage.user("bob")
    org = await usage.org("acme", alice, bob)
    async with create_session() as db:
        await db.execute(
            update(Organization).where(Organization.id == org.id).values(review_agents=True)
        )
        await db.execute(
            update(OrgMembership)
            .where(OrgMembership.org_id == org.id, OrgMembership.user_id == alice.id)
            .values(role="owner")
        )
        await db.commit()
    agent = Agent(
        user_id=bob.id,
        name="Bob's helper",
        instructions="x",
        status="draft",
        is_active=True,
        visibility="personal",
    )
    await usage.add(agent)
    return alice, bob, org, agent


async def _status(agent_id: str) -> str | None:
    async with create_session() as db:
        return (
            await db.execute(select(Agent.publish_status).where(Agent.id == agent_id))
        ).scalar_one()


def _signed(secret: str, body: dict[str, Any], *, at: int | None = None) -> dict[str, Any]:
    raw = json.dumps(body).encode()
    ts = str(at if at is not None else int(time.time()))
    return {
        "content": raw,
        "headers": {
            "Content-Type": "application/json",
            "X-FIM-Timestamp": ts,
            "X-FIM-Signature": sign(secret, ts, raw),
        },
    }


async def test_a_publish_is_sent_out_and_the_decision_comes_back(
    usage: Usage, outbox: list[httpx.Request]  # noqa: F811
) -> None:
    alice, bob, org, agent = await _setup(usage)
    saved = (
        await usage.call(
            "PUT", f"/api/orgs/{org.id}/reviews/webhook", by=alice, json={"url": HOOK}
        )
    ).json()["data"]
    secret = saved["secret"]
    assert secret.startswith("whsec_")
    assert saved["callback_url"] == f"https://fim.example.test/api/review-callbacks/{org.id}"
    # Never shown again, and the address never.
    view = (await usage.call("GET", f"/api/orgs/{org.id}/reviews/webhook", by=alice)).json()
    assert view["data"] == {
        "configured": True,
        "has_secret": True,
        "callback_url": saved["callback_url"],
    }

    await usage.call(
        "POST", f"/api/agents/{agent.id}/publish", by=bob,
        json={"scope": "org", "org_id": org.id},
    )
    assert await _status(agent.id) == "pending_review"
    await usage.settle()
    assert len(outbox) == 1
    sent = outbox[0]
    assert str(sent.url) == HOOK
    body = sent.content
    assert sent.headers["X-FIM-Signature"] == sign(secret, sent.headers["X-FIM-Timestamp"], body)
    payload = json.loads(body)
    assert payload["event"] == "publish_review.requested"
    assert (payload["resource_type"], payload["resource_id"]) == ("agent", agent.id)
    assert payload["owner_id"] == bob.id
    assert payload["callback_url"] == saved["callback_url"]

    decision = {
        "resource_type": "agent",
        "resource_id": agent.id,
        "decision": "approve",
        "note": "ok by legal",
        "reviewer": "carol",
    }
    answered = await usage.call(
        "POST", f"/api/review-callbacks/{org.id}", **_signed(secret, decision)
    )
    assert answered.json()["data"]["publish_status"] == "approved"
    assert await _status(agent.id) == "approved"
    async with create_session() as db:
        log = (
            await db.execute(
                select(ReviewLog).where(
                    ReviewLog.resource_id == agent.id, ReviewLog.action == "approved"
                )
            )
        ).scalar_one()
    assert (log.actor_id, log.actor_username, log.note) == (None, "carol (external)", "ok by legal")
    # Once decided, a second answer changes nothing.
    await usage.call(
        "POST", f"/api/review-callbacks/{org.id}", expect=409, **_signed(secret, decision)
    )


async def test_unsigned_wrong_or_stale_callbacks_are_refused(
    usage: Usage, outbox: list[httpx.Request]  # noqa: F811
) -> None:
    alice, bob, org, agent = await _setup(usage)
    secret = (
        await usage.call(
            "PUT", f"/api/orgs/{org.id}/reviews/webhook", by=alice, json={"url": HOOK}
        )
    ).json()["data"]["secret"]
    await usage.call(
        "POST", f"/api/agents/{agent.id}/publish", by=bob,
        json={"scope": "org", "org_id": org.id},
    )
    decision = {"resource_type": "agent", "resource_id": agent.id, "decision": "reject"}
    path = f"/api/review-callbacks/{org.id}"
    await usage.call("POST", path, json=decision, expect=401)
    await usage.call("POST", path, expect=401, **_signed("whsec_wrong", decision))
    stale = int(time.time()) - review_webhook.CALLBACK_WINDOW_SECONDS - 60
    await usage.call("POST", path, expect=401, **_signed(secret, decision, at=stale))
    await usage.call("POST", "/api/review-callbacks/no-such-org", expect=401, **_signed(secret, decision))
    assert await _status(agent.id) == "pending_review"
    rejected = await usage.call("POST", path, **_signed(secret, decision))
    assert rejected.json()["data"]["publish_status"] == "rejected"


async def test_resubmit_is_announced_and_no_webhook_sends_nothing(
    usage: Usage, outbox: list[httpx.Request]  # noqa: F811
) -> None:
    alice, bob, org, agent = await _setup(usage)
    await usage.call(
        "POST", f"/api/agents/{agent.id}/publish", by=bob,
        json={"scope": "org", "org_id": org.id},
    )
    await usage.settle()
    assert outbox == []
    secret = (
        await usage.call(
            "PUT", f"/api/orgs/{org.id}/reviews/webhook", by=alice, json={"url": HOOK}
        )
    ).json()["data"]["secret"]
    await usage.call(
        "POST", f"/api/review-callbacks/{org.id}",
        **_signed(secret, {"resource_type": "agent", "resource_id": agent.id, "decision": "reject"}),
    )
    await usage.call("POST", f"/api/agents/{agent.id}/resubmit", by=bob)
    await usage.settle()
    assert len(outbox) == 1
    assert json.loads(outbox[0].content)["resource_id"] == agent.id


async def test_only_reviewers_configure_and_internal_addresses_are_refused(
    usage: Usage, outbox: list[httpx.Request]  # noqa: F811
) -> None:
    alice, bob, org, _agent = await _setup(usage)
    await usage.call(
        "PUT", f"/api/orgs/{org.id}/reviews/webhook", by=bob, json={"url": HOOK}, expect=403
    )
    refused = await usage.call(
        "PUT", f"/api/orgs/{org.id}/reviews/webhook", by=alice,
        json={"url": "https://hooks.internal/x"}, expect=400,
    )
    assert refused.json()["error_code"] == "review_webhook_url_not_allowed"
    plain = await usage.call(
        "PUT", f"/api/orgs/{org.id}/reviews/webhook", by=alice,
        json={"url": "http://reviews.example.test/x"}, expect=400,
    )
    assert plain.json()["error_code"] == "review_webhook_url_invalid"
    first = (
        await usage.call("PUT", f"/api/orgs/{org.id}/reviews/webhook", by=alice, json={"url": HOOK})
    ).json()["data"]
    again = (
        await usage.call("PUT", f"/api/orgs/{org.id}/reviews/webhook", by=alice, json={"url": HOOK})
    ).json()["data"]
    assert "secret" in first and "secret" not in again
    rotated = (
        await usage.call(
            "PUT", f"/api/orgs/{org.id}/reviews/webhook", by=alice,
            json={"url": HOOK, "rotate_secret": True},
        )
    ).json()["data"]
    assert rotated["secret"] != first["secret"]
    removed = (
        await usage.call("DELETE", f"/api/orgs/{org.id}/reviews/webhook", by=alice)
    ).json()["data"]
    assert removed["configured"] is False and removed["has_secret"] is False
