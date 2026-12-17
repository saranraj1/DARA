"""
DARA — Migration 007: SHA-256 Commit SHAs & Policy Attach Repro Test
====================================================================
Widens `errors.commit_sha` from VARCHAR(40) to VARCHAR(64) to support GitHub
SHA-256 repositories (`object-format=sha256`), and adds `attach_repro_test`
boolean flag to `repo_policies`.

Revision ID: 007
Revises: 006
Create Date: 2026-12-17
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "007"
down_revision: str | None = "006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column(
        "errors",
        "commit_sha",
        existing_type=sa.String(40),
        type_=sa.String(64),
        existing_nullable=True,
    )
    op.add_column(
        "repo_policies",
        sa.Column(
            "attach_repro_test",
            sa.Boolean(),
            server_default="true",
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("repo_policies", "attach_repro_test")
    op.alter_column(
        "errors",
        "commit_sha",
        existing_type=sa.String(64),
        type_=sa.String(40),
        existing_nullable=True,
    )
