"""Search boxes treat ``%`` and ``_`` as literal characters."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from fim_one.db.base import Base
from fim_one.web.api.admin import (
    list_all_conversations,
    list_billing_subscriptions,
    list_users,
)
from fim_one.web.api.admin_eval import list_eval_datasets
from fim_one.web.api.admin_resources import list_all_agents, list_all_knowledge_bases
from fim_one.web.api.admin_skills import list_all_skills
from fim_one.web.api.admin_workflows import list_all_workflows
from fim_one.web.api.conversations import list_conversations
from fim_one.web.api.organizations import admin_list_orgs
from fim_one.web.models import (
    Agent,
    BillingPlan,
    Conversation,
    EvalDataset,
    KnowledgeBase,
    Message,
    Organization,
    Skill,
    Subscription,
    User,
    Workflow,
)

NAMES = ("a_b", "axb", "100% done", "1000 done")


@pytest.fixture
async def db() -> AsyncIterator[AsyncSession]:
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        owner = User(id="owner", username="owner", email="owner@example.com")
        session.add(owner)
        await session.flush()
        for i, name in enumerate(NAMES):
            session.add_all(
                [
                    User(id=f"u{i}", username=name, email=f"u{i}@example.com"),
                    Conversation(id=f"c{i}", user_id="owner", title=name, mode="react"),
                    Organization(id=f"o{i}", name=name, slug=f"org-{i}", owner_id="owner"),
                    Agent(id=f"a{i}", user_id="owner", name=name),
                    KnowledgeBase(id=f"k{i}", user_id="owner", name=name),
                    Skill(id=f"s{i}", user_id="owner", name=name, content="x"),
                    Workflow(id=f"w{i}", user_id="owner", name=name, blueprint={}),
                    EvalDataset(id=f"e{i}", user_id="owner", name=name),
                ]
            )
        await session.commit()
        yield session
    await engine.dispose()


async def _total(endpoint: str, q: str, db: AsyncSession) -> int:
    admin: Any = await db.get(User, "owner")
    paged: dict[str, Any] = {"page": 1, "size": 50, "db": db}
    if endpoint == "conversations":
        res: Any = await list_conversations(
            conv_status="active", q=q, business_ref=None, current_user=admin, **paged
        )
    elif endpoint == "admin_conversations":
        res = await list_all_conversations(user_id=None, q=q, current_user=admin, **paged)
    elif endpoint == "organizations":
        res = await admin_list_orgs(search=q, _admin=admin, **paged)
    elif endpoint == "workflows":
        res = await list_all_workflows(search=q, status=None, current_user=admin, **paged)
    else:
        lister = {
            "users": list_users,
            "agents": list_all_agents,
            "knowledge_bases": list_all_knowledge_bases,
            "skills": list_all_skills,
            "eval_datasets": list_eval_datasets,
        }[endpoint]
        res = await lister(q=q, current_user=admin, **paged)
    return int(res.total)


@pytest.mark.parametrize("q", ["a_b", "100%"])
@pytest.mark.parametrize(
    "endpoint",
    [
        "conversations",
        "admin_conversations",
        "users",
        "organizations",
        "agents",
        "knowledge_bases",
        "skills",
        "workflows",
        "eval_datasets",
    ],
)
async def test_wildcards_match_literally(endpoint: str, q: str, db: AsyncSession) -> None:
    assert await _total(endpoint, q, db) == 1


async def test_message_content_wildcards_match_literally(db: AsyncSession) -> None:
    db.add_all(
        [
            Message(id="m0", conversation_id="c0", role="user", content="x_y"),
            Message(id="m1", conversation_id="c1", role="user", content="xzy"),
        ]
    )
    await db.commit()

    assert await _total("conversations", "x_y", db) == 1


async def test_billing_email_search_matches_literally(db: AsyncSession) -> None:
    admin: Any = await db.get(User, "owner")
    db.add(User(id="b", username="b", email="a_b@example.com"))
    db.add(User(id="c", username="c", email="axb@example.com"))
    db.add(BillingPlan(id=1, slug="pro", name="Pro", monthly_token_quota=0))
    await db.flush()
    now = datetime(2026, 1, 1, tzinfo=UTC)
    db.add(
        Subscription(
            user_id="b",
            plan_id=1,
            stripe_subscription_id="sub_b",
            stripe_price_id="price_1",
            status="active",
            current_period_start=now,
            current_period_end=now,
            updated_at=now,
        )
    )
    db.add(
        Subscription(
            user_id="c",
            plan_id=1,
            stripe_subscription_id="sub_c",
            stripe_price_id="price_1",
            status="active",
            current_period_start=now,
            current_period_end=now,
            updated_at=now,
        )
    )
    await db.commit()

    res: Any = await list_billing_subscriptions(
        status=None,
        plan_slug=None,
        search="a_b",
        limit=50,
        offset=0,
        current_user=admin,
        db=db,
    )

    assert res.total == 1
