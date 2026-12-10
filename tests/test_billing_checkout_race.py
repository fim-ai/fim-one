"""Two checkouts of one user at the same moment end with one Stripe customer.

The calls to Stripe run on worker threads, so two requests of one user (a
double click, two tabs) are in ``Customer.create`` together. With two
customers the stored id could be the one the user did not pay with, and
the billing portal would then open a customer with no subscription.
On SQLite and (with ``FIM_TEST_PG_URL``) on PostgreSQL.
"""

from __future__ import annotations

import asyncio
import itertools
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from fim_one.db import create_session
from fim_one.db.models import BillingPlan, SystemSetting, User
from fim_one.web.api import billing

from .test_chat_turns import alice, usage  # noqa: F401
from .usage.harness import Usage

pytestmark = pytest.mark.usefixtures("nested_checkouts")


class _Stripe:
    """Stripe's two calls, slow enough for two requests to be in them together."""

    def __init__(self, *, keeps_keys: bool) -> None:
        self._keeps_keys = keeps_keys
        self._numbers = itertools.count(1)
        self._by_key: dict[str, str] = {}
        self._lock = threading.Lock()
        self.keys: list[str | None] = []
        self.created: list[str] = []
        self.sessions_for: list[str] = []
        self.Customer = SimpleNamespace(create=self._customer)
        self.checkout = SimpleNamespace(Session=SimpleNamespace(create=self._session))

    def _customer(self, *, idempotency_key: str | None = None, **_params: Any) -> Any:
        time.sleep(0.3)
        with self._lock:
            self.keys.append(idempotency_key)
            known = self._by_key.get(idempotency_key or "") if self._keeps_keys else None
            if known is None:
                known = f"cus_{next(self._numbers)}"
                self.created.append(known)
                if idempotency_key:
                    self._by_key[idempotency_key] = known
        return SimpleNamespace(id=known)

    def _session(self, **params: Any) -> Any:
        time.sleep(0.1)
        with self._lock:
            self.sessions_for.append(params["customer"])
        return SimpleNamespace(url="https://checkout.example.test/" + params["customer"])


# Stripe answers a repeated idempotency key with the first answer for a day;
# after that, or when it does not, each request is given a customer of its own.
@pytest.mark.parametrize("keeps_keys", [True, False], ids=["same_customer", "key_forgotten"])
async def test_two_checkouts_at_once_use_one_customer(
    usage: Usage,  # noqa: F811
    alice: User,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    keeps_keys: bool,
) -> None:
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_x")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_x")
    from fim_one.web.config import settings
    from fim_one.web.services import stripe_client

    settings.reset()
    stripe_client.reset_for_testing()
    await usage.add(
        BillingPlan(
            slug="pro",
            name="Pro",
            stripe_price_id="price_pro",
            monthly_token_quota=5_000_000,
            sort_order=1,
        ),
        SystemSetting(key="billing_enabled", value="true"),
    )
    stripe = _Stripe(keeps_keys=keeps_keys)
    monkeypatch.setattr(billing, "get_stripe", lambda: stripe)
    try:
        answers = await asyncio.gather(
            *[
                usage.call("POST", "/api/billing/checkout", by=alice, json={"plan_slug": "pro"})
                for _ in range(2)
            ]
        )
    finally:
        monkeypatch.undo()
        settings.reset()
        stripe_client.reset_for_testing()

    async with create_session() as db:
        stored = (
            await db.execute(select(User.stripe_customer_id).where(User.id == alice.id))
        ).scalar_one()
    # Both asked Stripe under the user's key.
    assert stripe.keys == [f"fim-customer-{alice.id}"] * 2
    if keeps_keys:
        assert stripe.created == ["cus_1"]
    # One id is stored, and both checkouts were opened for it.
    assert stored in stripe.created
    assert stripe.sessions_for == [stored, stored]
    assert [a.json()["url"] for a in answers] == [f"https://checkout.example.test/{stored}"] * 2
