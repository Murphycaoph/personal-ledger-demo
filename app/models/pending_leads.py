"""待证据线索：有金额但尚未形成会计事项。"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import CheckConstraint, Date, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base
from .ledger import utcnow


class PendingLead(Base):
    __tablename__ = "pending_leads"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending','matched','void')", name="ck_pending_lead_status"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ledger_id: Mapped[int] = mapped_column(
        ForeignKey("ledgers.id", ondelete="CASCADE"), index=True
    )
    business_date: Mapped[date] = mapped_column(Date, index=True)
    signed_minor: Mapped[int] = mapped_column(Integer, default=0)
    description: Mapped[str] = mapped_column(String(300))
    expected_domain: Mapped[str | None] = mapped_column(String(32), nullable=True)
    expected_event_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    counterparty: Mapped[str | None] = mapped_column(String(100), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    matched_raw_id: Mapped[int | None] = mapped_column(
        ForeignKey("raw_transactions.id", ondelete="SET NULL"), nullable=True
    )
    matched_event_id: Mapped[int | None] = mapped_column(
        ForeignKey("economic_events.id", ondelete="SET NULL"), nullable=True
    )
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow
    )
