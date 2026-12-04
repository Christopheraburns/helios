"""The trace store: traces, their steps and SQL texts (trace burndown T.6).

Revision ID: 0001_traces
Revises:
"""
import sqlalchemy as sa
from alembic import op

revision = "0001_traces"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "helios_traces",
        sa.Column("trace_id", sa.String(64), primary_key=True),
        sa.Column("day", sa.Date, nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("owner", sa.String(255)),
        sa.Column("session_id", sa.String(255)),
        sa.Column("model", sa.String(255)),
        sa.Column("revision_id", sa.String(255)),
        sa.Column("question_stated", sa.Boolean, nullable=False),
        sa.Column("question_text", sa.Text),
        sa.Column("question_digest", sa.String(160)),
        sa.Column("pinned_by", sa.String(255)),
        sa.Column("pinned_at", sa.DateTime(timezone=True)),
        sa.Column("pin_reason", sa.Text),
    )
    op.create_index("ix_helios_traces_day", "helios_traces", ["day"])
    op.create_index("ix_helios_traces_owner_started", "helios_traces", ["owner", "started_at"])
    op.create_table(
        "helios_trace_steps",
        sa.Column("trace_id", sa.String(64), primary_key=True),
        sa.Column("seq", sa.BigInteger, primary_key=True, autoincrement=False),
        sa.Column("day", sa.Date, nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at_ms", sa.Float, nullable=False),
        sa.Column("tool", sa.String(255), nullable=False),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("linkage", sa.String(16), nullable=False),
        sa.Column("duration_ms", sa.Float),
        sa.Column("owner", sa.String(255)),
        sa.Column("question_stated", sa.Boolean),
        sa.Column("question_text", sa.Text),
        sa.Column("question_digest", sa.String(160)),
        sa.Column("question_drift", sa.Boolean, nullable=False),
        sa.Column("request", sa.JSON, nullable=False),
        sa.Column("observed", sa.JSON, nullable=False),
        sa.Column("sql_fingerprint", sa.String(160)),
        sa.Column("dialect", sa.String(64)),
        sa.Column("execution", sa.JSON),
        sa.Column("execution_key", sa.String(64)),
        sa.Column("row_count", sa.BigInteger),
        sa.Column("truncated", sa.Boolean),
        sa.Column("result_columns", sa.JSON),
        sa.Column("result_digest", sa.String(160)),
        sa.Column("error_code", sa.String(255)),
    )
    op.create_index("ix_helios_trace_steps_day", "helios_trace_steps", ["day"])
    op.create_index("ix_helios_trace_steps_sql", "helios_trace_steps", ["sql_fingerprint"])
    op.create_index("ix_helios_trace_steps_execution", "helios_trace_steps", ["execution_key"])
    op.create_table(
        "helios_trace_sql",
        sa.Column("sql_fingerprint", sa.String(160), primary_key=True),
        sa.Column("sql_text", sa.Text, nullable=False),
        sa.Column("first_day", sa.Date, nullable=False),
    )


def downgrade() -> None:
    op.drop_table("helios_trace_sql")
    op.drop_table("helios_trace_steps")
    op.drop_table("helios_traces")
