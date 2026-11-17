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
import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, select, update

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


def _delivery(outbox: list[httpx.Request], resource_id: str) -> str:
    """The id of the latest review request sent for *resource_id*."""
    sent = [json.loads(r.content) for r in outbox]
    return str([p for p in sent if p["resource_id"] == resource_id][-1]["delivery_id"])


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
        "configured_by": "alice",
        "configured_at": saved["configured_at"],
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
        "delivery_id": payload["delivery_id"],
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
    await usage.settle()
    decision = {
        "delivery_id": _delivery(outbox, agent.id),
        "resource_type": "agent",
        "resource_id": agent.id,
        "decision": "reject",
    }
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
    await usage.call(
        "POST", f"/api/orgs/{org.id}/reviews/reject", by=alice,
        json={"resource_type": "agent", "resource_id": agent.id},
    )
    await usage.call(
        "PUT", f"/api/orgs/{org.id}/reviews/webhook", by=alice, json={"url": HOOK}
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


async def _published(
    usage: Usage, outbox: list[httpx.Request]  # noqa: F811
) -> tuple[User, User, Organization, Agent, str]:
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
    await usage.settle()
    return alice, bob, org, agent, secret


async def test_an_answer_to_an_earlier_request_is_refused(
    usage: Usage, outbox: list[httpx.Request]  # noqa: F811
) -> None:
    """Approved, edited (back to pending), then the old approval replayed."""
    alice, bob, org, agent, secret = await _published(usage, outbox)
    first = {
        "delivery_id": _delivery(outbox, agent.id),
        "resource_type": "agent",
        "resource_id": agent.id,
        "decision": "approve",
    }
    captured = _signed(secret, first)
    await usage.call("POST", f"/api/review-callbacks/{org.id}", **captured)
    await usage.call("PUT", f"/api/agents/{agent.id}", by=bob, json={"instructions": "other"})
    assert await _status(agent.id) == "pending_review"
    await usage.settle()
    replay = await usage.call(
        "POST", f"/api/review-callbacks/{org.id}", expect=409, **captured
    )
    assert replay.json()["error_code"] == "review_delivery_not_current"
    # Signed afresh but still naming the old request: refused as well.
    await usage.call(
        "POST", f"/api/review-callbacks/{org.id}", expect=409, **_signed(secret, first)
    )
    assert await _status(agent.id) == "pending_review"
    current = {**first, "delivery_id": _delivery(outbox, agent.id)}
    assert current["delivery_id"] != first["delivery_id"]
    await usage.call("POST", f"/api/review-callbacks/{org.id}", **_signed(secret, current))
    assert await _status(agent.id) == "approved"


async def test_a_callback_needs_the_request_id(
    usage: Usage, outbox: list[httpx.Request]  # noqa: F811
) -> None:
    _alice, _bob, org, agent, secret = await _published(usage, outbox)
    body = {"resource_type": "agent", "resource_id": agent.id, "decision": "approve"}
    await usage.call("POST", f"/api/review-callbacks/{org.id}", expect=422, **_signed(secret, body))
    unknown = {**body, "delivery_id": "not-a-request"}
    await usage.call("POST", f"/api/review-callbacks/{org.id}", expect=409, **_signed(secret, unknown))


async def test_a_signature_outside_ascii_is_refused(
    usage: Usage, outbox: list[httpx.Request]  # noqa: F811
) -> None:
    _alice, _bob, org, _agent, _secret = await _published(usage, outbox)
    transport = httpx.ASGITransport(app=usage.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        answer = await client.post(
            f"/api/review-callbacks/{org.id}",
            content=b"{}",
            headers=[
                (b"content-type", b"application/json"),
                (b"x-fim-timestamp", str(int(time.time())).encode()),
                (b"x-fim-signature", b"sha256=\xff\xfe"),
            ],
        )
    assert answer.status_code == 401


async def test_an_oversized_callback_is_refused_before_it_is_read(
    usage: Usage, outbox: list[httpx.Request]  # noqa: F811
) -> None:
    _alice, _bob, org, _agent, secret = await _published(usage, outbox)
    big = b"x" * 20_000
    await usage.call(
        "POST", f"/api/review-callbacks/{org.id}", content=big,
        headers={"Content-Type": "application/json"}, expect=413,
    )


async def test_the_secret_lapses_when_its_reviewer_may_no_longer_review(
    usage: Usage, outbox: list[httpx.Request]  # noqa: F811
) -> None:
    alice, bob, org, agent = await _setup(usage)
    carol = await usage.user("carol")
    async with create_session() as db:
        db.add(OrgMembership(id=str(uuid.uuid4()), org_id=org.id, user_id=carol.id, role="admin"))
        await db.commit()
    saved = (
        await usage.call(
            "PUT", f"/api/orgs/{org.id}/reviews/webhook", by=carol, json={"url": HOOK}
        )
    ).json()["data"]
    assert saved["configured_by"] == "carol" and saved["configured_at"]
    await usage.call(
        "POST", f"/api/agents/{agent.id}/publish", by=bob,
        json={"scope": "org", "org_id": org.id},
    )
    await usage.settle()
    async with create_session() as db:
        await db.execute(delete(OrgMembership).where(OrgMembership.user_id == carol.id))
        await db.commit()
    decision = {
        "delivery_id": _delivery(outbox, agent.id),
        "resource_type": "agent",
        "resource_id": agent.id,
        "decision": "approve",
    }
    await usage.call(
        "POST", f"/api/review-callbacks/{org.id}", expect=401,
        **_signed(saved["secret"], decision),
    )
    assert await _status(agent.id) == "pending_review"
    view = (await usage.call("GET", f"/api/orgs/{org.id}/reviews/webhook", by=alice)).json()
    assert view["data"]["configured_by"] == "carol"


async def test_changing_only_the_address_does_not_revive_a_leavers_secret(
    usage: Usage, outbox: list[httpx.Request]  # noqa: F811
) -> None:
    alice, bob, org, agent = await _setup(usage)
    carol = await usage.user("carol")
    async with create_session() as db:
        db.add(OrgMembership(id=str(uuid.uuid4()), org_id=org.id, user_id=carol.id, role="admin"))
        await db.commit()
    old_secret = (
        await usage.call(
            "PUT", f"/api/orgs/{org.id}/reviews/webhook", by=carol, json={"url": HOOK}
        )
    ).json()["data"]["secret"]
    async with create_session() as db:
        await db.execute(delete(OrgMembership).where(OrgMembership.user_id == carol.id))
        await db.commit()
    moved = (
        await usage.call(
            "PUT", f"/api/orgs/{org.id}/reviews/webhook", by=alice,
            json={"url": "https://reviews.example.test/other"},
        )
    ).json()["data"]
    assert "secret" not in moved
    assert (moved["configured_by"], moved["secret_made_by_other"]) == ("carol", True)
    await usage.call(
        "POST", f"/api/agents/{agent.id}/publish", by=bob,
        json={"scope": "org", "org_id": org.id},
    )
    await usage.settle()
    decision = {
        "delivery_id": _delivery(outbox, agent.id),
        "resource_type": "agent",
        "resource_id": agent.id,
        "decision": "approve",
    }
    await usage.call(
        "POST", f"/api/review-callbacks/{org.id}", expect=401, **_signed(old_secret, decision)
    )
    assert await _status(agent.id) == "pending_review"
    rotated = (
        await usage.call(
            "PUT", f"/api/orgs/{org.id}/reviews/webhook", by=alice,
            json={"url": HOOK, "rotate_secret": True},
        )
    ).json()["data"]
    assert (rotated["configured_by"], rotated["secret_made_by_other"]) == ("alice", False)
    await usage.call(
        "POST", f"/api/review-callbacks/{org.id}", expect=401, **_signed(old_secret, decision)
    )
    await usage.call(
        "POST", f"/api/review-callbacks/{org.id}", **_signed(rotated["secret"], decision)
    )
    assert await _status(agent.id) == "approved"


async def test_deleting_a_resource_drops_its_review_requests(
    usage: Usage, outbox: list[httpx.Request]  # noqa: F811
) -> None:
    from fim_one.db.models.review_webhook_delivery import ReviewWebhookDelivery

    _alice, bob, _org, agent, _secret = await _published(usage, outbox)
    async with create_session() as db:
        before = (
            await db.execute(
                select(ReviewWebhookDelivery).where(ReviewWebhookDelivery.resource_id == agent.id)
            )
        ).scalars().all()
    assert len(before) == 1
    await usage.call("DELETE", f"/api/agents/{agent.id}", by=bob)
    async with create_session() as db:
        after = (
            await db.execute(
                select(ReviewWebhookDelivery).where(ReviewWebhookDelivery.resource_id == agent.id)
            )
        ).scalars().all()
    assert after == []
