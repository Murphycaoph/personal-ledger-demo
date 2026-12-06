"""信用卡流水账：逐笔未出账/已出账明细，不直接生成凭证。"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..db import Base
from .ledger import utcnow

CARD_TX_STATUSES = ("unbilled", "billed", "expected", "void")


class CardTransaction(Base):
    __tablename__ = "card_transactions"
    __table_args__ = (
        CheckConstraint(
            "statement_status IN ('unbilled','billed','expected','void')",
            name="ck_card_tx_status",
        ),
        CheckConstraint("signed_minor != 0", name="ck_card_tx_nonzero"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ledger_id: Mapped[int] = mapped_column(
        ForeignKey("ledgers.id", ondelete="CASCADE"), index=True
    )
    card_account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT"), index=True
    )
    transaction_date: Mapped[date] = mapped_column(Date, index=True)
    merchant: Mapped[str] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    signed_minor: Mapped[int] = mapped_column(Integer)
    currency: Mapped[str] = mapped_column(String(3), default="CNY")
    original_amount_minor: Mapped[int | None] = mapped_column(
        Integer, nullable=True
    )
    category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    statement_status: Mapped[str] = mapped_column(String(16), default="unbilled")
    statement_period: Mapped[str | None] = mapped_column(String(7), nullable=True)
    source_note: Mapped[str | None] = mapped_column(String(300), nullable=True)
    installment_plan_id: Mapped[int | None] = mapped_column(
        ForeignKey("installment_plans.id", ondelete="SET NULL"), nullable=True
    )
    linked_voucher_id: Mapped[int | None] = mapped_column(
        ForeignKey("vouchers.id", ondelete="SET NULL"), nullable=True
    )
    #: 归属的信用卡账单（Phase 6）；未出账时为空
    statement_id: Mapped[int | None] = mapped_column(
        ForeignKey("card_statements.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    #: 核销该笔流水的已过账还款凭证；还款冲销后由刷新清空
    settled_voucher_id: Mapped[int | None] = mapped_column(
        ForeignKey("vouchers.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    card_account = relationship("Account")
