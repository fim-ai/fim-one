"""Asset reuse statistics and MCP hub: the two indexes their reads need

- ``usage_ledger (agent_id, created_at)``: an agent's owner reads the
  ledger rows of a handful of agents in a period
  (``WHERE agent_id IN (…) AND created_at >= …``); without an index on
  the agent that reads every ledger row of the period.
- ``connector_call_logs (mcp_server_id, created_at)``: the MCP hub shows
  the latest call of each listed server, whenever it was. With the index
  that is one row looked up per server; with the index on
  ``mcp_server_id`` alone it is every call the server ever had, sorted.

Safe to run again. Downgrade drops both indexes.

Revision ID: d3q6b2c3d4e5
Revises: c2p5a1b2c3d4
Create Date: 2026-11-17
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from fim_one.migrations.helpers import index_exists, table_exists

revision: str = "d3q6b2c3d4e5"
down_revision: str | None = "c2p5a1b2c3d4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEXES = (
    ("usage_ledger", "ix_usage_ledger_agent_created", ["agent_id", "created_at"]),
    ("connector_call_logs", "ix_connector_call_logs_mcp_created", ["mcp_server_id", "created_at"]),
)


def upgrade() -> None:
    bind = op.get_bind()
    for table, name, columns in _INDEXES:
        if table_exists(bind, table) and not index_exists(bind, table, name):
            op.create_index(name, table, columns)


def downgrade() -> None:
    bind = op.get_bind()
    for table, name, _ in _INDEXES:
        if table_exists(bind, table) and index_exists(bind, table, name):
            op.drop_index(name, table_name=table)
