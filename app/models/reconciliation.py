"""账户对账结果：账单余额 vs 账面余额。"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    CheckConstraint,
    Date,
    ForeignKey,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base
from .ledger import utcnow


class Reconciliation(Base):
    __tablename__ = "reconciliations"
    __table_args__ = (
        UniqueConstraint(
            "account_id",
            "start_date",
            "end_date",
            name="uq_reconciliations_account_period",
        ),
        CheckConstraint(
            "status IN ('matched','variance')", name="ck_reconciliations_status"
        ),
        CheckConstraint("month BETWEEN 1 AND 12", name="ck_reconciliations_month"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ledger_id: Mapped[int] = mapped_column(
        ForeignKey("ledgers.id", ondelete="CASCADE"), index=True
    )
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT"), index=True
    )
    year: Mapped[int] = mapped_column()
    month: Mapped[int] = mapped_column()
    #: 实际账单区间（闭区间）；旧记录为空时按 year/month 自然月解释
    start_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    end_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    #: 金额都按账户正常方向（资产借正、负债贷正），与账单列示一致
    statement_balance_minor: Mapped[int] = mapped_column()
    #: 账单期初余额（可空）；有值时校验「期初 + 流水净额 = 期末」
    statement_opening_minor: Mapped[int | None] = mapped_column(nullable=True)
    #: 本期原始流水净额 / 已过账流水净额 / 在途（未过账）
    raw_net_minor: Mapped[int] = mapped_column(default=0, server_default="0")
    posted_net_minor: Mapped[int] = mapped_column(default=0, server_default="0")
    in_transit_minor: Mapped[int] = mapped_column(default=0, server_default="0")
    book_balance_minor: Mapped[int] = mapped_column()
    difference_minor: Mapped[int] = mapped_column()
    status: Mapped[str] = mapped_column(String(8))
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    checked_at: Mapped[datetime] = mapped_column(default=utcnow)
