"""Skipped jobs are sent again once, so the web app's Saved Jobs can show why they were skipped.

Earlier builds did not send the skip reason. Marking skipped rows as changed makes the next
sync push them with it. No schema change.

Revision ID: 0006
Revises: 0005
"""

from __future__ import annotations

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("UPDATE saved_jobs SET dirty = 1 WHERE skip_reason IS NOT NULL AND deleted_at IS NULL")


def downgrade() -> None:
    pass
