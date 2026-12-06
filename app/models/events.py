"""事项层：经济事实、来源、凭证与分录关联。

事项不存余额，只存事实与归属；财务结果一律从凭证/分录汇总。
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    CheckConstraint,
    Date,
    ForeignKey,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..db import Base
from .ledger import utcnow

EVENT_STATUSES = ("proposed", "confirmed", "posted", "void")
EVENT_DIRECTIONS = ("in", "out", "none")
ARCHIVE_STATES = ("pending", "archived", "not_applicable")
EVENT_ORIGINS = ("ai", "harness", "manual", "import")
SOURCE_ROLES = ("settlement", "evidence", "reference")
VOUCHER_ROLES = ("accrual", "settlement", "adjustment", "reversal")
ENTRY_ROLES = (
    "expense",
    "income",
    "prepaid",
    "deposit",
    "payable",
    "settlement",
    "adjustment",
)


class EconomicEvent(Base):
    __tablename__ = "economic_events"
    __table_args__ = (
        UniqueConstraint(
            "ledger_id", "idempotency_key", name="uq_events_ledger_idempotency"
        ),
        CheckConstraint("amount_minor >= 0", name="ck_events_amount_non_negative"),
        CheckConstraint(
            "direction IN ('in','out','none')", name="ck_events_direction"
        ),
        CheckConstraint(
            "status IN ('proposed','confirmed','posted','void')",
            name="ck_events_status",
        ),
        CheckConstraint(
            "archive_state IN ('pending','archived','not_applicable')",
            name="ck_events_archive_state",
        ),
        CheckConstraint(
            "origin IN ('ai','harness','manual','import')", name="ck_events_origin"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ledger_id: Mapped[int] = mapped_column(
        ForeignKey("ledgers.id", ondelete="CASCADE"), index=True
    )
    domain: Mapped[str] = mapped_column(String(32), index=True)
    event_type: Mapped[str] = mapped_column(String(64), index=True)
    contract_id: Mapped[int | None] = mapped_column(
        ForeignKey("contracts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    business_date: Mapped[date] = mapped_column(Date, index=True)
    recognized_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    settled_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    amount_minor: Mapped[int] = mapped_column(default=0)
    direction: Mapped[str] = mapped_column(String(8), default="out")
    counterparty: Mapped[str | None] = mapped_column(String(100), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(12), default="proposed", index=True)
    archive_state: Mapped[str] = mapped_column(String(12), default="pending")
    origin: Mapped[str] = mapped_column(String(12), default="manual")
    idempotency_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    proposal_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    confirmed_at: Mapped[datetime | None] = mapped_column(nullable=True)

    sources: Mapped[list[EventSource]] = relationship(
        back_populates="event", cascade="all, delete-orphan"
    )
    vouchers: Mapped[list[EventVoucher]] = relationship(
        back_populates="event", cascade="all, delete-orphan"
    )
    entries: Mapped[list[EventEntry]] = relationship(
        back_populates="event", cascade="all, delete-orphan"
    )
    schedules: Mapped[list[EventSchedule]] = relationship(
        back_populates="event", cascade="all, delete-orphan"
    )


class EventSource(Base):
    __tablename__ = "event_sources"
    __table_args__ = (
        UniqueConstraint(
            "event_id", "raw_transaction_id", name="uq_event_sources_raw"
        ),
        UniqueConstraint(
            "event_id", "attachment_id", name="uq_event_sources_attachment"
        ),
        CheckConstraint(
            "role IN ('settlement','evidence','reference')",
            name="ck_event_sources_role",
        ),
        CheckConstraint(
            "raw_transaction_id IS NOT NULL OR attachment_id IS NOT NULL",
            name="ck_event_sources_one_target",
        ),
        CheckConstraint(
            "NOT (raw_transaction_id IS NOT NULL AND attachment_id IS NOT NULL)",
            name="ck_event_sources_not_both",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(
        ForeignKey("economic_events.id", ondelete="CASCADE"), index=True
    )
    raw_transaction_id: Mapped[int | None] = mapped_column(
        ForeignKey("raw_transactions.id", ondelete="RESTRICT"), nullable=True
    )
    attachment_id: Mapped[int | None] = mapped_column(
        ForeignKey("attachments.id", ondelete="RESTRICT"), nullable=True
    )
    role: Mapped[str] = mapped_column(String(16), default="settlement")
    #: 一笔流水拆给多个事项时的分摊金额（同流水方向）
    allocated_minor: Mapped[int | None] = mapped_column(nullable=True)
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    event: Mapped[EconomicEvent] = relationship(back_populates="sources")


class EventVoucher(Base):
    __tablename__ = "event_vouchers"
    __table_args__ = (
        UniqueConstraint("event_id", "voucher_id", name="uq_event_vouchers"),
        CheckConstraint(
            "role IN ('accrual','settlement','adjustment','reversal')",
            name="ck_event_vouchers_role",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(
        ForeignKey("economic_events.id", ondelete="CASCADE"), index=True
    )
    voucher_id: Mapped[int] = mapped_column(
        ForeignKey("vouchers.id", ondelete="CASCADE"), index=True
    )
    role: Mapped[str] = mapped_column(String(16), default="settlement")
    amount_minor: Mapped[int | None] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    event: Mapped[EconomicEvent] = relationship(back_populates="vouchers")


class EventEntry(Base):
    __tablename__ = "event_entries"
    __table_args__ = (
        UniqueConstraint("event_id", "entry_id", name="uq_event_entries"),
        CheckConstraint(
            "role IN ('expense','income','prepaid','deposit','payable',"
            "'settlement','adjustment')",
            name="ck_event_entries_role",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(
        ForeignKey("economic_events.id", ondelete="CASCADE"), index=True
    )
    entry_id: Mapped[int] = mapped_column(
        ForeignKey("voucher_entries.id", ondelete="CASCADE"), index=True
    )
    role: Mapped[str] = mapped_column(String(16), default="settlement")
    amount_minor: Mapped[int | None] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    event: Mapped[EconomicEvent] = relationship(back_populates="entries")


class EventSchedule(Base):
    __tablename__ = "event_schedules"
    __table_args__ = (
        UniqueConstraint("event_id", "schedule_id", name="uq_event_schedules"),
        CheckConstraint(
            "role IN ('accrual','settlement','adjustment')",
            name="ck_event_schedules_role",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(
        ForeignKey("economic_events.id", ondelete="CASCADE"), index=True
    )
    schedule_id: Mapped[int] = mapped_column(
        ForeignKey("obligation_schedules.id", ondelete="CASCADE"), index=True
    )
    role: Mapped[str] = mapped_column(String(16), default="settlement")
    amount_minor: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    event: Mapped[EconomicEvent] = relationship(back_populates="schedules")
