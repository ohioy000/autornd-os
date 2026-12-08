"""ORM models for workflow state persistence."""

from __future__ import annotations

import enum
from datetime import datetime, timezone

from sqlalchemy import Enum as SAEnum, ForeignKey, Integer, String, Text, DateTime, Float
from sqlalchemy.orm import Mapped, mapped_column, relationship

from autornd.database import Base


class WorkflowStatus(str, enum.Enum):
    PENDING = "pending"
    TRIAGE = "triage"
    PLAN = "plan"
    IMPLEMENT = "implement"
    VALIDATE = "validate"
    REVIEW = "review"
    COMPLETED = "completed"
    BLOCKED = "blocked"
    # Owner's ruling of 2026-12-05 (three outcomes): no ask answered, but the answer proves a
    # lemma or reduction. Ends the run like blocked; the answer is still delivered, labelled.
    PARTIAL = "partial"
    ESCALATED = "escalated"


class Workflow(Base):
    __tablename__ = "workflows"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    request: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[WorkflowStatus] = mapped_column(
        SAEnum(WorkflowStatus), default=WorkflowStatus.PENDING
    )
    risk_level: Mapped[str | None] = mapped_column(String(20), nullable=True)
    iteration: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc), index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )
    total_cost: Mapped[float] = mapped_column(Float, default=0.0)
    # ARCH-20261002-116 (property 9): the worst case of calls that
    # failed after dispatch and could not be reconciled, kept apart
    # from booked spend. It is not money known spent — a request that
    # errored server-side can still be billed, so it is counted
    # against the spend ceiling for the rest of the run — and
    # flattening it into total_cost would misstate what the run was
    # actually charged. Additive with a default, so an upgraded
    # database backfills every existing row to zero.
    unreconciled_liability: Mapped[float] = mapped_column(Float, default=0.0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=True, index=True
    )

    phases: Mapped[list[PhaseResult]] = relationship(
        back_populates="workflow", cascade="all, delete-orphan"
    )


class PhaseResult(Base):
    __tablename__ = "phase_results"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    workflow_id: Mapped[int] = mapped_column(ForeignKey("workflows.id"), nullable=False,
                                             index=True)
    phase: Mapped[str] = mapped_column(String(20), nullable=False)
    iteration: Mapped[int] = mapped_column(Integer, default=1)
    verdict_json: Mapped[str] = mapped_column(Text, nullable=False)
    model_used: Mapped[str | None] = mapped_column(String(100), nullable=True)
    cost: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )

    workflow: Mapped[Workflow] = relationship(back_populates="phases")


class CallRecord(Base):
    """One attempt of one model call, as the provider answered it (migration 3).

    The serving plan of 2026-12-08: a quarter of December's spend sat on no phase
    row, because a phase row holds the phase's verdict and the calls that wrote it,
    and the research, ranker, search and reader calls and every failed attempt had
    none. Here every attempt of every call has a row: the node it was made for, the
    tier, the model and provider that answered, its tokens with the reasoning
    tokens apart, why it stopped, the attempt it was, its cost, the reasoning it
    asked for, and what it came to (ok, empty, empty_object, parse_failure,
    schema_rejection, or failed with the kind of failure). Rows are written as the
    run goes, with each node, and the rest at the run's end.
    """

    __tablename__ = "call_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    workflow_id: Mapped[int] = mapped_column(ForeignKey("workflows.id"), nullable=False,
                                             index=True)
    phase: Mapped[str | None] = mapped_column(String(100), nullable=True)
    tier: Mapped[str] = mapped_column(String(50), nullable=False)
    model: Mapped[str | None] = mapped_column(String(200), nullable=True)
    provider: Mapped[str | None] = mapped_column(String(100), nullable=True)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    reasoning_tokens: Mapped[int] = mapped_column(Integer, default=0)
    finish_reason: Mapped[str | None] = mapped_column(String(50), nullable=True)
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    cost: Mapped[float] = mapped_column(Float, default=0.0)
    effort: Mapped[str | None] = mapped_column(String(50), nullable=True)
    outcome: Mapped[str] = mapped_column(String(100), default="ok")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )
