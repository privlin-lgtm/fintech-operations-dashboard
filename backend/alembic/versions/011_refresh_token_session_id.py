"""Tie each refresh token to the login it came from

Existing rows each get an id of their own. Only the newest token of a login is
still active, so sign-out works for them. But if a token that was replaced
before this migration is used again, the audit log says "signed_out" instead of
"reused". That ends once those tokens expire.

Revision ID: 011_refresh_token_session_id
Revises: 010_mfa_last_used_step
Create Date: 2026-12-30
"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "011_refresh_token_session_id"
down_revision: str | None = "010_mfa_last_used_step"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "refresh_tokens",
        sa.Column(
            "session_id", sa.Uuid(), nullable=False, server_default=sa.text("gen_random_uuid()")
        ),
    )


def downgrade() -> None:
    op.drop_column("refresh_tokens", "session_id")
