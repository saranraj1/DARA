"""
DARA — Migration 006: Production Schema Alignment & Repo Policies
=================================================================
Reconciles ORM models with DB constraints, indexes, TimescaleDB hypertable PK,
adds pattern_library.example_fix, and creates repo_policies table.

Revision ID: 006
Revises: 005
Create Date: 2026-12-09
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

logger = logging.getLogger(__name__)

revision: str = "006"
down_revision: str | None = "005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. pattern_library.example_fix used by PostgresClient.upsert_pattern
    op.add_column("pattern_library", sa.Column("example_fix", sa.Text(), nullable=True))

    # 2. Missing indexes & foreign keys
    op.create_index("idx_fixes_pipeline_run_id", "fixes", ["pipeline_run_id"])
    op.create_foreign_key(
        "fk_fixes_pipeline_run_id",
        "fixes",
        "pipeline_runs",
        ["pipeline_run_id"],
        ["id"],
        ondelete="SET NULL",
    )

    op.drop_constraint("fk_fixes_error_id", "fixes", type_="foreignkey")
    op.create_foreign_key(
        "fk_fixes_error_id", "fixes", "errors", ["error_id"], ["id"], ondelete="CASCADE"
    )
    op.drop_constraint("fk_pipeline_runs_error_id", "pipeline_runs", type_="foreignkey")
    op.create_foreign_key(
        "fk_pipeline_runs_error_id",
        "pipeline_runs",
        "errors",
        ["error_id"],
        ["id"],
        ondelete="CASCADE",
    )

    op.create_foreign_key(
        "fk_sv_superseded_by",
        "strategy_variants",
        "strategy_variants",
        ["superseded_by_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_foreign_key(
        "fk_ab_variant_a",
        "ab_test_results",
        "strategy_variants",
        ["variant_a_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_ab_variant_b",
        "ab_test_results",
        "strategy_variants",
        ["variant_b_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_ab_case_id",
        "ab_test_results",
        "errors",
        ["case_id"],
        ["id"],
        ondelete="SET NULL",
    )

    # 3. Distributed traces composite PK (id, started_at) so TimescaleDB create_hypertable succeeds
    op.create_index("idx_traces_trace_span", "distributed_traces", ["trace_id", "span_id"])
    bind = op.get_bind()
    bind.execute(sa.text("SAVEPOINT before_pk_hypertable"))
    try:
        op.drop_constraint("distributed_traces_pkey", "distributed_traces", type_="primary")
        op.create_primary_key("distributed_traces_pkey", "distributed_traces", ["id", "started_at"])
        bind.execute(
            sa.text(
                "SELECT create_hypertable('distributed_traces', 'started_at', "
                "if_not_exists => TRUE, migrate_data => TRUE)"
            )
        )
        bind.execute(sa.text("RELEASE SAVEPOINT before_pk_hypertable"))
    except Exception as exc:
        bind.execute(sa.text("ROLLBACK TO SAVEPOINT before_pk_hypertable"))
        logger.warning("TimescaleDB hypertable setup skipped (non-Timescale Postgres?): %s", exc)

    # 4. Per-service repair policy table (Draft PR default + graduated opt-in auto_merge)
    op.create_table(
        "repo_policies",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("service_name", sa.String(200), nullable=False, unique=True),
        sa.Column("repo_full_name", sa.String(500), nullable=False),
        sa.Column("default_branch", sa.String(100), server_default="main", nullable=False),
        sa.Column("language", sa.String(50), server_default="python", nullable=False),
        sa.Column("repair_mode", sa.String(20), server_default="draft_only", nullable=False),
        sa.Column("test_command", sa.String(500), nullable=True),
        sa.Column("auto_merge_min_confidence", sa.Float(), server_default="0.88", nullable=False),
        sa.Column("require_repro_test", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default="true", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "repair_mode IN ('draft_only', 'auto_pr', 'auto_merge')",
            name="chk_repo_policies_repair_mode",
        ),
    )
    op.create_index("idx_repo_policies_service", "repo_policies", ["service_name"])


def downgrade() -> None:
    op.drop_index("idx_repo_policies_service", table_name="repo_policies")
    op.drop_table("repo_policies")

    op.drop_index("idx_traces_trace_span", table_name="distributed_traces")
    op.drop_constraint("fk_ab_case_id", "ab_test_results", type_="foreignkey")
    op.drop_constraint("fk_ab_variant_b", "ab_test_results", type_="foreignkey")
    op.drop_constraint("fk_ab_variant_a", "ab_test_results", type_="foreignkey")
    op.drop_constraint("fk_sv_superseded_by", "strategy_variants", type_="foreignkey")

    op.drop_constraint("fk_pipeline_runs_error_id", "pipeline_runs", type_="foreignkey")
    op.create_foreign_key(
        "fk_pipeline_runs_error_id", "pipeline_runs", "errors", ["error_id"], ["id"]
    )
    op.drop_constraint("fk_fixes_error_id", "fixes", type_="foreignkey")
    op.create_foreign_key("fk_fixes_error_id", "fixes", "errors", ["error_id"], ["id"])

    op.drop_constraint("fk_fixes_pipeline_run_id", "fixes", type_="foreignkey")
    op.drop_index("idx_fixes_pipeline_run_id", table_name="fixes")
    op.drop_column("pattern_library", "example_fix")
