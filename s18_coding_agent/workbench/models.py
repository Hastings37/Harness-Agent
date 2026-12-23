from __future__ import annotations

import time
import uuid
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

ACTIVE = ("queued", "running", "waiting_approval")
TERMINAL = ("succeeded", "incomplete", "failed", "cancelled", "interrupted")


def identifier() -> str:
    return uuid.uuid4().hex


class Base(DeclarativeBase):
    pass


class Project(Base):
    __tablename__ = "wb_projects"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=identifier)
    name: Mapped[str] = mapped_column(String(100))
    path: Mapped[str] = mapped_column(Text, unique=True)
    description: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[float] = mapped_column(Float, default=time.time)


class Session(Base):
    __tablename__ = "wb_sessions"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=identifier)
    project_id: Mapped[str] = mapped_column(ForeignKey("wb_projects.id"), index=True)
    title: Mapped[str] = mapped_column(String(120))
    workspace: Mapped[str | None] = mapped_column(Text)
    branch: Mapped[str | None] = mapped_column(String(160))
    base_commit: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[float] = mapped_column(Float, default=time.time)


class Run(Base):
    __tablename__ = "wb_runs"
    __table_args__ = (
        UniqueConstraint("session_id", "idempotency_key"),
        Index(
            "uq_wb_session_active",
            "session_id",
            unique=True,
            postgresql_where=text("status IN ('queued','running','waiting_approval')"),
            sqlite_where=text("status IN ('queued','running','waiting_approval')"),
        ),
        Index("ix_wb_runs_queue", "status", "created_at"),
    )
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=identifier)
    session_id: Mapped[str] = mapped_column(ForeignKey("wb_sessions.id"), index=True)
    mode: Mapped[str] = mapped_column(String(20), default="code")
    prompt: Mapped[str] = mapped_column(Text)
    goal: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(24), default="queued")
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    worker_id: Mapped[str | None] = mapped_column(String(64))
    lease_until: Mapped[float | None] = mapped_column(Float)
    summary: Mapped[str] = mapped_column(Text, default="")
    error: Mapped[str] = mapped_column(Text, default="")
    diff: Mapped[str] = mapped_column(Text, default="")
    files: Mapped[list[str]] = mapped_column(JSON, default=list)
    usage: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    idempotency_key: Mapped[str | None] = mapped_column(String(100))
    workflow_id: Mapped[str | None] = mapped_column(String(160))
    created_at: Mapped[float] = mapped_column(Float, default=time.time)
    started_at: Mapped[float | None] = mapped_column(Float)
    finished_at: Mapped[float | None] = mapped_column(Float)


class Event(Base):
    __tablename__ = "wb_events"
    __table_args__ = (Index("ix_wb_event_cursor", "run_id", "id"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("wb_runs.id"))
    name: Mapped[str] = mapped_column(String(80))
    data: Mapped[dict[str, Any]] = mapped_column(JSON)
    created_at: Mapped[float] = mapped_column(Float, default=time.time)


class Approval(Base):
    __tablename__ = "wb_approvals"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=identifier)
    run_id: Mapped[str] = mapped_column(ForeignKey("wb_runs.id"), index=True)
    tool: Mapped[str] = mapped_column(String(200))
    arguments: Mapped[dict[str, Any]] = mapped_column(JSON)
    reason: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="pending")
    created_at: Mapped[float] = mapped_column(Float, default=time.time)
    expires_at: Mapped[float] = mapped_column(Float)
    decided_at: Mapped[float | None] = mapped_column(Float)


def record(value: Any) -> dict[str, Any]:
    return {column.key: getattr(value, column.key) for column in value.__table__.columns}
