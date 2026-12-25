"""Remember the last accepted MFA time step on users

Revision ID: 010_mfa_last_used_step
Revises: 009_missing_enum_checks
Create Date: 2026-12-25
"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "010_mfa_last_used_step"
down_revision: str | None = "009_missing_enum_checks"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("mfa_last_used_step", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "mfa_last_used_step")
