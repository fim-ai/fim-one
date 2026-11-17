"""What a member of an organization may do: permission points and roles.

A permission point names one decision the code makes about an organization
member. Each point below stands for a check that existed before custom
roles (the three built-in roles hold exactly what they could do then), or
for one of the organization-structure features that came with them
(departments, roles, model restrictions, user groups, workspaces and
directory sync).

Rules that are not permission points, and that no role can be given:

- Deleting the organization and changing an existing member's role are the
  owner's alone, as they always were.
- An organization always has exactly one owner, who cannot be given another
  role or removed.
- What only a platform administrator may do (``User.is_admin``: the sign-up
  switch of an identity provider, stdio MCP servers, the platform's model
  settings) belongs to no organization role.

Escalation rules, applied by the endpoints that change roles and members:

- A role may only be created or edited to hold points the acting member
  holds (:func:`grantable`), and a role whose points the acting member does
  not all hold may not be edited or deleted by them.
- A member may only be given a role whose points the acting member holds.
- Removing a member, changing their department, or adding them to or
  taking them out of a user group or a workspace, requires that the actor
  holds every point the member holds; a member who can manage members can
  only be removed by the owner (:func:`may_act_on`).

This module has no database access; the web layer reads the membership and
asks it.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable

__all__ = [
    "ALL_PERMISSIONS",
    "ASSET_USAGE_READ",
    "AUDIT_READ",
    "BUILTIN_ROLES",
    "MEMBER_BASELINE",
    "CHANNELS_MANAGE",
    "DEPARTMENTS_MANAGE",
    "DIRECTORY_SYNC_MANAGE",
    "EMBED_KEYS_MANAGE",
    "GROUPS_MANAGE",
    "IDENTITY_PROVIDERS_MANAGE",
    "MCP_HUB_READ",
    "MEMBERS_MANAGE",
    "MODELS_MANAGE",
    "ORG_SETTINGS",
    "ORG_TOKENS_MANAGE",
    "RESOURCES_PUBLISH",
    "RESOURCES_UNPUBLISH",
    "REVIEWS_MANAGE",
    "ROLES_MANAGE",
    "SKILLS_MANAGE",
    "WORKSPACES_MANAGE",
    "builtin_permissions",
    "grantable",
    "may_act_on",
    "normalize",
]

#: Change the organization's name, description, icon, settings and review switches.
ORG_SETTINGS = "org.settings"
#: Add members and remove members.
MEMBERS_MANAGE = "members.manage"
#: Create, edit and delete the organization's custom roles.
ROLES_MANAGE = "roles.manage"
#: Maintain the department tree and place members in departments.
DEPARTMENTS_MANAGE = "departments.manage"
#: Create, rename and delete user groups, and add and remove their members.
GROUPS_MANAGE = "groups.manage"
#: Create, rename, move and delete workspaces, and add and remove their members.
WORKSPACES_MANAGE = "workspaces.manage"
#: Bring departments and groups in from a directory (an LDAP provider).
DIRECTORY_SYNC_MANAGE = "directory_sync.manage"
#: Limit which departments may use a model.
MODELS_MANAGE = "models.manage"
#: Approve and reject resources submitted for review, and read the review trail.
REVIEWS_MANAGE = "reviews.manage"
#: Publish one's own resources to the organization.
RESOURCES_PUBLISH = "resources.publish"
#: Take another member's resource off the organization.
RESOURCES_UNPUBLISH = "resources.unpublish"
#: Read the organization's audit records.
AUDIT_READ = "audit.read"
#: Read the organization's asset reuse statistics.
ASSET_USAGE_READ = "asset_usage.read"
#: Read the organization's MCP hub (calls through its MCP servers).
MCP_HUB_READ = "mcp_hub.read"
#: Configure the organization's identity providers.
IDENTITY_PROVIDERS_MANAGE = "identity_providers.manage"
#: Create, change and delete the organization's channels.
CHANNELS_MANAGE = "channels.manage"
#: Create, change and delete the organization's embed keys.
EMBED_KEYS_MANAGE = "embed_keys.manage"
#: Switch skills on or off for the organization's members.
SKILLS_MANAGE = "skills.manage"
#: Create, change, rotate and delete the organization's tokens.
ORG_TOKENS_MANAGE = "org_tokens.manage"

#: Every permission point, in the order the interface lists them.
ALL_PERMISSIONS: tuple[str, ...] = (
    ORG_SETTINGS,
    MEMBERS_MANAGE,
    ROLES_MANAGE,
    DEPARTMENTS_MANAGE,
    GROUPS_MANAGE,
    WORKSPACES_MANAGE,
    DIRECTORY_SYNC_MANAGE,
    MODELS_MANAGE,
    REVIEWS_MANAGE,
    RESOURCES_PUBLISH,
    RESOURCES_UNPUBLISH,
    AUDIT_READ,
    ASSET_USAGE_READ,
    MCP_HUB_READ,
    IDENTITY_PROVIDERS_MANAGE,
    CHANNELS_MANAGE,
    EMBED_KEYS_MANAGE,
    SKILLS_MANAGE,
    ORG_TOKENS_MANAGE,
)

_ADMIN = frozenset(ALL_PERMISSIONS)

#: The built-in roles. ``owner`` and ``admin`` hold every point; ``member``
#: may publish its own resources, as before.
BUILTIN_ROLES: dict[str, frozenset[str]] = {
    "owner": _ADMIN,
    "admin": _ADMIN,
    "member": frozenset({RESOURCES_PUBLISH}),
}


#: What every plain member holds. Handing these out, or acting on someone
#: who holds no more than these, needs none of them: they raise nobody.
MEMBER_BASELINE: frozenset[str] = BUILTIN_ROLES["member"]


def builtin_permissions(role: str | None) -> frozenset[str]:
    """The points of a built-in role; an unknown role holds none."""
    return BUILTIN_ROLES.get(role or "", frozenset())


def normalize(points: Iterable[str]) -> list[str]:
    """*points* as stored: known points only, once each, in catalogue order.

    Raises :class:`ValueError` naming the first unknown point.
    """
    wanted = set(points)
    unknown = sorted(wanted - _ADMIN)
    if unknown:
        raise ValueError(unknown[0])
    return [p for p in ALL_PERMISSIONS if p in wanted]


def grantable(actor: Collection[str], points: Iterable[str]) -> bool:
    """Whether an actor holding *actor* may hand out every one of *points*.

    The plain member's points (:data:`MEMBER_BASELINE`) need not be held:
    giving them makes nobody more than a member.
    """
    return set(points) - MEMBER_BASELINE <= set(actor)


def may_act_on(
    actor: Collection[str],
    *,
    actor_is_owner: bool,
    target: Collection[str],
    target_is_owner: bool,
) -> bool:
    """Whether the actor may remove the target, move them between departments,
    or change which user groups and workspaces they are in.

    Nobody acts on the owner. The owner acts on everyone else. Anyone else
    needs every point the target holds beyond a plain member's, and may not
    act on a member who can manage members (built-in: an admin cannot
    remove another admin).
    """
    if target_is_owner:
        return False
    if actor_is_owner:
        return True
    return set(target) - MEMBER_BASELINE <= set(actor) and MEMBERS_MANAGE not in target
