---
name: user-owned-module
description: Wire a new user-owned module into user deletion. Use whenever a change adds a table with a FK to users, or writes files under uploads/ or data/ keyed by user, conversation, or any other per-user id. Covers purge_user_data(), the file cleanup registry, and the FK-cascade trap.
---

# User-Owned Module → User Deletion

`purge_user_data()` in `src/fim_one/web/services/user_deletion.py` is the
single path both admin deletion and self-serve account deletion funnel
through. A module that stores per-user state and is not wired in there fails
in one of two ways, neither of which any existing test catches:

- **Orphaned files.** ORM cascade deletes rows. It knows nothing about disk,
  so `uploads/` and `data/` keep the user's content forever after the account
  is gone.
- **A hard 500 on delete.** A new table with a FK to `users` and no
  `ondelete` cascade makes `db.delete(user)` raise a FK violation. SQLite now
  runs with `PRAGMA foreign_keys=ON`, so this fails in dev too — but only if
  someone actually deletes a user.

## What to add

`purge_user_data()` stages the row deletions and returns a `PurgedUser`; the
caller commits (with its audit record) and then calls
`PurgedUser.remove_files()`. Files are removed after the commit, never
before: a leftover file can be cleaned up later, a user whose deletion rolled
back cannot get their files back.

### Files

In `purge_user_data()`, collect the ids your module keys on (block `# 3.`)
and hand them to `PurgedUser`; in `PurgedUser.remove_files()`, remove each
path. Deletion must be tolerant of missing paths — the account may be
deleted before the module ever wrote anything:

```python
shutil.rmtree(some_dir / some_id, ignore_errors=True)
(some_dir / f"{some_id}.json").unlink(missing_ok=True)
```

For a glob-shaped layout (one file per user, name-prefixed), glob and unlink
rather than assuming a directory exists.

### Rows

If the new table has a FK to `users` without `ondelete="CASCADE"`, add an
explicit FK-safe `DELETE` in the same function, ordered before the parent row
goes. Prefer declaring the cascade on the FK when the relationship genuinely
is ownership; the explicit delete is for the cases where it is not.

## Current registry

This table is the registry. Keep it in step with `purge_user_data()`.
The copies at `.claude/skills/user-owned-module/SKILL.md` and
`.agents/skills/user-owned-module/SKILL.md` must stay identical.

| Module | Path | Method |
|---|---|---|
| conversations | `data/sandbox/{conv_id}/`, `uploads/conversations/{conv_id}/`, `data/workspaces/{conv_id}/`, `data/dag_checkpoints/{conv_id}.json` | `shutil.rmtree` / `unlink` |
| knowledge_bases | `uploads/kb/{kb_id}/`, `data/vector_store/user_{user_id}/` | `shutil.rmtree` |
| user uploads | `uploads/user_{user_id}/` | `shutil.rmtree` |
| avatar | `uploads/avatars/{user_id}_*` | `glob` + `unlink` |

Rows that are not reached by the ORM cascade and are deleted explicitly:

| Module | Rows | Method |
|---|---|---|
| knowledge base search records | `kb_retrieval_events` of the user's knowledge bases (they hold search text) | `DELETE`, and `ON DELETE CASCADE` from `knowledge_bases` |
| knowledge base overviews | `kb_overviews` of the user's knowledge bases | `DELETE`, and `ON DELETE CASCADE` from `knowledge_bases` |
| agent versions | `agent_versions` of the user's agents (they hold the instructions) | `DELETE`, and `ON DELETE CASCADE` from `agents` |
| skill versions and files | `skill_versions`, `skill_blobs`, `skill_org_settings` of the user's skills | `DELETE`, and `ON DELETE CASCADE` from `skills` |
| skill organization switches | `skill_org_settings.updated_by` of switches the user set | `UPDATE … SET updated_by = NULL`, and `ON DELETE SET NULL` |
| chat turn records | `chat_turn_runs` of the user (a running turn in this process is stopped too) | `DELETE`, and `ON DELETE CASCADE` from `users` and `conversations` |
| embed grants | `embed_grants` of the account (the host system's id for the person) | `DELETE`, and `ON DELETE CASCADE` from `users` |
| workspace and group members | `org_unit_members` of the account | `DELETE`, and `ON DELETE CASCADE` from `users` |
| embed keys | `embed_keys.created_by` of keys the user created (the key stays with its organization) | `UPDATE … SET created_by = NULL`, and `ON DELETE SET NULL` |
| organization tokens | `org_tokens.created_by` of tokens the user created (the token stays with its organization); `org_tokens` acting through the account (`service_user_id`) | `UPDATE … SET created_by = NULL` / `DELETE`, and `ON DELETE SET NULL` / `CASCADE` |
| OAuth tokens | `oauth_tokens` of the user, and every user's for the connectors and MCP servers the user owned (named by `resource_id`, no foreign key) | `DELETE`, and `ON DELETE CASCADE` from `users` |

## Tables that keep their rows

Records that must outlive the account have no FK to `users` and are not
deleted by `purge_user_data()`. They are removed when their retention
period ends (`core/audit/retention.py`), or never. What identifies the
person is taken out of them by `_deidentify_records()` in the same module:
the username and the email address become
`deleted-user-<first 8 characters of the id>` (`deleted_user_label()`), and
the address and device of the user's own requests are cleared. The user id
stays in every one of them. A new table of this kind is listed here, with
what becomes of the user's identity in it, and gets a case in
`tests/test_user_deletion.py`.

| Table | What stays | Identity |
|---|---|---|
| `audit_logs` | every row, with `admin_id` (the actor) | rows the user is the actor of: `admin_username` becomes the label, `ip_address` and `user_agent` are cleared. Rows the user is the target of: `target_label` becomes the label. In both, the username, display name and email quoted in `detail` or `changes` are replaced, and a changed `username` / `email` / `display_name` of the account says only that it changed |
| `login_history` | every row, with `user_id` | `username` and `email` become the label; `ip_address` and `user_agent` are cleared |
| `review_log` | every row, with `actor_id` | `actor_username` becomes the label |
| `connector_call_logs` | every row, with `user_id` | holds no name and no address |
| `usage_ledger` | every row, with `user_id` | holds no name and no address |

The caller's own record of the deletion (`user.delete`,
`account.self_delete`) is written after `purge_user_data()` and names the
user by `PurgedUser.label`.

## Test it

Deletion is the one path where "it looked fine" is worthless: the failure
shows up only once real user data exists. Add a case to
`tests/test_user_deletion.py` that creates the module's rows **and** its
files, deletes the user, and asserts both are gone.
