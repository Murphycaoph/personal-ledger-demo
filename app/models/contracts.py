"""合约与义务计划：合同条款是预期义务来源，计划不是余额。"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    Boolean,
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

CONTRACT_STATUSES = ("draft", "active", "ended", "void")
PAYMENT_CYCLES = ("monthly", "quarterly", "semi_annual", "annual")
SCHEDULE_KINDS = ("rent", "deposit", "property_fee", "other")
SCHEDULE_STATUSES = ("planned", "accrued", "settled", "void")


class Contract(Base):
    __tablename__ = "contracts"
    __table_args__ = (
        UniqueConstraint(
            "ledger_id", "idempotency_key", name="uq_contracts_ledger_idempotency"
        ),
        CheckConstraint(
            "status IN ('draft','active','ended','void')",
            name="ck_contracts_status",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ledger_id: Mapped[int] = mapped_column(
        ForeignKey("ledgers.id", ondelete="CASCADE"), index=True
    )
    domain: Mapped[str] = mapped_column(String(32), index=True)
    title: Mapped[str] = mapped_column(String(200))
    counterparty: Mapped[str | None] = mapped_column(String(100), nullable=True)
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    status: Mapped[str] = mapped_column(String(12), default="active")
    idempotency_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    terms: Mapped[RentContractTerms | None] = relationship(
        back_populates="contract", cascade="all, delete-orphan", uselist=False
    )
    schedules: Mapped[list[ObligationSchedule]] = relationship(
        back_populates="contract", cascade="all, delete-orphan"
    )


class RentContractTerms(Base):
    __tablename__ = "rent_contract_terms"
    __table_args__ = (
        CheckConstraint(
            "payment_cycle IN ('monthly','quarterly','semi_annual','annual')",
            name="ck_rent_terms_cycle",
        ),
        CheckConstraint("due_day BETWEEN 1 AND 31", name="ck_rent_terms_due_day"),
    )

    contract_id: Mapped[int] = mapped_column(
        ForeignKey("contracts.id", ondelete="CASCADE"), primary_key=True
    )
    property_address: Mapped[str] = mapped_column(String(300))
    monthly_rent_minor: Mapped[int] = mapped_column()
    deposit_minor: Mapped[int] = mapped_column(default=0)
    payment_cycle: Mapped[str] = mapped_column(String(16), default="monthly")
    due_day: Mapped[int] = mapped_column(default=1)
    includes_property_fee: Mapped[bool] = mapped_column(Boolean, default=False)
    property_fee_minor: Mapped[int] = mapped_column(default=0)
    escalation_note: Mapped[str | None] = mapped_column(Text, nullable=True)

    contract: Mapped[Contract] = relationship(back_populates="terms")


class ObligationSchedule(Base):
    __tablename__ = "obligation_schedules"
    __table_args__ = (
        UniqueConstraint(
            "contract_id", "kind", "period_start", name="uq_schedule_contract_kind_period"
        ),
        CheckConstraint(
            "kind IN ('rent','deposit','property_fee','other')",
            name="ck_schedule_kind",
        ),
        CheckConstraint(
            "status IN ('planned','accrued','settled','void')",
            name="ck_schedule_status",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    contract_id: Mapped[int] = mapped_column(
        ForeignKey("contracts.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(16))
    period_start: Mapped[date | None] = mapped_column(Date, nullable=True)
    period_end: Mapped[date | None] = mapped_column(Date, nullable=True)
    due_date: Mapped[date] = mapped_column(Date)
    amount_minor: Mapped[int] = mapped_column()
    status: Mapped[str] = mapped_column(String(12), default="planned")
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    contract: Mapped[Contract] = relationship(back_populates="schedules")
