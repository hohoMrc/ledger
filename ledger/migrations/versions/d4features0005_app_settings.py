"""app_settings for the 預算／固定支出 feature switches

Fix spec L8 (2026-12-19): two independent switches, off by default, stored in the DB so
they survive a restart. No rows are seeded: a missing row means off. Existing budgets and
recurring rules are kept as they are.

Revision ID: d4features0005
Revises: c3rules0004
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "d4features0005"
down_revision = "c3rules0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "app_settings",
        sa.Column("key", sa.String(length=64), nullable=False),
        sa.Column("value", sa.String(length=200), nullable=False),
        sa.Column("updated_at", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("key"),
    )


def downgrade() -> None:
    op.drop_table("app_settings")
