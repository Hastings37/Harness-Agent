"""工作台初始模型。迁移固定列定义，不依赖未来 ORM 元数据。"""

import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None


def upgrade():
    op.create_table(
        "wb_projects",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("path", sa.Text(), nullable=False, unique=True),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Float(), nullable=False),
    )
    op.create_table(
        "wb_sessions",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("project_id", sa.String(32), sa.ForeignKey("wb_projects.id"), nullable=False),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("workspace", sa.Text()),
        sa.Column("branch", sa.String(160)),
        sa.Column("base_commit", sa.String(64)),
        sa.Column("created_at", sa.Float(), nullable=False),
    )
    op.create_index("ix_wb_sessions_project_id", "wb_sessions", ["project_id"])
    op.create_table(
        "wb_runs",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("session_id", sa.String(32), sa.ForeignKey("wb_sessions.id"), nullable=False),
        sa.Column("mode", sa.String(20), nullable=False),
        sa.Column("prompt", sa.Text(), nullable=False),
        sa.Column("goal", sa.Text(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False),
        sa.Column("worker_id", sa.String(64)),
        sa.Column("lease_until", sa.Float()),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("error", sa.Text(), nullable=False),
        sa.Column("diff", sa.Text(), nullable=False),
        sa.Column("files", sa.JSON(), nullable=False),
        sa.Column("usage", sa.JSON(), nullable=False),
        sa.Column("idempotency_key", sa.String(100)),
        sa.Column("workflow_id", sa.String(160)),
        sa.Column("created_at", sa.Float(), nullable=False),
        sa.Column("started_at", sa.Float()),
        sa.Column("finished_at", sa.Float()),
        sa.UniqueConstraint("session_id", "idempotency_key"),
    )
    op.create_index("ix_wb_runs_session_id", "wb_runs", ["session_id"])
    op.create_index("ix_wb_runs_queue", "wb_runs", ["status", "created_at"])
    op.create_index(
        "uq_wb_session_active",
        "wb_runs",
        ["session_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued','running','waiting_approval')"),
        sqlite_where=sa.text("status IN ('queued','running','waiting_approval')"),
    )
    op.create_table(
        "wb_events",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("run_id", sa.String(32), sa.ForeignKey("wb_runs.id"), nullable=False),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("data", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.Float(), nullable=False),
    )
    op.create_index("ix_wb_event_cursor", "wb_events", ["run_id", "id"])
    op.create_table(
        "wb_approvals",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("run_id", sa.String(32), sa.ForeignKey("wb_runs.id"), nullable=False),
        sa.Column("tool", sa.String(200), nullable=False),
        sa.Column("arguments", sa.JSON(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("created_at", sa.Float(), nullable=False),
        sa.Column("expires_at", sa.Float(), nullable=False),
        sa.Column("decided_at", sa.Float()),
    )
    op.create_index("ix_wb_approvals_run_id", "wb_approvals", ["run_id"])


def downgrade():
    for table in ("wb_approvals", "wb_events", "wb_runs", "wb_sessions", "wb_projects"):
        op.drop_table(table)
