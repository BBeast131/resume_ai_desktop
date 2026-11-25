"""Remember what this profile may receive from the shared job list.

`all` (approved by an administrator) or `own` (only its own finds). Local only.

Revision ID: 0004
Revises: 0003
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("sync_state") as batch:
        batch.add_column(sa.Column("shared_scope", sa.String(8)))


def downgrade() -> None:
    with op.batch_alter_table("sync_state") as batch:
        batch.drop_column("shared_scope")
