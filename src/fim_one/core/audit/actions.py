"""Every audit action name, registered in one place.

An action is ``domain.verb``. :func:`fim_one.core.audit.writer.record`
accepts only names listed here: under test an unknown name raises, in
production it is written and reported. Each name has an English label in
``frontend/messages/en/admin.json`` (``audit.actionLabels``, the dot
written as ``__``); ``tests/test_audit_action_labels.py`` holds the two
lists together.

:data:`ADMIN_ACTIONS` are the names the platform administration endpoints
have always written through ``write_audit`` as string literals. They are
registered as they are; nothing renames a name that existing rows carry.
"""

from __future__ import annotations

__all__ = ["ACTIONS", "ADMIN_ACTIONS", "is_registered"]

ADMIN_ACTIONS: tuple[str, ...] = (
    # Users and sessions
    "user.create",
    "user.delete",
    "user.enable",
    "user.disable",
    "user.grant_admin",
    "user.revoke_admin",
    "user.reset_password",
    "user.force_logout",
    "user.set_quota",
    # An administrator changing a user's email address or display name.
    "user.update",
    "auth.force_logout_all",
    "invite_code.create",
    "invite_code.revoke",
    # Settings, billing, storage
    "settings.update",
    "billing.activate",
    "billing.enable",
    "billing.disable",
    "billing_plan.create",
    "billing_plan.update",
    "billing_plan.delete",
    "storage.cleanup_orphaned",
    "storage.clear_user",
    "announcement.create",
    "announcement.update",
    "announcement.delete",
    "notifications.config_update",
    "notifications.test",
    # Models
    "model.create",
    "model.update",
    "model.delete",
    "model.enable",
    "model.disable",
    "model.set_role",
    "model_config.export",
    "model_config.import",
    "model_group.create",
    "model_group.update",
    "model_group.delete",
    "model_group.activate",
    "model_group.deactivate_all",
    "model_provider.create",
    "model_provider.update",
    "model_provider.delete",
    "model_provider_model.create",
    "model_provider_model.update",
    "model_provider_model.delete",
    "model_provider_model.batch_delete",
    # Security
    "ip_rule.create",
    "ip_rule.delete",
    "ip_rule.enable",
    "ip_rule.disable",
    "ip_rule.batch_import",
    "sensitive_word.create",
    "sensitive_word.delete",
    "sensitive_word.toggle",
    "sensitive_word.batch_import",
    "api_key.create",
    "api_key.delete",
    "api_key.enable",
    "api_key.disable",
    "credential.admin_revoke",
    # Other people's data
    "conversation.viewed",
    "conversation.delete",
    "export.users",
    "export.conversations",
    "export.full_backup",
    # Added with the other exports of this section; written by the same
    # administration module as a literal.
    "export.audit_log",
    # Resources
    "agent.admin_delete",
    "agent.admin_batch_delete",
    "agent.admin_batch_toggle",
    "connector.admin_batch_delete",
    "connector.admin_batch_toggle",
    "kb.admin_delete",
    "kb.admin_batch_delete",
    "kb.admin_batch_toggle",
    "skill.admin_delete",
    "skill.admin_enable",
    "skill.admin_disable",
    "skill.platform_enable",
    "skill.platform_disable",
    "skill.admin_batch_delete",
    "skill.admin_batch_toggle",
    "workflow.admin_delete",
    "workflow.admin_toggle",
    "workflow.admin_batch_delete",
    "workflow.admin_batch_publish",
    "workflow.admin_batch_toggle",
    "workflow.cleanup_runs",
    "workflow_template.create",
    "workflow_template.update",
    "workflow_template.delete",
    "schedule.admin_pause",
    "schedule.admin_resume",
    "eval_dataset.admin_delete",
    "eval_run.admin_delete",
    "eval_run.admin_cleanup",
    # Reviews and the market
    "review.admin_batch_approve",
    "review.admin_batch_reject",
    "market.resource_unpublish",
    "market.resource_delete",
)

# A user deleting their own account.
ACCOUNT_SELF_DELETE = "account.self_delete"

# -- Signing in ---------------------------------------------------------------
# Sign-in attempts themselves are rows of ``login_history`` (with their
# method), not events here.
# A first sign-in through an OAuth provider created the account.
AUTH_OAUTH_SIGNUP = "auth.oauth_signup"
# A first sign-in through a configured identity provider created the account.
AUTH_SSO_SIGNUP = "auth.sso_signup"
# A first sign-in through a configured identity provider was refused because
# the provider had created its hourly number of accounts. The actor is the
# system; the target is the provider.
AUTH_SSO_SIGNUP_LIMITED = "auth.sso_signup_limited"
# The identity provider said the person signed out there (OIDC back-channel
# logout, CAS single logout): the account's sessions here were ended. The
# actor is the system.
AUTH_SSO_LOGOUT = "auth.sso_logout"

# -- A user's own account -----------------------------------------------------
# The target is the user; the record never holds a password, a code or a key.
AUTH_REGISTER = "auth.register"
# The first-time setup that creates the instance's first administrator.
AUTH_SETUP_ADMIN = "auth.setup_admin"
AUTH_PASSWORD_CHANGE = "auth.password_change"
# A first password, set by an account that had only a provider sign-in.
AUTH_PASSWORD_SET = "auth.password_set"
# By emailed code, signed in or not.
AUTH_PASSWORD_RESET = "auth.password_reset"
AUTH_TWO_FACTOR_ENABLE = "auth.two_factor_enable"
AUTH_TWO_FACTOR_DISABLE = "auth.two_factor_disable"
AUTH_BACKUP_CODES_REGENERATE = "auth.backup_codes_regenerate"
AUTH_EMAIL_CHANGE = "auth.email_change"
AUTH_OAUTH_BIND = "auth.oauth_bind"
AUTH_OAUTH_UNBIND = "auth.oauth_unbind"
# The name later records call the user by; recorded with the old and the new one.
AUTH_USERNAME_CHANGE = "auth.username_change"
# The user signed every session of theirs out.
AUTH_SESSIONS_REVOKE = "auth.sessions_revoke"
# A user's own API keys are recorded under the administrators' names for
# the same thing: ``api_key.create`` / ``enable`` / ``disable`` / ``delete``.

# -- Organizations and their members -----------------------------------------
# ``org_id`` is the organization; for a membership the target is the member
# and the change is the role before and after.
ORG_CREATE = "org.create"
ORG_UPDATE = "org.update"
ORG_DELETE = "org.delete"
ORG_MEMBER_ADD = "org.member_add"
ORG_MEMBER_ROLE_CHANGE = "org.member_role_change"
# Removed by an administrator of the organization, or left (detail ``left``).
ORG_MEMBER_REMOVE = "org.member_remove"
# A member placed in another department, or in none; the change is the
# department's name before and after.
ORG_MEMBER_UNIT_CHANGE = "org.member_unit_change"
# The organization's tree: departments, workspaces and user groups. The
# target is the node (its kind in the change as ``type``); a move records
# the parent before and after.
ORG_UNIT_CREATE = "org.unit_create"
ORG_UNIT_UPDATE = "org.unit_update"
ORG_UNIT_MOVE = "org.unit_move"
ORG_UNIT_DELETE = "org.unit_delete"
# A member added to or taken out of a workspace or a user group. The target
# is the member; the change names the workspace or group.
ORG_UNIT_MEMBER_ADD = "org.unit_member_add"
ORG_UNIT_MEMBER_REMOVE = "org.unit_member_remove"
# Departments and groups brought in from a directory: by an LDAP sync, or
# from the groups an OIDC sign-in reports. The target is the identity
# provider; the detail counts what was created, renamed, switched off and
# which memberships changed.
ORG_DIRECTORY_SYNC = "org.directory_sync"
# Custom roles. The change lists the permission points before and after.
ORG_ROLE_CREATE = "org.role_create"
ORG_ROLE_UPDATE = "org.role_update"
ORG_ROLE_DELETE = "org.role_delete"
# A shared resource limited to departments, or opened to the whole
# organization again. The target is the resource; the change is the
# department names before and after.
ORG_RESOURCE_SCOPE_CHANGE = "org.resource_scope_change"
# A model limited to departments of the organization, or the limit lifted.
ORG_MODEL_LIMIT_CHANGE = "org.model_limit_change"

# -- Identity providers ---------------------------------------------------------
# A configured source of sign-in (OIDC, CAS). ``org_id`` is the organization
# it belongs to, empty for an instance-wide one. The secret is recorded as
# changed, never by value.
IDENTITY_PROVIDER_CREATE = "identity_provider.create"
IDENTITY_PROVIDER_UPDATE = "identity_provider.update"
IDENTITY_PROVIDER_DELETE = "identity_provider.delete"
# The accounts linked to an LDAP provider were checked against the
# directory; the detail says how many were checked, missing and disabled.
# Each account disabled leaves its own ``user.disable``.
IDENTITY_PROVIDER_SYNC = "identity_provider.sync"

# -- Embed keys ---------------------------------------------------------------
# A key a host system uses to embed the chat in its pages. ``org_id`` is the
# key's organization; the secret is never recorded.
EMBED_KEY_CREATE = "embed_key.create"
EMBED_KEY_UPDATE = "embed_key.update"
EMBED_KEY_DELETE = "embed_key.delete"
# A host user seen for the first time got an account (``credential_ref`` is
# the key); and the same refused because the key's hourly number of new
# accounts was reached.
AUTH_EMBED_SIGNUP = "auth.embed_signup"
AUTH_EMBED_SIGNUP_LIMITED = "auth.embed_signup_limited"

# -- Organization tokens -------------------------------------------------------
# A token a calling system uses to act as an organization. ``org_id`` is the
# token's organization; the secret is never recorded. Rotating replaces the
# secret (the old one stops working); deleting also deletes the token's
# account and its conversations.
ORG_TOKEN_CREATE = "org_token.create"
ORG_TOKEN_UPDATE = "org_token.update"
ORG_TOKEN_ROTATE = "org_token.rotate"
ORG_TOKEN_DELETE = "org_token.delete"

# -- Channels and credentials -------------------------------------------------
# No record holds a credential: a config key or a secret field says only
# that it changed.
CHANNEL_CREATE = "channel.create"
CHANNEL_UPDATE = "channel.update"
CHANNEL_DELETE = "channel.delete"
# A test message was sent through the channel.
CHANNEL_TEST = "channel.test"
# A test approval card (the channel's Approval Playground) was sent, and how
# it was answered. Never recorded as ``confirmation.*``: nothing was approved.
CHANNEL_TEST_APPROVAL = "channel.test_approval"
# A user's personal credential for a connector or an MCP server.
CONNECTOR_CREDENTIAL_SET = "connector.credential_set"
CONNECTOR_CREDENTIAL_DELETE = "connector.credential_delete"
MCP_SERVER_CREDENTIAL_SET = "mcp_server.credential_set"
MCP_SERVER_CREDENTIAL_DELETE = "mcp_server.credential_delete"
# A user authorized a connector or an MCP server with OAuth 2, or revoked
# that authorization. Neither record holds a token.
OAUTH_AUTHORIZE = "oauth.authorize"
OAUTH_REVOKE = "oauth.revoke"
# The encrypted env vars of a workflow were replaced.
WORKFLOW_ENV_UPDATE = "workflow.env_update"

# -- Workflow trigger keys and schedules ---------------------------------------
# A trigger key is named by its display prefix, never by its value.
# Generating one over an existing key replaces (rotates) it.
WORKFLOW_TRIGGER_KEY_GENERATE = "workflow.trigger_key_generate"
WORKFLOW_TRIGGER_KEY_REVOKE = "workflow.trigger_key_revoke"
WORKFLOW_SCHEDULE_UPDATE = "workflow.schedule_update"
WORKFLOW_SCHEDULE_DELETE = "workflow.schedule_delete"
# A test payload was sent to the workflow's completion webhook.
WORKFLOW_WEBHOOK_TEST = "workflow.webhook_test"

# -- Resources: agents, connectors, MCP servers, knowledge bases, skills, workflows --
# ``create`` covers every way a resource comes to exist (new, fork, from a
# template, imported, drafted by the AI builder; the detail says which).
# ``update`` is written only when something that decides who or what the
# resource may reach changed: switched on or off, a confirmation setting, a
# bound resource, the address it calls, the fallback switch, a stored
# credential (recorded as changed, never by value). An edit of a name or of
# instructions is content and leaves no event.
# ``unpublish_by_admin``: someone other than the owner (an organization's
# administrator or a platform administrator) took it back out of its
# organization; the detail names the owner.
AGENT_CREATE = "agent.create"
AGENT_UPDATE = "agent.update"
AGENT_DELETE = "agent.delete"
AGENT_UNPUBLISH_BY_ADMIN = "agent.unpublish_by_admin"
CONNECTOR_CREATE = "connector.create"
CONNECTOR_UPDATE = "connector.update"
CONNECTOR_DELETE = "connector.delete"
CONNECTOR_UNPUBLISH_BY_ADMIN = "connector.unpublish_by_admin"
# One action of a connector: what it calls and whether a human is asked first.
CONNECTOR_ACTION_CREATE = "connector.action_create"
CONNECTOR_ACTION_UPDATE = "connector.action_update"
CONNECTOR_ACTION_DELETE = "connector.action_delete"
# A real request was sent for one action with the owner's stored credential
# (the builder's test tool). The parameters and the response are not recorded.
CONNECTOR_ACTION_TEST = "connector.action_test"
# Several actions added at once (an OpenAPI document, the AI builder).
CONNECTOR_ACTIONS_IMPORT = "connector.actions_import"
# What of a database connector's tables and columns the model may see, and
# which columns are masked as personal data.
CONNECTOR_SCHEMA_FENCE_UPDATE = "connector.schema_fence_update"
MCP_SERVER_CREATE = "mcp_server.create"
MCP_SERVER_UPDATE = "mcp_server.update"
MCP_SERVER_DELETE = "mcp_server.delete"
MCP_SERVER_UNPUBLISH_BY_ADMIN = "mcp_server.unpublish_by_admin"
KB_CREATE = "kb.create"
KB_UPDATE = "kb.update"
KB_DELETE = "kb.delete"
# Who may retrieve one document of a knowledge base: the departments and
# people it is limited to, or no limit.
KB_DOCUMENT_ACCESS_UPDATE = "kb.document_access_update"
SKILL_CREATE = "skill.create"
SKILL_UPDATE = "skill.update"
SKILL_DELETE = "skill.delete"
SKILL_UNPUBLISH_BY_ADMIN = "skill.unpublish_by_admin"
WORKFLOW_CREATE = "workflow.create"
WORKFLOW_UPDATE = "workflow.update"
WORKFLOW_DELETE = "workflow.delete"
WORKFLOW_UNPUBLISH_BY_ADMIN = "workflow.unpublish_by_admin"
# The author removed run records: one, or all of a workflow's.
WORKFLOW_RUN_DELETE = "workflow.run_delete"
WORKFLOW_RUNS_CLEAR = "workflow.runs_clear"
# A run was admitted, from any entry: the Run button, a batch item, a trigger
# key, a schedule, an agent's run_workflow tool, a single-step test. Written
# by the run service (``core/workflow/run_audit.py``) with the run record;
# the detail is the entry.
WORKFLOW_RUN_STARTED = "workflow.run_started"
# The run service would not run it: the detail is the refusal's code (the
# workflow is switched off, the quota is used up, too many runs at once, an
# input does not fit, ...), for a run about to start or one about to
# continue after its approval. Through the refusal throttle: one per
# workflow, person, entry and code in ten minutes, the next saying how many
# were left out. Items of a batch not started: one per reason, with the count.
WORKFLOW_RUN_REFUSED = "workflow.run_refused"
# Someone stopped a run (its runner, or the workflow's author); the detail
# says whether it was running or waiting for a decision.
WORKFLOW_RUN_CANCELLED = "workflow.run_cancelled"
# The platform ended a run on its own: its server process stopped (no
# heartbeat), it could not be read back to continue after its approval, or
# it ended with approval requests still open, which were closed with it.
# The actor is the system.
WORKFLOW_RUN_CLOSED = "workflow.run_closed"
# Someone stopped a chat turn through the stop endpoint (``/api/chat/stop``),
# whichever server process ran it. The detail says whether it was a turn
# that keeps running without its client.
CHAT_TURN_CANCELLED = "chat.turn_cancelled"
# The platform ended a chat turn on its own: the server process running it
# stopped (no heartbeat). The actor is the system; the detail is the reason.
CHAT_TURN_CLOSED = "chat.turn_closed"
# Subscribing to a resource published to an organization or the Market, and
# giving the subscription up.
MARKET_SUBSCRIBE = "market.subscribe"
MARKET_UNSUBSCRIBE = "market.unsubscribe"

# -- Plans --------------------------------------------------------------------
# A user's plan changed without an administrator: the payment processor
# reported a purchase or a switch, or a cancelled subscription reached the
# end of its period. The actor is the system; the change is the plan before
# and after.
BILLING_PLAN_CHANGE = "billing.plan_change"

# -- Data leaving, and looks at data -------------------------------------------
# Written on their own: nothing changed, and the record must not be able to
# fail the export or the view. Administrators' exports of users,
# conversations, backups and the audit log itself are in ADMIN_ACTIONS.
# A user downloading everything the platform holds about them.
EXPORT_OWN_DATA = "export.own_data"
EXPORT_CONVERSATION = "export.conversation"
EXPORT_WORKFLOW_RUNS = "export.workflow_runs"
# An agent and the assets it uses, downloaded as one file.
EXPORT_ASSET_BUNDLE = "export.asset_bundle"
# An administrator reading the tail of the application log.
SYSTEM_LOGS_READ = "system_logs.read"
# The owner running SQL against a database connector from the portal. The
# statement and its result are not recorded.
DATABASE_QUERY = "database.query"

# -- Platform administration, added to ADMIN_ACTIONS' company ----------------------
# A platform administrator changing or deleting an organization they need
# not belong to.
ORG_ADMIN_UPDATE = "org.admin_update"
ORG_ADMIN_DELETE = "org.admin_delete"
# The prebuilt solution templates were imported into the Market.
MARKET_IMPORT_TEMPLATES = "market.import_templates"
# A message sent through an instance-wide webhook (``/api/notifications``).
NOTIFICATIONS_INSTANCE_TEST = "notifications.instance_test"
NOTIFICATIONS_INSTANCE_SEND = "notifications.instance_send"

# -- Alert webhooks (``/api/admin/alert-webhooks``) ---------------------------------
# A platform administrator adding, changing or deleting an alert webhook, and
# sending it a test alert. The address and the signing key are never recorded.
ALERT_WEBHOOK_CREATE = "alert_webhook.create"
ALERT_WEBHOOK_UPDATE = "alert_webhook.update"
ALERT_WEBHOOK_DELETE = "alert_webhook.delete"
ALERT_WEBHOOK_TEST = "alert_webhook.test"
# An alert delivered (or not) to a webhook. The actor is the system; the
# detail says the category, the attempts and the response status.
ALERT_WEBHOOK_DELIVERY = "alert_webhook.delivery"

# -- Decisions on approval requests ------------------------------------------------
# A tool call that asked a human first, or a workflow approval step. Written
# by ``core/assembly/confirmation.py`` in the transaction of the decision,
# from every surface (portal, approval inbox, a channel's card). The event
# says who, which kind of request, the tool or step, and where it was
# decided; never the arguments of the call. It stays when the request row
# is deleted with its channel, organization or run.
CONFIRMATION_APPROVE = "confirmation.approve"
CONFIRMATION_REJECT = "confirmation.reject"
# Nobody decided in time. The actor is the system.
CONFIRMATION_EXPIRE = "confirmation.expire"
# Someone who may not decide a request tried to (a forbidden decision in the
# portal, a card click from an unlinked or disabled account). Through the
# refusal throttle: one per person and request in ten minutes.
CONFIRMATION_DECISION_DENIED = "confirmation.decision_denied"

# -- Refusals anyone can provoke -------------------------------------------------
# Written through ``core/audit/refusals.py``: at most one per source address
# and ten minutes, the next one saying how many were left out.
# A request from an address the IP rules do not allow.
SECURITY_IP_BLOCKED = "security.ip_blocked"
# A call to the workflow trigger endpoint with a key no workflow has.
WORKFLOW_TRIGGER_KEY_INVALID = "workflow.trigger_key_invalid"
# Failed sign-ins for accounts that do not exist are rows of
# ``login_history``; past ten per address and window they are only counted,
# and this is the action of the summary record that reports the count.
AUTH_LOGIN_UNKNOWN_ACCOUNT = "auth.login_unknown_account"

# -- The audit records themselves ---------------------------------------------------
# The daily sweep removed the records older than their retention period
# (``core/audit/retention.py``). The actor is the system; the detail says how
# many rows went from each table.
AUDIT_RETENTION_SWEEP = "audit.retention_sweep"

ACTIONS: frozenset[str] = frozenset(ADMIN_ACTIONS) | frozenset(
    value
    for name, value in dict(globals()).items()
    if name.isupper() and not name.startswith("_") and isinstance(value, str)
)


def is_registered(action: str) -> bool:
    """Whether *action* is a registered audit action name."""
    return action in ACTIONS
