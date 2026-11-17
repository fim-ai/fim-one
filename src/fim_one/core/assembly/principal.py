"""Who is acting, and through what.

:class:`Principal` is the identity a rule is checked against; every
``Principal`` in the code base is built in this module. :class:`Binding`
names the agent or workflow a resource is being used through, and
:class:`CallContext` carries both plus where the call entered.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal

from .errors import ACCOUNT_DISABLED, AssemblyRefusal

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

__all__ = [
    "AuthMethod",
    "Binding",
    "CallContext",
    "Entry",
    "HostGrant",
    "Principal",
    "provisional_principal",
    "resolve_external_actor",
    "resolve_principal",
    "user_org_ids",
]


class AuthMethod(StrEnum):
    """How the acting identity was established."""

    SESSION = "session"
    API_KEY = "api_key"
    TRIGGER_KEY = "trigger_key"
    SCHEDULE = "schedule"
    CHANNEL = "channel"
    SYSTEM = "system"
    # An embed token: a host system vouched for the user (``web/embed.py``).
    EMBED = "embed"
    # An organization token: a calling system acting as an organization
    # (``web/org_tokens.py``).
    ORG_TOKEN = "org_token"


@dataclass(frozen=True)
class HostGrant:
    """What a host system that embeds the chat allows its user.

    Carried by the principal of an embedded session. It only ever narrows
    what the principal could use otherwise: the agents of the embed key,
    and, when the host declared permissions, only the tools it listed.

    ``tools`` entries name a built-in tool (``web_search``), a connector
    (``connector:<connector id>``), one action of a connector
    (``connector:<connector id>:<action name or id>``) or an MCP server
    (``mcp:<server id>``). ``None``: the host declared nothing, the agents'
    own tools apply.

    An organization token's principal carries one too: ``embed_key_id`` is
    then the token's id, ``agent_ids`` the token's agents, and ``tools`` is
    ``None``.
    """

    embed_key_id: str
    org_id: str
    agent_ids: frozenset[str]
    tools: frozenset[str] | None = None

    def allows_builtin(self, name: str) -> bool:
        return self.tools is None or name in self.tools

    def allows_connector(self, connector_id: str) -> bool:
        """Whether any action of the connector is allowed."""
        if self.tools is None:
            return True
        whole = f"connector:{connector_id}"
        return whole in self.tools or any(t.startswith(whole + ":") for t in self.tools)

    def allows_action(self, connector_id: str, action_id: str, action_name: str) -> bool:
        if self.tools is None:
            return True
        whole = f"connector:{connector_id}"
        return (
            whole in self.tools
            or f"{whole}:{action_id}" in self.tools
            or f"{whole}:{action_name}" in self.tools
        )

    def connector_actions(self, connector_id: str) -> frozenset[str] | None:
        """The action names or ids listed for *connector_id*; ``None`` when all are allowed."""
        if self.tools is None:
            return None
        whole = f"connector:{connector_id}"
        if whole in self.tools:
            return None
        prefix = whole + ":"
        return frozenset(t[len(prefix) :] for t in self.tools if t.startswith(prefix))

    def allows_mcp_server(self, server_id: str) -> bool:
        return self.tools is None or f"mcp:{server_id}" in self.tools


@dataclass(frozen=True)
class Principal:
    """The acting user: whose credentials, quota and call records apply."""

    user_id: str
    org_ids: frozenset[str]
    is_admin: bool
    auth: AuthMethod
    # An API key's permission scopes; ``None`` means unrestricted.
    scopes: frozenset[str] | None = None
    # Set for an embedded session: what the host system allows the user.
    host_grant: HostGrant | None = None


@dataclass(frozen=True)
class Binding:
    """The agent or workflow a resource is used through.

    A binding is a delegation: the resource is usable while the binding's
    owner can still see it, whoever is running the agent or workflow.
    """

    kind: Literal["agent", "workflow"]
    id: str
    owner_id: str
    org_id: str | None = None


Entry = Literal[
    "chat",
    "chat_noagent",
    "sub_agent",
    "workflow_node",
    "run_workflow",
    "schedule",
    "trigger",
    "channel",
    # The published API (``/api/v1``) and the MCP endpoint (``/api/mcp``).
    "api",
    "mcp",
]


@dataclass(frozen=True)
class CallContext:
    """One use of resources: who, through which binding, from which entry."""

    principal: Principal
    # ``None``: the principal uses the resource directly (chat with no agent).
    binding: Binding | None
    entry: Entry
    conversation_id: str | None = None
    agent_id: str | None = None
    workflow_run_id: str | None = None
    node_id: str | None = None

    @property
    def subject_id(self) -> str:
        """Whose view of a resource decides whether it is usable."""
        return self.binding.owner_id if self.binding is not None else self.principal.user_id


async def user_org_ids(db: AsyncSession, user_id: str) -> list[str]:
    """All organization ids *user_id* is a member of."""
    from sqlalchemy import select

    from fim_one.db.models.organization import OrgMembership

    result = await db.execute(select(OrgMembership.org_id).where(OrgMembership.user_id == user_id))
    return list(result.scalars().all())


async def resolve_principal(
    db: AsyncSession,
    *,
    user_id: str,
    auth: AuthMethod,
    scopes: frozenset[str] | None = None,
    user: Any | None = None,
    host_grant: HostGrant | None = None,
) -> Principal:
    """Load the acting user and return their :class:`Principal`.

    Raises :class:`AssemblyRefusal` ``account_disabled`` (403) when the
    account does not exist or is switched off. Decoding a token, its type
    and its revocation stay in the web auth layer; this starts from a user
    id an entry point has already authenticated. *user* is that user's row
    when the entry point has already loaded it, which saves reading it again.
    """
    from sqlalchemy import select

    from fim_one.db.models.user import User

    if user is not None and getattr(user, "id", None) == user_id:
        state: tuple[Any, Any] | None = (user.is_active, user.is_admin)
    else:
        row = (
            await db.execute(select(User.is_active, User.is_admin).where(User.id == user_id))
        ).one_or_none()
        state = (row[0], row[1]) if row is not None else None
    if state is None or not state[0]:
        raise AssemblyRefusal(ACCOUNT_DISABLED, 403, "Account disabled")
    return Principal(
        user_id=user_id,
        org_ids=frozenset(await user_org_ids(db, user_id)),
        is_admin=bool(state[1]),
        auth=auth,
        scopes=scopes,
        host_grant=host_grant,
    )


async def resolve_external_actor(
    db: AsyncSession,
    *,
    provider: str,
    subject: str,
    alt_subject: str | None = None,
) -> Principal | None:
    """The local user an outside system's actor is linked to, if any.

    Looks the actor up in ``external_identities`` among the providers of
    type *provider*: by *subject* first, then by *alt_subject* (an id the
    outside system keeps the same across its applications, a Feishu
    ``union_id``), which is how a person who signed in through one
    application is recognised by another. An *alt_subject* that more than
    one account carries identifies nobody. ``None`` when no account is linked. A linked account that is missing or switched off raises
    ``account_disabled`` like any other principal.
    """
    from sqlalchemy import select

    from fim_one.db.models.identity import ExternalIdentity, IdentityProvider

    linked_user_id = (
        await db.execute(
            select(ExternalIdentity.user_id)
            .join(IdentityProvider, IdentityProvider.id == ExternalIdentity.provider_id)
            .where(
                IdentityProvider.provider_type == provider,
                ExternalIdentity.subject == subject,
            )
            .order_by(ExternalIdentity.linked_at.asc(), ExternalIdentity.id.asc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if linked_user_id is None and alt_subject:
        candidates = (
            (
                await db.execute(
                    select(ExternalIdentity.user_id)
                    .join(IdentityProvider, IdentityProvider.id == ExternalIdentity.provider_id)
                    .where(
                        IdentityProvider.provider_type == provider,
                        ExternalIdentity.alt_subject == alt_subject,
                    )
                    .distinct()
                    .limit(2)
                )
            )
            .scalars()
            .all()
        )
        if len(candidates) == 1:
            linked_user_id = candidates[0]
    if linked_user_id is None:
        return None
    return await resolve_principal(db, user_id=linked_user_id, auth=AuthMethod.CHANNEL)


def provisional_principal(user_id: str, *, auth: AuthMethod = AuthMethod.SESSION) -> Principal:
    """A principal for a user id the entry point already authenticated.

    Carries the id only: no organizations, not an admin, account state not
    re-checked. The visibility rule reads nothing else, which is what lets
    the existing entry points adopt it without changing what they load.
    Entry points switch to :func:`resolve_principal` as they are folded into
    the assembly layer.
    """
    return Principal(user_id=user_id, org_ids=frozenset(), is_admin=False, auth=auth)
