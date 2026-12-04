"""Store the employer apply URL on saved jobs (scraped at capture; not synced).

Revision ID: 0007
Revises: 0006
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("saved_jobs") as batch:
        batch.add_column(sa.Column("apply_url", sa.Text()))


def downgrade() -> None:
    with op.batch_alter_table("saved_jobs") as batch:
        batch.drop_column("apply_url")
