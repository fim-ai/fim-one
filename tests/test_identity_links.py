"""External identities: the link between a provider's subject and a local user."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from urllib.parse import parse_qs, urlparse

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from fim_one.core.assembly.principal import resolve_external_actor
from fim_one.db.base import Base
from fim_one.db.models import User
from fim_one.db.models.identity import (
    ExternalIdentity,
    IdentityProvider,
    builtin_provider_id,
)
from fim_one.db.models.oauth_binding import UserOAuthBinding
from fim_one.web.api.auth import _build_user_info, unbind_oauth
from fim_one.web.api.oauth import _handle_login
from fim_one.web.oauth import OAuthUserInfo
from fim_one.web.services.identity import ensure_builtin_provider
from tests.identity_links import external_link_for, link_external


@pytest_asyncio.fixture()
async def session() -> AsyncIterator[AsyncSession]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as s:
        yield s
    await engine.dispose()


async def _user(session: AsyncSession, email: str, *, password: bool = True) -> User:
    user = User(
        id=str(uuid.uuid4()),
        username=f"u_{uuid.uuid4().hex[:8]}",
        email=email,
        email_verified=True,
        password_hash="x" if password else None,
    )
    session.add(user)
    await session.commit()
    return user


class TestBuiltinProvider:
    async def test_one_row_per_type_under_a_fixed_id(self, session: AsyncSession) -> None:
        first = await ensure_builtin_provider(session, "github")
        again = await ensure_builtin_provider(session, "github")
        await session.commit()

        assert first is again
        assert first.id == builtin_provider_id("github")
        assert (first.org_id, first.is_builtin, first.key) == (None, True, "github")
        count = await session.scalar(select(func.count()).select_from(IdentityProvider))
        assert count == 1

    async def test_a_configured_type_is_not_built_in(self, session: AsyncSession) -> None:
        with pytest.raises(ValueError):
            await ensure_builtin_provider(session, "oidc")


class TestLinks:
    async def test_user_info_names_a_built_in_link_by_its_type(
        self, session: AsyncSession
    ) -> None:
        user = await _user(session, "a@example.com")
        await link_external(
            session, user_id=user.id, provider="github", subject="gh-1", email="a@example.com"
        )
        await session.commit()
        await session.refresh(user, ["oauth_bindings"])

        (binding,) = _build_user_info(user).oauth_bindings
        assert (binding.provider, binding.email) == ("github", "a@example.com")

    async def test_unbind_removes_the_link_and_the_legacy_row(
        self, session: AsyncSession
    ) -> None:
        user = await _user(session, "a@example.com")
        await link_external(session, user_id=user.id, provider="github", subject="gh-1")
        session.add(UserOAuthBinding(user_id=user.id, provider="github", oauth_id="gh-1"))
        session.add(UserOAuthBinding(user_id=user.id, provider="google", oauth_id="g-1"))
        await session.commit()

        await unbind_oauth("github", current_user=user, db=session)

        assert await external_link_for(session, "github", "gh-1") is None
        left = (await session.scalars(select(UserOAuthBinding.provider))).all()
        assert left == ["google"]

    async def test_login_does_not_give_an_account_a_second_subject_of_one_provider(
        self, session: AsyncSession
    ) -> None:
        user = await _user(session, "a@example.com")
        await link_external(session, user_id=user.id, provider="github", subject="gh-1")
        await session.commit()

        info = OAuthUserInfo(
            provider="github",
            id="gh-2",
            username="x",
            email="a@example.com",
            display_name="X",
            email_verified=True,
        )
        resp = await _handle_login(session, info, "github", "http://frontend")

        location = urlparse(resp.headers["location"])
        assert parse_qs(location.query)["error"] == ["oauth_failed"]
        assert location.fragment == ""
        subjects = (await session.scalars(select(ExternalIdentity.subject))).all()
        assert subjects == ["gh-1"]

    async def test_login_stamps_the_link(self, session: AsyncSession) -> None:
        user = await _user(session, "a@example.com")
        await link_external(session, user_id=user.id, provider="github", subject="gh-1")
        await session.commit()

        info = OAuthUserInfo(
            provider="github", id="gh-1", username="x", email=None, display_name=None
        )
        resp = await _handle_login(session, info, "github", "http://frontend")

        assert "access_token" in urlparse(resp.headers["location"]).fragment
        link = await external_link_for(session, "github", "gh-1")
        assert link is not None and link.last_login_at is not None


class TestFeishuUnionId:
    """A Feishu sign-in records the ``union_id`` next to the app's ``open_id``."""

    def _info(self, open_id: str, union_id: str | None) -> OAuthUserInfo:
        return OAuthUserInfo(
            provider="feishu",
            id=open_id,
            username="lei",
            email="lei@example.com",
            display_name="Lei",
            email_verified=True,
            alt_id=union_id,
        )

    async def test_recorded_at_the_first_sign_in(self, session: AsyncSession) -> None:
        await _user(session, "admin@example.com")  # a provider cannot create the first account
        await _handle_login(session, self._info("ou_1", "on_1"), "feishu", "http://frontend")

        link = await external_link_for(session, "feishu", "ou_1")
        assert link is not None and link.alt_subject == "on_1"

    async def test_filled_in_for_a_link_made_before_it_was_recorded(
        self, session: AsyncSession
    ) -> None:
        user = await _user(session, "lei@example.com")
        await link_external(session, user_id=user.id, provider="feishu", subject="ou_1")
        await session.commit()

        await _handle_login(session, self._info("ou_1", "on_1"), "feishu", "http://frontend")

        link = await external_link_for(session, "feishu", "ou_1")
        assert link is not None and link.alt_subject == "on_1"

    async def test_a_sign_in_without_one_keeps_what_is_recorded(
        self, session: AsyncSession
    ) -> None:
        await _user(session, "admin@example.com")  # a provider cannot create the first account
        await _handle_login(session, self._info("ou_1", "on_1"), "feishu", "http://frontend")
        await _handle_login(session, self._info("ou_1", None), "feishu", "http://frontend")

        link = await external_link_for(session, "feishu", "ou_1")
        assert link is not None and link.alt_subject == "on_1"


class TestExternalActor:
    async def test_another_applications_id_resolves_through_the_shared_one(
        self, session: AsyncSession
    ) -> None:
        user = await _user(session, "a@example.com")
        other = await _user(session, "b@example.com")
        await link_external(
            session, user_id=user.id, provider="feishu", subject="ou_login", alt_subject="on_a"
        )
        # The same shared id at another provider type is someone else's.
        await link_external(
            session, user_id=other.id, provider="github", subject="gh_b", alt_subject="on_a"
        )
        await session.commit()

        async def who(subject: str, alt: str | None) -> str | None:
            principal = await resolve_external_actor(
                session, provider="feishu", subject=subject, alt_subject=alt
            )
            return principal.user_id if principal is not None else None

        assert await who("ou_approval", "on_a") == user.id
        assert await who("ou_approval", "on_unknown") is None
        assert await who("ou_approval", None) is None
        assert await who("ou_approval", "") is None


    async def test_resolved_through_the_link(self, session: AsyncSession) -> None:
        user = await _user(session, "a@example.com")
        await link_external(session, user_id=user.id, provider="feishu", subject="ou_a")
        await link_external(session, user_id=user.id, provider="github", subject="ou_b")
        await session.commit()

        principal = await resolve_external_actor(session, provider="feishu", subject="ou_a")
        assert principal is not None and principal.user_id == user.id
        # The same subject string at another provider is someone else.
        assert await resolve_external_actor(session, provider="feishu", subject="ou_b") is None
