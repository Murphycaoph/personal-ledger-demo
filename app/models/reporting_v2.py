"""V2 reporting, variance, life ledger, and report archive models."""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import Date, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base
from .ledger import utcnow


class VarianceNote(Base):
    __tablename__ = "variance_notes"

    id: Mapped[int] = mapped_column(primary_key=True)
    ledger_id: Mapped[int] = mapped_column(
        ForeignKey("ledgers.id", ondelete="CASCADE"), index=True
    )
    period_key: Mapped[str] = mapped_column(String(16), index=True)
    scope_type: Mapped[str] = mapped_column(String(24), default="statement_row")
    scope_code: Mapped[str] = mapped_column(String(64), index=True)
    current_minor: Mapped[int] = mapped_column(Integer, default=0)
    prior_minor: Mapped[int] = mapped_column(Integer, default=0)
    delta_minor: Mapped[int] = mapped_column(Integer, default=0)
    ratio_bp: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reason_short: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reason_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(24), default="proposed", index=True)
    source: Mapped[str] = mapped_column(String(16), default="ai")
    voucher_ids: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow
    )


class LifeLedger(Base):
    __tablename__ = "life_ledgers"

    id: Mapped[int] = mapped_column(primary_key=True)
    ledger_id: Mapped[int] = mapped_column(
        ForeignKey("ledgers.id", ondelete="CASCADE"), index=True
    )
    domain: Mapped[str] = mapped_column(String(32), index=True)
    name: Mapped[str] = mapped_column(String(120))
    kind: Mapped[str] = mapped_column(String(16), default="non_financial")
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class LifeRecord(Base):
    __tablename__ = "life_records"

    id: Mapped[int] = mapped_column(primary_key=True)
    life_ledger_id: Mapped[int] = mapped_column(
        ForeignKey("life_ledgers.id", ondelete="CASCADE"), index=True
    )
    occurred_on: Mapped[date] = mapped_column(Date, index=True)
    title: Mapped[str] = mapped_column(String(200))
    category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    narrative: Mapped[str | None] = mapped_column(Text, nullable=True)
    amount_minor: Mapped[int | None] = mapped_column(Integer, nullable=True)
    linked_object_id: Mapped[int | None] = mapped_column(
        ForeignKey("ledger_objects.id", ondelete="SET NULL"), nullable=True
    )
    linked_voucher_id: Mapped[int | None] = mapped_column(
        ForeignKey("vouchers.id", ondelete="SET NULL"), nullable=True
    )
    attachment_ids: Mapped[str | None] = mapped_column(Text, nullable=True)
    privacy: Mapped[str] = mapped_column(String(16), default="private")
    source: Mapped[str] = mapped_column(String(16), default="user")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ReportSnapshot(Base):
    __tablename__ = "report_snapshots"

    id: Mapped[int] = mapped_column(primary_key=True)
    ledger_id: Mapped[int] = mapped_column(
        ForeignKey("ledgers.id", ondelete="CASCADE"), index=True
    )
    period_key: Mapped[str] = mapped_column(String(16), index=True)
    kind: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16), default="draft", index=True)
    data_cutoff: Mapped[date] = mapped_column(Date)
    template_version: Mapped[str] = mapped_column(String(32), default="v1")
    source_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    generated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finalized_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True
    )
    sections_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    file_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
